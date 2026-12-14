"""load-term-closure: load a release's term closure into hm.term_closure and catalog.term_closure.

The closure is a CSV (columns release, ancestor, descendant) built elsewhere, for example by
scripts/build_term_closure.py of bdc-dp-middleware from a pinned Monarch KG release. This
command needs the databases and the file only; it never reaches the KG.

What it does, for the release in --release (its folder name must match the CSV's release):

1. Checks the file: one release, every CURIE well formed. Nothing is touched if it isn't.
2. Checks both databases before changing either: the release's hm.term_closure partition exists
   (hm.create_release_partitions, done by load-participant) and catalog.release has the release
   (process-02-refresh-catalog creates it).
3. Adds the rows that are missing to hm.term_closure (bdc_dp_hm_index) and to
   catalog.term_closure (bdc_dp_metadata), each in one transaction under the release lock.
   Existing rows are left alone and nothing is deleted, so it can be re-run.
4. Fails (and rolls that database back) if a table has fewer rows for the release afterwards
   than the file has.
5. With --kg-version, records the KG release in catalog.release.kg_version.

With --sql-out DIR it does none of that: it writes load_term_closure_hm.sql and
load_term_closure_catalog.sql, the same load as SQL to run by hand in each database.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.common import lock_release
from bdc_portal_db_loader.process.common import set_local
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, METADATA_DB, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

COMMAND = "load-term-closure"
DEFAULT_LOCK_TIMEOUT = "10s"
BATCH = 5000        # rows per INSERT when loading directly
SQL_BATCH = 1000    # rows per VALUES list in the generated SQL

# A CURIE as the loaders accept it, without a single quote (the generated SQL quotes values).
_CURIE = re.compile(r"[A-Za-z][A-Za-z0-9._-]*:[^\s|*?']+")
_RELEASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}")
_KG_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")

# The table of each database. Not user input: these are formatted into the SQL.
TABLES = {"hm": "hm.term_closure", "catalog": "catalog.term_closure"}
DATABASES = {"hm": HM_INDEX_DB, "catalog": METADATA_DB}

INSERT_ROWS = """
INSERT INTO {table}(release, ancestor, descendant)
SELECT %(release)s, t.a, t.d FROM unnest(%(ancestors)s::text[], %(descendants)s::text[]) AS t(a, d)
ON CONFLICT DO NOTHING
"""


def partition_name(release: str) -> str:
    """The hm.term_closure partition of a release, as hm.release_suffix names it."""
    return "term_closure_r" + re.sub(r"[^0-9a-z]", "_", release.lower())


def check_kg_version(kg_version: str | None) -> str | None:
    if kg_version is not None and not _KG_VERSION.fullmatch(kg_version):
        raise LoaderError(f"--kg-version must be letters, digits, '.', '_' or '-' (1-40 characters); got {kg_version!r}")
    return kg_version


def read_closure(path: str | Path) -> tuple[str, list[tuple[str, str]]]:
    """(release, sorted unique (ancestor, descendant) rows) of a closure CSV. LoaderError if the
    file can't be used: wrong header, no rows, more than one release, or a malformed value."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            header = [h.strip().lower() for h in (reader.fieldnames or [])]
            if header != ["release", "ancestor", "descendant"]:
                raise LoaderError(f"{path}: the header must be release,ancestor,descendant; got {','.join(header)}")
            releases: set[str] = set()
            rows: set[tuple[str, str]] = set()
            for number, row in enumerate(reader, start=2):
                release, ancestor, descendant = (str(row[k] or "").strip() for k in ("release", "ancestor", "descendant"))
                if not _RELEASE.fullmatch(release):
                    raise LoaderError(f"{path}, line {number}: invalid release {release!r}")
                for curie in (ancestor, descendant):
                    if not _CURIE.fullmatch(curie):
                        raise LoaderError(f"{path}, line {number}: invalid CURIE {curie!r}")
                releases.add(release)
                rows.add((ancestor, descendant))
    except OSError as e:
        raise LoaderError(f"cannot read {path}: {e}") from e
    if not rows:
        raise LoaderError(f"{path} has no rows")
    if len(releases) != 1:
        raise LoaderError(f"{path} must hold exactly one release; found {sorted(releases)}")
    return releases.pop(), sorted(rows)


# ---------------------------------------------------------------------------------------
# Direct load
# ---------------------------------------------------------------------------------------


@dataclass
class TermClosureResult:
    release: str
    run_dir: Path | None
    rows_in_file: int = 0
    hm_added: int = 0
    hm_total: int = 0
    catalog_added: int = 0
    catalog_total: int = 0
    kg_version: str | None = None

    def summary(self) -> str:
        text = (f"{self.rows_in_file} closure rows in the file; hm.term_closure +{self.hm_added} "
                f"({self.hm_total} now), catalog.term_closure +{self.catalog_added} ({self.catalog_total} now)")
        return text + (f"; kg_version {self.kg_version}" if self.kg_version else "")

    def to_dict(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Path) else v) for k, v in self.__dict__.items()}


def _add_rows(conn: psycopg.Connection, target: str, release: str, rows: list[tuple[str, str]]) -> int:
    """Insert the rows that are missing; returns how many were added."""
    sql = INSERT_ROWS.format(table=TABLES[target])
    added = 0
    for start in range(0, len(rows), BATCH):
        batch = rows[start:start + BATCH]
        cur = conn.execute(sql, {"release": release, "ancestors": [a for a, _ in batch],
                                 "descendants": [d for _, d in batch]})
        added += cur.rowcount
    return added


def _count(conn: psycopg.Connection, target: str, release: str) -> int:
    (total,) = conn.execute(f"SELECT count(*) FROM {TABLES[target]} WHERE release = %(release)s",
                            {"release": release}).fetchone()
    return total


def _preflight(settings: ConnectionSettings, release: str) -> None:
    """Both databases' preconditions, read-only, before anything is written."""
    with settings.connect(HM_INDEX_DB) as conn:
        (partition,) = conn.execute("SELECT to_regclass(%(name)s)", {"name": f"hm.{partition_name(release)}"}).fetchone()
        if partition is None:
            raise LoaderError(
                f"hm.{partition_name(release)} does not exist: release {release} has no hm partitions. Run "
                "load-all (or load-participant) for it first. Nothing was changed.")
    with settings.connect(METADATA_DB) as conn:
        found = conn.execute("SELECT 1 FROM catalog.release WHERE release = %(release)s", {"release": release}).fetchone()
        if found is None:
            raise LoaderError(
                f"release {release} is not in catalog.release in {METADATA_DB}. Run process-refresh (or "
                "process-02-refresh-catalog) first, which creates it. Nothing was changed.")


def load_term_closure(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    closure: str | Path,
    kg_version: str | None = None,
    lock_timeout: str = DEFAULT_LOCK_TIMEOUT,
    command: str = COMMAND,
) -> TermClosureResult:
    """Load the closure CSV into both databases for the release in release_dir (its name is the
    folder's name). Adds missing rows only; safe to re-run."""
    release = resolve_release(release_dir).name
    kg_version = check_kg_version(kg_version)
    file_release, rows = read_closure(closure)
    if file_release != release:
        raise LoaderError(f"{closure} is for release {file_release!r}, but --release names {release!r}")
    with RunLog(log_dir, command) as run_log:
        result = TermClosureResult(release=release, run_dir=run_log.dir, rows_in_file=len(rows), kg_version=kg_version)
        log.info("%s for release %s: %d rows from %s, as %s", COMMAND, release, len(rows), closure, settings.describe())
        _preflight(settings, release)

        for target in ("hm", "catalog"):
            with settings.connect(DATABASES[target]) as conn:
                with conn.transaction():
                    lock_release(conn, release)
                    set_local(conn, {"lock_timeout": lock_timeout})
                    added = _add_rows(conn, target, release, rows)
                    total = _count(conn, target, release)
                    if total < len(rows):
                        raise LoaderError(f"{TABLES[target]} has {total} rows for {release} after the load but the file "
                                          f"has {len(rows)}; rolled back")
                    if target == "catalog" and kg_version:
                        conn.execute("UPDATE catalog.release SET kg_version = %(kg)s WHERE release = %(release)s",
                                     {"kg": kg_version, "release": release})
            log.info("%s: %d rows in the file, %d added, %d already present; %d rows now for release %s",
                     TABLES[target], len(rows), added, len(rows) - added, total, release)
            setattr(result, f"{target}_added", added)
            setattr(result, f"{target}_total", total)

        log.info("release %s: %s", release, result.summary())
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result


# ---------------------------------------------------------------------------------------
# SQL export (--sql-out)
# ---------------------------------------------------------------------------------------


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_sql(target: str, release: str, rows: list[tuple[str, str]]) -> str:
    """The load as SQL for one database ('hm' or 'catalog'), to run by hand."""
    table, database = TABLES[target], DATABASES[target]
    if target == "hm":
        precheck = (
            f"  IF to_regclass('hm.{partition_name(release)}') IS NULL THEN\n"
            "    RAISE EXCEPTION 'No hm.term_closure partition for release %; run load-all first',r;\n"
            "  END IF;\n")
    else:
        precheck = (
            "  IF NOT EXISTS (SELECT FROM catalog.release WHERE release=r) THEN\n"
            "    RAISE EXCEPTION 'Release % is not in catalog.release; run process-refresh first',r;\n"
            "  END IF;\n")
    batches = [rows[i:i + SQL_BATCH] for i in range(0, len(rows), SQL_BATCH)]
    body = ""
    for number, batch in enumerate(batches, start=1):
        values = ",\n".join(f"    ({_quote(a)},{_quote(d)})" for a, d in batch)
        body += (
            f"  -- batch {number} of {len(batches)}\n"
            f"  WITH v(a,d) AS (VALUES\n{values}\n  ), ins AS (\n"
            f"    INSERT INTO {table}(release,ancestor,descendant) SELECT r,a,d FROM v ON CONFLICT DO NOTHING RETURNING 1\n"
            "  ) SELECT (SELECT count(*) FROM ins) INTO added;\n"
            "  total_added:=total_added+added;\n")
    return f"""-- Generated by: db-loader load-term-closure --sql-out. Do not edit; regenerate from the CSV.
-- Loads {len(rows)} closure rows for release {release} into {table}.
-- Run in {database} as rebuild_job or the owner, after:
--   SET synthetic.confirm = 'true';
-- Safe to re-run: missing rows are added, existing rows are left alone, nothing is deleted.
-- Run ROLLBACK first if an earlier transaction failed.
BEGIN;
SET LOCAL lock_timeout = '10s';
DO $load$
DECLARE
  r constant text := {_quote(release)};
  expected constant integer := {len(rows)};
  added integer; total_added integer := 0; present integer;
BEGIN
  IF current_setting('synthetic.confirm',true) IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'Set synthetic.confirm=true to load the closure for %',r;
  END IF;
  IF current_database() <> '{database}' THEN
    RAISE EXCEPTION 'This file loads {table}: run it in {database}, not in %',current_database();
  END IF;
{precheck}{body}  SELECT count(*) INTO present FROM {table} WHERE release=r;
  IF present < expected THEN
    RAISE EXCEPTION '{table} has % rows for %, expected at least %; rolling back',present,r,expected;
  END IF;
  RAISE NOTICE '{table}: % rows in the file, % added, % already present; % rows now for release %',
    expected,total_added,expected-total_added,present,r;
END
$load$;
COMMIT;
SELECT count(*) AS {table.replace('.', '_')}_rows FROM {table} WHERE release={_quote(release)};
"""


def write_sql_files(release_dir: str | Path, closure: str | Path, out_dir: str | Path) -> list[Path]:
    """Write load_term_closure_hm.sql and load_term_closure_catalog.sql; connects to nothing."""
    release = resolve_release(release_dir).name
    file_release, rows = read_closure(closure)
    if file_release != release:
        raise LoaderError(f"{closure} is for release {file_release!r}, but --release names {release!r}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for target in ("hm", "catalog"):
        path = out / f"load_term_closure_{target}.sql"
        path.write_text(render_sql(target, release, rows), encoding="utf-8", newline="\n")
        log.info("wrote %s (%d rows, release %s)", path, len(rows), release)
        paths.append(path)
    return paths
