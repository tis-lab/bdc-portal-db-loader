"""BDC portal database loader.

The functions below are the library API: the CLI is a thin layer over them, and an Azure
Function (or any other caller) can call them directly with explicit settings. They log
through the standard logging module, under the "bdc_portal_db_loader" logger, and each
also writes a run folder under the log directory it is given.
"""

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.condition import load_conditions
from bdc_portal_db_loader.loaders.drug_exposure import load_drug_exposures
from bdc_portal_db_loader.loaders.event import EventLoadResult
from bdc_portal_db_loader.loaders.load_all import LoadAllResult, load_all
from bdc_portal_db_loader.loaders.measurement_observation import (
    load_measurement_observations,
)
from bdc_portal_db_loader.loaders.participant import (
    ParticipantLoadResult,
    load_participants,
)
from bdc_portal_db_loader.loaders.procedure import load_procedures
from bdc_portal_db_loader.loaders.release_check import (
    ReleaseCheckResult,
    record_checks_passed,
)
from bdc_portal_db_loader.loaders.term_closure import (
    TermClosureResult,
    load_term_closure,
)
from bdc_portal_db_loader.process.audit_index_age import audit_index_age
from bdc_portal_db_loader.process.process_all import (
    process_all,
    process_refresh,
    process_report,
)
from bdc_portal_db_loader.process.refresh_catalog import refresh_catalog
from bdc_portal_db_loader.process.refresh_index import refresh_index
from bdc_portal_db_loader.process.refresh_index_fast import refresh_index_fast
from bdc_portal_db_loader.process.verify_index import verify_index
from bdc_portal_db_loader.schema_setup import setup
from bdc_portal_db_loader.server import bootstrap, clean
from bdc_portal_db_loader.settings import ConnectionSettings
from bdc_portal_db_loader.truncate import TruncateReport, truncate_all

__all__ = [
    "ConnectionSettings",
    "EventLoadResult",
    "LoadAllResult",
    "LoaderError",
    "ReleaseCheckResult",
    "TermClosureResult",
    "TruncateReport",
    "ParticipantLoadResult",
    "audit_index_age",
    "bootstrap",
    "clean",
    "load_all",
    "load_conditions",
    "load_drug_exposures",
    "load_measurement_observations",
    "load_participants",
    "load_procedures",
    "load_term_closure",
    "main",
    "process_all",
    "process_refresh",
    "process_report",
    "record_checks_passed",
    "refresh_catalog",
    "refresh_index",
    "refresh_index_fast",
    "setup",
    "truncate_all",
    "verify_index",
]


def main() -> None:
    """Console entry point. Imports the CLI only when run, so library users don't load it."""
    from bdc_portal_db_loader.cli import main as cli_main

    cli_main()
