# Chartroom: plan

Status: draft, 2026-12-22. Nothing has been built yet. This document sets out the whole design so it can be challenged before any code is written.

---

## 1. Goals

A catalogue for any kind of resource: geo datasets, tabular datasets, series, services, software and vocabularies. It has the following properties.

| # | Requirement | How the design meets it |
|---|---|---|
| G1 | Search the metadata | Full-text, faceted, spatial and temporal search over `meta.resources` |
| G2 | Search the data itself | Column profiles, plus a value index for coded and low-cardinality columns |
| G3 | Core vocabularies as reference data | SKOS stored as tables in the lake, used for tagging, search expansion, rollups and joins |
| G4 | SQL across datasets | One DuckLake. Every dataset is a table, and every user gets the same SQL namespace |
| G5 | Serverless publishing of public information | Frozen DuckLake and static files on object storage behind a CDN. No server on the read path |
| G6 | Interoperability | STAC (Portolan profile) for data, OGC API Records for all resource types, DCAT-AP, schema.org |
| G7 | Keep original files | Each upload is stored unchanged and linked to the lake snapshot it produced |
| G8 | Import from existing GeoNetwork catalogues (first target: Sextant, Ifremer) | Import by UUID or search query: the record goes into the lake, and its linked files and WFS layers are converted through the normal ingestion pipeline (§6.5) |

### Out of scope for v1

- Restricted or authenticated data. A separate tier can be added later and would feed the same build.
- Live collaborative editing of records. Records are edited through git pull requests or the review UI.
- Dynamic protocol servers such as CSW or WMS. The catalogue links to existing services; it doesn't run them.
- Raster data inside the lake. Rasters are published as COGs and indexed through STAC.

---

## 2. Decisions taken

| ID | Decision | Rationale |
|---|---|---|
| D1 | **DuckLake is the source of truth** for metadata, vocabularies, and tabular and vector data | Transactions across tables, snapshots and time travel, a change feed, and Parquet storage |
| D2 | **A Frozen DuckLake is the public SQL endpoint** (`ATTACH 'ducklake:https://…'`) | Read-only, no server, works from the CLI, Python and (to be verified) the browser |
| D3 | **STAC follows the Portolan profile** and is generated from the lake at each release | Interoperates with STAC and Portolan tools. Portolan covers tabular data that has no geometry |
| D4 | **OGC API Records (crawlable, static)** for every resource type, including software, services and vocabularies | Portolan and STAC cover data only; Records covers everything |
| D5 | **Resource model based on DCAT-3** (Dataset, DatasetSeries, DataService), with schema.org/codemeta for software and SKOS for vocabularies | Widely used standards, with existing mappings to ISO 19115, STAC and DCAT-AP |
| D6 | **Vocabularies are data**: `vocab.concepts` and `vocab.concept_closure`, plus column semantics on each dataset | One mechanism provides tagging, search expansion, aggregation and join discovery |
| D7 | **Uploads keep the original file.** It is converted to Parquet or GeoParquet, staged, reviewed, then inserted into the lake | Provenance, conversions can be re-run, and Portolan allows the source as an alternate asset |
| D8 | **Drafts stay out of the lake.** The lake contains only published data | A frozen catalog exposes every table, so every snapshot must be publishable |
| D9 | **A tabular collection is one Parquet file at each release** | Required by Portolan's tabular rules (one collection-level `data` asset, no items) |
| D10 | **Data assets use exact file hrefs.** No globs, except on partitioned vector collections | Exact hrefs stay correct while files from older snapshots are kept |
| D11 | **Rasters: STAC is the source of truth.** The lake holds an index of them in `stac.items` | DuckLake stores only Parquet. The index makes rasters searchable with SQL |
| D12 | **A GeoNetwork record is imported as a source record.** The native XML is kept unchanged (`meta.source_records`) and also mapped into `meta.*` | Same idea as D7, applied to metadata. Mapping improvements can be re-run on stored XML. Portolan recommends linking existing ISO files as `metadata` assets |
| D13 | **Imported resources keep the source UUID as their `id`**, plus a `via` link to the source record | Global, stable, no duplicates on re-import. Portolan requires `via` provenance links |
| D14 | **Data behind an imported record goes through the same staging and review path as an upload** (§6.1) | One conversion and review path. A WFS layer or a download link is just another input |
| D15 | **One copy of the data.** Each DuckLake table's path is its STAC collection folder. DuckLake's orphan-file cleanup is never run on this tree (R4) | No duplicated storage. Exact hrefs (D10) stay valid while history is kept. Feasibility is checked by spike S4 |
| D16 | **Three independent axes:** (1) **where** files live: one home folder, never moved; (2) **which catalogues** a resource belongs to: many-to-many, explicit or rule-based; (3) **part-of** relations (series and members): `meta.relations` | Sextant shows many-to-many membership is normal (most records are in two or more groups). Folders can't express it, and moving files breaks hrefs and history |
| D17 | **One canonical STAC tree** (root → namespace → collection, each collection exactly once) plus **separate STAC catalogues for views** (`views/<id>/catalog.json`: portals now, vocabulary trees later) whose `child` links point to the canonical `collection.json` | Portolan checks and crawlers see each collection once. Each portal is still a STAC entry point of its own |
| D18 | **Namespace = owning group (`groupOwner`), fixed when the resource is created.** It names the home folder and the DuckLake schema: `<root>/<namespace>/<collection>/` | One owner per record. If ownership changes later, the folder stays and only metadata and membership change |
| D19 | **The authoring catalog is a DuckDB file**, with ingestion serialized through one job queue. Postgres only if several writers become necessary (R9) | Simplest setup; the frozen public catalog is a DuckDB file anyway |
| D20 | **Readers are pluggable behind Arrow:** every reader returns GeoArrow/Arrow batches plus metadata (layers, CRS, extent, fields). **DuckDB always writes to the lake** (Hilbert sort, bbox, row groups) | The read engine can change, from terrio to GDAL, without changing the lake or Portolan layout. terrio already exports GeoArrow IPC |
| D21 | **`public/stac/` is the Portolan catalogue and the DuckLake DATA_PATH.** `views/`, `records/`, `_lake/` and `_index/` sit beside it, outside the Portolan tree (POC) | `portolan check` walks the whole directory: Records documents and portal trees inside it produced 366 errors. With this split, the catalogue conforms |
| D22 | **The lake stores geometries in lon/lat WGS 84, with no CRS** (Parquet GEOMETRY, crs null = OGC:CRS84). Files in other CRSs are reprojected on ingest; the original is kept as a `source` asset. Settles Q10 | DuckLake drops the CRS of GEOMETRY columns (POC, DuckDB 2.0.1) |
| D23 | **The frozen catalog is rewritten in an older storage format (`STORAGE_VERSION 'v1.4.0'`)**. The DuckLake catalog version sets the minimum client: format 1.1 ⇒ DuckDB ≥ 2.0 (DuckDB-WASM `next`) | The authoring file (DuckDB 2.0.1) could not be read by DuckDB-WASM 1.5.4 (storage), then not by its DuckLake extension (catalog 1.1 vs 1.0) (R14) |
| D24 | **Originals are kept or referenced, by file extension (`chartroom.toml` [originals]).** `keep` publishes a copy beside the data; `reference` records the URL, size and checksum and links to the publisher's file | Refines D7: a copy is only worth its storage when the conversion loses something or the source may vanish. GeoTIFF → COG and ASCII grid → COG lose nothing (334 MB saved on the Zuydcoote orthophoto, 1.9 GB on four LIDAR dates). WFS fetches are always kept (no single file to point to) |
| D25 | **A resource may have several lake tables** (`meta.tables`), one STAC collection each; `meta.resources.lake_table` is the largest | A zip of per-dive files holds several kinds of table; Portolan allows one Parquet file per tabular collection |

---

## 3. Open decisions

Each has a recommendation. Each must be settled by the milestone named.

| ID | Question | Recommendation | Settle by |
|---|---|---|---|
| Q1 | History for **partitioned vector** collections: (a) expire at each release so `partition:glob` stays correct; (b) keep public history and omit the glob; (c) export a separate clean copy | **(a)**. Full history stays in the authoring lake | M3 |
| Q4 | Languages | **Python** for build, ingest, import and release (DuckDB, terrio, GDAL fallback, rdflib, pystac). **TypeScript** for the UI (DuckDB-WASM, terrio-js, MapLibre) | M1 |
| Q5 | Full-text engine | **Pagefind** for static full-text and facets; DuckDB FTS for the SQL console. Depends on spike S5 | M4 |
| Q6 | Cloud provider and runners | **Object storage with free egress** (e.g. Cloudflare R2) and a CDN. Small upload function. Container jobs for conversion; CI for releases | M6 |
| Q7 | Base URI for identifiers | `https://<domain>/id/{resource_id}`, which redirects to the HTML page or JSON by content negotiation (static: `/id/{id}/index.html` and `.json`) | M1 |
| Q8 | Pilot content | INSEE COG communes, départements and régions (vocabulary and gazetteer); one French CSV keyed by INSEE code; one GPKG; one geo series; one software record; one service; two Sextant records (§6.5); the **Oceans & Seas** gazetteer and the **French Oceanographic Fleet** vocabulary (§6.5) | M1 |
| Q9 | Large tabular time series without geometry (Portolan's single-file rule) | Accept one large file in v1. Raise the question with the Portolan spec | M3 |
| Q10 | Reprojection on conversion | Follow Portolan's conversion-defaults page (not yet read) | M2 |
| Q11 | Source for mapping GeoNetwork records into `meta.*`: the search-index JSON, the `dcat` formatter, or parsing the ISO XML | **Search-index JSON**: one mapper covers ISO 19139, ISO 19115-3 and Dublin Core, and it is already normalized (multilingual objects, links, thesaurus keywords, geometry). XML is kept per D12; DCAT serves as a cross-check. Risk: the index fields are GeoNetwork-internal and pinned to the version (R10). Spike S9 | M2b |
| Q12 | What counts as the "original" for data fetched from a WFS | **The request** (endpoint, typename, CRS, output format, paging) and a checksum, recorded in `meta.sources`, plus **one file per fetch**: the GeoPackage (or FlatGeobuf) when the service offers it and it holds every feature, else the GML pages zipped together (fixed timestamps, so the checksum is stable). POC: Sextant's QGIS Server services offer GPKG; its MapServer services only GML or shapefile zips (not used: 10-character field names, unreliable encodings). Still open: a size limit above which only the request and checksum are kept | M2b |
| Q13 | Import scope: one UUID, a UUID and its children (series members), or a search query | All three, with a depth limit for children. The CLI takes `--uuid`, `--with-children`, `--query` and `--portal` | M2b |
| Q17 | Read engine: **terrio** (pure Rust; browser, CLI and Python; proven in `gn/sui` record-from-files) or **GDAL** (reference implementation, decades of edge cases) | **Both, by role:** terrio by default, in the browser and in server jobs, so a browser preview matches the server conversion. GDAL as fallback for what terrio lacks (WFS protocol and complex GML application schemas, FileGDB, odd encodings) and as the reference in differential tests. Spike S11 decides the default per format | M2 |
| Q18 | Convert in the uploader's browser (as `gn/sui` does) or only on the server? | **Browser first, when it can:** terrio-js analyses and converts before upload, and the server only re-validates (checksum, schema, Portolan checks). This needs less server compute. Server conversion remains for imports, WFS, and files over the browser's limits (about 1 GB analysed; 4 GB WebAssembly memory, or memory64) | M5 |
| Q15 | How are the portal catalogues (and later the vocabulary trees) found? | **No `child` links from the canonical root** (each collection would be crawled twice). Views are listed in `views/index.json`, in `records/` and in the app. A `related` link from the root can be added if spike S10 shows tools handle it | M3 |
| Q16 | Series members: separate collections side by side in the namespace, or nested under the series folder? | **Side by side.** Membership lives in `meta.relations` and appears as STAC `child`/`related` links. A series change must not move files. (Series whose data is in one partitioned table are a different case: one collection, with items) | M3 |

---

## 4. Architecture

```
                 AUTHORING (authenticated)                              PUBLIC (static, serverless)
 ┌─────────────────────────────────────────────────┐        ┌──────────────────────────────────────────┐
 │ upload fn ──► _inbox/ ──► convert job ──► review │        │ object storage + CDN                     │
 │ git PRs (records, vocabularies)                  │        │  ├─ _lake/current.ducklake  (frozen)     │
 │ harvesters (CSW, OGC API, CKAN, codemeta) ─┐     │        │  ├─ <schema>/<table>/  data + STAC JSON  │
 │                                            ▼     │ release│  ├─ records/           OGC API Records   │
 │   authoring DuckLake (meta, vocab, data, idx)    │───────►│  ├─ _index/            pagefind, values  │
 │   + raster COGs                                  │        │  └─ app/               SPA               │
 └─────────────────────────────────────────────────┘        └──────────────────────────────────────────┘
                                                                     ▲            ▲            ▲
                                                         DuckDB CLI / Python   browser SPA   STAC/Records
                                                         ATTACH frozen lake   (DuckDB-WASM)  harvesters, crawlers
```

### 4.1 Components

| Component | Responsibility | Runs where |
|---|---|---|
| `core` | Resource model, lake schema, migrations, SQL helpers | library |
| `ingest` | Detect the format, inspect, convert, profile, match against vocabularies, write the review report. Readers: terrio (default) and GDAL (fallback), both behind Arrow (D20) | container job; preview and conversion also in the browser (terrio-js, Q18) |
| `review` | Approve or reject a staged upload, edit the draft record, confirm column semantics | UI + CLI |
| `harvest` | Pull external catalogues into draft records. First: **GeoNetwork import** (records, thesauri, feature catalogues and linked data); later CSW, OGC API and CKAN | CLI, CI schedule |
| `release` | Compact the lake, derive indexes, generate STAC, Records, DCAT and schema.org, freeze, validate, publish | CI |
| `search` | Build the Pagefind index, the value index and (later) embeddings | inside `release` |
| `app` | Search UI, record pages, map, SQL console | static SPA |
| `upload-fn` | Issue presigned PUT URLs, check auth, enqueue jobs | edge or serverless function |

### 4.2 Proposed repository layout

```
catalogue/
├── PLAN.md
├── pyproject.toml
├── src/chartroom/
│   ├── core/        model.py, schema.sql, lake.py, ids.py
│   ├── ingest/      detect.py, readers/{terrio,gdal}.py, convert_{vector,tabular,raster,skos}.py, profile.py, vocab_match.py, report.py
│   ├── release/     compact.py, derive.py, stac.py, records.py, dcat.py, schemaorg.py, freeze.py, publish.py
│   ├── search/      pagefind.py, value_index.py
│   ├── harvest/     geonetwork.py, gn_map.py, links.py, wfs.py, csw.py, ogcapi.py, ckan.py, codemeta.py
│   └── cli.py
├── app/             TypeScript SPA (DuckDB-WASM, MapLibre, PMTiles, Pagefind UI)
├── functions/       upload-fn
├── records/         git-managed source records (YAML), one file per resource
├── vocabularies/    source SKOS files or vocabulary definitions
├── fixtures/        pilot data (small)
├── tests/
└── spikes/          throwaway experiments for S1–S7
```

### 4.3 CLI surface

```
cat init                         create the authoring lake + schemas
cat ingest <file|url> [--into <resource_id>] [--mode replace|append]
cat review <upload_id> [--approve|--reject]
cat record add|edit|validate     manage source records (YAML)
cat vocab load <skos-file>       load a vocabulary into vocab.*
cat import geonetwork --url <gn-base> (--uuid <uuid>... | --query <es-json|text>)
                     [--with-children] [--with-data] [--depth N] [--dry-run]
cat harvest <source-config>
cat release [--dry-run] [--target <bucket-url>]
cat serve                        local static server for the published tree
cat sql                          DuckDB shell with the lake attached
```

---

## 5. Data model (lake schemas)

DDL sketch. Final types will be set in M1. Geometry in metadata tables is stored as bbox columns (doubles) rather than GEOMETRY, because DuckLake's geometry support was experimental as of version 0.3.

```sql
-- ───────── meta: catalogue records (all resource types) ─────────
meta.resources(
  id VARCHAR PRIMARY KEY,          -- stable slug, URI = base/id/{id}
  type VARCHAR,                    -- dataset | series | service | software | vocabulary | collection
  subtype VARCHAR,                 -- vector | tabular | raster | api | library | ...
  title JSON, description JSON,    -- {"fr": "...", "en": "..."}
  keywords JSON,
  license VARCHAR, access_rights VARCHAR,
  publisher_id VARCHAR, contacts JSON,
  xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE, crs VARCHAR,
  temporal_start TIMESTAMP, temporal_end TIMESTAMP,
  issued DATE, modified TIMESTAMP,
  lake_table VARCHAR,              -- "schema.table" when data is in the lake
  stac_href VARCHAR,               -- for rasters / external STAC
  profile JSON                     -- extra ISO 19115 / DCAT-AP / codemeta fields
)
meta.agents(id, name JSON, kind, uri, email)
meta.catalogues(id, parent_ids JSON, primary_parent, kind,      -- portal | catalogue | facet (generated)
             title JSON, description JSON, branding JSON,          -- logo, colours, header (GeoNetwork uiConfig)
             rule VARCHAR,                                          -- optional SQL predicate over meta.resources_v
             source_catalog, source_filter VARCHAR,                 -- e.g. Sextant subportal + its filter, for reference
             generated_by VARCHAR, concept_uris JSON)               -- (later) view that generated this node + concepts it stands for
meta.membership(catalogue_id, resource_id, source)                  -- explicit | rule | harvested | inherited | facet (later)
meta.catalogue_closure(catalogue_id, ancestor_id, depth)            -- membership in a sub-catalogue counts for its ancestors
meta.relations(src, rel, dst)      -- seriesMember, servesDataset, derivedFrom, usesSoftware, ...
meta.distributions(resource_id, kind, href, media_type, role, service_protocol, layer)
meta.columns(resource_id, name, type, description JSON, unit, concept_scheme, is_key, stats JSON)
meta.tags(resource_id, concept_uri, source, confidence)  -- source: declared | harvested | inferred_from_data
                                                         --   | spatial | resolved (via an identifier, e.g. a cruise DOI) | suggested (text match, needs review)
meta.sources(resource_id, snapshot_id, upload_id, sha256, media_type, size,
             original_href, via_url, converter, converter_version, params JSON,
             report JSON, uploaded_by, uploaded_at)
             -- for data fetched from a service: media_type = request type,
             -- params = {endpoint, typename, srs, outputFormat, paging}, original_href optional
meta.source_records(resource_id, source_catalog, source_uuid, standard,   -- iso19115-3.2018 | iso19139 | dublin-core
             xml VARCHAR, index_doc JSON, source_change_date TIMESTAMP,
             sha256, fetched_at, mapper_version)

-- ───────── vocab: reference data ─────────
vocab.schemes(id, uri, title JSON, publisher_id, version, source_href)
vocab.concepts(scheme_id, uri, notation, pref_label JSON, alt_labels JSON,
               definition JSON, broader JSON, valid_from, valid_to,
               xmin, ymin, xmax, ymax)           -- bbox for gazetteer concepts
vocab.concept_geometries(uri, geometry)          -- gazetteer shapes (depends on spike S1)
vocab.concept_closure(uri, ancestor, depth)      -- precomputed, depth 0 = self
vocab.concept_relations(uri, rel, target)        -- typed links across schemes, e.g. cruise --platform--> ship,
                                                 -- skos:exactMatch / closeMatch to NVS, Marine Regions…

-- ───────── data: one schema per namespace (D18), one table per dataset ─────────
-- the schema is the home; the table path is fixed at creation (D15, D16)
ifremer_rebent.macrofaune_surval(...), insee.population_communes(...), ...

-- ───────── idx: derived at release, also exported ─────────
idx.value_index(value_norm, concept_uri, resource_id, column, n_rows)
idx.search_docs(resource_id, lang, text)         -- input to the FTS index
idx.h3_coverage(resource_id, h3_cell)            -- res 5–6, for "what covers here"

-- ───────── stac: index of rasters and external STAC ─────────
stac.items(id, collection, datetime, xmin, ymin, xmax, ymax, assets JSON, properties JSON)
```

**Column semantics** (`meta.columns.concept_scheme`) connect the data to the vocabularies. They drive:

- inferred tags (`meta.tags.source = 'inferred_from_data'`)
- hierarchy rollups through `concept_closure`
- join suggestions between datasets that share a scheme
- values for `idx.value_index`

**Catalogues and portals** (D16) are logical only. A catalogue can have several parents (DAG) and one `primary_parent` for breadcrumbs. Membership comes from four sources:

- **explicit:** curated
- **rule:** a SQL predicate evaluated at release, e.g. "tagged with a concept under `insee:R76`" or "publisher = Ifremer"
- **harvested:** copied from the source catalogue
- **inherited:** series members inherit their series' catalogues

`catalogue_closure` works like `concept_closure`: filtering on a parent portal includes everything in its sub-catalogues.

**Concept validity** (`valid_from`/`valid_to`) matters for French communes, which merge every year. A 2015 dataset must join against the 2015 vintage of the vocabulary.

---

## 6. Main flows

### 6.1 Ingestion (upload → lake)

```
1. upload-fn: auth → presigned PUT → _inbox/{upload_id}/original.ext → enqueue job
2. job: sha256 → already ingested? record a no-op and stop
3. detect + inspect: format, layers, CRS, encoding, delimiter, schema, embedded metadata
4. convert → _inbox/{upload_id}/converted[_<layer>].parquet
     read with terrio (GDAL fallback) → GeoArrow → DuckDB writes Parquet
     (skipped if the browser already converted: the server re-validates the uploaded Parquet)
     vector  → GeoParquet, Hilbert-sorted, bbox covering column (Portolan rules)
     tabular → Parquet; code-like columns forced to VARCHAR (leading zeros)
     skos    → concepts + closure
     raster  → COG, written to the collection folder (not to the lake)
5. profile: per-column type, null %, min/max, distinct count, top-k
6. vocab_match: share of a column's values found in each scheme's notations or labels
     → suggested concept_scheme (e.g. "97% match insee:communes, vintage 2024")
7. draft record: from embedded metadata + profile + uploader input → report.json
8. review (UI/CLI): fix types and semantics, complete the record, approve
9. one lake transaction:
     replace: DELETE FROM t; INSERT INTO t SELECT … ORDER BY ST_Hilbert(…)
     append:  INSERT INTO t SELECT …
     schema change: added column → ALTER TABLE ADD COLUMN; anything else → reject
     upsert meta.resources, meta.columns, meta.tags; insert meta.sources
10. move the original → <schema>/<table>/source/<sha256>/original.ext
```

Conversion inputs supported in v1: Shapefile (zip), GPKG, GeoJSON, FlatGeobuf, KML, CSV (including CSV with lat/lon or WKT columns), XLSX, ODS, JSON, SKOS (Turtle, RDF/XML), GeoTIFF, JP2. NetCDF and Zarr come later.

### 6.2 Release (lake → public tree)

```
1. last = snapshot_id in the published catalog.json; cur = latest lake snapshot
2. changed = tables in snapshot changes between last and cur (+ changed records/vocabularies)
3. compact changed tables:
     rewrite files that have delete files (published snapshot has none)
     tabular → merge into exactly one file (D9; spike S3)
     vector  → merge to target size; partitioned → expire history (Q1)
4. derive: concept_closure, inferred tags, value_index (change feed), h3_coverage, search_docs,
           catalogue_closure, rule-based and inherited membership
5. generate (changed resources only):
     STAC: catalog.json per schema, collection.json, items (partitioned, raster),
           items.parquet (collection-mirror), table:columns, extents, themes,
           version links, alternate asset = original, `via` links, README.md, AGENTS.md
     PMTiles for changed vector collections
     View trees: views/<id>/… regenerated whenever membership or catalogues change
     Records: records/items/{id}.json for every resource
     DCAT-AP (JSON-LD + Turtle dump), schema.org JSON-LD in HTML pages, sitemap.xml
     Pagefind index
6. freeze: export the catalog to a DuckDB file with DATA_PATH = public URL
           → _lake/releases/<ts>.ducklake, copy → _lake/current.ducklake
7. validate: stac-validator, portolan check, Records JSON schema, SQL smoke tests
           against the frozen file (attached over HTTP from a local server)
8. publish bottom-up: data → items → collections → sub-catalogs → records → index
           → root catalog.json last. Cache headers: data and releases immutable;
           catalog.json, current.ducklake and the Pagefind manifest short TTL
9. retention: expire snapshots older than N days; delete their files after
           N + grace days (grace > CDN TTL). Never delete files the lake doesn't track
```

### 6.3 Search (in the browser, no server)

| Query type | Engine |
|---|---|
| Full-text + facets (type, theme, publisher, license, format, **catalogue**) | Pagefind, multilingual. The `catalogue` filter holds every catalogue a resource belongs to, ancestors included, so one index serves every portal |
| "Datasets that contain value X" | `idx.value_index` with vocabulary expansion (labels → URI → narrower concepts) |
| "Datasets about region R" | `meta.tags` joined with `concept_closure`, plus `idx.h3_coverage` |
| Spatial / temporal filter | bbox and time columns in `meta.resources` (exported Parquet) |
| SQL console | DuckDB-WASM, `ATTACH` the frozen lake (spike S2) |
| Semantic (later) | embeddings Parquet + query embedding in the browser |

### 6.4 SQL across datasets

- Every dataset is `<schema>.<table>`. Vocabularies are in `vocab.*` and metadata in `meta.*`.
- Convenience views are published in the lake, e.g. `vocab.commune_hierarchy` and `meta.datasets_by_concept`.
- Each collection's `AGENTS.md` documents its join keys and gives worked examples, as Portolan requires.
- Heavy queries are left to the user's own DuckDB. An optional query function (with a timeout and a row cap) comes later.

### 6.5 GeoNetwork import (e.g. Sextant)

Observed on 2026-12-22: Sextant runs **GeoNetwork 4.4.13** and holds about 21k records: 12.4k ISO 19115-3, 7.2k ISO 19139 and 1.2k Dublin Core. Resource types: 11.5k datasets, 2.3k series, 1.2k publications, 350 non-geographic datasets, 95 feature catalogues, 86 services and 81 software. The following endpoints all respond without login: `/srv/api/search/records/_search` (search-index JSON), `/srv/api/records/{uuid}/formatters/xml`, `…/formatters/dcat` and `…/associated`.

```
cat import geonetwork --url https://sextant.ifremer.fr/geonetwork --uuid <uuid> [--with-children] [--with-data]

1. fetch   index doc (_search on uuid) + native XML + /associated
           → unchanged sha256 and changeDate since the last import? stop
2. store   meta.source_records (XML + index doc); XML also published as a STAC
           asset with role `metadata` and as a Records alternate link
3. map     index doc → meta.resources (multilingual title/abstract, type,
           bbox, temporal, license/constraints, contacts, DOI → identifier)
           → meta.relations (parent → seriesMember, services → servesDataset,
             sources → derivedFrom, feature catalogue)
           → meta.distributions (every link, classified, see below)
           → meta.tags: keywords that have a thesaurus concept URI; unknown
             thesauri are queued for vocabulary import (GeoNetwork can export
             SKOS from /registries/vocabularies/…)
           → meta.columns from an ISO 19110 feature catalogue (names,
             definitions, units, listed values → candidate codelists for vocab.*)
4. data    (if --with-data) classify links → pick one data source per record
           → staging (§6.1 from step 3: convert, profile, vocab match, review)
5. recurse (if --with-children) series members, up to --depth
6. member  groupPublished from the index doc → meta.membership (source = harvested)
```

**Subportals → catalogues.** Observed: Sextant has 126 subportals.
- 108 have the filter `+groupPublished:<GROUP>`. Their membership comes straight from each record's `groupPublished` field, at no extra cost.
- The rest add keyword or OR filters, which are Lucene syntax and won't be translated to SQL. For those, the importer queries each subportal's own search endpoint (`/geonetwork/<PORTAL>/api/search/records/_search`) to get its list of UUIDs.

Each subportal becomes one row in `meta.catalogues`: its label, logo and `uiConfig` go into `branding`, and its filter is kept in `source_filter`. `cat import geonetwork --portal <PORTAL>` imports one subportal's records.

**Link classification** goes by protocol first, then function, then URL patterns, because the protocol strings on Sextant are inconsistent. For example, `OGC:WFS` and `OGC Web Feature Service` both occur, and downloads appear as `WWW:LINK` with `function=download`.

| Link (Sextant count) | Classified as | What happens |
|---|---|---|
| `OGC:WFS`, "OGC Web Feature Service" (~870) | vector source | GetCapabilities → match the link name to a feature type (ambiguous → review) → `resultType=hits` for size → paged GetFeature through GDAL (`WFS:` driver, prefer GeoJSON, else GML) → staging |
| `WWW:DOWNLOAD*`, `function=download`, `FILE`/`COPYFILE` (GeoNetwork attachments) | file source | download → unzip → normal ingestion. If several formats of the same data exist, prefer GPKG, then FlatGeobuf, then GeoJSON, then SHP, then CSV |
| `WWW:STAC` (315) | raster or external STAC | follow → `stac.items` (D11) |
| `OGC:WMS`, `OGC:WMTS` | visualization | distribution + STAC `web-map-links` (wms/wmts) on the collection |
| `DOI` (4.7k) | identifier | `meta.resources` identifier, STAC `sci:doi`, citation |
| `WWW:OPENDAP` (151), `OGC:WCS`, `ESRI:REST` | later | kept as distributions; conversion in M7 (NetCDF/Zarr, ESRI JSON) |
| `WWW:LINK`, `rel-canonical`, others | documentation | distribution only |

**Choosing the data source.** One record can point to the same data through several links, for instance a WFS layer plus SHP and GPKG downloads. A file download is preferred to a WFS: it is complete and faster to fetch. A WFS is used when no download exists. Both are kept as distributions.

**Re-importing:**
- Metadata changes are detected from `changeDate` plus the XML checksum. A change produces a new lake snapshot, and the record keeps its id.
- Data from a download is re-fetched when the URL or its ETag/Last-Modified changes.
- A WFS gives no change signal, so its data is re-fetched on a schedule and compared by checksum.

**Access rules:**
- Only records and data readable without login are imported.
- A record whose constraints restrict access is imported as metadata only.
- Requests are throttled and carry a generic User-Agent.
- Third-party services (e.g. Sandre WFS linked from Sextant records) get the same limits.

**Pilot reference layers: Oceans & Seas gazetteer** (checked 2026-12-22):

| Level | Layer | Metadata | Data | Observed |
|---|---|---|---|---|
| 1 | Global Oceans and Seas (Marine Regions GOaS): 10 oceans | — | Marine Regions WFS `MarineRegions:goas` | Very large polygons: the full GeoJSON is over 80 MB and the download was cut off. Use paging or the GPKG download, and simplify for display |
| 2 | IHO Sea Areas v3: 101 sea areas (Bay of Biscay, Celtic Sea, English Channel, North Sea, Mediterranean basins…) | Sextant `c3284d6c-d156-4d5f-ad78-e07c8b362a21` (harvested record; its only link is the Marine Regions download page) | Marine Regions WFS `https://geo.vliz.be/geoserver/MarineRegions/wfs`, `MarineRegions:iho` (101 features, GeoJSON available) | Each area has an `mrgid` that gives it a stable concept URI, e.g. `http://marineregions.org/mrgid/2359` (Bay of Biscay). The ocean › sea hierarchy comes from Marine Regions "partof" relations, or from spatial containment |
| France detail | DCSMM (MSFD) sous-régions marines: 4 areas (golfe de Gascogne, mer Celtique et Manche Ouest, Manche Est et mer du Nord, Méditerranée occidentale; FR and EN labels) | Sextant `fed29b44-a074-4025-a23c-dfa59942f458` | Sextant WFS `https://sextant.ifremer.fr/services/wfs/dcsmm`, layer `DCSMM_SOUS_REGIONS_MARINES_202005_P` | MapServer, **GML only** (no GeoJSON); 24 MB for 4 features; **text is UTF-8 encoded twice** (`MÃ©diterranÃ©e`); the record lists **6 layers** (versions 2012, 2018, 2020, plus lines); its `FILE`/`COPYFILE` links are internal `file://` paths |

The pilot loads levels 1 and 2 as `vocab.sea_areas` (concepts, closure, geometries, H3 cells). DCSMM is loaded as `vocab.msfd_subregions` and linked to IHO areas with `skos:closeMatch`, computed from spatial overlap. ICES ecoregions (Sextant `4255bec2-…`) was left out: its download link (`geo.ices.dk`) no longer resolves.

These layers test several import cases:
- **A record whose links are only landing pages:** in review, a data source can be entered by hand (`--data-source <wfs-url>#<layer>`).
- **Unusable links:** `file://` links are classified as internal and ignored.
- **Several layers on one record:** the layer is picked in review, and the other versions become separate distributions.
- **Repairing text encoded twice:** detected during profiling and fixed during conversion, with the fix recorded in `meta.sources.report`.

**Pilot vocabulary: French Oceanographic Fleet** (checked 2026-12-22). Lets users browse and search by ship, and by cruise.

- **Platforms:** the [fleet page](https://www.ifremer.fr/fr/flotte-oceanographique-francaise/decouvrez-les-navires-de-la-flotte-oceanographique-francaise) lists the assets in three categories:
  - **Deep-sea ships (navires hauturiers):** L'Atalante, Marion Dufresne, Thalassa, Pourquoi pas ?
  - **Coastal ships (navires côtiers):** Téthys II, Côtes de la Manche, L'Europe, Haliotis, Thalia, Antéa
  - **Underwater vehicles (engins sous-marins):** Ulyx, Nautile, Ariane, Victor 6000, Asterx, Idefx

  The page has no machine-readable identifiers. Each platform gets a concept URI of our own, with a `skos:exactMatch` to its NVS C17 (ICES platform code) URI when one exists, looked up at build time. The category is level 1 of the hierarchy.
- **Cruises:** one concept per French fleet cruise DOI (`10.17600/…`), with `vocab.concept_relations(cruise, platform, ship)`.
  - Their **DataCite** metadata gives the ship in the title (`"MOMARSAT2022 cruise,Pourquoi pas ? R/V"`), the cruise page (`campagnes.flotteoceanographique.fr/campagnes/<id>/`) and the datasets that cite the cruise (`IsCitedBy`, e.g. SEANOE `10.17882/…`).
  - Cruise series have DOIs of their own (`10.18142/…`, e.g. MoMARSAT) and form a grouping level.
  - Does the cruise site offer structured data (ship, dates, chief scientist, area)? To check.
- **Tagging, from strongest to weakest:**
  1. **resolved:** cruise DOIs found in links, abstract or lineage. On Sextant, 586 records cite at least one; the first 200 cite 138 distinct cruises. The DOI resolves to the cruise and then to the ship, and the tags are added to both through `concept_closure`.
  2. **resolved, reverse:** datasets listed as `IsCitedBy` on a cruise DOI, whether or not they are in Sextant.
  3. **inferred_from_data:** columns whose values match ship names, codes or cruise identifiers (value index + vocabulary matching, §6.1 step 6).
  4. **suggested:** ship names found in the text. These are ambiguous (`Pourquoi pas`, `Europe`, `Thalia`, `Alis` are also ordinary words; phrase search counts include false positives), so they are only proposed in review.
- **Browsing:** *Fleet › Navires hauturiers › Pourquoi pas ? › MOMARSAT2022*, as a later vocabulary tree (M7), and a `platform` facet in search from M4.

**Pilot records:**
- `7a3678aa-9353-4701-be48-70b04d0638f4`: Masses d'eau de transition 2022 (ISO 19139). Links to a Sandre WFS and to SHP and GPKG downloads; has a parent series.
- `fcd5595e-b1fa-4ca5-b527-d9df3988202b`: REBENT macrofaune (ISO 19115-3). Ifremer WFS `atlas_polmar`, with no download.

---

## 7. Public bucket layout

> Updated by the POC (D21): the canonical tree below lives in `<root>/stac/` (Portolan root and DuckLake DATA_PATH), and `views/`, `records/`, `_lake/` and `_index/` are its siblings.

```
<root>/
├── catalog.json  README.md  AGENTS.md          STAC root (written last)
├── _lake/
│   ├── current.ducklake
│   └── releases/<ts>.ducklake
├── _index/        pagefind/  value_index.parquet  resources.parquet  h3_coverage.parquet
├── records/       catalog.json  items/{id}.json   OGC API Records (all types)
├── id/{id}/       index.html (schema.org) + index.json   stable URIs
│
│   ── CANONICAL TREE: physical homes, each collection exactly once (D15–D17) ──
├── insee/                                      namespace = groupOwner = DuckLake schema (D18)
│   ├── catalog.json
│   └── communes/
│       ├── collection.json README.md AGENTS.md
│       ├── ducklake-<uuid>.parquet              single file (tabular)
│       └── source/<sha256>/communes.csv         original
├── ifremer_rebent/
│   ├── catalog.json
│   ├── 653b6d1c-…/                              series (parent record)
│   ├── 7a3678aa-…/                              member: side by side, not nested (Q16)
│   │   ├── collection.json README.md AGENTS.md
│   │   ├── ducklake-<uuid>.parquet  <id>.pmtiles  styles/default.json
│   │   └── source/<sha256>/metadata.xml  source/<sha256>/…gpkg.zip
│   └── no2_hourly/                              partitioned table → items
│       └── year=2025/ year=2025.json  ducklake-<uuid>.parquet
├── ifremer_imagery/ortho_2024/                  raster: COG items, STAC is source of truth
│
│   ── LOGICAL VIEWS: JSON only, no data (D16, D17) ──
├── views/
│   ├── index.json                               list of views (for the app)
│   ├── ATLASPOLMAR/                             view kind = portal (membership)
│   │   ├── catalog.json                         STAC root of this portal
│   │   │                                        child → ../../ifremer_rebent/7a3678aa-…/collection.json
│   │   ├── <sub-catalogue>/catalog.json         nested levels (DAG flattened to a tree via primary_parent)
│   │   └── records.json                         OGC API Records crawlable catalogue for the portal
│   └── <org>-themes-by-sea-area/                (later) view kind = facets: bathymetry/bay-of-biscay/catalog.json
│
├── app/                                         SPA (routes /p/<portal>/… use branding)
└── sitemap.xml  dcat.ttl  dcat.jsonld
```

The **canonical tree** is the Portolan catalogue: it is what gets validated and registered. **View trees** (portals, and later vocabulary trees) contain only JSON. They are generated from `meta.catalogues` and `meta.membership` at every release, and can be rebuilt or reorganized freely without moving a single data file. A collection's `parent` link always points to its namespace catalogue; views only link downwards.

---

## 8. Spikes (before M1 is closed)

Each spike is a short, throwaway experiment in `spikes/` with a yes/no answer recorded in this document.

| ID | Question | Pass criteria |
|---|---|---|
| S1 | Does DuckLake geometry output satisfy Portolan's vector rules (bbox or native stats, Hilbert order, row-group statistics)? | `gpio check all` and `portolan check` pass on a file written by DuckLake. If not, fall back to option (c) for vector |
| S2 | Can DuckDB-WASM `ATTACH` a frozen DuckLake over HTTPS (CORS, range requests) and query it? | Query on the pilot lake returns in under 3 s from a static page |
| S3 | Can a DuckLake table be compacted into exactly one file? | One data file, no delete files, after compaction |
| S4 | Can table paths be set so files land in `<schema>/<table>/` under the STAC root, with relative paths that survive freezing? | Files are in the collection folder; the frozen catalog resolves them from the public URL |
| S5 | Pagefind vs DuckDB FTS (in WASM) on 10k and 100k synthetic records, FR and EN | Index size, first-query latency, facet support |
| S6 | Does a full-table `DELETE` + `INSERT` retire whole files without writing delete files? Does `ducklake_add_data_files` work with native-geometry Parquet? | Observed in the metadata tables |
| S7 | Change feed: can `table_changes` between two snapshots update `value_index` incrementally? | Same result as a full rebuild |
| S8 | WFS fetching through GDAL/DuckDB `ST_Read('WFS:…')` against the Sextant and Sandre services of the two pilot records: paging, output formats, CRS axis order, feature count | Feature count matches `resultType=hits`; geometries are valid and in the right axis order |
| S9 | How complete is the mapping from the search-index JSON, compared with the DCAT formatter, on 200 Sextant records drawn across the three standards? | Field fill rate per standard; list of fields the index lacks |
| S10 | Portal STAC catalogues whose `child` links point to collections whose `parent` is a different (canonical) catalogue: how do pystac, stac-validator, STAC Browser and `portolan check` handle them? | Every tool loads both the canonical tree and a portal tree without errors or duplicates |
| S11 | terrio vs GDAL differential test on a corpus of real files (Sextant downloads: Latin-1 shapefiles with odd `.prj`, multi-layer GPKG, French CSV and XLSX, KML, GML from the pilot WFS, GeoTIFF, JP2, NetCDF) | Per format: schema, row count, geometry validity, CRS identification, speed, memory. Sets the default reader for each format, and the list of fallbacks |

---

## 9. Milestones

Each milestone ends with something runnable and its acceptance checks.

### M0: spikes (S1–S7)
Answer the spikes and update §2 and §3.

### M1: core model and local lake
- `cat init`, the schemas from §5, the source-record YAML format and its validation, `cat vocab load`.
- Load the INSEE COG vocabulary (with vintages) and compute the closure.
- **Accept:** SQL rollup from commune to région through `concept_closure` gives the right totals on a fixture.

### M2: ingestion
- detect, convert, profile, vocab_match and report for CSV, XLSX, GPKG, Shapefile, GeoJSON and SKOS; COG for GeoTIFF.
- `cat review` in the CLI (UI comes in M5). Lake insert; originals preserved; `meta.sources` filled.
- **Accept:** the pilot CSV with INSEE codes keeps its leading zeros, the vocabulary match suggests `communes`, and re-ingesting the same file is a no-op.

### M2b: GeoNetwork import
- `cat import geonetwork` (by UUID, with children, by query), `meta.source_records`, mapping from the search-index JSON, link classification, WFS and download sources into staging, import of thesauri as vocabularies, feature catalogue → `meta.columns`.
- **Accept:** both pilot records import with metadata and data. The water-bodies record takes its data from the GPKG download, not the WFS. The REBENT record takes its data from the WFS. Its parent series and all its links are present. Re-importing unchanged records is a no-op.

### M3: release
- Compaction, derived indexes, STAC (Portolan), Records, DCAT-AP, freeze, validation, publishing to a local directory then to a bucket.
- **Accept:** `portolan check` and `stac-validator` pass; `ATTACH` of the frozen lake from the DuckDB CLI over HTTP runs a cross-dataset join; a second release after one change rewrites only the affected collections.

### M4: search
- Pagefind index, value index, H3 coverage, exported index Parquets.
- **Accept:** "Lyon" finds datasets whose metadata never mentions Lyon but whose data contains its commune code; "Occitanie" finds datasets tagged with communes in Occitanie.

### M5: web app
- Search page, record page (all types, schema.org JSON-LD), map preview (PMTiles), table preview, SQL console, review UI for uploads.
- Portal routes `/p/<portal>/`: branding from `meta.catalogues`, search pre-filtered on the catalogue, breadcrumbs from `primary_parent`. A record page lists every catalogue the record belongs to.
- **Accept:** works when served as static files only; Lighthouse accessibility ≥ 90.

### M6: serverless deployment
- Bucket and CDN, upload function, conversion job runner, release in CI, cache policy, retention job.
- **Accept:** upload → review → release → visible publicly with no server running on the read path; cost estimate documented.

### M7: harvest and extras
- Harvesters: scheduled GeoNetwork sync (built on M2b), CSW/ISO 19139, OGC API Records, CKAN, codemeta from git forges, service capabilities (layers linked to datasets).
- More data sources for imported records: OPeNDAP/NetCDF, WCS, ESRI REST.
- **Full Sextant clone:** measurements, estimates and ideas in [PLAN-sextant-clone.md](PLAN-sextant-clone.md) (scale test 1: 500 random records, metadata only, 2026-12-23; release 6 min → 1 min 21 s and import 1,012 s → 96 s (repeat 302 s → 3 s) after the fixes of 2026-12-24).
- **Large-dataset test: Surval measurements** (record `cf5048f6…`, already imported with its 8,786 sites). The measurements are one 24.6 GB CSV (606 MB zip, refreshed daily), left out of the POC.
  - Stream the conversion with DuckDB (`read_csv` on the unzipped file, types forced as in §6.1), never loading it whole. It needs about 25 GB of scratch disk plus the Parquet output, so run it as an opt-in step (`--heavy`) or a CI job, not in `pilot.sh`.
  - Write a partitioned lake table (by year, perhaps also by parameter group), sorted for row-group pruning, and joined to the sites table by site code for a geometry.
  - Check against the Portolan profile: a tabular collection is one Parquet file, so either publish it as a partitioned point collection (geometry from the sites) or confirm the spec allows partitioned tabular data.
  - The daily refresh is the test case for incremental updates: download only when the checksum changes, append or replace only the changed partitions, and confirm the release only rewrites those (§6.2 step 2).
  - Measure what users notice: query times from the DuckDB CLI and DuckDB-WASM over HTTP (e.g. one parameter at one site over 20 years), the value-index and search costs, and whether the value index should skip a table this size.
- **Model outputs as datacubes: WAVEWATCH III hindcast** (record `857a3337-f59a-481a-bf98-5561e8b61e7b`, GLOBMULTI_ERA5_GLOBCUR_01, DOI 10.12770/857a3337…). Checked on 2026-12-23, nothing imported.
  - **The data:** NetCDF, one file per grid and month, 1993–2024. A global 30′ grid (`GLOB-30M`, 720×323 cells) and 8 regional grids (AFRICA-10M, ARC-12K, ATNE-10M, ATNW-10M, CRB-3M, NC-3M, PACE-10M, plus `POINTS/` spectra at buoys). About 40 variables (Hs, periods, directions, wind, currents, ice) every 3 hours (248 steps a month), int16 with scale factors. The global grid alone is 2.6 + 1.3 GB (`_p2l` partitions) a month, about 1.5 TB over 32 years. Served at `https://data-dataref.ifremer.fr/ww3/GLOBMULTI_ERA5_GLOBCUR_01/<GRID>/<YEAR>/FIELD_NC/LOPS_WW3-<GRID>_<YYYYMM>[_p2l].nc` with range requests; GDAL reads them over `/vsicurl/`.
  - **What the importer does today:** metadata only. The HTTPS and FTP links are folder listings and the THREDDS link is an HTML catalogue page, so `--with-data` finds no file. The 14 THREDDS WMS links (`hs` and `p2l` for 7 regions) become map links, all named `hs` or `p2l` with the region only in their description (labels should use it). THREDDS's ncWMS answers `GetStyles` with OperationNotSupported (palettes, not SLD). The scheme-less internal path `/home/ref-ww3/…` is classified as a document link and should be dropped like `file://`. Spatial tagging on a global bbox would only give the largest IHO areas.
  - **Option 1, virtual datacube (preferred to test first):** a Kerchunk/VirtualiZarr reference index of the chunk offsets inside Ifremer's NetCDF files, so xarray or zarr opens 32 years of a grid as one dataset and reads only the slices it needs over HTTPS. No copy (D15: one copy of the data). Portolan only has a draft Zarr profile outside conformance, so it would be a documented extension like the point clouds. First check: whether the files are NetCDF-4 with chunking and compression that suit this.
  - **Option 2, derived COG series:** e.g. monthly mean significant wave height on the global grid, one COG per month (~200 KB) as STAC items through the raster-series path (LIDAR dates), browsable by time in the Portolan browser and QGIS. Labelled as a derived product. Reads one variable, ~115 MB a month: ~1.4 GB for a year, ~40 GB for 32 years.
  - **Test plan:** import the metadata, then both options on one year (2020) of `GLOB-30M`.
- **Vocabulary trees** (views of kind `facets`), so other organisations can browse by vocabularies, e.g. *Bathymetry › Bay of Biscay*:
  - `meta.views(id, owner, scope, dimensions)`. `scope` is optional: a catalogue or a rule. `dimensions` is an ordered list of `{scheme, levels, mode: tag|spatial}`.
    - Level 1 here is a theme vocabulary. Sextant already tags with `sextant-theme` (hierarchical), NVS OD1 and NVS P02.
    - Level 2 is a reference layer of sea areas: Marine Regions / IHO, MSFD subregions or ICES ecoregions. It is loaded into `vocab.*` with geometries.
  - **Thematic levels** use `meta.tags` and `concept_closure`.
  - **Spatial levels** use spatial tagging: dataset footprint (`idx.h3_coverage` from the data, not the bbox) intersected with the ref-layer cells (`vocab.concept_h3`). The result goes into `meta.tags` with `source = spatial` and an overlap ratio as `confidence`.
  - Generated nodes become `meta.catalogues` rows (`kind = facet`, `generated_by`) and their memberships `source = facet`. Portal trees, search filters and closure then work unchanged. Empty branches are pruned.
  - The same dimensions drive hierarchical facets in the search UI.
  - Further example: *Fleet › ship › cruise* (thematic dimension, built from the fleet vocabulary and `concept_relations`).
- Later: semantic search, query function for heavy SQL, ISO 19139 export for INSPIRE, NetCDF/Zarr, registration with Portolan.

---

## 10. Risks

| ID | Risk | Mitigation |
|---|---|---|
| R1 | DuckLake geometry is immature (no filter pushdown or CRS tracking as of 0.3) | Spike S1; keep CRS in `meta`; bbox columns; option (c) as fallback |
| R2 | DuckLake is young and its format may change | Pin versions; releases are immutable; the lake can be rebuilt from originals + records (D7) |
| R3 | DuckDB-WASM limits (memory, large scans) | Bounded indexes; LIMIT guards in the console; heavy SQL goes to the CLI or a later query function |
| R4 | DuckLake orphan-file cleanup would delete STAC JSON, PMTiles and originals in collection folders | Never call it on this layout; enforced in code and documented |
| R5 | A frozen catalog leaks unpublished data | D8: drafts never enter the lake; release checks that every table has a published record |
| R6 | Value index grows too large | Only vocabulary-coded and low-cardinality columns; per-column cap; size budget checked in release |
| R7 | Vocabulary vintages (commune merges) give wrong joins | `valid_from`/`valid_to` on concepts; datasets declare the vintage they use |
| R8 | Portolan spec changes (v0.3 → next) | Pin the spec version in release validation; follow its changelog |
| R9 | Concurrent writers corrupt the authoring catalog | Serialized job queue (Q3), or move to a Postgres catalog |
| R10 | GeoNetwork search-index fields are internal and change between versions | Pin the tested version (4.4.x); contract tests on the pilot records; DCAT and XML fallbacks; mapper version recorded so records can be re-mapped from stored XML |
| R11 | Links in imported records are inconsistent or broken (protocol variants, dead URLs, layer-name mismatches) | Classifier with tests built from real Sextant link variants (seen: `file://` internal paths, dead `geo.ices.dk` link, landing pages only, text encoded twice in the DCSMM WFS); data source can be entered by hand in review; failures go to the review queue, not to the lake |
| R12 | Large WFS layers or fragile third-party services | Check size with `resultType=hits` first; size limit per import; paging; throttling; resumable fetch |
| R13 | terrio is young and fast-moving (0.10 in sui, 0.15 on PyPI) | Pin versions; differential tests against GDAL in CI (S11); GDAL fallback behind the same Arrow interface (D20) |
| R14 | Version skew: a frozen DuckLake is readable only by clients whose DuckLake extension reads its catalog version, and DuckDB-WASM lags native releases | D23; state the minimum DuckDB version in `AGENTS.md`/README; test the browser console against each release (POC: headless Chrome) |

---

## 11. Test strategy

- **Fixtures:** small real-world files (French CSV, GPKG, Shapefile, SKOS, GeoTIFF) in `fixtures/`, plus synthetic records for scale tests.
- **Unit tests:** converters, type inference, vocabulary matching, closure, ID rules.
- **Golden files:** the release output for the fixtures is compared with a committed expected tree, with timestamps normalized.
- **Validation:** `stac-validator`, `portolan check`, Records schema, DCAT SHACL (DCAT-AP shapes).
- **SQL smoke tests** against the frozen lake served over a local HTTP server, from the CLI and from headless DuckDB-WASM.
- **End-to-end:** upload → review → release → search hit, run in CI against a local storage emulator (e.g. MinIO).

---

## 12. References

- Portolan spec v0.3.0, formats: https://spec.portolan-sdi.org/v0.3.0/specs/portolan/formats/
- Frozen DuckLake: https://ducklake.select/2025/10/24/frozen-ducklake/
- Public DuckLake on object storage: https://www.ducklake.select/docs/stable/duckdb/guides/public_ducklake_on_object_storage
- DuckLake 0.3 (geometry, Iceberg interop): https://ducklake.select/2025/09/17/ducklake-03/
- DuckLake adding files: https://www.ducklake.select/docs/stable/duckdb/metadata/adding_files
- DuckLake change feed: https://ducklake.select/docs/stable/duckdb/advanced_features/data_change_feed
- DCAT-3: https://www.w3.org/TR/vocab-dcat-3/
- Sextant (GeoNetwork 4.4): https://sextant.ifremer.fr/geonetwork, API at `/srv/api` (search, records/{uuid}/formatters/xml|dcat, associated)
- OGC API Records (crawlable catalogue): https://ogcapi.ogc.org/records/
- STAC extensions used: table, themes, version, processing, web-map-links, partition (Portolan), storage

---

## 13. POC results (2026-12-22)

The first proof of concept (`src/chartroom`, `scripts/pilot.sh`, see README.md) covers one path from start to finish:
- **Vocabularies:** fleet, cruises via DataCite, IHO Sea Areas, and MSFD subregions taken from a lake table.
- **Sextant import:** 10 records, 2 of them with data: a Sandre GPKG download and a Sextant WFS layer.
- **Derived tags:** spatial tags, cruise → ship tags, MSFD↔IHO closeMatch and portal memberships.
- **Release:** a frozen lake, a STAC tree, 32 portal views, OGC API Records records and index Parquet files.
- **Queries:** run over plain HTTP from DuckDB and from a browser (DuckDB-WASM).

### Spikes

| Spike | Result |
|---|---|
| S1 geometry | ✓ DuckLake writes native Parquet GEOMETRY with row-group `geo_bbox` statistics and no GeoParquet 1.x metadata; Portolan accepts it. The CRS is dropped, hence D22 |
| S2 DuckDB-WASM | ✓ with DuckDB-WASM `next` (DuckDB 2.0.1): the browser attaches the frozen lake over HTTP. Datasets by ship: 0.8 s; spatial join Sandre × DCSMM: 1.9 s; page ready in about 3 s. ✗ with DuckDB-WASM 1.5.4 (storage format, then DuckLake 1.1), hence D23 and R14 |
| S3 single file | ✓ `ducklake_merge_adjacent_files` gives one file for small tables. Data inlining is on by default: the release starts with `ducklake_flush_inlined_data` |
| S4 paths | ✓ `<DATA_PATH>/<schema>/<table>/ducklake-<uuid>.parquet`, stored as relative paths; the frozen copy only rewrites `data_path` |
| S6 replace | ✓ a full `DELETE` + `INSERT` retires whole files without writing delete files |
| S8 WFS | ✓ The Sextant MapServer serves **GML only** and returns **lat/lon for EPSG:4326 in WFS 1.1.0**: pages are fetched in WFS 1.0.0 (lon/lat, `startIndex` honoured). As a safety net, the data bbox is compared with the record's bbox and flipped when needed (tested on the cached 1.1.0 page). Double-encoded text repaired in 3 columns |
| S10 views | ✓ stac-validator accepts a portal catalogue whose children have another `parent` (2/2). pystac and STAC Browser not tested yet |
| S11 readers | Partial: terrio read the GML pages, a remote GPKG zip and the 149 MB IHO shapefile into Arrow → DuckDB without trouble. GDAL comparison not done |
| S5 (partial) | Pagefind in place on the pilot (10 records): custom records from Python (`pagefind` 1.6), facets, diacritics folded ("riviere" finds "Rivière"), data values searchable ("Penerf", "FRGT18"). The 10k/100k scale test and DuckDB FTS comparison are still to do |
| S7, S9 | Not done |
| Browser | portolan-browser built once with `DYNAMIC_CONFIG=true`, copied to `public/browser/` at release with a generated `runtime-config.js` (catalogUrl, hash routes, footer links to search and SQL). Deep link to a collection: `browser/#/<ns>/<table>/collection.json` |
| Famous records | Surval "Données par paramètre" (sites: 3 WFS layers stacked, 8,786 rows; the 24.6 GB measurements CSV is left out, planned in M7), worldwide seaports 2021 (13,709; also the `ports` vocabulary, 11,229 real UN/LOCODEs), EUNIS physical habitats 1:1M (2 layers, 29,886 polygons), SNO MEMO (59,161 profile positions; its NetCDF profiles wait for M7) |
| WFS fetch | MapServer and QGIS Server reject WFS 2.0 hits: count falls back to 1.1, and paging no longer stops after one page when the count is unknown (seaports and SNO MEMO would have been cut at 5,000). Single-file GPKG preferred when offered (seaports: one 2.4 MB file instead of 3 GML pages). Several layers per dataset (`--layer A,B`, or a link naming several), stacked with a `source_layer` column. Text encoded up to three times repaired |
| Overviews | Every imported record has a graphic overview of its own; all 14 are kept beside the generated thumbnail. They stay links to where the authors publish them (STAC asset role `overview`, Records link `rel: preview`). Each image is fetched once at import to check the link and record `file:size` and `file:checksum`, and an http address is upgraded to https when that answers (Sandre). An image embedded in the record with no URL is written out as a file. Search cards show the authors' overview first, the generated thumbnail otherwise; resource pages show both. The checksum goes stale if the source replaces the image: the scheduled re-import (M7) refreshes it |
| SISMER cruises | `b94e2c10…` (series): 8,579 French research cruises 1913–2026 on 148 vessels, two WFS layers stacked (5,378 tracks, 3,201 boxes; vessel, ports, dates, link to campagnes.flotteoceanographique.fr). Found on the way: (1) tiling ocean-crossing lines at zoom 12 grew past 1.4 GB before it was stopped: a tile budget (200,000 tiles at the top zoom, estimated from point count, line length and polygon area) lowers the zoom floor, to 7 here (27 MB); every other collection keeps 12. (2) tippecanoe picks its output format from the extension: tiles are built as `<layer>.building.pmtiles`, then swapped in. (3) A re-import that stacks another layer adds `source_layer`: `write_table` makes the table again when its columns change. (4) Port concepts only have an `und` label: tags and STAC themes fall back to the first label (a null theme name failed PTL-EXT-001). (5) Vocabulary matching also accepts half the rows: 11 fleet ships are 7% of the vessel names but 64% of the cruises; the cruises now carry 12 ship tags and 271 port tags. Later: a class style for 148 vessels (top ships, rest grey), lighter boxes |
| Source styles, more cases | Iroise benthic map (`edf0cffe…`, 331 polygons): SLD of 22 rules on bare codes (`CODE_EUNIS` "A5.12"), legend named from the one-to-one `EUNIS_EN` column. WFD ecological status Loire-Bretagne (`8e453b70…`): 5 status classes in the standard colours; the record lists 2010-2013 but the WFS only serves 2010 (missing layers now skipped and reported, GeoPackage 500 falls back to GML), text in DOS code page 850 (now repaired). A two-class column maps one to one onto any two-valued column by chance (`type` C/T and `ins_by`): label columns need 3 classes and a label-like or kindred name; `…_by` columns never class. Other categorised SLDs on Sextant: GLOBICE cetacean sightings (25 species codes, WMS only, data on internal paths). GEBCO 2020 (`7b032e0a…`, not imported): the importer would have taken an IBCSO background map as the grid; downloads must now share a word with the title or hold the record id |
| Styles by class | Source WMS colours first: the SLD from `GetStyles`, when it is plain categories on a column of the table, becomes the default style "As in the source map" (EUNIS: 45 rules, 42 values; MapServer's SLD is malformed where long filters are cut, so it is read rule by rule). Otherwise `tiles.classify` picks a code-list column per vector collection (name hints, 2–40 values, no ids, dates, names, numbers or open lists; hierarchical codes such as EUNIS up to 80 values, one hue per top-level group). Published as the default `style` asset ("By <column>"), the one-colour style kept as `style-plain`; the Portolan browser lists both and draws the legend from the `match` expression. 7 of 8 vector collections get one. Found on the way: points thinned out below the max zoom (seaports: 12 of 13,709 at zoom 2), fixed with tippecanoe `-Bg` (base zoom guessed from the density: 351 ports at zoom 0, all from zoom 4; tiles 77 → 102 MB); and tippecanoe overwrote the published file during a release, so an open map broke; tiles are now built beside it and swapped in. Later: labels for coded values from a vocabulary or a label column (water-body types T10, T17), shorter `source_file` labels |
| Labels on tiles | Generated styles name the features from a name-like column (seaports `Name`, Surval `LIEU_LIBELLE`, water bodies `NomMasseDEau`, DCE `NOM_ME`, cruises `CRUISE_NAME`; DCSMM `srm_fr` as a small layer; none for SNO MEMO, whose few animal names repeat over 59,161 points). Areas are labelled from one point each in a second tile layer `<table>_labels`: labelling polygons repeated "golfe de Gascogne" four times. tippecanoe `-Bg` thinned the label points too (DCSMM kept 1 of 4 at zoom 3), so layers of areas use `-r1`. `tile-join` (to tile the label points apart) is a broken wrapper here. Fonts: the style's `glyphs` points at OpenFreeMap (Noto Sans); the browser uses the Carto basemap's font server, which serves Noto Sans too. Checked by rendering the styles over the Carto basemap; QGIS does not apply style assets |
| PMTiles | Each vector collection gets `<table>.pmtiles` (tippecanoe `-zg --smallest-maximum-zoom-guess=12 --drop-densest-as-needed`, from a DuckDB FlatGeobuf export) and `styles/default.json`, with a `rel: pmtiles` link, a `visual` asset and a `style`+`default` asset. A display copy: the GeoParquet stays the data (D15). Rebuilt only when the data file's checksum changes. Text columns averaging over 200 characters stay out of the tiles (Surval `PARAMETRE`: 24.5 → 14.6 MB). A max zoom of at least 12 keeps tile positions within about 1 m of the GeoParquet: with `-zg` alone SNO MEMO stopped at zoom 4, and QGIS, which reads the highest zoom, showed points up to ~600 m off. Total size 30 → 77 MB (SNO MEMO 26.7, Surval 28.0). The Portolan browser now maps SNO MEMO (59,161 points) from the tiles. Reason found on the way: QGIS 4 lists collection assets and loads Parquet, but Ubuntu's GDAL has no Parquet driver, while PMTiles is built into every GDAL. conda-forge GDAL 3.13 with `libgdal-arrow-parquet` reads all six GeoParquet files over HTTP, including DuckLake's native geometry |
| Lake housekeeping | Rebuilding `idx.value_index` at each release had left 213 files for 6 in use: it is now written only when its content changes. A release sweep deletes lake files referenced by neither the authoring catalog nor any published frozen release (first run: 237 files, 25.7 MB). Still growing slowly: `meta.tags` and three closure tables get one new file per release, and files kept only for history stay until a retention policy (§6.2 step 9) expires snapshots and old frozen releases |
| Spatial tags | Gazetteer areas cut into 1° tiles (`vocab.concept_tiles`, two passes 10° then 1°: 18 s). Tagging 59k points: 244 s → 0.1 s; 30k polygons: 137 s → 2 s |
| Data matcher | Short numeric notations removed from column ↔ vocabulary matching: the Sandre column `SystemeRefGeoMasseDEau` (codes 26, 40…) had matched IHO area numbers and tagged the dataset with the Baltic Sea |
| Rasters (COG) | Two DYNALIT records with a direct `.tif` download: Ngouja beach surface model (`70af3f21…`, 676×369 float32, EPSG:4471, 1 m) and Zuydcoote orthophoto (`9edf6699…`, 19,155×12,184 RGBA, EPSG:2154, 5 cm). Converted with `gdal_translate -of COG` (DEFLATE, predictor, 512 blocks, overviews, `STATISTICS=YES`): 289 KB and 296 MB, 38 s for the orthophoto. Published as a collection-level `data` asset (PORTO-CORE-017) with raster/proj/render extensions 2.0 and `renders` (the browser cannot guess a pipeline for float32), indexed in `meta.rasters` (D11 simplified: no `stac.items` yet, one COG per collection). Range reads over HTTP: 512-pixel preview 0.26 MB in 2 requests, full-resolution 1024² window 4.8 MB in 4. Coastal rasters lie mostly on land, and the IHO polygons stop 200-300 m off the beaches (generalised coastline), so neither got its IHO area. Fixed with a coastal tolerance: a dataset that touches no area of a gazetteer is tagged with the areas within 1 km, as source `spatial_near`, confidence 0 (Ngouja → Mozambique Channel, Zuydcoote → North Sea; nothing else in the pilot). Limit: per dataset and gazetteer, not per feature. Keeping the original doubles raster storage (334 MB GeoTIFF + 296 MB COG): Q12's size limit applies to rasters too. Other Sextant sources: many DYNALIT dates per site (a series → items), LIDAR only as WCS, backscatter only as internal `file://` paths |
| Raster series | DYNALIT LIDAR of the Mont-Saint-Michel bay (`8d6d9239…`): 24 ESRI ASCII grids of 9,225 × 9,446 cells at 1 m (467 MB of text each, no CRS: the record's EPSG:2154 is assigned). `--select` takes four dates (2009, 2016, 2021, 2026): one STAC item per date at `{item_id}/{item_id}.json`, COG beside it, `item_assets`, temporal extent from the dates, `items.parquet` (stac-geoparquet 0.9, role `collection-mirror`, PORTO-FMT-040). Encoding: the grids are written to the centimetre, so they are stored as Int16 centimetres with `raster:scale` 0.01: every value exactly (checked on all 87 M pixels of a date), 34-40 MB per date against 111 MB for float32 + DEFLATE. LERC with `MAX_Z_ERROR=0.005` was as exact and as small (34-38 MB), but the Portolan browser cannot draw it: its LERC decoder is shipped under a hashed name it does not request (worked around at release by serving `assets/lerc-wasm.wasm`), then its tile loader rejects LERC's band-separate tiles (to report upstream). The browser draws the items once `renders` are also on each item (its item page ignores the collection's). **COPC does not apply**: it is a point-cloud format (LAZ) and this record publishes grids; a record publishing LIDAR points would go to COPC (M7). |
| Point cloud (COPC) | DYNALIT LIDAR survey of the Orne estuary (`12fe8fbd…`): a 1 m DEM GeoTIFF (537 MB) and a 698 MB zip of 10 LAZ flight lines (LAS 1.2, point format 1, **no CRS** in the files; the record's `Lambert 93 (EPSG:2154)` is assigned, which needed the importer to read EPSG codes inside labels). untwine 1.x and PDAL 2.10 from conda-forge in `var/tools/pdal` (no sudo): 136,855,612 points → one COPC of 892 MB in 2 min with 0.5 GB of memory. All points, same scale and offset (coordinates exact); attributes identical point by point on a 50 m window except the scan angle (LAS 1.4: 0.006° steps, 5° → 4.998°). **COPC is 28% larger than the LAZ**: the space saving comes from referencing the zip (`.laz` = reference; a zip with no rule follows its members), not from the format. Published as its own collection (`…_points`, D25-style: one record, several collections) with the pointcloud extension 2.0; `portolan check` treats `.copc.laz` as cloud-native and the catalogue conforms, though the Portolan spec does not define point clouds yet (PORTO-FMT-039). Remote read of a 100 m square: 20 range requests, 2.6 MB. The Portolan browser shows the footprint and an "Open in copc.io" action. The DEM showed two more import gaps, now handled for every raster: an undeclared nodata marker (−10000 on 59% of the grid → declared) and float32 values stored as float64 (written as float32: 106 MB instead of 150 MB, values unchanged). |
| Several tables | SEANOE benthic video annotations, DCE 2015 (`seanoe:119166`, 7 dives) and IBTS 2014 (`seanoe:119186`, 25 dives): a zip of CSV and text files per dive plus a spreadsheet. Files grouped by header, stacked with `source_file`: 6 tables each (video annotations, ecological export, densities, video metadata, navigation, quality-controlled data). Names: `<first three and last two words of the title>_<words that set the files apart, else the first column>`. Navigation tables get points from their first lat/lon pair (here the ship's, `LAT_NAVIRE`; the sledge's `LAT_PAGURE` would be closer to the images: a per-import choice is still missing), hence tiles and sea-area tags. Problems met: Latin-1 info files (sniffed, skipped as not tabular), an `_old` copy (skipped), a tilestats `inf` that broke JSON parsing. Annotators' names (`firstname`, `lastname`) stay in the data as published, out of the value index |
| Software | Pagle (`fba9cf8c…`, `resourceType` software): OGC API Records only. GeoNetwork's `agg_associated` (cross-references: sibling UUIDs, cited DOIs) is kept in `meta.relations`; resources citing the same non-cruise DOI are linked at release (`sharesCitation`): Pagle ↔ both annotation datasets, through the FUTUROBS method report (10.13155/113857). Cruise DOIs found there also give ship tags (L'Europe, Thalassa). A DataCite lookup can fail silently under rate limiting: it is not cached and is retried on the next import |
| Group labels | `meta.namespaces` keeps each owning group's labels (en, fr), description and website from GeoNetwork's `/api/groups/{id}` (no e-mail), saved at each import. Namespace catalogs, the root's child links, group READMEs and the search `group` filter use the English label, else the French one, else the code ("Ocean Pole Odatis" instead of "Collections of the ODATIS group"). Some Sextant labels are long sentences (SURVEILLANCE_LITTORALE: 90 characters) |
| QGIS | QGIS 3.40 lists no collection assets; QGIS 4 does and names layers after the asset `title` (now the dataset title). GeoParquet needs GDAL's Parquet driver, missing from Ubuntu's GDAL: building `ogrsf_frmts/parquet` as a plugin against the installed GDAL 3.12.2 works. **The lake as layers:** GDAL's ADBC driver with libduckdb 2.0.1 lists all 24 lake tables when given an empty DuckDB file in storage v1.0.0 (GDAL 3.12 rejects DuckDB 2.0's header) and a `PRELUDE_STATEMENTS` that attaches the frozen lake and sets a `search_path` over its schemas; a bbox query on EUNIS returns 7,164 features in 0.8 s. Both files are published in `_lake/`. No CRS (casting to `GEOMETRY('EPSG:4326')` makes GDAL lose the geometry column) |

### Validation

- **`portolan check`:** ✓ the catalogue conforms. The 6 remaining warnings are missing column descriptions, which only an ISO 19110 import would provide. The 4 source files it lists as "need conversion" are the kept originals (D7).
- **stac-validator:** 5/5 against STAC 1.1.0 and the table, file, themes and web-map-links extensions. It crashes on the Portolan profile schema (`'list' object has no attribute 'get'`, a tool issue), so the profile is checked by `portolan check` only.
- **`portolan check --live`:** needs an HTTPS base URL, so not run.

### Other findings

- **Deploying on nginx (2026-12-28): ETags must be off.** DuckDB-WASM 2.0.1 (`1.33.1-dev136.0`, the newest `next`) sends the ETag back in `If-Match` with URL-encoded quotes (`%22…%22`); nginx answers 412 and the lake can't be attached. No DuckDB setting stops it (`validate_external_file_cache`, `enable_external_file_cache` tried). Without an ETag, no condition is sent and everything works; to report to duckdb-wasm. The SQL console now attaches with `DATA_PATH` next to the page (`OVERRIDE_DATA_PATH true`), so it works wherever the site is copied. README § Deploying.
- **STAC collection id = table name**, following Portolan's naming rule (it must start with a letter; a UUID can't). Table names are therefore unique across namespaces. The resource UUID is kept in `chartroom:resource_id`.
- **`via` points to the record's HTML landing page;** the ISO XML is an `alternate` link and a `metadata` asset.
- **Missing source records** (e.g. a non-public parent series) are logged and skipped.
- **Former vessels:** the cruise DOIs name ships no longer in the fleet (Le Suroît), so the fleet vocabulary has a "former vessels" category.
- **Not incremental yet:** every collection is regenerated at each release, because the DuckLake asset carries the checksum of the frozen catalog. Incremental release (step 2 of §6.2) remains to be done.
- **Timings:** the clean rebuild takes about 5 min, about 3 of them simplifying the IHO polygons (one-off; could be cached as Parquet).

