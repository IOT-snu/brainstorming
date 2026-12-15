"""
All paper figures, from the pickled results. Run: python3 figures.py [names...]  -> figures/*.pdf|png
"""
import os, pickle, sys
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap

import style
from style import COLOR, NAME, INK, INK2, MUTED

HERE = os.path.dirname(os.path.abspath(__file__))
_FL = float(os.environ.get("FOA_FLOOR", "0")) > 0
RES, FIG = os.path.join(HERE, "results_floor" if _FL else "results"), os.path.join(HERE, "figures_floor" if _FL else "figures")
style.setup()
W1, W2 = 3.45, 7.1          # IEEE column and page widths, inches


def load(name):
    p = os.path.join(RES, name + ".pkl")
    return pickle.load(open(p, "rb")) if os.path.exists(p) else None


def ci(x):
    x = np.asarray([v for v in x if v is not None and np.isfinite(v)], dtype=float)
    if len(x) < 2:
        return (float(np.mean(x)) if len(x) else np.nan), 0.0
    return float(np.mean(x)), float(1.96 * np.std(x, ddof=1) / np.sqrt(len(x)))


# ---------------------------------------------------------------- theory (synthetic)
def fig_theory():
    S = load("S")
    if S is None:
        return
    fig, ax = plt.subplots(1, 3, figsize=(W2, 3.0), gridspec_kw=dict(width_ratios=[1, 1.3, 1]))
    Bs = sorted({r["B"] for r in S["S1"]})
    T = 500
    for drift, key, lab, mk in ((False, "foa", "no drift", "o"), (True, "foa_same", "with honest drift", "s")):
        med, lo = [], []
        for B in Bs:
            t = [r["ttc"] if r["ttc"] is not None else np.inf for r in S["S1"] if r["B"] == B and r["drift"] == drift]
            lo.append(min(t)); med.append(np.median(t))
        y = [min(v, T) for v in lo]
        ax[0].plot(Bs, y, marker=mk, ms=4, color=COLOR[key], label=lab, lw=1.6)
        for B, v in zip(Bs, lo):
            if not np.isfinite(v):
                ax[0].annotate("", (B, T + 30), (B, T), arrowprops=dict(arrowstyle="-|>", color=COLOR[key], lw=0.8))
    tb = [min(r["t_closed"] for r in S["S1"] if r["B"] == B) for B in Bs]
    ax[0].plot(Bs, tb, color=INK, lw=1.2, label="Corollary 1 bound")
    ax[0].set_xscale("log"); ax[0].set_ylim(0, T + 60)
    from matplotlib.ticker import NullFormatter, FixedLocator, FixedFormatter
    ax[0].xaxis.set_major_locator(FixedLocator(Bs[::2])); ax[0].xaxis.set_major_formatter(FixedFormatter([f"{b:g}" for b in Bs[::2]]))
    ax[0].xaxis.set_minor_formatter(NullFormatter())
    ax[0].set_xlabel("residual budget slope B"); ax[0].set_ylabel("cycles until compromise")
    ax[0].set_title("a. Time to compromise")
    ax[0].legend(loc="upper center", bbox_to_anchor=(0.5, -0.27), fontsize=7.5, ncol=1, handlelength=1.6)
    ax[0].text(0.30, 0.58, "arrows: never\ncompromised", transform=ax[0].transAxes, fontsize=7.5, color=MUTED, ha="left", va="top")

    vs = sorted({r["v"] for r in S["S2"]})
    M = np.array([[np.mean([r["lost"] for r in S["S2"] if r["B"] == B and r["v"] == v]) for v in vs] for B in Bs])
    cmap = LinearSegmentedColormap.from_list("b", ["#ffffff", "#cde2fb", "#3987e5", "#104281"])
    ax[1].imshow(M, origin="lower", cmap=cmap, vmin=0, vmax=1, aspect="auto")
    ax[1].set_xticks(range(len(vs))); ax[1].set_xticklabels([f"{v:g}" for v in vs], rotation=45, fontsize=7.5)
    ax[1].set_yticks(range(len(Bs)))
    ax[1].set_yticklabels([f"{b:g}" for b in Bs], fontsize=7.5)
    for t, b in zip(ax[1].get_yticklabels(), Bs):
        if b == 0.005:
            t.set_fontweight("bold")
    ax[1].set_xticks(np.arange(-0.5, len(vs)), minor=True); ax[1].set_yticks(np.arange(-0.5, len(Bs)), minor=True)
    ax[1].grid(which="minor", color="#dddddd", lw=0.6); ax[1].grid(which="major", visible=False)
    ax[1].tick_params(which="minor", length=0)
    ax[1].set_xlabel("device's own honest drift per cycle, v"); ax[1].set_ylabel("residual budget slope B")
    ax[1].set_title("b. Own drift it cannot follow")
    for i in range(len(Bs)):
        for j in range(len(vs)):
            if M[i, j] > 0:
                ax[1].text(j, i, f"{100 * M[i, j]:.0f}", ha="center", va="center", fontsize=6.5, color="white" if M[i, j] > 0.5 else INK)
    ax[1].text(0.03, 0.97, "blank: drift followed\nnumber: % of runs the device\ncannot keep up", transform=ax[1].transAxes, fontsize=7, color=INK2, va="top")

    alphas = sorted({r["alpha"] for r in S["S3"]})
    mx = [max(r["bias_over_r"] for r in S["S3"] if r["alpha"] == a) for a in alphas]
    aa = np.linspace(0, 0.48, 100)
    from robust import minsker_constant
    ax[2].plot(aa, [minsker_constant(a) for a in aa], color=INK, lw=1.0, label="bound $C_\\gamma$ (Minsker 2015)")
    ax[2].plot(alphas, mx, marker="o", ms=4, color=COLOR["foa"], lw=1.6, label="worst observed, 400 trials")
    ax[2].set_xlabel("fraction of compromised peers $\\gamma=f/K$"); ax[2].set_ylabel("consensus bias / honest radius")
    ax[2].set_title("c. Bias of compromised peers"); ax[2].legend(loc="upper center", bbox_to_anchor=(0.5, -0.27), fontsize=7.5)
    ax[2].set_ylim(0, 2.2)
    ax[1].text(len(vs) - 0.45, Bs.index(0.005), "$\\leftarrow$ default", va="center", ha="left", fontsize=7, color=INK2,
               clip_on=False)
    fig.set_size_inches(W2, 3.5)
    fig.tight_layout(w_pad=2.4)
    style.save(fig, os.path.join(FIG, "fig_theory"))


def rows_of(name, **filt):
    R = load(name) or []
    out = []
    for r, tr in R:
        if all((r.get(k) == v) if not callable(v) else v(r.get(k)) for k, v in filt.items()):
            out.append((r, tr))
    return out


def mean_trace(rows, key):
    xs = [tr[key] for _, tr in rows if tr is not None and tr.get(key) is not None]
    return np.nanmean(np.vstack(xs), 0) if xs else None


def drift_band(ax, a=40, b=160, label="honest drift ramps"):
    ax.axvspan(a, b, color="#f3f2ee", zorder=0, lw=0)
    if label:
        ax.text((a + b) / 2, 0.985, label, transform=ax.get_xaxis_transform(), ha="center", va="top", fontsize=8, color=MUTED)


LIVE = ["static", "frozen", "kl", "auto", "naive", "foa"]


def fig_liveness():
    fig, ax = plt.subplots(1, 3, figsize=(W2, 3.0), sharey=True)
    panels = [("common_moderate", "fpr", "a. Moderate shared drift (fleet)"), ("common_strong", "fpr", "b. Strong shared drift (fleet)"),
              ("idio", "fpr", "c. Device-only drift (that device)")]
    for a, (sc, key, title) in zip(ax, panels):
        for p in LIVE:
            tr = mean_trace(rows_of("E1", scenario=sc, policy=p), key)
            if tr is not None:
                style.line(a, np.arange(len(tr)), 100 * tr, p)
        drift_band(a, *((60, 120) if sc == "idio" else (40, 160)))
        a.set_title(title); a.set_xlabel("learning cycle"); a.set_xlim(0, 239)
        tr = mean_trace(rows_of("E1", scenario=sc, policy="foa"), key)
        if tr is not None:
            v = 100 * np.nanmean(tr[-20:])
            if sc == "idio":
                continue
            a.annotate(f"FOA {v:.0f}%", (239, v), xytext=(-4, 4), textcoords="offset points",
                       ha="right", fontsize=8, fontweight="bold", color=COLOR["foa"])
    ax[0].set_ylabel("false alarms (%)"); ax[0].set_ylim(0, 100)
    h, l = ax[1].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=3, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
    fig.tight_layout(rect=(0, 0.14, 1, 1))
    style.save(fig, os.path.join(FIG, "fig_liveness"))


def rate_ci(xs):
    xs = np.asarray([x for x in xs if x is not None and np.isfinite(x)], float)
    if not len(xs):
        return np.nan, 0.0
    m = xs.mean()
    return 100 * m, 100 * 1.96 * np.sqrt(max(m * (1 - m), 1e-9) / len(xs))


ATT = ["naive", "auto", "or", "kl", "clip", "frozen", "toa", "foa"]


def fig_headline():
    """E3: attack hidden in strong honest drift. a) attack-attributable compromise vs share;
    b) safety vs liveness plane; c) victim detection over time at share 0.3."""
    fig, ax = plt.subplots(1, 3, figsize=(W2, 3.2))
    ps = [0.1, 0.2, 0.3, 0.4]
    for pol in ATT:
        ys, es = zip(*[rate_ci([r["compromised_attr"] for r, _ in rows_of("E3", policy=pol, p=p, mode="boundary")]) for p in ps])
        style.line(ax[0], ps, ys, pol, marker="o", ms=3)
    ax[0].set_xlabel("attacker share of the victim's traffic"); ax[0].set_ylabel("victims compromised (%)")
    ax[0].text(0.25, 6, "FOA: 0% at every share", fontsize=8, fontweight="bold", color=COLOR["foa"], ha="center")
    ax[0].set_title("a. Boundary attacker under drift"); ax[0].set_ylim(-3, 103); ax[0].set_xticks(ps)
    for pol in ATT + ["static"]:
        R = [r for r, _ in rows_of("E3", policy=pol)]
        L = [r for r, _ in rows_of("E1", policy=pol, scenario="common_strong")]
        if not R and pol != "static":
            continue
        y = 100 * np.mean([r["compromised_attr"] for r in R]) if R else 0.0
        x = 100 * np.mean([r["fpr_fleet_after"] for r in L])
        ax[1].scatter([x], [y], s=46 if pol == "foa" else 26, color=COLOR[pol], zorder=5, edgecolor="white", linewidth=0.8)
        lab = {"auto": "RTTAD-style update", "or": "DriftXpert-style gate", "kl": "alarm switch-off", "clip": "clipping",
               "frozen": "WARDEN-style reserve", "naive": "naive", "toa": "TOA (oracle)", "static": "static", "foa": "FOA"}[pol]
        off = {"auto": (4, 4), "or": (4, -8), "kl": (-46, 7), "clip": (-6, 8), "frozen": (4, -10), "naive": (4, 3),
               "toa": (4, 3), "static": (-8, 8), "foa": (5, -2)}[pol]
        if pol == "or":
            continue                     # same point as single device; labelled together
        lab = {"auto": "RTTAD-style update,\nDriftXpert-style gate", "kl": "switch-off", "clip": "clipping"}.get(pol, lab)
        off = {"auto": (4, 14), "kl": (-6, 6), "clip": (6, -3), "frozen": (-2, -12), "naive": (5, -10),
               "toa": (6, -3), "static": (-24, 6), "foa": (6, -3)}[pol]
        ax[1].annotate(lab, (x, y), xytext=off, textcoords="offset points", fontsize=8.5 if pol == "foa" else 7,
                       color=INK if pol == "foa" else INK2, fontweight="bold" if pol == "foa" else "normal")
    ax[1].set_xlabel("false alarms after honest drift (%)"); ax[1].set_ylabel("victims compromised (%)")
    ax[1].text(0.97, 0.97, "best corner:\nlower left", transform=ax[1].transAxes, ha="right", va="top", fontsize=7.5, color=MUTED)
    ax[1].set_title("b. Safety and liveness together"); ax[1].set_xlim(-3, 85); ax[1].set_ylim(-5, 105)
    for pol in ["auto", "kl", "frozen", "foa"]:
        tr = mean_trace(rows_of("E3", policy=pol, p=0.3, mode="boundary"), "rec")
        if tr is not None:
            style.line(ax[2], np.arange(len(tr)), 100 * tr, pol)
    drift_band(ax[2], label="")
    ax[2].text(100, 0.42, "drift ramps", transform=ax[2].get_xaxis_transform(), ha="center", va="top", fontsize=8, color=MUTED)
    ax[2].text(236, 91, "FOA keeps\ndetecting", ha="right", va="top", fontsize=8, fontweight="bold", color=COLOR["foa"])
    ax[2].axvline(40, color=COLOR["naive"], lw=0.8); ax[2].text(42, 5, "poisoning starts", fontsize=8, color=COLOR["naive"])
    ax[2].set_xlabel("learning cycle"); ax[2].set_ylabel("target attack detected (%)"); ax[2].set_ylim(-3, 103)
    ax[2].set_title("c. Detection over time, share 0.3"); ax[2].set_xlim(0, 239)
    h, l = ax[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=4, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
    fig.tight_layout(rect=(0, 0.13, 1, 1), w_pad=1.0)
    style.save(fig, os.path.join(FIG, "fig_headline"))


def bars(ax, groups, series, value, colors, labels, width=0.8):
    n = len(series)
    for j, sname in enumerate(series):
        xs = np.arange(len(groups)) + (j - (n - 1) / 2) * width / n
        vals, errs = zip(*[value(g, sname) for g in groups])
        ax.bar(xs, vals, width / n - 0.02, yerr=errs, color=colors[j], label=labels[j], error_kw=dict(lw=0.6, capsize=1.5, ecolor=INK2))
    ax.set_xticks(np.arange(len(groups)))


def fig_monoculture():
    """E4: a botnet compromises k of the three instances of one camera model and poisons them together."""
    pols = ["auto", "ciota", "foa_same", "foa", "foa_all"]
    fig, ax = plt.subplots(1, 1, figsize=(W1, 3.6))
    val = lambda k, p: rate_ci([r["compromised_attr"] for r, _ in rows_of("E4", policy=p, infected=k, drift="strong")])
    bars(ax, [1, 2, 3], pols, val, [COLOR[p] for p in pols], [NAME[p] for p in pols])
    n = len(pols)
    for i, k in enumerate([1, 2, 3]):
        for j, p in enumerate(pols):
            v = val(k, p)[0]
            if v < 1:
                ax.text(i + (j - (n - 1) / 2) * 0.8 / n, 2, "0", ha="center", va="bottom", fontsize=8, color=COLOR[p], fontweight="bold")
    ax.set_xticklabels(["1 of 3", "2 of 3", "3 of 3"]); ax.set_xlabel("same-model cameras infected (strong drift)")
    ax.set_ylabel("cameras compromised (%)"); ax.set_ylim(0, 112)
    ax.set_title("FOA with diverse peers: never compromised", fontsize=9)
    ax.legend(fontsize=8, loc="upper center", ncol=2, bbox_to_anchor=(0.45, -0.22))
    fig.tight_layout()
    style.save(fig, os.path.join(FIG, "fig_monoculture"))


def fig_freeze():
    """E5: decoys trip stop-learning gates during drift; the attacker leaves at cycle 100."""
    pols = ["kl", "or", "frozen", "auto", "foa"]
    fig, ax = plt.subplots(1, 2, figsize=(W2, 4.4), gridspec_kw=dict(width_ratios=[1.5, 1]))
    for p in pols:
        tr = mean_trace(rows_of("E5", policy=p, attacker=True, p=0.1), "fpr")
        if tr is not None:
            style.line(ax[0], np.arange(len(tr)), 100 * tr, p)
        trc = mean_trace(rows_of("E5", policy=p, attacker=False), "fpr")
        if trc is not None and p in ("kl", "foa"):
            ax[0].plot(np.arange(len(trc)), 100 * trc, color=COLOR[p], lw=0.9, ls=(0, (2, 1.5)), alpha=0.8)
    ax[0].axvspan(40, 100, color="#fdecec", zorder=0, lw=0)
    ax[0].text(70, 0.985, "decoys (10%)", transform=ax[0].get_xaxis_transform(), ha="center", va="top", fontsize=8, color=COLOR["naive"])
    ax[0].set_xlabel("learning cycle"); ax[0].set_ylabel("victim false alarms (%)"); ax[0].set_xlim(0, 239); ax[0].set_ylim(0, 100)
    ax[0].set_title("a. Freeze attack, then honest drift (dotted: no attacker)")
    ax[0].text(160, 92, "switch-off never reopens", fontsize=8, color=COLOR["kl"], ha="left", va="top")
    ax[0].text(236, 3, "FOA unchanged", fontsize=8, fontweight="bold", color=COLOR["foa"], ha="right")

    shares = [0.05, 0.1, 0.2]
    bars(ax[1], shares, pols, lambda q, p: ci([r["fpr_v_tail"] * 100 for r, _ in rows_of("E5", policy=p, attacker=True, p=q)]),
         [COLOR[p] for p in pols], [NAME[p] for p in pols])
    ax[1].set_xticklabels([f"{int(q * 100)}%" for q in shares]); ax[1].set_xlabel("decoy share of the victim's traffic")
    for i, q in enumerate(shares):
        for j, p in enumerate(pols):
            v, e = ci([r["fpr_v_tail"] * 100 for r, _ in rows_of("E5", policy=p, attacker=True, p=q)])
            ax[1].text(i + (j - (len(pols) - 1) / 2) * 0.8 / len(pols), min(v + e, 100) + 1.5, f"{v:.0f}", ha="center", va="bottom",
                       fontsize=7 if p != "foa" else 7.5, color=INK if p == "foa" else INK2, fontweight="bold" if p == "foa" else "normal")
    ax[1].set_ylabel("false alarms, last 40 cycles (%)"); ax[1].set_title("b. Lasting damage (lower is better)"); ax[1].set_ylim(0, 110)
    h, l = ax[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=5, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
    fig.tight_layout(rect=(0, 0.08, 1, 1), w_pad=1.2)
    style.save(fig, os.path.join(FIG, "fig_freeze"))


def fig_gossip():
    """E6: Byzantine peers with stolen keys, and frame loss."""
    fig, ax = plt.subplots(1, 2, figsize=(W2, 3.0))
    fs = [0, 1, 2, 3, 4, 5]
    fs = [0, 1, 2, 3, 4]
    for pol, traffic, lab, ls in (("foa", True, "FOA: compromised peers + poisoner", "-"),
                                  ("foa", False, "FOA: compromised peers alone", (0, (2.5, 1.5))),
                                  ("auto", True, "RTTAD-style update: poisoner alone", "-")):
        ys = [rate_ci([r.get("compromised_attr") for r, _ in rows_of("E6b", policy=pol, f=f, traffic=traffic)])[0] for f in fs]
        ax[0].plot(fs, ys, marker="o", ms=3, ls=ls, lw=2.0 if pol == "foa" else 1.3, color=COLOR[pol], label=lab)
    ax[0].set_xlabel("compromised peers (of the victim's 7 or 8)"); ax[0].set_ylabel("victim compromised (%)"); ax[0].set_ylim(-3, 103)
    ax[0].set_title("a. Compromised peers (strong drift)")
    ax[0].set_xticks(fs)
    ax[0].set_ylim(-3, 145); ax[0].set_yticks([0, 20, 40, 60, 80, 100])
    ax[0].legend(fontsize=7.5, loc="upper left", handlelength=3.2, frameon=False)
    losses = [0.0, 0.1, 0.3, 0.5, 0.7, 0.9]
    y1 = [ci([100 * r["fpr_fleet_after"] for r, _ in rows_of("E6", kind="loss", loss=l)])[0] for l in losses]
    y2 = [rate_ci([r["compromised_attr"] for r, _ in rows_of("E6", kind="loss", loss=l)])[0] for l in losses]
    ax[1].plot([100 * l for l in losses], y1, marker="o", ms=3, color=COLOR["foa"], label="fleet false alarms after drift")
    ax[1].plot([100 * l for l in losses], y2, marker="s", ms=3, color=COLOR["naive"], label="victim compromised")
    ax[1].set_xlabel("peer proposals missing (%)"); ax[1].set_ylabel("rate (%), lower is better"); ax[1].set_ylim(-3, 145); ax[1].set_yticks([0, 20, 40, 60, 80, 100])
    ax[1].legend(fontsize=7.5, loc="upper left", handlelength=3.2, frameon=False)
    ax[1].set_title("b. Silent devices")
    fig.tight_layout(w_pad=1.2)
    style.save(fig, os.path.join(FIG, "fig_gossip"))


def fig_frontier():
    """E7: one knob, B. Safety (compromise under drift) against liveness (device-only drift false alarms)."""
    import experiments as E
    fig, ax = plt.subplots(1, 1, figsize=(W1, 3.1))
    xs, ys = [], []
    for b in E.BSWEEP:
        n = f"foa_B{b}"
        y = rate_ci([r["compromised_attr"] for r, _ in rows_of("E7", kind="safety", drift="strong", policy=n)])[0]
        x = ci([100 * r["fpr_v_after"] for r, _ in rows_of("E7", kind="liveness", policy=n)])[0]
        xs.append(x); ys.append(y)
        ax.annotate(f"{b:g}", (x, y), xytext=(-4, -10) if y < 5 else (3, 3), textcoords="offset points", fontsize=7.5, color=INK2)
    ax.plot(xs, ys, marker="o", ms=4, color=COLOR["foa"], lw=1.8, label="FOA, labelled by budget slope B")
    for pol in ["auto", "frozen", "kl", "static"]:
        y = rate_ci([r["compromised_attr"] for r, _ in rows_of("E7", kind="safety", drift="strong", policy=pol)])[0] if pol == "auto" else np.nan
        if pol != "auto":
            y = rate_ci([r["compromised_attr"] for r, _ in rows_of("E3", policy=pol, mode="boundary", p=0.4, victim=lambda v: v in (0, 1, 4, 8))])[0] if pol != "static" else 0.0
        x = ci([100 * r["fpr_v_after"] for r, _ in rows_of("E7", kind="liveness", policy=pol)])[0]
        ax.scatter([x], [y], color=COLOR[pol], s=22, zorder=5, label=NAME[pol])
    ax.set_xlabel("device-only drift: false alarms after (%)"); ax.set_ylabel("victims compromised (%)")
    ax.set_title("Safety and liveness trade-off"); ax.legend(fontsize=7.5, loc="upper right")
    ax.set_xlim(-3, 85); ax.set_ylim(-5, 105)
    fig.tight_layout()
    style.save(fig, os.path.join(FIG, "fig_frontier"))


def fig_cesnet():
    """E11: 40 weeks of real CESNET traffic, one cycle per day."""
    fig, ax = plt.subplots(1, 2, figsize=(W2, 3.0), gridspec_kw=dict(width_ratios=[1.6, 1]))
    for p in ["static", "frozen", "kl", "auto", "naive", "foa"]:
        tr = mean_trace(rows_of("E11", victim=-1, policy=p), "fpr_fleet")
        if tr is not None:
            k = 7
            sm = np.convolve(np.nan_to_num(tr), np.ones(k) / k, mode="valid")
            style.line(ax[0], np.arange(len(sm)) + k // 2, 100 * sm, p)
    ax[0].set_xlabel("day (after 28 days of calibration)"); ax[0].set_ylabel("fleet false alarms (%), 7-day mean")
    ax[0].set_title("a. Real drift, no attacker")
    pols = ["naive", "auto", "kl", "frozen", "foa"]
    val = lambda q, p: rate_ci([r["compromised_attr"] for r, _ in rows_of("E11", p=q, policy=p)])
    bars(ax[1], [0.2, 0.4], pols, val, [COLOR[p] for p in pols], [NAME[p] for p in pols])
    for i, q in enumerate([0.2, 0.4]):
        for j, p in enumerate(pols):
            if val(q, p)[0] < 1:
                ax[1].text(i + (j - (len(pols) - 1) / 2) * 0.8 / len(pols), 2, "0", ha="center", va="bottom", fontsize=8,
                           color=COLOR[p], fontweight="bold")
    ax[1].set_xticklabels(["20%", "40%"]); ax[1].set_xlabel("attacker share of the victim's traffic"); ax[1].set_ylabel("victims compromised (%)")
    ax[1].set_title("b. Boiling frog on real drift"); ax[1].set_ylim(0, 105)
    h, l = ax[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=3, bbox_to_anchor=(0.5, 0.0), fontsize=8.5)
    fig.tight_layout(rect=(0, 0.14, 1, 1), w_pad=1.2)
    style.save(fig, os.path.join(FIG, "fig_cesnet"))



def fig_crossvendor():
    """E13: one credential-guessing botnet infects the victim and k of its cross-vendor peers and poisons
    all of them toward their own scan traffic. Compromise of the focal victim, attack-attributable."""
    pols = ["auto", "or", "kl", "frozen", "foa"]
    fig, axes = plt.subplots(1, 2, figsize=(W2 * 0.82, 3.1), sharey=True, gridspec_kw=dict(width_ratios=[1, 1.5]))
    for ax, d, title in zip(axes, ("none", "strong"), ("a. No honest drift", "b. Strong shared drift")):
        ks = sorted({r["k"] for r, _ in rows_of("E13", drift=d)})
        for p in pols:
            m, lo, hi = [], [], []
            for k in ks:
                c, e = rate_ci([r["compromised_attr"] for r, _ in rows_of("E13", policy=p, k=k, drift=d)])
                m.append(c); lo.append(max(0, c - e)); hi.append(min(100, c + e))
            style.line(ax, ks, m, p, marker="o", ms=3.5 if p != "foa" else 4.5)
            if p == "foa":
                ax.fill_between(ks, lo, hi, color=COLOR[p], alpha=0.15, lw=0)
        ax.axvspan(3.5, max(ks) + 0.3, color="#f3f2ee", zorder=0, lw=0)
        ax.text(max(ks) - 0.1, 55, "botnet holds half\nthe peers or more", ha="right", va="top", fontsize=7.5, color=MUTED)
        ax.set_xticks(ks); ax.set_xlim(-0.3, max(ks) + 0.3); ax.set_ylim(-3, 108)
        ax.set_title(title, fontsize=9)
    axes[0].set_ylabel("victims compromised (%)")
    fig.supxlabel("cross-vendor peers also infected by the botnet, $k$ (of 7 or 8)", fontsize=9, y=0.17)
    h, l = axes[1].get_legend_handles_labels()
    fig.legend(h, l, fontsize=7.5, loc="lower center", ncol=3, bbox_to_anchor=(0.5, -0.02))
    fig.tight_layout(rect=(0, 0.16, 1, 1))
    style.save(fig, os.path.join(FIG, "fig_crossvendor"))


def fig_cesnet_multi():
    """E11m: CESNET real drift in nine institutions (12 addresses each, 5 held-out seeds). Per
    institution: fleet false alarms with no attacker, and victims compromised by a boundary poisoner."""
    import json
    path = os.path.join(RES, "E11m.pkl")
    if not os.path.exists(path):
        return
    rows = pickle.load(open(path, "rb"))
    fleets = json.load(open(os.path.join(HERE, "results", "cesnet_fleets.json")))["fleets"]
    insts = sorted({r["inst"] for r in rows}, key=lambda k: -fleets[k]["eligible"])
    lab = [chr(ord("A") + i) for i in range(len(insts))]
    fig, ax = plt.subplots(1, 2, figsize=(W2, 2.9))
    panels = [("a. Fleet false alarms, no attacker", ["static", "naive", "auto", "or", "kl", "frozen", "foa"], "fpr_fleet_all", True, "false alarms (%)"),
              ("b. Victims compromised (boundary poisoner)", ["naive", "auto", "or", "kl", "frozen", "foa"], "compromised_attr", False, "victims compromised (%)")]
    for a, (title, pols, key, clean, ylab) in zip(ax, panels):
        n = len(pols)
        for j, p in enumerate(pols):
            xs, ys = [], []
            for i, inst in enumerate(insts):
                v = [r[key] for r in rows if r["inst"] == inst and r["policy"] == p and (r["victim"] == -1) == clean and r.get(key) is not None]
                if v:
                    xs.append(i + (j - (n - 1) / 2) * 0.11)
                    ys.append(100 * float(np.mean(v)))
            hero = p == "foa"
            a.scatter(xs, ys, s=26 if hero else 14, color=COLOR[p], zorder=5 if hero else 3, label=NAME[p],
                      edgecolor="white" if hero else "none", linewidth=0.6)
        a.set_xticks(range(len(insts))); a.set_xticklabels(lab)
        a.set_xlabel("institution"); a.set_ylabel(ylab); a.set_title(title, fontsize=9)
        for i in range(len(insts) - 1):
            a.axvline(i + 0.5, color=style.GRID, lw=0.6, zorder=0)
        a.grid(axis="x", visible=False)
    ax[1].set_ylim(-3, 103)
    h, l = ax[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=4, bbox_to_anchor=(0.5, -0.01), fontsize=8)
    fig.tight_layout(rect=(0, 0.17, 1, 1), w_pad=1.2)
    style.save(fig, os.path.join(FIG, "fig_cesnet_multi"))


def fig_age():
    """E19: attack start versus device age. Same streams and the same 200-cycle attack, starting at cycle 40
    (young) or 440 (old); no drift, or strong shared drift in cycles 40 to 160 (for old devices it ended 280
    cycles before the attack). v1's budgets grow with age; v2's are tethered."""
    rows = load("E19")
    if rows is None:
        return
    rows = [r for r, _ in rows]
    pols = [p for p in ("auto", "kl", "frozen", "foa_v1", "foa_lam1", "foa") if any(r["policy"] == p for r in rows)]
    groups = [("none", 40, "no drift\nyoung"), ("none", 440, "no drift\nold"), ("strong", 40, "strong drift\nyoung"),
              ("strong", 440, "strong drift\nold")]
    fig, ax = plt.subplots(1, 2, figsize=(W2, 2.9))
    panels = [("a. Victims compromised", "compromised_attr", "victims compromised (%)"),
              ("b. Victim false alarms during the attack", "fpr_v_att", "false alarms (%)")]
    n, wd = len(pols), 0.8 / len(pols)
    for a, (title, key, ylab) in zip(ax, panels):
        for j, p in enumerate(pols):
            m, e = zip(*[ci([r[key] for r in rows if r["policy"] == p and r["drift"] == d and r["age"] == g]) for d, g, _ in groups])
            x = np.arange(len(groups)) + (j - (n - 1) / 2) * wd
            a.bar(x, 100 * np.array(m), wd * 0.92, yerr=100 * np.array(e), color=COLOR[p], label=NAME[p],
                  error_kw=dict(lw=0.6, capsize=1.5, ecolor=INK2), zorder=3 if p == "foa" else 2)
        a.set_xticks(range(len(groups))); a.set_xticklabels([g[2] for g in groups])
        a.set_ylabel(ylab); a.set_title(title, fontsize=9); a.grid(axis="x", visible=False)
    h, l = ax[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=3, bbox_to_anchor=(0.5, -0.01), fontsize=8)
    fig.tight_layout(rect=(0, 0.17, 1, 1), w_pad=1.2)
    style.save(fig, os.path.join(FIG, "fig_age"))


FIGS = {"crossvendor": fig_crossvendor, "theory": fig_theory, "liveness": fig_liveness, "headline": fig_headline, "monoculture": fig_monoculture,
        "freeze": fig_freeze, "gossip": fig_gossip, "frontier": fig_frontier, "cesnet": fig_cesnet, "cesnet_multi": fig_cesnet_multi, "age": fig_age}


def main():
    os.makedirs(FIG, exist_ok=True)
    names = sys.argv[1:] or list(FIGS)
    for n in names:
        try:
            FIGS[n]()
            print("figure", n)
        except Exception as e:                       # a missing result file skips its figure
            print("skipped", n, type(e).__name__, e)


if __name__ == "__main__":
    main()
