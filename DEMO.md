# Chartroom: demo guide

A walk through what the proof of concept does, in the order that tells the story best. Each step says what to open or type and what you should see. Allow 30 to 45 minutes for all of it; steps 2, 3, 5 and 7 make a 15-minute version.

The idea in one sentence: **the catalogue is a set of static files** (a frozen DuckLake, a Portolan STAC tree, OGC API Records, a search index and web pages). Search on metadata and on data, vocabularies, maps and SQL across datasets all run in the browser or in QGIS, with no server code.

## 0. Before the demo

Once:

```sh
uv sync
(cd ../portolan-browser && pnpm install --frozen-lockfile && DYNAMIC_CONFIG=true pnpm build)
# tippecanoe 2.x and the GDAL command-line tools (gdal_translate, gdalinfo, gdaldem) on the PATH
```

Then build and serve:

```sh
./scripts/pilot.sh        # rebuilds everything from Sextant, about 9 minutes (downloads, 2.5 GB, are kept for the next time)
uv run chartroom serve    # http://localhost:8000/
```

`pilot.sh` ends with `released snapshot N`. Run `portolan check public/stac` once: it should say **✓ Catalog conforms**, with 6 warnings about columns that have no description (the Sextant sources give none). Its last lines say 4 source files "need conversion": those are the original files kept beside the converted data (GeoPackage, zipped GML, the two source GeoTIFFs), as intended.

For the QGIS steps: QGIS 4.x, the GDAL Parquet plugin (see [§7](#7-qgis-the-same-files-on-the-desktop)) and, for step 7c, `libduckdb.so` 2.0.1 where GDAL finds it.

## 1. What is in the pilot

Open http://localhost:8000/. The table lists 20 resources imported from Sextant by their UUID, with or without their data, and the lake also holds 5 vocabularies:

| Kind | Examples | Where the data comes from |
|---|---|---|
| Vocabularies (reference data) | French oceanographic fleet (22 categories, ships and vehicles), cruises (21, from DOIs), IHO sea areas (101), MSFD subregions (4), UN/LOCODE seaports (11,229) | YAML, DataCite, Marine Regions WFS, two Sextant datasets |
| Vector | Seaports, EUNIS seabed habitats, Surval monitoring sites, SNO MEMO seal positions, water bodies, MSFD subregions | WFS (GeoPackage when the server offers it, else GML) or a file download, converted to GeoParquet in the lake |
| Raster | Ngouja beach surface model (Mayotte), Zuydcoote orthophoto (Dunkirk) | GeoTIFF download, converted to Cloud Optimized GeoTIFF |
| Raster series | LIDAR elevation models of the Mont-Saint-Michel bay, 4 dates from 2009 to 2026 | ASCII grids, one COG and one STAC item per date |
| Several tables | Benthic video annotations of the DCE 2015 and IBTS 2014 cruises, 6 tables each | A zip of CSV and text files per dive, plus a spreadsheet |
| Software | Pagle, a benthic video toolbox | The record alone, linked to the datasets made with it |
| Metadata only | SEANOE datasets, bathymetry and backscatter surveys, maritime boundaries | The record alone |

Talking points:
- **One import command** (`chartroom import geonetwork --with-data --uuid …`) brings the record, keeps its ISO XML unchanged, picks the best data link and converts the data. The original file is kept next to the converted one.
- Each resource is tagged automatically: **sea areas** from where the data actually lies, **ships** from the cruise DOIs it cites, **codes** found in its columns (e.g. MSFD subregion codes).

## 2. Search on metadata and on data

Open http://localhost:8000/search.html. With an empty box it lists everything, 20 per page, with filters on the left.

| Type | You get | Why it is interesting |
|---|---|---|
| `Bécancour` (or `becancour`) | Worldwide list of seaports | The name is a value inside the data, not in the metadata; accents don't matter |
| `A5.14` | EUNIS habitats map | A habitat code found in a data column |
| `Penerf` | Water bodies, Surval sites and seaports | A place name found only in the data of three datasets from three producers |
| `Pourquoi pas` | EMSO-Azores, Rainbow and Lucky Strike datasets | Ship found through the cruise DOIs the records cite |
| `golfe de Gascogne` or `Bay of Biscay` | 6 datasets in the Bay of Biscay | French and English labels of the same area: the IHO sea area and the MSFD subregion |

Then the filters:
- **Ship › Pourquoi pas ?**: 3 datasets, reached through cruise › ship links. Add **Marion Dufresne**: 5 datasets, because values in one filter combine with OR (the two Mayotte surveys join).
- **Format › raster**, then **Sea area › Mozambique Channel**: the Ngouja beach alone, because filters combine with AND. Active filters show as chips above the results. The beach lies 313 m outside the generalised IHO polygon: datasets that touch no sea area are tagged with the areas within 1 km (coastal tolerance).
- Copy the URL: it holds the query, the filters and the page, so the search can be shared.

Open a result (e.g. the seaports). The resource page shows the authors' overview image from Sextant next to the thumbnail drawn from the data, the tags, the values found in the data, and links to the browser, SQL, the OGC API Records record and the Sextant record.

## 3. SQL across datasets, in the browser

Open http://localhost:8000/sql.html. DuckDB runs in the page (DuckDB-WASM) and attaches the published lake over HTTP. Click the first three buttons:

1. **Datasets by ship**: tags → cruise → ship, through the vocabulary hierarchy (Pourquoi pas ? first, with 3).
2. **Datasets by sea area**: the spatial tags, with the share of each dataset in each area.
3. **Water bodies per MSFD subregion**: a spatial join between two datasets from two different producers (Sandre and the French marine protected areas agency).

Above the results, **Datasets in this query** shows the record of each lake table the query names (`cat.<group>.<table>`): title linked to its page, type, producer, period, licence, and the columns the query uses with their type, number of values and linked vocabulary (VESSEL → French Oceanographic Fleet, ports → UN/LOCODE). Vocabulary tables list the vocabularies the query names by id. It is read from the lake itself (`meta.resources`, `meta.tables`, `meta.columns`, `vocab.schemes`) right after the query.

**Joins between layers.** Every lake table is a layer with a lon/lat geometry column, so layers from different producers join directly (each button is also a link, `sql.html?q=<name>`):

| Button (`?q=`) | Question | Answer, as published | Browser |
|---|---|---|---|
| Ports near the rasters (`ports_raster`) | Which seaports fall inside, or within 5 km of, each raster's footprint? | Orne LIDAR: Ouistreham and Lion-sur-Mer inside, Blainville-sur-Orne 2.3 km and Luc-sur-Mer 4.2 km outside; Mont-Saint-Michel: Genêts inside; Ngouja: Kani Kéli 1.7 km out | 13 rows, 0.5 s |
| Surval sites in Étang de Thau (`thau`) | Which Surval monitoring sites lie in water body FRDT10? | 362 sites (Bouzigues, Marseillan, Mèze…), with their programmes and years | 0.4 s |
| Surval sites per lagoon, type T10 (`lagoons`) | How many sites per Mediterranean lagoon water body, and does Surval's own water-body code agree? | 28 water bodies, Thau first (362 sites, 361 with the same code in Surval) | 0.9 s |
| L'Atalante this year (`atalante`) | Where did L'Atalante sail in 2026? | 9 cruises: Mediterranean from La Seyne-sur-Mer until April, transit to Brest, then OVIDE (North Atlantic), REDECOR (Bay of Biscay, Celtic Sea) and a November trial | 1.5 s |
| Cruises over Posidonia (`posidonia`) | Which ships' tracks crossed Posidonia meadows (EUNIS A5.535)? | 16 ships, L'Europe (413 cruises) and Téthys II (251) first | 9 s |

Rasters join through their footprint (`meta.rasters.bbox`), not their pixel values. The L'Atalante query takes the current year through a subquery: DuckDB-WASM 2.0.1 fails when `today()` is pushed into the lake scan.

Then type a query of your own, for example search on data in SQL (13 rows, from three datasets):

```sql
SELECT r.title->>'$.fr' AS dataset, v."column", v.value
FROM cat.idx.value_index v JOIN cat.meta.resources r ON r.id = v.resource_id
WHERE v.value_norm LIKE '%penerf%';
```

Talking point: the same lake answers from the DuckDB command line, Python or a notebook:

```sql
INSTALL ducklake; INSTALL spatial; LOAD spatial;
ATTACH 'ducklake:http://localhost:8000/_lake/current.ducklake' AS cat (READ_ONLY);
SELECT id, title->>'$.en' FROM cat.meta.resources;
```

**Lake overview** and **Lake tables** (buttons, or `sql.html?q=lake`) describe the lake from its own metadata, without reading a data file: tables, geometry layers, rows, files and megabytes per part (data, `meta`, `vocab`, `idx`), plus the rasters and point clouds that sit beside it; then every table, largest first. They rest on DuckLake's `ducklake_table_info('cat')` and DuckDB's `duckdb_tables()`, which any DuckDB that attaches the lake can run.

## 4. Vocabularies as data

Vocabularies are tables of the lake (`vocab.concepts`, `vocab.concept_closure`, `vocab.concept_relations`, `vocab.concept_geometries`), not lists in a configuration file. In the SQL console:

```sql
-- the fleet: categories › ships, and how many datasets each ship reaches through its cruises
SELECT c.pref_label->>'fr' AS concept, c.broader, count(DISTINCT t.resource_id) AS datasets
FROM cat.vocab.concepts c
LEFT JOIN cat.vocab.concept_closure cc ON cc.ancestor = c.uri
LEFT JOIN cat.meta.tags t ON t.concept_uri = cc.uri AND t.source = 'resolved'
WHERE c.scheme_id = 'fleet' GROUP BY ALL ORDER BY datasets DESC;
```

Talking points:
- A sea area is a concept **with a geometry**: tagging a dataset by sea area is a spatial join, and the same polygons serve any user query.
- The seaports dataset is also a vocabulary (`ports`, 11,229 UN/LOCODE codes): a dataset can become a reference for others.

## 5. The Portolan browser

Open http://localhost:8000/browser/. Collections are grouped by owning group (the Sextant `groupOwner`), under the group's own label from Sextant.

| Open | Show |
|---|---|
| Ocean Pole Odatis › SNO MEMO | The map draws all 59,161 seal positions from the vector tiles (PMTiles), coloured by the sensors carried (`Variables`; zoom out once: the points are in the Southern Ocean); below, a preview of the GeoParquet rows |
| REBENT › Map of physical habitats of seabeds | Drawn with Sextant's own colours, converted from the WMS layers' SLD ("As in the source map"): compare with the layer in Sextant's map viewer. The style menu also offers "By EUNIS" (one hue per top-level group A1–A6, a shade per habitat) and "One colour" |
| Données des réseaux d'observation et de surveillance… › Données par paramètre | Points, lines and polygons in one collection; the large rectangle is the collection's extent |
| DYNALIT - Dynamique du littoral… › Orthophoto Zuydcoote | A 296 MB raster decoded in the page from the COG, tile by tile, with transparent margins |
| DYNALIT - Dynamique du littoral… › Plage de Ngouja | A float elevation model, coloured with viridis from the `renders` declared in the STAC metadata |

Talking points:
- Every collection carries its data (GeoParquet or COG), its original file, the ISO XML of the source record, vector tiles and a style, a README and an AGENTS.md (for people and for AI agents).
- `portolan check public/stac` validates the tree against the Portolan profile.

## 6. Cloud Optimized GeoTIFF: read only what you look at

```sh
U=/vsicurl/http://localhost:8000/stac/dynalit/orthophoto_zuydcoote_dunkerque_est_mars_2025/orthophoto_zuydcoote_dunkerque_est_mars_2025.tif
gdalinfo $U | grep -E 'Size is|LAYOUT|Overviews'
CPL_DEBUG=ON gdal_translate -q -outsize 512 0 $U /tmp/preview.tif 2>&1 | grep -c 'Downloading'
CPL_DEBUG=ON gdal_translate -q -srcwin 9000 6000 1024 1024 $U /tmp/window.tif 2>&1 | grep -c 'Downloading'
```

The orthophoto is 19,155 × 12,184 pixels at 5 cm, 296 MB, with 6 overview levels. A 512-pixel preview reads **0.26 MB in 2 requests**; a full-resolution 1024 × 1024 window **4.8 MB in 4 requests**. That is what makes a static file usable from a map without a tile server.

## 7. QGIS: the same files on the desktop

### 7a. STAC connection

Browser panel › STAC › New connection, URL `http://localhost:8000/stac/catalog.json`. Expand a group, then a collection:
- `data`: the GeoParquet, opened in place over HTTP (needs a GDAL with the Parquet driver, see below).
- `visual`: the vector tiles; works with any GDAL.
- for a raster collection, `data` is the COG.

Layers are named after the dataset. Zoom in on SNO MEMO with both `data` and `visual`: points overlap within about a metre.

The Parquet driver: Ubuntu's GDAL is built without it. Build it once as a plugin for the installed GDAL (3.12.2 here; the version must match exactly):

```sh
sudo apt install cmake libgdal-dev libarrow-dev libparquet-dev libarrow-dataset-dev
curl -LO https://download.osgeo.org/gdal/3.12.2/gdal-3.12.2.tar.gz && tar xf gdal-3.12.2.tar.gz
cmake -S gdal-3.12.2/ogr/ogrsf_frmts/parquet -B build-parquet -DCMAKE_BUILD_TYPE=Release
cmake --build build-parquet -j && sudo cp build-parquet/ogr_Parquet.so /usr/lib/x86_64-linux-gnu/gdalplugins/
```

Rebuild it after an upgrade of GDAL or Arrow.

### 7b. Raster by URL

Layer › Add Layer › Add Raster Layer › Protocol HTTP(S), with the COG URL from step 6 (without `/vsicurl/`). Pan and zoom: QGIS reads the overviews and tiles it needs.

### 7c. The whole lake as layers (DuckDB through GDAL's ADBC driver)

1. Put `libduckdb.so` 2.0.1 where GDAL finds it:
   ```sh
   curl -L https://github.com/duckdb/duckdb/releases/download/v2.0.1/duckdb-shared-libs-linux-amd64.tar.gz | tar xz libduckdb.so
   sudo cp libduckdb.so /usr/local/lib/ && sudo ldconfig
   ```
2. Download http://localhost:8000/_lake/chartroom.duckdb (an empty DuckDB file, in the old format GDAL 3.12 recognises).
3. Layer › Add Layer › Add Vector Layer, choose that file, and set the open option `PRELUDE_STATEMENTS` to the text of http://localhost:8000/_lake/qgis-prelude.txt (also on the home page).
4. Pick layers: the 24 tables of the lake are listed (the six vector collections, `meta.*`, `vocab.*`, `idx.value_index`). Rasters are not lake tables: use 7a or 7b for them. Set EPSG:4326 on the geometry layers: the lake keeps no coordinate system.

Talking point: GDAL's `SQL` open option turns any query into a layer, for example a cross-dataset join, without exporting anything.

## 8. Series, several tables, software

| Open | Show |
|---|---|
| Search › Format › raster series, then the result | The LIDAR series: 4 dates, each a STAC item with its own COG; the original 467 MB text grids are linked where Sextant serves them, not copied |
| Browser › DYNALIT… › MNT Lidar…, then an item (e.g. 2009-02-12) | The bay drawn from the COG: channels, the Mont as a bright spot. Each date is stored as whole centimetres (34-40 MB instead of 467 MB), exactly the source's values |
| Search `Pagle`, open it | Related: the two annotation datasets, linked because both cite the same method report (DOI) |
| Open "…from IBTS 2014 cruise" | Six tables, each its own collection with a SQL link; filters show ship Thalassa (from the cruise DOI) and the sea areas crossed by the navigation tracks |

Pick dates of the series with DuckDB, without opening any item:

```sql
SELECT id, datetime::DATE AS date, assets.data.href AS cog
FROM 'http://localhost:8000/stac/dynalit/mnt_lidar_de_la_petite_baie_du_mont_saint/items.parquet'
WHERE datetime >= '2015-01-01' ORDER BY datetime;
```

And query one table of the annotation dataset like any other (positions per dive, with the sea area):

```sql
SELECT split_part(n.source_file, '/', 1) AS dive, count(*) AS positions, any_value(c.pref_label->>'$.en') AS sea_area
FROM cat.seanoe.benthic_video_human_ibts_2014_nav n
JOIN cat.vocab.concept_geometries g ON ST_Intersects(n.geometry, g.geometry)
JOIN cat.vocab.concepts c ON c.uri = g.uri AND c.scheme_id = 'iho-sea-areas'
GROUP BY ALL ORDER BY dive LIMIT 5;
```

### Point cloud: the Orne estuary LIDAR survey

| Open | Show |
|---|---|
| Search › Format › point cloud | One record with two collections: the 1 m elevation model (COG) and the survey's 137 million points (COPC), merged from the 10 LAZ flight lines of a 698 MB zip |
| Its resource page › View the point cloud (copc.io) | The points in 3D in a web viewer, streamed from this server by range request (Chrome allows the https viewer to read `http://localhost`) |
| Browser › DYNALIT › …– point cloud | The asset's attributes (classification, intensity, GPS time…) and the "Open in copc.io" action |
| QGIS › Layer › Add Layer › Add Point Cloud Layer › Protocol HTTP(S), the COPC URL | The points styled by height; View › 3D Map View shows the dunes and the estuary in relief. QGIS 4's STAC panel also lists the `data` asset |

Read one area without downloading the file (PDAL from `scripts/tools.sh`, about 20 range requests and 2.6 MB):

```sh
var/tools/pdal/bin/pdal translate \
  http://localhost:8000/stac/dynalit/mesure_topographique_par_lidar_aeroporte_points/mesure_topographique_par_lidar_aeroporte_points.copc.laz \
  area.laz --readers.copc.bounds="([463500,463600],[6914000,6914100])"
```

Talking point: COPC is not smaller than LAZ (892 MB against 698 MB: LAS 1.4 point format, spatial chunks), but it is the only copy kept: the zip stays where Sextant serves it, linked with its size and checksum.

Talking point: `chartroom.toml` decides which originals are copied: a GeoTIFF or a text grid converts without loss, so only its link, size and checksum are kept (the published tree is 0.7 GB instead of 3 GB).

## 9. Behind the scenes (for a technical audience)

- **One copy of the data.** Each lake table's files sit in their STAC collection folder; the STAC `data` asset points at the lake's own Parquet file. Vector tiles are a display copy.
- **Frozen releases.** `chartroom release` freezes the DuckLake catalog into `public/_lake/releases/<timestamp>.ducklake` and `current.ducklake`; older releases stay readable. The release deletes only lake files that no catalog references.
- **Sextant specifics handled on import:** GeoPackage preferred over GML on WFS, paging that doesn't stop at 5,000 features, text encoded two or three times repaired, latitude/longitude order fixed, overviews kept as links with a checksum.
- **Two outputs, one source:** STAC (Portolan) for the data, OGC API Records for every resource type, including metadata-only records.

## Known limitations (say them before someone asks)

- Point clouds are outside the Portolan spec for now (PORTO-FMT-039): published with the STAC pointcloud extension, and `portolan check` accepts them, but Portolan tools may not handle them yet. The Portolan browser shows the footprint, not the points (copc.io does). Importing LAZ needs PDAL and untwine (`scripts/tools.sh`, 1.1 GB under `var/tools`).
- The Orne record gives 2015-10-09 as its temporal extent while the survey is dated 15/10/2012 in its title: the catalogue shows what the record says.
- The LIDAR series has 4 of its 24 dates (`--select`); the Portolan browser draws one item at a time, with no time slider.
- Navigation points come from the first latitude/longitude pair (here the ship's position, not the sledge's).
- No coordinate system in lake tables (lon/lat by convention); QGIS asks for it on ADBC layers.
- The Portolan browser maps at most 10,000 features from GeoParquet; larger collections use their PMTiles.
- Spatial tags come from the data for lake tables, but from the bounding box for rasters and metadata-only records. The 1 km coastal tolerance applies only to a dataset that touches no area of a vocabulary at all; a coastal vector feature just outside the polygons, in a dataset that touches other areas, is not tagged.
- Originals are kept beside the converted data: for rasters that doubles the storage (the orthophoto's original GeoTIFF is 334 MB next to the 296 MB COG).
- The QGIS search path in `qgis-prelude.txt` lists today's groups; it is regenerated at each release, so a new group means pasting the new text.
- Nothing is deployed: everything runs on `localhost`. A deployment is a copy of `public/` to object storage behind a CDN.
