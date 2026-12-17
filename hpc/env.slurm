#!/bin/bash
#SBATCH --job-name=thm_env --partition=standard --account=sbyrne --qos=part_qos_standard
#SBATCH --ntasks=1 --cpus-per-task=8 --mem=32G --time=02:00:00
#SBATCH --output=/groups/sbyrne/phillipsm/themis/logs/env_%j.out
set -eo pipefail
R=/groups/sbyrne/phillipsm/themis; export MAMBA_ROOT_PREFIX=/groups/sbyrne/phillipsm/micromamba; micromamba() { /groups/sbyrne/phillipsm/micromamba/bin/micromamba "$@"; }
micromamba create -y -p $R/envs/isis -c usgs-astrogeology -c conda-forge --override-channels --channel-priority flexible \
  isis=9.0.0 python=3.12 numpy=1.26.4 pandas h5py=3.13 hdf5=1.14.3 libgdal=3.8.1 gdal=3.8.1 cfitsio=4.3.1 qt-main=5.15.8 readline scipy geopandas
micromamba create -y -p $R/envs/build -c conda-forge --override-channels gcc_linux-64=12 gxx_linux-64=12 make autoconf automake libtool pkg-config bison flex
micromamba list -p $R/envs/isis | grep -E " (isis|numpy|h5py|hdf5|gdal|libgdal|cfitsio|qt-main|python|proj|readline|libxml2|geopandas) "
echo ENV_DONE
