"""load-participant: Participant records into hm.participant_ordinal, hm.participant_attribute
and hm.group_range of bdc_dp_hm_index.

What the load does
------------------
Loading participants starts a release over: every hm partition of the release is dropped
and created again (loaders/common.py), because the ordinals that every other table refers
to are numbered afresh. The other load commands add to the release afterwards.

The whole load is one transaction, so a crash leaves the release as it was. Records the
database rejects are logged to the run folder and skipped; the rest are committed.

The mapping is in SQL (constants below)
---------------------------------------
- INSERT_PARTICIPANTS parses each line (text -> jsonb) and maps it to participant_ordinal:
  "N/A" for a missing id, "<study>.N/A" for a missing consent group, and ordinals
  continuing from the release's highest one.
- INSERT_ATTRIBUTES adds a participant_attribute row per participant, its ordinal looked up
  by participant id.
- ORDER_BY_CONSENT_GROUP and RESTORE_ORDINAL_SIGN renumber each study into consent-group order.
- INSERT_GROUP_RANGES records each consent group's ordinal range.
- STUDY_SUMMARY reports what was loaded.

Ordinals start at 1 and run across the release: studies by folder name, then consent
group, then file order. They are dense: a rejected record takes no ordinal, because each
insert continues from the highest ordinal already in the table.

Logic done in Python, not in SQL (review here)
----------------------------------------------
- Which files are read, and in what order: studies by folder name, then files by name
  (sources.py). That order, together with ORDER_BY_CONSENT_GROUP, determines the ordinals.
- Lines are streamed from the files and sent in batches of --batch-size lines. A batch
  never spans two studies, because the study is a parameter of INSERT_PARTICIPANTS. Blank
  lines are skipped.
- A batch that fails is retried line by line, and the rejected lines are logged
  (common.insert_with_fallback). Lines that aren't JSON, or aren't JSON objects, are
  rejected by INSERT_PARTICIPANTS, not filtered in Python.
- Only the lines whose participant row was inserted are sent to INSERT_ATTRIBUTES. If it
  inserts fewer rows than lines, Python raises so that the batch is retried line by line
  and the missing participant is logged.
- Counting lines and rejections per study for the summary.

Memory use does not depend on file size: files are streamed, and one batch is held at a time.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from bdc_portal_db_loader.loaders.common import (
    error_details,
    insert_with_fallback,
    lock_release,
    reset_release,
)
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import (
    DEFAULT_BATCH_SIZE,
    HM_INDEX_DB,
    ConnectionSettings,
)
from bdc_portal_db_loader.sources import (
    SourceFile,
    find_class_files,
    read_lines,
    resolve_release,
)

log = logging.getLogger(__name__)

CLASS_NAME = "Participant"
SCHEMA = "hm"

# ---------------------------------------------------------------------------------------
# SQL
# Parameters: %(release)s release folder name, %(study)s study folder name,
#             %(lines)s   one batch of source lines (text[]), in file order.
# ---------------------------------------------------------------------------------------

# One batch of Participant lines -> hm.participant_ordinal.
INSERT_PARTICIPANTS = """
WITH source AS (
  SELECT line.number,
         line.text::jsonb AS record                 -- a line that isn't JSON fails here
  FROM unnest(%(lines)s::text[]) WITH ORDINALITY AS line (text, number)
),
highest AS (                                         -- ordinals continue from the highest so far
  SELECT coalesce(max(ordinal), 0) AS ordinal
  FROM hm.participant_ordinal
  WHERE release = %(release)s
)
INSERT INTO hm.participant_ordinal
       (release, ordinal, participant_id, research_study_id, consent_group)
SELECT %(release)s::text,
       highest.ordinal + source.number,
       -- Participant.id; "N/A" when missing. A line that is JSON but not an object gets
       -- NULL here, which NOT NULL rejects, so it is logged rather than loaded.
       CASE WHEN jsonb_typeof(source.record) = 'object'
            THEN coalesce(nullif(source.record ->> 'id', ''), 'N/A')
       END,
       %(study)s::text,
       -- Participant.consents: the first one, given as an id or as an object with an id;
       -- "<study>.N/A" when there is none.
       coalesce(
         nullif(CASE jsonb_typeof(first_consent.value)
                  WHEN 'string' THEN first_consent.value #>> '{}'
                  WHEN 'object' THEN first_consent.value ->> 'id'
                END, ''),
         %(study)s::text || '.N/A')
FROM source
CROSS JOIN highest
CROSS JOIN LATERAL (
  SELECT CASE jsonb_typeof(source.record -> 'consents')
           WHEN 'array' THEN source.record -> 'consents' -> 0
           ELSE source.record -> 'consents'
         END AS value
) AS first_consent
"""

# The same lines (only those whose participant was inserted) -> hm.participant_attribute.
# The ordinal is looked up by participant id, so it always matches participant_ordinal.
# The participant id expression must match INSERT_PARTICIPANTS'.
# Sex, ethnicity, race and the baseline columns stay NULL until Demography is loaded.
INSERT_ATTRIBUTES = """
WITH source AS (
  SELECT line.text::jsonb AS record
  FROM unnest(%(lines)s::text[]) AS line (text)
)
INSERT INTO hm.participant_attribute
       (release, ordinal, age_at_index_days)
SELECT po.release,
       po.ordinal,
       (source.record ->> 'age_at_index')::integer  -- Participant.age_at_index (days); not validated
FROM source
JOIN hm.participant_ordinal AS po
  ON  po.release        = %(release)s
  AND po.participant_id = coalesce(nullif(source.record ->> 'id', ''), 'N/A')
"""

# Renumber each study into consent-group order (file order kept within a group), so
# that each group's ordinals are contiguous, as hm.group_range expects. A study's
# ordinals are already contiguous (its lines were inserted one after another), and
# the renumbering stays within that range. Only rows whose ordinal changes are
# updated: with one consent group per study, as in today's data, none are.
#
# Both tables move together. The new ordinals are written negated, because a unique
# key is checked row by row, and renumbering in place could collide with an ordinal
# not yet moved. RESTORE_ORDINAL_SIGN then makes them positive.
ORDER_BY_CONSENT_GROUP = """
WITH renumbered AS (
  SELECT ordinal AS old_ordinal,
         min(ordinal) OVER study_range - 1
           + row_number() OVER (PARTITION BY research_study_id
                                ORDER BY consent_group COLLATE "C", ordinal) AS new_ordinal
  FROM hm.participant_ordinal
  WHERE release = %(release)s
  WINDOW study_range AS (PARTITION BY research_study_id)
),
moved AS (
  SELECT old_ordinal, new_ordinal
  FROM renumbered
  WHERE new_ordinal <> old_ordinal
),
moved_attributes AS (
  UPDATE hm.participant_attribute AS pa
  SET ordinal = -moved.new_ordinal
  FROM moved
  WHERE pa.release = %(release)s
    AND pa.ordinal = moved.old_ordinal
)
UPDATE hm.participant_ordinal AS po
SET ordinal = -moved.new_ordinal
FROM moved
WHERE po.release = %(release)s
  AND po.ordinal = moved.old_ordinal
"""

# Second step of ORDER_BY_CONSENT_GROUP. It is a separate statement because it must see
# the first step's changes.
RESTORE_ORDINAL_SIGN = """
WITH attributes AS (
  UPDATE hm.participant_attribute
  SET ordinal = -ordinal
  WHERE release = %(release)s
    AND ordinal < 0
)
UPDATE hm.participant_ordinal
SET ordinal = -ordinal
WHERE release = %(release)s
  AND ordinal < 0
"""

# Each consent group's ordinal range.
INSERT_GROUP_RANGES = """
INSERT INTO hm.group_range
       (release, consent_group, research_study_id, lo, hi)
SELECT release,
       consent_group,
       min(research_study_id),                      -- one study per group
       min(ordinal),
       max(ordinal)
FROM hm.participant_ordinal
WHERE release = %(release)s
GROUP BY release, consent_group
"""

# What was loaded, per study.
STUDY_SUMMARY = """
SELECT po.research_study_id,
       count(*)                          AS participants,
       count(pa.ordinal)                 AS attributes,
       min(po.ordinal)                   AS first_ordinal,
       max(po.ordinal)                   AS last_ordinal,
       count(DISTINCT po.consent_group)  AS consent_groups
FROM hm.participant_ordinal AS po
LEFT JOIN hm.participant_attribute AS pa
       ON pa.release = po.release
      AND pa.ordinal = po.ordinal
WHERE po.release = %(release)s
GROUP BY po.research_study_id
ORDER BY po.research_study_id
"""


# ---------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------


@dataclass
class StudyCounts:
    lines: int = 0
    participants: int = 0
    participants_failed: int = 0
    attributes: int = 0
    attributes_failed: int = 0
    first_ordinal: int | None = None
    last_ordinal: int | None = None
    consent_groups: int = 0

    @property
    def failures(self) -> int:
        return self.participants_failed + self.attributes_failed


@dataclass
class ParticipantLoadResult:
    release: str
    run_dir: Path
    studies: dict[str, StudyCounts] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)
    group_ranges: int = 0
    failed_logs: dict[str, int] = field(default_factory=dict)

    @property
    def participants(self) -> int:
        return sum(s.participants for s in self.studies.values())

    @property
    def failures(self) -> int:
        return sum(s.failures for s in self.studies.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "run_dir": str(self.run_dir),
            "participants": self.participants,
            "failures": self.failures,
            "group_ranges": self.group_ranges,
            "dropped_before_load": self.dropped,
            "studies": {name: asdict(c) for name, c in self.studies.items()},
            "failed_logs": self.failed_logs,
        }


@dataclass(frozen=True)
class _Line:
    file: SourceFile
    number: int
    text: str


class _StudyWriter:
    """Sends one study's lines in batches: participants first, then their attributes."""

    def __init__(self, conn: psycopg.Connection, release: str, study: str, run_log: RunLog,
                 batch_size: int, counts: StudyCounts) -> None:
        self.conn = conn
        self.release = release
        self.study = study
        self.run_log = run_log
        self.batch_size = batch_size
        self.counts = counts
        self.pending: list[_Line] = []

    def add(self, line: _Line) -> None:
        self.counts.lines += 1
        self.pending.append(line)
        if len(self.pending) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        lines, self.pending = self.pending, []
        inserted = insert_with_fallback(self.conn, lines, self._insert_participants, self._participant_failed)
        insert_with_fallback(self.conn, inserted, self._insert_attributes, self._attribute_failed)

    def _insert_participants(self, lines: Sequence[_Line]) -> None:
        self.conn.execute(
            INSERT_PARTICIPANTS,
            {"release": self.release, "study": self.study, "lines": [line.text for line in lines]},
        )

    def _insert_attributes(self, lines: Sequence[_Line]) -> None:
        cur = self.conn.execute(INSERT_ATTRIBUTES, {"release": self.release, "lines": [line.text for line in lines]})
        if cur.rowcount != len(lines):
            # A participant id didn't match: reject, so the batch is retried line by line.
            raise psycopg.errors.NoDataFound(
                f"hm.participant_ordinal has no row for this participant in release {self.release}"
            )

    def _participant_failed(self, line: _Line, e: psycopg.Error) -> None:
        self.counts.participants_failed += 1
        self._log_failure("participant_ordinal", line, e)

    def _attribute_failed(self, line: _Line, e: psycopg.Error) -> None:
        self.counts.attributes_failed += 1
        self._log_failure("participant_attribute", line, e)

    def _log_failure(self, table: str, line: _Line, e: psycopg.Error) -> None:
        self.run_log.record_failure(
            HM_INDEX_DB,
            SCHEMA,
            table,
            {
                "release": self.release,
                "study": self.study,
                "file": str(line.file.path),
                "line": line.number,
                **error_details(e),
                "text": line.text,
            },
        )


def load_participants(
    settings: ConnectionSettings,
    data_dir: str | Path,
    log_dir: str | Path,
    *,
    release: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    command: str = "load-participant",
) -> ParticipantLoadResult:
    """Load the release's Participant files. Returns counts; rejected records are in the run folder."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    release = resolve_release(data_dir, release)
    params = {"release": release}

    with RunLog(log_dir, command) as run_log:
        result = ParticipantLoadResult(release=release, run_dir=run_log.dir)
        files = find_class_files(data_dir, release, CLASS_NAME)
        studies = sorted({f.study for f in files})
        log.info(
            "loading %s from %d file(s) in %d stud(ies) of release %s as %s, batches of %d",
            CLASS_NAME, len(files), len(studies), release, settings.describe(), batch_size,
        )

        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                lock_release(conn, release)
                result.dropped = reset_release(conn, release)

                for study in studies:
                    counts = result.studies[study] = StudyCounts()
                    writer = _StudyWriter(conn, release, study, run_log, batch_size, counts)
                    for source in (f for f in files if f.study == study):
                        for line in read_lines(source.path):
                            writer.add(_Line(source, line.line, line.text))
                    writer.flush()
                    log.info("%s: %d lines sent, %d rejected", study, counts.lines, counts.failures)

                conn.execute(ORDER_BY_CONSENT_GROUP, params)
                conn.execute(RESTORE_ORDINAL_SIGN, params)
                result.group_ranges = conn.execute(INSERT_GROUP_RANGES, params).rowcount

                for study, participants, attributes, first, last, groups in conn.execute(STUDY_SUMMARY, params):
                    counts = result.studies.setdefault(study, StudyCounts())
                    counts.participants, counts.attributes = participants, attributes
                    counts.first_ordinal, counts.last_ordinal, counts.consent_groups = first, last, groups
                    log.info(
                        "%s: %d participants (ordinals %s-%s, %d consent group(s)), %d attribute rows",
                        study, participants, first, last, groups, attributes,
                    )

            log.info("committed release %s: %d participants, %d failure(s)", release, result.participants, result.failures)

        result.failed_logs = dict(run_log.failed_counts)
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
