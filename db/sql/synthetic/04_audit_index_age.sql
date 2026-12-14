-- Compare stored index ages with raw Participant.age_at_index.
-- Run in bdc_dp_hm_index, using a login already allowed to read dp_data.json_object
-- and the two hm tables.
-- Set synthetic.release in this Query Tool session first.
-- Raw records are joined by participant id; dp_data.json_object is not release-scoped.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='60s';
SELECT current_database(),session_user,current_user,current_setting('synthetic.release') AS release;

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
    FROM dp_data.json_object j
    JOIN selected p ON p.participant_id=j.id
    WHERE j.type='Participant'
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
ORDER BY research_study_id,audit_status;

-- Details for records needing investigation. No rows is expected for a clean load.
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
    FROM dp_data.json_object j
    JOIN selected p ON p.participant_id=j.id
    WHERE j.type='Participant'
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
ORDER BY research_study_id,ordinal;
ROLLBACK;
