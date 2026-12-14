"""load-drug-exposure: DrugExposure records into hm.event of bdc_dp_hm_index.

It writes the rows db/sql/drug_exposure_event.sql writes (DrugExposureEvent in the
hm_index model), reading the release's files instead of a raw-records table. What all
event loads share (duplicates, the insert, batching, logging) is in loaders/event.py; this
module has the DrugExposure-specific SQL: reading the fields, the checks, and the column
mapping.

Run load-participant for the release first. A rerun replaces the release's DrugExposure
rows of hm.event; rows of other classes stay. User and developer documentation:
docs/drug-exposure-loading.md and docs/drug-exposure-loading-dev.md.

The mapping (HEAD_SQL below)
----------------------------
One row per DrugExposure record:

    source_record_id   id
    source_class       DrugExposure
    source_file        the file it was read from, without its directories
    record_provenance  exposure_provenance
    ordinal            associated_participant's ordinal in hm.participant_ordinal (release-wide)
    visit_id           associated_visit
    age_start_days     age_at_exposure_start  (age_start_slot is always that slot's name)
    age_end_days       age_at_exposure_end (copied; never filled in from the start age)
    concept            drug_concept, or N/A when missing
    status             exposure_status (ABSENT records are kept)

relationship, value_numeric, value_operator and unit stay NULL. refills, quantity,
days_supply, sig and route_concept have no column.

A value that's null or blank counts as missing; other values are copied untrimmed and
not recoded. A record is skipped, with the reason logged, when it has no id, a value is
an object or list, an age isn't a whole number in integer range, or the participant has
no ordinal in the release. Missing drug concepts are counted (notes).
"""

from __future__ import annotations

from pathlib import Path

from bdc_portal_db_loader.loaders.event import EventClass, EventLoadResult, load_events
from bdc_portal_db_loader.settings import DEFAULT_BATCH_SIZE, ConnectionSettings

# The DrugExposure-specific start of the statement; loaders/event.py adds the rest. The
# contract (what classified and candidates hold) is in event.py's docstring.
HEAD_SQL = r"""
source AS (
  SELECT line.number, line.file, line.text::jsonb AS record   -- a line that isn't JSON fails here
  FROM unnest(%(lines)s::text[], %(files)s::text[]) WITH ORDINALITY AS line (text, file, number)
),

-- The fields as JSON, and an age's number when it's a number. A line that is JSON but
-- not an object has no fields, so it is skipped for having no id.
fields AS (
  SELECT s.number, s.file, f.*,
         CASE WHEN jsonb_typeof(f.j_start) = 'number' THEN (f.j_start #>> '{}')::numeric END AS n_start,
         CASE WHEN jsonb_typeof(f.j_end)   = 'number' THEN (f.j_end   #>> '{}')::numeric END AS n_end
  FROM source AS s
  CROSS JOIN LATERAL (SELECT s.record -> 'id'                     AS j_id,
                             s.record -> 'exposure_provenance'    AS j_provenance,
                             s.record -> 'associated_visit'       AS j_visit,
                             s.record -> 'age_at_exposure_start'  AS j_start,
                             s.record -> 'age_at_exposure_end'    AS j_end,
                             s.record -> 'drug_concept'           AS j_concept,
                             s.record -> 'exposure_status'        AS j_status,
                             s.record -> 'associated_participant' AS j_participant) AS f
),

-- A scalar's text; NULL when missing, null or blank (kept untrimmed otherwise).
scalars AS (
  SELECT f.*,
         CASE WHEN jsonb_typeof(j_id)          IN ('string', 'number', 'boolean')
               AND j_id          #>> '{}' !~ '^\s*$' THEN j_id          #>> '{}' END AS id,
         CASE WHEN jsonb_typeof(j_provenance)  IN ('string', 'number', 'boolean')
               AND j_provenance  #>> '{}' !~ '^\s*$' THEN j_provenance  #>> '{}' END AS provenance,
         CASE WHEN jsonb_typeof(j_visit)       IN ('string', 'number', 'boolean')
               AND j_visit       #>> '{}' !~ '^\s*$' THEN j_visit       #>> '{}' END AS visit,
         CASE WHEN jsonb_typeof(j_concept)     IN ('string', 'number', 'boolean')
               AND j_concept     #>> '{}' !~ '^\s*$' THEN j_concept     #>> '{}' END AS concept,
         CASE WHEN jsonb_typeof(j_status)      IN ('string', 'number', 'boolean')
               AND j_status      #>> '{}' !~ '^\s*$' THEN j_status      #>> '{}' END AS status,
         CASE WHEN jsonb_typeof(j_participant) IN ('string', 'number', 'boolean')
               AND j_participant #>> '{}' !~ '^\s*$' THEN j_participant #>> '{}' END AS participant
  FROM fields AS f
),

-- Each record's first problem, in drug_exposure_event.sql's order (the id checks first);
-- NULL when it can be written.
classified AS (
  SELECT s.*, po.ordinal,
         CASE
           WHEN jsonb_typeof(s.j_id) IN ('object', 'array')
             THEN 'with a bad id (not a single value)'
           WHEN s.id IS NULL
             THEN 'with no id'
           WHEN jsonb_typeof(s.j_provenance) IN ('object', 'array')
             THEN 'with a bad exposure_provenance (not a single value)'
           WHEN jsonb_typeof(s.j_visit) IN ('object', 'array')
             THEN 'with a bad associated_visit (not a single value)'
           WHEN jsonb_typeof(s.j_start) NOT IN ('number', 'null')
             THEN 'with a bad age_at_exposure_start (not a number)'
           WHEN s.n_start <> trunc(s.n_start)
             THEN 'with a bad age_at_exposure_start (not a whole number)'
           WHEN s.n_start NOT BETWEEN -2147483648 AND 2147483647
             THEN 'with a bad age_at_exposure_start (out of range)'
           WHEN jsonb_typeof(s.j_end) NOT IN ('number', 'null')
             THEN 'with a bad age_at_exposure_end (not a number)'
           WHEN s.n_end <> trunc(s.n_end)
             THEN 'with a bad age_at_exposure_end (not a whole number)'
           WHEN s.n_end NOT BETWEEN -2147483648 AND 2147483647
             THEN 'with a bad age_at_exposure_end (out of range)'
           WHEN jsonb_typeof(s.j_concept) IN ('object', 'array')
             THEN 'with a bad drug_concept (not a single value)'
           WHEN jsonb_typeof(s.j_status) IN ('object', 'array')
             THEN 'with a bad exposure_status (not a single value)'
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
  SELECT c.number, c.file, c.id, c.ordinal, c.provenance, c.visit,
         c.n_start::integer         AS age_start,
         c.n_end::integer           AS age_end,
         coalesce(c.concept, 'N/A') AS concept,
         c.status,
         NULL::text                 AS relationship,
         NULL::numeric              AS value_numeric,
         NULL::text                 AS value_operator,
         NULL::text                 AS unit,
         array_remove(ARRAY[
           CASE WHEN c.concept IS NULL THEN 'with no drug_concept (written as N/A)' END
         ], NULL) AS notes
  FROM classified AS c
  WHERE c.problem IS NULL
)
"""

DRUG_EXPOSURE = EventClass(class_name="DrugExposure", age_start_slot="age_at_exposure_start", head_sql=HEAD_SQL)


def load_drug_exposures(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> EventLoadResult:
    """Load the release's DrugExposure files into hm.event, replacing its DrugExposure rows.
    Returns counts; skipped records are in the run folder."""
    return load_events(DRUG_EXPOSURE, settings, release_dir, log_dir, batch_size=batch_size)
