"""Spike S11 (partial): terrio readers -> Arrow -> DuckDB."""
import sys, time, terrio, duckdb
con = duckdb.connect(); con.load_extension("spatial")
for src in sys.argv[1:]:
    t = time.time()
    try:
        ds = terrio.open_vector(src)
        for lyr in ds.layers:
            print(f"\n{src}\n  layer={lyr.name} type={lyr.geometry_type} crs={str(lyr.crs)[:40]} fields={lyr.fields if not callable(lyr.fields) else lyr.fields()}"[:400])
            l84 = lyr.to_crs("EPSG:4326")
            tbl = l84.to_arrow()
            con.register("t", tbl)
            print("  duck schema:", con.sql("DESCRIBE t").fetchall())
            print("  rows:", con.sql("SELECT count(*) FROM t").fetchall(), f"{time.time()-t:.1f}s")
            print("  sample:", [tuple(str(v)[:40] for v in r) for r in con.sql("SELECT * EXCLUDE (geometry) FROM t LIMIT 2").fetchall()] if 'geometry' in [c[0] for c in con.sql('DESCRIBE t').fetchall()] else con.sql("SELECT * FROM t LIMIT 1").fetchall())
            con.unregister("t")
    except Exception as ex:
        print(src, "ERR", type(ex).__name__, str(ex)[:300])
