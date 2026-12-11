"""Command-line interface for bdc-portal-db-loader: the db-loader command.

Every option is looked up on the command line, then in the environment variable its help
names, then in a built-in default. Standard PostgreSQL variables (PGHOST, PGPORT,
PGPASSWORD) are used where they fit; the others start with BDC_.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from bdc_portal_db_loader import schema_setup, server
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.participant import load_participants
from bdc_portal_db_loader.runlog import PACKAGE_LOGGER, RunLog
from bdc_portal_db_loader.settings import (
    DEFAULT_ADMIN_USER,
    DEFAULT_BATCH_SIZE,
    DEFAULT_DATA_DIR,
    DEFAULT_HOST,
    DEFAULT_LOAD_USER,
    DEFAULT_LOG_DIR,
    DEFAULT_PASSWORD,
    DEFAULT_PORT,
    DEFAULT_SETUP_USER,
    DEFAULT_SQL_DIR,
    ConnectionSettings,
)

app = typer.Typer(
    help="Set up the BDC portal databases and load release data into them.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)

# ---------------------------------------------------------------------------------------
# Options shared by the commands
# ---------------------------------------------------------------------------------------

Host = Annotated[str, typer.Option("--host", envvar="PGHOST", help="Database server host.")]
Port = Annotated[int, typer.Option("--port", envvar="PGPORT", help="Database server port.")]
LogDir = Annotated[
    Path,
    typer.Option("--log-dir", envvar="BDC_LOG_DIR", help="Folder for run logs; each run gets its own folder in it."),
]

AdminUser = Annotated[
    str, typer.Option("--user", envvar="BDC_ADMIN_USER", help="Administrator: a superuser, or CREATEROLE and CREATEDB.")
]
AdminPassword = Annotated[
    str,
    typer.Option("--password", envvar=["BDC_ADMIN_PASSWORD", "PGPASSWORD"], show_default=False,
                 help="Administrator's password."),
]
SetupUser = Annotated[
    str, typer.Option("--user", envvar="BDC_SETUP_USER", help="Role that runs the schema scripts (acts as bdc_dp_owner).")
]
SetupPassword = Annotated[
    str,
    typer.Option("--password", envvar=["BDC_SETUP_PASSWORD", "PGPASSWORD"], show_default=False,
                 help="Password of the setup role."),
]
LoadUser = Annotated[str, typer.Option("--user", envvar="BDC_LOAD_USER", help="Role that loads data.")]
LoadPassword = Annotated[
    str,
    typer.Option("--password", envvar=["BDC_LOAD_PASSWORD", "PGPASSWORD"], show_default=False,
                 help="Password of the load role."),
]
DataDir = Annotated[
    Path, typer.Option("--data-dir", envvar="BDC_DATA_DIR", help="Folder holding one folder per release.")
]
Release = Annotated[
    str | None,
    typer.Option("--release", envvar="BDC_RELEASE", show_default=False,
                 help="Release folder to load. Needed only when there is more than one."),
]
BatchSize = Annotated[
    int, typer.Option("--batch-size", envvar="BDC_BATCH_SIZE", min=1, help="Records inserted per statement.")
]


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(version("bdc-portal-db-loader"))
        raise typer.Exit()


@app.callback()
def callback(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log debug messages too.")] = False,
    _version: Annotated[
        bool,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Show the version and exit."),
    ] = False,
) -> None:
    """Set up the BDC portal databases and load release data into them."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.handlers[:] = [handler]
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False


def _run(action: Callable[[], None]) -> None:
    """Run a command, turning expected failures into a message and exit code 1."""
    try:
        action()
    except LoaderError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from None
    except psycopg.Error as e:
        typer.echo(f"database error: {str(e).strip()}", err=True)
        raise typer.Exit(1) from None


# ---------------------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------------------


@app.command("db-bootstrap")
def db_bootstrap(
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: AdminUser = DEFAULT_ADMIN_USER,
    password: AdminPassword = DEFAULT_PASSWORD,
    role_password: Annotated[
        str | None,
        typer.Option("--role-password", envvar="BDC_ROLE_PASSWORD", show_default=False,
                     help="Password to give the login roles. Default: the administrator's password."),
    ] = None,
    no_role_passwords: Annotated[
        bool, typer.Option("--no-role-passwords", help="Leave login role passwords alone (e.g. Entra roles on Azure).")
    ] = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Create the roles and the two databases (bootstrap.sql). Safe to re-run."""

    def action() -> None:
        with RunLog(log_dir, "db-bootstrap") as run_log:
            admin = ConnectionSettings(host, port, user, password)
            passwords = None if no_role_passwords else (role_password if role_password is not None else password)
            report = server.bootstrap(admin, passwords)
            run_log.write_summary(report.to_dict())
        typer.echo("bootstrap complete")

    _run(action)


@app.command("db-clean")
def db_clean(
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: AdminUser = DEFAULT_ADMIN_USER,
    password: AdminPassword = DEFAULT_PASSWORD,
    keep_login_roles: Annotated[
        bool, typer.Option("--keep-login-roles", help="Drop only the databases and bdc_dp_owner.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Drop both databases and the roles (bootstrap-clean.sql). DEVELOPMENT AND TEST ONLY.

    Drops whatever it can: a step that fails is reported and the others still run.
    """
    if not yes:
        typer.confirm(f"Drop the BDC portal databases and roles on {host}:{port}?", abort=True)

    def action() -> None:
        with RunLog(log_dir, "db-clean") as run_log:
            report = server.clean(
                ConnectionSettings(host, port, user, password), drop_login_roles=not keep_login_roles
            )
            run_log.write_summary(report.to_dict())
        for warning in report.warnings:
            typer.echo(f"warning: {warning}", err=True)
        typer.echo(f"clean complete ({len(report.warnings)} warning(s))")

    _run(action)


@app.command("db-setup")
def db_setup(
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: SetupUser = DEFAULT_SETUP_USER,
    password: SetupPassword = DEFAULT_PASSWORD,
    sql_dir: Annotated[
        Path, typer.Option("--sql-dir", envvar="BDC_SQL_DIR", help="Folder holding metadata.sql and hm_index.sql.")
    ] = Path(DEFAULT_SQL_DIR),
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Create the schemas, tables, functions and grants (metadata.sql, hm_index.sql). Safe to re-run."""

    def action() -> None:
        with RunLog(log_dir, "db-setup") as run_log:
            done = schema_setup.setup(ConnectionSettings(host, port, user, password), sql_dir)
            run_log.write_summary({"ran": done})
        typer.echo("setup complete")

    _run(action)


# ---------------------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------------------


@app.command("load-participant")
def load_participant(
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    data_dir: DataDir = Path(DEFAULT_DATA_DIR),
    release: Release = None,
    batch_size: BatchSize = DEFAULT_BATCH_SIZE,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Load every study's Participant file of a release.

    Starts the release over: everything already loaded for it, of every class, is dropped first. Load the other classes after this one.
    """

    def action() -> None:
        result = load_participants(
            ConnectionSettings(host, port, user, password), data_dir, log_dir, release=release, batch_size=batch_size
        )
        for study, counts in result.studies.items():
            typer.echo(
                f"  {study}: {counts.participants} participants, ordinals {counts.first_ordinal}-{counts.last_ordinal}"
                + (f", {counts.failures} rejected" if counts.failures else "")
            )
        typer.echo(
            f"release {result.release}: {result.participants} participants loaded, "
            f"{result.failures} failed record(s); logs in {result.run_dir}"
        )

    _run(action)


# Classes with release files but no loader yet. Each gets a load-<class> command with the
# same options as load-participant, so its interface is fixed before it is implemented.
NOT_IMPLEMENTED_CLASSES = (
    "Person",
    "Visit",
    "Condition",
    "DrugExposure",
    "Procedure",
    "Observation",
    "MeasurementObservation",
    "SdohObservation",
)


def command_name(class_name: str) -> str:
    """DrugExposure -> load-drug-exposure."""
    return "load-" + re.sub(r"(?<!^)(?=[A-Z])", "-", class_name).lower()


def _not_implemented_command(class_name: str) -> Callable[..., None]:
    def command(
        host: Host = DEFAULT_HOST,
        port: Port = DEFAULT_PORT,
        user: LoadUser = DEFAULT_LOAD_USER,
        password: LoadPassword = DEFAULT_PASSWORD,
        data_dir: DataDir = Path(DEFAULT_DATA_DIR),
        release: Release = None,
        batch_size: BatchSize = DEFAULT_BATCH_SIZE,
        log_dir: LogDir = Path(DEFAULT_LOG_DIR),
    ) -> None:
        typer.echo(f"error: {command_name(class_name)} is not implemented yet", err=True)
        raise typer.Exit(2)

    command.__doc__ = f"Load every study's {class_name} file of a release (not implemented yet)."
    return command


for _class_name in NOT_IMPLEMENTED_CLASSES:
    app.command(command_name(_class_name))(_not_implemented_command(_class_name))


def main() -> None:
    app()
