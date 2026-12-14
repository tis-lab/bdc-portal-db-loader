-- =====================================================================
-- Fills one release's MeasurementObservation rows of hm.event from the
-- MeasurementObservation objects in a json_object table in the same database (as the
-- load command writes it), per MeasurementObservationEvent in schema/db/hm_index.yaml.
-- Values are copied as they are, without recoding. It's the SQL equivalent of the
-- parse-measurement-observation-event command and writes the same rows.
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
--        -c "SET parse.release = '2026.10'" -f measurement_observation_event.sql
--
-- Or in pgAdmin: run SET parse.release = '2026.10'; then this file.
--
-- It's one statement, so it's all or nothing. It creates the release's partitions that
-- don't exist yet, stops if the release has no participant ordinals, deletes the
-- release's MeasurementObservation rows of hm.event (other classes' rows stay), and
-- inserts one row per MeasurementObservation record:
--
--   source_record_id   id
--   source_file        the file it was loaded from, without its directories
--   ordinal            associated_participant's ordinal in hm.participant_ordinal
--   visit_id           associated_visit
--   age_start_days     age_at_observation  (age_start_slot is always that slot's name)
--   concept            observation_type, or N/A when missing
--   value_numeric      value_quantity.value_decimal, else value_quantity.value_integer
--   value_operator     value_quantity.operator, as written
--   unit               value_quantity.unit, as written
--
-- record_provenance, age_end_days, status and relationship stay NULL. An observation
-- whose value isn't a number is written with value_numeric NULL. Numbers are kept
-- exactly (5.40 stays 5.40). A value_decimal and value_integer that differ: the decimal
-- is written and the record counted in a NOTICE.
--
-- A value that's null or blank counts as missing; other values are copied untrimmed, as
-- the command does. Records are skipped, with a WARNING giving the count and up to 5
-- example ids, when the same id has different content in different files, a value is
-- an object or list where one value belongs, value_quantity isn't an object, a quantity
-- isn't a number, value_integer or the age isn't a whole number, the age is outside
-- integer range, or the participant has no ordinal in the release. Identical copies are
-- written once, with the first file name in byte order.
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

  DELETE FROM hm.event WHERE release = the_release AND source_class = 'MeasurementObservation';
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
      FROM %1$s WHERE type = 'MeasurementObservation'
      GROUP BY id, data
    ),

    -- The JSON values the command reads. The quantity's fields are read only when
    -- value_quantity is an object.
    fields AS (
      SELECT r.id, r.file_path, r.versions, f.*,
             CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'value_decimal' END AS j_decimal,
             CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'value_integer' END AS j_integer,
             CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'operator' END      AS j_operator,
             CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'unit' END          AS j_unit
      FROM raw r
      CROSS JOIN LATERAL (SELECT r.data -> 'associated_visit'       AS j_visit,
                                 r.data -> 'age_at_observation'     AS j_age,
                                 r.data -> 'observation_type'       AS j_concept,
                                 r.data -> 'value_quantity'         AS j_quantity,
                                 r.data -> 'associated_participant' AS j_participant) f
    ),

    -- A scalar's text, NULL when missing, null or blank (kept untrimmed otherwise); a
    -- number's exact value.
    scalars AS (
      SELECT f.*,
             CASE WHEN jsonb_typeof(j_age)     = 'number' THEN (j_age     #>> '{}')::numeric END AS n_age,
             CASE WHEN jsonb_typeof(j_decimal) = 'number' THEN (j_decimal #>> '{}')::numeric END AS n_decimal,
             CASE WHEN jsonb_typeof(j_integer) = 'number' THEN (j_integer #>> '{}')::numeric END AS n_integer,
             CASE WHEN jsonb_typeof(j_visit)       IN ('string', 'number', 'boolean')
                   AND j_visit       #>> '{}' !~ '^\s*$' THEN j_visit       #>> '{}' END AS visit,
             CASE WHEN jsonb_typeof(j_concept)     IN ('string', 'number', 'boolean')
                   AND j_concept     #>> '{}' !~ '^\s*$' THEN j_concept     #>> '{}' END AS concept,
             CASE WHEN jsonb_typeof(j_operator)    IN ('string', 'number', 'boolean')
                   AND j_operator    #>> '{}' !~ '^\s*$' THEN j_operator    #>> '{}' END AS operator,
             CASE WHEN jsonb_typeof(j_unit)        IN ('string', 'number', 'boolean')
                   AND j_unit        #>> '{}' !~ '^\s*$' THEN j_unit        #>> '{}' END AS unit,
             CASE WHEN jsonb_typeof(j_participant) IN ('string', 'number', 'boolean')
                   AND j_participant #>> '{}' !~ '^\s*$' THEN j_participant #>> '{}' END AS participant
      FROM fields f
    ),

    -- Each record's first problem, in the command's order; NULL when it's written.
    classified AS (
      SELECT s.*, po.ordinal,
             CASE
               WHEN s.versions > 1
                 THEN 'with different content in different files with the same id'
               WHEN jsonb_typeof(s.j_visit) IN ('object', 'array')
                 THEN 'with a bad associated_visit (not a single value)'
               WHEN jsonb_typeof(s.j_age) NOT IN ('number', 'null')
                 THEN 'with a bad age_at_observation (not a number)'
               WHEN s.n_age <> trunc(s.n_age)
                 THEN 'with a bad age_at_observation (not a whole number)'
               WHEN s.n_age NOT BETWEEN -2147483648 AND 2147483647
                 THEN 'with a bad age_at_observation (out of range)'
               WHEN jsonb_typeof(s.j_concept) IN ('object', 'array')
                 THEN 'with a bad observation_type (not a single value)'
               WHEN jsonb_typeof(s.j_quantity) NOT IN ('object', 'null')
                 THEN 'with a bad value_quantity (not an object)'
               WHEN jsonb_typeof(s.j_decimal) NOT IN ('number', 'null')
                 THEN 'with a bad value_quantity.value_decimal (not a number)'
               WHEN jsonb_typeof(s.j_integer) NOT IN ('number', 'null')
                 THEN 'with a bad value_quantity.value_integer (not a number)'
               WHEN s.n_integer <> trunc(s.n_integer)
                 THEN 'with a bad value_quantity.value_integer (not a whole number)'
               WHEN jsonb_typeof(s.j_operator) IN ('object', 'array')
                 THEN 'with a bad value_quantity.operator (not a single value)'
               WHEN jsonb_typeof(s.j_unit) IN ('object', 'array')
                 THEN 'with a bad value_quantity.unit (not a single value)'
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
        (release, source_record_id, source_class, source_file, ordinal, visit_id,
         age_start_days, age_start_slot, concept, value_numeric, value_operator, unit)
      SELECT $1, id, 'MeasurementObservation', regexp_replace(file_path, '^.*[/\\]', ''), ordinal, visit,
             n_age::integer, 'age_at_observation', coalesce(concept, 'N/A'),
             coalesce(n_decimal, n_integer), operator, unit
      FROM classified WHERE problem IS NULL
      RETURNING source_record_id
    ),

    notes AS (
      SELECT DISTINCT 'skipped' AS kind, problem AS what, id AS example   -- conflicting copies once
      FROM classified WHERE problem IS NOT NULL
      UNION ALL
      SELECT 'noted', 'with no observation_type (written as N/A)', id
      FROM classified WHERE problem IS NULL AND concept IS NULL
      UNION ALL
      SELECT 'noted', 'with value_quantity.value_decimal and value_integer different (value_decimal written)', id
      FROM classified WHERE problem IS NULL AND n_decimal <> n_integer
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
      RAISE WARNING 'Skipped MeasurementObservation records % % (e.g. %)', line.n, line.what,
        array_to_string(line.examples, ', ');
    ELSE
      RAISE NOTICE 'MeasurementObservation records % % (e.g. %)', line.n, line.what,
        array_to_string(line.examples, ', ');
    END IF;
  END LOOP;

  RAISE NOTICE 'Filled release % of hm.event (MeasurementObservation) from %: % MeasurementObservation events written, '
               '% records skipped (% rows replaced)',
    the_release, source, written, skipped, deleted;
END
$$;
