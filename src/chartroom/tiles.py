"""PMTiles for vector collections, with a default MapLibre style (Portolan PORTO-FMT-011 to 015).

The tiles are a display copy: the GeoParquet stays the data (D15). They serve web maps past the
browser's feature limit, and QGIS 4 clients whose GDAL has no Parquet driver (PMTiles is built in).
A collection's tiles are rebuilt only when its data file changed.
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
import struct
import subprocess
from pathlib import Path

import duckdb

from . import srcstyle
from .config import Settings

PMTILES = "application/vnd.pmtiles"
STYLE = "application/vnd.mapbox.style+json"
COLOR = "#1f6fb2"
VERSION = "5"  # bump when the tiling rules change: every collection is tiled again
MIN_MAX_ZOOM = 12  # tile coordinates are snapped to 4096 steps per tile: ~2.4 m at zoom 12 (at zoom 4, ~600 m)
TILE_BUDGET = 200_000  # tiles at the highest zoom: beyond, the zoom floor is lowered (ocean-crossing cruise tracks)
MAX_TEXT = 200  # text columns averaging more characters stay out of the tiles (Surval PARAMETRE: 1,837)
CLASSES_VERSION = "5"  # bump when the rules below change: every collection's classes are chosen again
# categorical palette (Tableau 10 + 2), told apart in colour-blind simulations; "other" values in grey
PALETTE = ["#4e79a7", "#f28e2b", "#e15759", "#76b7b2", "#59a14f", "#edc948", "#b07aa1", "#ff9da7", "#9c755f",
           "#86bcb6", "#d37295", "#8cd17d"]
OTHER = "#b8bec6"
MAX_CLASSES = len(PALETTE)


def _shade(hex_color: str, t: float) -> str:
    """Darker (t < 0, towards black) or lighter (t > 0, towards white) version of a colour."""
    rgb = [int(hex_color[i:i + 2], 16) for i in (1, 3, 5)]
    rgb = [round(c + (255 - c) * t) if t > 0 else round(c * (1 + t)) for c in rgb]
    return "#" + "".join(f"{c:02x}" for c in rgb)


def _hierarchy(top: list[tuple[str, int]]) -> list[dict] | None:
    """Values of a hierarchical code list, ordered by code and coloured by top-level group (one hue per
    group, a shade per value), when nearly every row holds such a code and the groups are 2 to 12."""
    codes = {v: m.group(1) for v, _ in top if (m := HIER.match(v))}
    filled = sum(n for _, n in top)
    if sum(n for v, n in top if v in codes) < 0.95 * filled or not any("." in c for c in codes.values()):
        return None
    group = lambda v: codes.get(v, "~").split(".")[0].upper()
    groups = sorted({group(v) for v, _ in top})
    if not 2 <= len(groups) <= MAX_CLASSES:
        return None
    out = []
    for g, base in zip(groups, PALETTE):
        members = sorted((v for v, _ in top if group(v) == g), key=lambda v: (codes.get(v, "~").upper(), v))
        for j, v in enumerate(members):
            t = 0.0 if len(members) == 1 else -0.3 + 0.85 * j / (len(members) - 1)  # dark parent → light leaves
            out.append({"value": v, "rows": dict(top)[v], "color": _shade(base, t), "group": g})
    return out
# column names that announce a short code list (English and French)
CLASS_NAME = re.compile(r"typ|categ|class|kind|nature|statut|status|famil|group|theme|thema|niveau|level|layer|regime|"
                        r"usage|reseau|network|programme|zone|region|secteur|sector|domain|habitat|eunis|biotope|facies|"
                        r"substrat|sediment|occupation|cover|vessel|ship|navire|bateau|platform|plateforme", re.I)
MAX_LONG = 200  # a named column may list this many values: the 11 most frequent in colour, if they cover 60% of the rows
PLACEHOLDERS = ("unknown", "inconnu", "non renseigne", "non renseigné", "none", "")  # empty, for classes
# a hierarchical code, alone or before its label: "A5.14 : Circalittoral coarse sediment", "A1", "3.2.1 - Prairies"
HIER = re.compile(r"^\s*([A-Za-z]{1,3}\d+(?:\.\d+)*|\d+(?:\.\d+)+)\s*(?:[:\u2013-]\s+\S|$)")
MAX_HIER = 80
# columns that only say which file or layer a row came from: chosen when nothing else qualifies
TECHNICAL = {"source_layer", "source_file"}
# names that announce something else: identifiers, links, dates, free text, people
NOT_CLASS = re.compile(r"(^|_)(id|uuid|gid|fid|oid|url|uri|href|link|lien|date|time|heure|comment|remarque|description|"
                       r"nom|name|libelle|label|title|titre|firstname|lastname|user|author|auteur|by|par)($|_|\d)", re.I)
NUMERIC = re.compile(r"^[\d\s.,:/+-]+$")
KIND = {"POINT": "Point", "MULTIPOINT": "Point", "LINESTRING": "LineString", "MULTILINESTRING": "LineString",
        "POLYGON": "Polygon", "MULTIPOLYGON": "Polygon"}


def zoom_floor(con) -> int:
    """The highest zoom, up to MIN_MAX_ZOOM, whose tiles stay within TILE_BUDGET, estimated from the data
    in view ``d``: a point touches one tile, a line about its length in tile widths, a polygon about its
    area in tiles. Small or compact layers keep zoom 12 (EUNIS: ~4,000 tiles); 8,579 cruise tracks and
    boxes crossing oceans would need millions there (1.4 GB and growing when stopped)."""
    n, length, area = con.execute(
        "SELECT count(*), sum(CASE WHEN ST_Dimension(geometry) = 1 THEN ST_Length(geometry) ELSE 0 END), "
        "sum(CASE WHEN ST_Dimension(geometry) = 2 THEN ST_Area(geometry) ELSE 0 END) FROM d").fetchone()
    for z in range(MIN_MAX_ZOOM, -1, -1):
        k = 2 ** z / 360  # tiles per degree at the equator
        if n + (length or 0) * k + (area or 0) * k * k <= TILE_BUDGET:
            return z
    return 0


def header(path: Path) -> dict:
    """Zoom range and layer names from the PMTiles v3 header."""
    with path.open("rb") as f:
        head = f.read(127)
        if head[:7] != b"PMTiles":
            raise ValueError(f"{path.name}: not a PMTiles v3 archive")
        meta_offset, meta_length = struct.unpack_from("<QQ", head, 24)
        compression, min_zoom, max_zoom = head[97], head[100], head[101]
        f.seek(meta_offset)
        blob = f.read(meta_length)
    raw = (gzip.decompress(blob) if compression == 2 else blob).decode()
    # tippecanoe writes infinite or missing numbers bare (tilestats "max": inf), which is not JSON
    meta = json.loads(re.sub(r"(?<=[:,\[])\s*-?(inf|nan)\b", "null", raw))
    return {"min_zoom": min_zoom, "max_zoom": max_zoom, "layers": [l["id"] for l in meta.get("vector_layers", [])]}


def style(layer: str, title: str, geometries: set[str], classes: dict | None = None, overlap: bool = False,
          label: dict | None = None) -> dict:
    """Points as circles, lines as lines, polygons filled and outlined: in one colour, or (``classes``)
    one colour per value of a column, as a ``match`` expression (the Portolan browser's legend reads it)."""
    gt = ["geometry-type"]
    if classes:
        pairs = [x for v, c in zip(classes["values"], PALETTE * MAX_HIER) for x in (v["value"], v.get("color", c))]
        color = ["match", ["to-string", ["get", classes["column"]]], *pairs, OTHER]
    else:
        color = COLOR
    source = bool(classes) and classes.get("kind") == "source"  # the source map's colours: opaque, as on its WMS
    edge = color if source else "#ffffff" if classes else COLOR
    layers = []
    if not geometries or geometries & {"Polygon"}:
        layers += [{"id": f"{layer}-fill", "type": "fill", "source": "data", "source-layer": layer,
                    "filter": ["==", gt, "Polygon"], "paint": {"fill-color": color, "fill-opacity": 0.08 if overlap else 0.85 if source else 0.6 if classes else 0.35}},
                   {"id": f"{layer}-outline", "type": "line", "source": "data", "source-layer": layer,
                    "filter": ["==", gt, "Polygon"], "paint": {"line-color": color if overlap else edge, "line-width": 1 if overlap else 0.3 if source else 0.5 if classes else 0.7}}]
    if not geometries or geometries & {"LineString"}:
        layers.append({"id": f"{layer}-line", "type": "line", "source": "data", "source-layer": layer,
                       "filter": ["==", gt, "LineString"], "paint": {"line-color": color, "line-width": 1.8 if classes else 1.5}})
    if not geometries or geometries & {"Point"}:
        layers.append({"id": f"{layer}-point", "type": "circle", "source": "data", "source-layer": layer,
                       "filter": ["==", gt, "Point"],
                       "paint": {"circle-color": color, "circle-radius": ["interpolate", ["linear"], ["zoom"], 0, 2 if classes else 1.5, 10, 5 if classes else 4],
                                 "circle-stroke-color": "#ffffff", "circle-stroke-width": 0.5}})
    if label:  # names on the map, over the features: along the line for tracks, at the point or area otherwise
        text = {"text-field": ["to-string", ["get", label["column"]]], "text-font": FONT, "text-size": 11, "text-max-width": 9}
        paint = {"text-color": "#1e293b", "text-halo-color": "#ffffff", "text-halo-width": 1.2}
        if label.get("points"):  # one point per area (tiles' second layer)
            layers.append({"id": f"{layer}-area-label", "type": "symbol", "source": "data", "source-layer": label["points"],
                           "minzoom": label["minzoom"], "paint": paint, "layout": text})
        if not geometries or geometries & {"Point"}:
            layers.append({"id": f"{layer}-label", "type": "symbol", "source": "data", "source-layer": layer,
                           "minzoom": label["minzoom"], "filter": ["==", gt, "Point"], "paint": paint,
                           "layout": text | {"text-anchor": "top", "text-offset": [0, 0.6]}})
        if not geometries or geometries & {"LineString"}:
            layers.append({"id": f"{layer}-line-label", "type": "symbol", "source": "data", "source-layer": layer,
                           "minzoom": label["minzoom"], "filter": ["==", gt, "LineString"], "paint": paint,
                           "layout": text | {"symbol-placement": "line", "symbol-spacing": 500}})
    name = (f"{title} (as in the source)" if source else f"{title} (by {classes['column']})") if classes else f"{title} (default)"
    return {"version": 8, "name": name, **({"glyphs": GLYPHS} if label else {}),
            "sources": {"data": {"type": "vector", "url": f"pmtiles://../{layer}.pmtiles"}}, "layers": layers}


LABEL_PREF = [re.compile(p, re.I) for p in (r"(^|_)en($|_)|english|anglais", r"(^|_)fr($|_)|french|fran", r"lib|label|nom|name|desc")]


def readable(classes: dict | None, data_files: list[Path]) -> dict | None:
    """The same classes matched on a label column when the class column holds codes: a text column
    with exactly one value per code and the reverse, at least twice as long (Iroise: ``CODE_EUNIS``
    "A5.12" → ``EUNIS_EN`` "Infralittoral coarse sediment"). English first, then French, then any
    label-like name. The legend, which shows the matched values, then names the classes."""
    if not classes or classes.get("label_of") or len({v["value"] for v in classes["values"]}) < 3:
        return classes  # two classes map one to one onto any two-valued column (DCE: type C/T and ins_by)
    code = classes["column"]
    con = duckdb.connect()
    files = ", ".join(f"'{f}'" for f in data_files)
    con.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet([{files}], union_by_name => true)")
    texts = [c for c, t in con.execute("SELECT column_name, column_type FROM (DESCRIBE d)").fetchall()
             if t == "VARCHAR" and c != code]
    values = [v["value"] for v in classes["values"]]
    con.execute("CREATE TEMP TABLE k AS SELECT unnest(?::VARCHAR[]) AS v", [values])
    code_len = con.execute(f'SELECT avg(length("{code}")) FROM d WHERE "{code}" IN (SELECT v FROM k)').fetchone()[0] or 0
    found = []
    for c in texts:
        pairs, codes, labels, avg = con.execute(
            f'SELECT count(DISTINCT ("{code}", "{c}")), count(DISTINCT "{code}"), count(DISTINCT "{c}"), avg(length("{c}")) '
            f'FROM d WHERE "{code}" IN (SELECT v FROM k) AND "{c}" IS NOT NULL AND trim("{c}") <> \'\'').fetchone()
        rank = next((i for i, p in enumerate(LABEL_PREF) if p.search(c)), None)
        kin = set(re.findall(r"[a-z]{4,}", code.lower())) & set(re.findall(r"[a-z]{4,}", c.lower()))  # CODE_EUNIS, EUNIS_EN
        if (rank is not None or kin) and codes == len(set(values)) and pairs == codes == labels and (avg or 0) >= 2 * code_len:
            found.append((rank if rank is not None else len(LABEL_PREF), c))
    if not found:
        con.close()
        return classes
    label = min(found)[1]
    to = dict(con.execute(f'SELECT DISTINCT "{code}", "{label}" FROM d WHERE "{code}" IN (SELECT v FROM k) AND "{label}" IS NOT NULL').fetchall())
    con.close()
    return classes | {"column": label, "label_of": code, "values": [v | {"value": to[v["value"]], "code": v["value"]} for v in classes["values"]]}


LABEL_NAME = re.compile(r"(^|_)(nom|name|libel|label|lib|title|titre|intitul)|name$|nom$|libelle", re.I)
NOT_LABEL = re.compile(r"(^|_)(id|uuid|url|uri|href|link|lien|date|time|comment|remarque|description|firstname|lastname|"
                       r"user|author|auteur|by|field)($|_|\s|\d)", re.I)  # people's names stay off the map
GLYPHS = "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf"  # also in the Carto basemaps' font server
FONT = ["Noto Sans Regular"]


def label_column(data_files: list[Path], dropped: list[str]) -> dict | None:
    """The column to label features with: a name-like text column (Name, NomMasseDEau, LIEU_LIBELLE,
    CRUISE_NAME…), filled for most features, short enough for a map, and varied (a name, not a class).
    With its minimum zoom: every label from the start for a few hundred features, later for more."""
    con = duckdb.connect()
    files = ", ".join(f"'{f}'" for f in data_files)
    con.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet([{files}], union_by_name => true)")
    n = con.execute("SELECT count(*) FROM d").fetchone()[0]
    found, few = [], []
    for c, t in con.execute("SELECT column_name, column_type FROM (DESCRIBE d)").fetchall():
        if t != "VARCHAR" or c in dropped or c in TECHNICAL or NOT_LABEL.search(c):
            continue
        filled, k, avg = con.execute(f'SELECT count(*), count(DISTINCT "{c}"), avg(length("{c}")) FROM d '
                                     f'WHERE "{c}" IS NOT NULL AND trim("{c}") <> \'\'').fetchone()
        if not n or filled / n < 0.8 or not 2 <= (avg or 0) <= 40 or NUMERIC.match(con.execute(
                f'SELECT any_value("{c}") FROM d WHERE "{c}" IS NOT NULL').fetchone()[0] or ""):
            continue
        if LABEL_NAME.search(c) and k / filled >= 0.2:  # names, mostly distinct (SNO MEMO's few animal names repeat)
            found.append((-(filled / n), avg, c))
        elif n <= 50 and k == n:  # a small layer: a text column naming each feature (DCSMM srm_fr), French first
            few.append((0 if re.search(r"(^|_)fr($|_)", c, re.I) else 1 if re.search(r"(^|_)en($|_)", c, re.I) else 2, avg, c))
    con.close()
    found = found or few
    if not found:
        return None
    return {"column": min(found)[2], "minzoom": 0 if n <= 500 else 5 if n <= 5000 else 7 if n <= 20000 else 9}


def overlapping(data_files: list[Path]) -> bool:
    """Whether the polygons pile up: their areas add up to more than the box around them (SISMER cruise
    boxes: 1.3 times). Such polygons are drawn as outlines over a faint fill, so the ones below show."""
    con = duckdb.connect()
    con.execute("LOAD spatial")
    files = ", ".join(f"'{f}'" for f in data_files)
    total, box = con.execute(f"SELECT sum(ST_Area(geometry)), ST_Area(ST_Extent_Agg(geometry)) FROM read_parquet([{files}], "
                             f"union_by_name => true) WHERE ST_Dimension(geometry) = 2").fetchone()
    con.close()
    return bool(total and box and total > box)


def classify(data_files: list[Path], dropped: list[str]) -> dict | None:
    """The column that reads as a short code list (type, category, class, status…), to colour the
    features by: text, 2 to 12 values (or the 11 most frequent covering 90% of the rows, the rest
    as "other"), filled on at least half the rows ('None' and '' count as empty). A name that
    announces a code list wins; any other column must have at most 8 short values. Never chosen:
    identifiers, links, dates, names of people, free text, numeric codes (a legend of "1" and "3"
    says nothing), open-ended lists (values joined by ';', more than 12 combinations) and a ``source_layer`` that only repeats the
    geometry type (Surval's point, line and polygon layers). A hierarchical code list ("A5.14 : Circalittoral
    coarse sediment", up to 80 values in 2 to 12 top-level groups) keeps every value: one hue per group, a shade
    per value, ordered by code. ``source_layer`` and ``source_file`` only win when no data column qualifies.
    None when no column qualifies."""
    con = duckdb.connect()
    con.execute("LOAD spatial")
    files = ", ".join(f"'{f}'" for f in data_files)
    con.execute(f"CREATE VIEW raw AS SELECT * FROM read_parquet([{files}], union_by_name => true)")
    described = con.execute("SELECT column_name, column_type FROM (DESCRIBE raw)").fetchall()
    cols = [c for c, t in described if t == "VARCHAR" and c not in dropped]
    con.execute("CREATE VIEW d AS SELECT * REPLACE (" + ", ".join(
        f'CASE WHEN lower(trim("{c}")) IN {PLACEHOLDERS} THEN NULL ELSE "{c}" END AS "{c}"' for c in cols)
                + ") FROM raw" if cols else "CREATE VIEW d AS SELECT * FROM raw")
    if not cols:
        return None
    total = con.execute("SELECT count(*) FROM d").fetchone()[0]
    stats = con.execute("SELECT " + ", ".join(f'count(DISTINCT "{c}"), count("{c}"), avg(length("{c}"))' for c in cols)
                        + " FROM d").fetchone()
    best = None
    for i, c in enumerate(cols):
        n_distinct, filled, avg_len = stats[3 * i:3 * i + 3]
        named = bool(CLASS_NAME.search(c))
        if n_distinct < 2 or n_distinct > (MAX_LONG if named else MAX_HIER) or filled < total / 2 or (NOT_CLASS.search(c) and not named):
            continue
        top = con.execute(f'SELECT "{c}", count(*) n FROM d WHERE "{c}" IS NOT NULL GROUP BY 1 ORDER BY n DESC, 1').fetchall()
        hier = _hierarchy(top)
        if hier:  # EUNIS habitats: every value shown, shades of one hue per top-level group
            score = (c not in TECHNICAL, True, 0, filled / total)
            if best is None or score > best[0]:
                best = (score, {"column": c, "kind": "hierarchy", "values": hier, "other": 0, "rows": total,
                                "groups": sorted({v["group"] for v in hier})})
            continue
        if n_distinct > 40 and not named:
            continue
        # a list column is a class only when its combinations are few (SNO MEMO's 5 sets of sensors)
        if all(NUMERIC.match(v) for v, _ in top) or (n_distinct > MAX_CLASSES and sum(n for v, n in top if ";" in v) > 0.2 * filled):
            continue
        if not named and (n_distinct > 8 or (avg_len or 0) > 40):
            continue
        if c == "source_layer" and any(t == "GEOMETRY" or t.startswith("GEOMETRY") for _, t in described):
            pairs = con.execute(f"SELECT count(DISTINCT (\"{c}\", replace(ST_GeometryType(geometry)::VARCHAR, 'MULTI', ''))), "
                                f"count(DISTINCT replace(ST_GeometryType(geometry)::VARCHAR, 'MULTI', '')) FROM d").fetchone()
            if pairs[0] == n_distinct == pairs[1]:
                continue  # one layer per geometry type: the map already tells them apart
        shown = top if len(top) <= MAX_CLASSES else top[:MAX_CLASSES - 1]
        if sum(n for _, n in shown) < (0.9 if n_distinct <= 40 else 0.6) * filled:  # a long list: its main values
            continue
        # a data column before a file or layer name, then a name that says so, about five classes, the most rows filled
        score = (c not in TECHNICAL, named, -abs(len(shown) - 5), filled / total)
        if best is None or score > best[0]:
            best = (score, {"column": c, "values": [{"value": v, "rows": n} for v, n in shown],
                            "other": filled - sum(n for _, n in shown), "rows": total})
    con.close()
    return best[1] if best else None


def build(s: Settings, data_files: list[Path], data_sha: str, folder: Path, layer: str, title: str, log=print,
          source_styles: list[dict] | None = None) -> dict | None:
    """Write folder/<layer>.pmtiles and folder/styles/default.json, plus styles/by-<column>.json (a code-list
    column) and styles/source.json (the source WMS layers' colours, ``source_styles``: [{href, layer, sld}]);
    returns the header, or None without tippecanoe."""
    tippecanoe = shutil.which("tippecanoe")
    if not tippecanoe:
        log(f"  {layer}: tippecanoe not found, no PMTiles")
        return None
    out = folder / f"{layer}.pmtiles"
    stamp = s.cache / "tiles" / f"{folder.parent.name}.{layer}.json"
    want = {"data": data_sha, "version": VERSION}
    info = json.loads(stamp.read_text()) if stamp.exists() else {}
    if not (out.exists() and {k: info.get(k) for k in want} == want):
        tmp = s.cache / "tiles" / f"{layer}.fgb"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        con = duckdb.connect()
        con.execute("LOAD spatial")
        con.execute("SET geometry_always_xy = true")  # lon/lat (D22)
        files = ", ".join(f"'{f}'" for f in data_files)
        con.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet([{files}], union_by_name => true) WHERE geometry IS NOT NULL")
        cols = con.execute("SELECT column_name, column_type FROM (DESCRIBE d)").fetchall()
        texts = [c for c, t in cols if t == "VARCHAR"]
        avg = dict(zip(texts, con.execute("SELECT " + ", ".join(f'avg(length("{c}"))' for c in texts) + " FROM d").fetchone())) if texts else {}
        dropped = [c for c, a in avg.items() if (a or 0) > MAX_TEXT]
        kept = ", ".join(f'"{c}"' for c, _ in cols if c not in dropped)
        floor = zoom_floor(con)
        geometry = sorted({KIND.get(g, "Polygon") for (g,) in con.execute("SELECT DISTINCT ST_GeometryType(geometry)::VARCHAR FROM d").fetchall()})
        con.execute(f"COPY (SELECT {kept} FROM d) TO '{tmp}' "
                    f"(FORMAT GDAL, DRIVER 'FlatGeobuf', SRS 'EPSG:4326', LAYER_CREATION_OPTIONS 'SPATIAL_INDEX=NO')")
        con.close()
        label = label_column(data_files, dropped)
        inputs = ["-L", f"{layer}:{tmp}"]
        points = s.cache / "tiles" / f"{layer}.labels.fgb"
        if label and "Polygon" in geometry:
            # one label point per area, inside it, in a layer of its own: labelling the polygons themselves
            # repeats the name on every tile and part an area spans ("golfe de Gascogne" four times)
            con = duckdb.connect()
            con.execute("LOAD spatial")
            con.execute("SET geometry_always_xy = true")
            col = label["column"]
            con.execute(f'COPY (SELECT "{col}", ST_PointOnSurface(geometry) AS geometry FROM read_parquet([{files}], union_by_name => true) '
                        f'WHERE ST_Dimension(geometry) = 2 AND "{col}" IS NOT NULL) TO \'{points}\' '
                        f"(FORMAT GDAL, DRIVER 'FlatGeobuf', SRS 'EPSG:4326', LAYER_CREATION_OPTIONS 'SPATIAL_INDEX=NO')")
            con.close()
            inputs += ["-L", f"{layer}_labels:{points}"]
            label = label | {"points": f"{layer}_labels"}
        # -zg: max zoom guessed from the feature density, but not below MIN_MAX_ZOOM, so that positions
        # match the GeoParquet when zoomed in. -Bg: the zoom from which every point is kept, guessed from
        # the density too; without it the base zoom is the max zoom (12) and points thin out by 2.5 per
        # zoom level below it (the seaports kept 12 of 13,709 points at zoom 2). Features are dropped
        # where a tile would be too heavy.
        building = out.with_name(f"{layer}.building.pmtiles")  # tippecanoe picks the format from the extension
        # Under the tile budget the floor is 12; above it the max zoom is fixed lower (-zg could guess higher).
        zoom = ["-zg", f"--smallest-maximum-zoom-guess={MIN_MAX_ZOOM}"] if floor == MIN_MAX_ZOOM else [f"-z{floor}"]
        # -Bg thins out points only: in a layer of areas, the label points are the only points and all are
        # kept (-r1), else the names of some areas vanish when zoomed out (DCSMM kept 1 of 4 at zoom 3)
        rate = ["-r1"] if label and label.get("points") and "Point" not in geometry else ["-Bg"]
        subprocess.run([tippecanoe, "-q", *zoom, *rate,
                        "--drop-densest-as-needed", "--extend-zooms-if-still-dropping",
                        "-n", title, "--force", "-o", str(building), *inputs], check=True)
        building.replace(out)  # swapped in whole: a map open during a release never reads a half-written file
        tmp.unlink()
        points.unlink(missing_ok=True)
        info = want | {"geometry": geometry, "dropped": dropped, "zoom_floor": floor, "label": label}
        stamp.write_text(json.dumps(info))
        log(f"  {layer}: PMTiles {out.stat().st_size / 1e6:.1f} MB" + (f" (left out: {', '.join(dropped)})" if dropped else ""))
    if info.get("classes_version") != CLASSES_VERSION:  # cached with the tiles; chosen again when the rules change
        info |= {"classes": classify(data_files, info["dropped"]), "overlap": overlapping(data_files),
                 "classes_version": CLASSES_VERSION}
        stamp.write_text(json.dumps(info))
    h = header(out)
    sp = folder / "styles" / "default.json"
    sp.parent.mkdir(exist_ok=True)
    sp.write_text(json.dumps(style(layer, title, set(info["geometry"]), overlap=info.get("overlap", False), label=info.get("label")), indent=2, ensure_ascii=False) + "\n")
    for old in [*sp.parent.glob("by-*.json"), *sp.parent.glob("source.json")]:
        old.unlink()
    classes, cp = readable(info.get("classes"), data_files), None
    if classes:
        cp = sp.parent / f"by-{re.sub(r'[^a-z0-9]+', '-', classes['column'].lower()).strip('-')}.json"
        cp.write_text(json.dumps(style(layer, title, set(info["geometry"]), classes, info.get("overlap", False), info.get("label")), indent=2, ensure_ascii=False) + "\n")
    src, srcp = readable(srcstyle.classes(source_styles, data_files, info["dropped"]) if source_styles else None, data_files), None
    if src:
        srcp = sp.parent / "source.json"
        srcp.write_text(json.dumps(style(layer, title, set(info["geometry"]), src, info.get("overlap", False), info.get("label")), indent=2, ensure_ascii=False) + "\n")
    return h | {"path": out, "style": sp, "dropped": info["dropped"], "classes": classes, "class_style": cp,
                "source_classes": src, "source_style": srcp}
