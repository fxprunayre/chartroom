"""Authoring DuckLake: connection and schemas (PLAN.md §5)."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

import duckdb

from .config import SETTINGS, Settings

LAKE = "lk"  # alias of the attached lake in every connection

DDL = """
CREATE SCHEMA IF NOT EXISTS lk.meta;
CREATE SCHEMA IF NOT EXISTS lk.vocab;

CREATE TABLE IF NOT EXISTS lk.meta.resources (
  id VARCHAR, uri VARCHAR, type VARCHAR, subtype VARCHAR,
  title JSON, description JSON, keywords VARCHAR[],
  license VARCHAR, access_rights VARCHAR, publisher VARCHAR, contacts JSON,
  xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE, crs VARCHAR,
  temporal_start TIMESTAMP, temporal_end TIMESTAMP, modified TIMESTAMP,
  namespace VARCHAR, lake_table VARCHAR, lineage JSON, profile JSON
);
CREATE TABLE IF NOT EXISTS lk.meta.relations (src VARCHAR, rel VARCHAR, dst VARCHAR);
CREATE TABLE IF NOT EXISTS lk.meta.distributions (
  resource_id VARCHAR, kind VARCHAR, protocol VARCHAR, href VARCHAR, name VARCHAR,
  description VARCHAR, function VARCHAR, layer VARCHAR, selected BOOLEAN
);
CREATE TABLE IF NOT EXISTS lk.meta.columns (
  resource_id VARCHAR, name VARCHAR, type VARCHAR, description VARCHAR,
  concept_scheme VARCHAR, stats JSON, lake_table VARCHAR
);
-- the lake tables of a resource (one STAC collection each), meta.resources.lake_table being the main one
CREATE TABLE IF NOT EXISTS lk.meta.tables (resource_id VARCHAR, lake_table VARCHAR, title VARCHAR, files INTEGER);
CREATE TABLE IF NOT EXISTS lk.meta.tags (
  resource_id VARCHAR, concept_uri VARCHAR, label VARCHAR, scheme VARCHAR,
  source VARCHAR, confidence DOUBLE
);
CREATE TABLE IF NOT EXISTS lk.meta.sources (
  resource_id VARCHAR, snapshot_id BIGINT, sha256 VARCHAR, media_type VARCHAR,
  original_href VARCHAR, via_url VARCHAR, converter VARCHAR, converter_version VARCHAR,
  params JSON, report JSON, fetched_at TIMESTAMP, size BIGINT, original_name VARCHAR
);
CREATE TABLE IF NOT EXISTS lk.meta.source_records (
  resource_id VARCHAR, source_catalog VARCHAR, source_uuid VARCHAR, standard VARCHAR,
  xml VARCHAR, index_doc JSON, source_change_date TIMESTAMP, sha256 VARCHAR,
  fetched_at TIMESTAMP, mapper_version VARCHAR
);
CREATE TABLE IF NOT EXISTS lk.meta.catalogues (
  id VARCHAR, parent_ids VARCHAR[], primary_parent VARCHAR, kind VARCHAR,
  title JSON, description JSON, branding JSON, rule VARCHAR,
  source_catalog VARCHAR, source_filter VARCHAR, generated_by VARCHAR, concept_uris VARCHAR[]
);
CREATE TABLE IF NOT EXISTS lk.meta.membership (catalogue_id VARCHAR, resource_id VARCHAR, source VARCHAR);
-- namespaces = owning groups (D18), with the labels the source catalogue gives them
CREATE TABLE IF NOT EXISTS lk.meta.namespaces (
  id VARCHAR, title JSON, description JSON, website VARCHAR, source_catalog VARCHAR, source_id VARCHAR
);
-- rasters live beside the lake as COGs (DuckLake holds no rasters), one row per COG
CREATE TABLE IF NOT EXISTS lk.meta.rasters (
  resource_id VARCHAR, namespace VARCHAR, collection VARCHAR, href VARCHAR, media_type VARCHAR,
  sha256 VARCHAR, size BIGINT, crs VARCHAR, width INTEGER, height INTEGER, resolution DOUBLE,
  transform JSON, bbox_native JSON, bbox JSON, bands JSON, item_id VARCHAR, datetime TIMESTAMP
);
-- point clouds live beside the lake as COPC files (DuckLake holds no point clouds), one row per COPC
CREATE TABLE IF NOT EXISTS lk.meta.pointclouds (
  resource_id VARCHAR, namespace VARCHAR, collection VARCHAR, href VARCHAR, media_type VARCHAR,
  sha256 VARCHAR, size BIGINT, crs VARCHAR, count BIGINT, density DOUBLE, z JSON,
  bbox_native JSON, bbox JSON, schemas JSON, las VARCHAR, point_format INTEGER, scale JSON, files INTEGER
);
-- columns added after the first lakes were made
ALTER TABLE lk.meta.columns ADD COLUMN IF NOT EXISTS lake_table VARCHAR;
ALTER TABLE lk.meta.sources ADD COLUMN IF NOT EXISTS size BIGINT;
ALTER TABLE lk.meta.sources ADD COLUMN IF NOT EXISTS original_name VARCHAR;
ALTER TABLE lk.meta.rasters ADD COLUMN IF NOT EXISTS item_id VARCHAR;
ALTER TABLE lk.meta.rasters ADD COLUMN IF NOT EXISTS datetime TIMESTAMP;

CREATE TABLE IF NOT EXISTS lk.vocab.schemes (
  id VARCHAR, uri VARCHAR, title JSON, source_href VARCHAR, version VARCHAR
);
CREATE TABLE IF NOT EXISTS lk.vocab.concepts (
  scheme_id VARCHAR, uri VARCHAR, notation VARCHAR, pref_label JSON, alt_labels VARCHAR[],
  definition JSON, broader VARCHAR[], valid_from DATE, valid_to DATE,
  xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE
);
CREATE TABLE IF NOT EXISTS lk.vocab.concept_relations (uri VARCHAR, rel VARCHAR, target VARCHAR);
CREATE TABLE IF NOT EXISTS lk.vocab.concept_geometries (uri VARCHAR, geometry GEOMETRY);
"""


def connect(settings: Settings = SETTINGS, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    settings.ensure()
    con = duckdb.connect()
    for ext in ("ducklake", "spatial"):
        con.install_extension(ext)
        con.load_extension(ext)
    # The catalog stores the absolute folder it was created in; the workspace's own public/stac/ wins,
    # so a workspace copied elsewhere (a build server) still opens. File paths are stored relative to it.
    opts = f"DATA_PATH '{settings.stac}/', OVERRIDE_DATA_PATH true"
    if read_only:
        opts += ", READ_ONLY"
    con.execute(f"ATTACH 'ducklake:{settings.catalog_file}' AS {LAKE} ({opts})")
    return con


def init(con: duckdb.DuckDBPyConnection) -> None:
    for stmt in filter(None, (s.strip() for s in DDL.split(";"))):
        con.execute(stmt)


def rows(con: duckdb.DuckDBPyConnection, sql: str, params: Iterable[Any] | None = None) -> list[tuple]:
    """Run a query and fetch all rows (DuckDB 2.0 needs results to be consumed)."""
    return con.execute(sql, list(params) if params is not None else None).fetchall()


def dicts(con: duckdb.DuckDBPyConnection, sql: str, params: Iterable[Any] | None = None) -> list[dict]:
    cur = con.execute(sql, list(params) if params is not None else None)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


@contextmanager
def transaction(con: duckdb.DuckDBPyConnection) -> Iterator[None]:
    con.execute("BEGIN TRANSACTION")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def resource_tables(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str, str | None]]:
    """(resource_id, lake_table, table title) for every lake table; resources with one table may
    have no meta.tables row (lakes made before it), their meta.resources.lake_table counts."""
    return rows(con, """
        SELECT resource_id, lake_table, title FROM lk.meta.tables
        UNION ALL
        SELECT id, lake_table, NULL FROM lk.meta.resources
        WHERE lake_table IS NOT NULL AND lake_table NOT IN (SELECT lake_table FROM lk.meta.tables)
        ORDER BY 2""")


REL_LABELS = {"isPartOf": "Part of", "hasPart": "Has part", "crossReference": "Cross-reference",
              "sharesCitation": "Cites the same work as"}


def by_resource(con: duckdb.DuckDBPyConnection, sql: str, params=None, key: str = "resource_id") -> dict[str, list[dict]]:
    """Run one query for every resource and group its rows by resource, in the query's order.
    The release builds each resource's pages from these: one query per table instead of one per resource
    (each lake query costs ~10 ms, whatever its size)."""
    out: dict[str, list[dict]] = {}
    for row in dicts(con, sql, params):
        out.setdefault(row[key], []).append(row)
    return out


def related_all(con: duckdb.DuckDBPyConnection) -> dict[str, list[dict]]:
    """resource id → its relations, both ways: {rel, label, target, known (imported resource), title}."""
    titles = dict(rows(con, "SELECT id, coalesce(title->>'$.en', title->>'$.fr', title->>'$.und') FROM lk.meta.resources"))
    out: dict[str, list[dict]] = {}
    # a relation is listed under its source, and an isPartOf also under its target (the series lists its members)
    for rid, rel, dst in rows(con, """
            SELECT rid, rel, dst FROM (
              SELECT src AS rid, rel, dst, rel AS k1, dst AS k2 FROM lk.meta.relations
              UNION ALL
              SELECT dst, 'hasPart', src, rel, dst FROM lk.meta.relations WHERE rel = 'isPartOf' AND src <> dst)
            ORDER BY rid, k1, k2, dst"""):
        out.setdefault(rid, []).append({"rel": rel, "label": REL_LABELS.get(rel, rel), "target": dst, "known": dst in titles,
                                        "title": titles.get(dst), "doi": dst.startswith("10.")})
    return out


def related(con: duckdb.DuckDBPyConnection, rid: str) -> list[dict]:
    """Relations of one resource (see related_all)."""
    return related_all(con).get(rid, [])


def namespaces(con: duckdb.DuckDBPyConnection) -> dict[str, dict]:
    """namespace → {title, description, website}; title: English label, else French, else the group code."""
    out = {ns: {"title": en or fr, "description": d, "website": w} for ns, en, fr, d, w in rows(
        con, "SELECT id, title->>'$.en', title->>'$.fr', description->>'$.und', website FROM lk.meta.namespaces")}
    for (ns,) in rows(con, "SELECT DISTINCT namespace FROM lk.meta.resources"):
        g = out.setdefault(ns, {})
        g["title"] = g.get("title") or ns.replace("_", " ").upper()
    return out


def insert(con: duckdb.DuckDBPyConnection, table: str, records: list[dict]) -> None:
    """Insert dicts into a lake table; dict/list values destined for JSON columns are serialized."""
    if not records:
        return
    cols = list(records[0].keys())
    json_cols = {
        r[0]
        for r in rows(
            con,
            "SELECT column_name FROM duckdb_columns() WHERE database_name = ? AND schema_name = ? "
            "AND table_name = ? AND data_type = 'JSON'",
            [LAKE, *table.split(".")],
        )
    }
    values = [
        [json.dumps(r.get(c), ensure_ascii=False) if c in json_cols and r.get(c) is not None else r.get(c) for c in cols]
        for r in records
    ]
    placeholders = ", ".join("?" for _ in cols)
    con.executemany(f"INSERT INTO {LAKE}.{table} ({', '.join(cols)}) VALUES ({placeholders})", values)


def current_snapshot(con: duckdb.DuckDBPyConnection) -> int:
    return rows(con, f"SELECT max(snapshot_id) FROM ducklake_snapshots('{LAKE}')")[0][0]


def path_id(rid: str) -> str:
    """A resource id as a file name and URL segment: letters, digits, '.', '_' and '-' kept, any other
    character written ~XX (hex of its UTF-8 bytes). A UUID is unchanged; 'ifremer.fr/98803' becomes
    'ifremer.fr~2F98803' (a slash would make a folder, and '%2F' is decoded by web servers)."""
    return re.sub(r"[^A-Za-z0-9._-]", lambda m: "".join(f"~{b:02X}" for b in m.group().encode()), rid)


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
