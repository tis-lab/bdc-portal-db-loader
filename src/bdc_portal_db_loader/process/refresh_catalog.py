"""process-02-refresh-catalog: db/sql/synthetic/02_refresh_catalog.sql, in bdc_dp_metadata.

Refreshes the catalog entries of a release that process-01-refresh-index has processed:
catalog.release (created with status 'loading' if missing; an existing row is left as it
is), catalog.study, catalog.term, catalog.term_closure and catalog.term_availability.
Existing labels, descriptions and release settings are kept.

The file takes its input from a handoff that 01_refresh_index.sql leaves in its session
and the user copies to the metadata connection. This command needs no handoff: it reads
the same values from bdc_dp_hm_index itself (PAYLOAD below: the queries 01's DO block ends
with, unchanged), then runs the file's DO block (REFRESH_CATALOG, verbatim; a unit test
compares them) with that payload as synthetic.payload. So it runs on its own, at any time
after process-01-refresh-index, and can be rerun.

Because nothing is handed over, it checks that 01 has run for the release and that what it
reads still matches what 01 published, and stops otherwise (CHECK_PUBLISHED):
- the release has rows in hm.public_summary (01 has run, and load-participant hasn't
  started the release over since);
- the terms it would write are exactly the release's single-term rows of public_summary
  (no event load has changed the terms since).

Study labels come from ResearchStudy files in the release folder
(<study>/harmonized/*ResearchStudy*.jsonl): a record's name (else title) and description,
matched to the study by its id. Without one, a study's title is "Synthetic study: <id>"
and it has no description, as in 01.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.common import lock_release
from bdc_portal_db_loader.process.common import (
    capture_notices,
    core_fingerprint,
    parse_extra_terms,
    public_terms,
    set_local,
)
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, METADATA_DB, ConnectionSettings
from bdc_portal_db_loader.sources import find_class_files, read_lines, resolve_release

log = logging.getLogger(__name__)

COMMAND = "process-02-refresh-catalog"
SQL_FILE = "02_refresh_catalog.sql"
DEFAULT_LOCK_TIMEOUT = "10s"

# ---------------------------------------------------------------------------------------
# bdc_dp_hm_index: what 01's handoff holds, read again
# ---------------------------------------------------------------------------------------

# Study labels from the release's ResearchStudy files (lines that aren't JSON objects with
# an id are ignored), keyed by the study id; for each id, the first record in text order.
STUDY_META_FILES = """
SELECT coalesce(jsonb_object_agg(id,data),'{}') FROM
      (SELECT DISTINCT ON(id) id,data FROM (
         SELECT d->>'id' AS id, d AS data
         FROM unnest(%(lines)s::text[]) AS line (text)
         CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(line.text, 'jsonb') THEN line.text::jsonb END AS d) j
         WHERE jsonb_typeof(d) = 'object' AND d->>'id' IS NOT NULL) s
       ORDER BY id,data::text) t
"""

# The handoff 01_refresh_index.sql builds at its end, from the same queries over the same
# tables (r is %(release)s, source_meta is %(meta)s: the study labels). The core fingerprint
# comes in as %(fingerprint)s, computed by common.core_fingerprint (streamed: building the
# snapshot here, as 01 does, takes the server process to almost 900 MB on V2). Its warnings are 01's group_range
# warnings, recomputed; 02 doesn't use them.
PAYLOAD = """
WITH studies AS (
  SELECT coalesce(jsonb_agg(jsonb_build_object('id',s,'title',coalesce(source_meta->s->>'name',source_meta->s->>'title','Synthetic study: '||s),'description',source_meta->s->>'description') ORDER BY s COLLATE "C"),'[]') AS body
    FROM (SELECT DISTINCT research_study_id s FROM hm.participant_ordinal WHERE release=%(release)s) q
    CROSS JOIN (SELECT %(meta)s::jsonb AS source_meta) m
), terms AS (
  SELECT coalesce(jsonb_agg(jsonb_build_object('curie',concept,'class',cls) ORDER BY concept COLLATE "C"),'[]') AS body FROM (
    SELECT c.ancestor concept,min(e.source_class) cls FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant WHERE c.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[]) GROUP BY c.ancestor) q
), closure_data AS (
  SELECT coalesce(jsonb_agg(jsonb_build_object('ancestor',ancestor,'descendant',descendant) ORDER BY ancestor COLLATE "C",descendant COLLATE "C"),'[]') AS body
    FROM hm.term_closure WHERE release=%(release)s
      AND ancestor IN (SELECT value->>'curie' FROM terms, jsonb_array_elements(terms.body))
      AND descendant IN (SELECT value->>'curie' FROM terms, jsonb_array_elements(terms.body))
), availability AS (
  SELECT coalesce(jsonb_agg(jsonb_build_object('curie',filter_terms[1],'study',s) ORDER BY filter_terms[1] COLLATE "C",s COLLATE "C"),'[]') AS body
    FROM hm.public_summary CROSS JOIN LATERAL unnest(listed_studies) s WHERE release=%(release)s AND cardinality(filter_terms)=1
), warnings AS (
  SELECT coalesce(jsonb_agg('No group_range for '||consent_group||': shared across studies or noncontiguous ordinals; source preserved' ORDER BY consent_group),'[]') AS body
    FROM (SELECT consent_group,min(ordinal) lo,max(ordinal) hi,count(*) n,count(DISTINCT research_study_id) study_count
          FROM hm.participant_ordinal WHERE release=%(release)s GROUP BY consent_group) g
    WHERE NOT (study_count=1 AND hi::bigint-lo+1=n)
)
SELECT jsonb_build_object('format','synthetic-support-v3','release',%(release)s::text,
         'core_fingerprint',%(fingerprint)s::text,
         'studies',studies.body,'terms',terms.body,'closure',closure_data.body,
         'availability',availability.body,'warnings',warnings.body)
FROM studies, terms, closure_data, availability, warnings
"""

# Has 01 run, and does what it published still match the terms? Returns the release's
# public rows and the terms that are in only one of terms and single-term public rows.
CHECK_PUBLISHED = """
WITH terms AS (
  SELECT DISTINCT c.ancestor AS curie FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant
  WHERE c.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[])
), published AS (
  SELECT filter_terms[1] AS curie FROM hm.public_summary WHERE release=%(release)s AND cardinality(filter_terms)=1
)
SELECT (SELECT count(*) FROM hm.public_summary WHERE release=%(release)s),
       ARRAY(SELECT coalesce(t.curie, p.curie) FROM terms t FULL JOIN published p ON p.curie = t.curie
             WHERE t.curie IS NULL OR p.curie IS NULL ORDER BY 1 LIMIT 5)
"""

# ---------------------------------------------------------------------------------------
# bdc_dp_metadata: the file
# ---------------------------------------------------------------------------------------

# The file's DO block, verbatim. Run without parameters, so its % signs are left alone.
REFRESH_CATALOG = r"""
DO $catalog$
#variable_conflict use_column
DECLARE
  payload jsonb := nullif(current_setting('synthetic.payload',true),'')::jsonb;
  r text; entry jsonb; old_release jsonb; current_release jsonb;
BEGIN
  IF payload IS NULL OR payload->>'format' IS DISTINCT FROM 'synthetic-support-v3' THEN
    RAISE EXCEPTION 'First execute the handoff SQL returned by 01_refresh_index.sql';
  END IF;
  r:=payload->>'release';
  IF r IS NULL OR r !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,30}$'
     OR jsonb_typeof(payload->'studies') IS DISTINCT FROM 'array'
     OR jsonb_typeof(payload->'terms') IS DISTINCT FROM 'array'
     OR jsonb_typeof(payload->'closure') IS DISTINCT FROM 'array'
     OR jsonb_typeof(payload->'availability') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'Invalid handoff payload'; END IF;
  PERFORM pg_advisory_xact_lock(hashtext('synthetic-sql-catalog:'||r));
  SELECT to_jsonb(t) INTO old_release FROM catalog.release t WHERE release=r FOR UPDATE;
  IF old_release IS NULL THEN
    INSERT INTO catalog.release(release,delta_version,schema_version,kg_version,status,loaded_at)
      VALUES(r,0,'synthetic-support-v3','synthetic-observed-closure','loading',now());
  END IF;
  FOR entry IN SELECT value FROM jsonb_array_elements(payload->'studies') LOOP
    INSERT INTO catalog.study(release,research_study_id,accession,title,description)
      VALUES(r,entry->>'id','SYNTHETIC:'||(entry->>'id'),entry->>'title',entry->>'description') ON CONFLICT DO NOTHING;
  END LOOP;
  FOR entry IN SELECT value FROM jsonb_array_elements(payload->'terms') LOOP
    IF EXISTS(SELECT FROM catalog.term WHERE release=r AND curie=entry->>'curie' AND bdchm_class<>entry->>'class') THEN
      RAISE EXCEPTION 'Existing catalog class conflicts for concept %',entry->>'curie';
    END IF;
    INSERT INTO catalog.term(release,curie,label,ontology,ontology_version,bdchm_class,summary_class)
      VALUES(r,entry->>'curie','Synthetic label: '||(entry->>'curie'),split_part(entry->>'curie',':',1),
             'synthetic-observed-closure',entry->>'class',(entry->>'class')||'Summary') ON CONFLICT DO NOTHING;
  END LOOP;
  INSERT INTO catalog.term_closure(release,ancestor,descendant)
    SELECT r,value->>'ancestor',value->>'descendant' FROM jsonb_array_elements(payload->'closure') ON CONFLICT DO NOTHING;
  -- Copy availability from the published index rows.
  DELETE FROM catalog.term_availability WHERE release=r;
  INSERT INTO catalog.term_availability(release,curie,research_study_id)
    SELECT DISTINCT r,value->>'curie',value->>'study' FROM jsonb_array_elements(payload->'availability');
  SELECT to_jsonb(t) INTO current_release FROM catalog.release t WHERE release=r;
  IF old_release IS NOT NULL AND old_release IS DISTINCT FROM current_release THEN RAISE EXCEPTION 'Existing release metadata changed'; END IF;
  RAISE NOTICE 'Catalog refreshed for %. Existing release pins/status, descriptions and labels preserved. Source core fingerprint: %',r,payload->>'core_fingerprint';
  RAISE NOTICE 'No consent decisions, access records, or baseline choices were invented. New release metadata stays loading; this is a synthetic test publisher, not a governed release activation.';
END
$catalog$;
"""

# The file's closing SELECT, verbatim.
REFRESH_CATALOG_RESULT = """
SELECT current_setting('synthetic.payload')::jsonb->>'release' AS release,
       current_setting('synthetic.payload')::jsonb->>'core_fingerprint' AS index_core_fingerprint,
       'Catalog support refreshed; no role/grant/schema changes' AS result
"""

# What the catalog holds for the release afterwards.
CATALOG_COUNTS = """
SELECT (SELECT status FROM catalog.release WHERE release = %(release)s),
       (SELECT count(*) FROM catalog.study             WHERE release = %(release)s),
       (SELECT count(*) FROM catalog.term              WHERE release = %(release)s),
       (SELECT count(*) FROM catalog.term_closure      WHERE release = %(release)s),
       (SELECT count(*) FROM catalog.term_availability WHERE release = %(release)s)
"""


@dataclass
class RefreshCatalogResult:
    release: str
    run_dir: Path
    core_fingerprint: str | None = None
    study_label_files: int = 0                                    # ResearchStudy files read
    release_status: str | None = None
    studies: int = 0
    terms: int = 0
    term_closure: int = 0
    term_availability: int = 0
    notices: list[str] = field(default_factory=list)
    handoff: dict[str, Any] | None = None   # what it read in place of 01's handoff; not in summary.json

    def summary(self) -> str:
        return (f"catalog release status {self.release_status}: {self.studies} studies, {self.terms} terms, "
                f"{self.term_closure} closure rows, {self.term_availability} availability rows; "
                f"core fingerprint {self.core_fingerprint}")

    def to_dict(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Path) else v) for k, v in self.__dict__.items() if k != "handoff"}


def refresh_catalog(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    extra_terms: str | None = None,
    lock_timeout: str = DEFAULT_LOCK_TIMEOUT,
    command: str = COMMAND,
) -> RefreshCatalogResult:
    """Run 02_refresh_catalog.sql for the release in release_dir (its name is the folder's
    name), with the handoff read from bdc_dp_hm_index. Run process-01-refresh-index first."""
    source = resolve_release(release_dir)
    release = source.name
    params = {"release": release}
    extras = parse_extra_terms(extra_terms)
    with RunLog(log_dir, command) as run_log:
        result = RefreshCatalogResult(release=release, run_dir=run_log.dir)
        log.info("%s for release %s as %s", SQL_FILE, release, settings.describe())

        # The handoff, from a consistent snapshot of bdc_dp_hm_index, under the release lock.
        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                lock_release(conn, release)
                # The public terms, as in process-01: observed concepts plus the extra terms. Pass the same
                # --extra-terms as process-01 was run with, or the check below reports a mismatch.
                hm_params = {**params, "public_terms": public_terms(conn, release, extras)}
                public_rows, differing = conn.execute(CHECK_PUBLISHED, hm_params).fetchone()
                if not public_rows:
                    raise LoaderError(
                        f"release {release} has nothing in hm.public_summary: run process-01-refresh-index first "
                        "(nothing was written)"
                    )
                if differing:
                    raise LoaderError(
                        f"release {release}: the terms in hm.event no longer match what process-01-refresh-index "
                        f"published (e.g. {', '.join(differing)}); run it again first (nothing was written)"
                    )
                meta: dict[str, Any] = {}
                files = find_class_files(source, "ResearchStudy", warn_missing=False)
                if files:
                    lines = [line.text for f in files for line in read_lines(f.path)]
                    (meta,) = conn.execute(STUDY_META_FILES, {"lines": lines}).fetchone()
                result.study_label_files = len(files)
                fingerprint, _ = core_fingerprint(conn, release)
                (payload,) = conn.execute(PAYLOAD, {**hm_params, "meta": json.dumps(meta),
                                                    "fingerprint": fingerprint}).fetchone()
        result.handoff = payload
        result.core_fingerprint = payload["core_fingerprint"]
        log.info("read the handoff from %s: %d studies, %d terms, %d closure rows, %d availability rows; "
                 "core fingerprint %s; study labels from %d ResearchStudy file(s)", HM_INDEX_DB, len(payload["studies"]),
                 len(payload["terms"]), len(payload["closure"]), len(payload["availability"]),
                 result.core_fingerprint, result.study_label_files)

        with settings.connect(METADATA_DB) as conn:
            result.notices = capture_notices(conn, command)
            with conn.transaction():
                set_local(conn, {"lock_timeout": lock_timeout, "synthetic.payload": json.dumps(payload)})
                try:
                    conn.execute(REFRESH_CATALOG)
                except psycopg.errors.LockNotAvailable as e:
                    raise LoaderError(
                        f"release {release}: waited {lock_timeout} (--lock-timeout) for a lock and gave up; another "
                        f"{COMMAND} of this release is still running. Nothing was changed. "
                        f"({str(e).strip().splitlines()[0]})"
                    ) from e
                conn.execute(REFRESH_CATALOG_RESULT).fetchone()
            (result.release_status, result.studies, result.terms, result.term_closure,
             result.term_availability) = conn.execute(CATALOG_COUNTS, params).fetchone()
        log.info("release %s: %s", release, result.summary())
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
