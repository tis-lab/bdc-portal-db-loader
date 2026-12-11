"""Server-level setup: db-bootstrap and db-clean, Python versions of
db/sql/setup/bootstrap.sql and bootstrap-clean.sql, so neither needs psql. Keep them in
step with those files: the statements and their order are the same.

Both connect to the maintenance database as an administrator: a superuser, or a role with
CREATEROLE and CREATEDB. The statements that never change are the constants below.

Logic done in Python, not in SQL (review here)
----------------------------------------------
- The conditions bootstrap.sql expresses with psql's \\gexec: create a role or database only
  if it is missing, and grant a membership only if pg_has_role says it is missing.
- Setting the login roles' password (development), which bootstrap.sql leaves to the admin.
- db-clean runs every step on its own and turns a failure into a warning instead of
  stopping, and drops what each role owns in the maintenance database before dropping it.
- Whether login roles are dropped (bootstrap-clean.sql's drop_login_roles).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.settings import (
    DATABASES,
    HM_INDEX_DB,
    LOGIN_ROLES,
    MAINTENANCE_DB,
    METADATA_DB,
    OWNER_ROLE,
    ROLES,
    ConnectionSettings,
)

log = logging.getLogger(__name__)

API_ROLES = ("api_search", "api_counting", "api_public")

# bootstrap.sql's statements that need no condition, in its order.
_FIXED_ROLE_STATEMENTS = (
    f"ALTER ROLE {OWNER_ROLE} NOLOGIN",
    "ALTER ROLE api_search    NOLOGIN CONNECTION LIMIT -1",
    "ALTER ROLE api_counting  NOLOGIN CONNECTION LIMIT -1",
    "ALTER ROLE api_public    NOLOGIN CONNECTION LIMIT -1",
    "ALTER ROLE middleware NOINHERIT",
    "ALTER ROLE middleware    CONNECTION LIMIT 100",
    "ALTER ROLE clearinghouse CONNECTION LIMIT 5",
    "ALTER ROLE rebuild_job   CONNECTION LIMIT 10",
    "ALTER ROLE clearinghouse SET statement_timeout = '10s'",
    "ALTER ROLE api_public    SET statement_timeout = '2s'",
    "ALTER ROLE api_search    SET statement_timeout = '5s'",
    "ALTER ROLE api_counting  SET statement_timeout = '30s'",
)

_FIXED_DATABASE_STATEMENTS = (
    f"ALTER DATABASE {METADATA_DB} OWNER TO {OWNER_ROLE}",
    f"ALTER DATABASE {HM_INDEX_DB} OWNER TO {OWNER_ROLE}",
    f"REVOKE ALL ON DATABASE {METADATA_DB}, {HM_INDEX_DB} FROM PUBLIC",
    (
        f"GRANT CONNECT ON DATABASE {METADATA_DB} TO deploy_migrations, rebuild_job, middleware, "
        "api_search, api_counting, api_public, clearinghouse"
    ),
    (
        f"GRANT CONNECT ON DATABASE {HM_INDEX_DB} TO deploy_migrations, rebuild_job, middleware, "
        "api_counting, api_public"
    ),
    f"REVOKE CONNECT ON DATABASE {HM_INDEX_DB} FROM api_search, clearinghouse",
    f"ALTER ROLE deploy_migrations IN DATABASE {METADATA_DB} SET role = '{OWNER_ROLE}'",
    f"ALTER ROLE deploy_migrations IN DATABASE {HM_INDEX_DB} SET role = '{OWNER_ROLE}'",
)


@dataclass
class StepReport:
    done: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"done": self.done, "warnings": self.warnings}


def _require_pg16(conn: psycopg.Connection) -> None:
    if conn.info.server_version < 160000:
        raise LoaderError(f"PostgreSQL 16 or later is required; this server is {conn.info.server_version}")


def _scalar(conn: psycopg.Connection, query, params=None):
    row = conn.execute(query, params).fetchone()
    return None if row is None else row[0]


def _has_role(conn: psycopg.Connection, member: str, role: str, privilege: str) -> bool:
    return bool(_scalar(conn, "SELECT pg_catalog.pg_has_role(%s, %s, %s)", (member, role, privilege)))


def _role_exists(conn: psycopg.Connection, name: str) -> bool:
    return bool(_scalar(conn, "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (name,)))


def _is_superuser(conn: psycopg.Connection) -> bool:
    return bool(_scalar(conn, "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = CURRENT_USER"))


def _grant_owner_to_current_user(conn: psycopg.Connection, report: StepReport) -> None:
    """A non-superuser administrator must be a member of the owner to create or drop its databases."""
    if _is_superuser(conn):
        return
    if _has_role(conn, conn.info.user, OWNER_ROLE, "USAGE") and _has_role(conn, conn.info.user, OWNER_ROLE, "SET"):
        return
    conn.execute(f"GRANT {OWNER_ROLE} TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
    report.done.append(f"granted {OWNER_ROLE} to {conn.info.user}")


def bootstrap(admin: ConnectionSettings, role_password: str | None) -> StepReport:
    """Create the roles and the two databases, as bootstrap.sql does. Safe to re-run.

    role_password: when given, set it as the password of every login role (development);
    pass None to leave passwords alone (e.g. Entra-managed roles on Azure).
    """
    report = StepReport()
    log.info("bootstrapping as %s", admin.describe())
    with admin.connect(MAINTENANCE_DB, autocommit=True) as conn:
        _require_pg16(conn)

        for name, login in ROLES:
            if not _role_exists(conn, name):
                conn.execute(
                    sql.SQL("CREATE ROLE {} {}").format(sql.Identifier(name), sql.SQL("LOGIN" if login else "NOLOGIN"))
                )
                report.done.append(f"created role {name}")

        for statement in _FIXED_ROLE_STATEMENTS:
            conn.execute(statement)

        # middleware may SET ROLE to each api_* role but never inherits their privileges.
        for role in API_ROLES:
            if not _has_role(conn, "middleware", role, "SET") or _has_role(conn, "middleware", role, "USAGE"):
                conn.execute(
                    sql.SQL("GRANT {} TO middleware WITH INHERIT FALSE, SET TRUE").format(sql.Identifier(role))
                )
                report.done.append(f"granted {role} to middleware")

        # deploy_migrations acts as the owner.
        if not (
            _has_role(conn, "deploy_migrations", OWNER_ROLE, "USAGE")
            and _has_role(conn, "deploy_migrations", OWNER_ROLE, "SET")
        ):
            conn.execute(f"GRANT {OWNER_ROLE} TO deploy_migrations WITH INHERIT TRUE, SET TRUE")
            report.done.append(f"granted {OWNER_ROLE} to deploy_migrations")

        _grant_owner_to_current_user(conn, report)

        for db in DATABASES:
            if not _scalar(conn, "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s", (db,)):
                conn.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(db), sql.Identifier(OWNER_ROLE))
                )
                report.done.append(f"created database {db}")

        for statement in _FIXED_DATABASE_STATEMENTS:
            conn.execute(statement)

        if role_password is not None:
            for role in LOGIN_ROLES:
                conn.execute(
                    sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(role_password))
                )
            report.done.append(f"set the password of {', '.join(LOGIN_ROLES)}")

    for line in report.done:
        log.info("%s", line)
    log.info("bootstrap complete")
    return report


def clean(admin: ConnectionSettings, *, drop_login_roles: bool = True) -> StepReport:
    """Drop what bootstrap creates, as bootstrap-clean.sql does. DEVELOPMENT AND TEST ONLY.

    Every step is attempted on its own: a step that fails (e.g. for lack of permission) is
    reported as a warning and the rest still run.
    """
    report = StepReport()
    log.info("cleaning as %s", admin.describe())

    with admin.connect(MAINTENANCE_DB, autocommit=True) as conn:
        _require_pg16(conn)

        def attempt(description: str, statement) -> None:
            try:
                conn.execute(statement)
                report.done.append(description)
                log.info("%s", description)
            except psycopg.Error as e:
                message = f"{description}: failed: {str(e).strip()}"
                report.warnings.append(message)
                log.warning("%s", message)

        if _role_exists(conn, OWNER_ROLE):
            try:
                _grant_owner_to_current_user(conn, report)
            except psycopg.Error as e:
                report.warnings.append(f"could not grant {OWNER_ROLE} to {conn.info.user}: {str(e).strip()}")

        for db in DATABASES:
            # WITH (FORCE) ends the sessions connected to it first.
            attempt(f"dropped database {db}", sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db)))

        # As in bootstrap-clean.sql: every role but the owner goes only with drop_login_roles
        # (dropping a login role loses its password or Entra mapping); the owner goes last.
        roles = [r for r, _ in ROLES if r != OWNER_ROLE] if drop_login_roles else []
        roles.append(OWNER_ROLE)

        for role in roles:
            if not _role_exists(conn, role):
                continue
            # Objects and grants the role holds in the maintenance database would block DROP ROLE.
            attempt(f"dropped objects owned by {role} in {MAINTENANCE_DB}", sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            attempt(f"dropped role {role}", sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))

    log.info("clean complete with %d warning(s)", len(report.warnings))
    return report
