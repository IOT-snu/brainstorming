"""
The per-device detector: an online centre-and-spread anomaly detector (Kloft and Laskov 2012 style).

    score(x) = ||x - mu|| / s,     alarm if score > tau (99th percentile of clean calibration scores)

Each cycle the device self-labels its accepted (non-alarmed) traffic and proposes an update.
Proposal and application are separate so that fleet rules can decide how much of each proposal
to apply. Two local proposal rules:

  naive  move toward the mean of all accepted traffic, spread to its RMS radius.
  auto   our signature-free rule: learn only from the dense core (inside the clean 80th-percentile
         radius), scale a centre move by how well the outer ring follows it (whole-cloud support),
         and allow spread growth only in proportion to outer-ring backing.

The update applied is (dmu, dls): centre shift and change of log spread.
"""
from dataclasses import dataclass
import numpy as np

ETA = 0.5
Q_CORE = 0.8


@dataclass
class Proposal:
    dmu: np.ndarray        # proposed centre shift
    dls: float             # proposed change of log spread
    n_acc: int             # accepted points
    n_core: int            # points used for learning
    alarm: float           # alarm fraction of the batch
    mscore: float          # mean score of the batch
    along: float = 0.0     # eta * median projection of core points on a given direction (FOA agreement)
    dmed: np.ndarray = None  # eta * (coordinate-wise median of core points - mu): robust own shift
    dmed_noise: float = 0.0  # standard error of ||dmed|| under no shift (from the core's own MAD)


class Detector:
    def __init__(self, cal, tau_q=0.99, q_core=Q_CORE, eta=ETA, beta_seed=7):
        cal = np.asarray(cal, dtype=np.float64)
        self.eta = eta
        self.D = cal.shape[1]
        self.mu0 = cal.mean(0)
        self.s0 = float(np.sqrt(np.mean(np.sum((cal - self.mu0) ** 2, 1)) / self.D))
        r = np.linalg.norm(cal - self.mu0, axis=1) / self.s0
        self.tau = float(np.quantile(r, tau_q))
        self.c = float(np.quantile(r, q_core))
        core = cal[r <= self.c]
        self.kappa = float(np.sqrt(np.mean(np.sum((core - self.mu0) ** 2, 1)) / self.D) / self.s0)
        # Whole-cloud support calibration: shift clean data by small steps along random directions and
        # record how far the accepted outer ring's mean moves compared with the core's.
        rng = np.random.default_rng(beta_seed)
        ratios = []
        for _ in range(40):
            d = rng.normal(size=self.D); d /= np.linalg.norm(d)
            X = cal + 0.3 * self.s0 * d
            rr = np.linalg.norm(X - self.mu0, axis=1) / self.s0
            acc, ra = X[rr <= self.tau], rr[rr <= self.tau]
            dc = (acc[ra <= self.c].mean(0) - self.mu0) @ d
            ds = (acc[ra > self.c].mean(0) - self.mu0) @ d
            ratios.append(ds / max(dc, 1e-9))
        self.beta = float(np.median(ratios))
        self.f0 = float(np.mean(r[r <= self.tau] > self.c))
        self.reset()

    def reset(self):
        self.mu, self.s = self.mu0.copy(), self.s0

    @property
    def rho(self):
        """Alarm radius in feature units: the unit of every FOA budget."""
        return self.tau * self.s0

    def score0(self, X):
        """Score under the calibrated state (used by the frozen-reserve screen)."""
        return np.linalg.norm(X - self.mu0, axis=1) / self.s0

    def state(self):
        return self.mu.copy(), self.s

    def set_state(self, st):
        self.mu, self.s = st[0].copy(), st[1]

    def score(self, X):
        return np.linalg.norm(X - self.mu, axis=1) / self.s

    def propose(self, B, rule="auto", u=None):
        if len(B) == 0:
            return Proposal(np.zeros(self.D), 0.0, 0, 0, 0.0, 0.0)
        r = self.score(B)
        ok = r <= self.tau
        acc, ra = B[ok], r[ok]
        alarm, ms = float(1.0 - ok.mean()), float(r.mean())
        zero = Proposal(np.zeros(self.D), 0.0, int(ok.sum()), 0, alarm, ms)
        if len(acc) == 0:
            return zero
        if rule == "naive":
            mu_p = self.mu + self.eta * (acc.mean(0) - self.mu)
            s_new = self.s + self.eta * (np.sqrt(np.mean(np.sum((acc - mu_p) ** 2, 1)) / self.D) - self.s)
            return Proposal(mu_p - self.mu, float(np.log(s_new / self.s)), len(acc), len(acc), alarm, ms)
        core, shell = acc[ra <= self.c], acc[ra > self.c]
        if len(core) < 5:
            return zero
        along = float(self.eta * np.median((core - self.mu) @ u)) if u is not None else 0.0
        med = np.median(core, axis=0)
        dmed = self.eta * (med - self.mu)
        mad = 1.4826 * np.median(np.abs(core - med), axis=0)
        dmed_noise = float(self.eta * 1.2533 * np.sqrt(np.sum(mad ** 2) / len(core)))
        d_core = core.mean(0) - self.mu
        step = self.eta * d_core
        nd = np.linalg.norm(d_core)
        if len(shell) >= 5 and nd > 1e-9:
            u = d_core / nd
            d_shell = (shell.mean(0) - self.mu) @ u
            step = step * float(np.clip(d_shell / (self.beta * nd), 0.0, 1.0))
        mu_p = self.mu + step
        s_core = np.sqrt(np.mean(np.sum((core - mu_p) ** 2, 1)) / self.D) / self.kappa
        s_step = self.eta * (s_core - self.s)
        if s_step > 0:
            frac = len(shell) / len(acc)
            s_step *= float(np.clip((frac - self.f0) / (0.25 * self.f0) + 1.0, 0.0, 1.0))
        return Proposal(step, float(np.log((self.s + s_step) / self.s)), len(acc), len(core), alarm, ms, along, dmed, dmed_noise)

    def apply(self, dmu, dls):
        self.mu = self.mu + dmu
        self.s = max(float(self.s * np.exp(dls)), getattr(self, "s_min", 0.0))   # s_min: coverage floor (fleet.FLOOR)


class IFDetector(Detector):
    """Isolation Forest detector adapted through the same (centre, spread) state.

    The forest is fitted once on the clean calibration window and never retrained. What adapts is the
    normal region it is applied to: a sample x is scored as forest(mu0 + (x - mu) * s0 / s), so moving
    (mu, s) moves and rescales the learned normal region, exactly as for the centroid detector. Every
    rule (single device, gates, FOA) therefore governs this detector through the same proposals, and
    FOA's budgets keep their meaning (alarm radii in feature units).

    Thresholds are calibration quantiles of the forest score (99th: alarm, 80th: core), as for the
    centroid detector. The attacker margins used for "just inside the alarm radius" are mapped through
    the same calibration quantiles, so poison sits at the same relative depth for both detectors.
    """

    def __init__(self, cal, tau_q=0.99, q_core=Q_CORE, eta=ETA, beta_seed=7, n_trees=64, seed=0):
        from sklearn.ensemble import IsolationForest
        super().__init__(cal, tau_q, q_core, eta, beta_seed)
        cal = np.asarray(cal, dtype=np.float64)
        r_geo = np.linalg.norm(cal - self.mu0, axis=1) / self.s0
        self.tau_geo, self.c_geo, self._rho = self.tau, self.c, self.tau * self.s0
        q_b, q_c = float(np.mean(r_geo <= self.tau - 0.3)), float(np.mean(r_geo <= self.c - 0.15))
        self._fit(cal, n_trees, seed)
        r = self._f(cal)
        self.tau = float(np.quantile(r, tau_q))
        self.c = float(np.quantile(r, q_core))
        self.lim_b, self.lim_c = float(np.quantile(r, q_b)), float(np.quantile(r, q_c))
        core = cal[r <= self.c]
        self.kappa = float(np.sqrt(np.mean(np.sum((core - self.mu0) ** 2, 1)) / self.D) / self.s0)
        rng = np.random.default_rng(beta_seed)
        ratios = []
        for _ in range(40):
            d = rng.normal(size=self.D); d /= np.linalg.norm(d)
            X = cal + 0.3 * self.s0 * d
            rr = self._f(X)
            acc, ra = X[rr <= self.tau], rr[rr <= self.tau]
            if (ra <= self.c).sum() < 5 or (ra > self.c).sum() < 5:
                continue
            dc = (acc[ra <= self.c].mean(0) - self.mu0) @ d
            ds = (acc[ra > self.c].mean(0) - self.mu0) @ d
            ratios.append(ds / max(dc, 1e-9))
        self.beta = float(np.median(ratios)) if ratios else 1.0
        self.f0 = float(np.mean(r[r <= self.tau] > self.c))
        self.reset()

    def _fit(self, cal, n_trees, seed):
        from sklearn.ensemble import IsolationForest
        self.forest = IsolationForest(n_estimators=n_trees, max_samples=min(256, len(cal)), random_state=seed).fit(cal)

    def _f(self, Z):
        return -self.forest.score_samples(Z)

    @property
    def rho(self):
        return self._rho

    def score(self, X):
        return self._f(self.mu0 + (X - self.mu) * (self.s0 / self.s))

    def score0(self, X):
        return self._f(X)


class KitsuneDetector(IFDetector):
    """Kitsune-style autoencoder ensemble (KitNET, Mirsky et al., NDSS 2018) in the same frame.

    As in KitNET, features are grouped by correlation into clusters of at most M, one small autoencoder
    (hidden size 0.75 of its input) learns each cluster, and an output autoencoder learns the vector of
    their reconstruction errors; the anomaly score is the output autoencoder's RMSE. Inputs are min-max
    normalised on the calibration window. Trained once on calibration and adapted only through (mu, s).
    """
    M = 5

    def _fit(self, cal, n_trees, seed):
        from sklearn.neural_network import MLPRegressor
        D = cal.shape[1]
        self.lo, self.hi = cal.min(0), cal.max(0)
        X = self._norm(cal)
        C = np.nan_to_num(np.corrcoef(X.T)) if D > 1 else np.ones((1, 1))
        from scipy.cluster.hierarchy import linkage, fcluster
        from scipy.spatial.distance import squareform
        if D > self.M:
            dist = np.clip(1 - np.abs(C), 0, None); np.fill_diagonal(dist, 0)
            Z = linkage(squareform(dist, checks=False), "average")
            k = int(np.ceil(D / self.M))
            while True:
                lab = fcluster(Z, k, "maxclust")
                if max(np.bincount(lab)) <= self.M or k >= D:
                    break
                k += 1
            self.groups = [np.where(lab == g)[0] for g in np.unique(lab)]
        else:
            self.groups = [np.arange(D)]
        mk = lambda n: MLPRegressor(hidden_layer_sizes=(max(1, int(np.ceil(0.75 * n))),), activation="logistic",
                                    max_iter=400, random_state=seed, tol=1e-5)
        self.aes = [mk(len(g)).fit(X[:, g], X[:, g]) for g in self.groups]
        E = self._errs(X)
        self.elo, self.ehi = E.min(0), E.max(0)
        En = (E - self.elo) / np.maximum(self.ehi - self.elo, 1e-12)
        self.out = mk(En.shape[1]).fit(En, En)

    def _norm(self, Z):
        return (Z - self.lo) / np.maximum(self.hi - self.lo, 1e-12)

    @staticmethod
    def _ae(m, X):                       # forward pass of a one-hidden-layer sklearn MLP (logistic, identity out)
        W1, W2 = m.coefs_; b1, b2 = m.intercepts_
        return (1 / (1 + np.exp(-(X @ W1 + b1)))) @ W2 + b2

    def _errs(self, X):
        return np.stack([np.sqrt(np.mean((self._ae(ae, X[:, g]) - X[:, g]) ** 2, 1)) for ae, g in zip(self.aes, self.groups)], 1)

    def _f(self, Z):
        X = self._norm(np.asarray(Z, dtype=np.float64))
        En = (self._errs(X) - self.elo) / np.maximum(self.ehi - self.elo, 1e-12)
        return np.sqrt(np.mean((self._ae(self.out, En) - En) ** 2, 1))


def make_detector(cal, kind="centroid", seed=0):
    if kind == "iforest":
        return IFDetector(cal, seed=seed)
    if kind == "kitsune":
        return KitsuneDetector(cal, seed=seed)
    return Detector(cal)
