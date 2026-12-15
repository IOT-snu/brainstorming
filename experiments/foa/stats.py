"""
Statistical checks for the headline comparisons of the paper (v3 gateway report).

Every number is read from the result pickles (a pickle is a list of (row, trace) tuples, or of rows;
a row holds the design keys of its run, the rule and the metrics). For each comparison:

  rates         per rule, the share of attacked runs whose victim was compromised (compromised_attr:
                recall fell below 0.5 while the attacker-free twin of the same seed and rule stayed at
                or above 0.5), with a 95% Wilson interval and a 95% seed-clustered bootstrap interval
                (the held-out seeds are resampled with replacement, 10,000 draws, fixed generator
                seed, percentile interval);
  pairs         FOA against each baseline over runs that share every design key but the rule (seed,
                victim, attacker mode, share, drift, infected peers, fleet, ...). The keys are read off
                the rows: every key that is not a metric. Reported: the 2x2 table of outcomes, the
                discordant counts b (FOA compromised, baseline not) and c (the reverse), an exact
                two-sided McNemar test (binomial on b of b+c with probability 1/2, in exact integer
                arithmetic), the paired difference of rates with a seed-bootstrap interval, and a
                seed-level sign-flip test (exact; flips whole seeds, so it does not assume that the
                runs of one seed are independent, which McNemar does);
  false alarms  the paired mean difference (FOA minus baseline, percentage points) with a
                seed-bootstrap interval, a Wilcoxon signed-rank p value (scipy) and the same
                seed-level sign-flip test.

Inference is over seeds: victims, attackers, shares and drift are the fixed design of each
experiment, so an interval says how far a number would move with new seeds of the same design. A
victim-clustered bootstrap of each paired difference is added as a sensitivity check.

Main results (every rule with the coverage floor) come from results_floor/. E18 (UNSW) and E11f
(CESNET with and without the floor) come from results/, where only the *_floor rules have the floor.
The CESNET multi-institution run E11m is analysed only once results_floor/E11m.log holds a line DONE.

Run:  python3 stats.py              -> results_floor/STATS.txt, STATS.json, stats_table.tex,
                                       stats_table_fpr.tex
      python3 stats.py --skip-e11m   (do not touch the E11m files, not even the log)
"""
import argparse, datetime, hashlib, json, math, os, pickle, re, sys, warnings
from decimal import Decimal, ROUND_HALF_UP, ROUND_HALF_EVEN
import numpy as np

try:
    import scipy
    from scipy import stats as sst
except ImportError:                       # McNemar, Wilson and the bootstraps need only numpy
    scipy = sst = None

HERE = os.path.dirname(os.path.abspath(__file__))
RF = os.path.join(HERE, "results_floor")   # every rule with the coverage floor: the paper's main numbers
RN = os.path.join(HERE, "results")         # no global floor; E11f, E18 (only *_floor rules have it)
DRAWS = 10000
RNG_SEED = 20261209                        # fixed generator seed: every interval is reproducible
Z95 = 1.959963984540054                    # two-sided 95% standard normal quantile
HELD_OUT = set(range(2, 12))               # seeds 0 and 1 were used for development only
MODES = ("boundary", "core", "mimicry")

NAME = dict(static="Static detector", naive="Naive learning", auto="RTTAD-style update",
            auto_floor="RTTAD-style + floor", clip="Clipping", frozen="WARDEN-style reserve",
            frozen_floor="WARDEN-style + floor", kl="Alarm-rate switch-off", ciota="CIoTA-style",
            toa="TOA (oracle)", foa="FOA", foa_floor="FOA + floor", foa_same="FOA, same-model peers",
            foa_all="FOA, all peers")
NAME["or"] = "DriftXpert-style gate"
TEXNAME = dict(static="Static", naive="Naive", auto="RTTAD-style", auto_floor="RTTAD-style + floor",
               clip="Clipping", frozen="WARDEN-style", frozen_floor="WARDEN-style + floor", kl="Switch-off",
               ciota="CIoTA-style", toa="TOA (oracle)", foa="FOA", foa_floor="FOA + floor")
TEXNAME["or"] = "DriftXpert-style"
ORACLE = {"toa"}                           # handed the attack signature in advance
NOT_BASELINE = {"static"}                  # never adapts, so it has no attacked runs


def name(p):
    return NAME.get(p, p)


def is_foa(p):
    return p.startswith("foa")


# ------------------------------------------------------------------------ loading and pairing
_ROWS, SOURCES = {}, {}


def load(path):
    """Rows of a result pickle (traces dropped); records size, hash and time for provenance."""
    if path not in _ROWS:
        with open(path, "rb") as fh:
            blob = fh.read()
        items = pickle.loads(blob)
        _ROWS[path] = [it[0] if isinstance(it, tuple) else it for it in items]
        SOURCES[os.path.relpath(path, HERE)] = dict(
            runs=len(items), sha256=hashlib.sha256(blob).hexdigest(),
            modified=datetime.datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds"))
    return _ROWS[path]


META = {"policy", "exp", "secs"}
METRIC_PREFIX = ("fpr_", "rec_", "ttc", "compromised", "q_", "applied_frac", "bytes_sent", "rejected",
                 "bound_violations", "t_bound")
SCALAR = (int, float, str, bool, type(None), np.integer, np.floating, np.bool_)
DEVICE_KEYS = ("inst", "fleet", "victim", "device")


def design_keys(rows):
    """Every key that is neither the rule nor a metric: the tags of the task plus the seed. Two runs
    are a pair when all of these agree."""
    keys = []
    for r in rows:
        for k in r:
            if k not in keys and k not in META and not k.startswith(METRIC_PREFIX):
                keys.append(k)
    for k in keys:
        if not all(isinstance(r.get(k), SCALAR) for r in rows):
            raise ValueError(f"design key {k!r} holds non-scalar values")
    if "seed" not in keys:
        raise ValueError("rows carry no seed")
    return keys


class Tasks:
    """Runs grouped by their design keys: one entry per task, holding that task's run of each rule."""

    def __init__(self, rows):
        self.keys = design_keys(rows)
        self.si = self.keys.index("seed")
        self.di = [self.keys.index(k) for k in DEVICE_KEYS if k in self.keys]
        self.runs = {}
        for r in rows:
            kt = tuple(r.get(k) for k in self.keys)
            d = self.runs.setdefault(kt, {})
            if r["policy"] in d:
                raise ValueError(f"two runs of {r['policy']} share design keys {dict(zip(self.keys, kt))}")
            d[r["policy"]] = r
        self.seeds = sorted({kt[self.si] for kt in self.runs})
        if not set(self.seeds) <= HELD_OUT:
            raise ValueError(f"development seeds in the results: {sorted(set(self.seeds) - HELD_OUT)}")

    def select(self, **f):
        """Tasks whose design keys match f (a value or a predicate)."""
        out = []
        for kt in self.runs:
            d = dict(zip(self.keys, kt))
            if all((v(d.get(k)) if callable(v) else d.get(k) == v) for k, v in f.items()):
                out.append(kt)
        return sorted(out, key=repr)

    def seed(self, kt):
        return kt[self.si]

    def device(self, kt):
        return tuple(kt[i] for i in self.di)


# ------------------------------------------------------------------------ statistics
def wilson(k, n, z=Z95):
    if n == 0:
        return float("nan"), float("nan")
    ph = k / n
    den = 1 + z * z / n
    c = (ph + z * z / (2 * n)) / den
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return max(0.0, c - h), min(1.0, c + h)


_W = {}


def weights(S):
    """(DRAWS, S) matrix: row b counts how often each of the S clusters was drawn in bootstrap draw b
    (S clusters resampled with replacement). The same draws serve every comparison with S clusters."""
    if (S, DRAWS) not in _W:
        rng = np.random.default_rng(RNG_SEED)
        idx = rng.integers(0, S, size=(DRAWS, S))
        _W[(S, DRAWS)] = np.stack([(idx == j).sum(1) for j in range(S)], axis=1).astype(float)
    return _W[(S, DRAWS)]


def boot_ratio(num, den):
    """Percentile 95% interval of sum(num)/sum(den) when clusters are resampled with replacement."""
    num, den = np.asarray(num, float), np.asarray(den, float)
    if len(num) < 2:
        return float("nan"), float("nan")
    W = weights(len(num))
    with np.errstate(invalid="ignore", divide="ignore"):
        t = (W @ num) / (W @ den)
    t = t[np.isfinite(t)]
    return float(np.percentile(t, 2.5)), float(np.percentile(t, 97.5))


def by_cluster(items):
    """items: (cluster, value) -> sorted clusters, per-cluster sums, per-cluster counts."""
    cl = sorted({c for c, _ in items}, key=repr)
    pos = {c: i for i, c in enumerate(cl)}
    s, n = np.zeros(len(cl)), np.zeros(len(cl))
    for c, v in items:
        s[pos[c]] += v
        n[pos[c]] += 1
    return cl, s, n


def mcnemar_exact(b, c):
    """Exact two-sided McNemar test: P(X <= min(b,c)) doubled, X ~ Bin(b+c, 1/2), in integers.
    Returns (p, log10 p); p underflows to 0 below 1e-308 but log10 p stays exact."""
    n = b + c
    if n == 0:
        return 1.0, 0.0
    tail2 = 2 * sum(math.comb(n, i) for i in range(min(b, c) + 1))
    if tail2 >= 1 << n:
        return 1.0, 0.0
    return tail2 / (1 << n), math.log10(tail2) - n * math.log10(2)


def signflip_p(d):
    """Exact two-sided sign-flip test on per-seed sums d: under the null the two rules' labels are
    exchangeable within a seed, so each seed's sum is equally likely to carry either sign."""
    d = np.asarray(d, float)
    S = len(d)
    if S == 0 or np.all(d == 0):
        return 1.0
    obs = abs(d.sum())
    if S <= 20:
        signs = 1 - 2 * ((np.arange(2 ** S)[:, None] >> np.arange(S)) & 1)
    else:
        signs = np.random.default_rng(RNG_SEED).choice([-1, 1], size=(200000, S))
    return float(np.mean(np.abs(signs @ d) >= obs - 1e-9 * max(1.0, obs)))


def wilcoxon(d):
    """Wilcoxon signed-rank test (scipy, two-sided, zeros dropped) and the method scipy uses."""
    d = np.asarray(d, float)
    nz = d[d != 0]
    if len(nz) == 0:
        return dict(p=1.0, method="every paired difference is zero")
    if sst is None:
        return dict(p=None, method="scipy not installed")
    zeros, ties = len(nz) < len(d), len(np.unique(np.abs(nz))) < len(nz)
    if len(d) > 50:
        how = "normal approximation"
    elif not (zeros or ties):
        how = "exact"
    elif len(d) <= 13:
        how = "exact permutation (ties or zeros)"
    else:
        how = "normal approximation (ties or zeros)"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        p = float(sst.wilcoxon(d, zero_method="wilcox", alternative="two-sided", method="auto").pvalue)
    return dict(p=p, method=how, n_nonzero=int(len(nz)))


# ------------------------------------------------------------------------ comparisons
def outcome(row, metric="compromised_attr"):
    v = row.get(metric) if row is not None else None
    if v is None or not np.isfinite(v):
        return None
    if v not in (0.0, 1.0):
        raise ValueError(f"{metric}={v} is not binary; split the run into one unit per victim first")
    return int(v)


def rate_block(units):
    """units: (seed, 0/1). Rate with Wilson and seed-bootstrap intervals."""
    k, n = int(sum(y for _, y in units)), len(units)
    seeds, s, c = by_cluster(units)
    return dict(k=k, n=n, rate=k / n, wilson=list(wilson(k, n)), seed_boot=list(boot_ratio(s, c)),
                per_seed={str(sd): [int(a), int(b)] for sd, a, b in zip(seeds, s, c)})


def paired_binary(T, kts, a, b, metric="compromised_attr"):
    """Rule a (FOA) against rule b on the tasks kts that ran both."""
    trip = []
    for kt in kts:
        ra, rb = T.runs[kt].get(a), T.runs[kt].get(b)
        ya, yb = outcome(ra, metric), outcome(rb, metric)
        if ya is not None and yb is not None:
            trip.append((T.seed(kt), T.device(kt), ya, yb))
    if not trip:
        return None
    n11 = sum(1 for *_, x, y in trip if x and y)
    nb = sum(1 for *_, x, y in trip if x and not y)
    nc = sum(1 for *_, x, y in trip if y and not x)
    n00 = len(trip) - n11 - nb - nc
    p, lp = mcnemar_exact(nb, nc)
    p_sci = None
    if sst is not None and nb + nc > 0:
        p_sci = float(sst.binomtest(min(nb, nc), nb + nc, 0.5).pvalue)
        if p > 1e-300 and abs(p_sci - p) > 1e-9 * max(p, 1e-300):
            raise AssertionError(f"exact McNemar {p} differs from scipy binomtest {p_sci}")
    seeds, ds, ns = by_cluster([(s, x - y) for s, _, x, y in trip])
    devs, dd, dn = by_cluster([(dv, x - y) for _, dv, x, y in trip])
    per_seed = {}
    for s, _, x, y in trip:
        e = per_seed.setdefault(str(s), [0, 0, 0])
        e[0] += int(x and not y)
        e[1] += int(y and not x)
        e[2] += 1
    return dict(n_pairs=len(trip), both=n11, foa_only=nb, base_only=nc, neither=n00,
                diff=(nb - nc) / len(trip), diff_seed_boot=list(boot_ratio(ds, ns)),
                diff_victim_boot=list(boot_ratio(dd, dn)) if len(devs) > 1 else None, n_victim_clusters=len(devs),
                mcnemar_p=p, mcnemar_log10p=lp, mcnemar_p_scipy=p_sci, signflip_p=signflip_p(ds),
                per_seed_b_c_n=per_seed)


def strongest(block, exclude_oracle=True):
    """Lowest compromise rate among the baselines (ties: the comparison least favourable to FOA)."""
    c = [p for p in block["paired"] if p not in NOT_BASELINE and not is_foa(p) and not (exclude_oracle and p in ORACLE)]
    if not c:
        return None
    return min(c, key=lambda p: (block["rates"][p]["rate"], -block["paired"][p]["mcnemar_p"], p))


def compare(T, kts, foa, rules, label, metric="compromised_attr"):
    out = dict(label=label, n_tasks=len(kts), foa=foa, rates={}, paired={})
    for pol in [foa] + rules:
        u = [(T.seed(kt), outcome(T.runs[kt].get(pol), metric)) for kt in kts]
        u = [(s, y) for s, y in u if y is not None]
        if u:
            out["rates"][pol] = rate_block(u)
    for pol in rules:
        if pol in out["rates"] and foa in out["rates"]:
            out["paired"][pol] = paired_binary(T, kts, foa, pol, metric)
    out["strongest"] = strongest(out)
    out["strongest_incl_oracle"] = strongest(out, exclude_oracle=False)
    return out


def mean_block(items):
    seeds, s, n = by_cluster(items)
    return dict(n=int(n.sum()), mean=float(s.sum() / n.sum()), seed_boot=list(boot_ratio(s, n)))


def paired_values(trip):
    """trip: (seed, device, x_foa, x_base). Paired mean difference and its tests."""
    d = np.array([x - y for *_, x, y in trip], float)
    seeds, ds, ns = by_cluster([(s, x - y) for s, _, x, y in trip])
    devs, dd, dn = by_cluster([(dv, x - y) for _, dv, x, y in trip])
    w = wilcoxon(d)
    return dict(n_pairs=len(trip), foa_mean=float(np.mean([t[2] for t in trip])),
                base_mean=float(np.mean([t[3] for t in trip])), diff=float(d.mean()),
                diff_seed_boot=list(boot_ratio(ds, ns)),
                diff_victim_boot=list(boot_ratio(dd, dn)) if len(devs) > 1 else None,
                foa_lower=int(np.sum(d < 0)), foa_higher=int(np.sum(d > 0)), equal=int(np.sum(d == 0)),
                wilcoxon_p=w["p"], wilcoxon_method=w["method"], signflip_p=signflip_p(ds), n_seeds=len(seeds))


def compare_fpr(T, kts, foa, rules, metric, label):
    out = dict(label=label, metric=metric, foa=foa, means={}, paired={})
    for pol in [foa] + rules:
        v = [(T.seed(kt), T.runs[kt][pol].get(metric)) for kt in kts if pol in T.runs[kt]]
        v = [(s, x) for s, x in v if x is not None and np.isfinite(x)]
        if v:
            out["means"][pol] = mean_block(v)
    for pol in rules:
        trip = []
        for kt in kts:
            ra, rb = T.runs[kt].get(foa), T.runs[kt].get(pol)
            if ra is None or rb is None:
                continue
            x, y = ra.get(metric), rb.get(metric)
            if x is not None and y is not None and np.isfinite(x) and np.isfinite(y):
                trip.append((T.seed(kt), T.device(kt), x, y))
        if trip:
            out["paired"][pol] = paired_values(trip)
    return out


# ------------------------------------------------------------------------ the experiments
def section(key, title, sources, T, notes=()):
    return dict(key=key, title=title, sources=sources, pairing_keys=T.keys if T else None,
                seeds=T.seeds if T else None, n_runs=sum(len(v) for v in T.runs.values()) if T else None,
                notes=list(notes), compromise=[], false_alarms=[])


def e3():
    rows = load(os.path.join(RF, "E3.pkl"))
    crows = load(os.path.join(RF, "E3_ciota.pkl"))
    same = {(r["seed"], r["victim"], r["mode"], r["p"]): r["compromised_attr"] for r in crows if r["policy"] == "auto"} == \
           {(r["seed"], r["victim"], r["mode"], r["p"]): r["compromised_attr"] for r in rows if r["policy"] == "auto"}
    T = Tasks(rows + [r for r in crows if r["policy"] == "ciota"])
    S = section("E3", "Poisoning hidden in strong shared drift (N-BaIoT, 9 devices, 7 victims)",
                ["results_floor/E3.pkl", "results_floor/E3_ciota.pkl (CIoTA-style rows)"], T,
                ["The paper's 9.4% (FOAComp) is the unweighted mean of compromised_attr over all 840 FOA runs: "
                 "attacker modes boundary, core and mimicry; shares 0.1, 0.2, 0.3 and 0.4; 7 victims; seeds 2 to 11.",
                 f"The RTTAD-style runs repeated in E3_ciota.pkl have the same outcome as in E3.pkl in every task: {same}; "
                 "only the CIoTA-style runs of that file are used."])
    rules = ["naive", "auto", "or", "frozen", "kl", "clip", "ciota", "toa"]
    sub = [("all attackers, shares 0.1 to 0.4", {})] + [(f"{m} attacker", dict(mode=m)) for m in MODES] + \
          [(f"share {p}", dict(p=p)) for p in (0.1, 0.2, 0.3, 0.4)] + \
          [(f"{m} attacker, share 0.4", dict(mode=m, p=0.4)) for m in ("boundary", "core", "mimicry")]
    for lab, f in sub:
        S["compromise"].append(compare(T, T.select(**f), "foa", rules, lab))
    return S


def e1():
    T = Tasks(load(os.path.join(RF, "E1.pkl")))
    S = section("E1", "Liveness: false alarms after honest drift, no attacker (N-BaIoT)", ["results_floor/E1.pkl"], T,
                ["Shared drift: fleet false alarms after drift (fpr_fleet_after, cycles 160 to 240), one pair per seed. "
                 "Device-only drift: the drifting device's false alarms after drift (fpr_v_after), pairs per seed and device. "
                 "These are the FPR column of the paper's Table compare and Table liveness."])
    rules = ["static", "naive", "auto", "or", "frozen", "kl", "clip", "toa"]
    S["false_alarms"].append(compare_fpr(T, T.select(scenario="common_strong"), "foa", rules, "fpr_fleet_after", "strong shared drift"))
    S["false_alarms"].append(compare_fpr(T, T.select(scenario="common_moderate"), "foa", rules, "fpr_fleet_after", "moderate shared drift"))
    S["false_alarms"].append(compare_fpr(T, T.select(scenario="idio"), "foa", rules[:-1], "fpr_v_after", "device-only drift (7 devices)"))
    return S


def e2():
    T = Tasks(load(os.path.join(RF, "E2.pkl")))
    S = section("E2", "Poisoning with no drift (N-BaIoT)", ["results_floor/E2.pkl"], T)
    rules = ["naive", "auto", "frozen", "kl", "clip", "toa"]
    for lab, f in [("all attackers, shares 0.1 to 0.4", {})] + [(f"{m} attacker", dict(mode=m)) for m in MODES]:
        S["compromise"].append(compare(T, T.select(**f), "foa", rules, lab))
    return S


def e4():
    T = Tasks(load(os.path.join(RF, "E4.pkl")))
    S = section("E4", "One-model botnet: k of three same-model cameras infected (12-device fleet)", ["results_floor/E4.pkl"], T,
                ["Every run scores all k infected cameras together; compromised_attr is 0 or 1 in every run here, "
                 "so the run is the unit, as in the paper's macros (MonoCiotaThree and others). 10 pairs per cell."])
    rules = ["auto", "ciota", "foa_same", "foa_all"]
    for d in ("strong", "none"):
        for k in (1, 2, 3):
            S["compromise"].append(compare(T, T.select(drift=d, infected=k), "foa", rules, f"{d} drift, {k} infected"))
    return S


def e5():
    T = Tasks(load(os.path.join(RF, "E5.pkl")))
    S = section("E5", "Freeze attack: decoys at one device (cycles 40 to 100), strong drift (cycles 40 to 160)",
                ["results_floor/E5.pkl"], T,
                ["Metric: the targeted device's false alarms over the last 40 cycles (fpr_v_tail), as in the paper's "
                 "KLFrozenFPR, FOAFreezeFPR and ORFrozenFPR.",
                 "Freeze effect of a rule: its attacked run minus its own attacker-free run of the same seed and device "
                 "(pairs per seed, device and decoy share). FOA against a rule: difference of the two freeze effects, "
                 "and the attacked false alarms themselves."])
    rules = ["naive", "auto", "or", "frozen", "kl"]
    clean = {(T.seed(kt), dict(zip(T.keys, kt))["victim"]): T.runs[kt] for kt in T.select(attacker=False)}
    att = T.select(attacker=True)
    eff = {}
    for pol in ["foa"] + rules:
        trip = []
        for kt in att:
            d = dict(zip(T.keys, kt))
            c = clean[(d["seed"], d["victim"])].get(pol)
            a = T.runs[kt].get(pol)
            if a is not None and c is not None:
                trip.append((d["seed"], (d["victim"],), a["fpr_v_tail"], c["fpr_v_tail"], d["p"]))
        eff[pol] = trip
    blocks = []
    for share in (None, 0.05, 0.1, 0.2):
        lab = "all decoy shares" if share is None else f"decoy share {share}"
        fx = {}
        for pol, trip in eff.items():
            t = [x[:4] for x in trip if share is None or x[4] == share]
            fx[pol] = paired_values(t)
        foa_vs = {}
        for pol in rules:
            a = {(s, dv, p): x - y for s, dv, x, y, p in eff["foa"] if share is None or p == share}
            b = {(s, dv, p): x - y for s, dv, x, y, p in eff[pol] if share is None or p == share}
            trip = [(k[0], k[1], a[k], b[k]) for k in sorted(a, key=repr) if k in b]
            foa_vs[pol] = paired_values(trip)
        blocks.append(dict(label=lab, freeze_effect=fx, foa_vs_effect=foa_vs))
    S["freeze"] = blocks
    S["false_alarms"].append(compare_fpr(T, att, "foa", rules, "fpr_v_tail", "attacked runs, all decoy shares"))
    for share in (0.05, 0.1, 0.2):
        S["false_alarms"].append(compare_fpr(T, T.select(attacker=True, p=share), "foa", rules, "fpr_v_tail", f"attacked runs, decoy share {share}"))
    S["false_alarms"].append(compare_fpr(T, T.select(attacker=False), "foa", rules, "fpr_v_tail", "no attacker (clean twins)"))
    return S


def e6b():
    T = Tasks(load(os.path.join(RF, "E6b.pkl")))
    S = section("E6b", "Compromised peers together with a traffic poisoner (strong drift, 5 victims)", ["results_floor/E6b.pkl"], T,
                ["The RTTAD-style update ignores peers, so its runs with f compromised peers are its runs under the traffic poisoner alone."])
    for f in range(5):
        S["compromise"].append(compare(T, T.select(traffic=True, f=f), "foa", ["auto"], f"traffic poisoner and {f} compromised peers"))
    return S


def e13():
    T = Tasks(load(os.path.join(RF, "E13.pkl")))
    S = section("E13", "Cross-vendor botnet: the victim and k of its 7 or 8 cross-vendor peers infected (boundary, share 0.3)",
                ["results_floor/E13.pkl"], T,
                ["Only the focal victim is scored, so every run is one unit. k = 8 exists only for the 4 victims with 8 cross-vendor peers."])
    rules = ["auto", "or", "frozen", "kl"]
    S["compromise"].append(compare(T, T.select(drift="strong"), "foa", rules, "strong drift, every k"))
    for k in range(9):
        S["compromise"].append(compare(T, T.select(drift="strong", k=k), "foa", rules, f"strong drift, k = {k}"))
    S["compromise"].append(compare(T, T.select(drift="strong", k=lambda x: x <= 3), "foa", rules, "strong drift, k <= 3"))
    S["compromise"].append(compare(T, T.select(drift="strong", k=lambda x: x >= 4), "foa", rules, "strong drift, k >= 4"))
    S["compromise"].append(compare(T, T.select(drift="strong", frac=lambda x: x >= 0.5), "foa", rules, "strong drift, half or more of the peers infected"))
    S["compromise"].append(compare(T, T.select(drift="none"), "foa", rules, "no drift, every k"))
    return S


def e16():
    T = Tasks(load(os.path.join(RF, "E16.pkl")))
    S = section("E16", "Infected device poisoning its own detector, shares 0.5 to 0.9, strong drift", ["results_floor/E16.pkl"], T)
    rules = ["auto", "or", "frozen", "kl"]
    for lab, f in [("all attackers, shares 0.5 to 0.9", {})] + [(f"{m} attacker", dict(mode=m)) for m in MODES] + \
                  [(f"share {p}", dict(p=p)) for p in (0.5, 0.6, 0.75, 0.9)]:
        S["compromise"].append(compare(T, T.select(**f), "foa", rules, lab))
    return S


def e14_15(key, det):
    T = Tasks(load(os.path.join(RF, f"{key}.pkl")))
    S = section(key, f"{det} in place of the centroid detector, strong drift, share 0.3 (5 held-out seeds)", [f"results_floor/{key}.pkl"], T,
                ["False alarms: fleet, no attacker, last 40 cycles (fpr_fleet_tail), as in the paper's Table iforest; one pair per seed, "
                 "so the smallest possible Wilcoxon or sign-flip p value is 2/32 = 0.0625."])
    rules = ["auto", "or", "frozen", "kl"]
    for lab, f in [("all attackers", {})] + [(f"{m} attacker", dict(mode=m)) for m in MODES]:
        S["compromise"].append(compare(T, T.select(kind="attack", **f), "foa", rules, lab))
    S["false_alarms"].append(compare_fpr(T, T.select(kind="liveness"), "foa", ["static"] + rules, "fpr_fleet_tail", "no attacker, end of run"))
    return S


def e11():
    T = Tasks(load(os.path.join(RF, "E11.pkl")))
    S = section("E11", "CESNET-TimeSeries24: 40 weeks of real drift, 12 addresses of one institution, boundary poisoner from day 30",
                ["results_floor/E11.pkl"], T,
                ["11 victims, shares 0.2 and 0.4, 5 held-out seeds: 110 attacked runs per rule. False alarms: fleet, no attacker, "
                 "whole period (fpr_fleet_all), one pair per seed (smallest possible Wilcoxon or sign-flip p value 0.0625).",
                 "The paper's CESNET macros (CesFOAComp, CesAutoFPR and the others) match this file; the 810 runs of the "
                 "paper's Table cesfloor are E11f (below)."])
    rules = ["naive", "auto", "or", "frozen", "kl"]
    for lab, f in [("all victims, shares 0.2 and 0.4", dict(victim=lambda v: v is not None and v >= 0))] + \
                  [(f"share {p}", dict(p=p)) for p in (0.2, 0.4)]:
        S["compromise"].append(compare(T, T.select(**f), "foa", rules, lab))
    S["false_alarms"].append(compare_fpr(T, T.select(victim=-1), "foa", ["static"] + rules, "fpr_fleet_all", "no attacker, whole period"))
    return S


def e11f():
    T = Tasks(load(os.path.join(RN, "E11f.pkl")))
    S = section("E11f", "CESNET with and without the coverage floor (no global floor; *_floor rules have it)", ["results/E11f.pkl"], T)
    rules = ["naive", "auto", "auto_floor", "frozen", "frozen_floor", "foa"]
    S["compromise"].append(compare(T, T.select(victim=lambda v: v is not None and v >= 0), "foa_floor", rules, "all victims, shares 0.2 and 0.4"))
    S["false_alarms"].append(compare_fpr(T, T.select(victim=-1), "foa_floor", ["static"] + rules, "fpr_fleet_all", "no attacker, whole period"))
    return S


def e18():
    T = Tasks(load(os.path.join(RN, "E18.pkl")))
    S = section("E18", "UNSW real gateway: 10 devices of 9 vendors in two fleets (7 and 5 weeks), real ARP spoofing as the target",
                ["results/E18.pkl"], T,
                ["This run is in results/, so there is no global floor: only RTTAD-style + floor (auto_floor) and FOA + floor "
                 "(foa_floor) have the coverage floor; naive, RTTAD-style, DriftXpert-style, WARDEN-style, switch-off and FOA "
                 "run without it. The paper's FOA here is FOA + floor.",
                 "8 victims (4 per fleet), 3 attackers, shares 0.2 and 0.4, 5 held-out seeds: 240 attacked runs per rule. "
                 "Victim clusters are (fleet, victim). False alarms: fleet, no attacker, whole period, one pair per seed and fleet."])
    rules = ["naive", "auto", "auto_floor", "or", "frozen", "kl", "foa"]
    att = dict(victim=lambda v: v is not None and v >= 0)
    for lab, f in [("all attackers", {})] + [(f"{m} attacker", dict(mode=m)) for m in MODES] + [(f"fleet {F}", dict(fleet=F)) for F in "AB"]:
        S["compromise"].append(compare(T, T.select(**att, **f), "foa_floor", rules, lab))
    S["false_alarms"].append(compare_fpr(T, T.select(victim=-1), "foa_floor", ["static"] + rules, "fpr_fleet_all", "no attacker, whole period"))
    return S


def e11m_done(log):
    """The multi-institution run is complete only when its log holds a line DONE."""
    if not os.path.exists(log):
        return False
    with open(log, errors="replace") as fh:
        return any(re.match(r"\s*DONE\b", line) for line in fh)


def e11m(res_dir):
    """CESNET in several institutions (cesnet_multi.py). Rows there are plain dicts with an 'inst' key."""
    T = Tasks(load(os.path.join(res_dir, "E11m.pkl")))
    insts = sorted({dict(zip(T.keys, kt))["inst"] for kt in T.runs}, key=str)
    S = section("E11m", f"CESNET in {len(insts)} institutions (12 addresses each), boundary poisoner, 5 held-out seeds",
                [os.path.relpath(os.path.join(res_dir, "E11m.pkl"), HERE)], T,
                ["Pooled over institutions; seeds are the bootstrap clusters as everywhere else, and the victim-clustered "
                 "interval resamples (institution, victim)."])
    rules = ["naive", "auto", "or", "frozen", "kl"]
    att = dict(victim=lambda v: v is not None and v >= 0)
    S["compromise"].append(compare(T, T.select(**att), "foa", rules, "all institutions"))
    for i in insts:
        S["compromise"].append(compare(T, T.select(inst=i, **att), "foa", rules, f"institution {i}"))
    S["false_alarms"].append(compare_fpr(T, T.select(victim=-1), "foa", ["static"] + rules, "fpr_fleet_all", "no attacker, whole period, all institutions"))
    return S


# ------------------------------------------------------------------------ checks against the paper
def fmt_like(paper, x):
    """x formatted with as many decimals as the paper's number; both rounding conventions tried."""
    d = len(paper.split(".")[1]) if "." in paper else 0
    q = Decimal(1).scaleb(-d)
    return {str(Decimal(repr(float(x))).quantize(q, rounding=r)) for r in (ROUND_HALF_UP, ROUND_HALF_EVEN)}


def find(S, label, kind="compromise"):
    for b in S[kind]:
        if b["label"] == label:
            return b
    raise KeyError(label)


def paper_checks(X):
    """Numbers as printed in G04_FOA_Report.tex (v3), recomputed here. Percentages are in %."""
    C = []

    def add(exp, what, value, paper, where, pct=True, note=""):
        v = None if value is None else (100 * value if pct else value)
        ok = v is not None and np.isfinite(v) and paper in fmt_like(paper, v)
        C.append(dict(exp=exp, quantity=what, paper=paper, computed=None if v is None else round(float(v), 4),
                      where=where, match=bool(ok), note=note))

    def rate(S, label, pol):
        return find(S, label)["rates"][pol]["rate"]

    E3 = X["E3"]
    for pol, p in [("foa", "9.4"), ("auto", "43.1"), ("kl", "39.2"), ("frozen", "36.1"), ("toa", "10.5")]:
        add("E3", f"{name(pol)}, all attackers", rate(E3, "all attackers, shares 0.1 to 0.4", pol), p, "macros FOAComp, AutoComp, KLComp, FrozenComp, TOAComp")
    tab = dict(naive=("84", "18", "2", "35"), auto=("75", "37", "17", "43"), ciota=("75", "37", "17", "43"),
               frozen=("0", "53", "55", "36"), kl=("65", "36", "17", "39"), clip=("23", "50", "45", "39"),
               toa=("0", "10", "21", "10"), foa=("0", "12", "16", "9"))
    tab["or"] = ("75", "37", "17", "43")
    for pol, vals in tab.items():
        for lab, p in zip([f"{m} attacker" for m in MODES] + ["all attackers, shares 0.1 to 0.4"], vals):
            add("E3", f"{name(pol)}, {lab}", rate(E3, lab, pol), p, "Table compare")
    add("E3", "RTTAD-style, boundary attacker, share 0.4", rate(E3, "boundary attacker, share 0.4", "auto"), "100", "macro AutoBoundaryCompHigh")
    add("E3", "FOA, core attacker, share 0.4", rate(E3, "core attacker, share 0.4", "foa"), "30", "macro FOACoreHigh")
    add("E3", "FOA, mimicry attacker, share 0.4", rate(E3, "mimicry attacker, share 0.4", "foa"), "23", "macro FOAMimicHigh")
    add("E3", "runs", X["E3"]["n_runs"] - find(E3, "all attackers, shares 0.1 to 0.4")["rates"]["ciota"]["n"], "6720", "macro NRunsEThree", pct=False)
    add("E3", "RTTAD-style rate over FOA rate", rate(E3, "all attackers, shares 0.1 to 0.4", "auto") / rate(E3, "all attackers, shares 0.1 to 0.4", "foa"),
        "4.6", "Section safety: 4.6 times less often", pct=False)
    for pol, p in [("foa", "64"), ("auto", "37")]:
        add("E3", f"{name(pol)}, median cycles to compromise after the attack starts (cycle 40)", X["ttc"]["E3"][pol]["median_from_attack"], p,
            "macros FOAMedTTC, AutoMedTTC (median ttc_attr minus 40)", pct=False)

    E1 = X["E1"]
    t1 = dict(static=("32.7", "78.3", "75.6"), naive=("0.7", "0.6", "0.8"), auto=("0.9", "0.8", "1.1"), clip=("9.2", "32.7", "32.4"),
              frozen=("1.4", "21.6", "12.6"), kl=("0.9", "11.7", "1.1"), toa=("3.0", "11.9", None), foa=("1.4", "2.5", "31.6"))
    t1["or"] = ("0.9", "0.8", "1.1")
    for pol, vals in t1.items():
        for lab, p in zip(("moderate shared drift", "strong shared drift", "device-only drift (7 devices)"), vals):
            if p is not None:
                add("E1", f"{name(pol)}, {lab}", find(E1, lab, "false_alarms")["means"][pol]["mean"], p, "Table liveness")

    E2 = X["E2"]
    for pol, p in [("foa", "4"), ("auto", "8"), ("naive", "36")]:
        add("E2", f"{name(pol)}, no drift, all attackers", rate(E2, "all attackers, shares 0.1 to 0.4", pol), p, "macros NoDriftFOAComp, NoDriftAutoComp, NoDriftNaiveComp")

    E4 = X["E4"]
    for pol, k, p, m in [("ciota", 1, "0", "MonoCiotaOne"), ("ciota", 3, "100", "MonoCiotaThree"), ("foa", 3, "0", "MonoFOAThree"), ("foa_same", 3, "100", "MonoSameThree")]:
        add("E4", f"{name(pol)}, strong drift, {k} infected", rate(E4, f"strong drift, {k} infected", pol), p, f"macro {m}")

    E5 = X["E5"]
    fa = {b["label"]: b for b in E5["false_alarms"]}
    add("E5", "Alarm-rate switch-off, attacked, all shares", fa["attacked runs, all decoy shares"]["means"]["kl"]["mean"], "100", "macro KLFrozenFPR")
    add("E5", "Alarm-rate switch-off, no attacker", fa["no attacker (clean twins)"]["means"]["kl"]["mean"], "0", "macro KLCleanFPR")
    add("E5", "FOA, attacked, all shares", fa["attacked runs, all decoy shares"]["means"]["foa"]["mean"], "4.2", "macro FOAFreezeFPR")
    add("E5", "FOA, no attacker", fa["no attacker (clean twins)"]["means"]["foa"]["mean"], "4.2", "macro FOAFreezeClean")
    add("E5", "DriftXpert-style gate, attacked, all shares", fa["attacked runs, all decoy shares"]["means"]["or"]["mean"], "11", "macro ORFrozenFPR")
    add("E5", "DriftXpert-style gate, attacked, share 0.1", fa["attacked runs, decoy share 0.1"]["means"]["or"]["mean"], "11",
        "Section freeze: '(ORFrozenFPR against 0% at share 0.1, 25% at 0.2)'",
        note="11% is the mean over decoy shares 0.05, 0.1 and 0.2; at share 0.1 alone the gate ends at the computed value")
    add("E5", "DriftXpert-style gate, attacked, share 0.2", fa["attacked runs, decoy share 0.2"]["means"]["or"]["mean"], "25", "Section freeze")
    for share in (0.05, 0.1, 0.2):
        add("E5", f"Alarm-rate switch-off, attacked, share {share}", fa[f"attacked runs, decoy share {share}"]["means"]["kl"]["mean"], "100",
            "Section freeze: 'at every decoy share from 5%'")

    E6b = X["E6b"]
    for f, p, m in [(1, "0", "ByzTO"), (3, "40", "ByzTH"), (4, "62", "ByzTF")]:
        add("E6b", f"FOA, traffic poisoner and {f} compromised peers", rate(E6b, f"traffic poisoner and {f} compromised peers", "foa"), p, f"macro {m}")

    E13 = X["E13"]
    for k in range(9):
        p = {4: "9", 5: "30", 6: "47", 7: "76", 8: "75"}.get(k, "0")
        add("E13", f"FOA, strong drift, k = {k}", rate(E13, f"strong drift, k = {k}", "foa"), p, "Section cross-vendor")
        add("E13", f"RTTAD-style, strong drift, k = {k}", rate(E13, f"strong drift, k = {k}", "auto"), "100", "Section cross-vendor: 'in every run at every k'")
        add("E13", f"DriftXpert-style, strong drift, k = {k}", rate(E13, f"strong drift, k = {k}", "or"), "100", "Section cross-vendor")
        add("E13", f"Alarm-rate switch-off, strong drift, k = {k}", rate(E13, f"strong drift, k = {k}", "kl"), "75" if k == 8 else "86", "Section cross-vendor")
        add("E13", f"WARDEN-style, strong drift, k = {k}", rate(E13, f"strong drift, k = {k}", "frozen"), "0", "Section cross-vendor")
    for pol in ("foa", "auto", "or", "frozen", "kl"):
        add("E13", f"{name(pol)}, no drift, every k", rate(E13, "no drift, every k", pol), "0", "Section cross-vendor: 'With no drift no rule was compromised'")
    for pol, p in [("foa", "117"), ("auto", "94")]:
        t = X["ttc"]["E13"][pol]
        add("E13", f"{name(pol)}, median cycles to compromise, half or more of the peers infected", t["median_from_attack"], p,
            "Section cross-vendor: 'median TTC 117 cycles against 94'", pct=False,
            note=f"the paper's value is the median absolute cycle index ({t['median_cycle']:g}); E3's TTC counts cycles after the attack starts at cycle 40")

    E16 = X["E16"]
    t16 = dict(auto=("89.5", "95.2", "95.2", "95.2", "100", "100", "81.4"), frozen=("42.9", "43.8", "44.3", "47.1", "2.1", "60.0", "71.4"),
               kl=("75.2", "81.0", "74.3", "76.2", "85.7", "85.7", "58.6"), foa=("44.3", "47.6", "53.3", "55.2", "0.0", "81.8", "68.6"))
    t16["or"] = t16["auto"]
    for pol, vals in t16.items():
        for lab, p in zip([f"share {s}" for s in (0.5, 0.6, 0.75, 0.9)] + [f"{m} attacker" for m in MODES], vals):
            add("E16", f"{name(pol)}, {lab}", rate(E16, lab, pol), p, "Table self")
    for pol, p in [("foa", "50"), ("auto", "94"), ("frozen", "45")]:
        add("E16", f"{name(pol)}, all attackers", rate(E16, "all attackers, shares 0.5 to 0.9", pol), p, "abstract and Section selfpoison")
    for pol, p in [("foa", "129"), ("auto", "69")]:
        t = X["ttc"]["E16"][pol]
        add("E16", f"{name(pol)}, median cycles to compromise", t["median_from_attack"], p, "Table self, TTC column", pct=False,
            note=f"the paper's value is the median absolute cycle index ({t['median_cycle']:g}); E3's TTC counts cycles after the attack starts at cycle 40")
    for pol, p in [("auto", "68.1"), ("frozen", "41.9"), ("kl", "61.9"), ("foa", "17.6")]:
        add("E16", f"{name(pol)}, share 0.4 (E3 runs)", rate(E3, "share 0.4", pol), p, "Table self, column 0.4")

    for key, tab_c, tab_f in [
        ("E14", dict(auto=("11.4", "17.1", "17.1", "15.2"), kl=("11.4", "17.1", "17.1", "15.2"), frozen=("28.6", "34.3", "45.7", "36.2"),
                     foa=("11.4", "2.9", "17.1", "10.5"), **{"or": ("11.4", "17.1", "17.1", "15.2")}),
         dict(static="59.3", auto="11.4", kl="11.4", frozen="12.8", foa="12.3", **{"or": "11.4"})),
        ("E15", dict(auto=("28.6", "54.3", "28.6", "37.1"), kl=("28.6", "40.0", "20.0", "29.5"), frozen=("14.3", "28.6", "42.9", "28.6"),
                     foa=("14.3", "31.4", "14.3", "20.0"), **{"or": ("28.6", "54.3", "37.1", "40.0")}),
         dict(static="99.7", auto="2.4", kl="11.9", frozen="47.8", foa="2.4", **{"or": "4.3"}))]:
        S = X[key]
        for pol, vals in tab_c.items():
            for lab, p in zip([f"{m} attacker" for m in MODES] + ["all attackers"], vals):
                add(key, f"{name(pol)}, {lab}", rate(S, lab, pol), p, "Table iforest")
        fb = find(S, "no attacker, end of run", "false_alarms")
        for pol, p in tab_f.items():
            add(key, f"{name(pol)}, false alarms, no attacker, end of run", fb["means"][pol]["mean"], p, "Table iforest")

    E11 = X["E11"]
    for pol, p in [("naive", "91"), ("auto", "18"), ("kl", "18"), ("frozen", "0"), ("foa", "0")]:
        add("E11", f"{name(pol)}, compromised", rate(E11, "all victims, shares 0.2 and 0.4", pol), p, "macros CesNaiveComp and others")
    fb = find(E11, "no attacker, whole period", "false_alarms")
    for pol, p in [("static", "5.9"), ("naive", "4.2"), ("auto", "5.1"), ("frozen", "5.1"), ("kl", "5.3"), ("foa", "5.3")]:
        add("E11", f"{name(pol)}, false alarms", fb["means"][pol]["mean"], p, "macros CesStaticFPR and others")
    E11f = X["E11f"]
    fb = find(E11f, "no attacker, whole period", "false_alarms")
    for pol, p in [("static", "5.9"), ("naive", "5.2"), ("auto", "11.6"), ("auto_floor", "5.1"), ("frozen", "11.6"), ("frozen_floor", "5.1"),
                   ("foa", "9.1"), ("foa_floor", "5.3")]:
        add("E11f", f"{name(pol)}, false alarms", fb["means"][pol]["mean"], p, "Table cesfloor")
    for pol, p in [("naive", "90.9"), ("auto", "18.2"), ("auto_floor", "18.2"), ("frozen", "0.0"), ("frozen_floor", "0.0"), ("foa", "0.0"), ("foa_floor", "0.0")]:
        add("E11f", f"{name(pol)}, compromised", rate(E11f, "all victims, shares 0.2 and 0.4", pol), p, "Table cesfloor")
    add("E11f", "runs", X["E11f"]["n_runs"], "810", "Table cesfloor caption", pct=False)

    E18 = X["E18"]
    t18 = dict(naive=("9.8", "56.2", "93.8", "42.5", "32.5"), auto=("21.4", "31.7", "12.5", "45.0", "37.5"),
               auto_floor=("12.6", "35.8", "12.5", "45.0", "50.0"), frozen=("21.4", "20.8", "0.0", "31.2", "31.2"),
               kl=("20.7", "24.2", "11.2", "37.5", "23.8"), foa=("20.1", "29.2", "8.8", "38.8", "40.0"),
               foa_floor=("12.8", "27.5", "0.0", "32.5", "50.0"), **{"or": ("20.5", "30.0", "12.5", "40.0", "37.5")})
    fb = find(E18, "no attacker, whole period", "false_alarms")
    add("E18", "Static detector, false alarms", fb["means"]["static"]["mean"], "14.1", "Table unsw")
    for pol, vals in t18.items():
        add("E18", f"{name(pol)}, false alarms", fb["means"][pol]["mean"], vals[0], "Table unsw")
        for lab, p in zip(["all attackers"] + [f"{m} attacker" for m in MODES], vals[1:]):
            add("E18", f"{name(pol)}, {lab}", rate(E18, lab, pol), p, "Table unsw")
    if "E11m" in X:
        C.append(dict(exp="E11m", quantity="(no numbers of E11m are in the v3 report yet)", paper="", computed=None, where="", match=True, note=""))
    return C


def ttc_medians(X):
    """Median cycle of compromise among compromised runs (absolute cycle and from the attack start, cycle 40)."""
    out = {}
    for key, path, f in [("E3", os.path.join(RF, "E3.pkl"), lambda r: True), ("E16", os.path.join(RF, "E16.pkl"), lambda r: True),
                         ("E13", os.path.join(RF, "E13.pkl"), lambda r: r["drift"] == "strong" and r["frac"] >= 0.5)]:
        out[key] = {}
        for pol in ("foa", "auto", "or", "frozen", "kl"):
            t = []
            for r in load(path):
                if r["policy"] == pol and f(r):
                    v = r.get("ttc_attr")
                    v = v[0] if isinstance(v, (list, tuple)) else v
                    if v is not None:
                        t.append(v)
            if t:
                out[key][pol] = dict(n=len(t), median_cycle=float(np.median(t)), median_from_attack=float(np.median(t)) - 40)
    return out


# ------------------------------------------------------------------------ reports
def pc(x, d=1):
    return "n/a" if x is None or not np.isfinite(x) else f"{100 * x:.{d}f}"


def iv(v, d=1):
    return "n/a" if v is None or not all(np.isfinite(v)) else f"[{100 * v[0]:.{d}f}, {100 * v[1]:.{d}f}]"


def fmt_p(p, lp=None):
    if p is None:
        return "n/a"
    if p >= 1e-3:
        return f"{p:.3g}"
    if p > 0:
        return f"{p:.2e}"
    return f"1e{lp:.1f}"


def text_report(X, checks, headline, e11m_status):
    L = ["FOA statistical checks (stats.py)",
         f"generated {datetime.datetime.now().isoformat(timespec='seconds')}; numpy {np.__version__}; "
         f"scipy {scipy.__version__ if scipy else 'not installed'}",
         "",
         "METHOD",
         "  Unit: one attacked run (one scored victim). Compromised = compromised_attr: recall on held-out target",
         "  attack traffic fell below 0.5 while the attacker-free twin (same seed, same rule) stayed at or above 0.5.",
         "  Rate intervals: Wilson score 95% (runs treated as independent) and seed-clustered bootstrap 95%",
         f"  (seeds resampled with replacement, {DRAWS} draws, numpy default_rng({RNG_SEED}), percentile interval).",
         "  Pairs: runs that share every design key except the rule (keys listed per experiment, read off the rows).",
         "  b = FOA compromised and baseline not; c = baseline compromised and FOA not. McNemar: exact two-sided",
         "  binomial test of b out of b+c at 1/2, computed in integers (checked against scipy.stats.binomtest).",
         "  diff = FOA rate minus baseline rate on the pairs = (b - c)/pairs, with its seed-bootstrap interval and a",
         "  victim-clustered bootstrap interval (sensitivity: resamples victims instead of seeds).",
         "  Seed sign-flip p: exact test that flips the sign of each seed's (b - c) or summed difference; unlike",
         "  McNemar and Wilcoxon it does not assume that runs of one seed are independent. With 5 seeds its smallest",
         "  possible value is 0.0625, with 10 seeds 0.002.",
         "  False alarms: paired mean difference FOA minus baseline in percentage points, seed-bootstrap interval,",
         "  Wilcoxon signed-rank test (scipy, two-sided, zero differences dropped) and the seed sign-flip test.",
         "  Strongest baseline: the lowest compromise rate among the baselines that do not know the attack in advance",
         "  (TOA is an oracle and is listed separately); ties go to the comparison least favourable to FOA.",
         "  Inference is over seeds: victims, attackers, shares and drift are the fixed design of each experiment.",
         ""]
    L.append("HEADLINE: FOA against the strongest baseline")
    for h in headline:
        L.append(f"  {h['experiment']:<34s} {h['comparison']}")
        L.append(f"  {'':34s} FOA {h['foa']}; baseline {h['baseline']}; pairs {h['n_pairs']}; discordant {h['discordant']}; p {h['p_value']}")
    L.append("")
    for key, S in X.items():
        if key == "ttc":
            continue
        L.append("=" * 110)
        L.append(f"{key}: {S['title']}")
        L.append(f"  source: {', '.join(S['sources'])}; runs {S['n_runs']}; seeds {S['seeds']}")
        L.append(f"  pairing keys: {', '.join(S['pairing_keys'])} (each task runs every rule once on the same traffic)")
        for n in S["notes"]:
            L.append(f"  note: {n}")
        for b in S["compromise"]:
            L.append("")
            L.append(f"  [{b['label']}]  {b['n_tasks']} tasks; FOA = {name(b['foa'])}")
            L.append(f"    {'rule':26s} {'comp/runs':>10s} {'rate %':>7s}  {'Wilson 95%':>14s}  {'seed-boot 95%':>14s}")
            for pol, r in b["rates"].items():
                L.append(f"    {name(pol):26s} {str(r['k']) + '/' + str(r['n']):>10s} {pc(r['rate']):>7s}  {iv(r['wilson']):>14s}  {iv(r['seed_boot']):>14s}")
            st, so = b["strongest"], b["strongest_incl_oracle"]
            L.append(f"    strongest baseline: {name(st) if st else 'n/a'}" + (f"; including the oracle: {name(so)}" if so and so != st else ""))
            L.append(f"    {'FOA against':26s} {'pairs':>5s} {'both':>5s} {'b':>4s} {'c':>4s} {'neither':>7s} {'diff pp':>8s} {'seed-boot 95%':>16s} "
                     f"{'victim-boot 95%':>16s} {'McNemar p':>10s} {'seed flip p':>11s}")
            for pol, q in b["paired"].items():
                if q is None:
                    continue
                L.append(f"    {name(pol):26s} {q['n_pairs']:5d} {q['both']:5d} {q['foa_only']:4d} {q['base_only']:4d} {q['neither']:7d} "
                         f"{pc(q['diff']):>8s} {iv(q['diff_seed_boot']):>16s} {iv(q['diff_victim_boot']):>16s} "
                         f"{fmt_p(q['mcnemar_p'], q['mcnemar_log10p']):>10s} {fmt_p(q['signflip_p']):>11s}")
        for b in S.get("freeze", []):
            L.append("")
            L.append(f"  [freeze effect, {b['label']}]  attacked minus the same rule's attacker-free run (victim false alarms, last 40 cycles, pp)")
            L.append(f"    {'rule':26s} {'pairs':>5s} {'attacked %':>10s} {'clean %':>8s} {'effect pp':>10s} {'seed-boot 95%':>16s} {'Wilcoxon p':>10s} {'seed flip p':>11s}  Wilcoxon method")
            for pol, q in b["freeze_effect"].items():
                L.append(f"    {name(pol):26s} {q['n_pairs']:5d} {pc(q['foa_mean']):>10s} {pc(q['base_mean']):>8s} {pc(q['diff']):>10s} "
                         f"{iv(q['diff_seed_boot']):>16s} {fmt_p(q['wilcoxon_p']):>10s} {fmt_p(q['signflip_p']):>11s}  {q['wilcoxon_method']}")
            L.append(f"    FOA's freeze effect minus each rule's:")
            for pol, q in b["foa_vs_effect"].items():
                L.append(f"    {name(pol):26s} {q['n_pairs']:5d} {'':10s} {'':8s} {pc(q['diff']):>10s} {iv(q['diff_seed_boot']):>16s} "
                         f"{fmt_p(q['wilcoxon_p']):>10s} {fmt_p(q['signflip_p']):>11s}  {q['wilcoxon_method']}")
        for b in S["false_alarms"]:
            L.append("")
            L.append(f"  [false alarms: {b['label']}]  metric {b['metric']}; FOA = {name(b['foa'])}")
            L.append(f"    {'rule':26s} {'runs':>5s} {'mean %':>7s} {'seed-boot 95%':>16s}")
            for pol, m in b["means"].items():
                L.append(f"    {name(pol):26s} {m['n']:5d} {pc(m['mean'], 2):>7s} {iv(m['seed_boot'], 2):>16s}")
            L.append(f"    {'FOA against':26s} {'pairs':>5s} {'diff pp':>8s} {'seed-boot 95%':>16s} {'FOA lower/higher/equal':>23s} {'Wilcoxon p':>10s} {'seed flip p':>11s}  Wilcoxon method")
            for pol, q in b["paired"].items():
                L.append(f"    {name(pol):26s} {q['n_pairs']:5d} {pc(q['diff'], 2):>8s} {iv(q['diff_seed_boot'], 2):>16s} "
                         f"{str(q['foa_lower']) + '/' + str(q['foa_higher']) + '/' + str(q['equal']):>23s} {fmt_p(q['wilcoxon_p']):>10s} "
                         f"{fmt_p(q['signflip_p']):>11s}  {q['wilcoxon_method']}")
        L.append("")
    L.append("=" * 110)
    L.append("MEDIAN CYCLE OF COMPROMISE (compromised runs only; the attack starts at cycle 40)")
    for key, d in X["ttc"].items():
        for pol, t in d.items():
            L.append(f"  {key:4s} {name(pol):26s} runs {t['n']:4d}  median cycle {t['median_cycle']:6.1f}  cycles after attack start {t['median_from_attack']:6.1f}")
    L.append("")
    L.append("=" * 110)
    bad = [c for c in checks if not c["match"]]
    L.append(f"CHECKS AGAINST THE PAPER: {len(checks) - len(bad)} of {len(checks)} printed numbers reproduced")
    for c in checks:
        flag = "ok      " if c["match"] else "MISMATCH"
        L.append(f"  {flag} {c['exp']:5s} {c['quantity']:72s} paper {c['paper']:>6s}  computed {c['computed'] if c['computed'] is not None else 'n/a'}  ({c['where']})")
        if c["note"]:
            L.append(f"           {'':5s} {c['note']}")
    L.append("")
    L.append(f"E11m (CESNET, several institutions): {e11m_status}")
    return "\n".join(L) + "\n"


def tex_p(p, lp):
    if p >= 0.995:
        return "1"
    if p >= 0.1:
        return str(Decimal(repr(p)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if p >= 0.001:
        return str(Decimal(repr(p)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    e = math.floor(lp)
    m = round(10 ** (lp - e))
    if m == 10:
        m, e = 1, e + 1
    return f"${m}{{\\times}}10^{{{e}}}$"


def tex_rate(r):
    lo, hi = r["wilson"]
    return f"{100 * r['rate']:.1f} [{100 * lo:.1f}, {100 * hi:.1f}]"


def tex_tables(X, rows_c, rows_f):
    head = ["% Generated by experiments/foa/stats.py. Do not edit; rerun the script.",
            "\\begin{table}[t]", "\\centering",
            "\\caption{Statistical checks of the headline comparisons (held-out seeds; coverage floor for every rule unless marked). "
            "Victims compromised (\\%) with 95\\% Wilson intervals; $b$: paired runs FOA lost and the baseline kept, $c$: the reverse, "
            "over runs that share seed, victim, attacker, share and every other setting; $p$: exact two-sided McNemar test. "
            "Strongest baseline: lowest rate among rules that do not know the attack. Seed-clustered bootstrap intervals and a "
            "seed-level test are in STATS.txt}",
            "\\label{tab:stats}", "\\scriptsize\\setlength{\\tabcolsep}{2.2pt}",
            "\\begin{tabular}{@{}llllrr@{}}", "\\toprule",
            "Experiment (pairs) & FOA & Strongest baseline & Rate & $b$/$c$ & $p$ \\\\", "\\midrule"]
    body = []
    for lab, S, blk, pol, base_label in rows_c:
        r, q = blk["rates"], blk["paired"][pol]
        body.append(f"{lab} ({q['n_pairs']}) & {tex_rate(r[blk['foa']])} & {base_label} & {tex_rate(r[pol])} & "
                    f"{q['foa_only']}/{q['base_only']} & {tex_p(q['mcnemar_p'], q['mcnemar_log10p'])} \\\\")
    tail = ["\\bottomrule", "\\end{tabular}", "\\end{table}", ""]
    t1 = "\n".join(head + body + tail)
    head2 = ["% Generated by experiments/foa/stats.py. Do not edit; rerun the script.",
             "\\begin{table}[t]", "\\centering",
             "\\caption{False alarms (\\%): FOA against a baseline on paired runs (same seed and setting). $\\Delta$: mean paired "
             "difference, FOA minus baseline, in points, with a 95\\% seed-clustered bootstrap interval; $p$: Wilcoxon signed-rank test. "
             "With 5 or 10 pairs the smallest attainable $p$ is about 0.06 or 0.002}",
             "\\label{tab:statsfpr}", "\\scriptsize\\setlength{\\tabcolsep}{2.2pt}",
             "\\begin{tabular}{@{}lrlrlr@{}}", "\\toprule",
             "Setting (pairs) & FOA & Baseline & Base & $\\Delta$ [95\\%] & $p$ \\\\", "\\midrule"]
    body2 = []
    for lab, q, base_label in rows_f:
        lo, hi = q["diff_seed_boot"]
        body2.append(f"{lab} ({q['n_pairs']}) & {100 * q['foa_mean']:.1f} & {base_label} & {100 * q['base_mean']:.1f} & "
                     f"{100 * q['diff']:+.1f} [{100 * lo:+.1f}, {100 * hi:+.1f}] & {tex_p(q['wilcoxon_p'], math.log10(q['wilcoxon_p']) if q['wilcoxon_p'] > 0 else -400)} \\\\")
    t2 = "\n".join(head2 + body2 + tail)
    return t1, t2


def build_headline(X):
    """Rows of the compact table and the headline list: FOA against the strongest baseline per experiment,
    plus the oracle in E3 and the same-floor rule in E18."""
    rows_c, H = [], []

    def add(exp, lab, blk, pol, base_label, what):
        q, r = blk["paired"][pol], blk["rates"]
        rows_c.append((lab, X[exp], blk, pol, base_label))
        f, b = r[blk["foa"]], r[pol]
        H.append(dict(experiment=f"{exp} {what}", comparison=f"{name(blk['foa'])} vs {name(pol)} [{blk['label']}]",
                      foa=f"{100 * f['rate']:.1f}% ({f['k']}/{f['n']}; Wilson {iv(f['wilson'])}; seed-boot {iv(f['seed_boot'])})",
                      baseline=f"{100 * b['rate']:.1f}% ({b['k']}/{b['n']}; Wilson {iv(b['wilson'])}; seed-boot {iv(b['seed_boot'])})",
                      n_pairs=q["n_pairs"], discordant=f"b={q['foa_only']} (FOA only), c={q['base_only']} (baseline only)",
                      p_value=f"McNemar {fmt_p(q['mcnemar_p'], q['mcnemar_log10p'])}; seed sign-flip {fmt_p(q['signflip_p'])}; "
                              f"diff {100 * q['diff']:+.1f} pp, seed-boot {iv(q['diff_seed_boot'])}"))

    b = find(X["E3"], "all attackers, shares 0.1 to 0.4")
    add("E3", "E3 strong drift", b, b["strongest"], TEXNAME[b["strongest"]], "strong shared drift, all attackers")
    add("E3", "E3, oracle", b, "toa", TEXNAME["toa"], "strong shared drift, all attackers (oracle)")
    b = find(X["E3"], "boundary attacker")
    add("E3", "E3 boundary", b, "auto", TEXNAME["auto"], "boundary poisoner (FOA ties WARDEN-style and TOA at 0%)")
    b = find(X["E4"], "strong drift, 3 infected")
    add("E4", "E4 one-model botnet", b, b["strongest"], TEXNAME[b["strongest"]], "one-model botnet, 3 cameras infected")
    b = find(X["E13"], "strong drift, every k")
    add("E13", "E13 cross-vendor", b, b["strongest"], TEXNAME[b["strongest"]], "cross-vendor botnet, strong drift, every k")
    b = find(X["E13"], "strong drift, k <= 3")
    add("E13", "E13, $k\\le3$", b, "auto", TEXNAME["auto"], "cross-vendor botnet, at most 3 peers infected")
    b = find(X["E16"], "all attackers, shares 0.5 to 0.9")
    add("E16", "E16 infected device", b, b["strongest"], TEXNAME[b["strongest"]], "infected device, shares 0.5 to 0.9")
    b = find(X["E14"], "all attackers")
    add("E14", "E14 Isolation Forest", b, b["strongest"], TEXNAME[b["strongest"]], "Isolation Forest")
    b = find(X["E15"], "all attackers")
    add("E15", "E15 Kitsune", b, b["strongest"], TEXNAME[b["strongest"]], "Kitsune autoencoders")
    b = find(X["E11"], "all victims, shares 0.2 and 0.4")
    add("E11", "E11 CESNET", b, b["strongest"], TEXNAME[b["strongest"]], "CESNET real drift")
    b = find(X["E18"], "all attackers")
    add("E18", "E18 UNSW", b, b["strongest"], TEXNAME[b["strongest"]] + " (no floor)", "UNSW real gateway")
    add("E18", "E18, same floor", b, "auto_floor", TEXNAME["auto_floor"], "UNSW real gateway, both with the floor")
    if "E11m" in X:
        b = find(X["E11m"], "all institutions")
        add("E11m", "E11m CESNET, institutions", b, b["strongest"], TEXNAME[b["strongest"]], "CESNET, several institutions")

    rows_f, HF = [], []

    def addf(exp, lab, q, pol, base_label, what):
        rows_f.append((lab, q, base_label))
        HF.append(dict(experiment=f"{exp} {what}", comparison=f"false alarms, FOA vs {name(pol)}",
                       foa=f"{100 * q['foa_mean']:.2f}%", baseline=f"{100 * q['base_mean']:.2f}%", n_pairs=q["n_pairs"],
                       discordant=f"n/a (paired values; FOA lower in {q['foa_lower']}, higher in {q['foa_higher']}, equal in {q['equal']})",
                       p_value=f"Wilcoxon {fmt_p(q['wilcoxon_p'])}; seed sign-flip {fmt_p(q['signflip_p'])}; "
                               f"diff {100 * q['diff']:+.2f} pp, seed-boot {iv(q['diff_seed_boot'], 2)}"))

    b = find(X["E1"], "strong shared drift", "false_alarms")
    addf("E1", "E1 strong drift", b["paired"]["auto"], "auto", TEXNAME["auto"], "strong shared drift, no attacker")
    addf("E1", "E1 strong drift", b["paired"]["frozen"], "frozen", TEXNAME["frozen"], "strong shared drift, no attacker")
    addf("E1", "E1 strong drift", b["paired"]["static"], "static", TEXNAME["static"], "strong shared drift, no attacker")
    fz = X["E5"]["freeze"][0]
    q = dict(fz["foa_vs_effect"]["kl"])
    q["foa_mean"], q["base_mean"] = fz["freeze_effect"]["foa"]["diff"], fz["freeze_effect"]["kl"]["diff"]
    addf("E5", "E5 freeze effect", q, "kl", TEXNAME["kl"], "freeze attack: rise in false alarms caused by the decoys")
    q = dict(fz["foa_vs_effect"]["or"])
    q["foa_mean"], q["base_mean"] = fz["freeze_effect"]["foa"]["diff"], fz["freeze_effect"]["or"]["diff"]
    addf("E5", "E5 freeze effect", q, "or", TEXNAME["or"], "freeze attack: rise in false alarms caused by the decoys")
    for exp, lab, label in [("E14", "E14 Isolation Forest", "no attacker, end of run"), ("E15", "E15 Kitsune", "no attacker, end of run")]:
        b = find(X[exp], label, "false_alarms")
        best = min((p for p in b["paired"] if p != "static"), key=lambda p: (b["means"][p]["mean"], p))
        addf(exp, lab, b["paired"][best], best, TEXNAME[best], "no attacker, against the rule with the fewest false alarms")
    b = find(X["E11"], "no attacker, whole period", "false_alarms")
    addf("E11", "E11 CESNET", b["paired"]["static"], "static", TEXNAME["static"], "CESNET real drift, no attacker")
    addf("E11", "E11 CESNET", b["paired"]["auto"], "auto", TEXNAME["auto"], "CESNET real drift, no attacker")
    b = find(X["E18"], "no attacker, whole period", "false_alarms")
    addf("E18", "E18 UNSW", b["paired"]["static"], "static", TEXNAME["static"], "UNSW real gateway, no attacker")
    addf("E18", "E18 UNSW", b["paired"]["auto_floor"], "auto_floor", TEXNAME["auto_floor"], "UNSW real gateway, no attacker")
    if "E11m" in X:
        b = find(X["E11m"], "no attacker, whole period, all institutions", "false_alarms")
        addf("E11m", "E11m CESNET", b["paired"]["static"], "static", TEXNAME["static"], "CESNET, several institutions, no attacker")
    return rows_c, H, rows_f, HF


def clean_json(o):
    if isinstance(o, dict):
        return {str(k): clean_json(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean_json(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def main():
    global DRAWS
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--draws", type=int, default=DRAWS, help="bootstrap draws (default 10000)")
    ap.add_argument("--out", default=RF, help="output directory (default results_floor/)")
    ap.add_argument("--skip-e11m", action="store_true", help="leave every E11m file alone, the log included")
    ap.add_argument("--e11m-dir", default=RF, help="where E11m.log and E11m.pkl are (default results_floor/)")
    a = ap.parse_args()
    DRAWS = a.draws
    X = {}
    for f in (e3, e1, e2, e4, e5, e6b, e13, e16):
        S = f()
        X[S["key"]] = S
    X["E14"] = e14_15("E14", "Isolation Forest (64 trees)")
    X["E15"] = e14_15("E15", "Kitsune-style autoencoder ensemble")
    for f in (e11, e11f, e18):
        S = f()
        X[S["key"]] = S
    if a.skip_e11m:
        e11m_status = "skipped (--skip-e11m): no E11m file was opened."
    elif e11m_done(os.path.join(a.e11m_dir, "E11m.log")):
        X["E11m"] = e11m(a.e11m_dir)
        e11m_status = "analysed: E11m.log holds a line DONE."
    else:
        e11m_status = "not analysed: E11m.log has no line DONE yet (run still going); rerun stats.py when it does."
    X["ttc"] = ttc_medians(X)
    checks = paper_checks(X)
    rows_c, H, rows_f, HF = build_headline(X)
    t1, t2 = tex_tables(X, rows_c, rows_f)
    os.makedirs(a.out, exist_ok=True)
    txt = text_report(X, checks, H + HF, e11m_status)
    open(os.path.join(a.out, "STATS.txt"), "w").write(txt)
    meta = dict(generated=datetime.datetime.now().isoformat(timespec="seconds"), numpy=np.__version__,
                scipy=scipy.__version__ if scipy else None, bootstrap_draws=DRAWS, rng_seed=RNG_SEED,
                wilson_z=Z95, held_out_seeds=sorted(HELD_OUT), sources=SOURCES, e11m=e11m_status,
                unit="one attacked run, one scored victim; compromised = compromised_attr",
                pairing="runs sharing every design key but the rule; keys per experiment in pairing_keys")
    js = dict(meta=meta, headline=H, headline_false_alarms=HF, paper_checks=checks,
              experiments={k: v for k, v in X.items() if k != "ttc"}, ttc=X["ttc"])
    with open(os.path.join(a.out, "STATS.json"), "w") as fh:
        json.dump(clean_json(js), fh, indent=1, allow_nan=False)
    open(os.path.join(a.out, "stats_table.tex"), "w").write(t1)
    open(os.path.join(a.out, "stats_table_fpr.tex"), "w").write(t2)
    bad = [c for c in checks if not c["match"]]
    print("HEADLINE: FOA against the strongest baseline")
    for h in H + HF:
        print(f"  {h['experiment']}: {h['comparison']}\n      FOA {h['foa']} | baseline {h['baseline']} | pairs {h['n_pairs']} | {h['discordant']} | {h['p_value']}")
    print(f"\npaper checks: {len(checks) - len(bad)} of {len(checks)} reproduced")
    for c in bad:
        print(f"  MISMATCH {c['exp']} {c['quantity']}: paper {c['paper']}, computed {c['computed']} ({c['where']}) {c['note']}")
    print(f"E11m: {e11m_status}")
    print(f"wrote {', '.join(os.path.join(os.path.relpath(a.out, HERE), n) for n in ('STATS.txt', 'STATS.json', 'stats_table.tex', 'stats_table_fpr.tex'))}")


if __name__ == "__main__":
    main()
