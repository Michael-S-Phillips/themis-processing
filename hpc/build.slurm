#!/bin/bash
#SBATCH --job-name=thm_dv --partition=standard --account=sbyrne --qos=part_qos_standard
#SBATCH --ntasks=1 --cpus-per-task=2 --mem=8G --time=01:00:00
#SBATCH --output=/groups/sbyrne/phillipsm/themis/logs/build_%j.out
R=/groups/sbyrne/phillipsm/themis; bash $R/src/build_davinci_isis3_linux.sh || exit 1
P=$R/envs/isis; export ISISROOT=$P ISISDATA=/xdisk/sbyrne/phillipsm/themis/isisdata PROJ_DATA=$P/share/proj PATH=$P/bin:$PATH
source $R/davinci/etc/davinci.env; davinci -v; echo 'insmod("isis3"); lsmod("isis3")' | davinci -q
