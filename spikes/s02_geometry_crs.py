import duckdb, sys, glob
root=sys.argv[1]; con=duckdb.connect()
for e in ("ducklake","spatial"): con.load_extension(e)
con.sql(f"ATTACH 'ducklake:{root}/a2.ducklake' AS lk (DATA_PATH '{root}/pub2/')")
for t,ty in (("crs84","GEOMETRY('OGC:CRS84')"),("l93","GEOMETRY('EPSG:2154')")):
    try:
        con.sql(f"CREATE TABLE lk.{t}(id INT, geom {ty})")
        con.sql(f"INSERT INTO lk.{t} SELECT i, ST_Point(i/10, 45+i/10) FROM range(1000) r(i)")
        f=con.sql(f"SELECT data_file FROM ducklake_list_files('lk','{t}')").fetchall()[0][0]
        print(t, con.sql(f"SELECT name, logical_type FROM parquet_schema('{f}') WHERE name='geom'").fetchall())
        print("  meta cols:", [c for c in con.sql(f"DESCRIBE SELECT * FROM parquet_metadata('{f}')").fetchall() if 'geo' in c[0]])
        print("  geo stats:", con.sql(f"SELECT * EXCLUDE (file_name) FROM parquet_metadata('{f}') WHERE path_in_schema='geom'").df().filter(like='geo').to_dict('records') if False else con.sql(f"SELECT geo_bbox, geo_types FROM parquet_metadata('{f}') WHERE path_in_schema='geom'").fetchall())
    except Exception as ex: print(t, "ERR", str(ex)[:300])
print(con.sql("SELECT table_name, column_name, column_type FROM __ducklake_metadata_lk.ducklake_column c JOIN __ducklake_metadata_lk.ducklake_table t USING(table_id) WHERE column_name='geom'").fetchall())
