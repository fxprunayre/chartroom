"""Ingestion: data source → staging → report → lake table (PLAN.md §6.1).

Readers are pluggable behind Arrow (D20): terrio by default. The WFS protocol (paging) is
handled here, and the GML pages are read by terrio. DuckDB writes the lake table.
"""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import httpx
import terrio

from . import lake, pointcloud, raster, textfix
from .config import SETTINGS
from .http import download, get_bytes, sha256_file
from .links import Link

CONVERTER = f"terrio {getattr(terrio, '__version__', '?')} + duckdb {duckdb.__version__}"
WFS_PAGE = 5000


def slug(text: str, maxlen: int = 48) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    if len(s) > maxlen:
        cut = s[:maxlen]
        s = cut[:cut.rfind("_")] if "_" in cut[maxlen // 2:] else cut
    return s.rstrip("_") or "dataset"


# ── Fetch ─────────────────────────────────────────────────────────────────────

def _wfs_url(base: str, **params: str) -> str:
    sep = "&" if "?" in base and not base.endswith("?") else ("" if base.endswith("?") else "?")
    return base + sep + urllib.parse.urlencode(params)


def _wfs_hits(base: str, layer: str) -> int | None:
    """Feature count: WFS 2.0 (typeNames), else 1.1 (typename; MapServer and QGIS Server reject 2.0 here)."""
    for version, key in (("2.0.0", "typeNames"), ("1.1.0", "typename")):
        try:
            xml = get_bytes(_wfs_url(base, service="WFS", version=version, request="GetFeature",
                                     **{key: layer}, resultType="hits")).decode("utf-8", "replace")
        except httpx.HTTPStatusError:  # 400 from servers that do not speak this version
            continue
        m = re.search(r'number(?:Matched|OfFeatures)="(\d+)"', xml)
        if m:
            return int(m.group(1))
    return None


def _features_in(page: Path) -> int:
    return page.read_bytes().count(b"<gml:featureMember")


# Single-file output formats, best first. Shapefile zips are left out on purpose: field names
# cut to 10 characters and unreliable text encodings make paged GML the better fallback.
SINGLE_FILE_FORMATS = {"GPKG": ".gpkg", "GEOPACKAGE": ".gpkg", "FGB": ".fgb", "FLATGEOBUF": ".fgb"}


def _wfs_capabilities(base: str) -> str | None:
    try:
        return get_bytes(_wfs_url(base, service="WFS", version="1.1.0", request="GetCapabilities")).decode("utf-8", "replace")
    except httpx.HTTPError:
        return None


def _wfs_layers(xml: str | None) -> set[str] | None:
    """Feature type names the capabilities list (prefix kept and dropped), or None if unknown."""
    if not xml:
        return None
    names = re.findall(r"<(?:\w+:)?FeatureType\b.*?<(?:\w+:)?Name>\s*([^<\s]+)\s*</", xml, re.S)
    return {n for name in names for n in (name, name.split(":")[-1])} or None


def _wfs_formats(base: str, xml: str | None = None) -> list[str]:
    """outputFormat values a WFS offers for GetFeature (from its 1.1.0 capabilities)."""
    xml = xml if xml is not None else _wfs_capabilities(base)
    if not xml:
        return []
    i = xml.find('name="GetFeature"')
    j = xml.find('name="outputFormat"', i if i >= 0 else 0)
    if j < 0:
        return []
    block = xml[j:xml.find("</ows:Parameter>", j)]
    return re.findall(r"<ows:Value>([^<]+)</ows:Value>", block)


def _count_features(path: Path) -> int | None:
    try:
        return terrio.open_vector(str(path)).layers[0].to_arrow().num_rows
    except Exception:  # noqa: BLE001 - an unreadable file counts as a failed single-file fetch
        return None


def fetch_wfs(link: Link, workdir: Path) -> tuple[list[Path], dict]:
    """Fetch each layer named in the link ("A,B" = several layers), one folder per layer.

    A single file (GeoPackage, then FlatGeobuf) is preferred when the service offers one and
    it holds every feature (checked against the feature count: servers may cap a response).
    Otherwise GML pages: WFS 1.0.0, whose EPSG:4326 is always lon/lat, whereas 1.1.0/2.0
    servers return lat/lon for it (seen on the Sextant MapServer). Paging uses startIndex.
    Without a feature count, paging goes on until a short page; a server that ignores
    startIndex (the same page again) stops the paging, and the shortfall is reported.
    """
    base = link.href
    files: list[Path] = []
    layers: dict[str, dict] = {}
    caps = _wfs_capabilities(base)
    offered = {f.upper(): f for f in _wfs_formats(base, caps or "")}
    served = _wfs_layers(caps)
    single = next(((offered[k], ext) for k, ext in SINGLE_FILE_FORMATS.items() if k in offered), None)
    missing = []
    for layer in [x.strip() for x in link.name.split(",") if x.strip()]:
        if served is not None and layer not in served:  # listed by the record, gone from the service (DCE 2011-2013)
            missing.append(layer)
            continue
        folder = workdir / slug(layer, 60)
        total = _wfs_hits(base, layer)
        info: dict = {"hits": total, "folder": folder.name}
        if single:
            fmt, ext = single
            url = _wfs_url(base, service="WFS", version="1.0.0", request="GetFeature", typeName=layer,
                           srsName="EPSG:4326", outputFormat=fmt)
            try:
                dest = download(url, folder / f"{slug(layer, 60)}{ext}")
                n = _count_features(dest)
            except httpx.HTTPStatusError as e:  # the server offers the format but fails on this layer (Sextant dce 2011: 500)
                dest, n = folder / f"{slug(layer, 60)}{ext}", 0
                info["single_file_failed"] = f"{fmt}: HTTP {e.response.status_code}"
            if n and (total is None or n >= total):
                files.append(dest)
                layers[layer] = {**info, "format": fmt, "fetched": n}
                continue
            info.setdefault("single_file_rejected", f"{fmt}: {n} of {total} features")
            dest.unlink(missing_ok=True)
        start, got, last_sha, ignored = 0, 0, None, False
        while True:
            url = _wfs_url(base, service="WFS", version="1.0.0", request="GetFeature", typeName=layer,
                           srsName="EPSG:4326", maxFeatures=str(WFS_PAGE), startIndex=str(start))
            dest = download(url, folder / f"page_{start:07d}.gml")
            n, sha = _features_in(dest), sha256_file(dest)
            if sha == last_sha:
                ignored = True
                dest.unlink()
                break
            last_sha = sha
            if n == 0:
                dest.unlink()
                break
            files.append(dest)
            got += n
            start += WFS_PAGE
            if (total is not None and start >= total) or n < WFS_PAGE:
                break
        layers[layer] = {**info, "format": "GML2 pages", "page_size": WFS_PAGE, "fetched": got,
                         "startindex_ignored": ignored}
        if total is not None and got < total:
            layers[layer]["warning"] = f"fetched {got} of {total} features"
    if not layers:
        raise ValueError(f"none of the layers {link.name} is served by {base}")
    return files, {"endpoint": base, "typenames": list(layers), "srs": "EPSG:4326", "version": "1.0.0",
                   "layers": layers, **({"missing_layers": missing} if missing else {})}


MEDIA_TYPES = {".gpkg": "application/geopackage+sqlite3", ".fgb": "application/vnd.flatgeobuf",
               ".gml": "application/gml+xml", ".zip": "application/zip", ".geojson": "application/geo+json",
               ".csv": "text/csv", ".shp": "application/x-shapefile", ".tif": "image/tiff; application=geotiff",
               ".tiff": "image/tiff; application=geotiff", ".jp2": "image/jp2", ".asc": "text/plain",
               ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def _zip_files(files: list[Path], root: Path, dest: Path) -> Path:
    """Zip with fixed timestamps, so that the same content gives the same checksum."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            info = zipfile.ZipInfo(str(f.relative_to(root)), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, f.read_bytes())
    return dest


def fetch_download(link: Link, workdir: Path) -> tuple[list[Path], dict]:
    name = Path(urllib.parse.urlparse(link.href).path).name or "download"
    dest = download(link.href, workdir / name)
    return [dest], {"url": link.href}


# ── Read + stage ──────────────────────────────────────────────────────────────

def read_to_duckdb(con: duckdb.DuckDBPyConnection, files: list[Path], staging: str,
                   layer_names: dict[str, str] | None = None) -> dict:
    """Read files with terrio, reproject to EPSG:4326 and stage them as a DuckDB temp table.

    Files from several WFS layers (one folder per layer; ``layer_names`` maps a folder to its
    layer) are stacked by column name, with a ``source_layer`` column naming the layer of each
    row. The geometry column is always called ``geometry`` (GML and GeoPackage name it differently).
    """
    report: dict = {"reader": "terrio", "layers": [], "text_repairs": {}}
    multi = len({f.parent for f in files}) > 1
    parts = []
    for i, f in enumerate(files):
        ds = terrio.open_vector(str(f))
        lyr = ds.layers[0]  # one layer per file (layer choice happens upstream)
        name = (layer_names or {}).get(f.parent.name, lyr.name)
        report["layers"].append({"file": f"{f.parent.name}/{f.name}" if multi else f.name, "layer": name,
                                 "crs": str(lyr.crs), "geometry_type": str(lyr.geometry_type),
                                 "layers_in_file": ds.layer_names})
        con.register("_src", lyr.to_crs("EPSG:4326").to_arrow())
        cols = [(r[0], r[1]) for r in con.execute("DESCRIBE _src").fetchall()]
        drop = {c for c, _ in cols if c in ("gml_id", "fid")}
        geoms = [c for c, t in cols if t.startswith("GEOMETRY")]
        sel = ", ".join(
            f"{lake.quote_ident(c)} AS geometry" if geoms and c == geoms[0] else lake.quote_ident(c)
            for c, _ in cols if c not in drop and (c not in ("geometry",) or c == (geoms[0] if geoms else None)))
        if multi:
            sel += f", '{name.replace(chr(39), chr(39) * 2)}' AS source_layer"
        con.execute(f"CREATE OR REPLACE TEMP TABLE _part{i} AS SELECT {sel} FROM _src")
        con.unregister("_src")
        parts.append(f"_part{i}")
    con.execute(f"CREATE TEMP TABLE {staging} AS " + " UNION ALL BY NAME ".join(f"SELECT * FROM {p}" for p in parts))
    for p in parts:
        con.execute(f"DROP TABLE {p}")
    # repair text encoded twice
    for (col,) in con.execute(f"SELECT column_name FROM (DESCRIBE {staging}) WHERE column_type = 'VARCHAR'").fetchall():
        values = [r[0] for r in con.execute(f"SELECT DISTINCT {lake.quote_ident(col)} FROM {staging} WHERE {lake.quote_ident(col)} IS NOT NULL").fetchall()]
        bad = {v: textfix.fix(v) for v in values if textfix.looks_double_encoded(v)}
        bad = {k: v for k, v in bad.items() if v != k}
        if bad:
            con.executemany(f"UPDATE {staging} SET {lake.quote_ident(col)} = ? WHERE {lake.quote_ident(col)} = ?",
                            [[v, k] for k, v in bad.items()])
            report["text_repairs"][col] = len(bad)
    return report


def fix_axis_order(con: duckdb.DuckDBPyConnection, staging: str, expected: tuple | None) -> bool:
    """Flip x/y when the data bbox matches the metadata bbox only once swapped (lat/lon read as lon/lat)."""
    geom = [r[0] for r in con.execute(f"SELECT column_name FROM (DESCRIBE {staging}) WHERE column_type LIKE 'GEOMETRY%'").fetchall()]
    if not geom or not expected or None in expected:
        return False
    g = lake.quote_ident(geom[0])
    (x0, y0, x1, y1), = con.execute(f"SELECT min(ST_XMin({g})), min(ST_YMin({g})), max(ST_XMax({g})), max(ST_YMax({g})) FROM {staging}").fetchall()
    if x0 is None:
        return False

    def overlap(a, b):
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - ix * iy
        return ix * iy / ua if ua > 0 else 0
    straight, swapped = overlap((x0, y0, x1, y1), expected), overlap((y0, x0, y1, x1), expected)
    if swapped > 0.5 and swapped > 2 * straight:
        con.execute(f"UPDATE {staging} SET {g} = ST_FlipCoordinates({g})")
        return True
    return False


def profile(con: duckdb.DuckDBPyConnection, staging: str) -> list[dict]:
    cols = []
    for name, ctype in con.execute(f"SELECT column_name, column_type FROM (DESCRIBE {staging})").fetchall():
        q = lake.quote_ident(name)
        if ctype.startswith("GEOMETRY"):
            (types, xmin, ymin, xmax, ymax), = con.execute(
                f"SELECT list(DISTINCT ST_GeometryType({q})), min(ST_XMin({q})), min(ST_YMin({q})), "
                f"max(ST_XMax({q})), max(ST_YMax({q})) FROM {staging}").fetchall()
            stats = {"geometry_types": [str(t) for t in types], "bbox": [xmin, ymin, xmax, ymax]}
        else:
            (n, nulls, distinct, mn, mx), = con.execute(
                f"SELECT count(*), count(*) - count({q}), approx_count_distinct({q}), min({q})::VARCHAR, max({q})::VARCHAR "
                f"FROM {staging}").fetchall()
            top = con.execute(f"SELECT {q}::VARCHAR, count(*) c FROM {staging} WHERE {q} IS NOT NULL "
                              f"GROUP BY 1 ORDER BY c DESC LIMIT 5").fetchall() if distinct <= 1000 else []
            stats = {"rows": n, "nulls": nulls, "distinct": distinct, "min": mn, "max": mx,
                     "top": [[str(v)[:80], c] for v, c in top]}
        cols.append({"name": name, "type": "geometry" if ctype.startswith("GEOMETRY") else ctype, "stats": stats})
    return cols


def vocab_match(con: duckdb.DuckDBPyConnection, staging: str, columns: list[dict]) -> None:
    """Share of each text column's values found among a scheme's notations or labels.

    Short numeric notations ("26") are left out: they collide with every coded column
    (IHO area 26 vs a reference-system code 26). At least 3 distinct values must match, and half
    the distinct values or half the rows: the 11 fleet ships among 148 vessels in the SISMER
    cruises are 7% of the names but 64% of the cruises.
    """
    for c in columns:
        if c["type"] != "VARCHAR" or not c["stats"].get("distinct"):
            continue
        q = lake.quote_ident(c["name"])
        best = con.execute(f"""
            WITH v AS (SELECT lower(trim({q})) AS v, count(*) AS n FROM {staging} WHERE {q} IS NOT NULL GROUP BY 1),
            k AS (SELECT scheme_id, lower(notation) AS k FROM lk.vocab.concepts
                  WHERE notation IS NOT NULL AND NOT regexp_full_match(notation, '[0-9]{{1,4}}')
                  UNION SELECT scheme_id, lower(unnest(json_extract_string(pref_label, '$.*'))) FROM lk.vocab.concepts),
            m AS (SELECT DISTINCT scheme_id, v.v, v.n FROM v JOIN k ON k.k = v.v)
            SELECT scheme_id, greatest(count(*)::DOUBLE / (SELECT count(*) FROM v), sum(n)::DOUBLE / (SELECT sum(n) FROM v)) AS share
            FROM m GROUP BY scheme_id HAVING count(*) >= least(3, (SELECT count(*) FROM v))
            ORDER BY share DESC LIMIT 1""").fetchall()
        if best and best[0][1] >= 0.5:
            c["concept_scheme"], c["stats"]["scheme_match"] = best[0][0], round(best[0][1], 3)


# ── Lake write ────────────────────────────────────────────────────────────────

def write_table(con: duckdb.DuckDBPyConnection, staging: str, namespace: str, table: str) -> str:
    """Replace the lake table's content (one snapshot), Hilbert-ordered when it has geometry; the table
    is made again when its columns changed (a re-import stacking another layer adds ``source_layer``)."""
    con.execute(f"CREATE SCHEMA IF NOT EXISTS lk.{lake.quote_ident(namespace)}")
    full = f"lk.{lake.quote_ident(namespace)}.{lake.quote_ident(table)}"
    geom = [r[0] for r in con.execute(f"SELECT column_name FROM (DESCRIBE {staging}) WHERE column_type LIKE 'GEOMETRY%'").fetchall()]
    order = f" ORDER BY ST_Hilbert({lake.quote_ident(geom[0])}::GEOMETRY, {{min_x: -180, min_y: -90, max_x: 180, max_y: 90}}::BOX_2D)" if geom else ""
    # the lake stores lon/lat without CRS (crs=null means OGC:CRS84): drop the CRS from the type
    cols = ", ".join(f"{lake.quote_ident(n)}::GEOMETRY AS {lake.quote_ident(n)}" if t.startswith("GEOMETRY") else lake.quote_ident(n)
                     for n, t in con.execute(f"SELECT column_name, column_type FROM (DESCRIBE {staging})").fetchall())
    exists = lake.rows(con, "SELECT 1 FROM duckdb_tables() WHERE database_name = 'lk' AND schema_name = ? AND table_name = ?",
                       [namespace, table])
    if exists:  # same columns (names and types): rows replaced; otherwise the table is made again
        old = con.execute(f"SELECT column_name, column_type FROM (DESCRIBE {full})").fetchall()
        new = con.execute(f"SELECT column_name, column_type FROM (DESCRIBE SELECT {cols} FROM {staging} LIMIT 0)").fetchall()
        exists = old == new
    with lake.transaction(con):
        if exists:
            con.execute(f"DELETE FROM {full}")
            con.execute(f"INSERT INTO {full} SELECT {cols} FROM {staging}{order}")
        else:  # one snapshot either way: drop and create in the same transaction
            con.execute(f"DROP TABLE IF EXISTS {full}")
            con.execute(f"CREATE TABLE {full} AS SELECT {cols} FROM {staging}{order}")
    return f"{namespace}.{table}"


def _original(bundle: Path, namespace: str, name: str, url: str | None = None, keep_earlier: bool = False,
              members: list[str] | None = None) -> dict:
    """The original of a conversion (D7): copied next to the collection, content-addressed, or only
    referenced (URL, size, checksum), as chartroom.toml [originals] says for its extension.

    Copies of earlier fetches are removed (meta.sources keeps their checksums), unless
    ``keep_earlier`` (several originals in one import, e.g. the files of a series).
    """
    src_root = SETTINGS.stac / namespace / name / "source"
    if not keep_earlier:
        for old in (src_root.iterdir() if src_root.exists() else []):
            if old.is_dir():
                shutil.rmtree(old)
    sha = sha256_file(bundle)
    out = {"sha256": sha, "size": bundle.stat().st_size, "url": url, "name": bundle.name,
           "media_type": MEDIA_TYPES.get(bundle.suffix.lower(), "application/octet-stream")}
    if SETTINGS.original_policy(bundle.name, members) == "reference" and url:
        return out | {"href": None, "policy": "reference"}
    dest = src_root / sha[:16] / bundle.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bundle, dest)
    return out | {"href": str(dest.relative_to(SETTINGS.stac)), "policy": "keep"}


def ingest_raster(con: duckdb.DuckDBPyConnection, resource_id: str, link: Link, namespace: str, name: str,
                  src: Path, params: dict, approve: bool = True, srs: str | None = None) -> dict:
    """A raster: converted to a COG in its collection folder, described in meta.rasters (no lake table)."""
    cog = SETTINGS.stac / namespace / name / f"{name}.tif"
    enc = raster.to_cog(src, cog, srs)
    desc = raster.describe(cog)
    report = {"source": {"kind": link.kind, **params}, "raster": desc, "rows": None, "text_repairs": {},
              "axis_swapped": False, "collection": f"{namespace}/{name}"}
    (SETTINGS.inbox / resource_id / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not approve:
        return report
    o = _original(src, namespace, name, link.href)
    with lake.transaction(con):
        con.execute("DELETE FROM lk.meta.rasters WHERE resource_id = ?", [resource_id])
        con.execute("DELETE FROM lk.meta.tables WHERE resource_id = ?", [resource_id])
        lake.insert(con, "meta.rasters", [{
            "resource_id": resource_id, "namespace": namespace, "collection": name,
            "href": str(cog.relative_to(SETTINGS.stac)), "media_type": raster.COG, "sha256": sha256_file(cog),
            "size": cog.stat().st_size, **{k: desc[k] for k in ("crs", "width", "height", "resolution")},
            **{k: desc[k] for k in ("transform", "bbox_native", "bbox", "bands")}}])
        lake.insert(con, "meta.sources", [{
            "resource_id": resource_id, "snapshot_id": lake.current_snapshot(con), "sha256": o["sha256"],
            "media_type": o["media_type"], "original_href": o["href"], "via_url": link.href, "converter": "gdal COG",
            "converter_version": "poc-0.1", "params": params | {"encoding": enc}, "report": {"cog": report["collection"]},
            "fetched_at": datetime.now(timezone.utc).replace(tzinfo=None), "size": o["size"], "original_name": o["name"]}])
    return report


def ingest_link(con: duckdb.DuckDBPyConnection, resource_id: str, link: Link, namespace: str, table: str,
                approve: bool = True, expected_bbox: tuple | None = None, srs: str | None = None) -> dict:
    """Fetch, read, profile and (when approved) write one data source of a resource."""
    workdir = SETTINGS.inbox / resource_id
    workdir.mkdir(parents=True, exist_ok=True)
    files, params = fetch_wfs(link, workdir) if link.kind == "wfs" else fetch_download(link, workdir)
    if params.get("missing_layers"):  # kept in the source's params too
        print(f"  data: layers listed by the record but not served by {link.href}, left out: {', '.join(params['missing_layers'])}")
    if len(files) == 1 and raster.is_raster(files[0]):
        return ingest_raster(con, resource_id, link, namespace, table, files[0], params, approve, srs)
    staging = "staging_" + slug(resource_id, 20)
    con.execute(f"DROP TABLE IF EXISTS {staging}")
    layer_names = {v["folder"]: k for k, v in params.get("layers", {}).items()}
    report = read_to_duckdb(con, files, staging, layer_names)
    report["axis_swapped"] = fix_axis_order(con, staging, expected_bbox)
    columns = profile(con, staging)
    vocab_match(con, staging, columns)
    report.update({"source": {"kind": link.kind, **params}, "columns": columns,
                   "rows": con.execute(f"SELECT count(*) FROM {staging}").fetchall()[0][0]})
    (workdir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not approve:
        return report
    lake_table = write_table(con, staging, namespace, table)
    snap = lake.current_snapshot(con)
    # keep the original (D7): one original per fetch; several files (GML pages, layers) zipped together
    bundle = files[0] if len(files) == 1 else _zip_files(files, workdir, workdir / f"{table}-wfs.zip")
    originals = [_original(bundle, namespace, table, link.href if len(files) == 1 and link.kind == "download" else None)]
    with lake.transaction(con):
        con.execute("DELETE FROM lk.meta.columns WHERE resource_id = ?", [resource_id])
        con.execute("DELETE FROM lk.meta.tables WHERE resource_id = ?", [resource_id])
        lake.insert(con, "meta.tables", [{"resource_id": resource_id, "lake_table": lake_table, "title": None, "files": len(files)}])
        lake.insert(con, "meta.columns", [{"resource_id": resource_id, "lake_table": lake_table, "name": c["name"], "type": c["type"],
                                           "description": None, "concept_scheme": c.get("concept_scheme"),
                                           "stats": c["stats"]} for c in columns])
        con.execute("UPDATE lk.meta.resources SET lake_table = ? WHERE id = ?", [lake_table, resource_id])
        lake.insert(con, "meta.sources", [{
            "resource_id": resource_id, "snapshot_id": snap, "sha256": o["sha256"],
            "media_type": o["media_type"],
            "original_href": o["href"], "via_url": link.href, "converter": CONVERTER,
            "converter_version": "poc-0.1", "params": params,
            "report": {"text_repairs": report["text_repairs"], "rows": report["rows"], "axis_swapped": report["axis_swapped"]},
            "fetched_at": datetime.now(timezone.utc).replace(tzinfo=None), "size": o["size"], "original_name": o["name"]}
            for o in originals])
    con.execute(f"DROP TABLE IF EXISTS {staging}")
    report["lake_table"] = lake_table
    return report


# ── Several files per resource: raster series, sets of tables ─────────────────

DATE_IN_NAME = re.compile(r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
TABULAR = {".csv", ".txt", ".tsv", ".xlsx"}
SKIP_NAMES = re.compile(r"(^|[_\-.])(old|backup|bak|copy)([_\-.]|$)", re.I)
LAT = re.compile(r"^(latitude|lat)(?P<s>.*)$", re.I)
LON = re.compile(r"^(longitude|long|lon)(?P<s>.*)$", re.I)


STOPWORDS = {"a", "an", "and", "at", "by", "cruise", "campagne", "data", "de", "des", "du", "et", "for", "from", "in",
             "la", "le", "les", "of", "on", "the", "to", "with", "en", "au", "aux"}


def short_base(title: str, maxlen: int = 32) -> str:
    """A table-name stem from a title: whole when short, else its first three words and its last
    two meaningful ones, which usually tell sibling datasets apart ("Benthic video … from DCE 2015
    cruise" → benthic_video_human_dce_2015)."""
    full = slug(title, 64)
    if len(full) <= maxlen:
        return full
    words = [w for w in full.split("_") if w and w not in STOPWORDS]
    head, tail = words[:3], [w for w in words[3:]][-2:]
    return slug("_".join(head + tail), maxlen)


def fetch_selected(links: list[Link], workdir: Path) -> list[tuple[Link, list[Path]]]:
    """Download each selected link; zips are extracted next to them (one folder per zip)."""
    out = []
    for link in links:
        files, _ = fetch_download(link, workdir)
        f = files[0]
        if f.suffix.lower() == ".zip" and zipfile.is_zipfile(f):
            dest = workdir / f.stem
            if not dest.exists():
                with zipfile.ZipFile(f) as z:
                    z.extractall(dest)
            out.append((link, sorted(p for p in dest.rglob("*") if p.is_file())))
        else:
            out.append((link, [f]))
    return out


def ingest_files(con: duckdb.DuckDBPyConnection, resource_id: str, links: list[Link], namespace: str, base: str,
                 srs: str | None = None, free_name=None, log=print) -> dict:
    """Several data links of one resource (``--select``). LAS/LAZ files → one COPC collection (named
    ``base``, or ``<base>_points`` beside other data). The other files: all rasters → one COG, or one
    collection with one STAC item per file (a series, dated from the file name); otherwise the
    tabular files, stacked by header into one lake table per kind of file. ``free_name(base)``
    returns an unused table name."""
    workdir = SETTINGS.inbox / resource_id
    workdir.mkdir(parents=True, exist_ok=True)
    fetched = fetch_selected(links, workdir)
    clouds = [(l, fs) for l, fs in fetched if fs and all(f.suffix.lower() in pointcloud.EXTENSIONS for f in fs)]
    fetched = [(l, fs) for l, fs in fetched if (l, fs) not in clouds]
    rep: dict = {}
    if clouds:
        old = lake.rows(con, "SELECT collection FROM lk.meta.pointclouds WHERE resource_id = ?", [resource_id])
        name = base if not fetched else old[0][0] if old else (free_name or (lambda b: b))(f"{base[:41].rstrip('_')}_points")
        rep["pointcloud"] = ingest_pointcloud(con, resource_id, clouds, namespace, name, srs, workdir, log)
    else:
        con.execute("DELETE FROM lk.meta.pointclouds WHERE resource_id = ?", [resource_id])
    if not fetched:
        return rep | {"rows": None, "text_repairs": {}, "axis_swapped": False}
    files = [(l, f) for l, fs in fetched for f in fs]
    if all(f.suffix.lower() in raster.EXTENSIONS for _, f in files):
        if len(files) == 1:
            link, f = files[0]
            return rep | ingest_raster(con, resource_id, link, namespace, base, f, {"url": link.href}, srs=srs)
        return rep | ingest_raster_series(con, resource_id, files, namespace, base, srs, log)
    return rep | ingest_tables(con, resource_id, fetched, namespace, base, free_name or (lambda b: b), log)


def ingest_pointcloud(con, resource_id: str, fetched: list[tuple[Link, list[Path]]], namespace: str, name: str,
                      srs: str | None, workdir: Path, log=print) -> dict:
    """LAS/LAZ files (e.g. the flight lines of a survey) merged into one COPC in the collection
    folder, described in meta.pointclouds. The original is each downloaded file (a zip of flight
    lines counts as one), kept or referenced as chartroom.toml says."""
    folder = SETTINGS.stac / namespace / name
    copc = folder / f"{name}.copc.laz"
    files = sorted(f for _, fs in fetched for f in fs)
    size_in = sum(f.stat().st_size for f in files)
    enc = pointcloud.to_copc(files, copc, srs)
    desc = pointcloud.describe(copc)
    log(f"    point cloud: {len(files)} files, {desc['count']:,} points, {size_in / 1e6:.0f} MB → COPC "
        f"{copc.stat().st_size / 1e6:.0f} MB ({desc['crs']}{', assigned from the record' if enc['assigned_srs'] else ''})")
    sources = []
    for i, (link, fs) in enumerate(fetched):
        bundle = download_path(link, workdir) if len(fs) > 1 or fs[0].parent != workdir else fs[0]
        o = _original(bundle, namespace, name, link.href, keep_earlier=i > 0, members=[f.name for f in fs])
        sources.append({"resource_id": resource_id, "sha256": o["sha256"], "media_type": o["media_type"],
                        "original_href": o["href"], "via_url": link.href, "converter": "untwine COPC",
                        "converter_version": "poc-0.1", "params": {"url": link.href, "encoding": enc},
                        "report": {"copc": str(copc.relative_to(SETTINGS.stac)), "files": [f.name for f in fs]},
                        "size": o["size"], "original_name": o["name"]})
    with lake.transaction(con):
        con.execute("DELETE FROM lk.meta.pointclouds WHERE resource_id = ?", [resource_id])
        con.execute("DELETE FROM lk.meta.sources WHERE resource_id = ? AND report->>'$.copc' IS NOT NULL", [resource_id])
        lake.insert(con, "meta.pointclouds", [{
            "resource_id": resource_id, "namespace": namespace, "collection": name,
            "href": str(copc.relative_to(SETTINGS.stac)), "media_type": pointcloud.COPC, "sha256": sha256_file(copc),
            "size": copc.stat().st_size, "files": len(files),
            **{k: desc[k] for k in ("crs", "count", "density", "z", "bbox_native", "bbox", "schemas", "las", "point_format", "scale")}}])
        now, snap = datetime.now(timezone.utc).replace(tzinfo=None), lake.current_snapshot(con)
        lake.insert(con, "meta.sources", [x | {"snapshot_id": snap, "fetched_at": now} for x in sources])
    return {"collection": f"{namespace}/{name}", "count": desc["count"], "crs": desc["crs"], "files": len(files),
            "size": copc.stat().st_size, "size_in": size_in}


def ingest_raster_series(con, resource_id: str, files: list[tuple[Link, Path]], namespace: str, name: str,
                         srs: str | None, log=print) -> dict:
    folder = SETTINGS.stac / namespace / name
    rows, sources = [], []
    for i, (link, f) in enumerate(sorted(files, key=lambda lf: lf[1].name)):
        m = DATE_IN_NAME.search(f.stem)
        when = datetime(int(m[1]), int(m[2]), int(m[3])) if m else None
        item_id = slug(f.stem, 60)
        cog = folder / item_id / f"{item_id}.tif"
        enc = raster.to_cog(f, cog, srs)
        desc = raster.describe(cog)
        log(f"    item {item_id}: {desc['width']}×{desc['height']}, {when:%Y-%m-%d}, {f.stat().st_size / 1e6:.0f} MB → "
            f"{cog.stat().st_size / 1e6:.1f} MB ({enc['compress']})" if when else f"    item {item_id}")
        rows.append({"resource_id": resource_id, "namespace": namespace, "collection": name, "item_id": item_id,
                     "datetime": when, "href": str(cog.relative_to(SETTINGS.stac)), "media_type": raster.COG,
                     "sha256": sha256_file(cog), "size": cog.stat().st_size,
                     **{k: desc[k] for k in ("crs", "width", "height", "resolution", "transform", "bbox_native", "bbox", "bands")}})
        o = _original(f, namespace, name, link.href, keep_earlier=i > 0)
        sources.append({"resource_id": resource_id, "sha256": o["sha256"], "media_type": o["media_type"],
                        "original_href": o["href"], "via_url": link.href, "converter": "gdal COG",
                        "converter_version": "poc-0.1", "params": {"url": link.href, "encoding": enc},
                        "report": {"cog": rows[-1]["href"], "item_id": item_id}, "size": o["size"], "original_name": o["name"]})
    # COGs of items no longer in the series
    keep = {r["item_id"] for r in rows}
    for (old,) in lake.rows(con, "SELECT item_id FROM lk.meta.rasters WHERE resource_id = ? AND item_id IS NOT NULL", [resource_id]):
        if old not in keep:
            shutil.rmtree(folder / old, ignore_errors=True)
    with lake.transaction(con):
        con.execute("DELETE FROM lk.meta.rasters WHERE resource_id = ?", [resource_id])
        lake.insert(con, "meta.rasters", rows)
        now, snap = datetime.now(timezone.utc).replace(tzinfo=None), lake.current_snapshot(con)
        lake.insert(con, "meta.sources", [s | {"snapshot_id": snap, "fetched_at": now} for s in sources])
    dates = sorted(r["datetime"] for r in rows if r["datetime"])
    return {"collection": f"{namespace}/{name}", "items": len(rows), "dates": [f"{d:%Y-%m-%d}" for d in dates],
            "raster": {k: rows[0][k] for k in ("width", "height", "crs", "resolution", "bands")}, "rows": None,
            "text_repairs": {}, "axis_swapped": False}


def _sniff(con, f: Path) -> tuple[list[str], str] | None:
    """Column names and encoding of a delimited text file, or None when it does not look like a table."""
    for enc in ("utf-8", "latin-1"):
        try:
            cols = con.execute("SELECT Columns FROM sniff_csv(?, encoding = ?)", [str(f), enc]).fetchall()[0][0]
        except duckdb.Error:
            continue
        names = [c["name"] for c in cols]
        if len(names) >= 2:
            return names, enc
        return None
    return None


def _tokens(p: Path) -> list[str]:
    return [t for t in re.split(r"[^a-z]+", re.sub(r"\d+", " ", p.stem.lower())) if t]


def _kind_names(groups: list[list[Path]], headers: list[list[str]] | None = None) -> list[str]:
    """A name for each group of files of one kind: the words of their names that set the group apart
    (…_cut_EcologicalExport.csv → ecologicalexport, …_nav.txt → nav), i.e. found in every file of the
    group and in no other group; else its first column (video_annotation_label_id → video_annotation_label);
    else the folder its files sit in."""
    common = [[t for t in _tokens(g[0]) if all(t in _tokens(p) for p in g)] for g in groups]
    seen: dict[str, int] = {}
    for toks in common:
        for t in set(toks):
            seen[t] = seen.get(t, 0) + 1
    names = []
    for i, (g, toks) in enumerate(zip(groups, common)):
        name = "_".join(t for t in dict.fromkeys(toks) if len(groups) < 2 or seen[t] < 2)
        if len(name) < 3 and headers and headers[i]:
            name = re.sub(r"_?id$", "", slug(headers[i][0], 40))
        if len(name) < 3:
            parents = {p.parent.name for p in g}
            name = parents.pop() if len(parents) == 1 else (name or "table")
        names.append(slug(name, 30))
    return names


def _point_geometry(con, staging: str) -> str | None:
    """Add a point geometry from the first latitude/longitude column pair with values in range."""
    cols = [(n, t) for n, t in con.execute(f"SELECT column_name, column_type FROM (DESCRIBE {staging})").fetchall()]
    numeric = {n for n, t in cols if t in ("DOUBLE", "FLOAT", "DECIMAL") or t.startswith("DECIMAL")}
    for lat in [n for n, _ in cols if LAT.match(n) and n in numeric]:
        s = LAT.match(lat)["s"]
        lon = next((n for n, _ in cols if LON.match(n) and LON.match(n)["s"] == s and n in numeric), None)
        if not lon:
            continue
        ok = con.execute(f"SELECT bool_and({lake.quote_ident(lat)} BETWEEN -90 AND 90 AND {lake.quote_ident(lon)} BETWEEN -180 AND 180) "
                         f"FROM {staging} WHERE {lake.quote_ident(lat)} IS NOT NULL").fetchall()[0][0]
        if ok:
            con.execute(f"CREATE OR REPLACE TEMP TABLE {staging} AS SELECT *, CASE WHEN {lake.quote_ident(lat)} IS NOT NULL "
                        f"AND {lake.quote_ident(lon)} IS NOT NULL THEN ST_Point({lake.quote_ident(lon)}, {lake.quote_ident(lat)}) "
                        f"END AS geometry FROM {staging}")
            return f"{lat}/{lon}"
    return None


def ingest_tables(con, resource_id: str, fetched: list[tuple[Link, list[Path]]], namespace: str, base: str,
                  free_name, log=print) -> dict:
    """Tabular files of a resource, grouped by header: one lake table per group, with a
    ``source_file`` column naming the file of each row (e.g. one folder per dive)."""
    workdir = SETTINGS.inbox / resource_id
    groups: dict[tuple, dict] = {}
    for link, files in fetched:
        root = files[0].parent if len(files) == 1 else workdir / Path(urllib.parse.urlparse(link.href).path).stem
        for f in files:
            if f.suffix.lower() not in TABULAR or SKIP_NAMES.search(f.stem):
                continue
            if f.suffix.lower() == ".xlsx":
                key, enc = ("xlsx", f.name), None
            else:
                sn = _sniff(con, f)
                if not sn:
                    continue
                key, enc = (f.suffix.lower(), tuple(n.lower() for n in sn[0])), sn[1]
            g = groups.setdefault(key, {"files": [], "link": link, "root": root, "encoding": enc})
            g["files"].append(f)
    previous = {t for (t,) in lake.rows(con, "SELECT lake_table FROM lk.meta.tables WHERE resource_id = ?", [resource_id])}
    tables, used = [], set()
    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]["files"]))
    kinds = dict(zip([k for k, _ in ordered], _kind_names([g["files"] for _, g in ordered],
                                                          [list(k[1]) if k[0] != "xlsx" else [] for k, _ in ordered])))
    for key, g in ordered:
        kind = kinds[key] if key[0] != "xlsx" else slug(g["link"].name or Path(key[1]).stem, 30)
        name = f"{base}_{kind}"
        existing = next((t for t in previous if t.split(".", 1)[1] == name), None)
        if not existing:
            name = free_name(name)
        while name in used:
            name += "_2"
        used.add(name)
        staging = "staging_" + slug(f"{resource_id}_{kind}", 30)
        con.execute(f"DROP TABLE IF EXISTS {staging}")
        if key[0] == "xlsx":
            con.execute("INSTALL excel; LOAD excel")
            con.execute(f"CREATE TEMP TABLE {staging} AS SELECT *, ? AS source_file FROM read_xlsx(?)", [g["files"][0].name, str(g["files"][0])])
        else:
            con.execute(f"CREATE TEMP TABLE {staging} AS SELECT * EXCLUDE (filename), "
                        f"replace(filename, ?, '') AS source_file FROM read_csv(?, union_by_name = true, filename = true, "
                        f"encoding = ?, sample_size = -1)", [str(g["root"]) + "/", [str(f) for f in g["files"]], g["encoding"]])
        geom = _point_geometry(con, staging)
        columns = profile(con, staging)
        vocab_match(con, staging, columns)
        n = con.execute(f"SELECT count(*) FROM {staging}").fetchall()[0][0]
        lake_table = write_table(con, staging, namespace, name)
        con.execute(f"DROP TABLE IF EXISTS {staging}")
        title = kind.replace("_", " ")
        tables.append({"lake_table": lake_table, "title": title, "files": len(g["files"]), "rows": n, "columns": columns,
                       "geometry_from": geom})
        log(f"    table {lake_table}: {len(g['files'])} file(s), {n} rows, {len(columns)} columns"
            + (f", points from {geom}" if geom else ""))
    for t in previous - {t["lake_table"] for t in tables}:  # kinds of file no longer there
        ns_, tb = t.split(".", 1)
        con.execute(f"DROP TABLE IF EXISTS lk.{lake.quote_ident(ns_)}.{lake.quote_ident(tb)}")
    main = max(tables, key=lambda t: t["rows"]) if tables else None
    originals = [_original(fs[0] if len(fs) == 1 else download_path(link, workdir), namespace,
                           main["lake_table"].split(".", 1)[1], link.href, keep_earlier=i > 0)
                 for i, (link, fs) in enumerate(fetched)] if main else []
    with lake.transaction(con):
        con.execute("DELETE FROM lk.meta.tables WHERE resource_id = ?", [resource_id])
        con.execute("DELETE FROM lk.meta.columns WHERE resource_id = ?", [resource_id])
        lake.insert(con, "meta.tables", [{"resource_id": resource_id, "lake_table": t["lake_table"], "title": t["title"],
                                          "files": t["files"]} for t in tables])
        lake.insert(con, "meta.columns", [{"resource_id": resource_id, "lake_table": t["lake_table"], "name": c["name"],
                                           "type": c["type"], "description": None, "concept_scheme": c.get("concept_scheme"),
                                           "stats": c["stats"]} for t in tables for c in t["columns"]])
        con.execute("UPDATE lk.meta.resources SET lake_table = ? WHERE id = ?", [main["lake_table"] if main else None, resource_id])
        now, snap = datetime.now(timezone.utc).replace(tzinfo=None), lake.current_snapshot(con)
        lake.insert(con, "meta.sources", [{
            "resource_id": resource_id, "snapshot_id": snap, "sha256": o["sha256"], "media_type": o["media_type"],
            "original_href": o["href"], "via_url": o["url"], "converter": CONVERTER, "converter_version": "poc-0.1",
            "params": {"url": o["url"]}, "report": {"tables": [t["lake_table"] for t in tables]},
            "fetched_at": now, "size": o["size"], "original_name": o["name"]} for o in originals])
    return {"tables": [{k: t[k] for k in ("lake_table", "files", "rows", "geometry_from")} for t in tables],
            "lake_table": main["lake_table"] if main else None, "rows": sum(t["rows"] for t in tables),
            "text_repairs": {}, "axis_swapped": False}


def download_path(link: Link, workdir: Path) -> Path:
    return workdir / (Path(urllib.parse.urlparse(link.href).path).name or "download")
