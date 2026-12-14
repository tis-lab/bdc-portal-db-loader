-- =====================================================================
-- Fills one release's Condition rows of hm.event from the Condition objects in a
-- json_object table in the same database (as the load command writes it), per
-- ConditionEvent in schema/db/hm_index.yaml. Values are copied as they are, without
-- recoding. It's the SQL equivalent of the parse-condition-event command and writes the
-- same rows.
--
-- Run participant_ordinal.sql (or parse-participant-ordinal) for the release first: each
-- row's ordinal is its associated_participant's in hm.participant_ordinal for the
-- release, looked up by participant id in the same INSERT ... SELECT.
--
-- Settings (set in the same session first):
--   parse.release          required: the release, e.g. 2026.10
--   parse.source_schema    schema of the json_object table (default dp_data)
--   parse.source_table     the json_object table (default json_object)
--
-- In bdc_dp_hm_index, as rebuild_job (which needs SELECT on the source table):
--
--   psql -v ON_ERROR_STOP=1 -d bdc_dp_hm_index -U rebuild_job \
--        -c "SET parse.release = '2026.10'" -f condition_event.sql
--
-- Or in pgAdmin: run SET parse.release = '2026.10'; then this file.
--
-- It's one statement, so it's all or nothing. It creates the release's partitions that
-- don't exist yet, stops if the release has no participant ordinals, deletes the
-- release's Condition rows of hm.event (other classes' rows stay), and inserts one row
-- per Condition record:
--
--   source_record_id   id
--   source_file        the file it was loaded from, without its directories
--   record_provenance  condition_provenance
--   ordinal            associated_participant's ordinal in hm.participant_ordinal
--   visit_id           associated_visit
--   age_start_days     age_at_condition_start  (age_start_slot is always that slot's name)
--   age_end_days       age_at_condition_end
--   concept            condition_concept, or N/A when missing
--   status             condition_status (ABSENT records are kept)
--   relationship       relationship_to_participant, or N/A when missing
--
-- A value that's null or blank counts as missing; other values are copied untrimmed, as
-- the command does. Records are skipped, with a WARNING giving the count and up to 5
-- example ids, when the same id has different content in different files, a value is
-- an object or list, an age isn't a whole number in integer range, or the participant
-- has no ordinal in the release. Identical copies are written once, with the first file
-- name in byte order. Missing concepts and relationships are counted in a NOTICE.
-- =====================================================================

-- SET parse.release = '2026.10';

DO $$
DECLARE
  the_release  text := nullif(pg_catalog.current_setting('parse.release', true), '');
  source       text := pg_catalog.format('%I.%I',
                   coalesce(nullif(pg_catalog.current_setting('parse.source_schema', true), ''), 'dp_data'),
                   coalesce(nullif(pg_catalog.current_setting('parse.source_table', true), ''), 'json_object'));
  deleted      bigint;
  written      bigint := 0;
  skipped      bigint := 0;
  line         record;
BEGIN
  IF the_release IS NULL THEN
    RAISE EXCEPTION 'parse.release is not set: SET parse.release = ''RELEASE'' first';
  END IF;
  IF the_release !~ '^[0-9A-Za-z][0-9A-Za-z._-]{0,30}$' THEN
    RAISE EXCEPTION 'invalid release name: % (letters, digits, ''.'', ''_'' and ''-'', up to 31, '
                    'starting with a letter or digit)', the_release;
  END IF;

  PERFORM hm.create_release_partitions(the_release);

  IF NOT EXISTS (SELECT 1 FROM hm.participant_ordinal WHERE release = the_release) THEN
    RAISE EXCEPTION 'Stopped, nothing was written: release % has no participants in hm.participant_ordinal; '
                    'run participant_ordinal.sql first', the_release;
  END IF;

  DELETE FROM hm.event WHERE release = the_release AND source_class = 'Condition';
  GET DIAGNOSTICS deleted = ROW_COUNT;

  -- One statement: classify the source records, insert the usable ones, and return the
  -- log lines (kind 'skipped' or 'noted', a count and example ids).
  FOR line IN EXECUTE pg_catalog.format($sql$
    WITH
    po AS (
      SELECT ordinal, participant_id FROM hm.participant_ordinal WHERE release = $1
    ),

    -- Each distinct object, with the first file it was loaded from (byte order). An id
    -- with more than one distinct object had different content in different files.
    raw AS (
      SELECT id, data, min(file_path COLLATE "C") AS file_path,
             count(*) OVER (PARTITION BY id) AS versions
      FROM %1$s WHERE type = 'Condition'
      GROUP BY id, data
    ),

    -- The fields as the command reads them: a scalar's text, NULL when missing, null or
    -- blank (kept untrimmed otherwise); an age's number when it's a whole number.
    fields AS (
      SELECT r.id, r.file_path, r.versions, f.*,
             CASE WHEN jsonb_typeof(f.j_start) = 'number' THEN (f.j_start #>> '{}')::numeric END AS n_start,
             CASE WHEN jsonb_typeof(f.j_end)   = 'number' THEN (f.j_end   #>> '{}')::numeric END AS n_end
      FROM raw r
      CROSS JOIN LATERAL (SELECT r.data -> 'condition_provenance'        AS j_provenance,
                                 r.data -> 'associated_visit'            AS j_visit,
                                 r.data -> 'age_at_condition_start'      AS j_start,
                                 r.data -> 'age_at_condition_end'        AS j_end,
                                 r.data -> 'condition_concept'           AS j_concept,
                                 r.data -> 'condition_status'            AS j_status,
                                 r.data -> 'relationship_to_participant' AS j_relationship,
                                 r.data -> 'associated_participant'      AS j_participant) f
    ),
    scalars AS (
      SELECT f.*,
             CASE WHEN jsonb_typeof(j_provenance)   IN ('string', 'number', 'boolean')
                   AND j_provenance   #>> '{}' !~ '^\s*$' THEN j_provenance   #>> '{}' END AS provenance,
             CASE WHEN jsonb_typeof(j_visit)        IN ('string', 'number', 'boolean')
                   AND j_visit        #>> '{}' !~ '^\s*$' THEN j_visit        #>> '{}' END AS visit,
             CASE WHEN jsonb_typeof(j_concept)      IN ('string', 'number', 'boolean')
                   AND j_concept      #>> '{}' !~ '^\s*$' THEN j_concept      #>> '{}' END AS concept,
             CASE WHEN jsonb_typeof(j_status)       IN ('string', 'number', 'boolean')
                   AND j_status       #>> '{}' !~ '^\s*$' THEN j_status       #>> '{}' END AS status,
             CASE WHEN jsonb_typeof(j_relationship) IN ('string', 'number', 'boolean')
                   AND j_relationship #>> '{}' !~ '^\s*$' THEN j_relationship #>> '{}' END AS relationship,
             CASE WHEN jsonb_typeof(j_participant)  IN ('string', 'number', 'boolean')
                   AND j_participant  #>> '{}' !~ '^\s*$' THEN j_participant  #>> '{}' END AS participant
      FROM fields f
    ),

    -- Each record's first problem, in the command's order; NULL when it's written.
    classified AS (
      SELECT s.*, po.ordinal,
             CASE
               WHEN s.versions > 1
                 THEN 'with different content in different files with the same id'
               WHEN jsonb_typeof(s.j_provenance) IN ('object', 'array')
                 THEN 'with a bad condition_provenance (not a single value)'
               WHEN jsonb_typeof(s.j_visit) IN ('object', 'array')
                 THEN 'with a bad associated_visit (not a single value)'
               WHEN jsonb_typeof(s.j_start) NOT IN ('number', 'null')
                 THEN 'with a bad age_at_condition_start (not a number)'
               WHEN s.n_start <> trunc(s.n_start)
                 THEN 'with a bad age_at_condition_start (not a whole number)'
               WHEN s.n_start NOT BETWEEN -2147483648 AND 2147483647
                 THEN 'with a bad age_at_condition_start (out of range)'
               WHEN jsonb_typeof(s.j_end) NOT IN ('number', 'null')
                 THEN 'with a bad age_at_condition_end (not a number)'
               WHEN s.n_end <> trunc(s.n_end)
                 THEN 'with a bad age_at_condition_end (not a whole number)'
               WHEN s.n_end NOT BETWEEN -2147483648 AND 2147483647
                 THEN 'with a bad age_at_condition_end (out of range)'
               WHEN jsonb_typeof(s.j_concept) IN ('object', 'array')
                 THEN 'with a bad condition_concept (not a single value)'
               WHEN jsonb_typeof(s.j_status) IN ('object', 'array')
                 THEN 'with a bad condition_status (not a single value)'
               WHEN jsonb_typeof(s.j_relationship) IN ('object', 'array')
                 THEN 'with a bad relationship_to_participant (not a single value)'
               WHEN jsonb_typeof(s.j_participant) IN ('object', 'array')
                 THEN 'with a bad associated_participant (not a single value)'
               WHEN po.ordinal IS NULL
                 THEN 'with no participant_ordinal for associated_participant in this release'
             END AS problem
      FROM scalars s
      LEFT JOIN po ON po.participant_id = s.participant
    ),

    written AS (
      INSERT INTO hm.event
        (release, source_record_id, source_class, source_file, record_provenance, ordinal, visit_id,
         age_start_days, age_end_days, age_start_slot, concept, status, relationship)
      SELECT $1, id, 'Condition', regexp_replace(file_path, '^.*[/\\]', ''), provenance, ordinal, visit,
             n_start::integer, n_end::integer, 'age_at_condition_start',
             coalesce(concept, 'N/A'), status, coalesce(relationship, 'N/A')
      FROM classified WHERE problem IS NULL
      RETURNING source_record_id
    ),

    notes AS (
      SELECT DISTINCT 'skipped' AS kind, problem AS what, id AS example   -- conflicting copies once
      FROM classified WHERE problem IS NOT NULL
      UNION ALL
      SELECT 'noted', 'with no condition_concept (written as N/A)', id
      FROM classified WHERE problem IS NULL AND concept IS NULL
      UNION ALL
      SELECT 'noted', 'with no relationship_to_participant (written as N/A)', id
      FROM classified WHERE problem IS NULL AND relationship IS NULL
    )
    SELECT kind, what, count(*) AS n,
           (array_agg(example ORDER BY example COLLATE "C"))[1:5] AS examples
    FROM notes GROUP BY kind, what
    UNION ALL
    SELECT 'written', NULL, (SELECT count(*) FROM written), NULL
    ORDER BY 1, 2
    $sql$, source) USING the_release
  LOOP
    IF line.kind = 'written' THEN
      written := line.n;
    ELSIF line.kind = 'skipped' THEN
      skipped := skipped + line.n;
      RAISE WARNING 'Skipped Condition records % % (e.g. %)', line.n, line.what, array_to_string(line.examples, ', ');
    ELSE
      RAISE NOTICE 'Condition records % % (e.g. %)', line.n, line.what, array_to_string(line.examples, ', ');
    END IF;
  END LOOP;

  RAISE NOTICE 'Filled release % of hm.event (Condition) from %: % Condition events written, % records skipped (% rows replaced)',
    the_release, source, written, skipped, deleted;
END
$$;
