"""Helpers every load command uses: the release lock, starting a release over, and
inserting a batch with a fallback to one row at a time.

SQL statements are the constants below. Logic done in Python, not in SQL:

- Batches and the row-by-row fallback (insert_with_fallback). A load runs in one
  transaction. Each batch is inserted inside a savepoint. When the batch fails, its rows
  are retried one by one, each in its own savepoint, and the rows the database rejects
  are passed to on_failure to be logged. A lost connection or cancelled statement
  (OperationalError, InterfaceError) is not a record failure: it is re-raised, and the
  whole transaction rolls back.
- Turning RELEASE_CONTENTS' rows into the description that is logged and returned.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import psycopg

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB
from bdc_portal_db_loader.sources import SourceFile

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------------------

# One load of a release at a time. The lock is released when the transaction ends; a
# second load gets false at once instead of waiting.
LOCK_RELEASE = """
SELECT pg_try_advisory_xact_lock(
         hashtextextended('bdc_portal_db_loader:release:' || %(release)s, 0)
       ) AS locked
"""

# Which hm tables hold rows of the release, without counting them (counting a large
# partition is slow): EXISTS for each table hm.create_release_partitions manages, plus
# the planner's row estimate for its partition (-1 until the partition is analyzed).
RELEASE_CONTENTS = """
WITH has_rows (table_name, has_rows) AS (
  VALUES
    ('participant_ordinal',   EXISTS (SELECT 1 FROM hm.participant_ordinal   WHERE release = %(release)s)),
    ('participant_attribute', EXISTS (SELECT 1 FROM hm.participant_attribute WHERE release = %(release)s)),
    ('study_baseline',        EXISTS (SELECT 1 FROM hm.study_baseline        WHERE release = %(release)s)),
    ('group_range',           EXISTS (SELECT 1 FROM hm.group_range           WHERE release = %(release)s)),
    ('event',                 EXISTS (SELECT 1 FROM hm.event                 WHERE release = %(release)s)),
    ('term_closure',          EXISTS (SELECT 1 FROM hm.term_closure          WHERE release = %(release)s)),
    ('term_member',           EXISTS (SELECT 1 FROM hm.term_member           WHERE release = %(release)s)),
    ('public_summary',        EXISTS (SELECT 1 FROM hm.public_summary        WHERE release = %(release)s))
),
estimate (table_name, row_estimate) AS (
  SELECT parent.relname, part.reltuples
  FROM pg_catalog.pg_inherits AS i
  JOIN pg_catalog.pg_class     AS part   ON part.oid   = i.inhrelid
  JOIN pg_catalog.pg_class     AS parent ON parent.oid = i.inhparent
  JOIN pg_catalog.pg_namespace AS n      ON n.oid      = parent.relnamespace
  WHERE n.nspname = 'hm'
    AND pg_catalog.pg_get_expr(part.relpartbound, part.oid)
        = pg_catalog.format('FOR VALUES IN (%%L)', %(release)s::text)
)
SELECT h.table_name, e.row_estimate
FROM has_rows AS h
LEFT JOIN estimate AS e USING (table_name)
WHERE h.has_rows
ORDER BY h.table_name
"""

# Starting a release over: drop all its hm partitions, then create them empty. Both
# functions are defined in hm_index.sql and run with the owner's rights.
RETIRE_RELEASE_PARTITIONS = "SELECT hm.retire_release_partitions(%(release)s)"
CREATE_RELEASE_PARTITIONS = "SELECT hm.create_release_partitions(%(release)s)"


# ---------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------


def lock_release(conn: psycopg.Connection, release: str) -> None:
    """Take the release's lock for the current transaction, or fail if another load holds it."""
    (locked,) = conn.execute(LOCK_RELEASE, {"release": release}).fetchone()
    if not locked:
        raise LoaderError(f"another load of release {release!r} is running; try again when it has finished")


def release_contents(conn: psycopg.Connection, release: str) -> dict[str, str]:
    """The release's non-empty hm tables, each with a row estimate or "has rows"."""
    rows = conn.execute(RELEASE_CONTENTS, {"release": release}).fetchall()
    return {table: f"about {int(estimate)} rows" if estimate and estimate > 0 else "has rows" for table, estimate in rows}


def reset_release(conn: psycopg.Connection, release: str) -> dict[str, str]:
    """Drop every hm partition of the release and create them again, empty. Returns what was dropped."""
    dropped = release_contents(conn, release)
    if dropped:
        log.warning(
            "release %s is already loaded; dropping all of it: %s",
            release,
            ", ".join(f"hm.{t} ({d})" for t, d in dropped.items()),
        )
    conn.execute(RETIRE_RELEASE_PARTITIONS, {"release": release})
    conn.execute(CREATE_RELEASE_PARTITIONS, {"release": release})
    return dropped


def insert_with_fallback[T](
    conn: psycopg.Connection,
    rows: Sequence[T],
    insert: Callable[[Sequence[T]], None],
    on_failure: Callable[[T, psycopg.Error], None],
) -> list[T]:
    """Insert rows as one batch; if that fails, one at a time. Returns the rows inserted.

    insert is called with the whole batch, then, if that fails, with each row alone. It
    may raise psycopg.Error itself (e.g. on an unexpected row count) to reject a batch or row.
    """
    if not rows:
        return []
    try:
        with conn.transaction():
            insert(rows)
        return list(rows)
    except (psycopg.OperationalError, psycopg.InterfaceError):
        raise
    except psycopg.Error as e:
        log.info("batch of %d rows failed (%s); retrying row by row", len(rows), _first_line(e))

    inserted = []
    for row in rows:
        try:
            with conn.transaction():
                insert([row])
            inserted.append(row)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            raise
        except psycopg.Error as e:
            on_failure(row, e)
    return inserted


def error_details(e: psycopg.Error) -> dict[str, str | None]:
    return {"error": str(e).strip(), "sqlstate": e.sqlstate}


@dataclass(frozen=True)
class Line:
    """One source line on its way to the database, with where it came from."""

    file: SourceFile
    number: int
    text: str


def log_line_failure(run_log: RunLog, release: str, study: str, table: str, line: Line,
                     details: dict[str, Any]) -> None:
    """Log a rejected line to the run folder's <table>.failed.jsonl of bdc_dp_hm_index.hm."""
    run_log.record_failure(
        HM_INDEX_DB,
        "hm",
        table,
        {
            "release": release,
            "study": study,
            "class": line.file.class_name,
            "file": str(line.file.path),
            "line": line.number,
            **details,
            "text": line.text,
        },
    )


def _first_line(e: Exception) -> str:
    return str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
