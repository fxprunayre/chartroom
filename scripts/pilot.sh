#!/usr/bin/env bash
# Rebuild the pilot catalogue from scratch (PLAN.md Q8). Downloads are cached in var/cache and
# var/inbox (kept between rebuilds: the LIDAR series alone is 1.9 GB of downloads).
set -euo pipefail
cd "$(dirname "$0")/.."
C="uv run chartroom"

# Tailwind CLI, GDAL, PDAL, untwine and tippecanoe under var/tools (no sudo; skipped once installed):
# the rasters, point clouds and tiles below need them on a machine that has none of its own
scripts/tools.sh >/dev/null

rm -rf var/authoring.ducklake* public

$C init
$C vocab fleet

# IHO Sea Areas (Marine Regions WFS, ~108 MB zip, cached)
if [ ! -f var/cache/iho/iho.shp ]; then
  mkdir -p var/cache/iho
  curl -s -m 900 -o var/cache/iho.zip \
    'https://geo.vliz.be/geoserver/MarineRegions/wfs?service=WFS&version=1.0.0&request=GetFeature&typeName=MarineRegions:iho&outputFormat=SHAPE-ZIP'
  unzip -o -q var/cache/iho.zip -d var/cache/iho
fi
$C vocab iho

# Sextant records with data: Sandre water bodies (GPKG download), DCSMM subregions (WFS, GML)
$C import geonetwork --with-data --uuid \
  7a3678aa-9353-4701-be48-70b04d0638f4 \
  fed29b44-a074-4025-a23c-dfa59942f458

# The DCSMM dataset also serves as a reference vocabulary
$C vocab table --table airesmarines.dcsmm_sous_regions_marines_france --scheme msfd-subregions \
  --id-col id_srm --labels srm_fr:fr,srm_en:en --title "MSFD marine subregions (French parts)" \
  --resource fed29b44-a074-4025-a23c-dfa59942f458

# Metadata only: records citing French fleet cruise DOIs, the IHO Sea Areas record, the water bodies series
$C import geonetwork --uuid \
  a7e9badb-9c07-4575-a86b-0467af5080e3 seanoe:91234 seanoe:89445 \
  dbeb6269-44d4-41fe-8878-213b82d84839 37165e11-a078-44b1-a1f5-3135aa4ce982 \
  b7c57ad4-16a8-4718-b3d6-3bee15837ccc seanoe:97285 \
  c3284d6c-d156-4d5f-ad78-e07c8b362a21 653b6d1c-9ee1-4a83-83ae-ecf02c4ffd09

# Well-known Sextant records, each a different case:
# - Surval "Données par paramètre": monitoring sites, 3 WFS layers (point, line, polygon) stacked.
#   The full measurements (24.6 GB CSV, 606 MB zip, daily) are not imported in the pilot.
$C import geonetwork --with-data --uuid cf5048f6-5bbf-4e44-ba74-e6f429af51ea
# - Worldwide seaports 2021: 13,709 ports (WFS, more than one page), text encoded up to three times;
#   a reference list, so also a vocabulary (real UN/LOCODEs only, not the FRxxx placeholders)
$C import geonetwork --with-data --uuid 59ab5f6f-79ea-425d-830e-be5ecdb7bdbe
$C vocab table --table sih.worldwide_list_of_seaports_version_2021 --scheme ports --id-col LOCODE \
  --labels Name:und --title "Seaports (UN/LOCODE)" --resource 59ab5f6f-79ea-425d-830e-be5ecdb7bdbe \
  --where "regexp_full_match(LOCODE, '[A-Z]{2}[A-Z0-9]{3}')"
# - EUNIS physical habitats 1:1M: one dataset published as two layers (Atlantic, Mediterranean)
$C import geonetwork --with-data --uuid ff8d8cd6-c753-4581-99a3-af23fe4c996b \
  --layer IFR_AAMP_HAB_EUNIS_1M_ATL_P,IFR_AAMP_HAB_EUNIS_1M_MED_P
# - SNO MEMO (seals of the Southern Ocean): profile positions from the WFS (59,161). The 36 zips of
#   Argo-style NetCDF profiles wait for a NetCDF reader (M7).
$C import geonetwork --with-data --uuid 8c8c52b3-4b00-4d11-9dad-37edf6395d82
# - SISMER oceanographic cruises: 8,579 cruises 1913-2026 on 148 vessels (5,378 tracks, 3,201 boxes),
#   two WFS layers stacked; vessel, ports and dates per cruise. Global lines: tiled up to zoom 7 (tile budget)
$C import geonetwork --with-data --uuid b94e2c10-b7e7-11de-a555-000086f6a603 \
  --layer CAMPAGNE_LIGNE,CAMPAGNE_POLYGONE
# Source map styles (SLD from the WMS, converted to MapLibre): the Iroise benthic map (22 rules on bare EUNIS
# codes, legend named from the EUNIS_EN column) and the Water Framework Directive ecological status in
# Loire-Bretagne (5 classes; the record lists 2010-2013, the WFS only serves 2010; text in code page 850)
$C import geonetwork --with-data --uuid edf0cffe-7afe-4cfb-bca6-fc51a5633245
$C import geonetwork --with-data --uuid 8e453b70-de76-4202-be4d-5e4dacc0b497 \
  --layer ATLAS_DCE_LOIRE_BRETAGNE_ME_ETAT_ECOLOGIQUE_2010_P,ATLAS_DCE_LOIRE_BRETAGNE_ME_ETAT_ECOLOGIQUE_2011_P,ATLAS_DCE_LOIRE_BRETAGNE_ME_ETAT_ECOLOGIQUE_2012_P,ATLAS_DCE_LOIRE_BRETAGNE_ME_ETAT_ECOLOGIQUE_2013_P

# Rasters (DYNALIT coastal surveys): GeoTIFF downloads converted to Cloud Optimized GeoTIFF beside the lake
# - surface model of Ngouja beach, Mayotte (float32, 1 m, EPSG:4471; 1 MB)
$C import geonetwork --with-data --uuid 70af3f21-d9c1-4d2e-a967-efefd6ee16ee
# - orthophoto of Zuydcoote, Dunkirk (RGBA, 5 cm, Lambert-93; 350 MB download, about 40 s)
$C import geonetwork --with-data --uuid 9edf6699-e6b4-49a2-b651-c4be79acc14d
# - LIDAR elevation models of the Mont-Saint-Michel bay, 2009 to today: a series of 24 ASCII grids
#   (467 MB each, no CRS: the record's EPSG:2154 is assigned). Four dates, one STAC item each, stored
#   as integer centimetres with a scale (exact, about 36 MB each). Originals referenced, not copied.
$C import geonetwork --with-data --uuid 8d6d9239-ad6b-498a-bf19-9909aa3a6a4a \
  --select '_(20090212|20161003|20211008|20260318)_1m\.asc'
# - LIDAR survey of the Orne estuary, 15/10/2012: the 1 m elevation model (GeoTIFF → COG) and the
#   10 LAZ flight lines (698 MB zip, no CRS: EPSG:2154 from the record) merged into one COPC
#   (137 million points). Needs PDAL and untwine (installed above by scripts/tools.sh).
$C import geonetwork --with-data --uuid 12fe8fbd-124c-4c77-9821-69ffbd37cc8b \
  --select '(_1m\.tif|LiDAR_Orne_20121015\.zip)\b'

# A software and the datasets made with it, linked through the method report they both cite (DOI)
# - Pagle, a benthic video toolbox (software: OGC API Records only, no data)
$C import geonetwork --uuid fba9cf8c-0b8b-4d47-b7e7-947ce1af0389
# - benthic video annotations of the DCE 2015 and IBTS 2014 cruises: a zip of CSV and text files per dive,
#   plus a spreadsheet; one lake table per kind of file, the navigation tracks as points
$C import geonetwork --with-data --select '\.(zip|xlsx)\b' --uuid seanoe:119166 seanoe:119186

$C release
