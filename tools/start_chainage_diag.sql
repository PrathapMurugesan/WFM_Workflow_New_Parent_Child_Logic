-- READ-ONLY: why do ~524 UPCs have no start chainage in the geometry data?
--   psql -P pager=off -f tools/start_chainage_diag.sql
-- Values are read through to_jsonb(row) so a missing column gives NULL instead of an error.

\echo '== 1. chainage / km columns in the geometry + master tables'
SELECT table_name, column_name, data_type
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name IN ('geometry_parent', 'geometry_child', 'master_upc_project')
  AND (column_name ILIKE '%chainage%' OR column_name ILIKE '%_km%' OR column_name IN ('upc', 'source_system', 'lanes', 'total_records'))
ORDER BY 1, 2;

\echo '== 2. geometry_parent: rows / UPCs with start_chainage NULL, 0 or filled - NSV vs other sources'
SELECT CASE WHEN id ~ '^[NM]_.*_P[0-9]_?C[0-9]' THEN 'NSV' ELSE coalesce(to_jsonb(g)->>'source_system', 'other') END AS source,
       CASE WHEN to_jsonb(g)->>'start_chainage' IS NULL THEN 'NULL'
            WHEN (to_jsonb(g)->>'start_chainage')::numeric = 0 THEN 'zero'
            ELSE 'filled' END AS start_chainage,
       count(*) AS parent_rows,
       count(DISTINCT to_jsonb(g)->>'upc') AS upcs,
       count(*) FILTER (WHERE to_jsonb(g)->>'end_chainage' IS NULL) AS end_also_null
FROM public.geometry_parent g
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '== 3. the NULL-start parents: do they have child rows (with chainage) we could take it from?'
CREATE TEMP TABLE null_parent AS
SELECT id, to_jsonb(g)->>'upc' AS upc, to_jsonb(g)->>'source_system' AS source_system,
       to_jsonb(g)->>'total_records' AS total_records, to_jsonb(g)->>'lanes' AS lanes,
       to_jsonb(g)->>'created_at' AS created_at
FROM public.geometry_parent g
WHERE to_jsonb(g)->>'start_chainage' IS NULL OR (to_jsonb(g)->>'start_chainage')::numeric = 0;
CREATE INDEX ON null_parent (id);
ANALYZE null_parent;
SELECT count(*) AS null_parents,
       count(*) FILTER (WHERE c.n IS NULL)       AS no_child_rows,
       count(*) FILTER (WHERE c.n > 0)           AS with_child_rows,
       count(*) FILTER (WHERE c.min_start IS NOT NULL) AS child_has_start_chainage
FROM null_parent p
LEFT JOIN (SELECT parent_id, count(*) AS n, min((to_jsonb(gc)->>'start_chainage')::numeric) AS min_start
           FROM public.geometry_child gc
           WHERE parent_id IN (SELECT id FROM null_parent)
           GROUP BY parent_id) c ON c.parent_id = p.id;

\echo '== 4. NULL-start parents by source_system / creation day (who wrote them, when)'
SELECT coalesce(source_system, '?') AS source_system, left(coalesce(created_at, '?'), 10) AS created_day,
       count(*) AS parents, count(DISTINCT upc) AS upcs
FROM null_parent GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30;

\echo '== 5. 20 sample NULL-start parents'
SELECT id, upc, source_system, lanes, total_records, created_at FROM null_parent ORDER BY upc LIMIT 20;

\echo '== 6. master_upc_project: start chainage (chainage_from_km) / end (chainage_to_km) filled or not'
SELECT count(*) AS master_rows,
       count(*) FILTER (WHERE chainage_from_km IS NULL) AS from_km_null,
       count(*) FILTER (WHERE chainage_from_km = 0)     AS from_km_zero,
       count(*) FILTER (WHERE chainage_to_km IS NULL)   AS to_km_null,
       count(*) FILTER (WHERE chainage_from_km IS NULL AND chainage_to_km IS NULL) AS both_null,
       count(*) FILTER (WHERE (to_jsonb(m)->>'is_active') IN ('true', 't')) AS active
FROM public.master_upc_project m;

\echo '== 7. master UPCs (slash form) vs geometry_parent UPCs (underscore form, normalised): with / without geometry, start chainage in master'
SELECT CASE WHEN g.u IS NULL THEN 'no geometry_parent' ELSE 'has geometry_parent' END AS geometry,
       CASE WHEN m.chainage_from_km IS NULL THEN 'master from_km NULL' ELSE 'master from_km filled' END AS master_start,
       count(*) AS master_upcs
FROM (SELECT DISTINCT upc, upper(regexp_replace(upc, '[^A-Za-z0-9]', '', 'g')) AS u, chainage_from_km
      FROM public.master_upc_project) m
LEFT JOIN (SELECT DISTINCT upper(regexp_replace(upc, '[^A-Za-z0-9]', '', 'g')) AS u FROM public.geometry_parent) g ON g.u = m.u
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '== 8. 20 sample master UPCs WITH geometry but NO chainage_from_km (could be filled from geometry_parent)'
SELECT m.upc, m.chainage_from_km, m.chainage_to_km, m.length_km, gp.start_chainage AS geom_start_m, gp.end_chainage AS geom_end_m
FROM public.master_upc_project m
JOIN public.geometry_parent gp ON upper(regexp_replace(gp.upc, '[^A-Za-z0-9]', '', 'g')) = upper(regexp_replace(m.upc, '[^A-Za-z0-9]', '', 'g'))
WHERE m.chainage_from_km IS NULL
ORDER BY m.upc LIMIT 20;
