"""Release: lake → public tree (PLAN.md §6.2, §7).

1. compact (flush inlined rows, rewrite delete files, merge small files)
2. derive (closure, spatial/data tags, closeMatch, memberships)
3. freeze: the catalog file is copied to public/_lake with DATA_PATH = public URL of public/stac/
4. generate: canonical STAC tree in public/stac (Portolan), views, OGC API Records, index Parquet, index.html
5. stac/catalog.json written last (commit point)
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import duckdb
import stac_geoparquet.arrow
import terrio

from . import pointcloud, derive, lake, overviews, raster, search, site, srcstyle, tiles
from .config import SETTINGS, Settings
from .http import sha256_file

STAC_VERSION = "1.1.0"
FROZEN_STORAGE_VERSION = "v1.4.0"  # readable by DuckDB >= 1.4, including DuckDB-WASM 1.5.x
EXT = {
    "portolan": "https://schemas.portolan-sdi.org/portolan/v0.3.0/schema.json",
    "table": "https://stac-extensions.github.io/table/v1.2.0/schema.json",
    "file": "https://stac-extensions.github.io/file/v2.1.0/schema.json",
    "themes": "https://stac-extensions.github.io/themes/v1.0.0/schema.json",
    "wml": "https://stac-extensions.github.io/web-map-links/v1.3.0/schema.json",
    "raster": "https://stac-extensions.github.io/raster/v2.0.0/schema.json",
    "proj": "https://stac-extensions.github.io/projection/v2.0.0/schema.json",
    "render": "https://stac-extensions.github.io/render/v2.0.0/schema.json",
    "pointcloud": "https://stac-extensions.github.io/pointcloud/v2.0.0/schema.json",
    "vector": "https://stac-extensions.github.io/vector/v0.1.0/schema.json",
}
PARQUET = "application/vnd.apache.parquet"


def text(ml: str | dict | None, prefer=("en", "fr", "und")) -> str:
    if ml is None:
        return ""
    d = json.loads(ml) if isinstance(ml, str) else ml
    for k in prefer:
        if d.get(k):
            return d[k]
    return next(iter(d.values()), "") if d else ""


def write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n")


def rel(target: Path, start: Path) -> str:
    return os.path.relpath(target, start.parent if start.suffix else start).replace(os.sep, "/")


# ── 1. compaction ─────────────────────────────────────────────────────────────

def compact(con: duckdb.DuckDBPyConnection, log=print) -> None:
    con.execute("CALL ducklake_flush_inlined_data('lk')")
    con.execute("CALL ducklake_rewrite_data_files('lk')")
    con.execute("CALL ducklake_merge_adjacent_files('lk')")
    log(f"  compacted, snapshot {lake.current_snapshot(con)}")


# ── 3. STAC ───────────────────────────────────────────────────────────────────

def data_files(con: duckdb.DuckDBPyConnection, lake_table: str) -> list[tuple[Path, bool]]:
    ns, tbl = lake_table.split(".", 1)
    out = []
    for data_file, delete_file in lake.rows(con, "SELECT data_file, delete_file FROM ducklake_list_files('lk', ?, schema => ?)", [tbl, ns]):
        out.append((Path(data_file), delete_file is not None))
    return out


def spdx(license_text: str | None) -> str | None:
    t = (license_text or "").lower()
    if "licence ouverte" in t or "open licence" in t or "etalab" in t:
        return "etalab-2.0"
    if "cc-by 4.0" in t or "cc by 4.0" in t or "creativecommons.org/licenses/by/4.0" in t:
        return "CC-BY-4.0"
    if "cc0" in t or "publicdomain/zero" in t:
        return "CC0-1.0"
    return None


def thumbnail(data_file: Path, dest: Path) -> bool:
    try:
        dest.write_bytes(terrio.render(str(data_file), max_size=512))
        return True
    except Exception:
        return False


def _json(v):
    return json.loads(v) if isinstance(v, str) else v


def cog_asset(rst: dict, title: str, cpath: Path, s: Settings) -> dict:
    """The COG as a collection-level data asset (single-COG collection, PORTO-CORE-017)."""
    path = s.stac / rst["href"]
    bands = [{"data_type": b["data_type"], **({"nodata": b["nodata"]} if b.get("nodata") is not None else {}),
              **({"raster:scale": b["scale"]} if b.get("scale") else {}),
              **({"raster:offset": b["offset"]} if b.get("offset") else {}),
              **({"statistics": b["statistics"]} if b.get("statistics") else {}),
              **({"name": b["colorinterp"]} if b.get("colorinterp") else {}),
              "raster:spatial_resolution": rst["resolution"]} for b in _json(rst["bands"])]
    return {"href": rel(path, cpath), "type": raster.COG, "roles": ["data"], "title": title,
            "description": f"Cloud Optimized GeoTIFF, {rst['width']}×{rst['height']} pixels of {rst['resolution']:g} "
                           f"(native units of {rst['crs']}), {len(bands)} band(s), {raster.compression(path)}, "
                           "512-pixel tiles with overviews."
                           + (f" Values stored as {bands[0]['data_type']} with a scale of {bands[0]['raster:scale']:g}: "
                              "multiply by it (QGIS and GDAL do) to get the source's values exactly; statistics and "
                              "render ranges are in stored units." if bands and bands[0].get("raster:scale") else ""),
            "proj:code": rst["crs"], "proj:shape": [rst["height"], rst["width"]],
            "proj:transform": _json(rst["transform"]), "proj:bbox": _json(rst["bbox_native"]),
            "bands": bands, "file:size": path.stat().st_size, "file:checksum": "1220" + rst["sha256"]}


def source_asset(s: Settings, o: dict, path: Path) -> dict | None:
    """The original of a conversion: the published copy, or (chartroom.toml [originals] = reference)
    the file where it was fetched, with the size and checksum recorded at import."""
    if o["original_href"] and (s.stac / o["original_href"]).exists():
        p = s.stac / o["original_href"]
        return {"href": rel(p, path), "type": o["media_type"], "roles": ["source"], "title": f"Original file ({p.name})",
                "description": f"The file as fetched from {o['via_url']}, before conversion.",
                "file:size": p.stat().st_size, "file:checksum": "1220" + o["sha256"]}
    if not o["original_href"] and (o["via_url"] or "").startswith("https://") and o.get("size"):
        return {"href": o["via_url"], "type": o["media_type"], "roles": ["source"],
                "title": f"Original file ({o['original_name'] or Path(o['via_url']).name})",
                "description": "The file before conversion, where its publisher serves it (not copied here: "
                               "the conversion keeps everything it holds). Size and checksum as fetched.",
                "file:size": o["size"], "file:checksum": "1220" + o["sha256"]}
    return None


# DuckDB's ST_GeometryType names → GeoJSON / STAC vector extension names
GEOMETRY_TYPES = {"POINT": "Point", "MULTIPOINT": "MultiPoint", "LINESTRING": "LineString",
                  "MULTILINESTRING": "MultiLineString", "POLYGON": "Polygon", "MULTIPOLYGON": "MultiPolygon",
                  "GEOMETRYCOLLECTION": "GeometryCollection"}


def source_layers(con, lake_table: str, cols: list[dict]) -> list[dict]:
    """The source layers stacked in a table (several WFS or GeoPackage layers with one data model:
    ``source_layer`` column), with their geometry types and row counts."""
    if not any(c["name"] == "source_layer" for c in cols) or not any(c["type"] == "geometry" for c in cols):
        return []
    ns, tbl = lake_table.split(".", 1)
    rows = lake.rows(con, f'SELECT source_layer, list(DISTINCT ST_GeometryType(geometry)::VARCHAR ORDER BY 1), count(*) '
                          f'FROM lk."{ns}"."{tbl}" GROUP BY 1 ORDER BY 1')
    return [{"layer": l, "geometry_types": [GEOMETRY_TYPES.get(t, t) for t in ts], "rows": n} for l, ts, n in rows]


def copc_asset(pc: dict, title: str, cpath: Path, s: Settings) -> dict:
    """The COPC as a collection-level data asset, described with the pointcloud extension."""
    path = s.stac / pc["href"]
    return {"href": rel(path, cpath), "type": pointcloud.COPC, "roles": ["data"], "title": title,
            "description": f"Cloud Optimized Point Cloud (LAZ {pc['las']}, point format {pc['point_format']}): "
                           f"{pc['count']:,} points merged from {pc['files']} file(s), in {pc['crs']} (kept from the source, "
                           f"scale {_json(pc['scale'])[0]:g}), ordered in an octree: clients read only the area and level of "
                           "detail they show, by HTTP range request.",
            "pc:count": pc["count"], "pc:type": "lidar", "pc:encoding": "LASzip",
            "pc:schemas": _json(pc["schemas"]), **({"pc:density": pc["density"]} if pc["density"] else {}),
            "proj:code": pc["crs"], "proj:bbox": _json(pc["bbox_native"]),
            "file:size": path.stat().st_size, "file:checksum": "1220" + pc["sha256"]}


def pointcloud_thumbnail(pc: dict, folder: Path, s: Settings) -> Path | None:
    """Drawn from the COPC's coarse levels; redrawn only when the COPC is newer."""
    t, src = folder / "thumbnail.png", s.stac / pc["href"]
    if t.exists() and t.stat().st_mtime >= src.stat().st_mtime:
        return t
    return t if pointcloud.available() and pointcloud.thumbnail(src, t, {"bbox_native": _json(pc["bbox_native"])}) else None


def raster_items(con, s: Settings, r: dict, rsts: list[dict], title: str, folder: Path, cpath: Path) -> list[dict]:
    """One STAC item per COG of a series, at {item_id}/{item_id}.json beside its COG."""
    srcs = {json.loads(o["report"]).get("item_id"): o for o in lake.dicts(
        con, "SELECT original_href, sha256, media_type, via_url, size, original_name, report FROM lk.meta.sources "
             "WHERE resource_id = ?", [r["id"]])}
    items = []
    for x in sorted(rsts, key=lambda x: (x.get("datetime") or datetime.min, x["item_id"])):
        ipath = folder / x["item_id"] / f"{x['item_id']}.json"
        b = _json(x["bbox"])
        when = x["datetime"]
        label = f"{title} ({when:%Y-%m-%d})" if when else f"{title} ({x['item_id']})"
        assets = {"data": cog_asset(x, label, ipath, s)}
        if x["item_id"] in srcs and (a := source_asset(s, srcs[x["item_id"]], ipath)):
            assets["source"] = a
        item = {"type": "Feature", "stac_version": STAC_VERSION,
                "stac_extensions": [EXT["proj"], EXT["raster"], EXT["render"], EXT["file"]], "id": x["item_id"],
                "collection": cpath.parent.name,
                "geometry": {"type": "Polygon", "coordinates": [[[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]], [b[0], b[1]]]]},
                # renders on the item too: the browser's item page does not take the collection's
                "bbox": b, "properties": {"datetime": _iso(when), "title": label, "proj:code": x["crs"],
                                          "renders": raster_renders(x)},
                "assets": assets,
                "links": [{"rel": "root", "href": rel(s.stac / "catalog.json", ipath), "type": "application/json"},
                          {"rel": "parent", "href": "../collection.json", "type": "application/json"},
                          {"rel": "collection", "href": "../collection.json", "type": "application/json"},
                          {"rel": "self", "href": f"{s.base_url}stac/{x['namespace']}/{x['collection']}/{x['item_id']}/{x['item_id']}.json",
                           "type": "application/geo+json"}]}
        write_json(ipath, item)
        items.append(item)
    return items


def raster_renders(rst: dict) -> dict:
    """How to draw the COG (render extension), read by the Portolan browser.

    RGB(A): a true-colour composite (the alpha band, named alpha, stays the mask). One band: viridis,
    as the thumbnail, stretched to the band's statistics, nodata transparent.
    """
    bands = _json(rst["bands"])
    if len(bands) >= 3:
        return {"visual": {"title": "True colour", "assets": ["data"], "bidx": [1, 2, 3]}}
    lo_hi, nd = raster.stretch(bands[0]), bands[0].get("nodata")
    return {"values": {"title": "Values (viridis, mean ± 2 standard deviations)", "assets": ["data"], "colormap_name": "viridis",
                       **({"rescale": [[round(lo_hi[0], 3), round(lo_hi[1], 3)]]} if lo_hi else {}),
                       **({"nodata": nd} if nd is not None else {})}}


def collection_for(con, s: Settings, r: dict, snapshot: int, gn_records: dict, frozen: Path,
                   rsts: list[dict] | None = None, table: str | None = None, table_title: str | None = None,
                   n_tables: int = 1, pc: dict | None = None) -> tuple[Path, dict]:
    """A vector or tabular collection from one lake table of the resource (``table``), or a raster
    collection from its COGs (``rsts``): one COG → a collection-level data asset, several (a series)
    → one STAC item each, listed in items.parquet; or a point-cloud collection from its COPC (``pc``)."""
    title = (text(r["title"]) or "") + (f" – {table_title}" if n_tables > 1 and table_title else "")
    title += " – point cloud" if pc else ""
    series = bool(rsts) and (len(rsts) > 1 or bool(rsts[0].get("item_id")))
    rst = (max(rsts, key=lambda x: x.get("datetime") or datetime.min) if series else rsts[0]) if rsts else None
    if rst or pc:
        ns, tbl = (rst or pc)["namespace"], (rst or pc)["collection"]
        cols, files, geom_bbox, geom_types, layers = [], [], None, [], []
    else:
        lake_table = table or r["lake_table"]
        ns, tbl = lake_table.split(".", 1)
        cols = lake.dicts(con, "SELECT name, type, description, concept_scheme, stats FROM lk.meta.columns "
                               "WHERE resource_id = ? AND coalesce(lake_table, ?) = ?", [r["id"], lake_table, lake_table])
        files = data_files(con, lake_table)
        assert not any(d for _, d in files), f"{lake_table}: delete files remain after compaction"
        geom_bbox = next((json.loads(c["stats"]).get("bbox") for c in cols if c["type"] == "geometry"), None)
        geom_types = sorted({GEOMETRY_TYPES.get(t, t) for c in cols if c["type"] == "geometry"
                             for t in json.loads(c["stats"]).get("geometry_types", [])})
        layers = source_layers(con, lake_table, cols)
    folder = s.stac / ns / tbl
    cpath = folder / "collection.json"
    if series:
        bbs = [_json(x["bbox"]) for x in rsts]
        rbbox = [min(b[0] for b in bbs), min(b[1] for b in bbs), max(b[2] for b in bbs), max(b[3] for b in bbs)]
    else:
        rbbox = _json(rst["bbox"]) if rst else None
    bbox = (rbbox if rst else _json(pc["bbox"]) if pc else geom_bbox) or (
        [r["xmin"], r["ymin"], r["xmax"], r["ymax"]] if r["xmin"] is not None else [-180, -90, 180, 90])
    src_record = gn_records.get(r["id"])
    via = f"{src_record['source_catalog']}/srv/api/records/{quote(r['id'], safe='')}" if src_record else None
    assets: dict = {}
    for i, (f, _) in enumerate(files):
        assets["data" if len(files) == 1 else f"data-{i + 1}"] = {
            "href": rel(f, cpath), "type": PARQUET, "roles": ["data"],
            # the title is the layer name clients such as QGIS give it: the dataset's title, not the format's
            "title": (title or tbl) + ("" if len(files) == 1 else f" (part {i + 1})"),
            "description": ("GeoParquet (native Parquet geometry, lon/lat)" if geom_bbox else "Parquet")
                           + ", as written by the lake at snapshot %d: one file, Hilbert-ordered, with "
                             "row-group bounding-box statistics." % snapshot
                           + (" It stacks %d source layers with one data model, named in the `source_layer` column: %s."
                              % (len(layers), "; ".join(f"{x['layer']} ({', '.join(x['geometry_types'])}, {x['rows']:,} rows)"
                                                        for x in layers)) if len(layers) > 1 else ""),
            **({"vector:geometry_types": geom_types} if geom_types else {}),
            "file:size": f.stat().st_size, "file:checksum": "1220" + sha256_file(f)}
    items: list[dict] = []
    if series:
        items = raster_items(con, s, r, rsts, title or tbl, folder, cpath)
        mirror = folder / "items.parquet"
        # hrefs relative to the collection folder (where items.parquet is), not to each item's folder
        rows = [{**it, "assets": {k: {**v, "href": v["href"] if "://" in v["href"] else f"{it['id']}/{v['href']}"}
                                  for k, v in it["assets"].items()}} for it in items]
        stac_geoparquet.arrow.to_parquet(stac_geoparquet.arrow.parse_stac_items_to_arrow(rows), mirror)
        assets["items"] = {"href": "items.parquet", "type": PARQUET, "roles": ["collection-mirror"],
                           "title": "Items (stac-geoparquet)",
                           "description": f"The {len(items)} items of the series in one GeoParquet file: select dates or "
                                          "footprints with DuckDB, then open the COG of the chosen rows.",
                           "file:size": mirror.stat().st_size, "file:checksum": "1220" + sha256_file(mirror)}
        if raster.thumbnail(s.stac / rst["href"], folder / "thumbnail.png", {"bands": _json(rst["bands"])}):
            t = folder / "thumbnail.png"
            assets["thumbnail"] = {"href": "thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                                   "title": "Thumbnail", "description": f"The latest item ({rst['item_id']}) at 512 pixels, "
                                   "drawn by GDAL (viridis, mean ± 2 standard deviations).",
                                   "file:size": t.stat().st_size, "file:checksum": "1220" + sha256_file(t)}
    elif rst:
        assets["data"] = cog_asset(rst, title or tbl, cpath, s)
        if raster.thumbnail(s.stac / rst["href"], folder / "thumbnail.png", {"bands": _json(rst["bands"])}):
            t = folder / "thumbnail.png"
            assets["thumbnail"] = {"href": "thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                                   "title": "Thumbnail", "description": "The raster at 512 pixels, drawn by GDAL"
                                   + (" (viridis, mean ± 2 standard deviations)." if len(_json(rst["bands"])) < 3 else "."),
                                   "file:size": t.stat().st_size, "file:checksum": "1220" + sha256_file(t)}
    elif pc:
        assets["data"] = copc_asset(pc, title or tbl, cpath, s)
        if t := pointcloud_thumbnail(pc, folder, s):
            assets["thumbnail"] = {"href": "thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                                   "title": "Thumbnail", "description": "Highest point per cell (viridis, mean ± 2 standard "
                                   "deviations), drawn by PDAL from the coarse levels of the COPC.",
                                   "file:size": t.stat().st_size, "file:checksum": "1220" + sha256_file(t)}
    tile = None
    if geom_bbox and files:
        data_sha = "".join(a["file:checksum"] for k, a in assets.items() if k.startswith("data"))
        wms = [{"href": d["href"], "layer": d["name"]} for d in lake.dicts(
            con, "SELECT DISTINCT href, name FROM lk.meta.distributions WHERE resource_id = ? AND kind = 'wms' "
                 "AND name IS NOT NULL ORDER BY name", [r["id"]])]
        wms = [w | {"sld": sld} for w in wms if (sld := srcstyle.fetch(w["href"], w["layer"]))]
        tile = tiles.build(s, [f for f, _ in files], data_sha, folder, tbl, title or tbl, source_styles=wms)
    if tile:
        assets["visual"] = {"href": rel(tile["path"], cpath), "type": tiles.PMTILES, "roles": ["visual"],
                            "title": f"{title or tbl} (tiles)",
                            "description": f"Vector tiles (PMTiles), zoom {tile['min_zoom']} to {tile['max_zoom']}, "
                                           "built by tippecanoe from the data. Features are dropped where a tile "
                                           "would be too heavy: use the GeoParquet for analysis."
                                           + (f" Long text columns left out: {', '.join(tile['dropped'])}." if tile["dropped"] else ""),
                            "file:size": tile["path"].stat().st_size, "file:checksum": "1220" + sha256_file(tile["path"])}
        cls = tile.get("classes")
        plain = {"href": rel(tile["style"], cpath), "type": tiles.STYLE, "roles": ["style"] if cls else ["style", "default"],
                 "title": "One colour" if cls else "Default style",
                 "description": "MapLibre GL style (version 8) drawing the vector tiles in one colour: points, lines "
                                "and polygons as the data has them.",
                 "file:size": tile["style"].stat().st_size, "file:checksum": "1220" + sha256_file(tile["style"])}
        src = tile.get("source_classes")
        if src:  # the source WMS's own colours (its SLD), the default style; SLDs kept beside it
            sld_assets = {}
            for w in wms:
                if w["layer"] in src["layers"]:
                    f = folder / "source" / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', w['layer'])}.sld"
                    f.parent.mkdir(exist_ok=True)
                    f.write_text(w["sld"])
                    sld_assets[f"source-sld-{len(sld_assets) + 1}"] = {
                        "href": rel(f, cpath), "type": srcstyle.SLD, "roles": ["metadata"],
                        "title": f"SLD style of the WMS layer {w['layer']}",
                        "description": f"The source map's style, as the WMS returns it ({srcstyle.getstyles_url(w['href'], w['layer'])}).",
                        "file:size": f.stat().st_size, "file:checksum": "1220" + sha256_file(f)}
            assets["style-source"] = {"href": rel(tile["source_style"], cpath), "type": tiles.STYLE, "roles": ["style", "default"],
                                      "title": "As in the source map",
                                      "description": f"MapLibre GL style (version 8) colouring the features by `{src['column']}` with "
                                                     f"the colours of the source WMS layers ({', '.join(src['layers'])}), converted from "
                                                     f"their SLD: {len(src['values'])} values"
                                                     + (f"; {src['other']:,} rows with values the SLD does not list, in grey" if src["other"] else "")
                                                     + ".",
                                      "file:size": tile["source_style"].stat().st_size,
                                      "file:checksum": "1220" + sha256_file(tile["source_style"])}
            assets |= sld_assets
        if cls:  # a column that reads as a short code list: one colour per value, the default style
            shown = ", ".join(f"{v['value']} ({v['rows']:,})" for v in cls["values"])
            assets["style"] = {"href": rel(tile["class_style"], cpath), "type": tiles.STYLE, "roles": ["style", "default"],
                               "title": f"By {cls['column']}",
                               "description": f"MapLibre GL style (version 8) colouring the features by `{cls['column']}`, "
                                              f"one colour per value: {shown}"
                                              + (f"; {cls['other']:,} rows with other values in grey" if cls["other"] else "")
                                              + ". The column was chosen as the one that reads as a short code list.",
                               "file:size": tile["class_style"].stat().st_size,
                               "file:checksum": "1220" + sha256_file(tile["class_style"])}
            assets["style-plain"] = plain
        else:
            assets["style"] = plain
        if src:  # one default style (PTL-VIZ-006): the source map's
            for k in ("style", "style-plain"):
                if k in assets:
                    assets[k]["roles"] = ["style"]
    if geom_bbox and files and thumbnail(files[0][0], folder / "thumbnail.png"):
        t = folder / "thumbnail.png"
        assets["thumbnail"] = {"href": "thumbnail.png", "type": "image/png", "roles": ["thumbnail"],
                               "title": "Thumbnail", "description": "Overview of the features, drawn by terrio.",
                               "file:size": t.stat().st_size, "file:checksum": "1220" + sha256_file(t)}
    for o in overviews.resolve(s, r, folder):  # the source record's own overviews, by reference
        if o["path"]:
            a = {"href": rel(o["path"], cpath), "file:size": o["path"].stat().st_size,
                 "file:checksum": "1220" + sha256_file(o["path"])}
        elif o["url"].startswith("https://"):
            a = {"href": o["url"]}
            if o["size"] is not None:
                a |= {"file:size": o["size"], "file:checksum": "1220" + o["sha256"]}
        else:
            continue  # Portolan wants https for an absolute href: kept in the record only
        assets[o["key"]] = {**a, "type": o["type"], "roles": ["overview"],
                            "title": o["title"] or "Overview (source record)",
                            "description": "Graphic overview chosen by the authors of the source record"
                                           + ("." if o["path"] else ", linked from where they publish it.")}
    if src_record:  # metadata (ISO XML of the source record, D12)
        mpath = folder / "source" / "metadata.xml"
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(src_record["xml"])
        assets["metadata"] = {"href": rel(mpath, cpath), "type": "application/xml", "roles": ["metadata"],
                              "title": f"Source metadata ({src_record['standard']})",
                              "description": f"The source catalogue's record, unchanged ({src_record['source_catalog']}).",
                              "file:size": mpath.stat().st_size, "file:checksum": "1220" + sha256_file(mpath)}
    def own(o: dict) -> bool:  # sources of this collection (a resource may have a COG, a COPC and tables)
        p = (json.loads(o["report"] or "{}") or {}) if isinstance(o["report"], str) else (o["report"] or {})
        p = p.get("copc") or p.get("cog")
        return (p == f"{ns}/{tbl}" or p.startswith(f"{ns}/{tbl}/")) if p else not (rst or pc)
    for i, o in enumerate([] if series else [o for o in lake.dicts(
            con, "SELECT original_href, sha256, media_type, via_url, size, original_name, report FROM lk.meta.sources "
                 "WHERE resource_id = ? ORDER BY fetched_at DESC", [r["id"]]) if own(o)]):
        a = source_asset(s, o, cpath)
        if a:
            assets[f"source-{i + 1}"] = a
    if not rst and not pc:  # rasters and point clouds are not lake tables
        lake_table = f"{ns}.{tbl}"
        assets["ducklake"] = {"href": rel(frozen, cpath), "type": "application/vnd.duckdb", "roles": ["metadata"],
                              "title": "DuckLake catalog",
                              "description": f"Frozen DuckLake catalog: ATTACH 'ducklake:{s.base_url}_lake/current.ducklake' "
                                             f"AS cat (READ_ONLY), then query cat.{lake_table}.",
                              "ducklake:table": lake_table, "ducklake:snapshot_id": snapshot,
                              "file:size": frozen.stat().st_size, "file:checksum": "1220" + sha256_file(frozen)}
    lic = spdx(r["license"])
    links = [{"rel": "root", "href": rel(s.stac / "catalog.json", cpath), "type": "application/json"},
             {"rel": "parent", "href": rel(s.stac / ns / "catalog.json", cpath), "type": "application/json"},
             {"rel": "self", "href": f"{s.base_url}stac/{ns}/{tbl}/collection.json", "type": "application/json"},
             {"rel": "describedby", "href": "./README.md", "type": "text/markdown"},
             {"rel": "agents", "href": "./AGENTS.md", "type": "text/markdown"},
             {"rel": "alternate", "href": rel(s.public / "records" / "items" / f"{lake.path_id(r['id'])}.json", cpath),
              "type": "application/geo+json", "title": "OGC API Records record"}]
    if tile:
        links.append({"rel": "pmtiles", "href": rel(tile["path"], cpath), "type": tiles.PMTILES, "title": "Vector tiles",
                      "pmtiles:layers": tile["layers"]})
    if via:  # landing page (text/html, GeoNetwork content negotiation) + the XML itself
        links.append({"rel": "via", "href": via, "type": "text/html", "title": "Source record"})
        links.append({"rel": "alternate", "href": f"{via}/formatters/xml", "type": "application/xml",
                      "title": f"Source record ({src_record['standard']})"})
    if not lic:
        links.append({"rel": "license", "href": via or f"{s.base_url}records/items/{lake.path_id(r['id'])}.json", "type": "text/html",
                      "title": (r["license"] or "See the source record")[:200]})
    for d in lake.dicts(con, "SELECT kind, href, name FROM lk.meta.distributions WHERE resource_id = ? AND kind IN ('wms', 'wmts')", [r["id"]]):
        links.append({"rel": "wms", "href": d["href"], "type": "image/png", "wms:layers": [d["name"]]} if d["kind"] == "wms"
                     else {"rel": "wmts", "href": d["href"], "wmts:layer": d["name"]})
    for (parent,) in lake.rows(con, "SELECT dst FROM lk.meta.relations WHERE src = ? AND rel = 'isPartOf'", [r["id"]]):
        links.append({"rel": "related", "href": rel(s.public / "records" / "items" / f"{lake.path_id(parent)}.json", cpath),
                      "type": "application/geo+json", "title": "Parent series"})
    links += [{"rel": "item", "href": f"./{it['id']}/{it['id']}.json", "type": "application/geo+json",
               "title": it["properties"].get("title")} for it in items]
    providers = [{"name": r["publisher"], "roles": ["producer", "licensor"]}] if r["publisher"] else []
    providers.append({"name": s.host_name, "roles": ["host"], "url": s.base_url})
    coll = {
        "type": "Collection", "stac_version": STAC_VERSION,
        "stac_extensions": [EXT["portolan"], *([EXT["raster"], EXT["proj"], EXT["render"]] if rst else
                                                [EXT["pointcloud"], EXT["proj"]] if pc else
                                                [EXT["table"], *([EXT["vector"]] if geom_types else [])]),
                            EXT["file"], EXT["themes"],
                            *([EXT["wml"]] if any(l["rel"] in ("xyz", "wms", "wmts", "tilejson", "pmtiles") for l in links) else [])],
        "id": tbl, "title": title, "description": text(r["description"]) or text(r["title"]),
        "keywords": r["keywords"] or [], "license": lic or "other", "providers": providers,
        "extent": {"spatial": {"bbox": [bbox]},
                   "temporal": {"interval": [[_iso(min(x["datetime"] for x in rsts if x["datetime"])),
                                               _iso(max(x["datetime"] for x in rsts if x["datetime"]))]
                                              if series and any(x["datetime"] for x in rsts) else
                                              [_iso(r["temporal_start"]), _iso(r["temporal_end"])]]}},
        **({"item_assets": {"data": {"type": raster.COG, "roles": ["data"], "title": f"{title} (one date)",
                                     "proj:code": rst["crs"],
                                     "bands": [{"data_type": b["data_type"], **({"nodata": b["nodata"]} if b.get("nodata") is not None else {}),
                                                "raster:spatial_resolution": rst["resolution"]} for b in _json(rst["bands"])]}}}
           if series else {}),
        **({"renders": raster_renders(rst)} if rst else {} if pc else {
            "table:columns": [{"name": c["name"], "type": c["type"], **({"description": c["description"]} if c["description"] else {}),
                               **({"concept_scheme": c["concept_scheme"]} if c["concept_scheme"] else {})} for c in cols],
            "table:row_count": next((json.loads(c["stats"]).get("rows") for c in cols if c["type"] != "geometry"), None)}),
        "themes": themes_for(con, r["id"]), "updated": _iso(r["modified"]),
        "chartroom:resource_id": r["id"], "chartroom:uri": r["uri"],
        "assets": assets, "links": links,
    }
    write_json(cpath, coll)
    if pc:
        (folder / "README.md").write_text(pointcloud_readme(r, pc, s, via))
        (folder / "AGENTS.md").write_text(pointcloud_agents_md(r, pc, s))
    elif rst:
        data = items[-1]["assets"]["data"] if series else coll["assets"]["data"]
        (folder / "README.md").write_text(raster_readme(r, rst, data, s, via, items))
        (folder / "AGENTS.md").write_text(raster_agents_md(r, rst, data, s, items))
    else:
        (folder / "README.md").write_text(readme(r, cols, ns, tbl, s, via, title, layers))
        (folder / "AGENTS.md").write_text(agents_md(r, cols, ns, tbl, s))
    return cpath, coll


def themes_all(con) -> dict[str, list[dict]]:
    """resource id → STAC/Records themes (one entry per scheme, concepts by confidence)."""
    out = {}
    for rid, rows in lake.by_resource(con, """
            SELECT t.resource_id, t.scheme, t.concept_uri, coalesce(c.pref_label->>'$.en', c.pref_label->>'$.fr', json_extract_string(c.pref_label, '$.*')[1], t.label, t.concept_uri) AS title, t.source, t.confidence
            FROM lk.meta.tags t LEFT JOIN lk.vocab.concepts c ON c.uri = t.concept_uri
            WHERE t.source <> 'suggested' ORDER BY t.resource_id, t.scheme, t.confidence DESC, t.concept_uri""").items():
        by: dict[str, list] = {}
        for t in rows:
            by.setdefault(t["scheme"], []).append({"id": t["concept_uri"], "title": t["title"], "url": t["concept_uri"],
                                                   "source": t["source"], "confidence": t["confidence"]})
        out[rid] = [{"scheme": k, "concepts": v} for k, v in by.items()]
    return out


def themes_for(con, rid: str) -> list[dict]:
    return themes_all(con).get(rid, [])


def _iso(v) -> str | None:
    return v.isoformat() + "Z" if v else None


def readme(r, cols, ns, tbl, s: Settings, via: str | None = None, title: str | None = None,
           layers: list[dict] = ()) -> str:
    lines = [f"# {title or text(r['title'])}", "", text(r["description"]), "", "## Provenance", "",
             f"Source: {r['publisher'] or 'unknown producer'}" + (f", described by the source record {via}" if via else "") + ".",
             "The data was fetched, converted to Parquet and repaired as recorded in `meta.sources` (see the `source` assets).", ""]
    if len(layers) > 1:
        lines += ["## Layers", "", f"The source publishes {len(layers)} layers with the same columns. They are stacked in this "
                  "one table, and the `source_layer` column names the layer of each row:", "",
                  "| `source_layer` | Geometry | Rows |", "|---|---|---|",
                  *[f"| `{x['layer']}` | {', '.join(x['geometry_types'])} | {x['rows']:,} |" for x in layers], "",
                  *(["Points, lines and polygons share the file: QGIS offers one sublayer per geometry type when it "
                     "opens the GeoParquet."] if len({t.replace("Multi", "") for x in layers for t in x["geometry_types"]}) > 1 else []),
                  "In SQL, filter on `source_layer` (or `ST_GeometryType(geometry)`).", ""]
    lines += ["## Columns", ""]
    if not any(c["description"] for c in cols):
        lines += ["The source provides no column descriptions (mirror): the table below gives names, types and the "
                  "vocabularies the values were matched with.", ""]
    lines += ["| Column | Type | Vocabulary |", "|---|---|---|"]
    lines += [f"| `{c['name']}` | {c['type']} | {c['concept_scheme'] or ''} |" for c in cols]
    lines += ["", "## Query", "", "```sql", "INSTALL ducklake; INSTALL spatial; LOAD spatial;",
              f"ATTACH 'ducklake:{s.base_url}_lake/current.ducklake' AS cat (READ_ONLY);",
              f"SELECT * FROM cat.{ns}.{tbl} LIMIT 10;", "```", "",
              f"Licence: {r['license'] or 'see source record'}", ""]
    return "\n".join(lines)


def agents_md(r, cols, ns, tbl, s: Settings) -> str:
    keys = [c for c in cols if c["concept_scheme"]]
    geom = [c["name"] for c in cols if c["type"] == "geometry"]
    out = [f"# {text(r['title'])}: agent guide", "",
           f"- Table: `{ns}.{tbl}` in the DuckLake `{s.base_url}_lake/current.ducklake` (attach READ_ONLY).",
           f"- Geometry: {', '.join(f'`{g}`' for g in geom) or 'none'}; lon/lat WGS 84 (Parquet GEOMETRY, crs null = OGC:CRS84).",
           "- Vocabularies: `vocab.concepts`, `vocab.concept_closure` (broader, transitive), `vocab.concept_relations`.",
           "- Tags: `meta.tags` (source: harvested | resolved | spatial | spatial_near (within 1 km of a coastal area) | inferred_from_data | suggested)."]
    if keys:
        out += ["", "## Join keys", ""] + [f"- `{c['name']}` → concepts of scheme `{c['concept_scheme']}` "
                                           f"(`vocab.concepts.notation` or label)" for c in keys]
    if geom:
        out += ["", "## Example: which sea areas does it touch?", "", "```sql",
                f"SELECT c.pref_label->>'$.en' AS area, count(*) AS n FROM cat.{ns}.{tbl} d",
                "JOIN cat.vocab.concept_geometries g ON ST_Intersects(d.geometry, g.geometry)",
                "JOIN cat.vocab.concepts c ON c.uri = g.uri AND c.scheme_id = 'iho-sea-areas' GROUP BY ALL;", "```"]
    return "\n".join(out) + "\n"


def raster_readme(r, rst, data: dict, s: Settings, via: str | None = None, items: list | None = None) -> str:
    url = f"{s.base_url}stac/{rst['href']}"
    stats = [b.get("statistics") or {} for b in data["bands"]]
    lines = [f"# {text(r['title'])}", "", text(r["description"]), "", "## Provenance", "",
             f"Source: {r['publisher'] or 'unknown producer'}" + (f", described by the source record {via}" if via else "") + ".",
             "The GeoTIFF was fetched and converted to a Cloud Optimized GeoTIFF by GDAL, as recorded in `meta.sources` "
             "(the original is the `source` asset). Rasters are not lake tables: `meta.rasters` describes them.",
             "", "## Raster", "",
             f"- {rst['width']} × {rst['height']} pixels, resolution {rst['resolution']:g}, coordinate system {rst['crs']} (kept from the source).",
             f"- {len(stats)} band(s): " + "; ".join(f"{b['data_type']}" + (f", {st['minimum']:g} to {st['maximum']:g}" if st else "")
                                                     + (f", nodata {b['nodata']:g}" if b.get("nodata") is not None else "")
                                                     for b, st in zip(data["bands"], stats)) + ".",
             "", "## Read", "",
             *(["## Series", "", f"{len(items)} dates, one STAC item each (`{{item_id}}/{{item_id}}.json`, with its COG "
                "beside it); `items.parquet` lists them for a query by date or footprint:", "",
                *[f"- {it['properties']['datetime'][:10]}: `{it['id']}`" for it in items], "",
                "The links below read the latest date.", ""] if items else []),
             "QGIS: add the `data` asset from the STAC browser panel, or a raster layer from the URL below "
             "(Layer › Add Raster Layer › Protocol: HTTP(S)).", "",
             "```sh", f"gdalinfo /vsicurl/{url}", "```", "", "```python", "import rioxarray",
             f"da = rioxarray.open_rasterio('{url}', overview_level=0)  # reads only the tiles it needs", "```", "",
             f"Licence: {r['license'] or 'see source record'}", ""]
    return "\n".join(lines)


def raster_agents_md(r, rst, data: dict, s: Settings, items: list | None = None) -> str:
    url = f"{s.base_url}stac/{rst['href']}"
    return "\n".join([f"# {text(r['title'])}: agent guide", "",
                      *([f"- Series of {len(items)} dates: query `{s.base_url}stac/{rst['namespace']}/{rst['collection']}/items.parquet` "
                         "with DuckDB (columns id, datetime, geometry, assets) to pick dates; each item has its own COG. "
                         "The example below is the latest date."] if items else []),
                      f"- Raster: Cloud Optimized GeoTIFF `{url}`; read windows and overviews by HTTP range request "
                      "(rioxarray, rasterio, GDAL /vsicurl/). Do not download the whole file.",
                      f"- CRS: {rst['crs']} (native, not lon/lat). Footprint in lon/lat: {_json(rst['bbox'])}.",
                      f"- Bands: {json.dumps(data['bands'])}.",
                      "- Not in the DuckLake: `meta.rasters` (one row per COG) and `meta.resources` describe it in SQL.",
                      "- Tags: `meta.tags` (spatial tags come from the footprint)."]) + "\n"


def pointcloud_readme(r, pc: dict, s: Settings, via: str | None = None) -> str:
    url = f"{s.base_url}stac/{pc['href']}"
    z = _json(pc["z"])
    return "\n".join([
        f"# {text(r['title'])} (point cloud)", "", text(r["description"]), "", "## Provenance", "",
        f"Source: {r['publisher'] or 'unknown producer'}" + (f", described by the source record {via}" if via else "") + ".",
        f"The {pc['files']} LAS/LAZ file(s) were fetched and merged into one Cloud Optimized Point Cloud by untwine, as "
        "recorded in `meta.sources` (the original is the `source` asset). Point clouds are not lake tables: "
        "`meta.pointclouds` describes them.", "", "## Point cloud", "",
        f"- {pc['count']:,} points, about {pc['density']:g} per m² over the bounding box." if pc["density"] else f"- {pc['count']:,} points.",
        f"- Coordinate system {pc['crs']} (kept from the source), scale {_json(pc['scale'])[0]:g}: coordinates are the source's exactly.",
        f"- Heights from {z[0]:g} to {z[1]:g} (outliers included: birds, multipath).",
        f"- LAS {pc['las']}, point format {pc['point_format']}; attributes: "
        + ", ".join(d["name"] for d in _json(pc["schemas"])) + ".",
        "- LAS 1.4 stores the scan angle in 0.006° steps: a LAS 1.2 source's whole degrees come out within 0.003° (5° → 4.998°).",
        "", "## Read", "",
        "QGIS: add the `data` asset from the STAC browser panel (QGIS 4), or Layer › Add Layer › Add Point Cloud Layer "
        "› Protocol: HTTP(S) with the URL below. The 3D map view shows it in relief.", "",
        "```sh", f"pdal info --summary {url}", "```", "",
        "Only the points of an area, without downloading the file:", "",
        "```json", json.dumps([{"type": "readers.copc", "filename": url, "bounds": "([xmin, xmax], [ymin, ymax])"},
                               {"type": "writers.las", "filename": "area.laz"}]), "```", "",
        "In a web page: https://viewer.copc.io/?copc=" + url, "",
        f"Licence: {r['license'] or 'see source record'}", ""])


def pointcloud_agents_md(r, pc: dict, s: Settings) -> str:
    url = f"{s.base_url}stac/{pc['href']}"
    return "\n".join([f"# {text(r['title'])} (point cloud): agent guide", "",
                      f"- Point cloud: COPC `{url}` ({pc['count']:,} points, {(s.stac / pc['href']).stat().st_size / 1e6:.0f} MB). "
                      "Read an area or a level of detail by HTTP range request (PDAL readers.copc with bounds or resolution, "
                      "laspy with lazrs, QGIS). Do not download the whole file.",
                      f"- CRS: {pc['crs']} (native, not lon/lat). Footprint in lon/lat: {_json(pc['bbox'])}.",
                      f"- Attributes: {', '.join(d['name'] for d in _json(pc['schemas']))}.",
                      "- Not in the DuckLake: `meta.pointclouds` and `meta.resources` describe it in SQL."]) + "\n"


def namespace_catalogs(s: Settings, colls: dict[str, list[tuple[Path, dict]]], groups: dict[str, dict]) -> None:
    for ns, items in colls.items():
        p = s.stac / ns / "catalog.json"
        g = groups.get(ns) or {"title": ns.upper()}
        title = g["title"]
        n_raster = sum(1 for _, c in items if "renders" in c)
        n_table = len(items) - n_raster
        where = " ".join(filter(None, [
            f"{n_table} of them are tables of the DuckLake schema `{ns}`." if n_table else "",
            f"{n_raster} are rasters (Cloud Optimized GeoTIFF), described in `meta.rasters`." if n_raster else ""]))
        about = "\n\n".join(filter(None, [g.get("description") if g.get("description") != title else None,
                                           f"Website: <{g['website']}>" if g.get("website") else None]))
        (p.parent / "README.md").write_text(f"# {title}\n\n" + (f"{about}\n\n" if about else "")
                                            + f"Namespace `{ns}`: the collections whose owning group is `{ns}` (D18). {where}\n")
        (p.parent / "AGENTS.md").write_text(f"# {title}: agent guide\n\n"
                                            + (f"- SQL schema `{ns}` in `{s.base_url}_lake/current.ducklake`: one table per "
                                               "vector or tabular child collection.\n" if n_table else "")
                                            + ("- Raster child collections: one COG each (`data` asset), read by HTTP range "
                                               "request; `meta.rasters` lists them in SQL.\n" if n_raster else ""))
        updated = max((c.get("updated") or "" for _, c in items), default="") or None
        write_json(p, {"type": "Catalog", "stac_version": STAC_VERSION, "stac_extensions": [EXT["portolan"]], "id": ns, "title": title,
                       "updated": updated,
                       "description": f"Collections owned by the group {title} (namespace `{ns}`, D18)."
                                      + (f" {g['description'].rstrip('.')}." if g.get("description") and g["description"] != title else ""),
                       "links": [{"rel": "root", "href": "../catalog.json", "type": "application/json"},
                                 {"rel": "parent", "href": "../catalog.json", "type": "application/json"},
                                 {"rel": "self", "href": f"{s.base_url}stac/{ns}/catalog.json", "type": "application/json"},
                                 {"rel": "describedby", "href": "./README.md", "type": "text/markdown"},
                                 {"rel": "agents", "href": "./AGENTS.md", "type": "text/markdown"}]
                                + [{"rel": "child", "href": rel(cp, p), "type": "application/json", "title": c["title"]} for cp, c in items]})


# ── views (portals) ───────────────────────────────────────────────────────────

def views(con, s: Settings, coll_paths: dict[str, list[Path]]) -> list[dict]:
    out = []
    shutil.rmtree(s.public / "views", ignore_errors=True)
    for cat in lake.dicts(con, """SELECT id, kind, title, description, branding, source_filter,
                                         coalesce(title->>'$.en', title->>'$.fr', title->>'$.und', id) AS facet
                                  FROM lk.meta.catalogues ORDER BY id"""):
        vid = cat["id"].split("/")[-1]
        members = lake.dicts(con, """
            SELECT DISTINCT r.id, r.title, m.source FROM lk.meta.catalogue_closure cc
            JOIN lk.meta.membership m ON m.catalogue_id = cc.catalogue_id
            JOIN lk.meta.resources r ON r.id = m.resource_id WHERE cc.ancestor_id = ? ORDER BY r.id""", [cat["id"]])
        p = s.public / "views" / vid / "catalog.json"
        links = [{"rel": "self", "href": f"{s.base_url}views/{vid}/catalog.json", "type": "application/json"},
                 {"rel": "root", "href": "catalog.json", "type": "application/json"}]
        links += [{"rel": "child", "href": rel(cp, p), "type": "application/json", "title": text(m["title"])}
                  for m in members for cp in coll_paths.get(m["id"], [])]
        links += [{"rel": "related", "href": rel(s.public / "records" / "items" / f"{lake.path_id(m['id'])}.json", p),
                   "type": "application/geo+json", "title": text(m["title"])} for m in members]
        vtitle = text(cat["title"]) or vid
        if vtitle == vid:
            vtitle = vid.replace("_", " ").capitalize()
        write_json(p, {"type": "Catalog", "stac_version": STAC_VERSION, "id": vid, "title": vtitle,
                       "description": (text(cat["description"]) + "\n\n" if cat["description"] else "")
                                      + f"View `{vid}` ({cat['kind']}): {len(members)} resources. Source filter: {cat['source_filter']}",
                       "links": links})
        out.append({"id": vid, "title": vtitle, "kind": cat["kind"], "resources": len(members),
                    "href": f"views/{vid}/catalog.json", "branding": json.loads(cat["branding"]) if cat["branding"] else None,
                    "description": text(cat["description"]) or None,
                    "search": f"search.html?{urlencode({'f': 'catalogue:' + cat['facet']})}"})
    write_json(s.public / "views" / "index.json", {"views": out})
    return out


# ── OGC API Records ───────────────────────────────────────────────────────────

def records(con, s: Settings, coll_paths: dict[str, list[Path]]) -> int:
    shutil.rmtree(s.public / "records", ignore_errors=True)
    rs = lake.dicts(con, "SELECT * FROM lk.meta.resources ORDER BY id")
    # everything the records need, read once (one query per table, not per record)
    dists = lake.by_resource(con, "SELECT * FROM lk.meta.distributions WHERE kind NOT IN ('internal') ORDER BY resource_id, rowid")
    src_cats = dict(lake.rows(con, "SELECT resource_id, any_value(source_catalog) FROM lk.meta.source_records GROUP BY 1"))
    related = lake.related_all(con)
    themes = themes_all(con)
    cats_of = {rid: [x["catalogue_id"] for x in v] for rid, v in lake.by_resource(
        con, "SELECT DISTINCT resource_id, catalogue_id FROM lk.meta.membership ORDER BY resource_id, catalogue_id").items()}
    for r in rs:
        p = s.public / "records" / "items" / f"{lake.path_id(r['id'])}.json"
        geom = None
        if r["xmin"] is not None:
            x0, y0, x1, y1 = r["xmin"], r["ymin"], r["xmax"], r["ymax"]
            geom = {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}
        links = [{"rel": "self", "href": f"{s.base_url}records/items/{lake.path_id(r['id'])}.json", "type": "application/geo+json"},
                 {"rel": "collection", "href": "../catalog.json", "type": "application/json"}]
        if r["id"] in coll_paths:
            links += [{"rel": "describes", "href": rel(cp, p), "type": "application/json",
                       "title": f"STAC collection ({cp.parent.name})" if len(coll_paths[r["id"]]) > 1 else "STAC collection"}
                      for cp in coll_paths[r["id"]]]
        links += [{"rel": "enclosure" if d["kind"] == "download" else "related", "href": d["href"], "title": d["name"] or d["kind"],
                   "protocol": d["protocol"]} for d in dists.get(r["id"], [])]
        src_cat = src_cats.get(r["id"])
        for x in related.get(r["id"], []):
            if x["known"]:
                href, kind = f"{s.base_url}records/items/{lake.path_id(x['target'])}.json", "application/geo+json"
            elif x["doi"]:
                href, kind = f"https://doi.org/{x['target']}", "text/html"
            elif src_cat:
                href, kind = f"{src_cat}/srv/api/records/{quote(x['target'], safe='')}", "text/html"
            else:
                continue
            links.append({"rel": "cite-as" if x["doi"] and x["rel"] == "crossReference" else "related", "href": href,
                          "type": kind, "title": f"{x['label']}: {x['title'] or x['target']}"})
        if r["id"] in coll_paths and (coll_paths[r["id"]][0].parent / "thumbnail.png").exists():
            links.append({"rel": "preview", "href": rel(coll_paths[r["id"]][0].parent / "thumbnail.png", p), "type": "image/png",
                          "title": "Thumbnail drawn from the data"})
        links += [{"rel": "preview", "href": o["url"], "type": o["type"], "title": o["title"] or "Overview (source record)"}
                  for o in overviews.resolve(s, r, coll_paths[r["id"]][0].parent if r["id"] in coll_paths else None)]
        cats = cats_of.get(r["id"], [])
        write_json(p, {
            "id": r["id"], "type": "Feature", "geometry": geom,
            "conformsTo": ["http://www.opengis.net/spec/ogcapi-records-1/1.0/req/record-core"],
            "time": {"interval": [_iso(r["temporal_start"]) or "..", _iso(r["temporal_end"]) or ".."]} if r["temporal_start"] else None,
            "properties": {"type": r["type"], "title": text(r["title"]), "description": text(r["description"]),
                           "keywords": r["keywords"] or [], "themes": themes.get(r["id"], []),
                           "contacts": json.loads(r["contacts"]) if r["contacts"] else [],
                           "license": r["license"], "rights": r["access_rights"], "updated": _iso(r["modified"]),
                           "catalogues": cats, "uri": r["uri"],
                           "ducklake:table": r["lake_table"]},
            "links": links})
    write_json(s.public / "records" / "catalog.json", {
        "id": "records", "type": "Collection", "itemType": "record", "title": "All resources",
        "description": "OGC API Records crawlable catalogue: every resource type (D4).",
        "conformsTo": ["http://www.opengis.net/spec/ogcapi-records-1/1.0/req/crawlable-catalog"],
        "links": [{"rel": "item", "href": f"items/{lake.path_id(r['id'])}.json", "type": "application/geo+json", "title": text(r["title"])} for r in rs]})
    return len(rs)


# ── index exports + html ──────────────────────────────────────────────────────

def index_exports(con, s: Settings) -> None:
    d = s.public / "_index"
    d.mkdir(parents=True, exist_ok=True)
    for name, sql in {
        "resources": "SELECT * FROM lk.meta.resources",
        "tags": "SELECT * FROM lk.meta.tags",
        "membership": "SELECT * FROM lk.meta.membership",
        "concepts": "SELECT * FROM lk.vocab.concepts",
        "concept_closure": "SELECT * FROM lk.vocab.concept_closure",
        "value_index": "SELECT * FROM lk.idx.value_index",
    }.items():
        con.execute(f"COPY ({sql}) TO '{d / (name + '.parquet')}' (FORMAT parquet, COMPRESSION zstd)")


def qgis_files(con, s: Settings) -> str:
    """The files a QGIS user needs to open the lake through GDAL's ADBC driver (DuckDB underneath).

    GDAL 3.12 lists the tables of a DuckDB file only, and recognises DuckDB files written in the
    v1.0.0 storage format only: chartroom.duckdb is that empty file. The prelude attaches the
    frozen lake and sets a search path, so that every table opens by its plain name.
    """
    db = s.public / "_lake" / "chartroom.duckdb"
    if not db.exists():  # written once: an empty file, whose checksum then stays stable
        c = duckdb.connect()
        c.execute(f"ATTACH '{db}' AS q (STORAGE_VERSION 'v1.0.0')")
        c.close()
    schemas = [r[0] for r in lake.rows(con, "SELECT DISTINCT schema_name FROM duckdb_tables() WHERE database_name = 'lk' ORDER BY 1")]
    prelude = (f"ATTACH 'ducklake:{s.base_url}_lake/current.ducklake' AS cat (READ_ONLY); "
               f"SET search_path = '{','.join('cat.' + x for x in schemas)}'")
    (s.public / "_lake" / "qgis-prelude.txt").write_text(prelude + "\n")
    return prelude


HOME_METADATA_ROWS = 30  # metadata-only records listed on the home page, latest first


def index_html(con, s: Settings, view_list: list[dict], colls: dict[str, list[tuple[Path, dict]]], snapshot: int,
               prelude: str = "", coll_paths: dict[str, list[Path]] | None = None) -> None:
    e = html.escape
    fs = search.facets(con)
    res = lake.dicts(con, "SELECT * FROM lk.meta.resources")
    res.sort(key=lambda r: (not fs.get(r["id"], {}).get("format"), text(r["title"]).casefold()))
    lake_tables = lake.rows(con, """
        SELECT count(*) FILTER (WHERE d.schema_name NOT IN ('meta', 'vocab', 'idx')),
               count(*) FILTER (WHERE d.schema_name NOT IN ('meta', 'vocab', 'idx') AND EXISTS (
                   SELECT 1 FROM duckdb_columns() c WHERE c.database_name = 'lk' AND c.schema_name = d.schema_name
                   AND c.table_name = d.table_name AND c.data_type LIKE 'GEOMETRY%'))
        FROM duckdb_tables() d WHERE d.database_name = 'lk'""")[0]
    n_rst, n_pc = (lake.rows(con, f"SELECT count(DISTINCT collection) FROM lk.meta.{t}")[0][0] for t in ("rasters", "pointclouds"))
    size = sum(f.stat().st_size for f in s.stac.rglob("*") if f.is_file() and f.suffix in (".parquet", ".tif", ".laz")) / 1e9
    n_coll = sum(len(v) for v in colls.values())
    stats = [(len(res), "resources"), (sum(1 for r in res if fs.get(r["id"], {}).get("format")), "with data"),
             (n_coll, "STAC collections"), (lake_tables[0], f"lake tables ({lake_tables[1]} with geometry)"),
             (n_rst + n_pc, f"rasters and point clouds"), (f"{size:.1f} GB", "published data")]
    hero = (f"<section class='border-b border-slate-200 bg-gradient-to-b from-brand-50 to-white'><div class='container-page py-12'>"
            f"<h1 class='text-4xl'>{e(s.host_name)}</h1>"
            "<p class='mt-3 max-w-3xl text-lg text-slate-600'>Datasets, series, services, software and vocabularies imported from "
            "Sextant, published as static files: search them on their metadata and on the values inside them, browse them on a map, "
            "query them together in SQL.</p>"
            "<form class='mt-6 flex max-w-2xl gap-2' action='search.html' role='search'><input class='input py-2.5' name='q' type='search' "
            "placeholder='Search datasets, ships, places, values…' aria-label='Search'><button class='btn px-5'>Search</button></form>"
            "<div class='mt-8 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6'>"
            + "".join(f"<div class='stat'><b>{v}</b><span>{e(l)}</span></div>" for v, l in stats) + "</div></div></section>")
    cards = [("search.html", "Search", "Full text with filters by type, format, ship, cruise, sea area, group…"),
             ("browser/", "Browser", "The Portolan STAC browser: collections on a map, assets, metadata."),
             ("sql.html", "SQL console", "DuckDB in your browser on the whole lake: joins across datasets and vocabularies."),
             ("portals.html", "Portals", f"{len(view_list)} portals and catalogues from Sextant, each with its resources."),
             ("access.html", "Data access", "DuckDB, Python, QGIS, STAC and OGC API Records endpoints.")]
    body = ["<div class='grid gap-4 sm:grid-cols-2 lg:grid-cols-5'>"
            + "".join(f"<a class='card' href='{h}'><h3 class='text-base text-brand-700'>{t} →</h3>"
                      f"<p class='mt-1 text-sm text-slate-500'>{d}</p></a>" for h, t, d in cards) + "</div>"]
    rows = []
    # the home page lists every resource with data, then the latest metadata-only records: the full list is
    # the search page (a row per resource made the page 15 MB at Sextant's size)
    with_data = [r for r in res if fs.get(r["id"], {}).get("format")]
    meta_only = sorted((r for r in res if not fs.get(r["id"], {}).get("format")),
                       key=lambda r: (r["modified"] is not None, r["modified"] or 0, r["id"]), reverse=True)
    shown = with_data + meta_only[:HOME_METADATA_ROWS]
    for r in shown:
        f = fs.get(r["id"], {})
        tags = sorted(f.get("ship", [])) + sorted(f.get("sea area", []))
        # the source record's overview first, else the thumbnail drawn from the data (as on the search cards)
        img = (search.images(s, r, ((coll_paths or {}).get(r["id"]) or [None])[0]) or [None])[0]
        thumb = (f"<img class='h-12 w-16 rounded-md border border-slate-200 bg-slate-50 object-cover' src='{e(img[0])}' "
                 f"alt='' title='{e(img[1])}' loading='lazy'>" if img else "<div class='h-12 w-16 rounded-md bg-slate-100'></div>")
        rows.append(f"<tr class='hover:bg-slate-50'><td class='w-20'><a href='r/{lake.path_id(r['id'])}.html' tabindex='-1'>{thumb}</a></td>"
                    f"<td><a class='font-medium' href='r/{lake.path_id(r['id'])}.html'>{e(text(r['title']))}</a>"
                    f"<div class='mt-0.5 text-xs text-slate-500'>{e(r['publisher'] or '')}</div></td>"
                    f"<td>{''.join(f'<span class=badge>{e(t)}</span>' for t in f.get('type', []))}</td>"
                    f"<td><div class='flex flex-wrap gap-1'>{''.join(f'<span class=badge-grey>{e(t)}</span>' for t in sorted(f.get('format', []))) or '<span class=text-slate-400>metadata</span>'}</div></td>"
                    f"<td><div class='flex flex-wrap gap-1'>{''.join(f'<span class=tag>{e(t)}</span>' for t in tags[:5])}"
                    f"{f'<span class=tag>+{len(tags) - 5}</span>' if len(tags) > 5 else ''}</div></td></tr>")
    more = len(res) - len(shown)
    note = (f"<p class='mt-1 text-sm text-slate-500'>{len(with_data)} resources with data, then the "
            f"{min(len(meta_only), HOME_METADATA_ROWS)} most recently updated metadata records. "
            f"<a href='search.html'>All {len(res):,} resources in search →</a></p>" if more > 0 else "")
    body.append(f"<h2 class='section-title'>Resources</h2>{note}<div class='table-wrap'><table><thead><tr><th><span class='sr-only'>Overview</span></th><th>Title</th><th>Type</th>"
                f"<th>Data</th><th>Ships and sea areas</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>")
    (s.public / "index.html").write_text(site.layout(s, s.host_name, "".join(body), before_main=hero))
    access_html(s, view_list, snapshot, prelude)
    portals_html(s, view_list)


def access_html(s: Settings, view_list: list[dict], snapshot: int, prelude: str = "") -> None:
    """access.html: how to reach the data from DuckDB, QGIS and other clients, the endpoints and the views."""
    e = html.escape
    body = ["<h1 class='text-3xl'>Data access</h1><p class='mt-2 max-w-3xl text-slate-600'>Everything here is a static file: "
            "query the lake from DuckDB or QGIS, or read the STAC catalogue and OGC API Records from any client.</p>"]
    attach = f"INSTALL ducklake; INSTALL spatial; LOAD spatial;\nATTACH 'ducklake:{s.base_url}_lake/current.ducklake' AS cat (READ_ONLY);\nSELECT * FROM cat.meta.resources;"
    python = f"""# pip install duckdb geopandas
import duckdb
import geopandas as gpd

con = duckdb.connect()
for ext in ("ducklake", "spatial", "httpfs"):
    con.install_extension(ext)
    con.load_extension(ext)
con.execute("ATTACH 'ducklake:{s.base_url}_lake/current.ducklake' AS cat (READ_ONLY)")

# the catalogue's own tables: every resource, as a pandas DataFrame
resources = con.sql("SELECT id, title->>'en' AS title, type FROM cat.meta.resources").df()

# seaports within about 1 km of the Bay of Biscay (IHO sea area), as a GeoDataFrame
query = \"\"\"
    SELECT DISTINCT p.Name, p.LOCODE, p.Status, p.geometry
    FROM cat.sih.worldwide_list_of_seaports_version_2021 p
    JOIN cat.vocab.concept_tiles g ON g.scheme_id = 'iho-sea-areas' AND ST_DWithin(p.geometry, g.geometry, 0.01)
    JOIN cat.vocab.concepts k ON k.uri = g.uri
    WHERE k.pref_label->>'en' = 'Bay of Biscay'
\"\"\"
ports = gpd.GeoDataFrame.from_arrow(con.sql(query).arrow()).set_crs(4326)  # geometries come as GeoArrow
"""
    endpoints = [("stac/catalog.json", "STAC catalogue (Portolan profile)", "one collection per dataset, by owning group"),
                 ("records/catalog.json", "OGC API Records", "every resource: datasets, series, software, metadata-only records"),
                 ("views/index.json", "Views", f"{len(view_list)} portals and catalogues, beside the STAC tree (see Portals)"),
                 ("_lake/current.ducklake", "Frozen DuckLake", f"snapshot {snapshot}, read-only, over HTTP")]
    body.append(
        "<div class='mt-8 grid gap-6 lg:grid-cols-2'><div><h2 id='duckdb' class='scroll-mt-20 text-lg'>DuckDB (2.0 or later)</h2>"
        f"<p class='mt-1 text-sm text-slate-500'>Attach the lake and query any table, vocabulary or catalogue table.</p><pre class='mt-3'><code>{e(attach)}</code></pre></div>"
        "<div><h2 id='endpoints' class='scroll-mt-20 text-lg'>Endpoints</h2><ul class='mt-2 divide-y divide-slate-100 text-sm'>"
        + "".join(f"<li class='py-2'><a class='font-medium' href='{h}'>{t}</a><div class='text-xs text-slate-500'>{d}</div></li>" for h, t, d in endpoints)
        + "</ul></div></div>"
        "<h2 id='python' class='section-title scroll-mt-20'>Python</h2><p class='mt-1 text-sm text-slate-500'>The same lake from DuckDB's Python "
        "package: any query as a pandas DataFrame, or as a GeoPandas GeoDataFrame when it returns geometries.</p>"
        f"<pre class='mt-3 max-w-4xl'><code>{e(python)}</code></pre>"
        "<h2 id='qgis' class='section-title scroll-mt-20'>QGIS: every lake table as a layer</h2>"
        "<div class='mt-3 max-w-4xl space-y-3 text-sm'><p>Needs <code>libduckdb.so</code> (DuckDB 2.0.1) where GDAL finds it. In QGIS: Layer › Add Layer › "
        "Add Vector Layer, choose <a href='_lake/chartroom.duckdb'>chartroom.duckdb</a> (an empty DuckDB file, downloaded once), and set the open "
        f"option <code>PRELUDE_STATEMENTS</code> to (<a href='_lake/qgis-prelude.txt'>as text</a>):</p><pre><code>{e(prelude)}</code></pre>"
        "<p>Every lake table is then a layer (set EPSG:4326 on the geometry layers: the lake keeps no CRS). Rasters (COG) and point clouds "
        "(COPC): add them from the STAC panel or by URL.</p></div>")
    (s.public / "access.html").write_text(site.layout(s, f"Data access · {s.host_name}", "".join(body), active="access"))


def portals_html(s: Settings, view_list: list[dict]) -> None:
    """portals.html: the views (Sextant's portals and catalogues), each with its resources in search and its JSON.

    Views are selections of resources beside the STAC tree, which keeps one place per dataset (its owning
    group): a resource may sit in several views."""
    e = html.escape
    portals = sorted((v for v in view_list if v["kind"] == "portal"), key=lambda v: v["title"].casefold())
    cats = sorted((v for v in view_list if v["kind"] != "portal"), key=lambda v: v["title"].casefold())

    def links(v: dict) -> str:
        return (f"<a href='{e(v['search'])}'>{v['resources']} resource{'s' if v['resources'] != 1 else ''} →</a>"
                f"<a class='text-slate-500' href='{e(v['href'])}'>JSON</a>")

    def card(v: dict) -> str:
        logo = (f"<img class='h-8 w-8 shrink-0 rounded object-contain' src='{e(v['branding']['logo'])}' alt='' loading='lazy'>"
                if (v.get("branding") or {}).get("logo") else "")
        desc = (f"<p class='mt-1 line-clamp-2 text-sm text-slate-500' title='{e(v['description'])}'>{e(v['description'])}</p>"
                if v.get("description") else "")
        return (f"<div class='card flex flex-col' data-name='{e(v['title'].casefold())} {e(v['id'].casefold())}'>"
                f"<div class='flex items-start gap-3'>{logo}<h3 class='text-base text-brand-900'>{e(v['title'])}</h3></div>{desc}"
                f"<div class='mt-auto flex gap-4 pt-3 text-sm'>{links(v)}</div></div>")

    rows = "".join(f"<tr data-name='{e(v['title'].casefold())} {e(v['id'].casefold())}'><td><span class='font-medium'>{e(v['title'])}</span>"
                   + (f"<div class='line-clamp-1 text-xs text-slate-500' title='{e(v['description'])}'>{e(v['description'])}</div>"
                      if v.get("description") else "")
                   + f"</td><td class='whitespace-nowrap text-right'><a href='{e(v['search'])}'>{v['resources']} →</a></td>"
                   f"<td class='text-right'><a class='text-slate-500' href='{e(v['href'])}'>JSON</a></td></tr>" for v in cats)
    body = ("<h1 class='text-3xl'>Portals</h1><p class='mt-2 max-w-3xl text-slate-600'>Selections of resources made in the source "
            "catalogue: Sextant's portals (each with its own site there) and the catalogues of its groups. A resource can belong "
            "to several of them. They sit beside the STAC tree, where each dataset has one place under the group that owns it "
            f"(<a href='views/index.json'>views/index.json</a>).</p>"
            "<input id='portal-filter' class='input mt-6 max-w-md' type='search' placeholder='Filter by name…' aria-label='Filter portals and catalogues'>"
            f"<h2 class='section-title'>Portals <span class='badge-grey'>{len(portals)}</span></h2>"
            "<div class='mt-3 grid gap-4 sm:grid-cols-2 lg:grid-cols-3'>" + "".join(card(v) for v in portals) + "</div>"
            f"<h2 class='section-title'>Catalogues <span class='badge-grey'>{len(cats)}</span></h2>"
            "<div class='table-wrap mt-3'><table><thead><tr><th>Catalogue</th><th class='text-right'>Resources</th><th><span class='sr-only'>JSON</span></th>"
            f"</tr></thead><tbody>{rows}</tbody></table></div>"
            "<script>document.getElementById('portal-filter').addEventListener('input', (ev) => { const q = ev.target.value.trim().toLowerCase();"
            " document.querySelectorAll('[data-name]').forEach((el) => { el.hidden = q && !el.dataset.name.includes(q); }); });</script>")
    (s.public / "portals.html").write_text(site.layout(s, f"Portals · {s.host_name}", body, active="portals"))


# ── 4. freeze ─────────────────────────────────────────────────────────────────

def sweep(s: Settings, log=print) -> None:
    """Delete the lake's data files that nothing references any more.

    A file is kept while the authoring catalog or any published frozen release names it, in its
    current state or its history. DuckLake's own cleanup is not used: it would also delete files
    that an older frozen release still reads, and its orphan cleanup would delete everything else
    in the collection folders (R4). Only files named ducklake-*.parquet are considered.
    """
    con = duckdb.connect()
    keep: set[str] = set()
    cats = [s.catalog_file, s.public / "_lake" / "current.ducklake", *sorted((s.public / "_lake" / "releases").glob("*.ducklake"))]
    for i, cat in enumerate(c for c in cats if c.exists()):
        con.execute(f"ATTACH '{cat}' AS c{i} (READ_ONLY)")
        for t in ("ducklake_data_file", "ducklake_delete_file"):
            keep |= {Path(p).name for (p,) in con.execute(f"SELECT path FROM c{i}.{t}").fetchall()}
        con.execute(f"DETACH c{i}")
    con.close()
    gone = [f for f in s.stac.rglob("ducklake-*.parquet") if f.name not in keep]
    size = sum(f.stat().st_size for f in gone)
    for f in gone:
        f.unlink()
    log(f"  swept {len(gone)} unreferenced lake files ({size / 1e6:.1f} MB)")


def prune_collections(s: Settings, current: set[Path], log=print) -> None:
    """Remove the folders of collections no longer generated (a table renamed or dropped, a raster
    re-imported under another name): their metadata goes; lake files that an older frozen release
    still reads stay until the sweep lets them go, and the folder goes once empty."""
    n = 0
    for ns in (d for d in s.stac.iterdir() if d.is_dir() and d.name not in ("meta", "vocab", "idx")):
        for d in (x for x in ns.iterdir() if x.is_dir()):
            if d in current:
                continue
            for f in sorted(d.rglob("*"), reverse=True):
                if f.is_file() and not f.name.startswith("ducklake-"):
                    f.unlink()
                elif f.is_dir() and not any(f.iterdir()):
                    f.rmdir()
            if not any(d.iterdir()):
                d.rmdir()
            n += 1
    if n:
        log(f"  pruned {n} stale collection folder(s)")


def freeze(s: Settings, log=print) -> Path:
    """Copy the catalog file and point its DATA_PATH to the public URL (relative paths are kept)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rel_dir = s.public / "_lake" / "releases"
    rel_dir.mkdir(parents=True, exist_ok=True)
    frozen = rel_dir / f"{stamp}.ducklake"
    # Re-written in an older storage format, so that the DuckDB releases users have (and
    # DuckDB-WASM, which lags behind) can read it.
    con = duckdb.connect()
    con.execute(f"ATTACH '{s.catalog_file}' AS src (READ_ONLY)")
    con.execute(f"ATTACH '{frozen}' AS dst (STORAGE_VERSION '{FROZEN_STORAGE_VERSION}')")
    con.execute("COPY FROM DATABASE src TO dst")
    con.execute("UPDATE dst.ducklake_metadata SET value = ? WHERE key = 'data_path'", [s.base_url + "stac/"])
    con.execute("DETACH dst")
    con.close()
    current = s.public / "_lake" / "current.ducklake"
    shutil.copy2(frozen, current)
    log(f"  frozen: {frozen.relative_to(s.public)} (DATA_PATH {s.base_url}stac/)")
    return current


# ── orchestration ─────────────────────────────────────────────────────────────

def run(s: Settings = SETTINGS, log=print) -> None:
    import time
    laps: list[tuple[str, float]] = []
    t0 = [time.monotonic()]

    def lap(name: str) -> None:  # step durations, printed at the end (scale tests: PLAN-sextant-clone.md)
        now = time.monotonic()
        laps.append((name, now - t0[0]))
        t0[0] = now

    con = lake.connect(s)
    log("compact"); compact(con, log)
    log("derive"); derive.run(con, log)
    lap("compact + derive")
    compact(con, lambda *_: None)
    snapshot = lake.current_snapshot(con)
    con.close()  # checkpoint the catalog before freezing it
    log("freeze"); frozen = freeze(s, log)  # first, so that the STAC can carry its checksum
    lap("compact + freeze")
    con = lake.connect(s, read_only=True)
    log("generate")
    gn_records = {r["resource_id"]: r for r in lake.dicts(con, "SELECT resource_id, source_catalog, standard, xml FROM lk.meta.source_records")}
    colls: dict[str, list[tuple[Path, dict]]] = {}
    coll_paths: dict[str, list[Path]] = {}
    tables = lake.resource_tables(con)
    n_tables = {rid: sum(1 for t in tables if t[0] == rid) for rid, _, _ in tables}
    for rid, lake_table, table_title in tables:
        r = lake.dicts(con, "SELECT * FROM lk.meta.resources WHERE id = ?", [rid])[0]
        cp, c = collection_for(con, s, r, snapshot, gn_records, frozen, table=lake_table, table_title=table_title,
                               n_tables=n_tables[rid])
        colls.setdefault(lake_table.split(".")[0], []).append((cp, c))
        # the main table first: views and records point to it, then to the others
        coll_paths.setdefault(rid, []).insert(0 if lake_table == r["lake_table"] else len(coll_paths.get(rid, [])), cp)
    by_resource: dict[str, list[dict]] = {}
    for rst in lake.dicts(con, "SELECT * FROM lk.meta.rasters ORDER BY collection, datetime, item_id"):
        by_resource.setdefault(rst["resource_id"], []).append(rst)
    for rid, rsts in by_resource.items():
        r = lake.dicts(con, "SELECT * FROM lk.meta.resources WHERE id = ?", [rid])[0]
        cp, c = collection_for(con, s, r, snapshot, gn_records, frozen, rsts)
        colls.setdefault(rsts[0]["namespace"], []).append((cp, c))
        coll_paths.setdefault(rid, []).append(cp)
    for pc in lake.dicts(con, "SELECT * FROM lk.meta.pointclouds ORDER BY collection"):
        r = lake.dicts(con, "SELECT * FROM lk.meta.resources WHERE id = ?", [pc["resource_id"]])[0]
        cp, c = collection_for(con, s, r, snapshot, gn_records, frozen, pc=pc)
        colls.setdefault(pc["namespace"], []).append((cp, c))
        coll_paths.setdefault(pc["resource_id"], []).append(cp)
    groups = lake.namespaces(con)
    namespace_catalogs(s, colls, groups)
    lap("collections")
    vlist = views(con, s, coll_paths)
    lap("views")
    n_rec = records(con, s, coll_paths)
    lap("records")
    index_exports(con, s)
    via = {rid: f"{g['source_catalog']}/srv/api/records/{quote(rid, safe='')}" for rid, g in gn_records.items()}
    log(f"  search index: {search.build(con, s, coll_paths, via)} records"); search.write_pages(s)
    lap("search index + pages")
    index_html(con, s, vlist, colls, snapshot, qgis_files(con, s), coll_paths)
    lap("home page")
    con.close()
    search.browser(s, log)
    sweep(s, log)
    prune_collections(s, {cp.parent for v in colls.values() for cp, _ in v}, log)
    lap("browser + sweep")
    log("  step times: " + ", ".join(f"{n} {t:.0f} s" for n, t in laps))
    site.render_static(s, "sql.html")
    log(f"  {sum(len(v) for v in colls.values())} collections ({len(coll_paths)} resources) in {len(colls)} namespaces, {len(vlist)} views, {n_rec} records")
    # root of the Portolan catalogue, written last (commit point)
    (s.stac / "README.md").write_text(
        "# " + s.host_name + "\n\nCanonical tree of the catalogue: one catalog per namespace (owning group), one collection per "
        "dataset, each collection exactly once (D17).\n\nOther entry points, beside this tree: `../views/index.json` "
        "(portals), `../records/catalog.json` (every resource, OGC API Records), `../_lake/current.ducklake` (SQL).\n")
    (s.stac / "AGENTS.md").write_text(
        "# " + s.host_name + ": agent guide\n\n- SQL: `ATTACH 'ducklake:" + s.base_url + "_lake/current.ducklake' AS cat (READ_ONLY);` "
        "then `meta.*`, `vocab.*` and one schema per namespace.\n- Start from `meta.resources`, `meta.tags`, "
        "`vocab.concept_closure`; datasets by ship: tags of scheme `cruises` + closure to `fleet`.\n")
    write_json(s.stac / "catalog.json", {
        "type": "Catalog", "stac_version": STAC_VERSION, "stac_extensions": [EXT["portolan"]],
        "id": "chartroom", "title": s.host_name,
        "description": "Canonical tree: root → namespace (owning group) → collection, each collection once (D17). "
                       "Portals and other views are beside this tree, in ../views (Q15).",
        "ducklake:snapshot_id": snapshot, "updated": datetime.now(timezone.utc).isoformat(),
        "links": [{"rel": "self", "href": f"{s.base_url}stac/catalog.json", "type": "application/json"},
                  {"rel": "root", "href": "./catalog.json", "type": "application/json"},
                  {"rel": "describedby", "href": "./README.md", "type": "text/markdown"},
                  {"rel": "agents", "href": "./AGENTS.md", "type": "text/markdown"}]
                 + [{"rel": "child", "href": f"./{ns}/catalog.json", "type": "application/json",
                     "title": groups[ns]["title"]} for ns in sorted(colls)]})
    log(f"released snapshot {snapshot} → {s.public}")
