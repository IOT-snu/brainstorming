# Experiment index

Every result in the report, where it comes from and where its data and figure live. Seeds 0 and 1 were used for
every design choice; every reported number uses held-out seeds 2 to 11, with paired attacker-free controls.
Final results: `experiments/foa/results_floor/` (CSV, with TXT summaries), final figures:
`experiments/foa/figures_floor/`. Raw pickles are not committed; regenerate them with `experiments.py`.

## Simulation (N-BaIoT fleet, nine devices unless stated)

| Id | What it tests | Data (`results_floor/`) | Figure | Report |
|---|---|---|---|---|
| E1 | Liveness: false alarms after honest drift (shared moderate/strong, device-only, both) | `E1.csv` | `fig_liveness` | V-A |
| E2 | Poisoning with no drift (boundary, core, mimicry at shares 0.1 to 0.4) | `E2.csv` | `fig_compare` | V-B |
| E3 | Poisoning hidden in strong drift (the headline) | `E3.csv`, `E3_ciota.txt` | `fig_headline`, `fig_frog` | V-B |
| E4 | One-model botnet against same-model consensus (12 devices) | `E4.csv` | `fig_monoculture` | V-C |
| E5 | Freeze attack: decoys trip a stop-learning gate | `E5.csv` | `fig_freeze` | V-F |
| E6 | Compromised peers, spoofed devices, frame loss | `E6.csv` | `fig_gossip` | V-G |
| E6b | Compromised peers together with a traffic poisoner | `E6b.csv` | `fig_gossip` | V-G |
| E7 | Budget sweep: safety against liveness | `E7.csv` | `fig_frontier`, `fig_theory` | V-A |
| E8 | Ablations and adaptive attackers | `E8.csv` | | V-B |
| E9 | A new device joins while its first window is poisoned | `E9.csv` | | V-B |
| E10 | Four-device fleet (the hardware testbed's size) | `E10.csv` | | V-J |
| E11 | Real drift: CESNET, twelve addresses of one institution | `E11.csv` | `fig_cesnet` | V-H |
| E11m | Real drift: CESNET, nine more institutions (108 addresses) | `E11m.csv`, `E11m.txt` | `fig_cesnet_multi` | V-H |
| E11f | CESNET with and without the coverage floor | `../results/E11f.txt` | | V-H |
| E12 | The coverage floor on N-BaIoT | `../results/E12.txt` | | V-A |
| E13 | Cross-vendor botnet: the victim and k of its peers infected | `E13.csv` | `fig_crossvendor` | V-C |
| E14 | A second detector: Isolation Forest | `E14.csv` | | V-E |
| E15 | A third detector: Kitsune autoencoder ensemble | `E15.csv` | | V-E |
| E16 | The infected device poisons itself (share 0.5 to 0.9) | `E16.csv`, `E16.txt` | | V-D |
| E17 | Cost on a gateway: 10 to 1,000 devices | `../results/E17.json` | | V-K |
| E18 | UNSW smart-home gateway, real ARP spoofing | `../results/E18.txt` | | V-I |
| E19 | Attack start against device age | `E19.csv` | `fig_age` | V-B |
| new baselines | MedBN, Adaptive-NAD, Mateen, BALANCE, rows `medbn`, `anad`, `mateen_*`, `balance` inside E1, E2, E3, E6b, E10, E13, E16 | same files | `fig_compare` | V-D |

Rule names in the CSVs: `foa` is the final FOA v2; `foa_v1` (budgets grow with age) and `foa_lam1` (v2 as first
frozen) are kept as ablations in `results_floor_v1/` and `results_floor_v2lam1/`; `auto` is the RTTAD-style update,
`or` the DriftXpert-style gate, `frozen` the WARDEN-style reserve, `kl` the alarm-rate switch-off.

## Hardware

| Run | Where | What |
|---|---|---|
| ESP8266 boards, v1 firmware: idle, no Wi-Fi, energy, attacks, three-night comparisons | `experiments/hardware/` (`IDLE4`, `nowifi`, `energy1`, `attacks`), `board_logs_v1/` (gzip) | cost, power and attack tests on three boards |
| ESP32 gateway with three boards (first gateway runs) | `experiments/hardware/gw_logs/exp1_run*`, `exp3_run*`, `exp2_pilot_retry1`, `normal_telemetry_20261214_01` | detection, freeze and poisoning pilots that exposed the faults fixed in v2 |
| ESP32 gateway with five boards, final firmware | `experiments/hardware/gw_logs/` (added as runs complete) | the five experiments of the hardware guide, three blocks each |

Run folders follow `<kind>_b<block>`; every log line is timestamped, and `gw_replay` reproduces any run offline.
How to run: `docs/FOA_Hardware_Guide_v2.pdf`.
