-- Spike S2 (native): a fresh DuckDB attaches the frozen lake over HTTP, as a public user would.
INSTALL ducklake; INSTALL spatial; INSTALL httpfs; LOAD spatial;
ATTACH 'ducklake:http://localhost:8000/_lake/current.ducklake' AS cat (READ_ONLY);

.print '── tables'
SELECT schema_name, table_name, estimated_size FROM duckdb_tables() WHERE database_name = 'cat' AND schema_name NOT IN ('meta','vocab') ORDER BY 1, 2;

.print '── datasets by ship (cruise DOI → cruise → ship, via concept_closure)'
SELECT s.pref_label->>'$.fr' AS ship, count(DISTINCT t.resource_id) AS datasets, string_agg(DISTINCT left(coalesce(r.title->>'en', r.title->>'fr', r.title->>'und'), 50), ' | ') AS examples
FROM cat.meta.tags t
JOIN cat.vocab.concept_closure cc ON cc.uri = t.concept_uri
JOIN cat.vocab.concepts s ON s.uri = cc.ancestor AND s.scheme_id = 'fleet' AND len(s.broader) > 0
JOIN cat.meta.resources r ON r.id = t.resource_id
WHERE t.source = 'resolved' GROUP BY ALL ORDER BY datasets DESC;

.print '── browse tree: fleet category > ship > cruise, with dataset counts'
SELECT cat_.pref_label->>'$.fr' AS category, ship.pref_label->>'$.fr' AS ship, cr.pref_label->>'$.en' AS cruise, count(DISTINCT t.resource_id) AS n
FROM cat.meta.tags t JOIN cat.vocab.concepts cr ON cr.uri = t.concept_uri AND cr.scheme_id = 'cruises'
JOIN cat.vocab.concepts ship ON ship.uri = cr.broader[1]
JOIN cat.vocab.concepts cat_ ON cat_.uri = ship.broader[1]
GROUP BY ALL ORDER BY 1, 2, 3 LIMIT 12;

.print '── which IHO sea areas does each dataset touch (spatial tags from the data)'
SELECT left(coalesce(r.title->>'en', r.title->>'fr', r.title->>'und'), 45) AS dataset, t.label AS area, t.confidence
FROM cat.meta.tags t JOIN cat.meta.resources r ON r.id = t.resource_id
WHERE t.source = 'spatial' AND t.scheme = 'iho-sea-areas' ORDER BY dataset, confidence DESC LIMIT 15;

.print '── MSFD subregions ↔ IHO areas (closeMatch from overlap)'
SELECT a.pref_label->>'$.fr' AS msfd, b.pref_label->>'$.en' AS iho
FROM cat.vocab.concept_relations r JOIN cat.vocab.concepts a ON a.uri = r.uri JOIN cat.vocab.concepts b ON b.uri = r.target
WHERE r.rel = 'closeMatch';

.print '── cross-dataset SQL: transitional water bodies per MSFD subregion (Sandre data × DCSMM data)'
SELECT s.srm_fr AS subregion, count(*) AS water_bodies, round(sum(w.SurfaceTotaleKm)) AS km2
FROM cat.simm.masses_d_eau_de_transition_france_entiere w
JOIN cat.airesmarines.dcsmm_sous_regions_marines_france s ON ST_Intersects(w.geometry, s.geometry)
GROUP BY ALL ORDER BY water_bodies DESC;

.print '── time travel: snapshots available'
SELECT count(*) AS snapshots, min(snapshot_time), max(snapshot_time) FROM ducklake_snapshots('cat');
