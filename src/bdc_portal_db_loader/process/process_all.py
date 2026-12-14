"""process-all, process-refresh, process-report: the process-* steps for a release, in order.

process-all runs all four; process-refresh runs 01 and 02 (they change data); process-report
runs 03 and 04 (read-only reports).


1. process-01-refresh-index     (01_refresh_index.sql), or process-01-refresh-index-fast
                                 with fast=True (the same results, much faster)
2. process-02-refresh-catalog   (02_refresh_catalog.sql)
3. process-03-verify-index      (03_verify_index.sql, read-only)
4. process-04-audit-index-age   (04_audit_index_age.sql, read-only)

Each step is the command run on its own: its own connections and transactions, nothing
handed from one to the next. The first step that fails stops the rest; the steps before it
stay committed. Run it after the loads (load-all) of the release. Logs: one run folder for
process-all with each step's run folder inside it (loaders.load_all.run_steps).
"""

from __future__ import annotations

from pathlib import Path

from bdc_portal_db_loader.loaders.load_all import LoadAllResult, Step, run_steps
from bdc_portal_db_loader.process import audit_index_age as step04
from bdc_portal_db_loader.process import refresh_catalog as step02
from bdc_portal_db_loader.process import refresh_index as step01
from bdc_portal_db_loader.process import refresh_index_fast as step01_fast
from bdc_portal_db_loader.process import verify_index as step03
from bdc_portal_db_loader.settings import ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

COMMAND = "process-all"
REFRESH_COMMAND = "process-refresh"
REPORT_COMMAND = "process-report"
STEPS = (step01.COMMAND, step02.COMMAND, step03.COMMAND, step04.COMMAND)
FAST_STEPS = (step01_fast.COMMAND, *STEPS[1:])
REFRESH_STEPS = STEPS[:2]          # change data: hm in bdc_dp_hm_index, catalog in bdc_dp_metadata
REPORT_STEPS = STEPS[2:]           # read-only


def _refresh_steps(settings: ConnectionSettings, release_dir: Path, *, noise_key: str | None, confirm: bool,
                   accept_demo_republication: bool, max_terms: int, extra_terms: str | None,
                   lock_timeout: str, statement_timeout: str | None, fast: bool) -> list[Step]:
    return [
        (step01_fast.COMMAND if fast else step01.COMMAND,
         lambda logs: (step01_fast.refresh_index_fast if fast else step01.refresh_index)(
             settings, release_dir, logs, noise_key=noise_key, confirm=confirm,
             accept_demo_republication=accept_demo_republication, max_terms=max_terms,
             extra_terms=extra_terms, lock_timeout=lock_timeout, statement_timeout=statement_timeout),
         lambda r: r.summary()),
        (step02.COMMAND,
         lambda logs: step02.refresh_catalog(settings, release_dir, logs, extra_terms=extra_terms,
                                             lock_timeout=lock_timeout),
         lambda r: r.summary()),
    ]


def _report_steps(settings: ConnectionSettings, release_dir: Path, *, audit_statement_timeout: str) -> list[Step]:
    return [
        (step03.COMMAND,
         lambda logs: step03.verify_index(settings, release_dir, logs),
         lambda r: r.summary()),
        (step04.COMMAND,
         lambda logs: step04.audit_index_age(settings, release_dir, logs,
                                             statement_timeout=audit_statement_timeout),
         lambda r: r.summary()),
    ]


def process_all(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    noise_key: str | None,
    confirm: bool = False,
    accept_demo_republication: bool = False,
    max_terms: int = step01.DEFAULT_MAX_TERMS,
    extra_terms: str | None = None,
    lock_timeout: str = step01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: str | None = None,
    audit_statement_timeout: str = step04.DEFAULT_STATEMENT_TIMEOUT,
    fast: bool = False,
) -> LoadAllResult:
    """Run process-01 to process-04 for the release in release_dir, stopping at the first
    that fails. Returns each step's result; never raises for a failed step (see result.ok).
    statement_timeout applies to step 01; audit_* to step 04. fast runs step 01 as
    process-01-refresh-index-fast."""
    source = resolve_release(release_dir)
    steps = _refresh_steps(settings, source.path, noise_key=noise_key, confirm=confirm,
                           accept_demo_republication=accept_demo_republication, max_terms=max_terms,
                           extra_terms=extra_terms, lock_timeout=lock_timeout,
                           statement_timeout=statement_timeout, fast=fast)
    steps += _report_steps(settings, source.path, audit_statement_timeout=audit_statement_timeout)
    return run_steps(COMMAND, source.name, log_dir, steps)


def process_refresh(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    noise_key: str | None,
    confirm: bool = False,
    accept_demo_republication: bool = False,
    max_terms: int = step01.DEFAULT_MAX_TERMS,
    extra_terms: str | None = None,
    lock_timeout: str = step01.DEFAULT_LOCK_TIMEOUT,
    statement_timeout: str | None = None,
    fast: bool = False,
) -> LoadAllResult:
    """process-refresh: steps 01 and 02, the two that change data, in order, stopping at the
    first that fails. Options as for process_all."""
    source = resolve_release(release_dir)
    steps = _refresh_steps(settings, source.path, noise_key=noise_key, confirm=confirm,
                           accept_demo_republication=accept_demo_republication, max_terms=max_terms,
                           extra_terms=extra_terms, lock_timeout=lock_timeout,
                           statement_timeout=statement_timeout, fast=fast)
    return run_steps(REFRESH_COMMAND, source.name, log_dir, steps)


def process_report(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    audit_statement_timeout: str = step04.DEFAULT_STATEMENT_TIMEOUT,
) -> LoadAllResult:
    """process-report: steps 03 and 04, read-only reports, in order. Changes nothing, needs
    no noise key or confirmation."""
    source = resolve_release(release_dir)
    return run_steps(REPORT_COMMAND, source.name, log_dir,
                     _report_steps(settings, source.path, audit_statement_timeout=audit_statement_timeout))
