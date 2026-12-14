-- Refresh catalog entries for the release processed by step 01.
-- Run in bdc_dp_metadata with the existing rebuild_job role or owner privileges.
-- First execute the metadata_handoff_sql cell from step 01 in this connection.
-- Existing release settings, labels and descriptions are kept.
-- No schema or permission changes are needed. Run ROLLBACK first if needed.
BEGIN;
SET LOCAL lock_timeout = '10s';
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
COMMIT;
SELECT current_setting('synthetic.payload')::jsonb->>'release' AS release,
       current_setting('synthetic.payload')::jsonb->>'core_fingerprint' AS index_core_fingerprint,
       'Catalog support refreshed; no role/grant/schema changes' AS result;
-- The handoff setting belongs to this connection and disappears when it closes.
