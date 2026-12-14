"""db-truncate: delete every row of every table, in every schema of both databases.

DEVELOPMENT AND TEST ONLY. It empties the tables and keeps everything else: schemas,
tables, the release partitions of hm (empty), functions, roles and grants. That includes
hm.release_check, the permanent record of verified releases, and the access schema
(accounts, entitlements, the query ledger), which no load writes.

Who can run it: TRUNCATE needs the TRUNCATE privilege or ownership. The tables are owned
by bdc_dp_owner, and deploy_migrations' sessions in the two databases act as bdc_dp_owner,
so deploy_migrations (the default) can. rebuild_job can't: it has no TRUNCATE privilege on
any table, and no DELETE on hm.release_check or the access tables, by design.

How: for each database, the tables are listed (every ordinary or partitioned table that
isn't a partition, outside the system schemas; truncating a partitioned table empties its
partitions). The privileges are checked in both databases before anything is changed; a
table the role may not truncate stops the command, naming it. Then one TRUNCATE ...
RESTART IDENTITY per database, so foreign keys between the tables are no obstacle. Each
database is one transaction; the two commit separately (metadata first).

Logic done in Python, not in SQL: the order of the databases and the report.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg import sql

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.settings import DATABASES, ConnectionSettings

log = logging.getLogger(__name__)

DEFAULT_LOCK_TIMEOUT = "10s"

# Every table to empty, with its row count and whether this session may truncate it.
TABLES = """
SELECT n.nspname, c.relname, has_table_privilege(c.oid, 'TRUNCATE')
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND NOT c.relispartition
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_toast%'
  AND n.nspname NOT LIKE 'pg\\_temp%'
ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
"""


@dataclass
class TruncateReport:
    user: str
    rows: dict[str, dict[str, int]] = field(default_factory=dict)   # database -> "schema.table" -> rows deleted

    @property
    def tables(self) -> int:
        return sum(len(t) for t in self.rows.values())

    @property
    def deleted(self) -> int:
        return sum(sum(t.values()) for t in self.rows.values())

    def to_dict(self) -> dict[str, Any]:
        return {"user": self.user, "tables": self.tables, "rows_deleted": self.deleted, "rows": self.rows}


def _tables(conn: psycopg.Connection) -> list[tuple[str, str, bool]]:
    return conn.execute(TABLES).fetchall()


def truncate_all(settings: ConnectionSettings, *, lock_timeout: str = DEFAULT_LOCK_TIMEOUT) -> TruncateReport:
    """Empty every table of both databases. Checks first that the role may truncate all of
    them, and changes nothing otherwise."""
    report = TruncateReport(user=settings.user)

    # 1. Both databases checked before either is changed.
    missing = []
    for database in DATABASES:
        with settings.connect(database) as conn:
            for schema, table, allowed in _tables(conn):
                if not allowed:
                    missing.append(f"{database}: {schema}.{table}")
    if missing:
        raise LoaderError(
            f"{settings.user} may not truncate {len(missing)} table(s), so nothing was changed: "
            + ", ".join(missing)
            + ". Run db-truncate as deploy_migrations (the tables' owner role), the default."
        )

    # 2. One TRUNCATE per database.
    for database in DATABASES:
        with settings.connect(database) as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('lock_timeout', %s, true)", (lock_timeout,))
                tables = [(schema, table) for schema, table, _ in _tables(conn)]
                counts = {}
                for schema, table in tables:
                    (n,) = conn.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(
                        sql.Identifier(schema), sql.Identifier(table))).fetchone()
                    counts[f"{schema}.{table}"] = n
                if tables:
                    try:
                        conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY").format(
                            sql.SQL(", ").join(sql.Identifier(s, t) for s, t in tables)))
                    except psycopg.errors.LockNotAvailable as e:
                        raise LoaderError(
                            f"{database}: waited {lock_timeout} (--lock-timeout) for the tables and gave up: another "
                            f"session is using them (a load, the middleware, pgAdmin). Nothing was changed in "
                            f"{database}." + (" The databases before it were already emptied."
                                              if database != DATABASES[0] else "")
                        ) from e
            report.rows[database] = counts
            log.info("%s: emptied %d table(s), %d row(s)", database, len(counts), sum(counts.values()))
    return report
