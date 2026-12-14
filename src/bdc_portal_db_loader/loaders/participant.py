"""load-participant: Participant and Demography records into hm.participant_ordinal,
hm.participant_attribute and hm.group_range of bdc_dp_hm_index.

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
- MERGE_DEMOGRAPHY then merges each study's Demography lines (BDC-HM class Demography:
  associated_participant, sex, ethnicity, race) into the participants' attribute rows. The
  values are stored as given (CURIEs such as OMOP:8507), not validated. A participant may
  have several Demography records: race is the union of their values; sex and ethnicity
  are kept when the records agree and are NULL when they disagree. A disagreement is held
  as CONFLICT until RESOLVE_DEMOGRAPHY_CONFLICTS turns it into NULL, in the same
  transaction, so it is never committed.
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
- Demography lines are sent in batches too, after all participants are loaded. If
  MERGE_DEMOGRAPHY matches fewer lines than it was sent (a line names no participant of
  the study, or isn't JSON), Python raises so the batch is retried line by line and the
  unmatched line is logged.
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

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.common import (
    Line,
    error_details,
    insert_with_fallback,
    lock_release,
    log_line_failure,
    reset_release,
)
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import (
    DEFAULT_BATCH_SIZE,
    HM_INDEX_DB,
    ConnectionSettings,
)
from bdc_portal_db_loader.sources import (
    find_class_files,
    read_lines,
    resolve_release,
)

log = logging.getLogger(__name__)

CLASS_NAME = "Participant"
DEMOGRAPHY_CLASS_NAME = "Demography"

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
# Sex, ethnicity and race are filled in later by MERGE_DEMOGRAPHY; the baseline columns stay NULL.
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

# Held in sex or ethnicity while a load runs, when a participant's Demography records
# disagree; RESOLVE_DEMOGRAPHY_CONFLICTS makes it NULL before the commit. It is not a CURIE,
# so it can't be mistaken for a value.
CONFLICT = "<conflict>"

# One batch of a study's Demography lines -> its participants' hm.participant_attribute rows.
# Parameters: %(release)s, %(study)s, %(lines)s as above, %(conflict)s CONFLICT.
# associated_participant is the participant's id (or an object with an id), looked up in the
# same study. Within the batch, then against what earlier batches wrote:
#   sex, ethnicity: the value when all records that have one agree, else CONFLICT;
#   race (a list, or a single value): the union, sorted, without duplicates.
# Returns how many lines were sent and how many matched a participant.
MERGE_DEMOGRAPHY = """
WITH source AS (
  SELECT line.text::jsonb AS record                 -- a line that isn't JSON fails here
  FROM unnest(%(lines)s::text[]) AS line (text)
),
matched AS (
  SELECT pa.ordinal, source.record
  FROM source
  JOIN hm.participant_ordinal AS po
    ON  po.release           = %(release)s
    AND po.research_study_id = %(study)s
    AND po.participant_id    = CASE jsonb_typeof(source.record -> 'associated_participant')
                                 WHEN 'string' THEN source.record ->> 'associated_participant'
                                 WHEN 'object' THEN source.record -> 'associated_participant' ->> 'id'
                               END
  JOIN hm.participant_attribute AS pa
    ON  pa.release = po.release
    AND pa.ordinal = po.ordinal
),
batch AS (
  SELECT ordinal,
         CASE WHEN count(DISTINCT nullif(record ->> 'sex', '')) > 1 THEN %(conflict)s
              ELSE min(nullif(record ->> 'sex', '')) END       AS sex,
         CASE WHEN count(DISTINCT nullif(record ->> 'ethnicity', '')) > 1 THEN %(conflict)s
              ELSE min(nullif(record ->> 'ethnicity', '')) END AS ethnicity
  FROM matched
  GROUP BY ordinal
),
races AS (
  SELECT matched.ordinal,
         array_agg(DISTINCT race.value COLLATE "C" ORDER BY race.value COLLATE "C") AS race
  FROM matched
  CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE jsonb_typeof(matched.record -> 'race')
      WHEN 'array'  THEN matched.record -> 'race'
      WHEN 'string' THEN jsonb_build_array(matched.record -> 'race')
      ELSE '[]'::jsonb
    END) AS race (value)
  WHERE race.value <> ''
  GROUP BY matched.ordinal
),
updated AS (
  UPDATE hm.participant_attribute AS pa
  SET sex       = CASE WHEN pa.sex IS NULL OR pa.sex = batch.sex THEN batch.sex
                       WHEN batch.sex IS NULL THEN pa.sex
                       ELSE %(conflict)s END,
      ethnicity = CASE WHEN pa.ethnicity IS NULL OR pa.ethnicity = batch.ethnicity THEN batch.ethnicity
                       WHEN batch.ethnicity IS NULL THEN pa.ethnicity
                       ELSE %(conflict)s END,
      race      = CASE WHEN races.race IS NULL THEN pa.race
                       ELSE ARRAY(SELECT DISTINCT r.value COLLATE "C"
                                  FROM unnest(coalesce(pa.race, '{}') || races.race) AS r (value)
                                  ORDER BY 1) END
  FROM batch
  LEFT JOIN races USING (ordinal)
  WHERE pa.release = %(release)s
    AND pa.ordinal = batch.ordinal
  RETURNING pa.ordinal
)
SELECT (SELECT count(*) FROM source)  AS lines,
       (SELECT count(*) FROM matched) AS matched,
       (SELECT count(*) FROM updated) AS participants
"""

# Disagreeing Demography records leave NULL: CONFLICT is never committed.
# Returns the study and id of each participant whose records disagreed.
RESOLVE_DEMOGRAPHY_CONFLICTS = """
UPDATE hm.participant_attribute AS pa
SET sex       = nullif(pa.sex, %(conflict)s),
    ethnicity = nullif(pa.ethnicity, %(conflict)s)
FROM hm.participant_ordinal AS po
WHERE pa.release = %(release)s
  AND (pa.sex = %(conflict)s OR pa.ethnicity = %(conflict)s)
  AND po.release = pa.release
  AND po.ordinal = pa.ordinal
RETURNING po.research_study_id, po.participant_id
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
       count(*) FILTER (WHERE pa.sex IS NOT NULL OR pa.ethnicity IS NOT NULL
                           OR pa.race IS NOT NULL) AS with_demography,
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
    demography_lines: int = 0
    demography_failed: int = 0
    with_demography: int = 0
    demography_conflicts: int = 0
    first_ordinal: int | None = None
    last_ordinal: int | None = None
    consent_groups: int = 0

    @property
    def failures(self) -> int:
        return self.participants_failed + self.attributes_failed + self.demography_failed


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
        self.pending: list[Line] = []

    def add(self, line: Line) -> None:
        self.counts.lines += 1
        self.pending.append(line)
        if len(self.pending) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        lines, self.pending = self.pending, []
        inserted = insert_with_fallback(self.conn, lines, self._insert_participants, self._participant_failed)
        insert_with_fallback(self.conn, inserted, self._insert_attributes, self._attribute_failed)

    def _insert_participants(self, lines: Sequence[Line]) -> None:
        self.conn.execute(
            INSERT_PARTICIPANTS,
            {"release": self.release, "study": self.study, "lines": [line.text for line in lines]},
        )

    def _insert_attributes(self, lines: Sequence[Line]) -> None:
        cur = self.conn.execute(INSERT_ATTRIBUTES, {"release": self.release, "lines": [line.text for line in lines]})
        if cur.rowcount != len(lines):
            # A participant id didn't match: reject, so the batch is retried line by line.
            raise psycopg.errors.NoDataFound(
                f"hm.participant_ordinal has no row for this participant in release {self.release}"
            )

    def _participant_failed(self, line: Line, e: psycopg.Error) -> None:
        self.counts.participants_failed += 1
        self._log_failure("participant_ordinal", line, e)

    def _attribute_failed(self, line: Line, e: psycopg.Error) -> None:
        self.counts.attributes_failed += 1
        self._log_failure("participant_attribute", line, e)

    def _log_failure(self, table: str, line: Line, e: psycopg.Error) -> None:
        log_line_failure(self.run_log, self.release, self.study, table, line, error_details(e))


class _DemographyWriter:
    """Sends one study's Demography lines in batches to MERGE_DEMOGRAPHY."""

    def __init__(self, conn: psycopg.Connection, release: str, study: str, run_log: RunLog,
                 batch_size: int, counts: StudyCounts) -> None:
        self.conn = conn
        self.release = release
        self.study = study
        self.run_log = run_log
        self.batch_size = batch_size
        self.counts = counts
        self.pending: list[Line] = []

    def add(self, line: Line) -> None:
        self.counts.demography_lines += 1
        self.pending.append(line)
        if len(self.pending) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        lines, self.pending = self.pending, []
        insert_with_fallback(self.conn, lines, self._merge, self._failed)

    def _merge(self, lines: Sequence[Line]) -> None:
        params = {"release": self.release, "study": self.study, "conflict": CONFLICT,
                  "lines": [line.text for line in lines]}
        sent, matched, _ = self.conn.execute(MERGE_DEMOGRAPHY, params).fetchone()
        if matched != sent:
            # A line named no participant of the study: reject, so the batch is retried line by line.
            raise psycopg.errors.NoDataFound(
                f"associated_participant is not a participant of study {self.study} in release {self.release}"
            )

    def _failed(self, line: Line, e: psycopg.Error) -> None:
        self.counts.demography_failed += 1
        log_line_failure(self.run_log, self.release, self.study, "participant_attribute", line, error_details(e))


def load_participants(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    command: str = "load-participant",
) -> ParticipantLoadResult:
    """Load the Participant files of the release in release_dir (its name is the folder's
    name), then its Demography files into the participants' attributes. Returns counts;
    rejected records are in the run folder."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    source = resolve_release(release_dir)
    release = source.name
    # Checked before the run starts: loading participants drops the release first, so a
    # folder without Participant files (e.g. the folder above the release) must change nothing.
    if not find_class_files(source, CLASS_NAME):
        raise LoaderError(
            f"no {CLASS_NAME} files in {source.path} (expected <release>/<study>/harmonized/*{CLASS_NAME}*.jsonl); "
            f"is it a release folder? Nothing was changed"
        )
    params = {"release": release}

    with RunLog(log_dir, command) as run_log:
        result = ParticipantLoadResult(release=release, run_dir=run_log.dir)
        files = find_class_files(source, CLASS_NAME)
        studies = sorted({f.study for f in files})
        demography_files = find_class_files(source, DEMOGRAPHY_CLASS_NAME)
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
                            writer.add(Line(source, line.line, line.text))
                    writer.flush()
                    log.info("%s: %d lines sent, %d rejected", study, counts.lines, counts.failures)

                conn.execute(ORDER_BY_CONSENT_GROUP, params)
                conn.execute(RESTORE_ORDINAL_SIGN, params)
                result.group_ranges = conn.execute(INSERT_GROUP_RANGES, params).rowcount

                log.info("merging %s from %d file(s) into participant attributes", DEMOGRAPHY_CLASS_NAME,
                         len(demography_files))
                for study in sorted({f.study for f in demography_files}):
                    counts = result.studies.setdefault(study, StudyCounts())
                    writer = _DemographyWriter(conn, release, study, run_log, batch_size, counts)
                    for source in (f for f in demography_files if f.study == study):
                        for line in read_lines(source.path):
                            writer.add(Line(source, line.line, line.text))
                    writer.flush()
                    log.info("%s: %d %s lines sent, %d rejected", study, counts.demography_lines,
                             DEMOGRAPHY_CLASS_NAME, counts.demography_failed)
                conflicts = conn.execute(RESOLVE_DEMOGRAPHY_CONFLICTS, {**params, "conflict": CONFLICT}).fetchall()
                for study, participant_id in conflicts:
                    result.studies[study].demography_conflicts += 1
                    log.debug("%s: participant %s has disagreeing Demography records", study, participant_id)
                for study, counts in result.studies.items():
                    if counts.demography_conflicts:
                        log.warning("%s: %d participant(s) with disagreeing Demography records; sex or ethnicity "
                                    "left NULL", study, counts.demography_conflicts)

                for study, participants, attributes, with_demography, first, last, groups in conn.execute(
                    STUDY_SUMMARY, params
                ):
                    counts = result.studies.setdefault(study, StudyCounts())
                    counts.participants, counts.attributes = participants, attributes
                    counts.with_demography = with_demography
                    counts.first_ordinal, counts.last_ordinal, counts.consent_groups = first, last, groups
                    log.info(
                        "%s: %d participants (ordinals %s-%s, %d consent group(s)), %d attribute rows, "
                        "%d with demography",
                        study, participants, first, last, groups, attributes, with_demography,
                    )

            log.info("committed release %s: %d participants, %d failure(s)", release, result.participants, result.failures)

        result.failed_logs = dict(run_log.failed_counts)
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
