#!/bin/bash
# After patch_v2final.sh: rerun the results/ (no-floor directory) experiments that contain FOA with the final v2.
cd "$(dirname "$0")"
until grep -q PATCHDONE results_floor_patch_v2final.log; do sleep 30; done
mkdir -p results_v1_nofloor
for f in E12 E11f E18 E17; do for x in results/$f.pkl results/$f.txt results/$f.json; do [ -f "$x" ] && [ ! -f "results_v1_nofloor/$(basename $x)" ] && cp "$x" results_v1_nofloor/; done; done
python3 floor_eval.py
python3 cesnet_floor.py
python3 unsw_run.py
python3 gateway_bench.py
echo FOLLOWDONE
