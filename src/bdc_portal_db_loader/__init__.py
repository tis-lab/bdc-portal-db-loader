"""BDC portal database loader.

The functions below are the library API: the CLI is a thin layer over them, and an Azure
Function (or any other caller) can call them directly with explicit settings. They log
through the standard logging module, under the "bdc_portal_db_loader" logger, and each
also writes a run folder under the log directory it is given.
"""

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.participant import (
    ParticipantLoadResult,
    load_participants,
)
from bdc_portal_db_loader.schema_setup import setup
from bdc_portal_db_loader.server import bootstrap, clean
from bdc_portal_db_loader.settings import ConnectionSettings

__all__ = [
    "ConnectionSettings",
    "LoaderError",
    "ParticipantLoadResult",
    "bootstrap",
    "clean",
    "load_participants",
    "main",
    "setup",
]


def main() -> None:
    """Console entry point. Imports the CLI only when run, so library users don't load it."""
    from bdc_portal_db_loader.cli import main as cli_main

    cli_main()
