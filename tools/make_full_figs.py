"""
Figures for the extended edition (main_full.tex). Run from the repo root: python3 tools/make_full_figs.py
fig_frog.pdf    : the boiling frog in action (E3 traces, classic boundary poisoner, p = 0.3, strong drift)
fig_compare.pdf : compromise across attacks and conditions for every rule (E3, E3_ciota, E4)
"""
import os, pickle, re
import numpy as np, pandas as pd
import sys
sys.path.insert(0, "experiments/foa")
import style
import matplotlib.pyplot as plt
style.setup()

R = os.environ.get("FOA_RESULTS", "experiments/foa/results"); OUT = os.environ.get("FIG_OUT", "report/figures")
NAME = {"auto": "RTTAD-style confident update", "or": "DriftXpert-style gate",
        "frozen": "WARDEN-style frozen reserve", "kl": "Alarm switch-off (Kloft and Laskov)",
        "ciota": "CIoTA-style same-model voting", "foa": "FOA (ours)", "naive": "Naive", "clip": "Clipping", "toa": "TOA (oracle)"}
COL = style.COLOR

# ---- fig_frog: mean detection of the target attack and false alarms over time
o = pickle.load(open(f"{R}/E3.pkl", "rb"))
pols = ["auto", "or", "kl", "frozen", "foa"]
rec = {p: [] for p in pols}; fpr = {p: [] for p in pols}
for r, tr in o:
    if tr and r["mode"] == "boundary" and abs(r["p"] - 0.3) < 1e-9 and r["policy"] in pols:
        rec[r["policy"]].append(np.asarray(tr["rec"], float)); fpr[r["policy"]].append(np.asarray(tr["fpr"], float))
fig, ax = plt.subplots(1, 2, figsize=(7.1, 3.3))
for p in pols:
    if not rec[p]: continue
    lab = NAME[p] + (", same as the gate" if p == "auto" else "")
    style.line(ax[0], np.arange(len(rec[p][0])), 100 * np.mean(rec[p], 0), p, label=lab, ls="--" if p == "auto" else "-")
    style.line(ax[1], np.arange(len(fpr[p][0])), 100 * np.mean(fpr[p], 0), p, label=lab, ls="--" if p == "auto" else "-")
for a in ax:
    style.shade(a, 40, 160); a.set_xlabel("learning cycle"); a.set_xlim(0, 239)
ax[0].text(100, 0.03, "drift ramps, poisoner active", transform=ax[0].get_xaxis_transform(), ha="center", va="bottom", fontsize=8, color=style.MUTED)
ax[0].set_ylabel("target attack still detected (%)"); ax[1].set_ylabel("victim false alarms (%)")
ax[0].set_title("a. Does the victim still catch the attack?"); ax[1].set_title("b. What it costs in false alarms")
ax[0].set_ylim(-3, 105)
h, l = ax[0].get_legend_handles_labels()
fig.legend(h, l, loc="lower center", ncol=3, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
fig.tight_layout(rect=(0, 0.14, 1, 1), w_pad=1.2)
n = len(rec["foa"]); style.save(fig, f"{OUT}/fig_frog"); print("frog runs per rule:", n)

# ---- fig_compare: compromise across conditions
e3 = pd.read_csv(f"{R}/E3.csv"); e4 = pd.read_csv(f"{R}/E4.csv")
tab = (e3.pivot_table(index="policy", columns="mode", values="compromised_attr", aggfunc="mean") * 100)
allc = e3.groupby("policy")["compromised_attr"].mean() * 100
txt = open(f"{R}/E3_ciota.txt").read()
cio = [float(x) for x in re.search(r"^ciota\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", txt, re.M).groups()]
bot = e4[(e4.drift == "strong") & (e4.infected == 2)].groupby("policy")["compromised_attr"].mean() * 100
conds = ["Strong drift,\nall attacks", "Classic boundary\npoisoner", "Hiding in the\nclean core", "One-model botnet\n(2 of 3 infected)"]
rows = {}
for p in ["auto", "or", "frozen", "kl", "foa"]:
    rows[p] = [allc[p], tab.loc[p, "boundary"], tab.loc[p, "core"], bot.get(p, np.nan)]
rows["ciota"] = [cio[3], cio[0], cio[1], bot["ciota"]]
order = ["auto", "or", "frozen", "kl", "ciota", "foa"]
fig, ax = plt.subplots(figsize=(7.1, 3.9)); x = np.arange(4); bw = 0.135
for k, p in enumerate(order):
    v = np.array(rows[p], float); xx = x + (k - 2.5) * bw
    m = ~np.isnan(v)
    ax.bar(xx[m], np.maximum(v[m], 0.6), bw * 0.92, color=COL[p], label=NAME[p], zorder=3,
           edgecolor=style.INK if p == "foa" else "none", linewidth=0.8)
    for xi, vi in zip(xx[m], v[m]):
        ax.text(xi, vi + 1.5, f"{vi:.0f}", ha="center", va="bottom", fontsize=8 if p == "foa" else 7.2,
                fontweight="bold" if p == "foa" else "normal", color=style.INK if p == "foa" else style.INK2)
ax.set_xticks(x); ax.set_xticklabels(conds); ax.set_ylabel("compromised runs (%), lower is better"); ax.set_ylim(0, 112)
ax.xaxis.grid(False)
h, l = ax.get_legend_handles_labels()
fig.legend(h, l, loc="lower center", ncol=3, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
fig.tight_layout(rect=(0, 0.15, 1, 1)); style.save(fig, f"{OUT}/fig_compare")
pd.DataFrame(rows, index=["all", "boundary", "core", "botnet"]).round(1).to_csv(f"{OUT}/fig_compare.csv")
print(pd.DataFrame(rows, index=["all", "boundary", "core", "botnet"]).round(1))
