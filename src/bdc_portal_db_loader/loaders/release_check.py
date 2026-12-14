"""load-checks: record every release check as passed for a release. DEVELOPMENT ONLY.

It does what db/sql/release_check_pass_all.sql does: one hm.release_check row per check
in the table's check_name constraint, with expected = actual = 0 and passed = true, so the
PostgreSQL search API will serve the release. Nothing is verified. hm.release_check is
the permanent record of what was verified before a release was served (it isn't
partitioned, isn't dropped with the release, and rebuild_job can't delete from it), so
don't run this for a release that real users will see.

It replaces any rows the release already has for those checks (ON CONFLICT DO UPDATE),
so it is safe to re-run. It is one statement in one transaction, under the release lock.

Unlike the SQL file, it takes the release like the load commands, as the path of its
folder (the release name is the folder's name; the folder must exist), and it warns,
without stopping, when the release has no participants loaded: the checks would then be
recorded for an empty release.

Logic done in Python, not in SQL: resolving the release, the warning, and logging.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bdc_portal_db_loader.loaders.common import lock_release
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

# The checks in hm.release_check's check_name constraint (ReleaseCheckEnum in the
# hm_index model), in the constraint's order. tests/test_database.py checks this list
# against the constraint in the database.
CHECK_NAMES = (
    "participant_count", "null_status", "relationship_unmapped",
    "demography_conflict", "baseline_coverage",
    "unit_inconsistent", "unit_missing", "quantity_value_conflict",
    "enum_value_invalid", "public_facets", "overview_row",
)

# ---------------------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------------------

HAS_PARTICIPANTS = "SELECT EXISTS (SELECT 1 FROM hm.participant_ordinal WHERE release = %(release)s)"

# release_check_pass_all.sql's INSERT. Returns each check and whether it replaced a row
# (xmax <> 0 on a row that ON CONFLICT updated).
RECORD_ALL_PASSED = """
INSERT INTO hm.release_check (release, check_name, expected, actual, passed, checked_at)
SELECT %(release)s, check_name, 0, 0, true, pg_catalog.now()
FROM pg_catalog.unnest(%(checks)s::text[]) AS check_name
ON CONFLICT (release, check_name) DO UPDATE
  SET expected   = EXCLUDED.expected,
      actual     = EXCLUDED.actual,
      passed     = EXCLUDED.passed,
      checked_at = EXCLUDED.checked_at
RETURNING check_name, xmax <> 0 AS replaced
"""


# ---------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------


@dataclass
class ReleaseCheckResult:
    release: str
    run_dir: Path
    recorded: list[str] = field(default_factory=list)   # every check written
    replaced: list[str] = field(default_factory=list)   # of those, the ones that already had a row
    has_participants: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "run_dir": str(self.run_dir),
            "recorded": self.recorded,
            "replaced": self.replaced,
            "has_participants": self.has_participants,
            "verified": False,  # nothing is checked: development only
        }


def record_checks_passed(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    command: str = "load-checks",
) -> ReleaseCheckResult:
    """Record every release check as passed for the release in release_dir (its name is the
    folder's name), without checking anything. DEVELOPMENT ONLY: see the module docstring."""
    release = resolve_release(release_dir).name
    params = {"release": release, "checks": list(CHECK_NAMES)}

    with RunLog(log_dir, command) as run_log:
        result = ReleaseCheckResult(release=release, run_dir=run_log.dir)
        log.warning("recording all %d release checks as passed for release %s WITHOUT checking anything "
                    "(development only)", len(CHECK_NAMES), release)

        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                lock_release(conn, release)
                (result.has_participants,) = conn.execute(HAS_PARTICIPANTS, params).fetchone()
                if not result.has_participants:
                    log.warning("release %s has no participants in hm.participant_ordinal; recording the checks "
                                "anyway", release)
                for check_name, replaced in conn.execute(RECORD_ALL_PASSED, params):
                    result.recorded.append(check_name)
                    if replaced:
                        result.replaced.append(check_name)
            log.info("recorded %d release checks as passed for release %s (%d replaced earlier rows)",
                     len(result.recorded), release, len(result.replaced))

        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
