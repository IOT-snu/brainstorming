<div align="center">

# 🛡️ Fleet-Orthogonal Adaptation (FOA)

### Poison-resilient gateway intrusion detection for drifting IoT fleets

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](experiments/foa)
[![C](https://img.shields.io/badge/C-firmware-A8B9CC?logo=c&logoColor=white)](firmware)
[![ESP32](https://img.shields.io/badge/ESP32-gateway-E7352C?logo=espressif&logoColor=white)](firmware/esp32_gateway)
[![ESP8266](https://img.shields.io/badge/ESP8266-5%20devices-E7352C?logo=espressif&logoColor=white)](firmware/esp8266_foa)
[![Datasets](https://img.shields.io/badge/data-N--BaIoT%20%7C%20CESNET%20%7C%20UNSW-2a78d6)](#-data)
[![Tests](https://img.shields.io/badge/tests-43%20passing-1baf7a)](experiments/foa/tests)
[![C%E2%86%94Python](https://img.shields.io/badge/C%20%E2%86%94%20Python-bit%20equivalent-1baf7a)](firmware/host_test.c)
[![Report](https://img.shields.io/badge/report-PDF-eb6834)](report/G04_FOA_Report.pdf)

**Rishit Kamboj · Farhan Naik** · supervised by **Dr. Karnish Nasrin Ahmed Tapadar**
Department of Computer Science and Engineering, Shiv Nadar University

</div>

---

## ✨ In one paragraph

IoT intrusion detectors must keep learning as normal traffic drifts, and that learning is their weak point: a slow poisoner can walk a self-labelling detector until an attack looks normal, and a defence that stops learning on suspicious traffic can be frozen by an attacker who trips it and leaves. **FOA** runs on the gateway that already sees every device's traffic and turns the other devices into a second witness. Change that devices **from other vendors** also see is applied; the device-specific rest passes through a budget **tethered to a slowly moving reference**, so over any window an attacker can move a detector only a fixed distance plus a fixed rate, whatever the device's age. Devices run nothing new.

## 📊 Headline results (held-out seeds, same coverage floor for every rule)

| Setting | **FOA** | Best other label-free rule | Rules that adapt (RTTAD, DriftXpert, WARDEN, alarm switch-off) |
|---|:---:|:---:|:---:|
| Poisoning hidden in strong drift (N-BaIoT, 840 attacked runs per rule) | **1.9 %** compromised | 8.3 % (Adaptive NAD) | 36.1 – 43.1 % |
| Fleet false alarms in the same runs | **0.8 %** | 0.6 – 0.9 % | 0.8 – 20.8 % |
| Infected device poisons itself (50–90 % of its traffic) | **36.4 %** | 39.4 % (BALANCE) | 44.5 – 93.8 % |
| Cross-vendor botnet holding **all 8** of a victim's peers | **0 %** | — | 85 – 100 % |
| One-model botnet (12 devices) | **0 %**, 0.7–0.9 % false alarms | CIoTA-style 100 % at k ≥ 2 | 100 % |
| Freeze attack (decoys trip stop-learning gates) | **0.3 %** false alarms = attacker-free twin | — | switch-off 99.9 % |
| Real drift, CESNET, 9 institutions | **0 %** compromised, 4.3 % false alarms | static detector 4.8 % | 7.9 – 9.1 % |
| Device attacked after hundreds of quiet cycles | **1.2 %**, ≈ 60 cycles to fall | — | FOA v1: median **0 cycles** |

<details>
<summary><b>🔬 Against 2024 methods (re-implemented on the same detector, data and seeds)</b></summary>

| Rule | Drift + poisoner (E3) | Infected device (E16) | Labels needed |
|---|:---:|:---:|:---:|
| MedBN-style (CVPR 2024) | 38.8 % | 100 % | none |
| Mateen-style, labeller fooled by poison (RAID 2024) | 27.9 % | 86.4 % | ≈ 4,000 / run |
| BALANCE-style (CCS 2024) | 18.2 % | 39.4 % | none |
| Adaptive-NAD-style (2024) | 8.3 % | 56.2 % | none |
| Mateen-style, **oracle** labeller that recognises every poison point | 1.1 % | 5.2 % (41 % victim false alarms) | ≈ 4,000 / run |
| **FOA** | **1.9 %** | **36.4 %** | **none** |

FOA is the best rule that needs no labels; only Mateen with a perfect human labeller does better, at thousands of labels per run. Details: [`docs/new_baselines.md`](docs/new_baselines.md), and Section V-D of the report.
</details>

<details>
<summary><b>⚠️ Honest limitations</b></summary>

- Drift on **one device alone** costs that device about 35 % false alarms (every rule that follows it freely can be poisoned the same way; the report proves the two are indistinguishable).
- With an **Isolation Forest** detector FOA follows drift as well as a lone detector but is compromised about as often (17.1 % vs 15.2 %); with **Kitsune** it is the least compromised (13.3 % vs 28.6–40 %).
- An infected device holding most of its own traffic still wins against FOA in 36 % of runs, mostly by mimicry.
- The ESP8266 board runs used FOA v1; board runs of the final rule on the ESP32 gateway are planned.
</details>

## 🧭 How it works

```mermaid
flowchart LR
    A[Device traffic batch] --> B[Score & alarm]
    B --> C[Propose update<br/>from the clean core]
    C --> D{≥ 2 usable peers<br/>from other vendors?}
    D -- yes --> E[Robust consensus<br/>geometric median]
    E --> F[Agreement λ<br/>own core median along it]
    F --> G[Common part a = w·λ·m̄<br/>tethered common budget]
    D -- no --> H
    G --> H[Residual r = d − a<br/>tethered residual budget]
    H --> I[Apply to detector<br/>spread ≥ calibrated]
    style G fill:#dbeafe,stroke:#2a78d6
    style H fill:#fde7d6,stroke:#eb6834
    style E fill:#dbeafe,stroke:#2a78d6
```

- **Peers from other vendors** share the network but not a vendor-specific exploit, so a one-model botnet cannot be the consensus.
- **Tethered budgets**: each budgeted quantity follows a reference that moves at most a fixed rate, so headroom never piles up with age.
- **The common channel never widens the spread** (spread inflation is the cheapest way to hide an attack); stalled peers abstain.
- Stated properties: a window bound on attacker movement, a minimum time to compromise (100 cycles for a target two alarm radii away), and bounded influence of compromised peers (geometric-median breakdown).

## 🖼️ Figures

| Poisoning hidden in drift | Device age |
|:---:|:---:|
| ![headline](experiments/foa/figures_floor/fig_headline.png) | ![age](experiments/foa/figures_floor/fig_age.png) |
| **Comparison with the 2026 defences** | **Freeze attack** |
| ![compare](experiments/foa/figures_floor/fig_compare.png) | ![freeze](experiments/foa/figures_floor/fig_freeze.png) |
| **Cross-vendor botnet** | **Real drift: CESNET, 9 institutions** |
| ![crossvendor](experiments/foa/figures_floor/fig_crossvendor.png) | ![cesnet](experiments/foa/figures_floor/fig_cesnet_multi.png) |

More in [`experiments/foa/figures_floor/`](experiments/foa/figures_floor) (liveness, theory checks, gossip attacks, monoculture botnet).

## 🗂️ Repository layout

```
├── report/                      # the paper: G04_FOA_Report.tex / .pdf and its figures
├── experiments/
│   ├── foa/                     # simulator, FOA rule, baselines, experiment grids, figures
│   │   ├── foa_rule.py          #   the FOA update (Algorithm 1)
│   │   ├── fleet.py             #   fleet simulator, gossip, every rule
│   │   ├── baselines.py         #   MedBN / Adaptive-NAD / Mateen / BALANCE re-implementations
│   │   ├── experiments.py       #   E1 … E19 grids (held-out seeds 2–11)
│   │   ├── figures.py           #   every paper figure
│   │   ├── tests/               #   43 unit tests
│   │   ├── results_floor/       #   FINAL results (CSV / TXT / JSON summaries)
│   │   ├── results_floor_v1/    #   ablation: FOA v1 (budgets grow with age)
│   │   ├── results_floor_v2lam1/#   ablation: v2 as first frozen
│   │   └── figures_floor/       #   final figures (PDF + PNG)
│   ├── hardware/
│   │   ├── gw_logs/             #   ESP32-gateway runs (raw serial logs)
│   │   └── board_logs_v1/       #   ESP8266 board runs (gzip-compressed serial logs)
│   └── get_nbaiot.py            # dataset download
├── firmware/
│   ├── esp32_gateway/           # gateway: one detector per device, six rules side by side
│   ├── esp8266_foa/             # device firmware (normal and attack builds)
│   ├── laptop/                  # gw_experiment.py (one command per run), analysis, traffic
│   ├── build_guide/             # wiring and build guide
│   └── host_test.c              # C ↔ Python equivalence test on recorded vectors
├── docs/                        # hardware guide (5 boards), baselines write-up, circuit, photos
├── tools/                       # number and figure generators for the report
├── presentations/               # slide decks (+ the script that builds the final deck)
└── archive/                     # earlier explorations, earlier editions, early research notes
```

## 🚀 Reproduce

```bash
python3 -m pip install numpy scipy scikit-learn matplotlib pyserial
python3 experiments/get_nbaiot.py --fleet          # N-BaIoT (see Data)
cd experiments/foa
python3 -m pytest -q tests                          # 43 tests
OMP_NUM_THREADS=1 FOA_FLOOR=1 python3 experiments.py all --jobs 8     # held-out runs → results_floor/
OMP_NUM_THREADS=1 FOA_FLOOR=1 python3 newbase_run.py E3 E16 E2 E1     # 2024 baselines
FOA_FLOOR=1 python3 figures.py                      # figures → figures_floor/
cd ../.. && FOA_RESULTS=experiments/foa/results_floor python3 tools/make_numbers.py   # every number in the report
```

Firmware equivalence (C core against the Python rule):

```bash
python3 firmware/make_vectors.py
cc -O2 -o host_test firmware/host_test.c firmware/esp8266_foa/foa_core.c firmware/esp8266_foa/foa_sha256.c -Ifirmware/esp8266_foa -lm
./host_test        # ALL CHECKS PASSED
```

**Evaluation protocol.** Every design choice was made on development seeds 0–1; every reported number uses held-out seeds 2–11, with paired attacker-free controls. Revisions of the rule and their reasons are disclosed in the report.

## 🔌 Hardware

One **ESP32** acts as the home gateway (Wi-Fi access point, one detector per device, six rules side by side) and five **ESP8266** boards act as devices, one of which can be flashed to poison its own traffic. A laptop sends keep-alives and logs everything; every packet is logged so a run can be replayed offline (`firmware/esp32_gateway/gw_replay.c`). Step-by-step guide: [`docs/FOA_Hardware_Guide_v2.pdf`](docs/FOA_Hardware_Guide_v2.pdf).

<p align="center"><img src="docs/images/testbed_photo.jpg" width="640" alt="The testbed: ESP32 gateway, ESP8266 devices and the logging laptop"/></p>

## 📦 Data

| Dataset | Use | Source |
|---|---|---|
| N-BaIoT | 9 devices, real Mirai and BASHLITE traffic | UCI Machine Learning Repository |
| CESNET-TimeSeries24 | 40 weeks of real drift, 10 institutions | CESNET |
| UNSW IoT attack data | a real smart-home gateway, real ARP spoofing | UNSW Sydney |

Datasets are not redistributed here; N-BaIoT downloads with `experiments/get_nbaiot.py`, and the CESNET and UNSW loaders are in `experiments/foa/`.

## 📝 Citation

If you use this work, please cite it (GitHub's **"Cite this repository"** button uses [`CITATION.cff`](CITATION.cff)):

```bibtex
@misc{kamboj2026foa,
  title  = {Fleet-Orthogonal Adaptation: Poison-Resilient Gateway Intrusion Detection for Drifting IoT},
  author = {Kamboj, Rishit and Naik, Farhan},
  year   = {2026},
  note   = {Supervised by Dr. Karnish Nasrin Ahmed Tapadar, Shiv Nadar University},
  url    = {https://github.com/IOT-snu/brainstorming}
}
```

## 📄 License

No license is granted yet: all rights reserved by the authors. You may read the code and cite the work; please contact the authors for any other use.

---

<div align="center">
<sub>Built at Shiv Nadar University · Department of Computer Science and Engineering</sub>
</div>
