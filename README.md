# Chartroom: proof of concept

A catalogue for any kind of resource, built from static files. The design is in [PLAN.md](PLAN.md):
- **DuckLake** is the source of truth for metadata, vocabularies and data. A frozen copy is the public SQL endpoint.
- **Portolan STAC** describes the data.
- **OGC API Records** covers every resource type.
- **Vocabularies are data**, used for tagging, browsing and joins.

This POC covers one path through all of it. It imports a few Sextant records, their data and some vocabularies, releases a static tree, and queries it over plain HTTP from DuckDB or a browser.

## Prerequisites

Linux on x86-64 (the tools installer downloads Linux x86-64 builds). No sudo is needed for any of it.

| Needed for | What | How to install |
|---|---|---|
| everything | Python 3.14 and the project's packages | [uv](https://docs.astral.sh/uv/): `curl -LsSf https://astral.sh/uv/install.sh \| sh`, then `uv sync` (uv fetches Python 3.14 itself) |
| everything | git, curl, bzip2 | usually already there (`sudo apt install git curl bzip2` otherwise) |
| the Portolan browser, built once (about 4 GB of memory, or copy a build) | Node 24, pnpm | [nvm](https://github.com/nvm-sh/nvm): `nvm install 24`, then `corepack enable pnpm` (or `npm install -g pnpm`) |
| importing rasters | GDAL (`gdal_translate`, `gdaldem`, `gdal_calc`, `gdal_edit`) | `scripts/tools.sh` |
| importing point clouds | PDAL, untwine | `scripts/tools.sh` |
| tiles, when vector data changed | tippecanoe 2.x | `scripts/tools.sh` |
| site styles | Tailwind CSS CLI 4 | `scripts/tools.sh` (without it, a release uses the last compiled `web/dist/site.css`) |

`scripts/tools.sh` installs these under `var/tools` (about 1.3 GB, once): the Tailwind CLI, and GDAL, PDAL, untwine and tippecanoe from conda-forge with micromamba. `pilot.sh` runs it first, and the `chartroom` command finds the tools there after any installed on the system. A release whose data hasn't changed needs none of them.

Disk: a full rebuild uses about 9 GB: downloads kept in `var/inbox` and `var/cache` (4.6 GB), the published tree `public/` (2.1 GB), the tools and the Python environment (2 GB).

## Run

```sh
uv sync
# once: build the Portolan browser next to this folder (the release copies it to public/browser/);
# e828947 is the commit tested with this POC (CHARTROOM_BROWSER_DIST points elsewhere)
git clone https://github.com/portolan-sdi/portolan-browser.git ../portolan-browser
(cd ../portolan-browser && git checkout e828947 && pnpm install --frozen-lockfile && NODE_OPTIONS=--max-old-space-size=4096 DYNAMIC_CONFIG=true pnpm build)
# the build peaks at about 3.6 GB of memory; on a smaller machine build elsewhere and copy dist/ (62 MB, the same for any address)
./scripts/pilot.sh          # tools, then rebuild from scratch (about 9 min with downloads cached: the IHO layer is 149 MB of polygons, the orthophoto and LIDAR grids 2.2 GB, kept in var/inbox)
uv run chartroom serve      # http://localhost:8000/  (Range + CORS)
```

Then open:
- http://localhost:8000/ : index
- http://localhost:8000/search.html : full-text search with facets (Pagefind), on metadata, vocabulary labels and data values
- http://localhost:8000/browser/ : the Portolan browser on the STAC tree
- http://localhost:8000/sql.html : SQL in the browser (DuckDB-WASM); `?q=` takes SQL or an example's name (`?q=lake`: lake statistics from its metadata); joins between layers (`?q=ports_raster`, `thau`, `lagoons`, `atalante`, `posidonia`); a **Datasets in this query** panel shows the record, licence and used columns of each lake table the query names
- http://localhost:8000/portals.html : Sextant's portals and group catalogues (the views), with their names and descriptions from Sextant's groups API, a link to their resources in search and their JSON
- http://localhost:8000/access.html : data access: DuckDB, Python (pandas, GeoPandas), QGIS and the endpoints

The pages around the browser (home, search, SQL console, resource pages) share one header, footer and stylesheet (`site.py`). Styles are Tailwind CSS 4: `web/site.css` is the source (the Portolan browser's blue as the `brand` colour, a few component classes), compiled at release by the standalone CLI into `web/dist/site.css` (kept, used when the CLI is missing) and `public/assets/site.css`. The Portolan browser keeps its own interface below the site's header: at release a script puts `site.header` above it (`search.site_bar`), in a shadow root with the site's stylesheet so that Tailwind and the browser's Bootstrap never meet, and hides the browser's own logo and title; its tools (sidebar, favourites, catalogue, language) stay. The browser's configuration has no header option, and it replaces `<body>`'s content when it mounts, so the script adds its CSS to `<head>` and puts the header back if the app redraws.

[DEMO.md](DEMO.md) walks through all of it as a demo script, QGIS included.

Or query from any DuckDB 2.0:

```sql
INSTALL ducklake; INSTALL spatial; LOAD spatial;
ATTACH 'ducklake:http://localhost:8000/_lake/current.ducklake' AS cat (READ_ONLY);
SELECT * FROM cat.meta.resources;
```

## Commands

| Command | Does |
|---|---|
| `chartroom init` | create the authoring lake (`var/authoring.ducklake`, DATA_PATH `public/stac/`) |
| `chartroom vocab fleet` | French Oceanographic Fleet (`vocabularies/fleet.yaml`): categories › ships and vehicles |
| `chartroom vocab iho` | IHO Sea Areas (Marine Regions), with geometries |
| `chartroom vocab table --table ns.t --scheme id --id-col c --labels col:lang,... [--where SQL]` | turn a lake table into a vocabulary (one concept per identifier) |
| `chartroom import geonetwork --uuid … [--with-data] [--layer L[,L2]] [--data-source URL#layer] [--select REGEX]` | import GeoNetwork records (default: Sextant), and their data; several WFS layers are stacked in one table. From a WFS, a GeoPackage is fetched when offered, else GML pages (zipped together as the original). `--select` takes every download link whose name, URL or description matches: rasters become a series (one STAC item per file), tabular files one lake table per kind of file |
| `chartroom import geonetwork --uuid-file F [--report R.jsonl] [--force] [--workers 4] [--batch 100]` | import a list of records (one UUID per line, `#` comments); a failing record is reported and skipped; `--report` appends one JSON line per record. Metadata-only imports of several records run in batches: one search request per 100 records, no XML request for a record whose `changeDate` and mapper are unchanged, XML and new overview images fetched by 4 threads, one lake snapshot per batch. `--force` fetches and maps everything again. WMS styles are only fetched for records with data |
| HTTP politeness | at most 4 requests at once per host, starting at least 0.1 s apart (`chartroom/http.py`); overview images are only checked (size, checksum) with a 10 s timeout, and a host that times out is skipped for the rest of the run |
| Resource ids in file names | `r/<id>.html`, `records/items/<id>.json`: characters other than letters, digits, `.`, `_`, `-` are written `~XX` (`ifremer.fr/98803` → `ifremer.fr~2F98803`, `seanoe:47080` → `seanoe~3A47080`); `lake.path_id` and `pathId` in the SQL console |
| `uv run python scripts/sextant_sample.py --n 500 --seed 1` | list every public Sextant record (`scale/sextant-records.tsv`) and draw a reproducible random sample not yet in the lake (`scale/sample-500.txt`), for scale tests ([PLAN-sextant-clone.md](PLAN-sextant-clone.md)) |
| `chartroom release` | compact, derive (tags, value index), freeze, generate STAC / views / Records / search index / resource pages, copy the browser |
| `chartroom serve` | serve `public/` |
| `chartroom sql "SELECT …"` | query the authoring lake |

## Deploying

`public/` is a static site: copy it to any web server. Two things to get right:

1. **Build for its final address.** Release with the public URL, ending in `/`:
   ```sh
   CHARTROOM_BASE_URL=https://apps.titellus.net/chartroom/ uv run chartroom release
   ```
   The STAC and Records links, the DuckDB, Python and QGIS text on the data access page, and the frozen lake's `DATA_PATH` (used by DuckDB and QGIS) take this address. The SQL console doesn't depend on it: it reads the lake and its data next to the page.
   To build on another machine, copy the project with `var/authoring.ducklake` and `public/` (the lake's data files live in `public/stac/`), run `uv sync`, then the release. The lake opens from any folder: the workspace's own `public/stac/` replaces the path stored in the catalog. The release also needs tippecanoe for collections whose data changed, and a built portolan-browser (`CHARTROOM_BROWSER_DIST`, default `../portolan-browser/dist`); without one, the browser already in `public/browser/` is configured again for the base URL (its `<base>`, `runtime-config.js` and site header). GDAL is not needed for a release (only to import rasters; PDAL only to import point clouds): COG compression is read from the file's TIFF tags, and raster thumbnails are kept until their COG changes.
2. **Serve without ETags** the files read by byte ranges. DuckDB-WASM 2.0.1 (`@duckdb/duckdb-wasm@1.33.1-dev136.0`) sends the ETag back in `If-Match` with its quotes URL-encoded (`%22…%22`). A server that checks `If-Match`, such as nginx, then answers **412** and the SQL console stops with "ETag … changed after it was opened". Without an ETag, DuckDB sends no condition; `Last-Modified` still lets browsers revalidate. With nginx:
   ```nginx
   location /chartroom/ {
       etag off;   # DuckDB-WASM 2.0.1 bug: If-Match with URL-encoded quotes → 412
   }
   ```
   Range requests must work (nginx does them by default for static files). To query the lake from other sites, add CORS headers (`Access-Control-Allow-Origin`, `Access-Control-Allow-Headers: Range`, `Access-Control-Expose-Headers: Content-Length, Content-Range`), as `chartroom serve` does.

## What gets published

```
public/
├── stac/                 Portolan catalogue (canonical tree) = DuckLake DATA_PATH
│   ├── catalog.json      root → one catalog per namespace (owning group, titled with its label from `meta.namespaces`)
│   └── <ns>/<table>/     collection.json, README.md, AGENTS.md, thumbnail.png,
│                         ducklake-<uuid>.parquet (the lake's own file), source/ (original + ISO XML)
├── views/<portal>/       portal catalogues (Sextant subportals), pointing to the canonical collections
├── records/              OGC API Records crawlable catalogue: every resource, with or without data
│                         <table>.pmtiles + styles/default.json (vector collections: tiles for maps and
│                         for QGIS 4 builds whose GDAL lacks Parquet; rebuilt only when the data changes)
│                         assets: the generated `thumbnail` and the source record's own `overview`
│                         (linked where its authors publish it, with size and checksum taken at import)
│   <ns>/<raster>/        raster collections: <raster>.tif (COG) as the `data` asset, with proj:*, bands
│                         (statistics, nodata) and `renders`; not in the lake, indexed in `meta.rasters`
│                         a series: <item_id>/<item_id>.json + .tif per date, and items.parquet
├── _lake/current.ducklake  frozen DuckLake catalog (storage v1.4.0, DuckLake 1.1)
├── _lake/chartroom.duckdb  empty DuckDB file (storage v1.0.0) that GDAL's ADBC driver opens, and
├── _lake/qgis-prelude.txt  the PRELUDE_STATEMENTS that attach the lake in it (QGIS: the lake as layers)
├── _index/*.parquet      resources, tags, memberships, concepts, closure, value index
├── pagefind/             static search index (one record per resource, with facets)
├── r/<id>.html           one page per resource: links to the browser, SQL, record, source
├── browser/              portolan-browser build, configured by runtime-config.js
├── index.html, search.html, sql.html, portals.html, access.html
```

## Layout of the code

`src/chartroom/`:
- `lake.py`: schemas
- `vocab.py`: fleet, cruises via DataCite, IHO, tables as vocabularies, closure
- `geonetwork.py`: import and mapping from the search index
- `links.py`: link classification
- `ingest.py`: fetch, then terrio → Arrow → DuckDB; text and axis-order repairs; profiling; vocabulary matching; lake write
- `derive.py`: spatial and data tags, closeMatch, memberships
- `overviews.py`: the source record's graphic overviews, kept by reference beside the generated thumbnail
- `tiles.py`: PMTiles (DuckDB → FlatGeobuf → tippecanoe) and MapLibre styles: one colour, and by class when a column reads as a code list
- `search.py`: value index (in the lake), Pagefind records and facets, resource pages, browser copy
- `release.py`: freeze and generate
- `serve.py`

Throwaway experiments are in `spikes/`.

## Search

`idx.value_index` holds the distinct short text values of every lake table (columns with at most 20,000 distinct values; numbers and links left out), matched to vocabulary concepts when a value is a concept's code or label. It is part of the public lake, so the same search is a SQL query:

```sql
SELECT r.title->>'$.fr', v."column", v.value FROM cat.idx.value_index v
JOIN cat.meta.resources r ON r.id = v.resource_id WHERE v.value_norm LIKE '%penerf%';
```

Sea-area tags (`derive.py`) come from the data's geometries for lake tables, else from the bounding box (an area must cover at least 5% of it). Gazetteer coastlines are generalised, so a dataset that touches no area of a vocabulary is tagged with the areas within 1 km, as source `spatial_near` with confidence 0 (Ngouja beach → Mozambique Channel, Zuydcoote → North Sea).

The Pagefind index adds those values to each resource's text, with the labels of its tags and of their ancestors (a cruise brings its ship). Filters: type, data, group, publisher, catalogue (with parent portals), sea area, MSFD subregion, ship, cruise. Suggested tags (ship names found in free text) are left out.

`search.html` (source: `src/chartroom/web/search.html`) uses the Pagefind JavaScript API rather than its stock UI. An empty box lists every resource by title, 20 per page. Values inside one filter are combined with OR, filters with AND, and active filters show as removable chips. The query, filters and page are kept in the URL (`?q=…&f=ship:Thalassa&p=2`).

## Housekeeping at release

- The release ends with `step times:`, the duration of each step (scale tests: [PLAN-sextant-clone.md](PLAN-sextant-clone.md)).
- Pages, records and the search index are built from one query per lake table (`lake.by_resource`), never one per resource: each lake query costs ~10 ms whatever its size.
- The home page lists the resources with data, then the 30 latest metadata records; the search page has them all.
- The value index is built in a temporary table and written to the lake only when it changed.
- `sweep` deletes `ducklake-*.parquet` files that neither the authoring catalog nor any published frozen
  release references. DuckLake's own cleanup isn't used: it would delete files an older release still reads,
  and its orphan cleanup would delete everything else in the collection folders.

## Originals

`chartroom.toml` says, by file extension, what happens to an original once converted:

```toml
[originals]
default = "keep"        # a copy beside the data, under source/<sha>/<file>
".tif" = "reference"    # no copy: URL, size and checksum in meta.sources, linked from the collection
".asc" = "reference"
".laz" = "reference"    # LAS/LAZ → COPC
".las" = "reference"
```

`reference` is for conversions that lose nothing the original holds (GeoTIFF → COG, ASCII grid → COG as scaled integers). The collection (or each item of a series) then has a `source` asset pointing to the file where its publisher serves it, with the size and checksum taken at import. WFS fetches have no single file to point to, so their zipped pages are always kept. A zip with no rule of its own follows its files when they agree: a zip of LAZ flight lines is referenced like LAZ.

## Rasters

A GeoTIFF or ASCII grid linked from a record (`--with-data`) is converted to a Cloud Optimized GeoTIFF (`raster.py`: `gdal_translate -of COG`, 512-pixel blocks, overviews, embedded statistics) and written to its collection folder. DuckLake holds no rasters, so `meta.rasters` has one row per COG (CRS, size, transform, bounds, bands with statistics, and for a series the item id and date).
- **Encoding:** DEFLATE with a predictor (lossless) by default. A text grid (`.asc`) is written at a known precision (its decimals), so it is stored as integers of its last decimal (Int16 when the range fits, else Int32) with a scale (`raster:scale` 0.01 for centimetres): every source value exactly, at 34-40 MB per Mont-Saint-Michel date against 111 MB as float32. QGIS and GDAL apply the scale; statistics and render ranges are in stored units. LERC (34 MB, as exact) was tried first, but the Portolan browser's tile loader cannot draw LERC tiles.
- **CRS:** kept from the file; when a file carries none (ASCII grids, the Orne GeoTIFF), the record's reference system is assigned, also when the record labels it (`Lambert 93 (EPSG:2154)`).
- **Undeclared nodata and float64:** a grid that declares no nodata but whose minimum is a usual marker (−9999, −10000, −32768…) covering at least 1% of it gets that nodata declared (the Orne DEM: −10000 on 59% of the grid). A float64 band whose values are all float32 exactly is written as float32: the same values, half the size (Orne DEM: 106 MB instead of 150 MB).
- **One COG:** a collection-level `data` asset with `proj:*` and `bands` (raster extension 2.0).
- **A series** (`--select` on several files, dated from their names): one STAC item per file at `{collection}/{item_id}/{item_id}.json` with its COG beside it, `item_assets`, a temporal extent from the dates, and `items.parquet` (stac-geoparquet, role `collection-mirror`) to pick dates with DuckDB.
- **`renders`** (render extension 2.0) for the Portolan browser: true colour for 3 bands or more, otherwise viridis over mean ± 2 standard deviations; a thumbnail drawn the same way.

Search has a `format` facet (raster, raster series, point cloud, vector, table, several tables).

## Point clouds

LAS/LAZ files linked from a record (often a zip of flight lines) are merged into one COPC, Cloud Optimized Point Cloud (`pointcloud.py`), in their own collection (`<name>_points` when the record also has a raster). DuckLake holds no point clouds: `meta.pointclouds` has one row per COPC (points, CRS, bounds in native units and lon/lat, density, attributes, LAS version and point format).
- **Conversion:** untwine (streaming, 0.5 GB of memory for 137 million points, 2 minutes). Every point is kept and coordinates are exact (same scale and offset). COPC requires LAS 1.4 point format 6 to 8, so a LAS 1.2 file's scan angle (whole degrees) becomes 0.006° steps (5° → 4.998°); every other attribute is unchanged (checked point by point on a window). The file is about 28% larger than the source LAZ (spatial chunks compress less well than scan order), so the saving comes from referencing the original rather than copying it.
- **CRS:** kept from the files, or the record's assigned when they carry none.
- **STAC:** a collection-level `data` asset of type `application/vnd.laszip+copc` with the pointcloud extension 2.0 (`pc:count`, `pc:type`, `pc:encoding`, `pc:schemas`, `pc:density`) and `proj:code`/`proj:bbox`. The Portolan spec does not define point clouds yet (PORTO-FMT-039), but `portolan check` counts `.copc.laz` as cloud-native and the catalogue still conforms.
- **Thumbnail:** highest point per cell from the coarse levels of the octree only (PDAL `readers.copc` with a resolution), under a second.
- **Reading:** QGIS (Add Point Cloud Layer by URL, or the STAC panel in QGIS 4; 3D view), PDAL `readers.copc` with `bounds` (a 100 m square: 20 range requests, 2.6 MB of 892 MB), the copc.io viewer (linked from the resource page and from the Portolan browser's asset actions).

## Several tables per resource

A record whose data is a zip of files (one folder per dive, per station…) gives one lake table per kind of file: files are grouped by their header row and stacked, with a `source_file` column naming the file of each row (`ingest_tables`). Tables are named `<title>_<kind>`: a long title keeps its first three and last two meaningful words (`benthic_video_human_dce_2015`), the kind comes from the words that set its files apart (`ecologicalexport`, `nav`) or from their folder (`donnees_biigle`). A table with a latitude/longitude column pair gets point geometries (the first pair in range), hence a map, vector tiles and sea-area tags. `meta.tables` lists the tables of each resource; `meta.resources.lake_table` is the largest. Each table is its own STAC collection (Portolan: one Parquet file per tabular collection), all linked from the record and the resource page.

## Several layers, one data model

### Styles by class

Each vector collection gets a one-colour style (`styles/default.json`) and, when a column reads as a short code list, a style that colours the features by its values (`styles/by-<column>.json`). The classified style is the collection's default `style` asset ("By <column>"), the plain one stays as `style-plain` ("One colour"); the Portolan browser offers both in its style menu and draws the legend from the style's `match` expression. `tiles.classify` picks the column:

- text, 2 to 40 values, filled on at least half the rows; up to 12 colours, or the 11 most frequent values covering 90% of the rows with the rest in grey;
- a name that announces a code list (type, category, class, status, theme, habitat, EUNIS…) wins; other columns need at most 8 short values; identifiers, links, dates, names, free text and numeric codes are never chosen;
- a hierarchical code list ("A5.14 : Circalittoral coarse sediment", up to 80 values in 2 to 12 top-level groups) keeps every value: one hue per top-level group, a shade per value, legend ordered by code;
- `source_layer` and `source_file` only win when no data column qualifies.

**Choosing a download.** A download whose name, description and URL share no word with the record's title (and whose URL does not hold the record's identifier, as SEANOE's and Sextant's own files do) is not taken: GEBCO 2020 lists two IBCSO background maps as GeoTIFF zips, which would otherwise have been published as the grid. The import log names the refused files; `--data-source URL` takes one anyway. WFS layers the record lists but the service no longer serves are left out and reported (DCE Loire-Bretagne: 2011-2013), and a single-file format the server fails on falls back to GML pages. Text read in the wrong single-byte code page is repaired too (`Rivi\x8are` → `Rivière`, DOS code page 850).

**The source map's own colours.** When the record links a WMS layer, the release asks it for its style (`GetStyles`, SLD; fetched again at each import, cached in `var/cache/http/sld`). An SLD made of plain categories, one `column = value` filter and one colour per rule, becomes the default style "As in the source map" (`styles/source.json`), if the column is in the table and the rules colour at least half its rows; "By <column>" and "One colour" stay in the menu, and the SLDs are kept as `source/<layer>.sld` (role `metadata`). `srcstyle.py` reads the SLD rule by rule rather than as XML, since MapServer cuts long filters short and leaves the document malformed; values match ignoring case and spaces, or by their leading code (the data spells "A5.23 : Infralittoral fine sand" and "…sands"). In the pilot only the EUNIS habitat map has such a style (45 rules over its Atlantic and Mediterranean layers, all 42 values matched); the other Sextant layers use one symbol.

A column whose name announces a code list may hold up to 200 values (SISMER `VESSEL`: 148 ships): its 11 most frequent are coloured if they cover 60% of the rows, the rest grey; placeholders ("Unknown", "inconnu") count as empty. When the classed column holds codes and another column gives exactly one label per code, at least twice as long, with a label-like name (English first, then French) or a shared word (`CODE_EUNIS` → `EUNIS_EN`), the style matches on the labels, so the legend names the classes (Iroise benthic map). Polygons whose areas add up to more than the box around them (overlapping cruise boxes) are drawn as outlines over a faint fill.

Tiles go up to zoom 12 at least, unless that would take more than 200,000 tiles at the top zoom (estimated from the point count, line length and polygon area): the zoom is then fixed lower (SISMER cruise tracks crossing oceans: zoom 7).

Picks in the pilot: DCSMM `srm_fr` (4), SNO MEMO `Variables` (5 sensor sets), EUNIS habitats `EUNIS` (42 habitats in groups A1–A6), seaports `Status` (8), water bodies `TypeMasseDEauTransition` (11 + other), Surval `THEME` (11 + other), DCE 2015 navigation `source_file` (7 dives); IBTS 2014 navigation has none. The choice is cached with the tiles and made again when the data or the rules (`CLASSES_VERSION`) change.

**Labels.** Every generated style also names the features, from a name-like text column (name, nom, libellé, title…) that is filled for 80% of the features, 2 to 40 characters on average, and mostly distinct; a layer of at most 50 features may use any text column naming each one (DCSMM `srm_fr`, French first). People's names (`firstname`, `lastname`, `*_by`, author) are never used. Picks: seaports `Name`, Surval `LIEU_LIBELLE`, water bodies `NomMasseDEau`, DCE `NOM_ME`, cruises `CRUISE_NAME`, DCSMM `srm_fr`; SNO MEMO's `Nom_indivi` names a handful of animals across 59,161 points, so it gets none. Labels show from zoom 0 up to 500 features, then from zoom 5, 7 or 9 with more. Points are labelled under the point and tracks along the line; areas get one label point each (`ST_PointOnSurface`), written to a second tile layer `<table>_labels`, because labelling the polygons repeats the name on every tile and part they span. In a layer of areas every label point is kept (`-r1` instead of `-Bg`, which thins out points). The style carries a `glyphs` URL (OpenFreeMap fonts, Noto Sans) for other MapLibre clients; the Portolan browser uses its basemap's fonts, which include Noto Sans. QGIS lists the style asset but does not apply it.

Layers that share their columns (Surval's point, line and polygon sites; the EUNIS habitat map's Atlantic and Mediterranean layers) are stacked in one lake table, with a `source_layer` column naming each row's layer. The collection's `data` asset lists them in its description and declares `vector:geometry_types` (STAC vector extension 0.1.0, as Portolan's CLI writes it); the README has a Layers table; the vector tiles and their style draw every geometry type. One table keeps one query for all sites; QGIS offers one sublayer per geometry type when it opens the GeoParquet.

## Relations and software

Cross-references of a record (sibling records, cited DOIs: GeoNetwork's `agg_associated`) are kept in `meta.relations`. At release, resources that cite the same work (other than a cruise DOI, which becomes a ship tag) are linked to each other (`sharesCitation`): the Pagle software and the annotation datasets made with it cite the same method report. Records and resource pages show these links: to the imported record, to the DOI, or to the source catalogue's record. Software records are published in OGC API Records only (no STAC: no data).

Person-name columns (`firstname`, `lastname`, `user`, `operator`…) stay in the data as published, but out of the search value index.

## QGIS

- **STAC panel** (QGIS 4): `http://localhost:8000/stac/catalog.json`. Each collection lists `data` (GeoParquet: needs a GDAL with the Parquet driver; COG for rasters) and `visual` (PMTiles, any GDAL). Layers are named after the dataset.
- **The lake as layers:** GDAL's ADBC driver with `libduckdb.so` 2.0.1 opens `_lake/chartroom.duckdb` with the open option `PRELUDE_STATEMENTS` set to the text of `_lake/qgis-prelude.txt`. The prelude attaches the lake and sets a `search_path` over its schemas, so the 24 tables appear by name. GDAL 3.12 only recognises DuckDB files with the old storage header, hence the empty v1.0.0 file. No CRS is carried: set EPSG:4326.

Step by step in [DEMO.md](DEMO.md).

