"""Connection settings, defaults and the fixed names the setup SQL relies on.

The library takes explicit values: it never reads the environment itself. The CLI resolves
options from the command line, then the environment, then the defaults below; an Azure
Function can do the same from its app settings.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

import psycopg

log = logging.getLogger(__name__)

# Defaults used when neither an option nor an environment variable gives a value.
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 5431
DEFAULT_ADMIN_USER = "postgres"
DEFAULT_PASSWORD = "postgres"  # development only: bootstrap gives the login roles this too
DEFAULT_SETUP_USER = "deploy_migrations"
DEFAULT_LOAD_USER = "rebuild_job"
DEFAULT_SQL_DIR = "db/sql/setup"
DEFAULT_LOG_DIR = "logs"
DEFAULT_BATCH_SIZE = 1000

# Fixed by db/sql/setup: bootstrap.sql creates these, hm_index.sql names bdc_dp_hm_index.
MAINTENANCE_DB = "postgres"
METADATA_DB = "bdc_dp_metadata"
HM_INDEX_DB = "bdc_dp_hm_index"
DATABASES = (METADATA_DB, HM_INDEX_DB)

OWNER_ROLE = "bdc_dp_owner"
# (role, can log in), in the order bootstrap.sql creates them.
ROLES = (
    (OWNER_ROLE, False),
    ("deploy_migrations", True),
    ("rebuild_job", True),
    ("middleware", True),
    ("api_search", False),
    ("api_counting", False),
    ("api_public", False),
    ("clearinghouse", True),
)
LOGIN_ROLES = tuple(name for name, login in ROLES if login)

APPLICATION_NAME = "bdc-portal-db-loader"

# Set on every connection, so that a loader that ends abruptly (Ctrl+C, a crash, a lost
# network) doesn't leave its transaction, and the release's lock, open on the server.
#
# While a statement runs or waits for a lock, the server checks this often that the client is
# still connected, and ends the session if it isn't. A PostgreSQL server on Windows can't.
CLIENT_CHECK_INTERVAL = "5s"
# The server ends a session whose transaction is open but has had no statement for this long.
# Steps work locally with a transaction open (load-term-closure reads the KG, the fast index
# refresh computes in Python), so this must stay well above the longest such pause.
IDLE_IN_TRANSACTION_TIMEOUT = "10min"


@dataclass(frozen=True)
class ConnectionSettings:
    """Where and as whom to connect. Other libpq settings (e.g. PGSSLMODE) still apply."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    user: str = DEFAULT_ADMIN_USER
    password: str | None = DEFAULT_PASSWORD

    def connect(self, dbname: str, *, autocommit: bool = False) -> psycopg.Connection:
        conn = psycopg.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            dbname=dbname,
            autocommit=True,  # so that a rollback doesn't undo the session settings
            application_name=APPLICATION_NAME,
        )
        try:
            _limit_abandoned_session(conn)
            conn.autocommit = autocommit
        except BaseException:
            conn.close()
            raise
        return conn

    def as_user(self, user: str, password: str | None) -> ConnectionSettings:
        return replace(self, user=user, password=password)

    def describe(self) -> str:
        """For logs: never includes the password."""
        return f"{self.user}@{self.host}:{self.port}"


def _limit_abandoned_session(conn: psycopg.Connection) -> None:
    """Have the server end this session if the loader goes away. conn must be in autocommit mode."""
    set_session = "SELECT set_config(%s, %s, false)"
    conn.execute(set_session, ("idle_in_transaction_session_timeout", IDLE_IN_TRANSACTION_TIMEOUT))
    try:
        conn.execute(set_session, ("client_connection_check_interval", CLIENT_CHECK_INTERVAL))
    except psycopg.errors.InvalidParameterValue as e:  # the server's platform can't check, e.g. Windows
        log.debug("client_connection_check_interval not set: %s", str(e).strip().splitlines()[0])
