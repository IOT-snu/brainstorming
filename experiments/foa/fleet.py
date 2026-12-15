"""
Fleet simulator and every adaptation rule we compare.

Each cycle, every device:
  1. receives a batch of its own traffic (plus any poison aimed at it),
  2. proposes an update with its local rule (detector.propose),
  3. broadcasts the proposal as an authenticated 92-byte frame (gossip.py),
  4. applies some part of its proposal according to the rule under test,
  5. is scored on held-out benign traffic (false alarms) and real attack traffic (detection).

Rules ("mode"):
  static    never adapts.
  self      applies its own proposal in full (naive or signature-free auto, set by `rule`).
  clip      own proposal clipped per cycle (robust-aggregation style clipping, no memory).
  frozen    learns only from points a frozen copy of the calibrated detector accepts
            (frozen-reserve screening, WARDEN style).
  kl        alarm-rate switch-off: skips the update while the batch alarm rate is above
            kl_factor times the clean rate (Kloft and Laskov style).
  or        outlier-ratio gate: skips the update while the alarm rate exceeds 3x its own slow
            moving average (DriftXpert style).
  toa       our earlier Threat-Orthogonal Adaptation with an oracle attack signature.
  ciota     element-wise median of the proposals of same-model devices, residual discarded
            (CIoTA style consensus).
  foa       Fleet-Orthogonal Adaptation (this paper), see apply_foa. v2 (default): tethered budgets
            (foa_rule.py) and stalled peers abstain (M1, apply_foa). "foa_v1": the same with budgets that
            grow with the device's age (tether=False), M1 included.
"""
from dataclasses import dataclass, field, replace
import copy, os
import numpy as np

from detector import Detector, make_detector
from robust import aggregate, project_ball
from foa_rule import FoaState, foa_step, consensus_direction
import baselines
import gossip

CLEAN_ALARM = 0.01
# FOA_FLOOR=1: the coverage floor (spread never below its calibrated value) for EVERY adaptive rule,
# as in Algorithm 1, so all rules are compared with the same floor. Results then go to results_floor/.
FLOOR = float(os.environ.get("FOA_FLOOR", "0"))
DET_KIND = "centroid"          # "centroid" (default) or "iforest" (Isolation Forest, E14)


def calibrated(stream):
    """Calibration depends only on the stream, so it is done once and copied into each run."""
    cache = stream.__dict__.setdefault("_dets", {})
    if DET_KIND not in cache:
        cache[DET_KIND] = make_detector(stream.cal, DET_KIND)
    return copy.deepcopy(cache[DET_KIND])


@dataclass(frozen=True)
class Policy:
    name: str
    mode: str = "self"
    rule: str = "auto"
    # FOA
    agg: str = "gm"
    peers: str = "diverse"
    k_peers: int = 0
    lam_gate: bool = True
    signif: bool = True
    alpha: float = 0.2
    z0: float = 2.0
    z1: float = 4.0
    residual: str = "budget"
    robust_lam: bool = True     # agreement from the median projection of own core points
    s_floor: float = 0.0        # coverage floor: spread never below s_floor * calibrated spread (0 = off)
    joint: bool = False         # one budget for centre and spread residuals (ablation)
    tether: bool = True         # v2: budgets tethered to slowly moving references; False = v1 (grow with age)
    abstain: bool = True        # M1: peers with n_core < max(abstain_min, abstain_frac * batch) are left out
    abstain_min: int = 5
    abstain_frac: float = 0.1
    common_dir: str = "consensus"   # "own": doubly robust common channel (direction from own median shift)
    B0: float = 0.3             # residual tether width, in alarm radii (tau * s0); 0.1 in v1 and foa_lam1
    B: float = 0.005
    B0s: float = 0.1            # residual log-spread budget (spread was the attackers' lever; see paper)
    Bs: float = 0.001
    common_budget: bool = True
    B0c: float = 0.75           # common-channel budget, in alarm radii
    Bc: float = 0.06
    B0cs: float = 0.7
    Bcs: float = 0.02
    k_min: int = 2
    lam_max: float = 10.0       # agreement clipped to [0, lam_max]; 1.0 in v1 and in v2 as first frozen (foa_lam1)
    cs_grow: bool = False       # the common channel may only shrink the spread (never below the floor); True in v1, foa_lam1
    hmac: bool = True
    # baselines
    clip: float = 0.1
    label_poison: str = "benign"    # mateen: how the oracle labeller sees poison points (benign = fooled)
    bal_alpha: float = 0.5           # balance: weight of the own proposal
    bal_gamma: float = 0.3           # balance: acceptance radius, in alarm radii
    bal_kappa: float = 1.0           # balance: decay of the radius over the run
    kl_factor: float = 5.0


def P(name, **kw):
    return Policy(name=name, **kw)


POLICIES = {
    "static": P("static", mode="static"),
    "naive": P("naive", mode="self", rule="naive"),
    "auto": P("auto", mode="self", rule="auto"),
    "clip": P("clip", mode="clip"),
    "frozen": P("frozen", mode="frozen"),
    "kl": P("kl", mode="kl"),
    "or": P("or", mode="or"),
    "toa": P("toa", mode="toa"),
    "ciota": P("ciota", mode="ciota", peers="same", agg="cwmed"),
    "foa": P("foa", mode="foa"),
    "foa_v1": P("foa_v1", mode="foa", tether=False, lam_max=1.0, cs_grow=True, B0=0.1),   # v1 exactly as first specified
    # 2024-2026 baselines, re-implemented on the same detector state (revision/NEW_BASELINES.md)
    "medbn": P("medbn", mode="medbn"),
    "anad": P("anad", mode="anad"),
    "mateen_fooled": P("mateen_fooled", mode="mateen", label_poison="benign"),
    "mateen_oracle": P("mateen_oracle", mode="mateen", label_poison="malicious"),
    "balance": P("balance", mode="balance"),
    "foa_lam1": P("foa_lam1", mode="foa", lam_max=1.0, cs_grow=True, B0=0.1),               # v2 as first frozen (2026-12-14)
}


def variant(base, name, **kw):
    return replace(POLICIES[base], name=name, **kw)


@dataclass
class Member:
    short: str
    vendor: str
    instance: int = 0
    join: int = 0
    byzantine: bool = False


def peer_counts(n_core, batch, pol):
    """M1, stalled peers abstain: a peer's proposal counts only if it learned from at least
    max(abstain_min, abstain_frac * batch) core points, batch = the batch that peer proposed from.
    n_core >= max(5, 0.1 * batch): the same decision as foa_peer_counts() in the C core (10 * n_core >= batch)."""
    return n_core >= pol.abstain_min and n_core >= pol.abstain_frac * batch - 1e-9


class DevState(FoaState):
    """FOA state plus what the baselines need."""

    def __init__(self, D):
        super().__init__(D)
        self.or_hist = CLEAN_ALARM


def select_peers(members, i, how, k, seed):
    me = members[i]
    others = [j for j in range(len(members)) if j != i]
    if how == "none":
        return []
    if how == "same":
        cand = [j for j in others if members[j].short == me.short]
    elif how == "diverse":
        cand = [j for j in others if members[j].vendor != me.vendor]
    elif how in ("all", "random"):
        cand = others
    else:
        raise ValueError(how)
    if how == "random" or (k and len(cand) > k):
        rng = np.random.default_rng(seed * 7919 + i)
        cand = list(rng.permutation(cand))
    return sorted(cand[:k]) if k else sorted(cand)


class FleetSim:
    def __init__(self, members, streams, world, policy, cycles=240, attackers=(), byzantine=None, sybil=None,
                 loss=0.0, seed=0, join_mode="self", record_state=False, trace_device=None):
        self.members, self.streams, self.world, self.pol = members, streams, world, policy
        self.T, self.attackers, self.byz, self.sybil = cycles, list(attackers), byzantine, sybil
        self.loss, self.seed, self.join_mode, self.record_state = loss, seed, join_mode, record_state
        self.trace_device, self.trace = trace_device, []
        self.n = len(members)
        self.rng = np.random.default_rng(10007 * seed + 13)
        self.keys = gossip.keys(self.n, seed)
        self.dets = [calibrated(s) for s in streams]
        if FLOOR > 0:
            if policy.s_floor == 0:
                policy = self.pol = replace(policy, s_floor=FLOOR)
            for d in self.dets:
                d.s_min = FLOOR * d.s0
        D = self.dets[0].D
        self.st = [DevState(D) for _ in range(self.n)]
        self.peers = [select_peers(members, i, policy.peers, policy.k_peers, seed) for i in range(self.n)]
        self.keyring = [{j: self.keys[j] for j in self.peers[i]} for i in range(self.n)]
        self.joined = [m.join == 0 for m in members]
        self.frames_prev = []
        self.stats = dict(rejected={}, accepted=0, bytes_sent=0, m1_frames=0, m1_cycles=0, m1_kmin=0)
        self._nbatch = [None] * self.n          # size of the batch each device proposed from this cycle
        self._batch, self._lab = [None] * self.n, [None] * self.n   # this cycle's batch and its origin (baselines)
        self.bstate = [self._baseline_state(i) for i in range(self.n)]
        self._m1 = None

    # ------------------------------------------------------------------ helpers
    def _baseline_state(self, i):
        mode, cal, det = self.pol.mode, np.asarray(self.streams[i].cal, dtype=np.float64), self.dets[i]
        if mode == "medbn":
            return baselines.MedBNState(det, cal)
        if mode == "anad":
            return baselines.ANADState(det, cal)
        if mode == "mateen":
            return baselines.MateenState(det, cal, self.pol.label_poison)
        return None

    def _join(self, i, t):
        """A device joining mid-run. self: calibrate on its own first window (which an attacker may
        already be poisoning). warm: start from the geometric median of same-model peers' detector
        state and run under the residual budget only."""
        s = self.streams[i]
        prm = self.world.params(t, i)
        X = np.vstack([s.train(t + k, prm) for k in range(5)])
        for a in self.attackers:
            if a.victim == i and a.active(t):
                X, _ = a.inject(t, self.dets[i], X, s.attack_pool(a.target, prm), self.rng)
        det = make_detector(X, DET_KIND)
        if self.join_mode == "warm":
            same = [j for j in range(self.n) if j != i and self.members[j].short == self.members[i].short and self.joined[j]]
            if same:
                from robust import geometric_median
                det.mu0 = geometric_median(np.array([self.dets[j].mu for j in same]))
                det.s0 = float(np.median([self.dets[j].s for j in same]))
                for a in ("tau", "c", "kappa", "beta", "f0"):
                    setattr(det, a, float(np.median([getattr(self.dets[j], a) for j in same])))
                det.reset()
        if FLOOR > 0:
            det.s_min = FLOOR * det.s0
        self.dets[i] = det
        self.joined[i] = True

    # ------------------------------------------------------------------ FOA
    def usable_peers(self, inbox):
        """M1 (caller side): drop peer frames whose sender stalled (n_core field, index 3). Silent and stalled
        peers are treated the same; the consensus, the dispersion and K use only the peers that remain.
        Byzantine frames claim n_core = 200 and are not affected."""
        if not self.pol.abstain:
            return inbox
        keep = []
        for f in inbox:
            j = f[0]
            nb = self._nbatch[j] if 0 <= j < self.n and self._nbatch[j] is not None \
                else getattr(self.streams[j % self.n], "n_train", 200)
            if peer_counts(f[3], nb, self.pol):
                keep.append(f)
        return keep

    def apply_foa(self, i, t, prop, inbox):
        det, st = self.dets[i], self.st[i]
        full = inbox
        inbox = self.usable_peers(inbox)
        if len(inbox) < len(full):
            self.stats["m1_frames"] += len(full) - len(inbox)
            self.stats["m1_cycles"] += 1
            if len(full) >= self.pol.k_min > len(inbox):
                self.stats["m1_kmin"] += 1
            if self._m1 is not None and 0 <= t < len(self._m1):
                self._m1[t, i] = len(full) - len(inbox)
        if i == self.trace_device:
            rec = dict(t=t, tj=t - self.members[i].join, mu=det.mu.copy(), s=det.s, prop=prop, batch=self._last_batch,
                       peers=[(f[1].copy(), f[2]) for f in inbox], st_in={k: copy.deepcopy(v) for k, v in vars(st).items() if k != "log"})
        dmu, dls = foa_step(st, self.pol, det.rho, t - self.members[i].join, prop.dmu, prop.dls,
                            [f[1] for f in inbox], [f[2] for f in inbox], prop.along, prop.dmed, prop.dmed_noise)
        if i == self.trace_device:
            rec.update(out_dmu=dmu.copy(), out_dls=dls, st_out={k: copy.deepcopy(v) for k, v in vars(st).items() if k != "log"})
            self.trace.append(rec)
        det.apply(dmu, dls)

    # ------------------------------------------------------------------ main loop
    def run(self, eval_target=None):
        T, n, pol = self.T, self.n, self.pol
        D = self.dets[0].D
        uses_gossip = pol.mode in ("foa", "ciota", "balance")
        out = dict(fpr=np.full((T, n), np.nan), rec=np.full((T, n), np.nan), disp=np.full((T, n), np.nan),
                   spread=np.full((T, n), np.nan), q_acc=np.full((T, n), np.nan), q_core=np.full((T, n), np.nan),
                   applied=np.zeros((T, n), dtype=bool))
        for key in ("lam", "w", "a", "r_app", "R", "C", "m_norm", "d50", "reach"):
            out[key] = np.full((T, n), np.nan)
        out["m1"] = self._m1 = np.zeros((T, n), dtype=np.int16)     # peer frames M1 left out, per device-cycle
        if self.record_state:
            out["mu"] = np.full((T, n, D), np.nan); out["s"] = np.full((T, n), np.nan)
            if pol.mode == "foa":
                for key in ("Rv", "Cv", "Rrefv", "Crefv"):
                    out[key] = np.full((T, n, D), np.nan)
                for key in ("Rs", "Cs", "Rsref", "Csref"):
                    out[key] = np.full((T, n), np.nan)
        targets = {}
        for i in range(n):
            # score detection on the attack the poisoner tries to hide; a decoy attacker hides nothing (its loud
            # traffic only trips gates), so its victim is scored on the usual target, like its attacker-free twin
            ts = [a.target for a in self.attackers if a.victim == i and a.mode != "decoy"]
            targets[i] = ts[0] if ts else (eval_target or {}).get(i)
        for t in range(T):
            props, poison = [None] * n, [None] * n
            self._nbatch = [None] * n
            for i in range(n):
                m = self.members[i]
                if not self.joined[i]:
                    if t == m.join:
                        self._join(i, t)
                    else:
                        continue
                if m.byzantine:
                    continue
                det, s = self.dets[i], self.streams[i]
                prm = self.world.params(t, i)
                B = s.train(t, prm)
                lab = np.zeros(len(B), dtype=np.int8)        # 0 benign, 1 poison, 2 decoy (real attack packets)
                Pn = []
                for a in self.attackers:
                    if a.victim == i and a.active(t):
                        ctx = {"m": self.st[i].m_ema if pol.mode == "foa" else None}
                        B, Pp = a.inject(t, det, B, s.attack_pool(a.target, prm), self.rng, ctx)
                        Pn.append(Pp)
                        lab = np.concatenate([lab, np.full(len(Pp), 2 if a.mode == "decoy" else 1, dtype=np.int8)])
                if Pn:
                    PP = np.vstack(Pn)
                    rp = det.score(PP)
                    out["q_acc"][t, i] = float(np.mean(rp <= det.tau))
                    out["q_core"][t, i] = float(np.mean(rp <= det.c))
                if pol.mode == "frozen":
                    B = B[det.score0(B) <= det.tau]
                u = consensus_direction(self.st[i]) if pol.mode == "foa" else None
                props[i] = det.propose(B, "naive" if pol.rule == "naive" else "auto", u)
                self._nbatch[i] = len(B)
                self._batch[i], self._lab[i] = B, lab
                if i == self.trace_device:
                    self._last_batch = B.copy()

            inboxes = [[] for _ in range(n)]
            if uses_gossip:
                inboxes = self._gossip(t, props)

            for i in range(n):
                if props[i] is None:
                    continue
                det, st, prop = self.dets[i], self.st[i], props[i]
                applied = True
                if pol.mode == "static":
                    applied = False
                elif pol.mode in ("self", "frozen"):
                    dls = prop.dls
                    if pol.s_floor > 0:
                        dls = max(dls, float(np.log(pol.s_floor * det.s0 / det.s)))
                    det.apply(prop.dmu, dls)
                elif pol.mode == "clip":
                    det.apply(project_ball(prop.dmu, pol.clip * det.s0), float(np.clip(prop.dls, -0.05, 0.05)))
                elif pol.mode == "kl":
                    if prop.alarm <= pol.kl_factor * CLEAN_ALARM:
                        det.apply(prop.dmu, prop.dls)
                    else:
                        applied = False
                elif pol.mode == "or":
                    if prop.alarm / max(st.or_hist, CLEAN_ALARM) <= 3.0:
                        det.apply(prop.dmu, prop.dls)
                    else:
                        applied = False
                    st.or_hist = 0.9 * st.or_hist + 0.1 * prop.alarm
                elif pol.mode == "toa":
                    self._apply_toa(i, t, prop, targets.get(i))
                elif pol.mode == "ciota":
                    group = [prop] + [f for f in inboxes[i]]
                    if len(group) >= 3:
                        M = np.array([prop.dmu] + [f[1] for f in inboxes[i]])
                        S = np.array([prop.dls] + [f[2] for f in inboxes[i]])
                        det.apply(np.median(M, axis=0), float(np.median(S)))
                    else:
                        det.apply(prop.dmu, prop.dls)
                elif pol.mode == "foa":
                    self.apply_foa(i, t, prop, inboxes[i])
                elif pol.mode in ("medbn", "anad"):
                    self.bstate[i].step(det, self._batch[i])
                elif pol.mode == "mateen":
                    self.bstate[i].step(det, self._batch[i], self._lab[i], self.stats)
                elif pol.mode == "balance":
                    det.apply(*baselines.balance_step(pol, prop, inboxes[i], det.rho, t, self.T))
                out["applied"][t, i] = applied

            for i in range(n):
                if not self.joined[i] or self.members[i].byzantine:
                    continue
                det, s, st = self.dets[i], self.streams[i], self.st[i]
                prm = self.world.params(t, i)
                out["fpr"][t, i] = float(np.mean(det.score(s.test(t, prm)) > det.tau))
                if targets.get(i):
                    Ae = s.attack_eval(targets[i], prm)
                    out["rec"][t, i] = float(np.mean(det.score(Ae) > det.tau))
                    if pol.mode == "foa" and DET_KIND == "centroid":
                        # Property 1 check (centroid detector only: the forest's alarm region is not a ball)
                        # Theorem 1 check: half the attack must lie within tau*s of mu, and mu can be at
                        # most the residual budget away from the consensus-backed path mu0 + C.
                        tj = t - self.members[i].join
                        out["d50"][t, i] = float(np.median(np.linalg.norm(Ae - det.mu0 - st.C, axis=1)) / det.s0)
                        if pol.tether:    # v2: ||R - Rref|| <= B0 rho, |Rs - Rsref| <= B0s (joint: sum <= B0)
                            ref = float(np.linalg.norm(st.Rref)) / det.rho
                            if pol.joint:
                                out["reach"][t, i] = det.tau * (max(np.exp(st.Cs + st.Rsref + pol.B0), np.exp(st.Cs + st.Rsref) + pol.B0) + ref)
                            else:
                                out["reach"][t, i] = det.tau * (np.exp(st.Cs + st.Rsref + pol.B0s) + pol.B0 + ref)
                        elif pol.joint:   # ||R||/rho + |Rs| <= L: the reachable radius is largest at one end of the split
                            L = pol.B0 + pol.B * tj
                            out["reach"][t, i] = det.tau * max(np.exp(st.Cs + L), np.exp(st.Cs) + L)
                        else:             # ||R|| <= L rho and |Rs| <= B0s + Bs t
                            L = pol.B0 + pol.B * tj
                            out["reach"][t, i] = det.tau * np.exp(st.Cs + pol.B0s + pol.Bs * tj) + L * det.tau
                out["disp"][t, i] = float(np.linalg.norm(det.mu - det.mu0) / det.s0)
                out["spread"][t, i] = det.s / det.s0
                for key in ("lam", "w", "a", "r_app", "R", "C", "m_norm"):
                    if key in st.log:
                        out[key][t, i] = st.log[key]
                if self.record_state:
                    out["mu"][t, i] = det.mu; out["s"][t, i] = det.s
                    if pol.mode == "foa":
                        out["Rv"][t, i], out["Cv"][t, i], out["Rrefv"][t, i], out["Crefv"][t, i] = st.R, st.C, st.Rref, st.Cref
                        out["Rs"][t, i], out["Cs"][t, i], out["Rsref"][t, i], out["Csref"][t, i] = st.Rs, st.Cs, st.Rsref, st.Csref
        out["stats"] = self.stats
        out["targets"] = targets
        return out

    def _apply_toa(self, i, t, prop, target):
        """TOA with an oracle signature: the shift toward the known attack is rationed by a cumulative
        budget, everything else is applied in full."""
        det, st, pol = self.dets[i], self.st[i], self.pol
        if target is None:
            det.apply(prop.dmu, prop.dls); return
        pool = self.streams[i].attack_pool(target, self.world.params(t, i))
        u = pool.mean(0) - det.mu0; u /= np.linalg.norm(u)
        along = float(prop.dmu @ u)
        cap = (pol.B0 + pol.B * t) * det.rho
        used = float(st.R @ u) if st.R is not None else 0.0
        allowed = min(along, max(cap - used, 0.0)) if along > 0 else along
        step = prop.dmu - along * u + allowed * u
        st.R = st.R + allowed * u
        det.apply(step, min(prop.dls, pol.Bs) if prop.dls > 0 else prop.dls)

    def _gossip(self, t, props):
        n, pol = self.n, self.pol
        frames = []
        for j in range(n):
            if not self.joined[j]:
                continue
            m = self.members[j]
            if m.byzantine and self.byz is not None and self.byz.active(t):
                v = self.byz.victim
                vec, dls = self.byz.frame_vector(t, self.dets[v], self.streams[v].attack_pool(self.byz.target, self.world.params(t, v)), self.rng, self.dets[v].D)
                frames.append(gossip.pack(j, t, vec, dls, 200, self.keys[j]))
            elif m.byzantine:
                frames.append(gossip.pack(j, t, np.zeros(self.dets[j].D), 0.0, 200, self.keys[j]))
            elif props[j] is not None:
                frames.append(gossip.pack(j, t, props[j].dmu, props[j].dls, props[j].n_core, self.keys[j]))
        self.stats["bytes_sent"] += len(frames) * gossip.FRAME_BYTES
        if self.sybil is not None and self.sybil.active(t):
            v = self.sybil.victim
            pool = self.streams[v].attack_pool(self.sybil.target, self.world.params(t, v))
            u = pool.mean(0) - self.dets[v].mu; u = u / np.linalg.norm(u) * self.sybil.scale * self.dets[v].s0
            fake_key = b"\x00" * 32
            for k in range(self.sybil.n_forged):
                frames.append(gossip.pack(k % n, t, u, 0.05, 200, fake_key))
            if self.sybil.replay:
                frames += self.frames_prev
        self.frames_prev = [f for f in frames[:n]]
        inboxes = [[] for _ in range(n)]
        for i in range(n):
            if not self.joined[i] or self.members[i].byzantine:
                continue
            peers = set(self.peers[i]) if pol.mode in ("foa", "balance") else {j for j in range(n) if j != i and self.members[j].short == self.members[i].short}
            keyring = {j: self.keys[j] for j in peers}
            seen = set()
            for f in frames:
                if self.loss and self.rng.random() < self.loss:
                    continue
                if pol.hmac:
                    res, why = gossip.verify(f, keyring, t)
                else:
                    h = gossip.HEAD.unpack(f[:-gossip.TAG])
                    res, why = ((h[1], np.array(h[4:20], dtype=np.float64), float(h[20]), h[2]), "ok") if h[1] in peers or h[1] >= n else (None, "not a peer")
                if res is None:
                    self.stats["rejected"][why] = self.stats["rejected"].get(why, 0) + 1
                    continue
                if pol.hmac and res[0] in seen:
                    continue
                seen.add(res[0])
                inboxes[i].append(res)
                self.stats["accepted"] += 1
        return inboxes
