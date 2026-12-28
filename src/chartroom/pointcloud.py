"""Point clouds: LAS/LAZ files merged into one COPC (Cloud Optimized Point Cloud) beside the lake.

DuckLake holds no point clouds. A COPC is a LAZ 1.4 file whose points are ordered in an octree, so a
client reads only the area and the level of detail it shows, by HTTP range request (QGIS, PDAL,
the copc.io and Potree viewers). It keeps the source's coordinate system and scale: coordinates are
exact, every point is kept. COPC needs point format 6 to 8: a LAS 1.2 scan angle (whole degrees)
becomes LAS 1.4's 0.006° steps (5° → 4.998°).

untwine (streaming, low memory) builds the COPC; PDAL describes it and draws its thumbnail. Both
come from conda-forge in ``var/tools/pdal`` (``scripts/tools.sh``), or from the PATH, or from
``CHARTROOM_PDAL_BIN``. The description goes in ``meta.pointclouds``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import raster
from .config import SETTINGS

EXTENSIONS = {".las", ".laz"}
COPC = "application/vnd.laszip+copc"


def tool(name: str) -> str | None:
    for d in (os.environ.get("CHARTROOM_PDAL_BIN"), str(SETTINGS.var / "tools" / "pdal" / "bin")):
        if d and (Path(d) / name).is_file():
            return str(Path(d) / name)
    return shutil.which(name)


def available() -> bool:
    return bool(tool("untwine") and tool("pdal"))


def _pdal(*args: str) -> dict:
    out = subprocess.run([tool("pdal"), *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def has_crs(path: Path) -> bool:
    return bool(_pdal("info", "--metadata", str(path))["metadata"].get("srs", {}).get("wkt"))


def to_copc(files: list[Path], dest: Path, srs: str | None = None) -> dict:
    """Merge LAS/LAZ files into one COPC. ``srs`` is assigned when the files carry no CRS (the
    source record's, e.g. EPSG:2154); a CRS in the files wins."""
    if not available():
        raise RuntimeError("untwine and pdal not found: run scripts/tools.sh (conda-forge, no sudo)")
    assign = srs if srs and not has_crs(files[0]) else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".untwine-") as t:
        inputs = Path(t) / "in"
        inputs.mkdir()
        for f in files:  # only the chosen files, whatever else their folder holds
            (inputs / f.name).symlink_to(f.resolve())
        tmp = Path(t) / dest.name
        subprocess.run([tool("untwine"), "-i", str(inputs), "-o", str(tmp), "--temp_dir", str(Path(t) / "work"),
                        *(["--a_srs", assign] if assign else [])], check=True, capture_output=True, text=True)
        tmp.replace(dest)
    return {"tool": "untwine", "files": len(files), "assigned_srs": assign}


def describe(path: Path) -> dict:
    """Points, bounds, CRS, dimensions and point format of a COPC, from pdal info."""
    s = _pdal("info", "--summary", str(path))["summary"]
    m = _pdal("info", "--metadata", str(path))["metadata"]
    dims = _pdal("info", "--schema", str(path))["schema"]["dimensions"]
    b = s["bounds"]
    cid = (s.get("srs") or {}).get("json", {}).get("id") or {}
    crs = f"{cid['authority']}:{cid['code']}" if cid.get("code") else None
    native = [b["minx"], b["miny"], b["maxx"], b["maxy"]]
    area = (b["maxx"] - b["minx"]) * (b["maxy"] - b["miny"])
    return {"count": s["num_points"], "crs": crs, "bbox_native": native, "bbox": lonlat_bbox(native, crs),
            "z": [b["minz"], b["maxz"]], "schemas": [{"name": d["name"], "size": d["size"], "type": d["type"]} for d in dims],
            "density": round(s["num_points"] / area, 2) if area and crs and crs != "EPSG:4326" else None,
            "las": f"{m.get('major_version')}.{m.get('minor_version')}", "point_format": m.get("dataformat_id"),
            "scale": [m.get("scale_x"), m.get("scale_y"), m.get("scale_z")], "copc": bool(m.get("copc"))}


def lonlat_bbox(native: list[float], crs: str | None) -> list[float]:
    """The bounding box in lon/lat (corners and edge midpoints transformed by gdaltransform)."""
    if not crs or crs == "EPSG:4326":
        return native
    x0, y0, x1, y1 = native
    pts = [(x, y) for x in (x0, (x0 + x1) / 2, x1) for y in (y0, (y0 + y1) / 2, y1)]
    out = subprocess.run(["gdaltransform", "-s_srs", crs, "-t_srs", "EPSG:4326", "-output_xy"],
                         input="\n".join(f"{x} {y}" for x, y in pts), capture_output=True, text=True, check=True).stdout
    # gdaltransform writes x y in GIS order (lon lat), whatever the authority's axis order
    ll = [tuple(map(float, line.split()[:2])) for line in out.strip().splitlines()]
    lons, lats = [p[0] for p in ll], [p[1] for p in ll]
    return [round(min(lons), 7), round(min(lats), 7), round(max(lons), 7), round(max(lats), 7)]


def thumbnail(copc: Path, dest: Path, desc: dict, size: int = 512) -> bool:
    """Highest point per cell, through viridis, from the coarse levels of the octree only (the
    COPC's point: a few percent of the file is read)."""
    x0, y0, x1, y1 = desc["bbox_native"]
    res = max(x1 - x0, y1 - y0) / size
    try:
        with tempfile.TemporaryDirectory() as t:
            grid = Path(t) / "z.tif"
            pipeline = [{"type": "readers.copc", "filename": str(copc), "resolution": res},
                        {"type": "writers.gdal", "filename": str(grid), "resolution": res, "output_type": "max",
                         "data_type": "float32", "nodata": -9999, "gdaldriver": "GTiff"}]
            subprocess.run([tool("pdal"), "pipeline", "--stdin"], input=json.dumps(pipeline), text=True,
                           capture_output=True, check=True)
            return raster.thumbnail(grid, dest, raster.describe(grid), size)
    except (subprocess.CalledProcessError, FileNotFoundError, TypeError):
        return False
