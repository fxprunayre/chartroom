"""Spike S3/S4/S6 + geometry: DuckLake layout, paths, compaction, geometry output."""
import duckdb, os, sys, glob
root = sys.argv[1]
con = duckdb.connect()
for ext in ("ducklake", "spatial"):
    con.install_extension(ext); con.load_extension(ext)
print(con.sql("select extension_name, extension_version from duckdb_extensions() where extension_name in ('ducklake','spatial','httpfs')").fetchall())
con.sql(f"ATTACH 'ducklake:{root}/authoring.ducklake' AS lk (DATA_PATH '{root}/public/')")
con.sql("CREATE SCHEMA lk.insee")
con.sql("CREATE TABLE lk.insee.communes (code VARCHAR, name VARCHAR, geom GEOMETRY)")
con.sql("INSERT INTO lk.insee.communes VALUES ('01001','A', ST_Point(5,46)), ('01002','B', ST_Point(5.1,46.1))")
con.sql("INSERT INTO lk.insee.communes VALUES ('01004','C', ST_Point(5.2,46.2))")
print("files after 2 inserts:", sorted(os.path.relpath(p, root) for p in glob.glob(f"{root}/public/**/*.parquet", recursive=True)))
print(con.sql("SELECT * FROM ducklake_list_files('lk','communes', schema => 'insee')").fetchall())
# metadata about paths
print(con.sql("SELECT schema_name, path, path_is_relative FROM __ducklake_metadata_lk.ducklake_schema").fetchall())
print(con.sql("SELECT table_name, path, path_is_relative FROM __ducklake_metadata_lk.ducklake_table").fetchall())
# compaction
con.sql("CALL ducklake_merge_adjacent_files('lk')")
print("after merge list_files:", con.sql("SELECT data_file FROM ducklake_list_files('lk','communes', schema => 'insee')").fetchall())
# full delete + insert: delete files?
con.sql("BEGIN; DELETE FROM lk.insee.communes; INSERT INTO lk.insee.communes VALUES ('01001','A2', ST_Point(5,46)); COMMIT;")
print("after replace list_files:", con.sql("SELECT data_file, delete_file FROM ducklake_list_files('lk','communes', schema => 'insee')").fetchall())
# partial delete -> delete file?
con.sql("INSERT INTO lk.insee.communes VALUES ('01005','D', ST_Point(5.3,46.3))")
con.sql("DELETE FROM lk.insee.communes WHERE code='01005'")
print("after partial delete:", con.sql("SELECT data_file, delete_file FROM ducklake_list_files('lk','communes', schema => 'insee')").fetchall())
print("snapshots:", con.sql("SELECT snapshot_id, changes FROM ducklake_snapshots('lk')").fetchall()[-3:])
# geometry parquet metadata
f = con.sql("SELECT data_file FROM ducklake_list_files('lk','communes', schema => 'insee') LIMIT 1").fetchall()[0][0]
print("geo kv:", con.sql(f"SELECT decode(key), left(decode(value),200) FROM parquet_kv_metadata('{f}')").fetchall())
print("schema:", con.sql(f"SELECT name, type, logical_type FROM parquet_schema('{f}')").fetchall())
