-- =====================================================================
-- hm_index.sql: bdc_dp_hm_index schemas, tables and functions
--
--   hm : participant-level projection of BDC-HM, rebuilt per release:
--        participants, events, posting lists, release checks, and the
--        released public summary (hm.public_summary)
-- Cohorts are not stored: a stage 5 request materializes its cohort in a temporary
-- table for one transaction (see the grants for api_counting). Persisted cohorts are
-- a future addition, in future/cohort_hm_index.sql.
-- Release-scoped tables in hm are partitioned by release, so retiring a
-- release is a DETACH and DROP of its partitions. The exception is
-- release_check: it is the permanent record of what was verified before
-- each release was served, so it is never partitioned or deleted from.
-- Columns must match hm_index.yaml (LinkML); run
-- python schema/tests/check_schema.py after changing either (CI runs it too).
-- Partitioning, indexes, functions and grants live only here, because the LinkML SQL
-- generator cannot express them. What the counts mean: schema/db/README.md.
-- Deployed as deploy_migrations acting as bdc_dp_owner, which owns every object;
-- grants are at the end and are safe to re-run.
-- =====================================================================

SET ROLE bdc_dp_owner;

-- ---------------------------------------------------------------------
-- Schemas
-- ---------------------------------------------------------------------

CREATE SCHEMA hm;
COMMENT ON SCHEMA hm IS
  'Participant-level projection of BDC-HM, rebuilt per release: participants, events, posting lists. Restricted, except public_summary, which holds released public values only.';

-- ---------------------------------------------------------------------
-- hm tables
-- ---------------------------------------------------------------------

CREATE TABLE hm.participant_ordinal (        -- numbered in consent-group order
  release            text,
  ordinal            integer,
  participant_id     text NOT NULL,
  research_study_id  text NOT NULL,
  consent_group      text NOT NULL,
  PRIMARY KEY (release, ordinal),
  UNIQUE (release, participant_id)
) PARTITION BY LIST (release);

CREATE TABLE hm.participant_attribute (
  release               text,
  ordinal               integer,
  sex                   text,                       -- NULL when Demography records disagree
  ethnicity             text,                       -- NULL when Demography records disagree
  race                  text[],                     -- union across Demography records (multivalued in BDC-HM)
  age_at_index_days     integer,                    -- Participant.age_at_index; not populated by harmonization, not used by summaries
  baseline_visit_id     text,
  age_at_baseline_days  integer,                    -- whole years x 365
  PRIMARY KEY (release, ordinal)
) PARTITION BY LIST (release);
CREATE INDEX participant_attribute_race_idx ON hm.participant_attribute USING gin (race);

CREATE TABLE hm.study_baseline (             -- curated baseline visit per study
  release              text,
  research_study_id    text,
  baseline_visit_name  text NOT NULL,
  PRIMARY KEY (release, research_study_id)
) PARTITION BY LIST (release);

CREATE TABLE hm.group_range (                -- each consent group's contiguous ordinals
  release            text,
  consent_group      text,
  research_study_id  text    NOT NULL,
  lo                 integer NOT NULL,
  hi                 integer NOT NULL,
  PRIMARY KEY (release, consent_group),
  CHECK (lo <= hi)
) PARTITION BY LIST (release);

CREATE TABLE hm.event (                      -- projection of BDC-HM records
  release            text,
  source_record_id   text,                         -- BDC-HM Entity id
  source_class       text    NOT NULL,             -- Condition, Procedure, DrugExposure, MeasurementObservation
  source_file        text    NOT NULL,
  record_provenance  text,                         -- condition_provenance, ...
  ordinal            integer NOT NULL,             -- participant
  visit_id           text,                         -- associated_visit
  age_start_days     integer,
  age_end_days       integer,
  age_start_slot     text    NOT NULL,             -- BDC-HM slot the start age came from
  concept            text    NOT NULL,             -- condition_concept, observation_type, ...
  status             text,                         -- condition_status, procedure_status, exposure_status
  relationship       text,                         -- relationship_to_participant (conditions)
  value_numeric      numeric,                      -- value_quantity.value_decimal, else value_integer
  value_operator     text,                         -- e.g. LESS_THAN
  unit               text,
  PRIMARY KEY (release, source_record_id)
) PARTITION BY LIST (release);
CREATE INDEX event_concept_idx  ON hm.event (release, concept, status, ordinal);
CREATE INDEX event_value_idx    ON hm.event (release, concept, value_numeric);
CREATE INDEX event_timeline_idx ON hm.event (release, ordinal, age_start_days);

CREATE TABLE hm.term_closure (               -- copy of the release's closure, for joins here
  release     text,
  ancestor    text,
  descendant  text,
  PRIMARY KEY (release, ancestor, descendant)
) PARTITION BY LIST (release);
CREATE INDEX hm_closure_descendant_idx ON hm.term_closure (release, descendant);

CREATE TABLE hm.term_member (                -- posting lists: who has each term
  release      text,
  concept      text,                               -- term, subtypes included
  status_rule  text CHECK (status_rule IN ('present', 'present_or_historical', 'absent', 'unknown')),
  ordinal      integer,
  PRIMARY KEY (release, concept, status_rule, ordinal)
) PARTITION BY LIST (release);

CREATE TABLE hm.release_check (              -- checks that must pass before activation; permanent history
  release     text,
  check_name  text CHECK (check_name IN ('participant_count', 'null_status', 'relationship_unmapped',
                                         'demography_conflict', 'baseline_coverage',
                                         'unit_inconsistent', 'unit_missing', 'quantity_value_conflict',
                                         'enum_value_invalid', 'public_facets', 'overview_row')),
  expected    bigint,
  actual      bigint,
  passed      boolean     NOT NULL,
  checked_at  timestamptz NOT NULL,
  PRIMARY KEY (release, check_name)
);                                                 -- not partitioned: retained after a release is retired

-- ---------------------------------------------------------------------
-- Fixed public table
-- ---------------------------------------------------------------------

-- Built by the rebuild job from hm.term_member for each release, using only the posting
-- lists with status_rule = 'present': one row per filter of one or two terms combined with And,
-- and one overview row with an empty filter (the policy's overview section), all over the same
-- population. The limit of two terms and And-only come from the disclosure policy
-- (bdc-dp-middleware, policy/disclosure-policy.yaml): tier public, stage 3, max_terms and
-- operators. schema/tests/test_cross_schema.py fails if the CHECK on filter_terms and the
-- policy's max_terms for stages reading api_public differ.
-- facets holds the row's facets (policy public_summary.facets; the overview row only
-- overview.facets) in the response's class-first shape: the object a response returns as
-- summary. Facets are breakdowns of the row, not terms, and do not count toward max_terms. A row
-- whose total is not REPORTED has no facets. Where a facet value and another row's filter select
-- the same participants (a demographic value that is also a term), both are released with the
-- same value and status; the public_facets release check verifies it.
-- Rows hold RELEASED values only: already obfuscated, suppressed, and checked against
-- every other row for small differences before the release is activated. The public
-- role reads this table and nothing else in this database, so it never sees an exact
-- count or a participant.
-- Validate public keys without sorting, trimming, or otherwise repairing them.
-- C collation gives deterministic byte ordering for published CURIE arrays.
CREATE FUNCTION hm.valid_public_identifiers(p_values text[], p_sorted boolean)
RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog
AS $$
  SELECT p_values IS NOT NULL AND p_sorted IS NOT NULL AND
    CASE
      WHEN cardinality(p_values) = 0 THEN true
      WHEN array_ndims(p_values) <> 1 OR array_lower(p_values, 1) <> 1 THEN false
      ELSE
        NOT EXISTS (SELECT 1 FROM unnest(p_values) AS v(id)
                    WHERE id IS NULL OR btrim(id) = '' OR id <> btrim(id))
        AND cardinality(p_values) = (SELECT count(DISTINCT id COLLATE "C") FROM unnest(p_values) AS v(id))
        AND (NOT p_sorted OR p_values = ARRAY(
          SELECT id FROM unnest(p_values) AS v(id) ORDER BY id COLLATE "C"))
    END
$$;
REVOKE ALL ON FUNCTION hm.valid_public_identifiers(text[], boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hm.valid_public_identifiers(text[], boolean) TO rebuild_job;

-- One facet entry or value as TotalsSummaryResponse (schema/summary-profiles.yaml) requires it: a
-- summary id, count_mode OBFUSCATED, and a count_status that says whether participant_count is
-- there (REPORTED) or why not (BELOW_MIN_COUNT, WITHHELD); nothing only a counting response carries.
CREATE FUNCTION hm.valid_public_count(p_entry jsonb)
RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog
AS $$
  SELECT jsonb_typeof(p_entry) = 'object'
    AND NOT (p_entry ?| ARRAY['studies', 'record_count', 'records', 'outside_scope',
                            'associated_participant', 'associated_person', 'associated_visit', 'identity',
                            'consents', 'index_timepoint', 'originating_site', 'associated_evidence'])
    AND jsonb_typeof(p_entry -> 'id') IS NOT DISTINCT FROM 'string'
    AND btrim(coalesce(p_entry ->> 'id', '')) <> ''
    AND p_entry ->> 'count_mode' IS NOT DISTINCT FROM 'OBFUSCATED'
    AND CASE p_entry ->> 'count_status'
          WHEN 'REPORTED' THEN
            jsonb_typeof(p_entry -> 'participant_count') IS NOT DISTINCT FROM 'number'
            AND CASE WHEN jsonb_typeof(p_entry -> 'participant_count') = 'number'
                     THEN (p_entry ->> 'participant_count')::numeric >= 0
                          AND (p_entry ->> 'participant_count')::numeric
                              = trunc((p_entry ->> 'participant_count')::numeric)
                     ELSE false END
          WHEN 'BELOW_MIN_COUNT' THEN NOT p_entry ? 'participant_count'
          WHEN 'WITHHELD' THEN NOT p_entry ? 'participant_count'
          ELSE false
        END
$$;
REVOKE ALL ON FUNCTION hm.valid_public_count(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hm.valid_public_count(jsonb) TO rebuild_job;

-- The shape of public_summary.facets: an object keyed by the response's SummaryFacets slots,
-- each an array of facet entries with values. Which facets and values a row may carry depends on
-- the policy and the pinned data model, so the public_facets release check verifies those.
CREATE FUNCTION hm.valid_public_facets(p_facets jsonb)
RETURNS boolean
LANGUAGE plpgsql IMMUTABLE
SET search_path = pg_catalog
AS $$
DECLARE
  facet_class text;
  entries     jsonb;
  entry       jsonb;
  val         jsonb;
BEGIN
  IF p_facets IS NULL OR jsonb_typeof(p_facets) <> 'object' THEN
    RETURN false;
  END IF;
  FOR facet_class, entries IN SELECT key, value FROM jsonb_each(p_facets) LOOP
    IF facet_class NOT IN ('participants', 'demographics', 'conditions', 'procedures',
                           'drug_exposures', 'measurements')
       OR jsonb_typeof(entries) <> 'array' THEN
      RETURN false;
    END IF;
    FOR entry IN SELECT value FROM jsonb_array_elements(entries) LOOP
      IF NOT hm.valid_public_count(entry)
         OR jsonb_typeof(entry -> 'values') IS DISTINCT FROM 'array' THEN
        RETURN false;
      END IF;
      FOR val IN SELECT value FROM jsonb_array_elements(entry -> 'values') LOOP
        IF NOT hm.valid_public_count(val) THEN
          RETURN false;
        END IF;
        -- A value names what it counts (a slot value or bin bounds) and does not nest further.
        IF val ? 'values'
           OR (val - ARRAY['id', 'summarized_slot', 'participant_count', 'count_mode', 'count_status']) = '{}'::jsonb THEN
          RETURN false;
        END IF;
      END LOOP;
    END LOOP;
  END LOOP;
  RETURN true;
END
$$;
REVOKE ALL ON FUNCTION hm.valid_public_facets(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hm.valid_public_facets(jsonb) TO rebuild_job;

CREATE TABLE hm.public_summary (
  release                 text,
  filter_terms            text[]  NOT NULL CONSTRAINT public_summary_filter_terms_check CHECK (cardinality(filter_terms) BETWEEN 0 AND 2),  -- sorted CURIEs; empty = overview; 2 = policy public stage 3 max_terms
  total_status            text    NOT NULL CHECK (total_status IN ('REPORTED', 'BELOW_MIN_COUNT', 'WITHHELD')),
  total_count             integer CHECK ((total_status = 'REPORTED') = (total_count IS NOT NULL)),   -- obfuscated
  listed_studies          text[]  NOT NULL,          -- filters: studies at or above min_count; overview: every contributing study; no counts
  suppressed_study_count  integer NOT NULL,
  facets                  jsonb   NOT NULL DEFAULT '{}',   -- the response's summary object; obfuscated
  PRIMARY KEY (release, filter_terms),
  CONSTRAINT public_summary_filter_terms_canonical CHECK (hm.valid_public_identifiers(filter_terms, true)),
  CONSTRAINT public_summary_listed_studies_valid CHECK (hm.valid_public_identifiers(listed_studies, false)),
  CONSTRAINT public_summary_total_nonnegative CHECK (total_count >= 0),
  CONSTRAINT public_summary_suppressed_nonnegative CHECK (suppressed_study_count >= 0),
  CONSTRAINT public_summary_facets_valid CHECK (hm.valid_public_facets(facets)),
  CONSTRAINT public_summary_facets_reported CHECK (total_status = 'REPORTED' OR facets = '{}'),
  CONSTRAINT public_summary_overview_lists_every_study CHECK (cardinality(filter_terms) > 0 OR suppressed_study_count = 0)
) PARTITION BY LIST (release);

-- ---------------------------------------------------------------------
-- Release partition functions
-- hm.create_release_partitions('2026.10') before loading a release and
-- hm.retire_release_partitions('2026.10') after marking it retired in
-- bdc_dp_metadata.catalog.release. Both run with the owner's rights, so
-- the rebuild job owns nothing and cannot change grants or definitions.
-- ---------------------------------------------------------------------

CREATE FUNCTION hm.release_suffix(p_release text)
RETURNS text
LANGUAGE plpgsql IMMUTABLE
SET search_path = pg_catalog
AS $$
BEGIN
  IF p_release IS NULL
   OR p_release !~ '^[0-9A-Za-z][0-9A-Za-z._-]{0,30}$' THEN
    RAISE EXCEPTION 'invalid release name: %', p_release;
  END IF;
  RETURN 'r' || regexp_replace(lower(p_release), '[^0-9a-z]', '_', 'g');
END
$$;

CREATE FUNCTION hm.create_release_partitions(p_release text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  parent    text;
  part      text;
  bound     text;
BEGIN
  FOREACH parent IN ARRAY ARRAY['participant_ordinal', 'participant_attribute', 'study_baseline',
                                'group_range', 'event', 'term_closure', 'term_member', 'public_summary']
  LOOP
    part := parent || '_' || hm.release_suffix(p_release);

    SELECT pg_get_expr(c.relpartbound, c.oid) INTO bound
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'hm' AND c.relname = part;

    IF bound IS NULL THEN
      EXECUTE format('CREATE TABLE hm.%I PARTITION OF hm.%I FOR VALUES IN (%L)', part, parent, p_release);
    ELSIF bound <> format('FOR VALUES IN (%L)', p_release) THEN
      RAISE EXCEPTION 'partition hm.% already exists for a different release (%)', part, bound;
    END IF;
  END LOOP;
END
$$;

-- Retiring a release removes its participant-level data and its public summary
-- rows. The caller must first mark the release retired in
-- bdc_dp_metadata.catalog.release; this database cannot check that.
CREATE FUNCTION hm.retire_release_partitions(p_release text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
  parent    text;
  part      text;
  bound     text;
  part_oid  oid;
BEGIN
  FOREACH parent IN ARRAY ARRAY['participant_ordinal', 'participant_attribute', 'study_baseline',
                                'group_range', 'event', 'term_closure', 'term_member', 'public_summary']
  LOOP
    part := parent || '_' || hm.release_suffix(p_release);

    SELECT c.oid, pg_get_expr(c.relpartbound, c.oid)
      INTO part_oid, bound
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'hm' AND c.relname = part;

    IF NOT FOUND THEN
      CONTINUE;
    END IF;

    -- Check release identity and parent before deleting the partition.
    IF bound IS DISTINCT FROM format('FOR VALUES IN (%L)', p_release)
       OR NOT EXISTS (
         SELECT 1
         FROM pg_inherits
         WHERE inhrelid = part_oid
           AND inhparent = to_regclass(format('hm.%I', parent))
       ) THEN
      RAISE EXCEPTION
        'partition hm.% does not belong to release % and parent hm.%',
        part, p_release, parent;
    END IF;

    EXECUTE format(
      'ALTER TABLE hm.%I DETACH PARTITION hm.%I', parent, part
    );
    EXECUTE format('DROP TABLE hm.%I', part);
  END LOOP;
END
$$;

-- Functions are executable by PUBLIC by default; remove that.
REVOKE ALL ON FUNCTION hm.release_suffix(text)            FROM PUBLIC;
REVOKE ALL ON FUNCTION hm.create_release_partitions(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION hm.retire_release_partitions(text) FROM PUBLIC;

-- =====================================================================
-- ROLES AND GRANTS
-- Roles are created once per server by an Entra administrator (see README.md). Login roles
-- map to Entra identities; api_counting and api_public are reached by the middleware login
-- role through SET ROLE. Re-run this section after every schema change: grants limited to
-- specific objects are not covered by the defaults. Grant on partitioned parents only:
-- queries go through the parent, where privileges are checked, so partitions created later
-- by hm.create_release_partitions need no grants of their own.
-- Future additions (not deployed): persisted cohorts and the overlap check in
-- future/cohort_hm_index.sql, provisioning in future/provisioning_hm_index.sql.
-- =====================================================================

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA hm FROM PUBLIC;

-- Schema usage and default privileges for tables added later
GRANT USAGE ON SCHEMA hm     TO rebuild_job, api_counting, api_public;

ALTER DEFAULT PRIVILEGES FOR ROLE bdc_dp_owner IN SCHEMA hm
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO rebuild_job;
ALTER DEFAULT PRIVILEGES FOR ROLE bdc_dp_owner IN SCHEMA hm
  REVOKE SELECT ON TABLES FROM api_counting;
-- Functions the owner creates later are not executable by PUBLIC either. This must be the
-- global default: a per-schema default can only add privileges, never remove them.
ALTER DEFAULT PRIVILEGES FOR ROLE bdc_dp_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
-- api_public gets no defaults: its access is granted object by object.

-- hm: written only by the rebuild job
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA hm TO rebuild_job;
-- release_check is history: the rebuild job records and re-runs checks but cannot delete them
REVOKE DELETE ON hm.release_check FROM rebuild_job;
GRANT EXECUTE ON FUNCTION hm.create_release_partitions(text), hm.retire_release_partitions(text)
  TO rebuild_job;

-- hm: the counting API reads everything
-- Grant only named parents. A default/table-wide grant also reaches partitions and
-- would let api_counting read participant_id directly from a child table.
GRANT SELECT ON hm.participant_attribute, hm.study_baseline, hm.group_range,
                hm.event, hm.term_closure, hm.term_member, hm.release_check, hm.public_summary
  TO api_counting;
-- ...except participant identifiers: counting works on participant numbers. No deployed
-- role reads participant IDs; future provisioning (future/provisioning_hm_index.sql) will
-- be the only one that maps numbers back to them.
REVOKE SELECT ON hm.participant_ordinal FROM api_counting;
GRANT SELECT (release, ordinal, research_study_id, consent_group) ON hm.participant_ordinal TO api_counting;
-- Remove grants left on existing children by the former default privileges.
DO $$
DECLARE child regclass;
BEGIN
  FOR child IN SELECT relid FROM pg_partition_tree('hm.participant_ordinal'::regclass)
               WHERE level > 0 LOOP
    EXECUTE format('REVOKE ALL ON TABLE %s FROM api_counting', child);
  END LOOP;
END
$$;

-- hm: public summaries. api_public reads hm.public_summary and nothing else here. Every
-- other hm table is participant-level and keyed by ordinal, so posting lists (term_member),
-- attributes (participant_attribute) and consent-group ranges (group_range) together give
-- every participant's study, consent group, demographics and concepts. public_summary holds
-- the public tier of the disclosure policy, already shaped by the rebuild job before the
-- release is activated, so this role never receives a participant row or an exact count:
--   * totals, each the exact union over every study in scope (including studies below
--     min_count), then obfuscated once; never a sum of per-study values
--   * studies at or above min_count, named without counts, and suppressed_study_count for
--     the rest (zero and small counts are indistinguishable)
--   * no contributions, no record_count, no records
--   * no pair of rows whose difference falls below min_count
-- The REVOKE removes table grants from databases deployed with earlier versions of this
-- file; the GRANT then gives back the one table api_public may read.
REVOKE ALL ON ALL TABLES IN SCHEMA hm FROM api_public;
GRANT SELECT ON hm.public_summary TO api_public;

-- Stage 5 (authenticated breakdowns and authorized exact breakdowns) materializes the refined cohort for
-- one request only: api_counting evaluates the cohort expression once into
--   CREATE TEMPORARY TABLE ... ON COMMIT DROP
-- computes every facet and study contribution of the response from it in the same
-- transaction, and commits, which drops it. Nothing about the cohort outlives the request,
-- so no participant list is stored per researcher and nothing needs to expire. Temporary
-- tables are private to the transaction's session and are not written to the WAL. Do not
-- use session-scoped temporary tables: connections are pooled and shared between users.
-- Exact scope is computed per request from the caller's current entitlements and
-- catalog.consent_group_current. The bootstrap revokes every database privilege from
-- PUBLIC, including TEMPORARY, so it is granted here.
GRANT TEMPORARY ON DATABASE bdc_dp_hm_index TO api_counting;
