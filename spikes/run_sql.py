"""Run a .sql file statement by statement in a fresh DuckDB (``.print`` lines are echoed)."""
import sys, time, duckdb
con = duckdb.connect()
buf = []
for line in open(sys.argv[1]):
    if line.startswith(".print"):
        print("\n" + line[6:].strip().strip("'")); continue
    if line.strip().startswith("--") or not line.strip():
        continue
    buf.append(line)
    if line.rstrip().endswith(";"):
        sql = "".join(buf); buf = []
        t = time.time()
        cur = con.execute(sql)
        if cur.description:
            names = [d[0] for d in cur.description]
            print(" | ".join(names))
            for r in cur.fetchall():
                print(" | ".join("" if v is None else str(v) for v in r))
            print(f"  ({time.time() - t:.2f}s)")
