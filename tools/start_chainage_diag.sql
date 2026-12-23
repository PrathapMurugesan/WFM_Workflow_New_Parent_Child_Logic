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

\echo '== 9. ACTIVE master, one row per UPC: start chainage missing - how many, how many look like start = 0 stored as NULL, how many have our geometry'
CREATE TEMP TABLE am AS
SELECT DISTINCT ON (u) upc, u, chainage_from_km, chainage_to_km, length_km
FROM (SELECT m.*, upper(regexp_replace(m.upc, '[^A-Za-z0-9]', '', 'g')) AS u FROM public.master_upc_project m
      WHERE (to_jsonb(m)->>'is_active') IN ('true', 't')) x
ORDER BY u, chainage_from_km NULLS LAST;
CREATE TEMP TABLE gp AS
SELECT upper(regexp_replace(upc, '[^A-Za-z0-9]', '', 'g')) AS u, min(start_chainage) AS s_m, max(end_chainage) AS e_m
FROM public.geometry_parent GROUP BY 1;
SELECT count(*) AS active_upcs,
       count(*) FILTER (WHERE chainage_from_km IS NULL) AS from_km_null,
       count(*) FILTER (WHERE chainage_from_km IS NULL AND chainage_to_km IS NOT NULL
                        AND abs(chainage_to_km - length_km) <= 0.05) AS null_but_to_equals_length_so_start_0,
       count(*) FILTER (WHERE chainage_from_km IS NULL AND chainage_to_km IS NULL) AS from_and_to_null,
       count(*) FILTER (WHERE chainage_from_km IS NULL AND gp.u IS NOT NULL) AS from_null_with_geometry,
       count(*) FILTER (WHERE chainage_from_km IS NULL AND gp.u IS NULL) AS from_null_no_geometry
FROM am LEFT JOIN gp USING (u);

\echo '== 10. the start_chainage = 0 geometry parents: is 0 real (child rows also start at 0) or wrong?'
SELECT count(*) AS zero_parents,
       count(*) FILTER (WHERE c.min_start = 0) AS child_starts_at_0,
       count(*) FILTER (WHERE c.min_start > 0) AS child_starts_later,
       count(*) FILTER (WHERE c.min_start < 0) AS child_negative
FROM public.geometry_parent p
JOIN (SELECT parent_id, min(start_chainage) AS min_start FROM public.geometry_child
      WHERE parent_id IN (SELECT id FROM public.geometry_parent WHERE start_chainage = 0) GROUP BY parent_id) c
  ON c.parent_id = p.id
WHERE p.start_chainage = 0;

\echo '== 11. proposal (NOT applied): active master UPCs without chainage_from_km that have our geometry -> /tmp/chainage_from_km_proposal.csv'
\copy (SELECT am.upc, am.chainage_from_km, am.chainage_to_km, am.length_km, round((gp.s_m / 1000.0)::numeric, 3) AS geom_start_km, round((gp.e_m / 1000.0)::numeric, 3) AS geom_end_km, round(((gp.e_m - gp.s_m) / 1000.0)::numeric, 3) AS geom_length_km, round(((gp.e_m - gp.s_m) / 1000.0)::numeric - am.length_km, 3) AS length_diff_km, CASE WHEN am.chainage_to_km IS NOT NULL AND abs(am.chainage_to_km - am.length_km) <= 0.05 THEN 'to = length -> start 0' WHEN abs(((gp.e_m - gp.s_m) / 1000.0)::numeric - am.length_km) <= 1 THEN 'geometry length ~ master length' ELSE 'CHECK: geometry length differs' END AS note FROM am JOIN gp USING (u) WHERE am.chainage_from_km IS NULL ORDER BY am.upc) TO '/tmp/chainage_from_km_proposal.csv' WITH CSV HEADER
\echo 'written /tmp/chainage_from_km_proposal.csv'
