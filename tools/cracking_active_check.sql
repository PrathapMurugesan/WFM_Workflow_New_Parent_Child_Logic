-- READ-ONLY: rows still active (is_deleted not true) in master_cracking_as_per_ca + master_cracking_child_10m.
-- psql -P pager=off -f tools/cracking_active_check.sql      (child_10m is ~89 GB: 10-30 min)
\timing on
SET statement_timeout = '7200s';
SET max_parallel_workers_per_gather = 4;

-- one scan per table: every row that is NOT deleted
CREATE TEMP TABLE act AS
  SELECT 'master_cracking_as_per_ca'::text AS tbl, id::text AS id, deleted_at
  FROM public.master_cracking_as_per_ca WHERE is_deleted IS NOT TRUE;
INSERT INTO act
  SELECT 'master_cracking_child_10m', id::text, deleted_at
  FROM public.master_cracking_child_10m WHERE is_deleted IS NOT TRUE;

-- 1. approx table size vs still active
SELECT c.relname AS tbl, c.reltuples::bigint AS approx_rows,
       (SELECT count(*) FROM act WHERE act.tbl = c.relname) AS still_active
FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
  AND c.relname IN ('master_cracking_as_per_ca', 'master_cracking_child_10m') ORDER BY 1;

-- 2. still active: NSV ids vs other sources (by id prefix)
SELECT tbl,
       CASE WHEN id ~ '^[NM]_.*_P[0-9]_?C[0-9]_' THEN 'NSV'
            ELSE 'other: ' || coalesce(substring(id from '^[A-Za-z]+[/_-]?'), left(id, 4)) END AS source,
       count(*) AS active_rows, min(id) AS example_id
FROM act GROUP BY 1, 2 ORDER BY 1, 3 DESC;

-- 3. active NSV rows per survey (should be empty)
SELECT tbl, regexp_replace(substring(id from '^(.+?_P[0-9]_?C[0-9])(_|$)'), '_P([0-9])_?C([0-9])$', '_P\1C\2') AS survey,
       count(*) AS active_rows
FROM act WHERE id ~ '^[NM]_.*_P[0-9]_?C[0-9]_'
GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 50;
