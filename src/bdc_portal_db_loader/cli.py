"""Command-line interface for bdc-portal-db-loader: the db-loader command.

Every option is looked up on the command line, then in the environment variable its help
names, then in a built-in default. Standard PostgreSQL variables (PGHOST, PGPORT,
PGPASSWORD) are used where they fit; the others start with BDC_.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from bdc_portal_db_loader import schema_setup, server, truncate
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.condition import CONDITION
from bdc_portal_db_loader.loaders.drug_exposure import DRUG_EXPOSURE
from bdc_portal_db_loader.loaders.event import EventClass, load_events
from bdc_portal_db_loader.loaders.load_all import LoadAllResult, load_all
from bdc_portal_db_loader.loaders.measurement_observation import MEASUREMENT_OBSERVATION
from bdc_portal_db_loader.loaders.participant import load_participants
from bdc_portal_db_loader.loaders.procedure import PROCEDURE
from bdc_portal_db_loader.loaders import term_closure as term_closure_module
from bdc_portal_db_loader.loaders.release_check import CHECK_NAMES, record_checks_passed
from bdc_portal_db_loader.process import audit_index_age as process04
from bdc_portal_db_loader.process import process_all as process_all_module
from bdc_portal_db_loader.process import refresh_catalog as process02
from bdc_portal_db_loader.process import refresh_index as process01
from bdc_portal_db_loader.process import refresh_index_fast as process01_fast
from bdc_portal_db_loader.process import verify_index as process03
from bdc_portal_db_loader.process.common import ResultSet
from bdc_portal_db_loader.runlog import PACKAGE_LOGGER, RunLog
from bdc_portal_db_loader.settings import (
    DEFAULT_ADMIN_USER,
    DEFAULT_BATCH_SIZE,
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
ReleaseDir = Annotated[
    Path,
    typer.Option("--release", envvar="BDC_RELEASE", show_default=False,
                 help="The release's folder, absolute or relative to the current directory. Its name (the path's "
                      "last segment) is the release name."),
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


@app.command("db-truncate")
def db_truncate(
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: SetupUser = DEFAULT_SETUP_USER,
    password: SetupPassword = DEFAULT_PASSWORD,
    lock_timeout: Annotated[
        str, typer.Option("--lock-timeout", help="How long to wait for each database's tables, e.g. 10s.")
    ] = truncate.DEFAULT_LOCK_TIMEOUT,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Delete every row of every table in both databases. DEVELOPMENT AND TEST ONLY.

    Keeps the schemas, tables, partitions, functions, roles and grants. Empties hm.release_check (the record of
    verified releases) and the access schema too. Runs as deploy_migrations (the tables' owner role): rebuild_job may
    not truncate. Checks every table first and changes nothing if one can't be truncated.
    """
    if not yes:
        typer.confirm(
            f"Delete every row of every table in bdc_dp_metadata and bdc_dp_hm_index on {host}:{port}, including the "
            "release checks and access records?",
            abort=True,
        )

    def action() -> None:
        with RunLog(log_dir, "db-truncate") as run_log:
            report = truncate.truncate_all(ConnectionSettings(host, port, user, password), lock_timeout=lock_timeout)
            run_log.write_summary(report.to_dict())
        for database, tables in report.rows.items():
            emptied = {t: n for t, n in tables.items() if n}
            typer.echo(f"  {database}: {len(tables)} tables emptied"
                       + (": " + ", ".join(f"{t} {n}" for t, n in emptied.items()) if emptied else " (all were empty)"))
        typer.echo(f"truncate complete: {report.deleted} rows deleted from {report.tables} tables")

    _run(action)


# ---------------------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------------------


@app.command("load-participant")
def load_participant(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    batch_size: BatchSize = DEFAULT_BATCH_SIZE,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Load every study's Participant file of a release.

    Starts the release over: everything already loaded for it, of every class, is dropped first. Load the other classes after this one.
    """

    def action() -> None:
        result = load_participants(
            ConnectionSettings(host, port, user, password), release, log_dir, batch_size=batch_size
        )
        for study, counts in result.studies.items():
            typer.echo(
                f"  {study}: {counts.participants} participants, ordinals {counts.first_ordinal}-{counts.last_ordinal}, "
                f"{counts.with_demography} with demography"
                + (f", {counts.failures} rejected" if counts.failures else "")
            )
        typer.echo(
            f"release {result.release}: {result.participants} participants loaded, "
            f"{result.failures} failed record(s); logs in {result.run_dir}"
        )

    _run(action)


def _event_command(event_class: EventClass) -> Callable[..., None]:
    """A load-<class> command for a class loaded into hm.event; they all work the same way."""
    name = event_class.class_name

    def command(
        release: ReleaseDir,
        host: Host = DEFAULT_HOST,
        port: Port = DEFAULT_PORT,
        user: LoadUser = DEFAULT_LOAD_USER,
        password: LoadPassword = DEFAULT_PASSWORD,
        batch_size: BatchSize = DEFAULT_BATCH_SIZE,
        log_dir: LogDir = Path(DEFAULT_LOG_DIR),
    ) -> None:
        def action() -> None:
            result = load_events(
                event_class, ConnectionSettings(host, port, user, password), release, log_dir,
                batch_size=batch_size,
            )
            for study, counts in result.studies.items():
                typer.echo(
                    f"  {study}: {counts.written} {name} events"
                    + (f", {counts.failures} skipped" if counts.failures else "")
                )
            typer.echo(
                f"release {result.release}: {result.written} {name} events loaded, "
                f"{result.failures} skipped record(s); logs in {result.run_dir}"
            )

        _run(action)

    command.__doc__ = (
        f"Load every study's {name} file of a release into hm.event.\n\n"
        f"Replaces the release's {name} events; other classes' events stay. "
        "Run load-participant for the release first."
    )
    return command


# Classes loaded into hm.event, in the order they are usually loaded.
EVENT_CLASSES = (CONDITION, DRUG_EXPOSURE, MEASUREMENT_OBSERVATION, PROCEDURE)

for _event_class in EVENT_CLASSES:
    app.command(_event_class.command)(_event_command(_event_class))


@app.command("load-checks")
def load_checks(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Record every release check as passed, without checking anything (release_check_pass_all.sql). DEVELOPMENT ONLY.

    Lets the search API serve the release. hm.release_check is the permanent record of what was verified, and the
    load role can't delete from it: don't run this for a release real users will see. Safe to re-run.
    """
    if not yes:
        typer.confirm(
            f"Record all {len(CHECK_NAMES)} release checks as passed, without checking anything, "
            f"for the release in {release} on {host}:{port}? Development only",
            abort=True,
        )

    def action() -> None:
        result = record_checks_passed(
            ConnectionSettings(host, port, user, password), release, log_dir
        )
        if not result.has_participants:
            typer.echo(f"warning: release {result.release} has no participants loaded", err=True)
        typer.echo(
            f"release {result.release}: {len(result.recorded)} release checks recorded as passed, NOT verified "
            f"({len(result.replaced)} replaced); logs in {result.run_dir}"
        )

    _run(action)


@app.command("load-all")
def load_all_command(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    batch_size: BatchSize = DEFAULT_BATCH_SIZE,
    skip_checks: Annotated[
        bool, typer.Option("--skip-checks", help="Leave out load-checks (the development-only step).")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation of load-checks.")] = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Run every implemented load of a release: participants, conditions, drug exposures, measurement observations,
    procedures, then load-checks.

    Starts the release over (load-participant drops everything loaded for it). Each step is its own transaction; the
    first that fails stops the rest, and the steps before it stay committed. load-checks is DEVELOPMENT ONLY: it
    records every release check as passed without checking anything; it asks first unless --yes, and --skip-checks
    leaves it out.
    """
    if not skip_checks and not yes:
        typer.confirm(
            f"After loading, record all release checks as passed, without checking anything, for the release "
            f"in {release} on {host}:{port}? Development only (--skip-checks leaves this out)",
            abort=True,
        )

    def action() -> None:
        result = load_all(
            ConnectionSettings(host, port, user, password), release, log_dir,
            batch_size=batch_size, include_checks=not skip_checks,
        )
        for step in result.steps:
            typer.echo(f"  {step.command}: {step.summary}", err=not step.ok)
        for name in result.not_run:
            typer.echo(f"  {name}: not run", err=True)
        if not result.ok:
            done = [s.command for s in result.steps if s.ok]
            kept = f"{', '.join(done)} committed" if done else "nothing was changed"
            raise LoaderError(
                f"release {result.release}: stopped at {result.failed_step.command} ({kept}); logs in {result.run_dir}"
            )
        typer.echo(f"release {result.release}: {len(result.steps)} steps done; logs in {result.run_dir}")

    _run(action)


# ---------------------------------------------------------------------------------------
# Processing a loaded release: db/sql/synthetic, in file order
# ---------------------------------------------------------------------------------------

NoiseKey = Annotated[
    str | None,
    typer.Option("--noise-key", envvar="BDC_SYNTHETIC_NOISE_KEY", show_default=False,
                 help="The middleware's synthetic noise key (32+ characters); never logged. Prefer the environment "
                      "variable to keep it out of the shell history."),
]
MaxTerms = Annotated[
    int,
    typer.Option("--max-terms", envvar="BDC_SYNTHETIC_MAX_TERMS", min=1, max=500,
                 help="Most terms the release may have (synthetic.max_terms); more stops step 01."),
]
ExtraTerms = Annotated[
    str | None,
    typer.Option("--extra-terms", envvar="BDC_SYNTHETIC_EXTRA_TERMS", show_default=False,
                 help="Comma-separated CURIEs to publish besides the release's observed concepts (synthetic.extra_terms), "
                      "for example MONDO:0005015. Use the same value for steps 01 and 02."),
]
LockTimeout = Annotated[
    str, typer.Option("--lock-timeout", help="How long to wait for a table lock, e.g. 10s (lock_timeout).")
]
StatementTimeout = Annotated[
    str | None,
    typer.Option("--statement-timeout", show_default=False,
                 help="Longest the refresh may run, e.g. 30min (statement_timeout); no limit by default."),
]
AuditTimeout = Annotated[
    str, typer.Option("--statement-timeout", help="Longest each audit query may run (statement_timeout).")
]
Full = Annotated[bool, typer.Option("--full", help="Print long values in full instead of cutting them at 100 characters.")]
ConfirmYes = Annotated[
    bool,
    typer.Option("--yes", "-y", help="Don't ask: confirms the data is synthetic and accepts republishing it "
                                     "(synthetic.confirm, synthetic.accept_demo_republication)."),
]


def _require_noise_key(noise_key: str | None) -> None:
    """Fail before asking anything when step 01's noise key is missing or too short."""
    if not noise_key or len(noise_key) < 32:
        typer.echo(
            "error: step 01 needs the middleware's synthetic noise key (32+ characters): set BDC_SYNTHETIC_NOISE_KEY "
            "(PowerShell: $env:BDC_SYNTHETIC_NOISE_KEY = '...') or pass --noise-key"
            + ("" if not noise_key else f"; the one given has {len(noise_key)} characters"),
            err=True,
        )
        raise typer.Exit(1)


def _confirm_refresh(release: Path, host: str, port: int) -> None:
    typer.confirm(
        f"Refresh the public search tables (noised counts) of the release in {release} on {host}:{port}? This "
        "confirms the data is synthetic and accepts republishing an isolated demo",
        abort=True,
    )


def _cell(value: object, full: bool) -> str:
    text = json.dumps(value, default=str) if isinstance(value, (dict, list)) else ("" if value is None else str(value))
    return text if full or len(text) <= 100 else text[:97] + "..."


def _echo_result_set(result_set: ResultSet, full: bool) -> None:
    typer.echo(f"\n{result_set.title} ({len(result_set.rows)} row(s))")
    rows = [[_cell(v, full) for v in row] for row in result_set.rows]
    widths = [max([len(c)] + [len(r[i]) for r in rows]) for i, c in enumerate(result_set.columns)]
    typer.echo("  " + "  ".join(c.ljust(w) for c, w in zip(result_set.columns, widths, strict=True)))
    typer.echo("  " + "  ".join("-" * w for w in widths))
    for row in rows:
        typer.echo("  " + "  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)))


def _echo_steps(result: LoadAllResult, full: bool) -> None:
    """Print the reports of the steps that have them, a line per step, and the outcome."""
    for step in result.steps:
        for result_set in getattr(step.result, "result_sets", []):
            _echo_result_set(result_set, full)
    typer.echo("")
    for step in result.steps:
        typer.echo(f"  {step.command}: {step.summary}", err=not step.ok)
    for name in result.not_run:
        typer.echo(f"  {name}: not run", err=True)
    if not result.ok:
        done = [s.command for s in result.steps if s.ok]
        kept = f"{', '.join(done)} committed" if done else "nothing was changed"
        raise LoaderError(
            f"release {result.release}: stopped at {result.failed_step.command} ({kept}); logs in {result.run_dir}"
        )
    typer.echo(f"release {result.release}: {len(result.steps)} steps done; logs in {result.run_dir}")


@app.command(process01.COMMAND)
def process_01_refresh_index(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    noise_key: NoiseKey = None,
    max_terms: MaxTerms = process01.DEFAULT_MAX_TERMS,
    extra_terms: ExtraTerms = None,
    lock_timeout: LockTimeout = process01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: StatementTimeout = None,
    yes: ConfirmYes = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """01_refresh_index.sql: refresh a loaded release's search tables (term_closure, term_member, group_range,
    public_summary) in bdc_dp_hm_index. SYNTHETIC DATA ONLY.

    Participants, events and release checks are left as they are. Needs the noise key; asks for confirmation unless
    --yes. Then run process-02-refresh-catalog.
    """
    _require_noise_key(noise_key)
    if not yes:
        _confirm_refresh(release, host, port)

    def action() -> None:
        result = process01.refresh_index(
            ConnectionSettings(host, port, user, password), release, log_dir, noise_key=noise_key, confirm=True,
            accept_demo_republication=True, max_terms=max_terms, extra_terms=extra_terms, lock_timeout=lock_timeout,
            statement_timeout=statement_timeout,
        )
        for warning in result.warnings:
            typer.echo(f"warning: {warning}", err=True)
        typer.echo(f"release {result.release}: {result.summary()}; logs in {result.run_dir}")

    _run(action)


@app.command(process01_fast.COMMAND)
def process_01_refresh_index_fast(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    noise_key: NoiseKey = None,
    max_terms: MaxTerms = process01.DEFAULT_MAX_TERMS,
    extra_terms: ExtraTerms = None,
    lock_timeout: LockTimeout = process01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: StatementTimeout = None,
    yes: ConfirmYes = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """The same results as process-01-refresh-index (01_refresh_index.sql), much faster. SYNTHETIC DATA ONLY.

    The same inputs, checks and rows; the planning, release decisions and noise run in Python instead of a PL/pgSQL
    loop (seconds instead of tens of minutes for hundreds of terms). Then run process-02-refresh-catalog.
    """

    _require_noise_key(noise_key)
    if not yes:
        _confirm_refresh(release, host, port)

    def action() -> None:
        result = process01_fast.refresh_index_fast(
            ConnectionSettings(host, port, user, password), release, log_dir, noise_key=noise_key, confirm=True,
            accept_demo_republication=True, max_terms=max_terms, extra_terms=extra_terms, lock_timeout=lock_timeout,
            statement_timeout=statement_timeout,
        )
        for warning in result.warnings:
            typer.echo(f"warning: {warning}", err=True)
        typer.echo(f"release {result.release}: {result.summary()}; logs in {result.run_dir}")

    _run(action)


@app.command(process02.COMMAND)
def process_02_refresh_catalog(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    extra_terms: ExtraTerms = None,
    lock_timeout: LockTimeout = process02.DEFAULT_LOCK_TIMEOUT,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """02_refresh_catalog.sql: refresh the release's catalog entries in bdc_dp_metadata (release, study, term,
    term_closure, term_availability).

    Reads what it needs from bdc_dp_hm_index; run process-01-refresh-index first. Existing labels, descriptions and
    release settings are kept. Safe to re-run.
    """

    def action() -> None:
        result = process02.refresh_catalog(
            ConnectionSettings(host, port, user, password), release, log_dir, extra_terms=extra_terms,
            lock_timeout=lock_timeout,
        )
        typer.echo(f"release {result.release}: {result.summary()}; logs in {result.run_dir}")

    _run(action)


@app.command(term_closure_module.COMMAND)
def load_term_closure_command(
    release: ReleaseDir,
    closure: Annotated[
        Path,
        typer.Option("--closure", exists=True, dir_okay=False, readable=True, show_default=False,
                     help="The closure CSV (release, ancestor, descendant), e.g. from bdc-dp-middleware's "
                          "scripts/build_term_closure.py. Its release must be the --release folder's name."),
    ],
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    kg_version: Annotated[
        str | None,
        typer.Option("--kg-version", envvar="BDC_KG_VERSION", show_default=False,
                     help="The Monarch KG release the closure was built from, e.g. 2026-12-02; recorded in "
                          "catalog.release.kg_version."),
    ] = None,
    sql_out: Annotated[
        Path | None,
        typer.Option("--sql-out", file_okay=False, show_default=False,
                     help="Don't touch the databases: write load_term_closure_hm.sql and "
                          "load_term_closure_catalog.sql in this folder instead, to run by hand."),
    ] = None,
    lock_timeout: LockTimeout = term_closure_module.DEFAULT_LOCK_TIMEOUT,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Load a release's term closure (a CSV built elsewhere) into hm.term_closure and catalog.term_closure.

    Adds the rows that are missing and never deletes, so it can be re-run. Run load-all first (it creates the hm
    partitions) and process-refresh (it creates the catalog release row), then this, then process-refresh again so the
    public tables see the closure. Needs the databases and the CSV only, not the Monarch KG.
    """

    def action() -> None:
        if sql_out is not None:
            for path in term_closure_module.write_sql_files(release, closure, sql_out):
                typer.echo(f"wrote {path}")
            return
        result = term_closure_module.load_term_closure(
            ConnectionSettings(host, port, user, password), release, log_dir, closure=closure,
            kg_version=kg_version, lock_timeout=lock_timeout,
        )
        typer.echo(f"release {result.release}: {result.summary()}; logs in {result.run_dir}")

    _run(action)


@app.command(process03.COMMAND)
def process_03_verify_index(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    full: Full = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """03_verify_index.sql: report on the release in bdc_dp_hm_index (row counts, overview row, ages, age bins).
    Read-only."""

    def action() -> None:
        result = process03.verify_index(ConnectionSettings(host, port, user, password), release, log_dir)
        for result_set in result.result_sets:
            _echo_result_set(result_set, full)
        typer.echo(f"\nrelease {result.release}: verified; logs in {result.run_dir}")

    _run(action)


@app.command(process04.COMMAND)
def process_04_audit_index_age(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    statement_timeout: AuditTimeout = process04.DEFAULT_STATEMENT_TIMEOUT,
    full: Full = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """04_audit_index_age.sql: compare stored index ages with age_at_index in the release's Participant files.
    Read-only."""

    def action() -> None:
        result = process04.audit_index_age(
            ConnectionSettings(host, port, user, password), release, log_dir,
            statement_timeout=statement_timeout,
        )
        for result_set in result.result_sets:
            _echo_result_set(result_set, full)
        typer.echo(f"\nrelease {result.release}: {result.summary()}; logs in {result.run_dir}")

    _run(action)


@app.command(process_all_module.COMMAND)
def process_all_command(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    noise_key: NoiseKey = None,
    max_terms: MaxTerms = process01.DEFAULT_MAX_TERMS,
    extra_terms: ExtraTerms = None,
    lock_timeout: LockTimeout = process01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: StatementTimeout = None,
    audit_statement_timeout: Annotated[
        str, typer.Option("--audit-statement-timeout", help="Step 04's --statement-timeout.")
    ] = process04.DEFAULT_STATEMENT_TIMEOUT,
    full: Full = False,
    fast: Annotated[
        bool, typer.Option("--fast", help="Run step 01 as process-01-refresh-index-fast: the same results, much faster.")
    ] = False,
    yes: ConfirmYes = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Run process-01 to process-04 for a release, in order. SYNTHETIC DATA ONLY.

    Each step is independent, as when run alone; the first that fails stops the rest, and the steps before it stay
    committed. Asks for step 01's confirmation unless --yes. Run it after load-all.
    """
    _require_noise_key(noise_key)
    if not yes:
        _confirm_refresh(release, host, port)

    def action() -> None:
        result = process_all_module.process_all(
            ConnectionSettings(host, port, user, password), release, log_dir, noise_key=noise_key, confirm=True,
            accept_demo_republication=True, max_terms=max_terms, extra_terms=extra_terms, lock_timeout=lock_timeout,
            statement_timeout=statement_timeout,
            audit_statement_timeout=audit_statement_timeout, fast=fast,
        )
        _echo_steps(result, full)

    _run(action)


@app.command(process_all_module.REFRESH_COMMAND)
def process_refresh_command(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    noise_key: NoiseKey = None,
    max_terms: MaxTerms = process01.DEFAULT_MAX_TERMS,
    extra_terms: ExtraTerms = None,
    lock_timeout: LockTimeout = process01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: StatementTimeout = None,
    fast: Annotated[
        bool, typer.Option("--fast", help="Run step 01 as process-01-refresh-index-fast: the same results, much faster.")
    ] = False,
    yes: ConfirmYes = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Run process-01 and process-02 for a release: the steps that change data. SYNTHETIC DATA ONLY.

    Step 01 refreshes the search tables in bdc_dp_hm_index, step 02 the catalog in bdc_dp_metadata. The first that
    fails stops the other. Asks for step 01's confirmation unless --yes. Run it after load-all; process-report
    afterwards shows the results.
    """
    _require_noise_key(noise_key)
    if not yes:
        _confirm_refresh(release, host, port)

    def action() -> None:
        result = process_all_module.process_refresh(
            ConnectionSettings(host, port, user, password), release, log_dir, noise_key=noise_key, confirm=True,
            accept_demo_republication=True, max_terms=max_terms, extra_terms=extra_terms, lock_timeout=lock_timeout,
            statement_timeout=statement_timeout, fast=fast,
        )
        _echo_steps(result, False)

    _run(action)


@app.command(process_all_module.REPORT_COMMAND)
def process_report_command(
    release: ReleaseDir,
    host: Host = DEFAULT_HOST,
    port: Port = DEFAULT_PORT,
    user: LoadUser = DEFAULT_LOAD_USER,
    password: LoadPassword = DEFAULT_PASSWORD,
    statement_timeout: AuditTimeout = process04.DEFAULT_STATEMENT_TIMEOUT,
    full: Full = False,
    log_dir: LogDir = Path(DEFAULT_LOG_DIR),
) -> None:
    """Run process-03 and process-04 for a release: the read-only reports. Changes nothing.

    Prints the verification report (row counts, overview row, ages) and the index-age audit. Needs no noise key or
    confirmation. Run it after process-refresh (or process-all).
    """

    def action() -> None:
        result = process_all_module.process_report(
            ConnectionSettings(host, port, user, password), release, log_dir, audit_statement_timeout=statement_timeout
        )
        _echo_steps(result, full)

    _run(action)


# Classes with release files but no loader yet. Each gets a load-<class> command with the
# same options as load-participant, so its interface is fixed before it is implemented.
NOT_IMPLEMENTED_CLASSES = (
    "Person",
    "Visit",
    "Observation",
    "SdohObservation",
)


def command_name(class_name: str) -> str:
    """DrugExposure -> load-drug-exposure."""
    return "load-" + re.sub(r"(?<!^)(?=[A-Z])", "-", class_name).lower()


def _not_implemented_command(class_name: str) -> Callable[..., None]:
    def command(
        release: ReleaseDir,
        host: Host = DEFAULT_HOST,
        port: Port = DEFAULT_PORT,
        user: LoadUser = DEFAULT_LOAD_USER,
        password: LoadPassword = DEFAULT_PASSWORD,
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
