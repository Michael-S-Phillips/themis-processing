#!/bin/bash
# Scenes whose radiance cubes are kept: sbatch --array=1-N --export=ALL,LISTCSV=<csv with order,scene,priority_group=validation,polygons,min_lat,max_lat>,OUT=<output root> themis_keep.slurm
#SBATCH --job-name=themis_keep --partition=standard --account=sbyrne --qos=part_qos_standard
#SBATCH --ntasks=1 --cpus-per-task=2 --mem=10G --time=3-00:00:00
#SBATCH --output=/groups/sbyrne/phillipsm/themis/logs/themis_%A_%a.out
R=/groups/sbyrne/phillipsm/themis; export CONDA_SH=$R/conda_shim.sh TMPDIR=/tmp/themis_${SLURM_JOB_ID}; mkdir -p $TMPDIR; trap 'rm -rf "$TMPDIR"' EXIT
S=$(awk -F, -v n=$((SLURM_ARRAY_TASK_ID+1)) 'NR==n{print $2}' "$LISTCSV"); echo "$S on $(hostname) $(date)"; source $CONDA_SH
python $R/Mars_GIS/massif-themis-analysis/scripts/run_pipeline_batch.py --list "$LISTCSV" --scenes $S --ingest runbook --max-parallel 1 --work-dir $OUT
python - "$OUT/$S/$S.manifest.json" <<PY
import json,sys
m=json.load(open(sys.argv[1])); print(m["scene"],m["pipeline_version"],m["status"],m.get("error") or ""); sys.exit(0 if m["status"]=="ok" else 3)
PY
rc=$?; echo "$S end $(date)"; exit $rc
