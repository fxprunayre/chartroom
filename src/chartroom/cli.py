"""Command line: ``chartroom <command>`` (PLAN.md §4.3)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import lake
from .config import SETTINGS


def cmd_init(a):
    con = lake.connect()
    lake.init(con)
    print(f"lake ready: {SETTINGS.catalog_file} (DATA_PATH {SETTINGS.stac}/)")


def cmd_vocab(a):
    from . import vocab
    con = lake.connect()
    if a.which == "fleet":
        print(f"fleet: {vocab.load_fleet(con)} concepts")
    elif a.which == "iho":
        print(f"iho-sea-areas: {vocab.load_iho(con)} concepts")
    elif a.which == "table":
        labels = dict(x.split(":", 1) for x in a.labels.split(","))
        n = vocab.from_table(con, a.table, a.scheme, a.id_col, labels, {"en": a.title or a.scheme}, a.resource,
                             where=a.where)
        print(f"{a.scheme}: {n} concepts from lake table {a.table}")


def cmd_import_gn(a):
    import time
    from .geonetwork import GeoNetwork, import_metadata, import_record, refresh_views
    uuids = list(a.uuid or [])
    if a.uuid_file:  # one UUID per line; '#' starts a comment
        uuids += [l.split("#")[0].strip() for l in open(a.uuid_file) if l.split("#")[0].strip()]
    if not uuids:
        raise SystemExit("give --uuid or --uuid-file")
    con = lake.connect()
    gn = GeoNetwork(a.url)
    report = open(a.report, "a") if a.report else None
    failed = 0
    t_all = time.monotonic()
    if len(uuids) > 1 and not (a.with_data or a.with_children or a.layer or a.data_source or a.select):
        # metadata only: batched (one search request and one lake snapshot per batch, parallel fetches)
        def on_result(r):
            if report:
                report.write(json.dumps(r, default=str, ensure_ascii=False) + "\n")
                report.flush()
        res = import_metadata(con, gn, uuids, force=a.force, workers=a.workers, batch=a.batch, on_result=on_result)
        failed = sum(1 for r in res if "error" in r)
        print(f"{len(uuids)} records in {time.monotonic() - t_all:.0f} s, {failed} failed")
        refresh_views(con, gn)
        return
    for i, uuid in enumerate(uuids, 1):
        print(f"import {uuid}" + (f"  [{i}/{len(uuids)}]" if len(uuids) > 1 else ""))
        t0 = time.monotonic()
        try:
            r = import_record(con, gn, uuid, with_data=a.with_data, with_children=a.with_children, depth=a.depth,
                              layer=a.layer, data_source=a.data_source, select=a.select, force=a.force)
        except Exception as e:  # one bad record must not stop a batch
            if len(uuids) == 1:
                raise
            failed += 1
            r = {"uuid": uuid, "error": f"{type(e).__name__}: {e}"}
            print(f"  FAILED: {r['error']}")
        r["seconds"] = round(time.monotonic() - t0, 3)
        if report:
            report.write(json.dumps(r, default=str, ensure_ascii=False) + "\n")
            report.flush()
        if a.verbose:
            print(json.dumps(r, indent=2, default=str))
    if len(uuids) > 1:
        print(f"{len(uuids)} records in {time.monotonic() - t_all:.0f} s, {failed} failed")
    refresh_views(con, gn)


def cmd_release(a):
    from . import release
    release.run()


def cmd_serve(a):
    from .serve import serve
    serve(SETTINGS.public, a.port)


def cmd_sql(a):
    con = lake.connect(read_only=True)
    if a.query:
        cur = con.execute(a.query)
        names = [d[0] for d in cur.description]
        print(" | ".join(names))
        for row in cur.fetchall():
            print(" | ".join("" if v is None else str(v) for v in row))
    else:
        subprocess.run(["duckdb", "-cmd", f"INSTALL ducklake; INSTALL spatial; LOAD spatial; "
                                          f"ATTACH 'ducklake:{SETTINGS.catalog_file}' AS lk (READ_ONLY, DATA_PATH '{SETTINGS.stac}/', OVERRIDE_DATA_PATH true); USE lk;"])


def use_tools(env: Path) -> None:
    """Find the tools scripts/tools.sh installs (a conda-forge environment), after any on the system.

    When GDAL comes from there, also point PROJ and GDAL at the environment's data, as conda's activation
    would: its Python tools (gdal_edit, gdal_calc) can't find proj.db without PROJ_DATA ("Open of
    …/share/proj failed"), while its C tools find it on their own. A system GDAL keeps its own data.
    """
    bin_ = env / "bin"
    if not bin_.is_dir():
        return
    if str(bin_) not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(bin_)
    gdal = shutil.which("gdalinfo")
    if gdal and Path(gdal).resolve().parent == bin_.resolve():
        for var, sub in (("PROJ_DATA", "share/proj"), ("GDAL_DATA", "share/gdal")):
            if (env / sub).is_dir():
                os.environ.setdefault(var, str(env / sub))


def main(argv=None):
    # GDAL, PDAL, untwine and tippecanoe from scripts/tools.sh (conda-forge, no sudo), after the system's own
    use_tools(SETTINGS.var / "tools" / "pdal")
    p = argparse.ArgumentParser(prog="chartroom", description="Chartroom: a catalogue of data and metadata on DuckLake, Portolan STAC and OGC API Records")
    sub = p.add_subparsers(required=True)
    sub.add_parser("init", help="create the authoring lake and schemas").set_defaults(fn=cmd_init)

    v = sub.add_parser("vocab", help="load a vocabulary")
    v.add_argument("which", choices=["fleet", "iho", "table"])
    v.add_argument("--table", help="lake table (schema.table) for 'table'")
    v.add_argument("--scheme")
    v.add_argument("--id-col")
    v.add_argument("--labels", help="col:lang,... e.g. srm_fr:fr,srm_en:en")
    v.add_argument("--title")
    v.add_argument("--resource", help="resource id the table belongs to")
    v.add_argument("--where", help="SQL condition on the rows that become concepts, e.g. \"LOCODE NOT LIKE '%%xxx'\"")
    v.set_defaults(fn=cmd_vocab)

    i = sub.add_parser("import", help="import from a source catalogue")
    isub = i.add_subparsers(required=True)
    g = isub.add_parser("geonetwork", help="import GeoNetwork records by UUID")
    g.add_argument("--url", default="https://sextant.ifremer.fr/geonetwork")
    g.add_argument("--uuid", nargs="+")
    g.add_argument("--uuid-file", help="file with one UUID per line")
    g.add_argument("--report", help="append one JSON line per record (result, error, seconds) to this file")
    g.add_argument("--with-data", action="store_true")
    g.add_argument("--with-children", action="store_true")
    g.add_argument("--depth", type=int, default=1)
    g.add_argument("--layer", help="WFS layer to use when the record has several")
    g.add_argument("--data-source", help="data source entered by hand: URL#layer (WFS) or URL (download)")
    g.add_argument("--select", help="regex on download links (name, URL, description): use every match, e.g. the dates of "
                                    "a raster series (one STAC item each) or a zip and a spreadsheet (one lake table per kind of file)")
    g.add_argument("--force", action="store_true", help="fetch and map records again even when unchanged (change date, XML)")
    g.add_argument("--workers", type=int, default=4, help="parallel fetches, metadata-only imports of several records (default 4)")
    g.add_argument("--batch", type=int, default=100, help="records per batch and lake snapshot, metadata-only imports (default 100)")
    g.add_argument("-v", "--verbose", action="store_true")
    g.set_defaults(fn=cmd_import_gn)

    sub.add_parser("release", help="compact, derive, generate STAC/Records/views, freeze").set_defaults(fn=cmd_release)
    s = sub.add_parser("serve", help="serve public/ with Range + CORS")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(fn=cmd_serve)
    q = sub.add_parser("sql", help="query the authoring lake (or open the duckdb shell)")
    q.add_argument("query", nargs="?")
    q.set_defaults(fn=cmd_sql)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
