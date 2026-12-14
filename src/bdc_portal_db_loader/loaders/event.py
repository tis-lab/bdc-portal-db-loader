"""What the hm.event loads (load-condition, load-drug-exposure, ...) have in common.

Each event class has a module that ports one db/sql/<class>_event.sql file. The module
holds the class's own SQL: the CTEs that read the fields, check them and map them to
hm.event's columns (EventClass.head_sql). This module holds the rest, which doesn't depend
on the class:

- EVENT_TAIL_SQL: duplicate and conflict handling, the DELETE of earlier copies, the INSERT
  into hm.event, and the per-line result rows.
- load_events(): the transaction, the checks before loading, batching, logging and counting.

The contract between a class's head_sql and EVENT_TAIL_SQL
----------------------------------------------------------
head_sql is the start of a WITH clause (without the word WITH), and must end with two CTEs:

  classified   one row per line: number (bigint, the line's position in the batch, from
               WITH ORDINALITY), id (text, NULL when missing), problem (text, NULL when the
               record can be written; otherwise the reason, starting with "with ...").
  candidates   one row per line without a problem: number, file, id, ordinal, provenance,
               visit, age_start (integer), age_end (integer), concept (never NULL: N/A when
               missing), status, relationship (text), value_numeric (numeric),
               value_operator (text), unit (text), and notes (text[]: things worth
               counting, e.g. "with no drug_concept (written as N/A)"; empty when none).
               A class without one of these columns gives a typed NULL (NULL::text).

Parameters every statement gets: %(release)s, %(lines)s (text[]), %(files)s (text[], each
line's file name without folders), %(conflicted)s (text[]), %(source_class)s and
%(age_start_slot)s.

Records with the same id
------------------------
Identical copies (the same values in the columns written) are written once, from the
first file read. When copies differ, every copy is skipped, as the SQL files do. Because
the files are read in batches, an earlier copy already written is deleted again when a
differing copy turns up, and its id is remembered (%(conflicted)s) so later copies are
skipped too. An id used by another class's row counts as a differing copy; that row stays.

Logic done in Python, not in SQL (review here)
----------------------------------------------
- Which files are read, and in what order (sources.py); streaming them in batches of
  --batch-size lines, a batch never spanning two studies.
- A batch the database rejects (a line that isn't JSON) is retried line by line, and the
  rejected lines are logged (common.insert_with_fallback).
- Remembering the ids whose copies differ, passed to each batch as %(conflicted)s.
- Logging the lines the statement reports as skipped, and counting what it reports.

Memory use does not depend on file size, only on the number of ids with differing copies.
"""

from __future__ import annotations

import logging
from collections import Counter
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
)
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import (
    DEFAULT_BATCH_SIZE,
    HM_INDEX_DB,
    ConnectionSettings,
)
from bdc_portal_db_loader.sources import find_class_files, read_lines, resolve_release

log = logging.getLogger(__name__)

TABLE = "event"
EXAMPLES = 5
CONFLICT_PROBLEM = "with different content in different records with the same id"

# ---------------------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------------------

HAS_PARTICIPANTS = "SELECT EXISTS (SELECT 1 FROM hm.participant_ordinal WHERE release = %(release)s)"

DELETE_CLASS = "DELETE FROM hm.event WHERE release = %(release)s AND source_class = %(source_class)s"

# The class-independent end of the statement: follows a class's head_sql (see the module
# docstring). Returns one row per line, plus one per earlier row deleted because its id
# turned out to have differing copies:
#   number, id, problem (why it was skipped), outcome ('written', 'duplicate', 'skipped',
#   'removed'), notes (for written and duplicate lines), removed_file.
EVENT_TAIL_SQL = r"""
-- What is compared between copies of an id: the columns written.
keyed AS (
  SELECT c.*,
         jsonb_build_array(%(source_class)s::text, c.provenance, c.ordinal, c.visit, c.age_start,
                           c.age_end, c.concept, c.status, c.relationship, c.value_numeric,
                           c.value_operator, c.unit) AS content
  FROM candidates AS c
),

-- Rows already in hm.event with the same ids (earlier batches, or another class).
existing AS (
  SELECT e.source_record_id AS id,
         jsonb_build_array(e.source_class, e.record_provenance, e.ordinal, e.visit_id, e.age_start_days,
                           e.age_end_days, e.concept, e.status, e.relationship, e.value_numeric,
                           e.value_operator, e.unit) AS content
  FROM hm.event AS e
  WHERE e.release = %(release)s
    AND e.source_record_id IN (SELECT id FROM keyed)
),

-- Ids with differing copies: within the batch, against an existing row, or found earlier.
conflicts AS (
  SELECT id FROM keyed GROUP BY id HAVING count(DISTINCT content) > 1
  UNION
  SELECT k.id FROM keyed AS k JOIN existing AS x USING (id) WHERE x.content <> k.content
  UNION
  SELECT id FROM keyed WHERE id = ANY (%(conflicted)s::text[])
),

-- An earlier copy of this class already written is taken out again.
removed AS (
  DELETE FROM hm.event AS e
  USING conflicts
  WHERE e.release          = %(release)s
    AND e.source_class     = %(source_class)s
    AND e.source_record_id = conflicts.id
  RETURNING e.source_record_id, e.source_file
),

-- One row per new id: its first line in the batch.
firsts AS (
  SELECT DISTINCT ON (k.id) k.*
  FROM keyed AS k
  WHERE k.id NOT IN (SELECT id FROM conflicts)
    AND k.id NOT IN (SELECT id FROM existing)
  ORDER BY k.id, k.number
),

written AS (                                         -- runs although nothing reads it
  INSERT INTO hm.event
         (release, source_record_id, source_class, source_file, record_provenance, ordinal, visit_id,
          age_start_days, age_end_days, age_start_slot, concept, status, relationship,
          value_numeric, value_operator, unit)
  SELECT %(release)s, id, %(source_class)s, file, provenance, ordinal, visit,
         age_start, age_end, %(age_start_slot)s, concept, status, relationship,
         value_numeric, value_operator, unit
  FROM firsts
  RETURNING source_record_id
),

outcomes AS (
  SELECT c.number,
         c.id,
         CASE WHEN c.problem IS NOT NULL THEN c.problem
              WHEN c.id IN (SELECT id FROM conflicts) THEN '""" + CONFLICT_PROBLEM + r"""'
         END AS problem,
         CASE WHEN c.problem IS NOT NULL OR c.id IN (SELECT id FROM conflicts) THEN 'skipped'
              WHEN f.number IS NOT NULL THEN 'written'
              ELSE 'duplicate'
         END AS outcome,
         k.notes
  FROM classified AS c
  LEFT JOIN keyed  AS k ON k.number = c.number
  LEFT JOIN firsts AS f ON f.number = c.number
)

SELECT number, id, problem, outcome,
       CASE WHEN outcome IN ('written', 'duplicate') THEN coalesce(notes, '{}') ELSE '{}' END AS notes,
       NULL::text AS removed_file
FROM outcomes
UNION ALL
SELECT NULL, source_record_id, '""" + CONFLICT_PROBLEM + r"""', 'removed', '{}', source_file
FROM removed
ORDER BY 1
"""

# What was written, per study (the participant's study).
STUDY_SUMMARY = """
SELECT po.research_study_id, count(*)
FROM hm.event AS e
JOIN hm.participant_ordinal AS po
  ON po.release = e.release
 AND po.ordinal = e.ordinal
WHERE e.release = %(release)s
  AND e.source_class = %(source_class)s
GROUP BY po.research_study_id
ORDER BY po.research_study_id
"""


# ---------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EventClass:
    """One BDC-HM class loaded into hm.event."""

    class_name: str        # e.g. "DrugExposure": the file name's class and hm.event.source_class
    age_start_slot: str    # hm.event.age_start_slot, e.g. "age_at_exposure_start"
    head_sql: str          # the class's CTEs, ending with classified and candidates

    @property
    def command(self) -> str:
        return "load-" + "".join("-" + c.lower() if c.isupper() else c for c in self.class_name).lstrip("-")

    @property
    def statement(self) -> str:
        return "WITH\n" + self.head_sql.rstrip().rstrip(",") + ",\n" + EVENT_TAIL_SQL


@dataclass
class EventCounts:
    lines: int = 0
    written: int = 0                 # rows in hm.event at the end, by the participant's study
    duplicates: int = 0              # identical copies of a record already written
    skipped: int = 0                 # records with a problem, or with differing copies
    removed: int = 0                 # earlier copies taken out when a differing copy turned up
    failed: int = 0                  # lines the database rejected (not JSON)
    notes: dict[str, int] = field(default_factory=dict)  # e.g. "with no drug_concept (written as N/A)"

    @property
    def failures(self) -> int:
        return self.skipped + self.removed + self.failed


@dataclass
class EventLoadResult:
    release: str
    class_name: str
    run_dir: Path
    replaced: int = 0
    studies: dict[str, EventCounts] = field(default_factory=dict)
    problems: dict[str, int] = field(default_factory=dict)
    failed_logs: dict[str, int] = field(default_factory=dict)

    @property
    def written(self) -> int:
        return sum(s.written for s in self.studies.values())

    @property
    def failures(self) -> int:
        return sum(s.failures for s in self.studies.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "class": self.class_name,
            "run_dir": str(self.run_dir),
            "written": self.written,
            "failures": self.failures,
            "replaced": self.replaced,
            "problems": self.problems,
            "studies": {name: asdict(c) for name, c in self.studies.items()},
            "failed_logs": self.failed_logs,
        }


class _Loader:
    """Sends one study's lines at a time, in batches, to the class's statement."""

    def __init__(self, conn: psycopg.Connection, event_class: EventClass, release: str, run_log: RunLog,
                 batch_size: int) -> None:
        self.conn = conn
        self.event_class = event_class
        self.release = release
        self.run_log = run_log
        self.batch_size = batch_size
        self.conflicted: set[str] = set()
        self.problems: Counter[str] = Counter()
        self.examples: dict[str, list[str]] = {}
        self.study = ""
        self.counts = EventCounts()
        self.pending: list[Line] = []

    def start(self, study: str, counts: EventCounts) -> None:
        self.flush()
        self.study, self.counts = study, counts

    def add(self, line: Line) -> None:
        self.counts.lines += 1
        self.pending.append(line)
        if len(self.pending) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        lines, self.pending = self.pending, []
        insert_with_fallback(self.conn, lines, self._insert, self._failed)

    def _insert(self, lines: Sequence[Line]) -> None:
        name = self.event_class.class_name
        params = {
            "release": self.release,
            "source_class": name,
            "age_start_slot": self.event_class.age_start_slot,
            "lines": [line.text for line in lines],
            "files": [line.file.path.name for line in lines],
            "conflicted": sorted(self.conflicted),
        }
        rows = self.conn.execute(self.event_class.statement, params).fetchall()
        # Only now, when the statement has succeeded: a batch that fails is retried.
        for number, record_id, problem, outcome, notes, removed_file in rows:
            if problem is not None:
                self._note_problem(problem, record_id)
            if outcome == "removed":
                self.counts.removed += 1
                self.conflicted.add(record_id)
                self.run_log.record_failure(HM_INDEX_DB, "hm", TABLE, {
                    "release": self.release, "class": name, "id": record_id, "file": removed_file,
                    "error": f"written earlier, then removed: {name} records {problem}", "sqlstate": None,
                })
                continue
            line = lines[number - 1]
            if outcome == "skipped":
                self.counts.skipped += 1
                if problem == CONFLICT_PROBLEM:
                    self.conflicted.add(record_id)
                log_line_failure(self.run_log, self.release, self.study, TABLE, line, {
                    "id": record_id, "error": f"skipped: {name} record {problem}", "sqlstate": None,
                })
            elif outcome == "duplicate":
                self.counts.duplicates += 1
            for note in notes:
                self.counts.notes[note] = self.counts.notes.get(note, 0) + 1

    def _note_problem(self, problem: str, record_id: str | None) -> None:
        self.problems[problem] += 1
        examples = self.examples.setdefault(problem, [])
        if record_id is not None and len(examples) < EXAMPLES and record_id not in examples:
            examples.append(record_id)

    def _failed(self, line: Line, e: psycopg.Error) -> None:
        self.counts.failed += 1
        self._note_problem("rejected by the database", None)
        log_line_failure(self.run_log, self.release, self.study, TABLE, line, error_details(e))


def load_events(
    event_class: EventClass,
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    command: str | None = None,
) -> EventLoadResult:
    """Load one class's files of the release in release_dir (its name is the folder's name)
    into hm.event, replacing that class's rows. Returns counts; skipped records are in the
    run folder."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    name = event_class.class_name
    source = resolve_release(release_dir)
    release = source.name
    params = {"release": release, "source_class": name}

    with RunLog(log_dir, command or event_class.command) as run_log:
        result = EventLoadResult(release=release, class_name=name, run_dir=run_log.dir)
        files = find_class_files(source, name)
        studies = sorted({f.study for f in files})
        if not files:
            log.warning("no %s files in %s: the release's %s rows will be removed and none written",
                        name, source.path, name)
        log.info(
            "loading %s from %d file(s) in %d stud(ies) of release %s as %s, batches of %d",
            name, len(files), len(studies), release, settings.describe(), batch_size,
        )

        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                lock_release(conn, release)
                (has_participants,) = conn.execute(HAS_PARTICIPANTS, params).fetchone()
                if not has_participants:
                    raise LoaderError(
                        f"release {release!r} has no participants in hm.participant_ordinal; "
                        "run load-participant first (nothing was written)"
                    )
                result.replaced = conn.execute(DELETE_CLASS, params).rowcount
                if result.replaced:
                    log.warning("release %s: replacing its %d %s rows of hm.event", release, result.replaced, name)

                loader = _Loader(conn, event_class, release, run_log, batch_size)
                for study in studies:
                    counts = result.studies[study] = EventCounts()
                    loader.start(study, counts)
                    for source in (f for f in files if f.study == study):
                        for line in read_lines(source.path):
                            loader.add(Line(source, line.line, line.text))
                    loader.flush()
                    log.info("%s: %d lines sent", study, counts.lines)

                for study, written in conn.execute(STUDY_SUMMARY, params):
                    result.studies.setdefault(study, EventCounts()).written = written

            result.problems = dict(loader.problems)
            for problem, n in sorted(loader.problems.items()):
                log.warning("skipped %d %s records %s (e.g. %s)", n, name, problem,
                            ", ".join(loader.examples.get(problem, [])) or "see the run folder")
            for study, counts in result.studies.items():
                notes = [f"{counts.duplicates} identical copies written once"] if counts.duplicates else []
                notes += [f"{n} {note}" for note, n in sorted(counts.notes.items())]
                log.info("%s: %d %s events written, %d skipped%s", study, counts.written, name,
                         counts.failures, "; " + "; ".join(notes) if notes else "")
            log.info("committed release %s: %d %s events, %d skipped, %d rows replaced",
                     release, result.written, name, result.failures, result.replaced)

        result.failed_logs = dict(run_log.failed_counts)
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
