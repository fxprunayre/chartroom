"""List every public Sextant record (UUID, type, harvested, owner group) and draw a reproducible random sample.

    uv run python scripts/sextant_sample.py --n 500 --seed 1
writes scale/sextant-records.tsv (the whole list, as of today) and scale/sample-<n>.txt (the UUIDs to import).
Records already in the lake are left out of the sample.
"""
import argparse
import csv
import random
from datetime import date
from pathlib import Path

from chartroom import lake
from chartroom.http import post_json

API = "https://sextant.ifremer.fr/geonetwork/srv/api/search/records/_search"
FIELDS = ["uuid", "resourceType", "isHarvested", "groupOwner"]
OUT = Path(__file__).resolve().parent.parent / "scale"


def all_records() -> list[dict]:
    q = {"bool": {"must": [{"term": {"isTemplate": "n"}}]}}
    rows, after = [], None
    while True:
        body = {"size": 2000, "_source": FIELDS, "query": q, "sort": [{"uuid": "asc"}], "track_total_hits": True}
        if after:
            body["search_after"] = after
        hits = post_json(API, body)["hits"]["hits"]
        if not hits:
            return rows
        for h in hits:
            s = h["_source"]
            rows.append({"uuid": s["uuid"], "type": (s.get("resourceType") or [""])[0],
                         "harvested": str(s.get("isHarvested")).lower() in ("true", "y"), "group": s.get("groupOwner")})
        after = hits[-1]["sort"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    OUT.mkdir(exist_ok=True)
    rows = all_records()
    with open(OUT / "sextant-records.tsv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["uuid", "type", "harvested", "group"], delimiter="\t")
        w.writeheader()
        w.writerows(rows)
    con = lake.connect(read_only=True)
    known = {r[0] for r in lake.rows(con, "SELECT id FROM lk.meta.resources")}
    pool = sorted(r["uuid"] for r in rows if r["uuid"] not in known)
    sample = random.Random(a.seed).sample(pool, a.n)
    (OUT / f"sample-{a.n}.txt").write_text(
        f"# {a.n} random public Sextant records (seed {a.seed}), drawn {date.today()} from {len(rows)} records\n"
        + "\n".join(sample) + "\n")
    print(f"{len(rows)} records listed, {a.n} sampled → {OUT / f'sample-{a.n}.txt'}")


if __name__ == "__main__":
    main()
