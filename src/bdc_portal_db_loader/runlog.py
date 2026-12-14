"""Per-run log folders.

Each run gets its own folder under the log root, so earlier runs are kept:

    <log root>/<UTC time>_<command>/
        run.log                                   everything the run logged
        summary.json                              the command's result
        <database>/<schema>/<table>.failed.jsonl  records the database rejected
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import psycopg

from bdc_portal_db_loader.errors import LoaderError

PACKAGE_LOGGER = "bdc_portal_db_loader"
_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class RunLog:
    """Creates the run folder and sends the package's log records to its run.log.

    Use as a context manager; the file handler is removed on exit.
    """

    def __init__(self, log_root: str | Path, command: str) -> None:
        started = datetime.now(UTC)
        # No colons: the folder name must be valid on Windows.
        stamp = started.strftime("%Y-%m-%dT%H-%M-%S.%fZ")
        self.started = started
        self.command = command
        self.dir = Path(log_root) / f"{stamp}_{command}"
        self.dir.mkdir(parents=True, exist_ok=False)
        self.failed_counts: dict[str, int] = {}
        self._handler: logging.Handler | None = None

    def __enter__(self) -> Self:
        handler = logging.FileHandler(self.dir / "run.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        handler.setLevel(logging.DEBUG)
        logger = logging.getLogger(PACKAGE_LOGGER)
        logger.addHandler(handler)
        if logger.getEffectiveLevel() > logging.INFO:
            logger.setLevel(logging.INFO)
        self._handler = handler
        logger.info("run %s started; logs in %s", self.command, self.dir)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        logger = logging.getLogger(PACKAGE_LOGGER)
        if isinstance(exc, (LoaderError, psycopg.DataError, psycopg.errors.RaiseException,
                            psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled)):
            # An expected failure (bad input, a refusal from the SQL, a timeout): the message
            # says it all; the traceback goes to run.log only.
            logger.error("run %s failed: %s", self.command, str(exc).strip())
            logger.debug("traceback", exc_info=(exc_type, exc, tb))
        elif exc is not None:
            logger.error("run %s failed: %s", self.command, exc, exc_info=(exc_type, exc, tb))
        else:
            logger.info("run %s finished", self.command)
        if self._handler is not None:
            logger.removeHandler(self._handler)
            self._handler.close()
            self._handler = None

    def record_failure(self, database: str, schema: str, table: str, entry: dict[str, Any]) -> None:
        """Append one rejected record to <database>/<schema>/<table>.failed.jsonl."""
        key = f"{database}.{schema}.{table}"
        self.failed_counts[key] = self.failed_counts.get(key, 0) + 1
        self._append(Path(database) / schema / f"{table}.failed.jsonl", entry)

    def write_summary(self, summary: dict[str, Any]) -> Path:
        path = self.dir / "summary.json"
        path.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
        return path

    def _append(self, relative: Path, entry: dict[str, Any]) -> None:
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")
