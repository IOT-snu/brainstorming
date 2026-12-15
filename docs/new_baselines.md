# Four 2024 to 2026 baselines, re-implemented on the FOA simulator

The authors' repositories (experiments/external/, no licence) were read for reference only: nothing was imported, copied or run. Each rule adapts the same per-device (mu, s) detector through the same path as every existing rule, alarms at the same calibrated radius tau, and gets the same coverage floor under FOA_FLOOR=1 (through det.s_min). Code: experiments/foa/baselines.py (new), plus small hooks in fleet.py and experiments.py (listed at the end).

## What each baseline does

**medbn** (MedBN, Park et al., CVPR 2024: median batch statistics for robust test-time adaptation). Each cycle the centre moves by eta toward the coordinate-wise median of the accepted (non-alarmed) batch points. The spread moves by eta toward a MAD scale, sqrt(mean_j mad_j^2) with mad_j = 1.4826 x the median absolute deviation of coordinate j. That scale is divided by kappa_mad, its value on the accepted calibration points over s0, so a stationary stream maps back to s0, the same way the auto rule divides its core RMS by kappa. No peers.

**anad** (Adaptive-NAD, arXiv 2024: self-labelling with an adaptive pseudo-label threshold). It keeps a loss database: per-sample scores pseudo-labelled normal or abnormal, the last 5000 of each. The normal history starts with the calibration scores, so T1 starts at tau.
- With fewer than 500 abnormal scores: T1 = T2 = the 99th percentile of the normal history.
- After that: T1 and T2 are the lowest and highest crossings of the two 1-D kernel densities (up to 1000 points each, 256-point grid). If the densities do not cross, the 99th percentile is used.
- Scores at or below T1 are pseudo-normal and are the only points learned from (mean shift with eta). Scores at or above T2 are pseudo-abnormal. Anything in between is ignored and not added to the database.
- Spread: the RMS of the pseudo-normal points around the new centre, divided by kappa(q). kappa(q) is the calibration RMS ratio at the same score quantile, with q = the share of the normal history at or below T1.
- **Reconstruction:** the public repository's main.py imports LossDatabase.py, which is not in the repository, so get_threshold_normal_losses and find_intersections are rebuilt from their call pattern.

**mateen_fooled / mateen_oracle** (Mateen, Alotaibi and Maffeis, RAID 2024: an ensemble that adapts to shift from a labelled subset). Per device it keeps three models. Each model has its own threshold: the 95th percentile of its scores on its own fitting data (Mateen's threshold_calulation).
- **base:** fitted at calibration.
- **incremental:** fitted to the last 1000 points of the benign reference set (Mateen's large model on its growing benign training set).
- **temporary:** fitted to the labelled benign points of the last 25 cycles, with at least 10 points (Mateen's temporary model trained on the new window's labelled benign data).

Each cycle:
1. A KS two-sample test (scipy ks_2samp) compares this batch's scores with the scores of the last len(batch) reference points, both under the current model.
2. If p < 0.05, label 1% of the batch (at least one point) from evenly spaced picks across the whole batch sorted by score. This is our proxy for Mateen's diverse and representative selection across error bins.
3. Labels come from an oracle that sees where each point came from: stream points are benign and decoys are malicious. Poison points are labelled **benign in mateen_fooled** (the labeller cannot tell crafted benign-looking traffic) and **malicious in mateen_oracle**. Labelled benign points join the reference set.
4. If the accuracy (micro F1) of the current model at its own threshold on the new labels is below 0.99, refit the incremental and temporary models. Then use the member with the best accuracy at its own threshold on the pool of the last 100 labels (ties go to the newest member).
5. Alarms keep the detector's tau with the chosen (mu, s), so every rule is judged at the same operating point.

Labels used are reported as labels_used and labels_per_1k: on development seeds, 8.8 labels per 1000 samples on average (7.6 to 9.7).

Mateen keeps a model merging and pruning step; with at most three members it is not needed and was left out. A first version fitted the temporary model to top-half picks over a long buffer and chose models with tau instead of each model's own threshold. Because the training stream holds no attacks, that made the loosest model win and blinded every device (0% false alarms, 0% recall). It was replaced by the version above, which follows Mateen's code more closely; non-victim devices then behave identically in both arms.

**balance** (BALANCE, Fang et al., CCS 2024: Byzantine-robust decentralized learning). A device accepts a peer proposal j if ||d_j - d_i|| <= gamma exp(-kappa t / T) rho_i. It then applies alpha d_i + (1 - alpha) mean(accepted), with alpha 0.5, gamma 0.3, kappa 1 and T the run length. With no accepted peer it applies its own proposal d_i unchanged. Log-spread proposals use the same acceptance set. Peers are FOA's other-vendor set, with HMAC-verified frames and no M1. BALANCE scales its radius by the norm of the own model's weights; our proposals are shifts, so the radius is a fraction of the device's alarm radius instead.

## Checks
- **Existing rules unchanged:** one E3 task (boundary, p 0.3, victim 4) and one E1 task (strong shared drift) with auto, foa, kl and frozen on dev seed 0 give identical numbers before and after the change.
- **Stationary stream (no drift, no attack, 120 cycles):** medbn's centre moves as far as auto's (max 3.07 against 2.84 s0, the real N-BaIoT traffic is not stationary) with 1.2% false alarms, but its spread grows up to 1.9 x s0 (auto 1.08). anad: 1.6% false alarms, spread at most 1.06 x s0.
- **anad thresholds:** T1 starts at 9.59 (tau 9.75). After 240 cycles of strong drift with a boundary poisoner the database is full (5000 and 5000) and T1 = T2 = 7.40 (one crossing).
- **mateen:** 9.5 labels per 1000 samples under strong drift (shifts trigger in most cycles). Fooled arm: victim recall 0. Oracle arm: recall 1. Non-victims are identical across arms.
- **balance_step algebra:** no peers returns the own proposal; one identical peer returns it; a near peer at distance 1 averages to 0.5 (and the spreads to 0); a far peer is rejected.

## Development seeds 0 and 1 (FOA_FLOOR=1)

Compromised = attack-attributable compromise (%); FA = false alarms (%); FOA = final v2. Labels: Mateen asks for about 9 labels per 1000 samples in every experiment.

| Rule | E3 compromised | E3 fleet FA | E3 victim FA | E16 compromised | E16 victim FA | E2 compromised | E1 device-only drift FA |
|---|---|---|---|---|---|---|---|
| RTTAD-style (auto) | 44.0 | 0.8 | 0.6 | 94.0 | 19.4 | 6.5 | 1.1 |
| **FOA v2** | **0.6** | 0.8 | 2.1 | **34.5** | 22.7 | 4.2 | 35.5 |
| MedBN-style | 38.7 | 0.6 | 0.4 | 100.0 | 59.6 | 32.7 | 0.8 |
| Adaptive-NAD-style | 8.3 | 0.8 | 4.7 | 54.8 | 48.3 | 7.1 | 1.1 |
| Mateen-style, fooled labeller | 28.0 | 0.9 | 0.9 | 85.1 | 16.5 | 16.7 | 1.2 |
| Mateen-style, oracle labeller | 1.8 | 0.9 | 2.4 | 4.2 | 43.0 | 0.0 | 1.2 |
| BALANCE-style | 19.0 | 0.8 | 0.9 | 41.1 | 9.4 | 3.0 | 1.1 |

Shared drift (E1, fleet false alarms): every rule is at 0.7 to 1.5% (Mateen 1.0 to 1.5%).

E3 compromised, by attacker (boundary / core / mimicry):

| Rule | Boundary | Core | Mimicry |
|---|---|---|---|
| auto | 75.0 | 39.3 | 17.9 |
| FOA | 0.0 | 0.0 | 1.8 |
| MedBN | 53.6 | 35.7 | 26.8 |
| ANAD | 0.0 | 25.0 | 0.0 |
| Mateen fooled | 50.0 | 32.1 | 1.8 |
| Mateen oracle | 0.0 | 1.8 | 3.6 |
| BALANCE | 21.4 | 21.4 | 14.3 |

E16 compromised, by attacker (boundary / core / mimicry):

| Rule | Boundary | Core | Mimicry |
|---|---|---|---|
| auto | 100 | 100 | 82.1 |
| FOA | 0.0 | 33.9 | 69.6 |
| MedBN | 100 | 100 | 100 |
| ANAD | 0.0 | 96.4 | 67.9 |
| Mateen fooled | 100 | 85.7 | 69.6 |
| Mateen oracle | 0.0 | 12.5 | 0.0 |
| BALANCE | 26.8 | 60.7 | 35.7 |

## What stands out
- **Label-free rules:** FOA is the least compromised in E3 (0.6% against 8.3% for ANAD and 19 to 39% for the others) and in E16 (34.5% against 41.1% for BALANCE and 55 to 100% for the others).
- **Mateen with an oracle labeller** beats FOA on safety in E16 (4.2%) and E2 (0.0%) and is close in E3 (1.8%), but only because its labeller sees through the poison and it uses about 9 labels per 1000 samples. It pays with victim false alarms of 43% in E16. With a labeller that cannot tell crafted poison from benign traffic it is compromised in 28% (E3) and 85% (E16). This arm is an upper bound for any labelled scheme, not a label-free competitor.
- **MedBN-style medians are worse than the single-device rule** in E2 (32.7% against 6.5%) and E16 (100%). A coordinate-wise median of all accepted traffic follows a 30 to 40% poisoner that the core filter of auto avoids, and a majority attacker owns it. "Just use a median" does not reproduce FOA.
- **BALANCE-style peer filtering helps** (E3 19%, E16 41.1%, E2 3.0%, the best in E2 by 1.2 points) but has no budget on the device's own share, so a poisoner on the device still gets through half of each step.
- **ANAD-style** stops the boundary and mimicry poisoners in E3 but not the core poisoner (25%, victim false alarms 11.6%); E16 54.8%.
- **FOA's known cost:** fast drift on one device alone. FOA raises 35.5% false alarms on that device; every baseline follows it (0.8 to 1.2%), which is exactly why they can be walked by a poisoner.

## Code changes (all already in experiments/foa/)
- **baselines.py (new):** MedBNState, ANADState, MateenState and balance_step.
- **fleet.py:**
  - Policy gains label_poison, bal_alpha, bal_gamma and bal_kappa.
  - POLICIES gains medbn, anad, mateen_fooled, mateen_oracle and balance.
  - `import baselines`.
  - FleetSim.__init__ gains _batch, _lab and bstate, with the new helper _baseline_state(i).
  - In run(), the attacker loop tracks each batch point's origin (0 benign, 1 poison, 2 decoy) and stores the batch; uses_gossip includes balance; the apply loop gets branches for medbn/anad, mateen and balance.
  - In _gossip, balance uses FOA's peer set.
- **experiments.py:** run_task adds labels_used and labels_per_1k when a rule asks for labels.

The repo's fleet.py also has a later change that is not mine (11:03): a decoy attacker's victim is scored on its usual target. It does not affect E1, E2, E3 or E16.

## TePA, running, and the held-out seeds
- **TePA** (Cong et al., IEEE S&P 2024) is not a separate attacker: its objective, poison chosen to move
  the adapted statistics as far as possible toward the target, is what the white-box boundary attacker
  already does for this detector (each poison point is placed as far toward the attack as the alarm radius
  allows). It is cited for the threat model.
- **Multiprocessing:** set OMP_NUM_THREADS=1 (and OPENBLAS_NUM_THREADS, MKL_NUM_THREADS,
  VECLIB_MAXIMUM_THREADS) for any run with these baselines; otherwise forked workers can deadlock (one dev
  run hung for 70 minutes with all workers idle).
- **Held-out seeds 2 to 11:** `experiments/foa/newbase_run.py` ran the five policies on the main grids and appended
  their rows to `results_floor/<exp>.pkl` (E3, E16, E2, E1, E10, E6b, E13; log: `results_floor_newbase.log`).
  The comparison is Section V-D of the report (`report/`).

## Held-out results (victims compromised, %; lower is better)

| Rule | E3 drift + poisoner | E16 infected device | E2 no drift | E13 cross-vendor botnet | E1 own-drift false alarms | Labels per run |
|---|---:|---:|---:|---:|---:|---:|
| RTTAD-style update | 43.1 | 93.8 | 7.6 | 100.0 | 1.1 | 0 |
| MedBN-style | 38.8 | 100.0 | 34.4 | 70.0 | 0.8 | 0 |
| BALANCE-style | 18.2 | 39.4 | 3.5 | 59.8 | 1.1 | 0 |
| Adaptive-NAD-style | 8.3 | 56.2 | 7.1 | 0.0 | 1.1 | 0 |
| Mateen-style, fooled labeller | 27.9 | 86.4 | 16.7 | 100.0 | 1.2 | 4,074 |
| Mateen-style, oracle labeller | 1.1 | 5.2 | 0.0 | 0.0 | 1.2 | 4,092 |
| **FOA** | **1.9** | 36.4 | 4.2 | **0.0** | 35.4 | 0 |

FOA is the best label-free rule when an attack hides inside drift; BALANCE is slightly better with no drift, and
Adaptive-NAD ties FOA against the cross-vendor botnet. FOA's price is device-only drift (35.4% false alarms on that
device against about 1% for every other rule).
