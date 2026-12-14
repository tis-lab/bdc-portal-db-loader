-- Check the refreshed release in bdc_dp_hm_index. This file only reads data.
-- Use the same connection as step 01, or set synthetic.release again:
--   SET synthetic.release = '2026.10';
-- Run with a role that can read the source and support tables, such as rebuild_job.
BEGIN READ ONLY;
SELECT 'participant_ordinal' AS table_name,count(*) AS rows FROM hm.participant_ordinal WHERE release=current_setting('synthetic.release')
UNION ALL SELECT 'participant_attribute',count(*) FROM hm.participant_attribute WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'event',count(*) FROM hm.event WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'release_check (preserved)',count(*) FROM hm.release_check WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'group_range',count(*) FROM hm.group_range WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'term_closure',count(*) FROM hm.term_closure WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'term_member',count(*) FROM hm.term_member WHERE release=current_setting('synthetic.release')
          UNION ALL SELECT 'public_summary',count(*) FROM hm.public_summary WHERE release=current_setting('synthetic.release');
COMMIT;
-- Show the overview row separately so its status is easy to inspect.
SELECT release,filter_terms,total_status,total_count,listed_studies,suppressed_study_count,facets
FROM hm.public_summary WHERE release=current_setting('synthetic.release') AND cardinality(filter_terms)=0;


-- Column values and published age bins are different things. This check never
-- infers index age from a baseline visit or changes the stored values.
SELECT p.research_study_id,
       count(*) AS participants,
       count(a.ordinal) AS attribute_rows,
       count(a.age_at_index_days) AS populated_index_ages,
       count(a.age_at_baseline_days) AS populated_baseline_ages,
       count(*) FILTER (WHERE a.age_at_index_days IS NOT NULL
                         AND a.age_at_index_days = a.age_at_baseline_days) AS equal_index_and_baseline,
    min(a.age_at_index_days) AS minimum_index_days,
       max(a.age_at_index_days) AS maximum_index_days
FROM hm.participant_ordinal p
         LEFT JOIN hm.participant_attribute a ON a.release=p.release AND a.ordinal=p.ordinal
WHERE p.release=current_setting('synthetic.release')
GROUP BY p.research_study_id ORDER BY p.research_study_id;

-- Step 01 preserves the publication mapping that labels baseline-derived bins
-- as age_at_index.
SELECT release, filter_terms, facets->'participants' AS published_participant_facets
FROM hm.public_summary
WHERE release=current_setting('synthetic.release') AND cardinality(filter_terms)=0;
