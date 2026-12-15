#!/bin/bash
# Held-out patch for final FOA v2: B0 0.3, Lambda 10, common channel never widens the spread (the report).
cd "$(dirname "$0")"
until grep -q ALLDONE results_floor/run_all_v2.log; do sleep 30; done
rm -rf results_floor_v2lam1 && cp -R results_floor results_floor_v2lam1
FOA_FLOOR=1 python3 add_lam1.py E1 E2 E3 E4 E5 E6 E6b E7 E8 E9 E10 E13 E14 E15 E16 E19
FOA_FLOOR=1 FOA_ONLY=foa,foa_B0.00125,foa_B0.0025,foa_B0.005,foa_B0.01,foa_B0.02,foa_B0.04,foa_all,foa_cwmed,foa_discard,foa_div2,foa_div3,foa_div5,foa_full,foa_joint,foa_mean,foa_meanlam,foa_nocb,foa_nohmac,foa_nolam,foa_nopeers,foa_nosig,foa_rand3,foa_same,foa_widespread python3 experiments.py E1 E2 E3 E4 E5 E6 E6b E7 E8 E9 E10 E13 E14 E15 E16 E19 --jobs 9
FOA_FLOOR=1 python3 merge_patch.py E1 E2 E3 E4 E5 E6 E6b E7 E8 E9 E10 E13 E14 E15 E16 E19
FOA_FLOOR=1 python3 experiments.py E11 --jobs 9
FOA_RESDIR=results_floor python3 analysis_e16.py > /dev/null 2>&1
FOA_FLOOR=1 python3 cesnet_multi.py --seeds 5 --jobs 9 > results_floor/E11m_v2final.log 2>&1
echo PATCHDONE
