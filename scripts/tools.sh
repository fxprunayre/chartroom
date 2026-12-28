#!/usr/bin/env bash
# Tools in var/tools, no sudo, nothing changed on the system:
# - the Tailwind CSS standalone CLI (site styles, compiled at release; about 110 MB)
# - from conda-forge in var/tools/pdal (about 1.3 GB): GDAL (rasters to COG), PDAL and untwine (LAS/LAZ to COPC),
#   tippecanoe (PMTiles). The chartroom command finds them there, after any installed on the system.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p var/tools
if [ ! -x var/tools/tailwindcss ]; then
  curl -Ls -o var/tools/tailwindcss https://github.com/tailwindlabs/tailwindcss/releases/download/v4.3.5/tailwindcss-linux-x64
  chmod +x var/tools/tailwindcss
fi
if [ ! -x var/tools/micromamba ]; then
  curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj -C var/tools --strip-components=1 bin/micromamba
fi
PKGS="pdal untwine gdal tippecanoe"
if [ ! -d var/tools/pdal/conda-meta ]; then
  MAMBA_ROOT_PREFIX="$PWD/var/tools/mamba" var/tools/micromamba create -y -q -p "$PWD/var/tools/pdal" -c conda-forge $PKGS
elif [ ! -x var/tools/pdal/bin/gdal_calc ] || [ ! -x var/tools/pdal/bin/tippecanoe ]; then
  MAMBA_ROOT_PREFIX="$PWD/var/tools/mamba" var/tools/micromamba install -y -q -p "$PWD/var/tools/pdal" -c conda-forge $PKGS
fi
var/tools/pdal/bin/pdal --version | sed -n 2p
var/tools/pdal/bin/gdalinfo --version
var/tools/pdal/bin/tippecanoe --version 2>&1 | head -1
