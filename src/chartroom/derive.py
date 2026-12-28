"""Derived tables, rebuilt at each release (PLAN.md §6.2 step 4)."""

from __future__ import annotations

import duckdb

from . import search, lake, vocab

GAZETTEERS = ("iho-sea-areas", "msfd-subregions")
# Coastal tolerance: gazetteer coastlines are generalised (the IHO polygons stop 200-300 m off
# the Ngouja and Zuydcoote beaches), so a coastal dataset that meets no area of a gazetteer is
# tagged with the areas within this distance, as source 'spatial_near' and confidence 0.
COASTAL_TOLERANCE_KM = 1.0
KM_PER_DEGREE = 111.32  # one degree of latitude; east-west the tolerance is narrower (cos(lat))


def geometry_column(con: duckdb.DuckDBPyConnection, lake_table: str) -> str | None:
    ns, tbl = lake_table.split(".", 1)
    r = lake.rows(con, "SELECT column_name FROM duckdb_columns() WHERE database_name = 'lk' AND schema_name = ? "
                       "AND table_name = ? AND data_type LIKE 'GEOMETRY%'", [ns, tbl])
    return r[0][0] if r else None


def geometry_tables(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """resource → its first lake table with a geometry column (resources may have several tables)."""
    out: dict[str, str] = {}
    for rid, t, _ in lake.resource_tables(con):
        if rid not in out and geometry_column(con, t):
            out[rid] = t
    return out


LABEL = "coalesce(c.pref_label->>'$.en', c.pref_label->>'$.fr', json_extract_string(c.pref_label, '$.*')[1])"


def _gazetteer_tiles(con: duckdb.DuckDBPyConnection) -> None:
    """The gazetteers' tiled areas, read once into a temp table with a spatial index (the lake table is scanned
    once per release instead of once per resource), and every resource's bbox (_bbox)."""
    gaz = ", ".join(f"'{g}'" for g in GAZETTEERS)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _gz AS
        SELECT cg.uri, {LABEL} AS label, c.scheme_id, cg.geometry, ST_Area(cg.geometry) AS area,
               ST_XMin(cg.geometry) AS x0, ST_YMin(cg.geometry) AS y0, ST_XMax(cg.geometry) AS x1, ST_YMax(cg.geometry) AS y1
        FROM lk.vocab.concept_tiles cg
        JOIN lk.vocab.concepts c ON c.uri = cg.uri AND c.scheme_id IN ({gaz})""")
    con.execute("CREATE INDEX _gz_rtree ON _gz USING RTREE (geometry)")
    con.execute("""CREATE OR REPLACE TEMP TABLE _bbox AS
        SELECT id, ST_MakeEnvelope(xmin, ymin, xmax, ymax) AS g, (xmax - xmin) * (ymax - ymin) AS area,
               xmin AS x0, ymin AS y0, xmax AS x1, ymax AS y1
        FROM lk.meta.resources WHERE xmin IS NOT NULL""")


def _data_footprints(con: duckdb.DuckDBPyConnection) -> dict[str, tuple[str, str]]:
    """resource id → (lake table, geometry column), for resources whose main table has geometries."""
    out = {}
    for rid, lake_table in geometry_tables(con).items():
        geom = geometry_column(con, lake_table)
        if geom:
            ns, tbl = lake_table.split(".", 1)
            out[rid] = (f"lk.{lake.quote_ident(ns)}.{lake.quote_ident(tbl)}", lake.quote_ident(geom))
    return out


def _boxes_without_data(con: duckdb.DuckDBPyConnection, data: dict) -> None:
    con.execute("CREATE OR REPLACE TEMP TABLE _skip AS SELECT unnest(?::VARCHAR[]) AS id", [list(data)])
    con.execute("CREATE OR REPLACE TEMP TABLE _bb AS SELECT * FROM _bbox WHERE id NOT IN (SELECT id FROM _skip)")


def spatial_tags(con: duckdb.DuckDBPyConnection) -> int:
    """Tag resources with the gazetteer areas their data (else their bbox) intersects.

    confidence = share of the features that intersect the area (data), or share of the
    metadata bbox covered by the area (no data; areas in degrees, rough).
    """
    con.execute("DELETE FROM lk.meta.tags WHERE source = 'spatial'")
    _gazetteer_tiles(con)
    data = _data_footprints(con)
    for rid, (qt, geom) in data.items():  # a few tables: one query each
        con.execute(f"""
            INSERT INTO lk.meta.tags
            WITH d AS (SELECT row_number() OVER () AS fid, {geom} AS g FROM {qt}),
                 n AS (SELECT count(*) AS n FROM d)
            SELECT ?, gz.uri, any_value(gz.label), any_value(gz.scheme_id), 'spatial',
                   round(count(DISTINCT d.fid)::DOUBLE / any_value(n.n), 3)
            FROM d JOIN _gz gz ON ST_Intersects(d.g, gz.geometry), n
            GROUP BY gz.uri""", [rid])
    # every other resource with a bbox: one join for all of them. The boxes are filtered first: a filter
    # beside the join (NOT IN) made DuckDB give up its spatial join (88 s instead of 3 s for 500 boxes)
    _boxes_without_data(con, data)
    con.execute("""
        INSERT INTO lk.meta.tags
        SELECT b.id, gz.uri, any_value(gz.label), any_value(gz.scheme_id), 'spatial',
               -- a tile inside the box overlaps it by its whole area: the intersection is only computed on the box's edge
               round(sum(CASE WHEN gz.x0 >= b.x0 AND gz.x1 <= b.x1 AND gz.y0 >= b.y0 AND gz.y1 <= b.y1 THEN gz.area
                              ELSE ST_Area(ST_Intersection(b.g, gz.geometry)) END) / any_value(ST_Area(b.g)), 3) AS conf
        FROM _bb b JOIN _gz gz ON ST_Intersects(b.g, gz.geometry)
        WHERE b.area > 0
        GROUP BY b.id, gz.uri HAVING conf >= 0.05""")
    near = coastal_tags(con, data)
    total = lake.rows(con, "SELECT count(*) FROM lk.meta.tags WHERE source = 'spatial'")[0][0]
    return total + near


def coastal_tags(con: duckdb.DuckDBPyConnection, data: dict[str, tuple[str, str]] | None = None) -> int:
    """For each resource and gazetteer whose areas its footprint does not meet, tag those within the tolerance.

    Uses the data's geometries for lake tables, else the bbox. Returns the number of tags added.
    """
    con.execute("DELETE FROM lk.meta.tags WHERE source = 'spatial_near'")
    if data is None:
        _gazetteer_tiles(con)
        data = _data_footprints(con)
    d = COASTAL_TOLERANCE_KM / KM_PER_DEGREE
    # resource × gazetteer pairs already tagged by an overlap: left alone. Lake tables: any spatial tag means an
    # overlap (no threshold there). A bbox can overlap areas yet stay under the 5% threshold: tested below.
    con.execute("""CREATE OR REPLACE TEMP TABLE _tagged AS
        SELECT DISTINCT resource_id AS id, scheme FROM lk.meta.tags WHERE source = 'spatial'""")
    tagged = set(lake.rows(con, "SELECT id, scheme FROM _tagged"))
    for rid, (qt, geom) in data.items():
        for scheme in GAZETTEERS:  # only tables that meet no area of this gazetteer (rare): the distance test is costly
            if (rid, scheme) in tagged:
                continue
            con.execute(f"""
                INSERT INTO lk.meta.tags
                SELECT DISTINCT ?, gz.uri, gz.label, gz.scheme_id, 'spatial_near', 0.0
                FROM (SELECT {geom} AS g FROM {qt}) d JOIN _gz gz
                  ON ST_Intersects(ST_Expand(d.g, {d}), gz.geometry) AND ST_DWithin(d.g, gz.geometry, {d})
                WHERE gz.scheme_id = ?""", [rid, scheme])
    _boxes_without_data(con, data)
    # bboxes that meet no area of a gazetteer, then the areas within the tolerance (the bbox grown by it
    # narrows the candidates through the spatial index)
    con.execute(f"""
        INSERT INTO lk.meta.tags
        WITH meets AS (SELECT DISTINCT b.id, gz.scheme_id AS scheme FROM _bb b JOIN _gz gz ON ST_Intersects(b.g, gz.geometry)),
             cand AS (SELECT b.id, b.g, s.scheme FROM _bb b, (SELECT unnest(?::VARCHAR[]) AS scheme) s
                      WHERE NOT EXISTS (SELECT 1 FROM _tagged t WHERE t.id = b.id AND t.scheme = s.scheme)
                        AND NOT EXISTS (SELECT 1 FROM meets m WHERE m.id = b.id AND m.scheme = s.scheme))
        SELECT DISTINCT c.id, gz.uri, gz.label, gz.scheme_id, 'spatial_near', 0.0
        FROM cand c JOIN _gz gz ON ST_Intersects(ST_Expand(c.g, {d}), gz.geometry)
        WHERE gz.scheme_id = c.scheme AND ST_DWithin(c.g, gz.geometry, {d})""", [list(GAZETTEERS)])
    return lake.rows(con, "SELECT count(*) FROM lk.meta.tags WHERE source = 'spatial_near'")[0][0]


def shared_citations(con: duckdb.DuckDBPyConnection) -> int:
    """Link resources that cite the same work (a DOI other than a cruise, whose link is the ship tag):
    a software and the datasets annotated with it cite the same method report."""
    con.execute("DELETE FROM lk.meta.relations WHERE rel = 'sharesCitation'")
    con.execute("""
        INSERT INTO lk.meta.relations
        SELECT DISTINCT a.src, 'sharesCitation', b.src FROM lk.meta.relations a JOIN lk.meta.relations b
          ON a.dst = b.dst AND a.src <> b.src
        WHERE a.rel = 'crossReference' AND b.rel = 'crossReference' AND a.dst LIKE '10.%'
          AND NOT regexp_matches(a.dst, '^10\\.(17600|18142)/')
          AND b.src IN (SELECT id FROM lk.meta.resources) AND a.src IN (SELECT id FROM lk.meta.resources)""")
    return lake.rows(con, "SELECT count(*) FROM lk.meta.relations WHERE rel = 'sharesCitation'")[0][0]


def data_tags(con: duckdb.DuckDBPyConnection) -> int:
    """Tag resources with the concepts found in their vocabulary-coded columns."""
    con.execute("DELETE FROM lk.meta.tags WHERE source = 'inferred_from_data'")
    for rid, lake_table, col, scheme in lake.rows(
            con, "SELECT r.id, coalesce(c.lake_table, r.lake_table), c.name, c.concept_scheme FROM lk.meta.columns c "
                 "JOIN lk.meta.resources r ON r.id = c.resource_id WHERE c.concept_scheme IS NOT NULL"):
        ns, tbl = lake_table.split(".", 1)
        q = lake.quote_ident(col)
        con.execute(f"""
            INSERT INTO lk.meta.tags
            WITH v AS (SELECT lower(trim({q})) AS v, count(*) AS n FROM lk.{lake.quote_ident(ns)}.{lake.quote_ident(tbl)} GROUP BY 1)
            SELECT DISTINCT ?, c.uri, coalesce(c.pref_label->>'$.en', c.pref_label->>'$.fr', json_extract_string(c.pref_label, '$.*')[1]), c.scheme_id, 'inferred_from_data',
                   round(v.n::DOUBLE / (SELECT sum(n) FROM v), 3)
            FROM v JOIN lk.vocab.concepts c ON c.scheme_id = ?
             AND (lower(c.notation) = v.v OR list_contains(list_transform(json_extract_string(c.pref_label, '$.*'), lambda x: lower(x)), v.v))
        """, [rid, scheme])
    # several columns may carry the same concepts (labels in two languages): keep one tag, the best
    con.execute("""
        CREATE OR REPLACE TEMP TABLE best AS
        SELECT resource_id, concept_uri, any_value(label) AS label, any_value(scheme) AS scheme,
               'inferred_from_data' AS source, max(confidence) AS confidence
        FROM lk.meta.tags WHERE source = 'inferred_from_data' GROUP BY resource_id, concept_uri""")
    con.execute("DELETE FROM lk.meta.tags WHERE source = 'inferred_from_data'")
    con.execute("INSERT INTO lk.meta.tags SELECT * FROM best")
    return lake.rows(con, "SELECT count(*) FROM lk.meta.tags WHERE source = 'inferred_from_data'")[0][0]


def close_matches(con: duckdb.DuckDBPyConnection, a: str = "msfd-subregions", b: str = "iho-sea-areas",
                  threshold: float = 0.2) -> int:
    """skos:closeMatch between two gazetteers, from spatial overlap (share of the area of ``a``)."""
    con.execute("DELETE FROM lk.vocab.concept_relations WHERE rel = 'closeMatch' AND uri IN "
                "(SELECT uri FROM lk.vocab.concepts WHERE scheme_id = ?)", [a])
    con.execute("""
        INSERT INTO lk.vocab.concept_relations
        SELECT ga.uri, 'closeMatch', gb.uri
        FROM lk.vocab.concept_geometries ga JOIN lk.vocab.concepts ca ON ca.uri = ga.uri AND ca.scheme_id = ?
        JOIN lk.vocab.concept_geometries gb ON ST_Intersects(ga.geometry, gb.geometry)
        JOIN lk.vocab.concepts cb ON cb.uri = gb.uri AND cb.scheme_id = ?
        WHERE ST_Area(ST_Intersection(ST_MakeValid(ga.geometry), ST_MakeValid(gb.geometry))) / ST_Area(ga.geometry) >= ?""",
                [a, b, threshold])
    return lake.rows(con, "SELECT count(*) FROM lk.vocab.concept_relations WHERE rel = 'closeMatch'")[0][0]


def catalogue_closure(con: duckdb.DuckDBPyConnection) -> int:
    """Inherited membership (series members inherit their series' catalogues) + closure."""
    con.execute("DELETE FROM lk.meta.membership WHERE source = 'inherited'")
    con.execute("""
        INSERT INTO lk.meta.membership
        SELECT DISTINCT m.catalogue_id, r.src, 'inherited'
        FROM lk.meta.relations r JOIN lk.meta.membership m ON m.resource_id = r.dst
        WHERE r.rel = 'isPartOf'
          AND NOT EXISTS (SELECT 1 FROM lk.meta.membership x WHERE x.catalogue_id = m.catalogue_id AND x.resource_id = r.src)""")
    con.execute("""
        CREATE OR REPLACE TABLE lk.meta.catalogue_closure AS
        WITH RECURSIVE e AS (SELECT id, unnest(parent_ids) AS parent FROM lk.meta.catalogues WHERE len(parent_ids) > 0),
        clo(catalogue_id, ancestor_id, depth) AS (
            SELECT id, id, 0 FROM lk.meta.catalogues
            UNION SELECT c.catalogue_id, e.parent, c.depth + 1 FROM clo c JOIN e ON e.id = c.ancestor_id WHERE c.depth < 10)
        SELECT catalogue_id, ancestor_id, min(depth) AS depth FROM clo GROUP BY ALL""")
    return lake.rows(con, "SELECT count(*) FROM lk.meta.membership")[0][0]


def run(con: duckdb.DuckDBPyConnection, log=print) -> None:
    log(f"  concept closure: {vocab.build_closure(con)} rows")
    if lake.rows(con, "SELECT 1 FROM lk.vocab.concepts WHERE scheme_id = 'msfd-subregions' LIMIT 1"):
        log(f"  closeMatch msfd ↔ iho: {close_matches(con)}")
    if not lake.rows(con, "SELECT 1 FROM duckdb_tables() WHERE database_name = 'lk' AND schema_name = 'vocab' "
                          "AND table_name = 'concept_tiles'"):
        log(f"  gazetteer tiles: {vocab.build_tiles(con, GAZETTEERS)}")
    log(f"  spatial tags: {spatial_tags(con)}")
    log(f"  shared citations: {shared_citations(con)}")
    log(f"  data tags: {data_tags(con)}")
    log(f"  memberships (incl. inherited): {catalogue_closure(con)}")
    log(f"  value index: {search.value_index(con)} values")
