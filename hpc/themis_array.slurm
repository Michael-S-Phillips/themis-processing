#!/bin/bash
# One THEMIS scene per task: sbatch --array=1-N%10 --export=ALL,LIST=<file of scene ids>,OUT=<output root> themis_array.slurm
#SBATCH --job-name=themis --partition=standard --account=sbyrne --qos=part_qos_standard
#SBATCH --ntasks=1 --cpus-per-task=2 --mem=10G --time=3-00:00:00
#SBATCH --output=/groups/sbyrne/phillipsm/themis/logs/themis_%A_%a.out
R=/groups/sbyrne/phillipsm/themis; export CONDA_SH=$R/conda_shim.sh TMPDIR=/tmp/themis_${SLURM_JOB_ID}; mkdir -p $TMPDIR; trap 'rm -rf "$TMPDIR"' EXIT
S=$(sed -n "${SLURM_ARRAY_TASK_ID}p" "$LIST"); echo "$S on $(hostname) $(date)"; source $CONDA_SH
sleep $(( (SLURM_ARRAY_TASK_ID % 10) * 15 ))     # spread the first requests to ASU
python $R/Mars_GIS/massif-themis-analysis/scripts/run_pipeline_batch.py --scenes $S --ingest runbook --max-parallel 1 --work-dir $OUT
python - "$OUT/$S/$S.manifest.json" <<PY
import json,sys
m=json.load(open(sys.argv[1])); print(m["scene"],m["pipeline_version"],m["status"],m.get("error") or ""); sys.exit(0 if m["status"]=="ok" else 3)
PY
rc=$?; echo "$S end $(date)"; exit $rc
