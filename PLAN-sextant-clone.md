# Plan: a full Sextant clone

Status: ideas and measurements, 2026-12-23; release and import bottlenecks fixed 2026-12-24 (§2, tests 1b and 1c). The full import itself is not scheduled yet. This file collects what a full import of Sextant would need, so the attempt can be planned when we decide to make it. It complements [PLAN.md](PLAN.md) (milestone M7) and is updated after each scale test.

---

## 1. What "full clone" means

Sextant has **15,795 public records** (listed 2026-12-23 in [scale/sextant-records.tsv](scale/sextant-records.tsv)). A clone can stop at any of these tiers:

| Tier | Records | What it adds | Rough size | Rough first-run time |
|---|---|---|---|---|
| T1. Metadata | 15,795 | Every record searchable, with portals, tags, relations, overviews linked | ~0.4 GB in the lake (§3) | ~50 min at the rate of test 1c (was ~9 h); an unchanged re-harvest ~2 min |
| T2. Sextant WFS layers | ~780 | Vector data as GeoParquet + PMTiles, SQL and maps | ~1–2 GB data, as much in tiles | a few hours, mostly tiling |
| T3. File downloads | ~5,500 | Shapefiles, GeoTIFF, CSV, zips → lake tables, COGs | ~100–400 GB | 1–3 days on one machine |
| T4. NetCDF / THREDDS / EMODnet grids | ~500–2,000 | Datacubes (virtual or derived), see PLAN.md M7 "Model outputs as datacubes" | TB at source; small if virtual | open |
| Not importable as data | ~3,200 | Only internal paths (`FILE`, `COPYFILE`) or a WMS: metadata only | — | — |

T1 is the realistic first target; T2 is a cheap second step. T3 and T4 need the data-side changes in §4.3 and a size policy.

### What Sextant holds (measured 2026-12-23)

- **Types:** 11,457 datasets, 2,300 series, 1,181 publications, 350 non-geographic datasets, 100 static maps, 89 initiatives, 86 services, 80 software, 55 maps, 39 repositories, 24 applications, 18 documents.
- **Harvested from other catalogues:** 1,996. Decide whether to import them or link to their origin (§6, Q3).
- **Data links:** 5,568 records have a download or WFS link. By host: EMODnet 1,623, SEANOE 1,359, `sextant_data` files 1,139, Sextant WFS 779 (869 with any WFS), THREDDS/OPeNDAP 534.
- **Formats declared:** NetCDF ~2,000, Shapefile 1,684, GeoTIFF 1,053, CSV 655.
- **Download sizes** (sample of 300 records, 442 file links; sizes known for 149, SEANOE reports none): median 0.4 MB, p75 9 MB, p90 115 MB, p99 1.2 GB, max 1.9 GB, mean 45 MB. The largest are EMODnet NetCDF.
- **WFS layer sizes** (14 of 40 layers sampled returned a count): median 85 features, p90 7,700, max 8,763.

---

## 2. Scale test 1: 500 random records, metadata only (2026-12-23)

**How:** `scripts/sextant_sample.py --n 500 --seed 1` lists all public records and draws 500 not already in the lake ([scale/sample-500.txt](scale/sample-500.txt)). They were imported into the pilot lake with

```sh
uv run chartroom import geonetwork --uuid-file scale/sample-500.txt --report var/scale/import-500.jsonl
uv run chartroom release
```

The sample: 357 datasets, 79 series, 38 publications, 11 non-geographic datasets, 15 others; 71 harvested; 89 owner groups; 137 portals.

### Import

| Measure | Result |
|---|---|
| Total | **1,012 s for 500 records** (one at a time, one process) |
| Per record | median 1.1 s, p90 2.0 s, p99 19 s, max 132 s |
| Records with WMS links (161) | median 1.5 s, **63% of the total time**: each import downloads the WMS styles (SLD), which only matter for data with tiles. Some WMS servers answer slowly (61 s, 132 s) |
| Records without WMS (338) | median 1.0 s |
| Failures | 1: `ifremer.fr/98803`, an identifier with a slash, not URL-encoded (404) |
| Lake snapshots | +1,344 (2.7 per record: the group labels are rewritten at every import, then the record) |
| Authoring catalog file | 12.9 → 26.5 MB, back to 12.9 MB after the release's compaction |
| Record metadata (Parquet, `public/stac/meta`) | 13.5 MB for 523 records, ~26 KB per record (mostly the source XML and the index document) |
| Series whose parent isn't in the sample | 31 records |

### Release

| Step | 24 resources | 524 resources | What grows |
|---|---|---|---|
| Spatial tags (`derive`) | seconds | **3 min** | overlap areas computed between every record's box and every sea-area tile it meets (88 s), plus per-resource queries |
| Resource records (`records/`) | — | 32 s | per-record lake queries (~12 ms each) |
| Search index (`search.build`) | — | **107 s**: 44 s in 3,600 small lake queries, 62 s in Pagefind | per-record queries; Pagefind fed one record at a time |
| Whole release | ~1.5 min | **6 min** | |

### Scale test 1b: release bottlenecks fixed (2026-12-24)

Same 524 resources, after the fixes below. Outputs compared with the 6-minute release: identical spatial tags (1,545 + 5 coastal), identical views, the same records (portal lists now sorted), and the same resource pages, except that data values with equal counts are now sorted by value (4 pages that cut the list at 200 values show a slightly different 200). `portolan check` conforms, tests pass, the searches return the same results.

| Step | Before | After | Fix |
|---|---|---|---|
| Spatial tags | 3 min | **27 s** | Sea-area tiles read once into a temp table with an R-tree; all record boxes tagged in one join; the overlap area is only computed for tiles on a box's edge (a tile inside the box counts its whole area); the 1 km coastal test only runs where a record meets no area. 22 s of the 27 s are the lake tables with geometries (13 s for the 8,579 cruise tracks), which don't grow with records |
| Records | 32 s | **< 1 s** | One query per table, grouped by record (`lake.by_resource`), instead of ~5 queries per record |
| Search index | 107 s | **15 s** | Same for the search content and related records (lake queries: < 1 s in total). Pagefind: its Python wrapper (1.6.0) sleeps 0.1 s before reading each answer; that delay is removed during the build (`search._NoPollDelay`), and records are sent 200 at a time |
| Home page | 491 KB | **68 KB** | Lists the resources with data, then the 30 latest metadata records, with a link to search for all |
| Whole release | **6 min 4 s** | **1 min 21 s** | The release now logs each step's duration (`step times:`) |

What's left: compaction and derivation ~40–50 s (concept closure and closeMatch ~7 s, data tables ~22 s, value index ~3 s), collections ~8 s, views ~4 s, search ~15 s (Pagefind ~13 s, ~25 ms per record).

**Repeat harvest:** importing the same 500 again takes **302 s** (0.6 s per record, all skipped as unchanged): two requests per record to Sextant, and still one lake snapshot per record (the group labels are rewritten). At Sextant's size that's ~2.6 h to find out nothing changed, hence the incremental harvest by `changeDate` (§4.1).

### Scale test 1c: import bottlenecks fixed (2026-12-24)

Same 500 records, metadata only. "Forced" re-fetches and re-maps every record (`--force`), which is what a first import does, minus creating the group and portal rows.

| Measure | Before (test 1) | After |
|---|---|---|
| First import / forced re-import of 500 | 1,012 s (median 1.1 s per record) | **96 s** (19 s per batch of 100) |
| Repeat harvest, nothing changed | 302 s | **3 s** |
| Lake snapshots, 500 records | +1,344 (first), +500 (repeat) | **+5** (one per batch), **0** for an unchanged repeat |
| `ifremer.fr/98803` | 404 | imported (id URL-encoded) |

What changed, in `geonetwork.import_metadata` and `http.py`:

- **One search request per 100 records** for the index documents, instead of one per record.
- **Unchanged without the XML:** a record whose `changeDate` and mapper version are unchanged stops there. A record with a new `changeDate` but the same XML only gets its date updated. `--force` bypasses both.
- **Parallel fetches:** 4 threads fetch XML, overview images and WMS styles, on one shared connection pool (keep-alive: no TLS handshake per request). The old throttle (0.3 s between requests, a new connection each time) became at most 4 requests at once per host, starting 0.1 s apart.
- **WMS styles only for records with data:** the release fetches any missing style itself.
- **Overview images:** checked only when the URL is new (size and checksum reused otherwise), with a 10 s timeout; a host that times out is skipped for the rest of the run. One image on `podaac.jpl.nasa.gov` took 60 s to fail and held its whole batch.
- **One transaction per batch,** with set-based deletes; group labels are written only when they change.
- **Resource ids in file names:** `lake.path_id` writes characters other than letters, digits, `.`, `_`, `-` as `~XX`. The record with a slash needed it (the release failed on `r/ifremer.fr/98803.html`); it also renames the 56 pages with a colon or space in their id (`r/seanoe~3A119166.html`).

Checks: the forced re-import wrote the same rows as before (resources, distributions, relations, membership, source XML and checksums), except 5 overview checksums from `portail.indigeo.fr`, which returns a different 10,733-byte response for every image (probably an error page, not an image; to check by content type). After the release, spatial tags and `sharesCitation` relations were identical to before. `portolan check` conforms; 15 tests pass.

What's left: a batch takes ~19 s, set by the 0.1 s spacing (~175 Sextant requests per batch: 100 XML, ~75 overview images). Going faster means asking Sextant for a higher rate (Q4). Batches wait for their slowest record; a pipeline across batches would hide the 10 s image timeouts.

### Published tree

| Part | 24 resources | 524 resources | Per record |
|---|---|---|---|
| Frozen catalog (`current.ducklake`) | 5.26 MB | **5.26 MB** | 0: record metadata are rows in Parquet files, not catalog entries. The catalog grows with tables, files and statistics |
| Pagefind index | 8.9 MB | 10.1 MB | ~2.4 KB (the browser only loads the chunks for the words searched) |
| `records/` (OGC API Records) | 0.4 MB | 4.6 MB | ~8.9 KB |
| `r/` resource pages | 0.3 MB | 3.0 MB | ~5.7 KB |
| Home page `index.html` | 35 KB | **491 KB** | ~0.9 KB: it lists every resource |
| Views (portals) | — | 151 view files | one per portal |

### In the browser (524 resources)

| Action | Downloaded | Time |
|---|---|---|
| SQL console: attach the lake | 15.5 MB engine and extensions (once) + **5.26 MB catalog**, as with 24 resources | — |
| `count(*)` on `meta.resources` | 0.19 MB | 0.2 s |
| `type, count(*)` on `meta.resources` | 1.2 MB of data files (~2.3 KB per record: ~37 MB at 15.8k) | 0.3 s |
| Lake overview (`?q=lake`) | 0.2 MB | 0.4 s |
| Search page, all 523 records | 0.9 MB | 1.1 s |
| Search "Bay of Biscay" (110 results) | **5.2 MB, of which 5.1 MB are result images**: the Sextant overviews are loaded full size as thumbnails | 1.2 s |
| Search "chlorophylle" (17 results) | 0.3 MB | 5–14 s, waiting on external image hosts |

### Extrapolated to 15,795 records

| | Estimate |
|---|---|
| Import | ~9 h before the fixes; **~50 min** at the rate of test 1c (0.19 s per record); an unchanged re-harvest ~2 min (158 search requests) |
| Lake snapshots | ~43,000 before the fixes; ~160 (one per batch of 100) |
| Record metadata in Parquet | ~0.4 GB |
| Release | ~3 h before the fixes; **~10–15 min after** (spatial bbox join and Pagefind grow with records: ~2 min and ~7 min; the rest is mostly fixed cost). To be confirmed by scale test 2 |
| Home page | ~15 MB before the fixes; now fixed size (~70 KB) |
| `records/` + `r/` | ~140 MB + ~90 MB, ~32,000 files |
| Pagefind | ~45 MB on disk, still fine for searching |

These are linear extrapolations.

---

## 3. Size of the full T1 lake

- **Metadata rows:** ~26 KB per record compressed → ~0.4 GB for 15.8k. The source XML is most of it; it could move to its own table (or files) that the browser never reads.
- **Catalog file:** unchanged by the number of records. It grows with the number of lake tables (T2/T3: one or more per dataset), their files and column statistics. Expected 10–30 MB at T3 scale, untested.
- **Value index:** grows with data (T2/T3), not with metadata.

---

## 4. Ideas, by area

### 4.1 Harvesting (import)

- ~~**Download WMS styles only when the data is imported**~~ done (test 1c): only for records with data.
- ~~**Batch writes**~~ done (test 1c): one transaction per 100 records; group labels written only when they change.
- ~~**Fetch in parallel, write once**~~ done (test 1c): 4 workers, at most 4 requests at once and 10 a second per host. The rate is now the limit: agree on it with the Sextant team (Q4). Still to do: pipeline batches so one slow record doesn't hold the next batch.
- **Incremental harvest:** ~~skip unchanged records by `changeDate`~~ done (test 1c: one search request per 100 records, no XML). Still to do: ask only for records changed since the last run (a `changeDate` range query) and detect deletions by comparing the full UUID list (§1 list takes 8 s).
- **Force re-mapping:** ~~`--force`~~ done (re-downloads everything). Still to do: `--remap` from the stored XML and index document, without network.
- **Overview images:** ~~checked once per URL, short timeout~~ done (test 1c). Still to do: check the content type (`portail.indigeo.fr` returns the same-size non-image for every URL); re-check with HEAD/ETag.
- ~~**Identifiers**~~ done (test 1c): URL-encoded in API requests, `~XX` in file names.
- **Series:** import parents before children, or import everything and resolve relations at release (31 of 500 had a missing parent).
- **Harvested records** (1,996): import with their origin catalogue recorded, or keep a link only (Q3).
- **Run report:** the `--report` JSON lines (seconds, links, errors) per record, summarised at the end; keep a retry list for failures.

### 4.2 Release

- ~~**Set-based derivation**~~ done (test 1b). Still to do: re-tag only records whose bbox changed.
- ~~**No per-record lake queries**~~ done for records, search and resource pages (test 1b).
- ~~**Pagefind fed one record at a time**~~ fixed (test 1b). Report the 0.1 s delay to the Pagefind project so the workaround can go; ~25 ms per record remain (~7 min at 15.8k).
- **Incremental release:** regenerate pages, records and collections only for resources changed since the last released snapshot (DuckLake change feed). Already a known gap (PLAN.md §13).
- ~~**Home page**~~ done (test 1b): resources with data, then the 30 latest metadata records. With thousands of datasets, resources with data will need the same cap (featured or latest).
- **Views:** one portal tree per Sextant portal (126+) is fine in size; check it with the full set.
- **Snapshot history:** expire old snapshots at release (frozen catalog keeps only what the public release needs); the authoring lake keeps the history it needs for rollback.

### 4.3 Data (T2/T3)

- **Order by cost:** WFS layers first (small), then downloads by size band (< 10 MB, < 100 MB, < 1 GB, larger by hand).
- **Size policy:** a maximum source size per record, and disk budget per run (Q12 in PLAN.md).
- **Shared files:** several records can link the same zip or service; fetch once, reference from each.
- **Queue and retries:** a job list in the lake (`meta.jobs`): pending, done, failed with reason; reruns pick up where they stopped.
- **Where to run:** a machine or CI runner with enough disk for originals and conversions (T3: hundreds of GB); `var/inbox` is a cache that can be emptied after publishing.
- **Originals policy (D24)** decides most of the T3 storage: reference rather than copy wherever the source is stable.

### 4.4 Browser use of a large lake

- **Split the lake:** a small "catalogue lake" (meta, vocab, small tables) that every page attaches, and one lake per group (or per theme) attached on demand. Large tables can also be read directly as Parquet over HTTP without attaching a lake.
- **Keep the record XML out of browser reads:** separate table, never scanned by the SQL console's examples.
- **Spatial sort and small row groups** for large tables, so queries on an area skip most of the file (the cruises table already gets a Portolan warning).
- **Partitions by year** for long series (Surval measurements, PLAN.md M7).
- **Heavy joins:** precompute them at release, or offer a server-side DuckDB function (serverless, but no longer purely static).
- **Value index:** split by group, or leave data-value search to Pagefind.

### 4.5 Search and navigation

- Pagefind handles 15.8k records; check facet sizes (89+ groups, 137+ portals, many sea areas) and the filter panel's usability with that many values.
- Portal pages (`/p/<portal>/`) become the main way in for each community.
- **Small thumbnails:** make a small copy (e.g. 160 px) of each source overview at import and use it on cards; link the full image. A search page of 20 results loaded 5.1 MB of overviews, and slow external hosts delay the page.
- **Queries on `meta.resources`** read about 2.3 KB per record for a one-column scan (~37 MB at 15.8k). Sort the table by namespace and type, keep the XML and index documents out of it, and give the SQL examples filters that skip files.

---

## 5. Staged path

1. ~~**Fix the release bottlenecks**~~ done 2026-12-24 (test 1b): 6 min → 1 min 21 s for 524 resources.
2. ~~**Fix the import bottlenecks**~~ done 2026-12-24 (test 1c): 1,012 s → 96 s for 500 records; unchanged repeat 302 s → 3 s.
3. **Scale test 2:** 2,000 random records into a separate lake; measure the same table as §2.
4. **T1:** all 15,795 records, then an incremental harvest the next day.
5. **T2:** all Sextant WFS layers.
6. **T3** by size band, with the size policy and job queue.

---

## 6. Open questions

| # | Question |
|---|---|
| Q1 | One lake or a catalogue lake + per-group lakes for the browser (§4.4)? |
| Q2 | Is the authoring lake still a DuckDB file at full scale, or Postgres (PLAN.md D19)? |
| Q3 | Harvested records (1,996): import, link to their origin, or skip? |
| Q4 | Rate and schedule agreed with the Sextant team for a full harvest? |
| Q5 | Source size limit per record and total disk budget for T3? |
| Q6 | Which home page and portal pages at 15.8k records? |
