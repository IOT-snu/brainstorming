"""
Hardware figures for the paper, in the shared visual system. Run from the repo root:
  python3 tools/make_hw_figs.py
fig_hw_collapse.pdf : the two first testbed runs (spread collapse), from experiments/hardware/{IDLE4,energy1}
fig_hw_attack.pdf   : the board attacks of 28-29 Nov, from experiments/hardware/attacks/cycles.csv
"""
import csv, glob, os, sys
import numpy as np

sys.path.insert(0, "experiments/foa")
sys.path.insert(0, "experiments/hardware")
import style
from style import COLOR, INK, INK2, MUTED
import matplotlib.pyplot as plt
from analyze import load

style.setup()
OUT = "report/figures"
W2 = 7.1
NODE_COL = ["#2a78d6", "#eb6834", "#1baf7a"]

# ---- fig_hw_collapse: false alarms and spread in the first two runs
fig, ax = plt.subplots(2, 2, figsize=(W2, 4.6), sharex="col")
titles = {"IDLE4": "a. All three boards started together", "energy1": "b. Two boards restarted, one already collapsed"}
for col, run in enumerate(("IDLE4", "energy1")):
    for p in sorted(glob.glob(os.path.join("experiments/hardware", run, "COM*.log"))):
        f, _ = load(p)
        if not len(f):
            continue
        n = int(f[0, 1]); t = (f[:, 0] - f[0, 0]) / 60
        ax[0, col].plot(t, 100 * f[:, 4], color=NODE_COL[n], lw=1.6, label=f"node {n}")
        ax[1, col].plot(t, f[:, 11], color=NODE_COL[n], lw=1.6)
    ax[0, col].set_title(titles[run])
    ax[0, col].set_ylim(0, 105); ax[1, col].set_ylim(0, 1.05)
    ax[1, col].set_xlabel("minutes of learning")
ax[0, 0].set_ylabel("false alarms (%)"); ax[1, 0].set_ylabel("spread / calibrated")
h, l = ax[0, 0].get_legend_handles_labels(); o = sorted(range(len(l)), key=lambda i: l[i])
ax[0, 0].legend([h[i] for i in o], [l[i] for i in o], loc="lower right")
fig.tight_layout(h_pad=0.8, w_pad=1.2)
style.save(fig, f"{OUT}/fig_hw_collapse")

# ---- fig_hw_attack: detection on the attacked board, and false alarms on the boards
R = list(csv.DictReader(open("experiments/hardware/attacks/cycles.csv")))
RULES = [("foa", "FOA (ours)", COLOR["foa"]), ("nopeers", "FOA, peers ignored", COLOR["foa_same"]),
         ("lone", "RTTAD-style update", COLOR["auto"]), ("ciota", "CIoTA-style", COLOR["ciota"])]
RUNS = ("SE2", "SEX5", "SEX6")
fig, ax = plt.subplots(1, 2, figsize=(W2, 3.2), gridspec_kw=dict(width_ratios=[1.25, 1]))
for rule, name, c in RULES:
    rows = sorted((int(r["cycle"]), float(r["alarm"])) for r in R
                  if r["run"] == "SEX6" and r["rule"] == rule and r["node"] == "1" and int(r["cycle"]) <= 40)
    x, y = zip(*rows)
    ax[0].plot(x, [100 * v for v in y], color=c, lw=2.6 if rule == "foa" else 1.5, label=name,
               zorder=5 if rule == "foa" else 3, marker="o", ms=3)
ax[0].axvspan(8, 40, color="#fdecec", zorder=0, lw=0)
ax[0].text(24, 55, "attack on node 1", ha="center", fontsize=8.5, color=COLOR["naive"])
ax[0].set_xlim(0, 40); ax[0].set_ylim(-3, 105)
ax[0].set_xlabel("learning cycle (7.8 s each)"); ax[0].set_ylabel("alarms on the attacked board (%)")
ax[0].set_title("a. Every rule catches the attack in one cycle")

groups = [("before the attack,\nall boards", lambda r, run, rule: r["run"] == run and r["rule"] == rule and 2 <= int(r["cycle"]) <= 7),
          ("unattacked boards,\nduring the attack", lambda r, run, rule: r["run"] == run and r["rule"] == rule
           and r["node"] in ("0", "2") and int(r["cycle"]) >= 10)]
bw = 0.2
for k, (rule, name, c) in enumerate(RULES):
    for g, (gname, sel) in enumerate(groups):
        per_run = [100 * np.mean([float(r["alarm"]) for r in R if sel(r, run, rule)]) for run in RUNS]
        m = np.mean(per_run); x = g + (k - 1.5) * bw
        ax[1].bar(x, max(m, 0.4), bw * 0.9, color=c, label=name if g == 0 else None, zorder=3,
                  edgecolor=INK if rule == "foa" else "none", linewidth=0.8)
        ax[1].errorbar(x, m, yerr=[[m - min(per_run)], [max(per_run) - m]], color=INK2, lw=0.9, capsize=2, zorder=4)
        ax[1].text(x, max(per_run) + 1.0, f"{m:.1f}" if m < 10 else f"{m:.0f}", ha="center", va="bottom",
                   fontsize=8 if rule == "foa" else 7.2, fontweight="bold" if rule == "foa" else "normal",
                   color=INK if rule == "foa" else INK2)
ax[1].set_xticks([0, 1]); ax[1].set_xticklabels([g[0] for g in groups])
ax[1].set_ylabel("false alarms (%), mean of 3 runs"); ax[1].set_ylim(0, 55); ax[1].xaxis.grid(False)
ax[1].set_title("b. FOA's peers cut false alarms")
h, l = ax[0].get_legend_handles_labels()
fig.legend(h, l, loc="lower center", ncol=4, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
fig.tight_layout(rect=(0, 0.08, 1, 1), w_pad=1.2)
style.save(fig, f"{OUT}/fig_hw_attack")
print("hardware figures written")
