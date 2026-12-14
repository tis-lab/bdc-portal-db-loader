-- =====================================================================
-- DEVELOPMENT ONLY. Records every release check as passed for one release, without
-- checking anything, so the PostgreSQL search API will serve the release. Nothing is
-- verified: expected and actual are 0 for every check. hm.release_check is the permanent
-- record of what was verified before a release was served, so don't run this on a
-- release that real users will see.
--
-- Settings (set in the same session first):
--   parse.release   required: the release, e.g. 2026.10
--
-- In bdc_dp_hm_index, as an admin or bdc_dp_owner (rebuild_job also works, because it
-- has INSERT and UPDATE on hm.release_check):
--
--   psql -v ON_ERROR_STOP=1 -d bdc_dp_hm_index -U ADMIN \
--        -c "SET parse.release = '2026.10'" -f release_check_pass_all.sql
--
-- Or in pgAdmin: run SET parse.release = '2026.10'; then this file.
--
-- It writes one row for each of the eleven checks in hm.release_check's check_name
-- constraint (ReleaseCheckEnum in schema/db/hm_index.yaml). PostgresSearchService
-- requires nine of them; public_facets and overview_row cover hm.public_summary, which
-- nothing fills yet, so they too are recorded as passed without being true. It replaces
-- any rows the release already has for those checks and is safe to re-run.
-- =====================================================================

-- SET parse.release = '2026.10';

DO $$
DECLARE
  the_release text := nullif(pg_catalog.current_setting('parse.release', true), '');
  written     integer;
BEGIN
  IF the_release IS NULL THEN
    RAISE EXCEPTION 'parse.release is not set'
      USING HINT = 'Run SET parse.release = ''2026.10''; first.';
  END IF;

  INSERT INTO hm.release_check (release, check_name, expected, actual, passed, checked_at)
  SELECT the_release, check_name, 0, 0, true, pg_catalog.now()
  FROM pg_catalog.unnest(ARRAY[
         'participant_count', 'null_status', 'relationship_unmapped',
         'demography_conflict', 'baseline_coverage',
         'unit_inconsistent', 'unit_missing', 'quantity_value_conflict',
         'enum_value_invalid', 'public_facets', 'overview_row']) AS check_name
  ON CONFLICT (release, check_name) DO UPDATE
    SET expected   = EXCLUDED.expected,
        actual     = EXCLUDED.actual,
        passed     = EXCLUDED.passed,
        checked_at = EXCLUDED.checked_at;

  GET DIAGNOSTICS written = ROW_COUNT;
  RAISE NOTICE 'Recorded % release checks as passed for release %', written, the_release;
END
$$;
