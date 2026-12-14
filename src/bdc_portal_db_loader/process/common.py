"""What the process-* commands share: settings, notices and result sets.

The SQL files in db/sql/synthetic take their inputs as session settings (SET synthetic.x),
report through RAISE NOTICE, and return result sets. The commands do the same: the
settings are set with set_config(..., true), local to the command's transaction; notices
are logged; result sets are returned (and printed by the CLI).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import psycopg

from bdc_portal_db_loader.errors import LoaderError

log = logging.getLogger(__name__)

# The settings the SQL files read. The noise key is never logged.
SECRET_SETTINGS = frozenset({"synthetic.noise_key"})


def set_local(conn: psycopg.Connection, settings: dict[str, str | None]) -> None:
    """SET LOCAL for each setting that has a value (None leaves it unset, as the SQL files
    expect when an input wasn't given: their own checks then report it)."""
    for name, value in settings.items():
        if value is None:
            continue
        conn.execute("SELECT set_config(%s, %s, true)", (name, value))
        log.debug("set %s = %s", name, "(hidden)" if name in SECRET_SETTINGS else value)


# The loaders' CURIE pattern (01_refresh_index.sql's synthetic.extra_terms check).
_CURIE = re.compile(r"[A-Za-z][A-Za-z0-9._-]*:[^\s|*?]+")

OBSERVED_CONCEPTS = """
SELECT DISTINCT concept FROM hm.event
WHERE release=%(release)s AND concept IS NOT NULL AND concept<>'N/A' ORDER BY concept
"""


def parse_extra_terms(text: str | None) -> list[str]:
    """The comma-separated CURIEs of --extra-terms / synthetic.extra_terms, sorted and without
    duplicates; LoaderError if one is not a CURIE. None or an empty string is no extra terms."""
    terms = sorted({t.strip() for t in (text or "").split(",") if t.strip()})
    for term in terms:
        if not _CURIE.fullmatch(term):
            raise LoaderError(f"--extra-terms must be comma-separated CURIEs, such as MONDO:0005015; got {term!r}")
    return terms


def public_terms(conn: psycopg.Connection, release: str, extra_terms: list[str]) -> list[str]:
    """The terms a release publishes: its observed concepts (those in hm.event) plus the extra
    terms. hm.term_closure may hold many more ancestors; they are used to find descendants but
    are not public terms. The same set as the DO block's public_terms in 01_refresh_index.sql."""
    observed = [row[0] for row in conn.execute(OBSERVED_CONCEPTS, {"release": release}).fetchall()]
    return sorted(set(observed) | set(extra_terms))


def capture_notices(conn: psycopg.Connection, step: str) -> list[str]:
    """Log the connection's notices (RAISE NOTICE/WARNING) and collect them, in order."""
    notices: list[str] = []

    def handle(diag: psycopg.errors.Diagnostic) -> None:
        message = diag.message_primary or ""
        notices.append(message)
        level = logging.WARNING if (diag.severity_nonlocalized or diag.severity) == "WARNING" else logging.INFO
        log.log(level, "%s: %s", step, message)

    conn.add_notice_handler(handle)
    return notices


@dataclass
class ResultSet:
    """One result set of a SQL file, as a title, column names and rows."""

    title: str
    columns: list[str]
    rows: list[tuple[Any, ...]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "columns": self.columns, "rows": [list(r) for r in self.rows]}


def fetch(conn: psycopg.Connection, title: str, sql: str, params: dict[str, Any] | None = None) -> ResultSet:
    cur = conn.execute(sql, params)
    columns = [d.name for d in cur.description or []]
    rows = cur.fetchall() if cur.description else []
    log.info("%s: %d row(s)", title, len(rows))
    return ResultSet(title, columns, rows)


def sql_file_statements(text: str) -> list[str]:
    """The top-level statements of a SQL file, without comments, for comparing the embedded
    SQL with the file in tests. Only for files without semicolons inside strings or bodies."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("--")]
    return [" ".join(s.split()) for s in "\n".join(lines).split(";") if s.strip()]


# ---------------------------------------------------------------------------------------
# The core fingerprint, streamed
# ---------------------------------------------------------------------------------------

# The tables and orders of 01_refresh_index.sql's core snapshot, in the order of the keys in
# the snapshot's jsonb text (jsonb orders object keys by length, then bytes).
CORE_TABLES = (
    ("event", 'ORDER BY source_record_id COLLATE "C"'),
    ("release_check", 'ORDER BY check_name COLLATE "C"'),
    ("participant_ordinal", "ORDER BY ordinal"),
    ("participant_attribute", "ORDER BY ordinal"),
)
FINGERPRINT_CHUNK = 2000


def core_fingerprint(conn: psycopg.Connection, release: str) -> tuple[str, dict[str, int]]:
    """01_refresh_index.sql's core fingerprint, without building the snapshot on the server.

    The file builds one jsonb object of the release's participant_ordinal,
    participant_attribute, event and release_check rows (jsonb_object_agg of jsonb_agg of
    to_jsonb(row)) and hashes its text: on V2 that takes the server process to almost 900 MB,
    which a small server answers by killing it. Here each row's to_jsonb(row)::text is
    streamed through a server-side cursor, FINGERPRINT_CHUNK rows at a time, and the same text
    ('{"event": [row, row], "release_check": [...], ...}') is hashed as it arrives. Same
    fingerprint; the server holds one chunk (and the sort, which spills to disk past work_mem).
    Must run inside a transaction. Returns the fingerprint and the row count per table."""
    import hashlib

    from psycopg import sql as pgsql

    digest = hashlib.sha256()
    counts: dict[str, int] = {}
    digest.update(b"{")
    for index, (table, order) in enumerate(CORE_TABLES):
        digest.update((", " if index else "") .encode() + f'"{table}": ['.encode())
        query = pgsql.SQL("SELECT to_jsonb(t)::text FROM hm.{} t WHERE release = %s " + order).format(
            pgsql.Identifier(table))
        n = 0
        with conn.cursor(name=f"core_{table}") as cur:
            cur.itersize = FINGERPRINT_CHUNK
            cur.execute(query, (release,))
            for (text,) in cur:
                digest.update(((", " if n else "") + text).encode("utf-8"))
                n += 1
        digest.update(b"]")
        counts[table] = n
    digest.update(b"}")
    return digest.hexdigest(), counts
