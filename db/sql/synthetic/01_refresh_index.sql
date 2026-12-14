-- Refresh search-support tables from an already loaded synthetic release.
-- Run in bdc_dp_hm_index with the existing rebuild_job role or owner privileges.
-- The participant, attribute, event and release-check rows are left as they are.
-- No schema or permission changes are needed.
--
-- Set these in the same session before running the file:
--   SET synthetic.release = '2026.10';
--   SET synthetic.confirm = 'true';
-- Optional: SET synthetic.max_terms = '100';
-- Optional: SET synthetic.extra_terms = 'MONDO:0005015,HP:0000822';
--   Public terms are the release's observed concepts plus these extra CURIEs (an extra term is used only
--   if it has an observed descendant). hm.term_closure may hold thousands of ancestors, for example the
--   full Monarch closure. They are used to find descendants, but only the public terms get membership
--   rows, public summary rows and catalog terms.
-- Pause other loaders while this runs; it locks the source tables against writes.
-- If a previous transaction failed, run ROLLBACK first.
-- When finished, copy metadata_handoff_sql to the metadata connection for step 02.
BEGIN;
SET LOCAL lock_timeout = '10s';
DO $refresh$
#variable_conflict use_column
DECLARE
  r text := nullif(current_setting('synthetic.release',true),'');
  max_terms integer := coalesce(nullif(current_setting('synthetic.max_terms',true),''),'100')::integer;
  threshold constant integer := 10;
  before_core jsonb; after_core jsonb;
  aliases jsonb := '{"ethnicity": {"HISPANIC_OR_LATINO": "HISPANIC_OR_LATINO", "NOT_HISPANIC_OR_LATINO": "NOT_HISPANIC_OR_LATINO", "OMOP:38003563": "HISPANIC_OR_LATINO", "OMOP:38003564": "NOT_HISPANIC_OR_LATINO"}, "race": {"AMERICAN_INDIAN_OR_ALASKA_NATIVE": "AMERICAN_INDIAN_OR_ALASKA_NATIVE", "ASIAN": "ASIAN", "BLACK_OR_AFRICAN_AMERICAN": "BLACK_OR_AFRICAN_AMERICAN", "MIDDLE_EASTERN_OR_NORTH_AFRICAN": "MIDDLE_EASTERN_OR_NORTH_AFRICAN", "MORE_THAN_ONE_RACE": "MORE_THAN_ONE_RACE", "NATIVE_HAWAIIAN_OR_OTHER_PACIFIC_ISLANDER": "NATIVE_HAWAIIAN_OR_OTHER_PACIFIC_ISLANDER", "OMOP:38003615": "MIDDLE_EASTERN_OR_NORTH_AFRICAN", "OMOP:45880900": "MORE_THAN_ONE_RACE", "OMOP:8515": "ASIAN", "OMOP:8516": "BLACK_OR_AFRICAN_AMERICAN", "OMOP:8527": "WHITE", "OMOP:8552": "UNKNOWN", "OMOP:8557": "NATIVE_HAWAIIAN_OR_OTHER_PACIFIC_ISLANDER", "OMOP:8657": "AMERICAN_INDIAN_OR_ALASKA_NATIVE", "UNKNOWN": "UNKNOWN", "WHITE": "WHITE"}, "relationship": {"BLOOD_RELATIVE": "BLOOD_RELATIVE", "NATURAL_BROTHER": "NATURAL_BROTHER", "NATURAL_CHILD": "NATURAL_CHILD", "NATURAL_FATHER": "NATURAL_FATHER", "NATURAL_MOTHER": "NATURAL_MOTHER", "NATURAL_PARENT": "NATURAL_PARENT", "NATURAL_SIBLING": "NATURAL_SIBLING", "NATURAL_SISTER": "NATURAL_SISTER", "OMOP:4029630": "NATURAL_PARENT", "OMOP:4053608": "BLOOD_RELATIVE", "OMOP:4218412": "NATURAL_SIBLING", "OMOP:4251326": "NATURAL_SISTER", "OMOP:4263682": "NATURAL_BROTHER", "OMOP:4277283": "NATURAL_MOTHER", "OMOP:4321888": "NATURAL_FATHER", "OMOP:4326600": "NATURAL_CHILD", "OMOP:45884467": "ONESELF", "ONESELF": "ONESELF"}, "sex": {"FEMALE": "FEMALE", "MALE": "MALE", "OMOP:8507": "MALE", "OMOP:8532": "FEMALE", "OMOP:8552": "UNKNOWN", "UNKNOWN": "UNKNOWN"}}'::jsonb;
  populations jsonb; planned jsonb := '[]'; candidates jsonb := '{}'; safe_sets jsonb := '[]'; released jsonb := '{}';
  row_data jsonb; bucket jsonb; child jsonb; entry jsonb; facets jsonb; roots jsonb; children jsonb;
  members integer[]; other_members integer[]; set_key text; state text; noisy integer;
  group_row record; candidate record; term_count integer; bad integer;
  public_terms text[]; extra_terms text[];
  studies jsonb; terms jsonb; availability jsonb; closure_data jsonb; warnings jsonb := '[]';
  source_oid oid;
  phase integer; atoms jsonb; next_atoms jsonb; atom jsonb;
  inside_members integer[]; outside_members integer[];
  totals jsonb := '{}'; eligible_facets jsonb := '{}';
  secret text := current_setting('synthetic.noise_key',true);
  key_bytes bytea; ipad bytea; opad bytea; bits bytea; digest bytea;
  pos integer; ord integer; hash_value bigint;

  payload jsonb; source_meta jsonb := '{}'; fingerprint text;
BEGIN
  IF r IS NULL OR r !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,30}$' THEN
    RAISE EXCEPTION 'Set synthetic.release to the existing release (for example 2026.10)';
  END IF;
  IF current_setting('synthetic.confirm',true) IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'Set synthetic.confirm=true only for confirmed synthetic data';
  END IF;
  IF max_terms < 1 OR max_terms > 500 THEN RAISE EXCEPTION 'synthetic.max_terms must be 1..500'; END IF;
  IF secret IS NULL OR length(secret)<32 THEN RAISE EXCEPTION 'Set synthetic.noise_key to the existing middleware synthetic noise key (32+ characters)'; END IF;
  IF current_setting('synthetic.accept_demo_republication',true) IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'This changes an existing synthetic publication; confirm an isolated demo with synthetic.accept_demo_republication=true';
  END IF;
  key_bytes:=convert_to(secret,'UTF8');
  IF octet_length(key_bytes)>64 THEN key_bytes:=sha256(key_bytes); END IF;
  key_bytes:=key_bytes||decode(repeat('00',64-octet_length(key_bytes)),'hex');
  ipad:=key_bytes; opad:=key_bytes;
  FOR pos IN 0..63 LOOP
    ipad:=set_byte(ipad,pos,get_byte(key_bytes,pos)#54);
    opad:=set_byte(opad,pos,get_byte(key_bytes,pos)#92);
  END LOOP;
  PERFORM pg_advisory_xact_lock(hashtext('synthetic-sql-index:'||r));
  LOCK TABLE hm.participant_ordinal, hm.participant_attribute, hm.event, hm.release_check IN SHARE MODE;
  SELECT jsonb_object_agg(name,body) INTO before_core FROM (
    SELECT 'participant_ordinal' name,coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') body FROM hm.participant_ordinal t WHERE release=r
    UNION ALL SELECT 'participant_attribute',coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') FROM hm.participant_attribute t WHERE release=r
    UNION ALL SELECT 'event',coalesce(jsonb_agg(to_jsonb(t) ORDER BY source_record_id COLLATE "C"),'[]') FROM hm.event t WHERE release=r
    UNION ALL SELECT 'release_check',coalesce(jsonb_agg(to_jsonb(t) ORDER BY check_name COLLATE "C"),'[]') FROM hm.release_check t WHERE release=r
  ) q;
  IF jsonb_array_length(before_core->'participant_ordinal')=0 THEN RAISE EXCEPTION 'No core participants for release %',r; END IF;
  IF EXISTS (SELECT FROM hm.participant_attribute a WHERE a.release=r AND NOT EXISTS (SELECT FROM hm.participant_ordinal p WHERE p.release=r AND p.ordinal=a.ordinal))
    OR EXISTS (SELECT FROM hm.event e WHERE e.release=r AND NOT EXISTS (SELECT FROM hm.participant_ordinal p WHERE p.release=r AND p.ordinal=e.ordinal)) THEN
    RAISE EXCEPTION 'Orphan attributes/events; correct the source load first';
  END IF;
  IF EXISTS (SELECT FROM hm.participant_attribute a WHERE a.release=r AND (
       (a.sex IS NOT NULL AND NOT (aliases->'sex' ? a.sex)) OR
       (a.ethnicity IS NOT NULL AND NOT (aliases->'ethnicity' ? a.ethnicity)) OR
       EXISTS (SELECT FROM unnest(a.race) v WHERE v IS NULL OR NOT (aliases->'race' ? v)) OR
       a.age_at_baseline_days<0 OR a.age_at_index_days<0)) THEN
    RAISE EXCEPTION 'Unknown demographic enum or negative age; no source data is rewritten';
  END IF;
  IF EXISTS (SELECT FROM hm.event e WHERE e.release=r AND e.concept IS NOT NULL AND e.concept<>'N/A' AND (
      e.concept !~ '^[A-Za-z][A-Za-z0-9._-]*:[^[:space:]|*?]+$' OR
      e.source_class NOT IN ('Condition','Procedure','DrugExposure','MeasurementObservation') OR
      (e.source_class='Condition' AND (e.relationship IS NULL OR NOT (aliases->'relationship' ? e.relationship))) OR
      (e.source_class IN ('Condition','DrugExposure') AND (e.status IS NULL OR e.status NOT IN ('PRESENT','ABSENT','UNKNOWN','HISTORICAL'))) OR
      (e.source_class='Procedure' AND (e.status IS NULL OR e.status NOT IN ('PRESENT','ABSENT','UNKNOWN'))))) THEN
    RAISE EXCEPTION 'Invalid searchable event class/concept/status/relationship';
  END IF;
  -- Public terms: every observed concept, plus the optional extra terms. Everything below that used to take
  -- "every ancestor in hm.term_closure" now takes only these, so a large imported closure cannot inflate the
  -- public table (the pairs grow with the square of the term count).
  extra_terms:=ARRAY(SELECT DISTINCT btrim(t) FROM unnest(string_to_array(coalesce(current_setting('synthetic.extra_terms',true),''),',')) t WHERE btrim(t)<>'');
  IF EXISTS (SELECT FROM unnest(extra_terms) t WHERE t !~ '^[A-Za-z][A-Za-z0-9._-]*:[^[:space:]|*?]+$') THEN
    RAISE EXCEPTION 'synthetic.extra_terms must be comma-separated CURIEs';
  END IF;
  public_terms:=ARRAY(SELECT DISTINCT e.concept FROM hm.event e WHERE e.release=r AND e.concept IS NOT NULL AND e.concept<>'N/A')||extra_terms;
  -- Existing imported closure is preserved; only missing self-edges are added.
  INSERT INTO hm.term_closure(release,ancestor,descendant)
    SELECT DISTINCT r,concept,concept FROM hm.event WHERE release=r AND concept IS NOT NULL AND concept<>'N/A'
    ON CONFLICT DO NOTHING;
  IF EXISTS (SELECT c.ancestor FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant
             WHERE c.release=r AND e.concept<>'N/A' AND c.ancestor=ANY(public_terms) GROUP BY c.ancestor HAVING count(DISTINCT e.source_class)>1) THEN
    RAISE EXCEPTION 'A term spans multiple BDC-HM classes; catalog.term cannot represent it';
  END IF;
  -- Refresh membership rows without changing ordinals or consent assignments.
  DELETE FROM hm.term_member WHERE release=r;
  INSERT INTO hm.term_member(release,concept,status_rule,ordinal)
    SELECT DISTINCT r,c.ancestor,rules.rule,e.ordinal
    FROM hm.event e JOIN hm.term_closure c ON c.release=e.release AND c.descendant=e.concept
    CROSS JOIN LATERAL unnest(CASE
      WHEN e.source_class='MeasurementObservation' THEN ARRAY['present','present_or_historical']
      WHEN e.status='PRESENT' THEN ARRAY['present','present_or_historical']
      WHEN e.status='HISTORICAL' THEN ARRAY['present_or_historical']
      WHEN e.status='ABSENT' THEN ARRAY['absent'] ELSE ARRAY['unknown'] END) rules(rule)
    WHERE e.release=r AND e.concept<>'N/A' AND c.ancestor=ANY(public_terms)
      AND (e.source_class<>'Condition' OR aliases->'relationship'->>e.relationship='ONESELF');
  DELETE FROM hm.group_range WHERE release=r;
  FOR group_row IN SELECT consent_group,min(research_study_id) study,min(ordinal) lo,max(ordinal) hi,
      count(*) n,count(DISTINCT research_study_id) study_count FROM hm.participant_ordinal WHERE release=r GROUP BY consent_group LOOP
    IF group_row.study_count=1 AND group_row.hi::bigint-group_row.lo+1=group_row.n THEN
      INSERT INTO hm.group_range VALUES(r,group_row.consent_group,group_row.study,group_row.lo,group_row.hi);
    ELSE
      warnings:=warnings||jsonb_build_array('No group_range for '||group_row.consent_group||': shared across studies or noncontiguous ordinals; source preserved');
    END IF;
  END LOOP;
  -- Each ancestor that actually has an observed descendant is a candidate public term.
  SELECT count(DISTINCT c.ancestor) INTO term_count FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant WHERE c.release=r AND e.concept<>'N/A' AND c.ancestor=ANY(public_terms);
  IF term_count>max_terms THEN RAISE EXCEPTION '% public terms exceed synthetic.max_terms=% (observed concepts plus synthetic.extra_terms; raise max_terms up to 500 or trim extra_terms); no partial publication is committed',term_count,max_terms; END IF;
  WITH terms_in_release AS (
    SELECT DISTINCT c.ancestor concept FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant WHERE c.release=r AND e.concept<>'N/A' AND c.ancestor=ANY(public_terms)
  ), singles AS (
    SELECT t.concept,coalesce(array_agg(DISTINCT m.ordinal ORDER BY m.ordinal) FILTER(WHERE m.ordinal IS NOT NULL),'{}'::integer[]) members
    FROM terms_in_release t LEFT JOIN hm.term_member m ON m.release=r AND m.concept=t.concept AND m.status_rule='present' GROUP BY t.concept
  ), populations AS (
    SELECT '{}'::text[] filter_terms,array_agg(ordinal ORDER BY ordinal) members FROM hm.participant_ordinal WHERE release=r
    UNION ALL SELECT ARRAY[concept],members FROM singles
    UNION ALL SELECT ARRAY[a.concept,b.concept],ARRAY(SELECT unnest(a.members) INTERSECT SELECT unnest(b.members) ORDER BY 1)
      FROM singles a JOIN singles b ON a.concept COLLATE "C" < b.concept COLLATE "C"
  ) SELECT jsonb_agg(jsonb_build_object('terms',filter_terms,'members',members) ORDER BY filter_terms COLLATE "C") INTO populations FROM populations;
  FOR row_data IN SELECT value FROM jsonb_array_elements(populations) LOOP
    members:=ARRAY(SELECT value::integer FROM jsonb_array_elements_text(row_data->'members'));
    set_key:=encode(sha256(convert_to(to_jsonb(members)::text,'UTF8')),'hex');
    candidates:=candidates||jsonb_build_object(set_key,to_jsonb(members));
    roots:='[]';
    -- Keep the existing publication mapping: baseline days supply the age bins.
    FOR bucket IN
      WITH vals AS (
        SELECT a.ordinal,'demographics' cls,'sex' slot,jsonb_build_object('sex',aliases->'sex'->>a.sex) fields FROM hm.participant_attribute a WHERE a.release=r AND a.ordinal=ANY(members) AND a.sex IS NOT NULL
        UNION ALL SELECT a.ordinal,'demographics','ethnicity',jsonb_build_object('ethnicity',aliases->'ethnicity'->>a.ethnicity) FROM hm.participant_attribute a WHERE a.release=r AND a.ordinal=ANY(members) AND a.ethnicity IS NOT NULL
        UNION ALL SELECT a.ordinal,'demographics','race',jsonb_build_object('race',jsonb_build_array(aliases->'race'->>v)) FROM hm.participant_attribute a CROSS JOIN LATERAL unnest(a.race) v WHERE a.release=r AND a.ordinal=ANY(members)
        UNION ALL SELECT a.ordinal,'participants','age_at_index',jsonb_build_object('bin_low',least(a.age_at_baseline_days/3650*10,90),'bin_high',CASE WHEN a.age_at_baseline_days>=32850 THEN NULL ELSE a.age_at_baseline_days/3650*10+10 END,'bin_unit','a') FROM hm.participant_attribute a WHERE a.release=r AND a.ordinal=ANY(members) AND a.age_at_baseline_days IS NOT NULL
      ), buckets AS (
        SELECT cls,slot,fields,array_agg(DISTINCT ordinal ORDER BY ordinal) members FROM vals GROUP BY cls,slot,fields
      ), parents AS (
        SELECT cls,slot,array_agg(DISTINCT ordinal ORDER BY ordinal) members FROM vals GROUP BY cls,slot
      ) SELECT jsonb_build_object('class',p.cls,'slot',p.slot,'members',p.members,'values',
          (SELECT jsonb_agg(jsonb_build_object('fields',b.fields,'members',b.members) ORDER BY b.fields::text COLLATE "C") FROM buckets b WHERE b.cls=p.cls AND b.slot=p.slot))
        FROM parents p ORDER BY p.cls,p.slot
    LOOP
      roots:=roots||jsonb_build_array(bucket);
      set_key:=encode(sha256(convert_to((bucket->'members')::text,'UTF8')),'hex');
      candidates:=candidates||jsonb_build_object(set_key,bucket->'members');
      FOR child IN SELECT value FROM jsonb_array_elements(bucket->'values') LOOP
        set_key:=encode(sha256(convert_to((child->'members')::text,'UTF8')),'hex');
        candidates:=candidates||jsonb_build_object(set_key,child->'members');
      END LOOP;
    END LOOP;
    planned:=planned||jsonb_build_array(row_data||jsonb_build_object('roots',roots));
  END LOOP;
  -- Release totals first. Facets of withheld rows must not reserve populations.
  FOR row_data IN SELECT value FROM jsonb_array_elements(planned) LOOP
    totals:=totals||jsonb_build_object(encode(sha256(convert_to((row_data->'members')::text,'UTF8')),'hex'),row_data->'members');
  END LOOP;
  SELECT jsonb_build_array(jsonb_agg(ordinal ORDER BY ordinal)) INTO atoms FROM hm.participant_ordinal WHERE release=r;
  FOR phase IN 1..2 LOOP
    IF phase=1 THEN candidates:=totals;
    ELSE
      candidates:='{}';
      FOR row_data IN SELECT value FROM jsonb_array_elements(planned) LOOP
        set_key:=encode(sha256(convert_to((row_data->'members')::text,'UTF8')),'hex');
        IF released->set_key->>'count_status' <> 'REPORTED' THEN CONTINUE; END IF;
        FOR bucket IN SELECT value FROM jsonb_array_elements(row_data->'roots') LOOP
          candidates:=candidates||jsonb_build_object(encode(sha256(convert_to((bucket->'members')::text,'UTF8')),'hex'),bucket->'members');
          FOR child IN SELECT value FROM jsonb_array_elements(bucket->'values') LOOP
            candidates:=candidates||jsonb_build_object(encode(sha256(convert_to((child->'members')::text,'UTF8')),'hex'),child->'members');
          END LOOP;
        END LOOP;
      END LOOP;
    END IF;
    FOR candidate IN SELECT key,value FROM jsonb_each(candidates) ORDER BY jsonb_array_length(value) DESC,key COLLATE "C" LOOP
      IF released ? candidate.key THEN CONTINUE; END IF;
      members:=ARRAY(SELECT value::integer FROM jsonb_array_elements_text(candidate.value));
      state:='REPORTED'; next_atoms:='[]';
      IF cardinality(members)<threshold THEN state:='BELOW_MIN_COUNT';
      ELSE
        -- Every combination of released populations is a union of these atoms.
        -- Reject a split that would expose a nonempty group smaller than ten.
        FOR atom IN SELECT value FROM jsonb_array_elements(atoms) LOOP
          other_members:=ARRAY(SELECT value::integer FROM jsonb_array_elements_text(atom));
          inside_members:=ARRAY(SELECT unnest(other_members) INTERSECT SELECT unnest(members) ORDER BY 1);
          outside_members:=ARRAY(SELECT unnest(other_members) EXCEPT SELECT unnest(members) ORDER BY 1);
          IF cardinality(inside_members) BETWEEN 1 AND threshold-1 OR cardinality(outside_members) BETWEEN 1 AND threshold-1 THEN
            state:='WITHHELD'; EXIT;
          END IF;
          IF cardinality(inside_members)>0 THEN next_atoms:=next_atoms||jsonb_build_array(to_jsonb(inside_members)); END IF;
          IF cardinality(outside_members)>0 THEN next_atoms:=next_atoms||jsonb_build_array(to_jsonb(outside_members)); END IF;
        END LOOP;
      END IF;
      entry:=jsonb_build_object('count_mode','OBFUSCATED','count_status',state);
      IF state='REPORTED' THEN
        atoms:=next_atoms;
        IF members[1]<0 OR members[cardinality(members)]>10000000 THEN RAISE EXCEPTION 'Ordinal outside supported synthetic bounds'; END IF;
        bits:=decode(repeat('00',members[cardinality(members)]/8+1),'hex');
        FOREACH ord IN ARRAY members LOOP bits:=set_byte(bits,ord/8,get_byte(bits,ord/8)|(1<<(ord%8))); END LOOP;
        digest:=sha256(opad||sha256(ipad||convert_to(r,'UTF8')||decode('00','hex')||bits));
        hash_value:=get_byte(digest,0)::bigint*16777216+get_byte(digest,1)*65536+get_byte(digest,2)*256+get_byte(digest,3);
        IF hash_value>=2147483648 THEN hash_value:=hash_value-4294967296; END IF;
        noisy:=cardinality(members)+(((hash_value%7)+7)%7)::integer-3;
        entry:=entry||jsonb_build_object('participant_count',greatest(threshold,noisy));
      END IF;
      released:=released||jsonb_build_object(candidate.key,entry);
    END LOOP;
  END LOOP;
  DELETE FROM hm.public_summary WHERE release=r;
  FOR row_data IN SELECT value FROM jsonb_array_elements(planned) LOOP
    members:=ARRAY(SELECT value::integer FROM jsonb_array_elements_text(row_data->'members'));
    set_key:=encode(sha256(convert_to(to_jsonb(members)::text,'UTF8')),'hex');
    state:=released->set_key->>'count_status'; facets:='{}';
    IF state='REPORTED' THEN
      FOR bucket IN SELECT value FROM jsonb_array_elements(row_data->'roots') LOOP
        children:='[]';
        FOR child IN SELECT value FROM jsonb_array_elements(bucket->'values') LOOP
          entry:=(released->encode(sha256(convert_to((child->'members')::text,'UTF8')),'hex'))||
            jsonb_build_object('id','urn:synthetic:summary:'||md5((row_data->'terms')::text||(bucket->>'slot')||(child->'fields')::text),'summarized_slot',bucket->>'slot')||(child->'fields');
          children:=children||jsonb_build_array(entry);
        END LOOP;
        entry:=(released->encode(sha256(convert_to((bucket->'members')::text,'UTF8')),'hex'))||
          jsonb_build_object('id','urn:synthetic:summary:'||md5((row_data->'terms')::text||(bucket->>'slot')),'summarized_slot',bucket->>'slot','values',children);
        facets:=jsonb_set(facets,ARRAY[bucket->>'class'],coalesce(facets->(bucket->>'class'),'[]')||jsonb_build_array(entry));
      END LOOP;
    END IF;
    INSERT INTO hm.public_summary(release,filter_terms,total_status,total_count,listed_studies,suppressed_study_count,facets)
    SELECT r,ARRAY(SELECT jsonb_array_elements_text(row_data->'terms')),state,(released->set_key->>'participant_count')::integer,
      CASE WHEN jsonb_array_length(row_data->'terms')=0 THEN ARRAY(SELECT s FROM (SELECT DISTINCT research_study_id s FROM hm.participant_ordinal WHERE release=r) listed ORDER BY s COLLATE "C")
      ELSE ARRAY(SELECT research_study_id FROM hm.participant_ordinal WHERE release=r AND ordinal=ANY(members) GROUP BY research_study_id HAVING count(*)>=threshold ORDER BY research_study_id COLLATE "C") END,
      CASE WHEN jsonb_array_length(row_data->'terms')=0 THEN 0 ELSE (SELECT count(*) FROM (SELECT research_study_id FROM hm.participant_ordinal WHERE release=r GROUP BY research_study_id HAVING count(*) FILTER (WHERE ordinal=ANY(members))<threshold) small)::integer END,facets;
  END LOOP;
  IF EXISTS(SELECT FROM hm.public_summary WHERE release=r AND NOT hm.valid_public_facets(facets)) THEN RAISE EXCEPTION 'Published facets violate DDL'; END IF;
  -- Optional raw study labels. The script does not need raw-table access to derive counts.
  SELECT c.oid INTO source_oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='dp_data' AND c.relname='json_object';
  IF source_oid IS NOT NULL AND has_schema_privilege((SELECT relnamespace FROM pg_class WHERE oid=source_oid),'USAGE') AND has_table_privilege(source_oid,'SELECT') THEN
    EXECUTE $q$SELECT coalesce(jsonb_object_agg(id,data),'{}') FROM
      (SELECT DISTINCT ON(id) id,data FROM dp_data.json_object WHERE type='ResearchStudy' ORDER BY id,data::text) t$q$ INTO source_meta;
  END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object('id',s,'title',coalesce(source_meta->s->>'name',source_meta->s->>'title','Synthetic study: '||s),'description',source_meta->s->>'description') ORDER BY s COLLATE "C"),'[]') INTO studies
    FROM (SELECT DISTINCT research_study_id s FROM hm.participant_ordinal WHERE release=r) q;
  SELECT coalesce(jsonb_agg(jsonb_build_object('curie',concept,'class',cls) ORDER BY concept COLLATE "C"),'[]') INTO terms FROM (
    SELECT c.ancestor concept,min(e.source_class) cls FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant WHERE c.release=r AND e.concept<>'N/A' AND c.ancestor=ANY(public_terms) GROUP BY c.ancestor) q;
  SELECT coalesce(jsonb_agg(jsonb_build_object('ancestor',ancestor,'descendant',descendant) ORDER BY ancestor COLLATE "C",descendant COLLATE "C"),'[]') INTO closure_data
    FROM hm.term_closure WHERE release=r
      AND ancestor IN (SELECT value->>'curie' FROM jsonb_array_elements(terms))
      AND descendant IN (SELECT value->>'curie' FROM jsonb_array_elements(terms));
  SELECT coalesce(jsonb_agg(jsonb_build_object('curie',filter_terms[1],'study',s) ORDER BY filter_terms[1] COLLATE "C",s COLLATE "C"),'[]') INTO availability
    FROM hm.public_summary CROSS JOIN LATERAL unnest(listed_studies) s WHERE release=r AND cardinality(filter_terms)=1;
  SELECT jsonb_object_agg(name,body) INTO after_core FROM (
    SELECT 'participant_ordinal' name,coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') body FROM hm.participant_ordinal t WHERE release=r
    UNION ALL SELECT 'participant_attribute',coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') FROM hm.participant_attribute t WHERE release=r
    UNION ALL SELECT 'event',coalesce(jsonb_agg(to_jsonb(t) ORDER BY source_record_id COLLATE "C"),'[]') FROM hm.event t WHERE release=r
    UNION ALL SELECT 'release_check',coalesce(jsonb_agg(to_jsonb(t) ORDER BY check_name COLLATE "C"),'[]') FROM hm.release_check t WHERE release=r
  ) q;
  IF before_core IS DISTINCT FROM after_core THEN RAISE EXCEPTION 'Core data changed; rolling back'; END IF;
  fingerprint:=encode(sha256(convert_to(after_core::text,'UTF8')),'hex');
  payload:=jsonb_build_object('format','synthetic-support-v3','release',r,'core_fingerprint',fingerprint,
    'studies',studies,'terms',terms,'closure',closure_data,'availability',availability,'warnings',warnings);
  PERFORM set_config('synthetic.handoff',payload::text,false);
  RAISE NOTICE 'Release %, core unchanged: % participants, % attributes, % events, % release checks. % public rows. Core fingerprint %',r,
    jsonb_array_length(after_core->'participant_ordinal'),jsonb_array_length(after_core->'participant_attribute'),jsonb_array_length(after_core->'event'),jsonb_array_length(after_core->'release_check'),jsonb_array_length(planned),fingerprint;
  RAISE NOTICE '% public terms (% observed concepts, % extra); hm.term_closure holds % rows for this release.',term_count,
    cardinality(public_terms)-cardinality(extra_terms),cardinality(extra_terms),(SELECT count(*) FROM hm.term_closure WHERE release=r);
  RAISE NOTICE 'Warnings: %. Consent/eligibility and baseline configuration are never invented. Existing release checks are not re-certified.',warnings;
END
$refresh$;
COMMIT;
-- Return the handoff as a result row so it can be copied from pgAdmin.
-- Execute this cell in bdc_dp_metadata, then run 02_refresh_catalog.sql.
SELECT format('SELECT set_config(''synthetic.payload'', %L, false);',current_setting('synthetic.handoff')) AS metadata_handoff_sql;
