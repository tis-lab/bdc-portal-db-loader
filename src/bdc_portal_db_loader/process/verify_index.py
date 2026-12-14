"""process-03-verify-index: db/sql/synthetic/03_verify_index.sql, in bdc_dp_hm_index.

Reads the release's tables and returns four result sets; changes nothing:

1. Row counts: participant_ordinal, participant_attribute, event, release_check,
   group_range, term_closure, term_member and public_summary.
2. Overview row: the release's public_summary row without filter terms.
3. Ages per study: participants, attribute rows, populated index and baseline ages,
   equal index and baseline ages, and the index-age range.
4. Published participant facets: the overview row's participants facets (the age bins).

The queries (QUERIES) are the file's, verbatim; a unit test compares them. They read the
release from synthetic.release, which the command sets. The file runs the first inside
BEGIN READ ONLY ... COMMIT and the rest outside a transaction; the command runs all four in
one read-only transaction, so they see the same data.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bdc_portal_db_loader.process.common import ResultSet, fetch, set_local
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

COMMAND = "process-03-verify-index"
SQL_FILE = "03_verify_index.sql"

# (title, query), in the file's order. Run without parameters.
QUERIES = (
    ("Row counts", """
SELECT 'participant_ordinal' AS table_name,count(*) AS rows FROM hm.participant_ordinal WHERE release=current_setting('synthetic.release')
UNION ALL SELECT 'participant_attribute',count(*) FROM hm.participant_attribute WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'event',count(*) FROM hm.event WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'release_check (preserved)',count(*) FROM hm.release_check WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'group_range',count(*) FROM hm.group_range WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'term_closure',count(*) FROM hm.term_closure WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'term_member',count(*) FROM hm.term_member WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'public_summary',count(*) FROM hm.public_summary WHERE release=current_setting('synthetic.release')
"""),

    ("Overview row", """
SELECT release,filter_terms,total_status,total_count,listed_studies,suppressed_study_count,facets
FROM hm.public_summary WHERE release=current_setting('synthetic.release') AND cardinality(filter_terms)=0
"""),

    ("Ages per study", """
SELECT p.research_study_id,
       count(*) AS participants,
       count(a.ordinal) AS attribute_rows,
       count(a.age_at_index_days) AS populated_index_ages,
       count(a.age_at_baseline_days) AS populated_baseline_ages,
       count(*) FILTER (WHERE a.age_at_index_days IS NOT NULL
                         AND a.age_at_index_days = a.age_at_baseline_days) AS equal_index_and_baseline,
    min(a.age_at_index_days) AS minimum_index_days,
       max(a.age_at_index_days) AS maximum_index_days
FROM hm.participant_ordinal p
         LEFT JOIN hm.participant_attribute a ON a.release=p.release AND a.ordinal=p.ordinal
WHERE p.release=current_setting('synthetic.release')
GROUP BY p.research_study_id ORDER BY p.research_study_id
"""),

    ("Published participant facets", """
SELECT release, filter_terms, facets->'participants' AS published_participant_facets
FROM hm.public_summary
WHERE release=current_setting('synthetic.release') AND cardinality(filter_terms)=0
"""),
)


@dataclass
class VerifyIndexResult:
    release: str
    run_dir: Path
    result_sets: list[ResultSet] = field(default_factory=list)

    def summary(self) -> str:
        counts = {row[0]: row[1] for row in self.result_sets[0].rows} if self.result_sets else {}
        return ", ".join(f"{table} {n}" for table, n in counts.items())

    def to_dict(self) -> dict[str, Any]:
        return {"release": self.release, "run_dir": str(self.run_dir),
                "result_sets": [r.to_dict() for r in self.result_sets]}


def verify_index(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    command: str = COMMAND,
) -> VerifyIndexResult:
    """Run 03_verify_index.sql's queries for the release in release_dir (its name is the
    folder's name). Read-only."""
    release = resolve_release(release_dir).name
    with RunLog(log_dir, command) as run_log:
        result = VerifyIndexResult(release=release, run_dir=run_log.dir)
        log.info("%s for release %s as %s", SQL_FILE, release, settings.describe())
        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                set_local(conn, {"synthetic.release": release})
                for title, query in QUERIES:
                    result.result_sets.append(fetch(conn, title, query))
        log.info("release %s: %s", release, result.summary())
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
