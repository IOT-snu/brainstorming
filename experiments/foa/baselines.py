"""
2024-2026 baselines re-implemented on the same per-device (mu, s) detector state as every other rule
(revision/NEW_BASELINES.md). None of the authors' code is used (their repositories carry no licence);
each rule follows the published mechanism, mapped onto the centre-and-spread detector:

  medbn    MedBN (Park et al., CVPR 2024): robust test-time adaptation with median statistics. The centre
           moves toward the coordinate-wise median of the accepted batch, the spread toward a MAD scale.
  anad     Adaptive-NAD (arXiv 2024): self-labelling with an adaptive pseudo-label threshold taken from
           the history of normal and abnormal losses. The public repository lacks LossDatabase.py, so
           T1 and T2 are reconstructed from the code's call pattern (see ANADState).
  mateen   Mateen (Alotaibi and Maffeis, RAID 2024): KS shift detection on detector scores, a 1% labelled
           subset on a shift, an ensemble of a base, an incremental and a temporary model, the member with
           the best F1 on the labelled data used. Two labellers: fooled (crafted poison labelled benign) and
           oracle (poison labelled malicious).
  balance  BALANCE (Fang et al., CCS 2024): a device keeps peer updates close to its own and averages them
           with it. Peers are the same other-vendor set as FOA, frames HMAC-verified.

The coverage floor (FOA_FLOOR) applies to every rule through det.s_min, as for the existing rules.
"""
from collections import deque
import numpy as np
from scipy.stats import ks_2samp, gaussian_kde


def _rms(X, centre):
    return float(np.sqrt(np.mean(np.sum((X - centre) ** 2, 1)) / X.shape[1]))


def _set(det, mu, s):
    det.mu = np.asarray(mu, dtype=np.float64).copy()
    det.s = max(float(s), getattr(det, "s_min", 0.0))


# ---------------------------------------------------------------- MedBN-style
class MedBNState:
    """Spread mapping: the detector's s is the per-dimension RMS radius around the centre (s0 on calibration).
    The MAD scale is sqrt(mean_j mad_j^2) with mad_j = 1.4826 * median_k |x_kj - median_j|, divided by
    kappa_mad = (that scale on the accepted calibration points) / s0, so a stationary stream maps back to s0,
    exactly as the auto rule divides its core RMS by kappa."""

    def __init__(self, det, cal):
        acc = cal[det.score0(cal) <= det.tau]
        self.kappa = self._mad_scale(acc) / det.s0

    @staticmethod
    def _mad_scale(X):
        med = np.median(X, axis=0)
        mad = 1.4826 * np.median(np.abs(X - med), axis=0)
        return float(np.sqrt(np.mean(mad ** 2)))

    def step(self, det, B):
        if len(B) == 0:
            return
        acc = B[det.score(B) <= det.tau]
        if len(acc) < 5:
            return
        med = np.median(acc, axis=0)
        mu = det.mu + det.eta * (med - det.mu)
        s_t = self._mad_scale(acc) / self.kappa
        _set(det, mu, det.s + det.eta * (s_t - det.s))


# ---------------------------------------------------------------- Adaptive-NAD-style
class ANADState:
    """Loss database (reconstructed): per-sample scores pseudo-labelled normal or abnormal, the last CAP of
    each kept. With fewer than 500 abnormal scores, T1 = T2 = 99th percentile of the normal history (it starts
    with the calibration scores, so T1 starts at tau). Afterwards T1 and T2 are the lowest and highest
    crossings of the two kernel densities; with no crossing the 99th percentile is used. Scores <= T1 are
    pseudo-normal and are the only ones learned from; >= T2 pseudo-abnormal; in between ignored.
    Spread: RMS of the pseudo-normal points around the new centre divided by kappa(q), the calibration RMS
    ratio of the same score quantile q (q = share of the normal history at or below T1), as the auto rule
    divides its core RMS by kappa at its core quantile."""
    CAP, MIN_ABN, GRID = 5000, 500, 256

    def __init__(self, det, cal):
        r = det.score0(cal)
        self.norm, self.abn = deque(r.tolist(), maxlen=self.CAP), deque(maxlen=self.CAP)
        order = np.argsort(r)
        self.qs = np.linspace(0.5, 1.0, 26)
        ks = []
        for q in self.qs:
            sel = cal[order[: max(5, int(round(q * len(cal))))]]
            ks.append(_rms(sel, det.mu0) / det.s0)
        self.ks = np.array(ks)
        self.rng = np.random.default_rng(0)

    def thresholds(self):
        n = np.fromiter(self.norm, float)
        q99 = float(np.quantile(n, 0.99))
        if len(self.abn) < self.MIN_ABN:
            return q99, q99
        a = np.fromiter(self.abn, float)
        ns = n if len(n) <= 1000 else self.rng.choice(n, 1000, replace=False)
        as_ = a if len(a) <= 1000 else self.rng.choice(a, 1000, replace=False)
        try:
            fn, fa = gaussian_kde(ns), gaussian_kde(as_)
        except Exception:
            return q99, q99
        x = np.linspace(min(ns.min(), as_.min()), max(ns.max(), as_.max()), self.GRID)
        d = fn(x) - fa(x)
        cross = np.where(np.sign(d[:-1]) * np.sign(d[1:]) < 0)[0]
        if len(cross) == 0:
            return q99, q99
        xs = [x[k] - d[k] * (x[k + 1] - x[k]) / (d[k + 1] - d[k]) for k in cross]
        return float(min(xs)), float(max(xs))

    def step(self, det, B):
        if len(B) == 0:
            return
        r = det.score(B)
        t1, t2 = self.thresholds()
        lo, hi = r <= t1, r >= t2
        self.norm.extend(r[lo].tolist())
        self.abn.extend(r[hi].tolist())
        sel = B[lo]
        if len(sel) < 5:
            return
        mu = det.mu + det.eta * (sel.mean(0) - det.mu)
        q = float(np.mean(np.fromiter(self.norm, float) <= t1))
        kap = float(np.interp(np.clip(q, self.qs[0], self.qs[-1]), self.qs, self.ks))
        s_t = _rms(sel, mu) / kap
        _set(det, mu, det.s + det.eta * (s_t - det.s))


# ---------------------------------------------------------------- Mateen-style
class MateenState:
    """Per device: a benign reference set (calibration, then every labelled benign point), the labelled benign
    points with the cycle they were labelled in, a pool of recent labels, and an ensemble of up to three
    (mu, s) models with their own thresholds: base (calibration), incremental (fitted to the last REF points of
    the reference set: Mateen's large model, updated on its growing benign training set) and temporary (fitted
    to the labelled benign points of the last WIN cycles only: Mateen's temporary model, trained on the new
    window's labelled benign data). A model's own threshold is the 95th percentile of its scores on the data
    it was fitted to (Mateen's threshold_calulation).
    Each cycle: KS test of this batch's scores against the scores of the last len(batch) reference points under
    the current model; on p < 0.05, label BUDGET of the batch (at least one point). Mateen picks diverse and
    representative samples across reconstruction-error bins; here, evenly spaced picks across the whole batch
    sorted by score. If the accuracy (micro F1) of the current model at its own threshold on these labels is
    below 0.99, refit the incremental and temporary models and use the member with the best accuracy at its
    own threshold on the label pool (ties: the newest member). Alarms keep the detector's calibrated radius tau
    with the chosen (mu, s), so every rule is judged at the same operating point."""
    REF, WIN, POOL, BUDGET, P_SHIFT, PERF, MIN_TEMP = 1000, 25, 100, 0.01, 0.05, 0.99, 10

    def __init__(self, det, cal, label_poison):
        cal = np.asarray(cal, dtype=np.float64)
        self.ref = deque([x for x in cal], maxlen=5000)
        self.labelled = deque(maxlen=2000)                    # (cycle, x) of labelled benign points
        self.pool = deque(maxlen=self.POOL)
        self.poison_benign = label_poison == "benign"
        self.t = 0
        self.models = [self._model(cal, det.mu0.copy(), det.s0)]
        self.cur = 0

    @staticmethod
    def _model(X, mu=None, s=None):
        X = np.asarray(X)
        if mu is None:
            mu = X.mean(0)
            s = _rms(X, mu)
        thr = float(np.quantile(np.linalg.norm(X - mu, axis=1) / s, 0.95))
        return (mu, s, thr)

    @staticmethod
    def _acc(model, X, y):
        mu, s, thr = model
        pred = (np.linalg.norm(X - mu, axis=1) / s > thr).astype(int)
        return float(np.mean(pred == y))

    def step(self, det, B, lab, stats):
        """lab: 0 benign stream point, 1 poison point, 2 decoy (real attack packets)."""
        self.t += 1
        if len(B) == 0:
            return
        stats["samples"] = stats.get("samples", 0) + len(B)
        r = det.score(B)
        R = np.array(list(self.ref)[-len(B):])
        if ks_2samp(r, det.score(R)).pvalue >= self.P_SHIFT:
            return
        k = max(1, int(round(self.BUDGET * len(B))))
        order = np.argsort(r)
        pick = order[np.unique(np.linspace(0, len(B) - 1, k + 2).round().astype(int))[1:-1]] if k + 2 <= len(B) else order[:k]
        y = np.where(lab[pick] == 0, 0, np.where(lab[pick] == 1, 0 if self.poison_benign else 1, 1))
        stats["labels"] = stats.get("labels", 0) + len(pick)
        X = B[pick]
        for x, yy in zip(X, y):
            self.pool.append((x, int(yy)))
        good = X[y == 0]
        self.ref.extend(list(good))
        self.labelled.extend([(self.t, x) for x in good])
        if self._acc(self.models[self.cur], X, y) >= self.PERF:
            return
        models = [self.models[0], self._model(np.array(list(self.ref)[-self.REF:]))]
        recent = [x for (tt, x) in self.labelled if tt > self.t - self.WIN]
        if len(recent) >= self.MIN_TEMP:
            models.append(self._model(np.array(recent)))
        self.models = models
        PX = np.array([p[0] for p in self.pool]); Py = np.array([p[1] for p in self.pool])
        accs = [self._acc(m, PX, Py) for m in models]
        self.cur = max(range(len(models)), key=lambda j: (accs[j], j))      # ties: the newest member
        mu, s, _ = models[self.cur]
        _set(det, mu, s)


# ---------------------------------------------------------------- BALANCE-style
def balance_step(pol, prop, inbox, rho, t, T):
    """Accept peer proposal j if ||d_j - d_i|| <= gamma * exp(-kappa t / T) * rho_i and return
    alpha * own + (1 - alpha) * mean(accepted); the own proposal alone if no peer is accepted. BALANCE compares
    model weights against a fraction of the own model's norm; proposals here are shifts, so the radius is a
    fraction of the device's alarm radius rho_i instead. The log-spread proposals use the same acceptance set."""
    thr = pol.bal_gamma * np.exp(-pol.bal_kappa * t / max(T, 1)) * rho
    acc = [f for f in inbox if np.linalg.norm(np.asarray(f[1]) - prop.dmu) <= thr]
    if not acc:
        return prop.dmu, prop.dls
    a = pol.bal_alpha
    dmu = a * prop.dmu + (1 - a) * np.mean([np.asarray(f[1]) for f in acc], axis=0)
    dls = a * prop.dls + (1 - a) * float(np.mean([f[2] for f in acc]))
    return dmu, dls
