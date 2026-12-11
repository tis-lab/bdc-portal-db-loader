"""db-setup: run metadata.sql and hm_index.sql into their databases.

The scripts are kept as they are in db/sql/setup and made safe to re-run when they are
read: top-level CREATE SCHEMA/TABLE/INDEX get IF NOT EXISTS, CREATE FUNCTION/VIEW become
CREATE OR REPLACE. Only statements starting at column 0 are changed, so the CREATE TABLE
inside hm.create_release_partitions' body is left alone. Any other top-level CREATE stops
the setup, so a new kind of statement in the scripts is noticed rather than failing on the
second run. Existing tables are not altered: a column added to a script reaches an existing
database only after db-clean.

Logic done in Python, not in SQL (review here)
----------------------------------------------
- The rewrite itself (_REWRITES): the scripts' SQL is otherwise run exactly as written.
- Which script runs in which database, and in what order (SCRIPTS).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.settings import HM_INDEX_DB, METADATA_DB, ConnectionSettings

log = logging.getLogger(__name__)

# Database and script, in the order they run.
SCRIPTS = ((METADATA_DB, "metadata.sql"), (HM_INDEX_DB, "hm_index.sql"))

_REWRITES = (
    (re.compile(r"^CREATE SCHEMA (?!IF NOT EXISTS )", re.MULTILINE), "CREATE SCHEMA IF NOT EXISTS "),
    (re.compile(r"^CREATE TABLE (?!IF NOT EXISTS )", re.MULTILINE), "CREATE TABLE IF NOT EXISTS "),
    (re.compile(r"^CREATE (UNIQUE )?INDEX (?!IF NOT EXISTS )", re.MULTILINE), r"CREATE \1INDEX IF NOT EXISTS "),
    (re.compile(r"^CREATE FUNCTION ", re.MULTILINE), "CREATE OR REPLACE FUNCTION "),
    (re.compile(r"^CREATE VIEW ", re.MULTILINE), "CREATE OR REPLACE VIEW "),
)
_GUARDED = re.compile(
    r"^CREATE (SCHEMA IF NOT EXISTS|TABLE IF NOT EXISTS|(UNIQUE )?INDEX IF NOT EXISTS|OR REPLACE) ", re.MULTILINE
)
_ANY_TOP_LEVEL_CREATE = re.compile(r"^CREATE\b.*$", re.MULTILINE)


def make_rerunnable(script: str, name: str = "script") -> str:
    """Return the script with its top-level CREATE statements made safe to re-run."""
    for pattern, replacement in _REWRITES:
        script = pattern.sub(replacement, script)
    unguarded = [m.group(0) for m in _ANY_TOP_LEVEL_CREATE.finditer(script) if not _GUARDED.match(m.group(0))]
    if unguarded:
        raise LoaderError(f"{name}: cannot make these statements safe to re-run: {unguarded}")
    return script


def setup(settings: ConnectionSettings, sql_dir: str | Path) -> list[str]:
    """Run the schema scripts, each in one transaction. Returns what ran."""
    sql_dir = Path(sql_dir)
    scripts = []
    for db, file_name in SCRIPTS:
        path = sql_dir / file_name
        if not path.is_file():
            raise LoaderError(f"setup script not found: {path} (set --sql-dir or BDC_SQL_DIR)")
        scripts.append((db, path, make_rerunnable(path.read_text(encoding="utf-8"), file_name)))

    done = []
    for db, path, script in scripts:
        log.info("running %s in %s as %s", path, db, settings.describe())
        with settings.connect(db) as conn:
            # No parameters: psycopg sends the script as one simple query, so it may hold many
            # statements and its % characters (format('%I')) are left alone.
            conn.execute(script)  # type: ignore[arg-type]  # a str read from a trusted file
            conn.commit()
        done.append(f"{path.name} -> {db}")
        log.info("%s done", path.name)
    return done
