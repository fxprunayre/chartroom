"""Rasters: converted to Cloud Optimized GeoTIFF beside the lake (DuckLake holds no rasters).

A raster keeps its native coordinate system (the lon/lat rule D22 exists because DuckLake drops
the CRS of geometries; a COG carries its own). The COG lives in the collection folder; its
description (CRS, grid, bands, statistics) is in ``meta.rasters``. Uses the GDAL command-line tools.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

COG = "image/tiff; application=geotiff; profile=cloud-optimized"
EXTENSIONS = {".tif", ".tiff", ".jp2", ".img", ".vrt", ".asc", ".nc"}
# lossless, tiled, with overviews: the client reads only the tiles and the zoom level it shows
COG_OPTIONS = ["-co", "COMPRESS=DEFLATE", "-co", "PREDICTOR=YES", "-co", "BLOCKSIZE=512", "-co", "OVERVIEWS=AUTO",
               "-co", "OVERVIEW_RESAMPLING=AVERAGE", "-co", "STATISTICS=YES", "-co", "BIGTIFF=IF_SAFER", "-co", "NUM_THREADS=ALL_CPUS"]
NO_PAM = ["--config", "GDAL_PAM_ENABLED", "NO"]  # no .aux.xml written next to the files
# viridis for single-band thumbnails (percent of the value range), as the browser draws the map
# (render colormap_name "viridis"); nodata stays transparent
RAMP = "0% 68 1 84\n25% 59 82 139\n50% 33 145 140\n75% 94 201 98\n100% 253 231 37\nnv 0 0 0 0\n"


def is_raster(path: Path) -> bool:
    if path.suffix.lower() not in EXTENSIONS:
        return False
    r = subprocess.run(["gdalinfo", *NO_PAM, "-json", str(path)], capture_output=True, text=True)
    return r.returncode == 0 and json.loads(r.stdout).get("bands")


def has_crs(path: Path) -> bool:
    info = json.loads(subprocess.run(["gdalinfo", *NO_PAM, "-json", str(path)], capture_output=True, text=True).stdout or "{}")
    return bool(info.get("coordinateSystem", {}).get("wkt"))


def text_precision(path: Path, sample_bytes: int = 8 << 20) -> int | None:
    """Decimal places of a text grid (ESRI ASCII .asc): the most seen in a sample of its values.

    The values were written at that precision, so integers of the last decimal hold them exactly
    (see ``to_cog``). None for binary formats.
    """
    if path.suffix.lower() != ".asc":
        return None
    with path.open("rb") as f:
        f.seek(min(path.stat().st_size // 2, max(0, path.stat().st_size - sample_bytes)))
        chunk = f.read(sample_bytes).decode("ascii", "ignore").split()[1:-1]  # first and last may be cut
    places = [len(t.split(".", 1)[1]) if "." in t else 0 for t in chunk if t.lstrip("-").replace(".", "", 1).isdigit()]
    return max(places) if places else None


def _stats(path: Path) -> dict:
    info = json.loads(subprocess.run(["gdalinfo", *NO_PAM, "-json", "-stats", str(path)], capture_output=True, text=True, check=True).stdout)
    b = info["bands"][0]
    return {"min": b.get("minimum"), "max": b.get("maximum"), "nodata": b.get("noDataValue"), "bands": len(info["bands"]),
            "type": b.get("type")}


# values that stand for "no data" in grids that do not declare one
NODATA_MARKERS = (-9999.0, -10000.0, -99999.0, -32768.0, -32767.0, -3.4028234663852886e38)
# read by GDAL's own Python (the interpreter gdal_calc runs with), block by block: the share of
# pixels equal to a value, and whether every value of a float64 band is a float32 exactly
_INSPECT = r"""
import json, sys
import numpy as np
from osgeo import gdal
gdal.UseExceptions()
ds = gdal.Open(sys.argv[1]); b = ds.GetRasterBand(1); v = float(sys.argv[2])
w, h = ds.RasterXSize, ds.RasterYSize
rows, eq, exact = max(1, (64 << 20) // (w * 8)), 0, True
for y in range(0, h, rows):
    a = b.ReadAsArray(0, y, w, min(rows, h - y)).astype(np.float64)
    eq += int((a == v).sum())
    exact = exact and bool(np.all((a.astype(np.float32).astype(np.float64) == a) | np.isnan(a)))
print(json.dumps({"share": eq / (w * h), "float32_exact": exact}))
"""


def _inspect(path: Path, value: float) -> dict | None:
    calc = shutil.which("gdal_calc")
    first = Path(calc).read_text(errors="ignore").splitlines()[0] if calc else ""
    py = first[2:].strip().split()[-1] if first.startswith("#!") else "python3"
    r = subprocess.run([*(["/usr/bin/env"] if "/" not in py else []), py, "-I", "-c", _INSPECT, str(path), repr(value)],
                       capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 else None


def to_cog(src: Path, dest: Path, srs: str | None = None) -> dict:
    """Write a COG; returns the encoding used. ``srs`` is assigned when the file has no CRS
    (ASCII grids carry none: the record's reference system is used).

    A text grid written with d decimals is stored as integers of 10^-d (Int16 when the range fits,
    else Int32) with a scale of 10^-d: every value of the source exactly, and smaller than float
    compression (Mont-Saint-Michel, 1 m: 32 MB against 111 MB for float32 + DEFLATE, 34 MB for LERC,
    which the Portolan browser's tile loader cannot draw). Other rasters: DEFLATE with a predictor.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp.tif")
    enc: dict = {"compress": "DEFLATE", "predictor": True, "lossless": True}
    assign = ["-a_srs", srs] if srs and not has_crs(src) else []
    if assign:
        enc["assigned_crs"] = srs
    places = text_precision(src)
    st = _stats(src) if places is not None and places <= 4 else None
    if st and st["bands"] == 1 and st["min"] is not None:
        k = 10 ** places
        lo, hi = round(st["min"] * k), round(st["max"] * k)
        itype, nd = ("Int16", -32768) if -32767 <= lo and hi <= 32767 else ("Int32", -2147483648)
        scaled = dest.with_suffix(".int.tif")
        src_nd = st["nodata"]
        cond = f"A == {src_nd}" if src_nd is not None else "numpy.isnan(A)"
        subprocess.run(["gdal_calc", "--quiet", "-A", str(src), "--outfile", str(scaled), "--type", itype,
                        "--NoDataValue", str(nd), "--calc", f"where({cond}, {nd}, numpy.round(A * {k}))",
                        "--co", "COMPRESS=NONE", "--co", "BIGTIFF=IF_SAFER", "--overwrite"], check=True)
        subprocess.run(["gdal_edit", "-scale", f"{1 / k:g}", "-offset", "0", *assign, str(scaled)], check=True)
        subprocess.run(["gdal_translate", *NO_PAM, "-q", "-of", "COG", *COG_OPTIONS, str(scaled), str(tmp)], check=True)
        scaled.unlink()
        enc |= {"data_type": itype.lower(), "scale": 1 / k, "source_decimals": places}
    else:
        extra = []
        st = _stats(src)
        if st["bands"] == 1 and st["min"] is not None and (st["type"] == "Float64" or st["nodata"] is None):
            ins = _inspect(src, st["min"]) or {}
            if st["nodata"] is None and st["min"] in NODATA_MARKERS and ins.get("share", 0) >= 0.01:
                extra += ["-a_nodata", f"{st['min']:g}"]  # a marker no one declared (e.g. −10000 on 59% of a DEM)
                enc["assigned_nodata"] = st["min"]
            if st["type"] == "Float64" and ins.get("float32_exact"):
                extra += ["-ot", "Float32"]  # float32 values stored as float64: the same values, half the size
                enc["data_type"] = "float32 (from float64, every value unchanged)"
        subprocess.run(["gdal_translate", *NO_PAM, "-q", "-of", "COG", *COG_OPTIONS, *assign, *extra, str(src), str(tmp)], check=True)
    tmp.replace(dest)
    return enc


def _tiff_compression(path: Path) -> str:
    """Compression of a TIFF's first image, read from its tags (no GDAL: a release may run without it)."""
    import struct
    with path.open("rb") as f:
        head = f.read(16)
        e = {b"II": "<", b"MM": ">"}.get(head[:2])
        if not e:
            return ""
        big = struct.unpack(e + "H", head[2:4])[0] == 43
        f.seek(struct.unpack(e + "Q", head[8:16])[0] if big else struct.unpack(e + "I", head[4:8])[0])
        n = struct.unpack(e + ("Q" if big else "H"), f.read(8 if big else 2))[0]
        entry, cnt, off = (20, "Q", "Q") if big else (12, "I", "I")
        widths = {3: ("H", 2), 4: ("I", 4), 16: ("Q", 8)}  # SHORT, LONG, LONG8
        raw = [f.read(entry) for _ in range(n)]
        tags = {}
        for ent in raw:
            tag, typ = struct.unpack(e + "HH", ent[:4])
            if tag not in (259, 50674) or typ not in widths:
                continue
            count = struct.unpack(e + cnt, ent[4:12 if big else 8])[0]
            ch, w = widths[typ]
            val = ent[12 if big else 8:]
            if w * count > len(val):  # the values are elsewhere: the field holds their offset
                f.seek(struct.unpack(e + off, val)[0])
                val = f.read(w * count)
            tags[tag] = struct.unpack(e + ch * count, val[:w * count])
    code = tags.get(259, (1,))[0]
    if code == 34887:  # LERC; its parameters say whether DEFLATE follows
        return "LERC_DEFLATE" if len(tags.get(50674, ())) > 1 and tags[50674][1] == 1 else "LERC"
    return {1: "", 5: "LZW", 7: "JPEG", 8: "DEFLATE", 32946: "DEFLATE", 50000: "ZSTD", 50001: "WEBP"}.get(code, str(code))


def compression(path: Path) -> str:
    """The COG's compression, as clients will read it (DEFLATE, LERC_DEFLATE …)."""
    c = _tiff_compression(path)
    return {"LERC_DEFLATE": "LERC + DEFLATE (within half the source's last decimal)", "DEFLATE": "DEFLATE (lossless)"}.get(c, c or "uncompressed")


def describe(path: Path) -> dict:
    """CRS, grid, footprint and bands (with statistics) of a raster, from gdalinfo."""
    info = json.loads(subprocess.run(["gdalinfo", *NO_PAM, "-json", "-stats", str(path)],
                                     capture_output=True, text=True, check=True).stdout)
    proj = info.get("stac", {})
    ring = info["wgs84Extent"]["coordinates"][0]
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    gt, (w, h) = info["geoTransform"], info["size"]
    corners_x = [gt[0], gt[0] + gt[1] * w + gt[2] * h]
    corners_y = [gt[3], gt[3] + gt[4] * w + gt[5] * h]
    stac_bands = proj.get("raster:bands") or [{} for _ in info["bands"]]
    bands = []
    for b, sb in zip(info["bands"], stac_bands):
        md = b.get("metadata", {}).get("", {})
        bands.append({
            "data_type": sb.get("data_type") or b["type"].lower(), "nodata": b.get("noDataValue"),
            "scale": b.get("scale") if b.get("scale") not in (None, 1, 1.0) else None,
            "offset": b.get("offset") if b.get("offset") not in (None, 0, 0.0) else None,
            "colorinterp": b.get("colorInterpretation", "").lower() or None,
            "statistics": {k: float(md[f"STATISTICS_{k.upper()}"]) for k in ("minimum", "maximum", "mean", "stddev", "valid_percent")
                           if f"STATISTICS_{k.upper()}" in md} or None})
    return {"crs": f"EPSG:{proj['proj:epsg']}" if proj.get("proj:epsg") else None,
            "width": info["size"][0], "height": info["size"][1],
            "transform": proj.get("proj:transform"),
            "bbox_native": [min(corners_x), min(corners_y), max(corners_x), max(corners_y)],
            "bbox": [min(xs), min(ys), max(xs), max(ys)], "bands": bands,
            "resolution": abs(info["geoTransform"][1])}


def stretch(band: dict) -> tuple[float, float] | None:
    """Display range: mean ± 2 standard deviations, within the minimum and maximum."""
    st = band.get("statistics") or {}
    if not {"minimum", "maximum"} <= st.keys():
        return None
    if "mean" in st and "stddev" in st:
        return max(st["minimum"], st["mean"] - 2 * st["stddev"]), min(st["maximum"], st["mean"] + 2 * st["stddev"])
    return st["minimum"], st["maximum"]


def thumbnail(cog: Path, dest: Path, desc: dict, size: int = 512) -> bool:
    """RGB(A) as is; a single band through viridis, stretched to its statistics."""
    bands = desc["bands"]
    if dest.exists() and (dest.stat().st_mtime >= cog.stat().st_mtime or not available()):
        return True  # drawn by an earlier release, and the COG has not changed since (or GDAL is missing here)
    try:
        if len(bands) >= 3:
            sel = [x for i in range(1, min(len(bands), 4) + 1) for x in ("-b", str(i))]
            subprocess.run(["gdal_translate", *NO_PAM, "-q", "-of", "PNG", *sel, "-outsize", str(size), "0", "-r", "average",
                            str(cog), str(dest)], check=True)
        else:
            with tempfile.TemporaryDirectory() as t:
                small, ramp = Path(t) / "small.tif", Path(t) / "ramp.txt"
                subprocess.run(["gdal_translate", *NO_PAM, "-q", "-outsize", str(size), "0", "-r", "average",
                                str(cog), str(small)], check=True)
                lo_hi = stretch(bands[0])
                ramp.write_text(RAMP if not lo_hi else "".join(
                    (f"{lo_hi[0] + float(l.split('%')[0]) / 100 * (lo_hi[1] - lo_hi[0])!r}{l[l.index('%') + 1:]}\n"
                     if "%" in l else l + "\n") for l in RAMP.splitlines()))
                subprocess.run(["gdaldem", "color-relief", *NO_PAM, "-q", "-alpha", "-of", "PNG",
                                str(small), str(ramp), str(dest)], check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def available() -> bool:
    return all(shutil.which(t) for t in ("gdal_translate", "gdalinfo", "gdaldem"))
