"""load-measurement-observation: MeasurementObservation records into hm.event of bdc_dp_hm_index.

It writes the rows db/sql/measurement_observation_event.sql writes
(MeasurementObservationEvent in the hm_index model), reading the release's files instead of
a raw-records table. What all event loads share (duplicates, the insert, batching, logging)
is in loaders/event.py; this module has the MeasurementObservation-specific SQL: reading the
fields, the checks, and the column mapping.

Run load-participant for the release first. A rerun replaces the release's
MeasurementObservation rows of hm.event; rows of other classes stay. User and developer
documentation: docs/measurement-observation-loading.md and
docs/measurement-observation-loading-dev.md.

The mapping (HEAD_SQL below)
----------------------------
One row per MeasurementObservation record:

    source_record_id   id
    source_class       MeasurementObservation
    source_file        the file it was read from, without its directories
    ordinal            associated_participant's ordinal in hm.participant_ordinal (release-wide)
    visit_id           associated_visit
    age_start_days     age_at_observation  (age_start_slot is always that slot's name)
    concept            observation_type, or N/A when missing
    value_numeric      value_quantity.value_decimal, else value_quantity.value_integer
    value_operator     value_quantity.operator, as written
    unit               value_quantity.unit, as written

record_provenance, age_end_days, status and relationship stay NULL. An observation whose
value isn't a number (value_concept, value_enum, value_boolean, or none) is written with
value_numeric NULL. Numbers are kept exactly (5.40 stays 5.40). When value_decimal and
value_integer differ, the decimal is written and the record is counted (notes). Other
fields (method_type, qualifier, body_position, range_low, ...) have no column.

A value that's null or blank counts as missing; other values are copied untrimmed and
not recoded. A record is skipped, with the reason logged, when it has no id, a value is an
object or list where one value belongs, value_quantity isn't an object, a quantity isn't a
number, value_integer or the age isn't a whole number, the age is outside integer range,
or the participant has no ordinal in the release. Missing observation types are counted
(notes).

The file matching takes MeasurementObservation files only: a MeasurementObservationSet
file is a different class.
"""

from __future__ import annotations

from pathlib import Path

from bdc_portal_db_loader.loaders.event import EventClass, EventLoadResult, load_events
from bdc_portal_db_loader.settings import DEFAULT_BATCH_SIZE, ConnectionSettings

# The MeasurementObservation-specific start of the statement; loaders/event.py adds the
# rest. The contract (what classified and candidates hold) is in event.py's docstring.
HEAD_SQL = r"""
source AS (
  SELECT line.number, line.file, line.text::jsonb AS record   -- a line that isn't JSON fails here
  FROM unnest(%(lines)s::text[], %(files)s::text[]) WITH ORDINALITY AS line (text, file, number)
),

-- The fields as JSON. The quantity's fields are read only when value_quantity is an
-- object. A line that is JSON but not an object has no fields, so it is skipped for
-- having no id.
fields AS (
  SELECT s.number, s.file, f.*,
         CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'value_decimal' END AS j_decimal,
         CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'value_integer' END AS j_integer,
         CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'operator' END      AS j_operator,
         CASE WHEN jsonb_typeof(f.j_quantity) = 'object' THEN f.j_quantity -> 'unit' END          AS j_unit
  FROM source AS s
  CROSS JOIN LATERAL (SELECT s.record -> 'id'                     AS j_id,
                             s.record -> 'associated_visit'       AS j_visit,
                             s.record -> 'age_at_observation'     AS j_age,
                             s.record -> 'observation_type'       AS j_concept,
                             s.record -> 'value_quantity'         AS j_quantity,
                             s.record -> 'associated_participant' AS j_participant) AS f
),

-- A scalar's text; NULL when missing, null or blank (kept untrimmed otherwise). A
-- number's exact value.
scalars AS (
  SELECT f.*,
         CASE WHEN jsonb_typeof(j_age)     = 'number' THEN (j_age     #>> '{}')::numeric END AS n_age,
         CASE WHEN jsonb_typeof(j_decimal) = 'number' THEN (j_decimal #>> '{}')::numeric END AS n_decimal,
         CASE WHEN jsonb_typeof(j_integer) = 'number' THEN (j_integer #>> '{}')::numeric END AS n_integer,
         CASE WHEN jsonb_typeof(j_id)          IN ('string', 'number', 'boolean')
               AND j_id          #>> '{}' !~ '^\s*$' THEN j_id          #>> '{}' END AS id,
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
  FROM fields AS f
),

-- Each record's first problem, in measurement_observation_event.sql's order (the id
-- checks first); NULL when it can be written.
classified AS (
  SELECT s.*, po.ordinal,
         CASE
           WHEN jsonb_typeof(s.j_id) IN ('object', 'array')
             THEN 'with a bad id (not a single value)'
           WHEN s.id IS NULL
             THEN 'with no id'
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
  FROM scalars AS s
  LEFT JOIN hm.participant_ordinal AS po
         ON po.release        = %(release)s
        AND po.participant_id = s.participant
),

-- The rows that can be written, mapped to hm.event's columns.
candidates AS (
  SELECT c.number, c.file, c.id, c.ordinal,
         NULL::text                          AS provenance,
         c.visit,
         c.n_age::integer                    AS age_start,
         NULL::integer                       AS age_end,
         coalesce(c.concept, 'N/A')          AS concept,
         NULL::text                          AS status,
         NULL::text                          AS relationship,
         coalesce(c.n_decimal, c.n_integer)  AS value_numeric,
         c.operator                          AS value_operator,
         c.unit,
         array_remove(ARRAY[
           CASE WHEN c.concept IS NULL THEN 'with no observation_type (written as N/A)' END,
           CASE WHEN c.n_decimal <> c.n_integer
                THEN 'with value_quantity.value_decimal and value_integer different (value_decimal written)' END
         ], NULL) AS notes
  FROM classified AS c
  WHERE c.problem IS NULL
)
"""

MEASUREMENT_OBSERVATION = EventClass(
    class_name="MeasurementObservation", age_start_slot="age_at_observation", head_sql=HEAD_SQL
)


def load_measurement_observations(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> EventLoadResult:
    """Load the release's MeasurementObservation files into hm.event, replacing its
    MeasurementObservation rows. Returns counts; skipped records are in the run folder."""
    return load_events(MEASUREMENT_OBSERVATION, settings, release_dir, log_dir, batch_size=batch_size)
