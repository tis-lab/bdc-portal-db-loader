"""process-04-audit-index-age: db/sql/synthetic/04_audit_index_age.sql, in bdc_dp_hm_index.

Compares each participant's stored index age (hm.participant_attribute.age_at_index_days)
with the raw Participant.age_at_index, by participant id, and returns three result sets;
changes nothing:

1. Session: database, session and current user, release.
2. Audit status per study: participants per audit_status, which is the first of
   NO_RAW_PARTICIPANT, NO_ATTRIBUTE_ROW, AGE_MISMATCH, SOURCE_AGE_INVALID_OR_CONFLICTING,
   MATCH_MISSING_AGE, MATCH_POPULATED_AGE.
3. Records needing investigation: every participant not MATCH_*. No rows for a clean load.

The queries (QUERIES) are the file's (a unit test compares them), run as the file runs
them: in a REPEATABLE READ READ ONLY transaction with a statement_timeout (60s, an option
here), reading the release from synthetic.release. One change: the raw Participant records
come from the release folder's Participant files, the files load-participant read, instead
of a raw-records table. Their lines are sent to the database as %(lines)s, and the queries'
source_records CTE parses them (lines that aren't JSON are ignored) and keeps the same rows
(DISTINCT id, data of the release's participants). Unlike a shared table, the files hold
only this release's records. All the release's Participant lines are held in memory and
sent with each of the two audit queries.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.process.common import ResultSet, fetch, set_local
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, ConnectionSettings
from bdc_portal_db_loader.sources import find_class_files, read_lines, resolve_release

log = logging.getLogger(__name__)

COMMAND = "process-04-audit-index-age"
SQL_FILE = "04_audit_index_age.sql"
DEFAULT_STATEMENT_TIMEOUT = "60s"

# (title, query), in the file's order. The audit queries take the release's Participant
# lines as %(lines)s; the first query takes no parameters.
QUERIES = (
    ("Session", """
SELECT current_database(),session_user,current_user,current_setting('synthetic.release') AS release
"""),

    ("Audit status per study", """
WITH selected AS (
    SELECT p.ordinal, p.participant_id, p.research_study_id,
           a.ordinal IS NOT NULL AS has_attribute_row,
           a.age_at_index_days AS stored_index_days,
           a.age_at_baseline_days AS stored_baseline_days
    FROM hm.participant_ordinal p
    LEFT JOIN hm.participant_attribute a ON a.release=p.release AND a.ordinal=p.ordinal
    WHERE p.release=current_setting('synthetic.release')
), source_records AS (
    SELECT DISTINCT j.id, j.data
    FROM (SELECT d->>'id' AS id, d AS data
          FROM unnest(%(lines)s::text[]) AS line (text)
          CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(line.text, 'jsonb') THEN line.text::jsonb END AS d) parsed
          WHERE jsonb_typeof(d) = 'object') j
    JOIN selected p ON p.participant_id=j.id
), parsed AS (
    SELECT id, data->'age_at_index' AS raw_age,
           coalesce(jsonb_typeof(data->'age_at_index'),'null') <> 'null' AS has_age,
           CASE WHEN jsonb_typeof(data->'age_at_index')='number' THEN
               CASE WHEN (data->>'age_at_index')::numeric = trunc((data->>'age_at_index')::numeric)
                      AND (data->>'age_at_index')::numeric BETWEEN -2147483648 AND 2147483647
                    THEN (data->>'age_at_index')::numeric::integer END
           END AS age
    FROM source_records
), source_age AS (
    SELECT id, count(*) AS source_versions,
           jsonb_agg(DISTINCT coalesce(raw_age,'null'::jsonb)) AS source_age_values,
           bool_or(has_age AND age IS NULL) AS invalid_age,
           count(DISTINCT age)>1 AS conflicting_ages,
           CASE WHEN count(DISTINCT age)=1 AND bool_and(age IS NOT NULL OR NOT has_age)
                THEN min(age) END AS expected_index_days
    FROM parsed GROUP BY id
), compared AS (
    SELECT p.*, s.source_versions, s.source_age_values, s.expected_index_days,
           coalesce(s.invalid_age,false) AS invalid_age,
           coalesce(s.conflicting_ages,false) AS conflicting_ages,
           CASE
             WHEN s.id IS NULL THEN 'NO_RAW_PARTICIPANT'
             WHEN NOT p.has_attribute_row THEN 'NO_ATTRIBUTE_ROW'
             WHEN p.stored_index_days IS DISTINCT FROM s.expected_index_days THEN 'AGE_MISMATCH'
             WHEN s.invalid_age OR s.conflicting_ages THEN 'SOURCE_AGE_INVALID_OR_CONFLICTING'
             WHEN s.expected_index_days IS NULL THEN 'MATCH_MISSING_AGE'
             ELSE 'MATCH_POPULATED_AGE'
           END AS audit_status
    FROM selected p LEFT JOIN source_age s ON s.id=p.participant_id
)
SELECT research_study_id,audit_status,count(*) AS participants
FROM compared GROUP BY research_study_id,audit_status
ORDER BY research_study_id,audit_status
"""),

    ("Records needing investigation", """
WITH selected AS (
    SELECT p.ordinal, p.participant_id, p.research_study_id,
           a.ordinal IS NOT NULL AS has_attribute_row,
           a.age_at_index_days AS stored_index_days,
           a.age_at_baseline_days AS stored_baseline_days
    FROM hm.participant_ordinal p
    LEFT JOIN hm.participant_attribute a ON a.release=p.release AND a.ordinal=p.ordinal
    WHERE p.release=current_setting('synthetic.release')
), source_records AS (
    SELECT DISTINCT j.id, j.data
    FROM (SELECT d->>'id' AS id, d AS data
          FROM unnest(%(lines)s::text[]) AS line (text)
          CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(line.text, 'jsonb') THEN line.text::jsonb END AS d) parsed
          WHERE jsonb_typeof(d) = 'object') j
    JOIN selected p ON p.participant_id=j.id
), parsed AS (
    SELECT id, data->'age_at_index' AS raw_age,
           coalesce(jsonb_typeof(data->'age_at_index'),'null') <> 'null' AS has_age,
           CASE WHEN jsonb_typeof(data->'age_at_index')='number' THEN
               CASE WHEN (data->>'age_at_index')::numeric = trunc((data->>'age_at_index')::numeric)
                      AND (data->>'age_at_index')::numeric BETWEEN -2147483648 AND 2147483647
                    THEN (data->>'age_at_index')::numeric::integer END
           END AS age
    FROM source_records
), source_age AS (
    SELECT id, count(*) AS source_versions,
           jsonb_agg(DISTINCT coalesce(raw_age,'null'::jsonb)) AS source_age_values,
           bool_or(has_age AND age IS NULL) AS invalid_age,
           count(DISTINCT age)>1 AS conflicting_ages,
           CASE WHEN count(DISTINCT age)=1 AND bool_and(age IS NOT NULL OR NOT has_age)
                THEN min(age) END AS expected_index_days
    FROM parsed GROUP BY id
), compared AS (
    SELECT p.*, s.source_versions, s.source_age_values, s.expected_index_days,
           coalesce(s.invalid_age,false) AS invalid_age,
           coalesce(s.conflicting_ages,false) AS conflicting_ages,
           CASE
             WHEN s.id IS NULL THEN 'NO_RAW_PARTICIPANT'
             WHEN NOT p.has_attribute_row THEN 'NO_ATTRIBUTE_ROW'
             WHEN p.stored_index_days IS DISTINCT FROM s.expected_index_days THEN 'AGE_MISMATCH'
             WHEN s.invalid_age OR s.conflicting_ages THEN 'SOURCE_AGE_INVALID_OR_CONFLICTING'
             WHEN s.expected_index_days IS NULL THEN 'MATCH_MISSING_AGE'
             ELSE 'MATCH_POPULATED_AGE'
           END AS audit_status
    FROM selected p LEFT JOIN source_age s ON s.id=p.participant_id
)
SELECT ordinal,participant_id,research_study_id,stored_index_days,stored_baseline_days,
       source_versions,source_age_values,expected_index_days,invalid_age,conflicting_ages,audit_status
FROM compared
WHERE audit_status NOT IN ('MATCH_MISSING_AGE','MATCH_POPULATED_AGE')
ORDER BY research_study_id,ordinal
"""),
)

@dataclass
class AuditIndexAgeResult:
    release: str
    run_dir: Path
    participant_lines: int = 0
    result_sets: list[ResultSet] = field(default_factory=list)

    @property
    def needing_investigation(self) -> int:
        return len(self.result_sets[2].rows) if len(self.result_sets) > 2 else 0

    def summary(self) -> str:
        statuses: dict[str, int] = {}
        if len(self.result_sets) > 1:
            for _study, status, n in self.result_sets[1].rows:
                statuses[status] = statuses.get(status, 0) + n
        return (", ".join(f"{s} {n}" for s, n in sorted(statuses.items())) or "no participants") + \
            f"; {self.needing_investigation} needing investigation"

    def to_dict(self) -> dict[str, Any]:
        return {"release": self.release, "run_dir": str(self.run_dir),
                "participant_lines": self.participant_lines, "needing_investigation": self.needing_investigation,
                "result_sets": [r.to_dict() for r in self.result_sets]}


def audit_index_age(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    statement_timeout: str = DEFAULT_STATEMENT_TIMEOUT,
    command: str = COMMAND,
) -> AuditIndexAgeResult:
    """Run 04_audit_index_age.sql's queries for the release in release_dir (its name is the
    folder's name), with the raw Participant records from its Participant files. Read-only."""
    release_source = resolve_release(release_dir)
    release = release_source.name
    with RunLog(log_dir, command) as run_log:
        result = AuditIndexAgeResult(release=release, run_dir=run_log.dir)
        files = find_class_files(release_source, "Participant")
        if not files:
            raise LoaderError(f"no Participant files in {release_source.path}; is it a release folder?")
        lines = [line.text for f in files for line in read_lines(f.path)]
        result.participant_lines = len(lines)
        params = {"lines": lines}
        log.info("raw Participant records: %d lines from %d file(s)", len(lines), len(files))
        log.info("%s for release %s as %s", SQL_FILE, release, settings.describe())
        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                set_local(conn, {"statement_timeout": statement_timeout, "synthetic.release": release})
                for index, (title, query) in enumerate(QUERIES):
                    result.result_sets.append(fetch(conn, title, query, params if index > 0 else None))
        log.info("release %s: %s", release, result.summary())
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
