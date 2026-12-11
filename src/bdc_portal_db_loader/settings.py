"""Connection settings, defaults and the fixed names the setup SQL relies on.

The library takes explicit values: it never reads the environment itself. The CLI resolves
options from the command line, then the environment, then the defaults below; an Azure
Function can do the same from its app settings.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import psycopg

# Defaults used when neither an option nor an environment variable gives a value.
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 5431
DEFAULT_ADMIN_USER = "postgres"
DEFAULT_PASSWORD = "postgres"  # development only: bootstrap gives the login roles this too
DEFAULT_SETUP_USER = "deploy_migrations"
DEFAULT_LOAD_USER = "rebuild_job"
DEFAULT_DATA_DIR = "data/release"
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


@dataclass(frozen=True)
class ConnectionSettings:
    """Where and as whom to connect. Other libpq settings (e.g. PGSSLMODE) still apply."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    user: str = DEFAULT_ADMIN_USER
    password: str | None = DEFAULT_PASSWORD

    def connect(self, dbname: str, *, autocommit: bool = False) -> psycopg.Connection:
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            dbname=dbname,
            autocommit=autocommit,
            application_name=APPLICATION_NAME,
        )

    def as_user(self, user: str, password: str | None) -> ConnectionSettings:
        return replace(self, user=user, password=password)

    def describe(self) -> str:
        """For logs: never includes the password."""
        return f"{self.user}@{self.host}:{self.port}"
