# Sourced by run_pipeline_batch.py in place of conda.sh (CONDA_SH). Sets up the HPC ISIS environment; `conda activate` does nothing.
conda() { :; }
export THEMIS_ROOT=/groups/sbyrne/phillipsm/themis
export CONDA_PREFIX=$THEMIS_ROOT/envs/isis ISISROOT=$THEMIS_ROOT/envs/isis ISISDATA=/xdisk/sbyrne/phillipsm/themis/isisdata
export GDAL_DATA=$CONDA_PREFIX/share/gdal PROJ_DATA=$CONDA_PREFIX/share/proj PATH=$CONDA_PREFIX/bin:$PATH
export THEMIS_DAVINCI_ENV=$THEMIS_ROOT/davinci/etc/davinci.env THEMIS_DAVINCI_RUNBOOK_ENV=$THEMIS_ROOT/davinci/etc/davinci.env
export HDF5_USE_FILE_LOCKING=FALSE PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 CPL_ZIP_ENCODING=UTF-8
