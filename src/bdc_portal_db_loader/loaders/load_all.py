"""load-all: every implemented load of a release, in order.

1. load-participant (starts the release over: drops everything loaded for it)
2. load-condition
3. load-drug-exposure
4. load-measurement-observation
5. load-procedure
6. load-term-closure (left out with kg=None)
7. load-checks (DEVELOPMENT ONLY: records every release check as passed, unverified;
   left out with include_checks=False)

Each step is its own transaction, exactly as when its command runs alone. When a step
fails (a LoaderError, or a database error such as a lost connection), load-all stops:
the steps before it stay committed, the failed step left the release as it was, and the
later steps don't run. Records a load skips are not a failure; they are counted in its
result. Rerunning load-all after a failure is safe: load-participant starts over.

Logs: one run folder for load-all, with each step's own run folder inside it, and a
summary.json listing every step's result.

All of this is Python: the order of the steps and stopping on failure. The steps' SQL is in
their own modules.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bdc_portal_db_loader.loaders.condition import CONDITION
from bdc_portal_db_loader.loaders.drug_exposure import DRUG_EXPOSURE
from bdc_portal_db_loader.loaders.event import load_events
from bdc_portal_db_loader.loaders.measurement_observation import MEASUREMENT_OBSERVATION
from bdc_portal_db_loader.loaders.participant import load_participants
from bdc_portal_db_loader.loaders.procedure import PROCEDURE
from bdc_portal_db_loader.loaders.release_check import record_checks_passed
from bdc_portal_db_loader.loaders.term_closure import COMMAND as TERM_CLOSURE_STEP
from bdc_portal_db_loader.loaders.term_closure import DEFAULT_KG, load_term_closure
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import DEFAULT_BATCH_SIZE, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

EVENT_STEPS = (CONDITION, DRUG_EXPOSURE, MEASUREMENT_OBSERVATION, PROCEDURE)
CHECKS_STEP = "load-checks"
STEPS = ("load-participant", *(c.command for c in EVENT_STEPS), TERM_CLOSURE_STEP, CHECKS_STEP)


@dataclass
class StepResult:
    command: str
    ok: bool
    summary: str                      # one line, as the step's own command prints it
    result: Any = None                # the step's result object, when it finished
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "ok": self.ok,
            "summary": self.summary,
            "error": self.error,
            "result": self.result.to_dict() if self.result is not None else None,
        }


@dataclass
class LoadAllResult:
    release: str
    run_dir: Path
    steps: list[StepResult] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps) and not self.not_run

    @property
    def failed_step(self) -> StepResult | None:
        return next((s for s in self.steps if not s.ok), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "run_dir": str(self.run_dir),
            "ok": self.ok,
            "steps": [s.to_dict() for s in self.steps],
            "not_run": self.not_run,
        }


Step = tuple[str, Callable[[Path], Any], Callable[[Any], str]]  # name, run(log_dir), describe(result)


def load_all(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    include_checks: bool = True,
    kg: str | None = DEFAULT_KG,
) -> LoadAllResult:
    """Run every implemented load of the release in release_dir (its name is the folder's
    name) in order, stopping at the first that fails. Returns each step's result; never
    raises for a failed step (see result.ok). kg is the Monarch KG for load-term-closure;
    None leaves that step out."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    source = resolve_release(release_dir)  # a bad path fails here, before any step
    release = source.name
    release_dir = source.path

    steps: list[Step] = [
        ("load-participant",
         lambda logs: load_participants(settings, release_dir, logs, batch_size=batch_size),
         lambda r: f"{r.participants} participants loaded, {r.failures} failed record(s)"),
    ]
    for event_class in EVENT_STEPS:
        steps.append((
            event_class.command,
            lambda logs, c=event_class: load_events(c, settings, release_dir, logs, batch_size=batch_size),
            lambda r: f"{r.written} {r.class_name} events loaded, {r.failures} skipped record(s)",
        ))
    if kg is not None:
        steps.append((
            TERM_CLOSURE_STEP,
            lambda logs: load_term_closure(settings, release_dir, logs, kg=kg),
            lambda r: f"{r.rows} closure rows, {len(r.dropped)} pairs across classes left out",
        ))
    if include_checks:
        steps.append((
            CHECKS_STEP,
            lambda logs: record_checks_passed(settings, release_dir, logs),
            lambda r: f"{len(r.recorded)} release checks recorded as passed, NOT verified",
        ))

    if kg is None:
        log.info("load-term-closure left out")
    if not include_checks:
        log.info("load-checks left out")
    return run_steps("load-all", release, log_dir, steps)


def run_steps(command: str, release: str, log_dir: str | Path, steps: list[Step]) -> LoadAllResult:
    """Run steps in order, each with the command's run folder as its log_dir, stopping at
    the first that raises. Used by load-all and process-all."""
    with RunLog(log_dir, command) as run_log:
        result = LoadAllResult(release=release, run_dir=run_log.dir)
        log.info("%s, release %s: %s", command, release, ", ".join(name for name, _, _ in steps))

        for index, (name, run, describe) in enumerate(steps):
            log.info("step %d of %d: %s", index + 1, len(steps), name)
            try:
                step_result = run(run_log.dir)
            except Exception as e:  # noqa: BLE001 - any failure stops the run; it is reported, not lost
                log.error("%s failed: %s; stopping, the steps before it stay committed", name, e)
                result.steps.append(StepResult(name, ok=False, summary=f"failed: {e}", error=f"{type(e).__name__}: {e}"))
                result.not_run = [n for n, _, _ in steps[index + 1:]]
                break
            result.steps.append(StepResult(name, ok=True, summary=describe(step_result), result=step_result))
            log.info("%s: %s", name, result.steps[-1].summary)

        if result.ok:
            log.info("release %s: all %d steps done", release, len(result.steps))
        else:
            log.error("release %s: stopped at %s; not run: %s", release, result.failed_step.command,
                      ", ".join(result.not_run) or "none")

        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
