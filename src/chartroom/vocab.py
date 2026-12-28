"""Vocabularies as data (D6): loaders and the concept closure."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import duckdb
import terrio
import yaml

from . import lake
from .config import SETTINGS
from .http import get_json

FLEET_FILE = Path(__file__).resolve().parents[2] / "vocabularies" / "fleet.yaml"
IHO_URI = "http://marineregions.org/mrgid/{mrgid}"
IHO_SOURCE = "https://geo.vliz.be/geoserver/MarineRegions/wfs?service=WFS&version=1.0.0&request=GetFeature&typeName=MarineRegions:iho&outputFormat=SHAPE-ZIP"


def concept_uri(scheme: str, cid: str) -> str:
    return f"{SETTINGS.id_base}vocab/{scheme}/{cid}"


def norm_label(s: str) -> str:
    """Normalize a label for matching: no accents, case, articles or punctuation."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"^(l'|le |la |les |the |r/v |n/o )", "", s.strip())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _replace_scheme(con: duckdb.DuckDBPyConnection, scheme_id: str) -> None:
    con.execute("DELETE FROM lk.vocab.concept_geometries WHERE uri IN (SELECT uri FROM lk.vocab.concepts WHERE scheme_id = ?)", [scheme_id])
    con.execute("DELETE FROM lk.vocab.concept_relations WHERE uri IN (SELECT uri FROM lk.vocab.concepts WHERE scheme_id = ?)", [scheme_id])
    con.execute("DELETE FROM lk.vocab.concepts WHERE scheme_id = ?", [scheme_id])
    con.execute("DELETE FROM lk.vocab.schemes WHERE id = ?", [scheme_id])
    con.execute("DROP TABLE IF EXISTS lk.vocab.concept_tiles")  # stale: rebuilt by the next derive


def build_tiles(con: duckdb.DuckDBPyConnection, schemes: tuple[str, ...], steps=(10.0, 1.0)) -> int:
    """vocab.concept_tiles(uri, scheme_id, geometry): gazetteer areas cut on a grid.

    Testing a point against a whole sea area (thousands of vertices) is slow; against its
    1° tiles it is fast (SNO MEMO, 59k points: 244 s → 0.1 s). Cutting in two passes (10°,
    then 1° inside each 10° piece) keeps the cutting itself short (290 s → 18 s for IHO).
    """
    schemes_sql = ", ".join(f"'{x}'" for x in schemes)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _tiles AS
        SELECT cg.uri, c.scheme_id, ST_MakeValid(cg.geometry) AS geometry
        FROM lk.vocab.concept_geometries cg JOIN lk.vocab.concepts c USING (uri) WHERE c.scheme_id IN ({schemes_sql})""")
    for step in steps:
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _tiles AS
            WITH cells AS (
                SELECT t.uri, t.scheme_id, t.geometry,
                       ST_MakeEnvelope(x * {step}, y * {step}, (x + 1) * {step}, (y + 1) * {step}) AS cell
                FROM _tiles t,
                     range(floor(ST_XMin(t.geometry) / {step})::INT, ceil(ST_XMax(t.geometry) / {step})::INT) r1(x),
                     range(floor(ST_YMin(t.geometry) / {step})::INT, ceil(ST_YMax(t.geometry) / {step})::INT) r2(y))
            SELECT uri, scheme_id, ST_Intersection(geometry, cell) AS geometry FROM cells
            WHERE ST_Intersects(geometry, cell)""")
    con.execute("CREATE OR REPLACE TABLE lk.vocab.concept_tiles AS SELECT * FROM _tiles WHERE NOT ST_IsEmpty(geometry)")
    con.execute("DROP TABLE _tiles")
    return lake.rows(con, "SELECT count(*) FROM lk.vocab.concept_tiles")[0][0]


# ── French Oceanographic Fleet ────────────────────────────────────────────────

def load_fleet(con: duckdb.DuckDBPyConnection) -> int:
    src = yaml.safe_load(FLEET_FILE.read_text())
    sch = src["scheme"]
    concepts = []
    for cat in src["categories"]:
        cat_uri = concept_uri("fleet", cat["id"])
        concepts.append({"scheme_id": "fleet", "uri": cat_uri, "notation": cat["id"], "pref_label": cat["label"],
                         "alt_labels": [], "broader": []})
        for m in cat["members"]:
            concepts.append({"scheme_id": "fleet", "uri": concept_uri("fleet", m["id"]), "notation": m["id"],
                             "pref_label": {"fr": m["label"], "en": m["label"]}, "alt_labels": m.get("alt", []),
                             "broader": [cat_uri]})
    with lake.transaction(con):
        _replace_scheme(con, "fleet")
        lake.insert(con, "vocab.schemes", [{"id": "fleet", "uri": concept_uri("fleet", ""), "title": sch["title"],
                                            "source_href": sch["source_href"], "version": None}])
        lake.insert(con, "vocab.concepts", concepts)
    relink_cruises(con)
    return len(concepts)


def relink_cruises(con: duckdb.DuckDBPyConnection) -> int:
    """(Re)attach cruises to their ship from the DataCite title kept in alt_labels."""
    idx, n = platform_index(con), 0
    for uri, titles in lake.rows(con, "SELECT uri, alt_labels FROM lk.vocab.concepts WHERE scheme_id = 'cruises'"):
        m = _TITLE.match((titles or [""])[0])
        ship_uri = idx.get(norm_label(m["ship"])) if m else None
        if ship_uri:
            con.execute("UPDATE lk.vocab.concepts SET broader = [?] WHERE uri = ?", [ship_uri, uri])
            con.execute("DELETE FROM lk.vocab.concept_relations WHERE uri = ? AND rel = 'platform'", [uri])
            lake.insert(con, "vocab.concept_relations", [{"uri": uri, "rel": "platform", "target": ship_uri}])
            n += 1
    return n


def platform_index(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Normalized label → platform URI, for matching ship names."""
    idx: dict[str, str] = {}
    for uri, pref, alts in lake.rows(con, "SELECT uri, pref_label, alt_labels FROM lk.vocab.concepts "
                                          "WHERE scheme_id = 'fleet' AND len(broader) > 0"):
        for label in [*json.loads(pref).values(), *(alts or [])]:
            idx[norm_label(label)] = uri
    return idx


# ── Cruises (French fleet cruise DOIs, resolved with DataCite) ────────────────

CRUISE_DOI = re.compile(r"10\.17600/[0-9]+")
_TITLE = re.compile(r"^(?P<cruise>.+?)\s+cruise\s*,\s*(?P<ship>.+?)\s+R/V\s*$", re.I)


def resolve_cruise(con: duckdb.DuckDBPyConnection, doi: str) -> str | None:
    """Make sure the cruise concept for a DOI exists; return its URI (None if unresolvable)."""
    uri = f"https://doi.org/{doi}"
    if lake.rows(con, "SELECT 1 FROM lk.vocab.concepts WHERE uri = ?", [uri]):
        return uri
    try:
        attrs = get_json(f"https://api.datacite.org/dois/{doi}", cache_key=f"datacite/{doi.replace('/', '_')}.json")["data"]["attributes"]
    except Exception:
        return None
    title = (attrs.get("titles") or [{}])[0].get("title", doi)
    m = _TITLE.match(title)
    cruise, ship = (m["cruise"], m["ship"]) if m else (title, None)
    ship_uri = platform_index(con).get(norm_label(ship)) if ship else None
    cited_by = [r["relatedIdentifier"] for r in attrs.get("relatedIdentifiers", []) if r.get("relationType") == "IsCitedBy"]
    if not lake.rows(con, "SELECT 1 FROM lk.vocab.schemes WHERE id = 'cruises'"):
        lake.insert(con, "vocab.schemes", [{"id": "cruises", "uri": concept_uri("cruises", ""),
                                            "title": {"fr": "Campagnes de la flotte océanographique française",
                                                      "en": "French Oceanographic Fleet cruises"},
                                            "source_href": "https://api.datacite.org/dois?prefix=10.17600", "version": None}])
    lake.insert(con, "vocab.concepts", [{"scheme_id": "cruises", "uri": uri, "notation": doi,
                                         "pref_label": {"en": cruise}, "alt_labels": [title],
                                         "definition": {"url": attrs.get("url")},
                                         "broader": [ship_uri] if ship_uri else []}])
    rels = [{"uri": uri, "rel": "platform", "target": ship_uri}] if ship_uri else []
    rels += [{"uri": uri, "rel": "isCitedBy", "target": f"https://doi.org/{c}"} for c in cited_by]
    lake.insert(con, "vocab.concept_relations", rels)
    return uri


# ── IHO Sea Areas (Marine Regions) ────────────────────────────────────────────

def load_iho(con: duckdb.DuckDBPyConnection, shp: Path | None = None, tolerance: float = 0.01) -> int:
    """Load IHO Sea Areas v3 as a gazetteer: concepts + simplified geometries.

    ``shp`` defaults to the cached download of the Marine Regions WFS (SHAPE-ZIP).
    """
    shp = shp or SETTINGS.cache / "iho" / "iho.shp"
    if not shp.exists():
        raise SystemExit(f"{shp} missing: download {IHO_SOURCE} and unzip it into {shp.parent}")
    layer = terrio.open_vector(str(shp)).layers[0]
    con.register("iho_src", layer.to_arrow())
    try:
        with lake.transaction(con):
            _replace_scheme(con, "iho-sea-areas")
            lake.insert(con, "vocab.schemes", [{"id": "iho-sea-areas", "uri": "http://marineregions.org/",
                                                "title": {"en": "IHO Sea Areas (v3), Marine Regions"},
                                                "source_href": IHO_SOURCE, "version": "3"}])
            con.execute("""
                INSERT INTO lk.vocab.concepts (scheme_id, uri, notation, pref_label, alt_labels, broader, xmin, ymin, xmax, ymax)
                SELECT 'iho-sea-areas', 'http://marineregions.org/mrgid/' || mrgid, id,
                       json_object('en', name), [], [], ST_XMin(geometry), ST_YMin(geometry), ST_XMax(geometry), ST_YMax(geometry)
                FROM iho_src""")
            con.execute(f"""
                INSERT INTO lk.vocab.concept_geometries
                SELECT 'http://marineregions.org/mrgid/' || mrgid, ST_SimplifyPreserveTopology(geometry, {tolerance})
                FROM iho_src""")
    finally:
        con.unregister("iho_src")
    return lake.rows(con, "SELECT count(*) FROM lk.vocab.concepts WHERE scheme_id = 'iho-sea-areas'")[0][0]


# ── A lake table as a vocabulary ("datasets serve as reference vocabularies") ──

def from_table(con: duckdb.DuckDBPyConnection, table: str, scheme: str, id_col: str,
               labels: dict[str, str], title: dict[str, str], resource_id: str | None = None,
               where: str | None = None) -> int:
    """Turn a lake data table into a concept scheme (concepts + geometries when present).

    ``labels`` maps a column to a language code, e.g. ``{"srm_fr": "fr", "srm_en": "en"}``.
    ``where`` keeps only some rows (e.g. real codes, not placeholders). One concept per
    identifier: duplicate identifiers keep their first row.
    """
    label_expr = "json_object(" + ", ".join(f"'{lang}', {lake.quote_ident(col)}" for col, lang in labels.items()) + ")"
    has_geom = bool(lake.rows(con, "SELECT 1 FROM duckdb_columns() WHERE database_name = 'lk' AND schema_name = ? "
                                   "AND table_name = ? AND column_name = 'geometry'", table.split(".")))
    base = concept_uri(scheme, "")
    bbox = "ST_XMin(geometry), ST_YMin(geometry), ST_XMax(geometry), ST_YMax(geometry)" if has_geom else "NULL, NULL, NULL, NULL"
    with lake.transaction(con):
        _replace_scheme(con, scheme)
        lake.insert(con, "vocab.schemes", [{"id": scheme, "uri": base, "title": title,
                                            "source_href": f"lake:{table}" + (f"#{resource_id}" if resource_id else ""), "version": None}])
        idc = lake.quote_ident(id_col)
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _vrows AS SELECT * FROM lk.{table}
                        WHERE {idc} IS NOT NULL {f'AND ({where})' if where else ''}
                        QUALIFY row_number() OVER (PARTITION BY {idc}) = 1""")
        con.execute(f"""
            INSERT INTO lk.vocab.concepts (scheme_id, uri, notation, pref_label, alt_labels, broader, xmin, ymin, xmax, ymax)
            SELECT ?, ? || {idc}::VARCHAR, {idc}::VARCHAR, {label_expr}, [], [], {bbox}
            FROM _vrows""", [scheme, base])
        if has_geom:
            con.execute(f"INSERT INTO lk.vocab.concept_geometries SELECT ? || {idc}::VARCHAR, "
                        f"ST_SimplifyPreserveTopology(geometry, 0.005) FROM _vrows", [base])
        con.execute("DROP TABLE _vrows")
    return lake.rows(con, "SELECT count(*) FROM lk.vocab.concepts WHERE scheme_id = ?", [scheme])[0][0]


# ── Closure ───────────────────────────────────────────────────────────────────

def build_closure(con: duckdb.DuckDBPyConnection) -> int:
    """vocab.concept_closure(uri, ancestor, depth): broader links, transitively (depth 0 = self)."""
    con.execute("""
        CREATE OR REPLACE TABLE lk.vocab.concept_closure AS
        WITH RECURSIVE edges AS (
            SELECT uri, unnest(broader) AS parent FROM lk.vocab.concepts WHERE len(broader) > 0
        ), clo(uri, ancestor, depth) AS (
            SELECT uri, uri, 0 FROM lk.vocab.concepts
            UNION
            SELECT c.uri, e.parent, c.depth + 1 FROM clo c JOIN edges e ON e.uri = c.ancestor WHERE c.depth < 10
        )
        SELECT uri, ancestor, min(depth) AS depth FROM clo GROUP BY ALL""")
    return lake.rows(con, "SELECT count(*) FROM lk.vocab.concept_closure")[0][0]
