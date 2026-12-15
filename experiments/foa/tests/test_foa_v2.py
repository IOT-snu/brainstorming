"""
Tests of FOA v2 (the method section of the report (revision/FOA_Report_v3_gateway)): tethered budgets and stalled peers abstaining (M1).
Run from the repo root:  python3 -m pytest -q experiments/foa/tests   (also with FOA_FLOOR=1)

  (a) window guarantee: over any k cycles ||X(t+k) - X(t)|| <= (2 width + rate k) rho for every budgeted
      quantity X in {R, Rs, C, Cs}, for random step sequences and random device ages (v2), while v1's
      budgets let an old device move much further in a short window;
  (b) tether=False reproduces the v1 foa_step bit for bit (foa_step_v1 below is a verbatim copy of the
      committed v1 function);
  (c) a stalled peer (n_core below max(5, 0.1 * batch)) does not change the consensus; Byzantine frames
      (n_core 200) are kept.
"""
import copy, os, sys
from dataclasses import replace
import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from robust import aggregate, project_ball
from foa_rule import FoaState, foa_step, _weight
from fleet import FleetSim, Member, POLICIES, peer_counts
from synth import SynthStream, SynthWorld, D
import gossip


# ---------------------------------------------------------------- v1 reference, verbatim (git HEAD 891448d)
def foa_step_v1(st, pol, rho, tj, dmu, dls, peer_dmu, peer_dls, own_along=0.0, own_dmed=None, own_noise=0.0):
    """Returns (applied centre shift, applied log-spread change) and updates st in place.
    rho: calibrated alarm radius tau*s0; tj: cycles since the device joined; peer_*: verified peer proposals;
    own_along: eta * median projection of the device's core points on consensus_direction(st) (taken
    before this call), i.e. how far its own traffic moved along the fleet's drift."""
    al = pol.alpha
    D = st.D
    a, a_s, lam, w, ws = np.zeros(D), 0.0, 0.0, 0.0, 0.0
    K = len(peer_dmu)
    if K >= pol.k_min:
        M = np.asarray(peer_dmu, dtype=np.float64); S = np.asarray(peer_dls, dtype=np.float64)
        m = aggregate(M, pol.agg)
        ms = float(np.median(S))
        sig = float(np.median(np.linalg.norm(M - m, axis=1))) / np.sqrt(K)
        sig_s = 1.25 * 1.4826 * float(np.median(np.abs(S - ms))) / np.sqrt(K)
        st.m_ema = (1 - al) * st.m_ema + al * m
        st.ms_ema = (1 - al) * st.ms_ema + al * ms
        st.sig_ema = (1 - al) * st.sig_ema + al * sig
        st.sigs_ema = (1 - al) * st.sigs_ema + al * sig_s
        shrink = np.sqrt(al / (2 - al))                     # noise of an EMA relative to one sample
        if pol.signif:
            w = _weight(np.linalg.norm(st.m_ema) / max(st.sig_ema * shrink, 1e-12), pol.z0, pol.z1)
            ws = _weight(abs(st.ms_ema) / max(st.sigs_ema * shrink, 1e-12), pol.z0, pol.z1)
        else:
            w = ws = 1.0
        st.p_ema = (1 - al) * st.p_ema + al * np.asarray(dmu)
        st.ps_ema = (1 - al) * st.ps_ema + al * dls
        st.pa_ema = (1 - al) * st.pa_ema + al * own_along
        nm2 = float(st.m_ema @ st.m_ema)
        if nm2 > 0:
            if not pol.lam_gate:
                lam = 1.0
            elif pol.robust_lam:
                lam = float(np.clip(st.pa_ema / np.sqrt(nm2), 0.0, 1.0))
            else:
                lam = float(np.clip(st.p_ema @ st.m_ema / nm2, 0.0, 1.0))
        lam_s = 0.0
        if st.ms_ema != 0:
            lam_s = float(np.clip(st.ps_ema / st.ms_ema, 0.0, 1.0)) if pol.lam_gate else 1.0
        if pol.common_dir == "own" and own_dmed is not None:
            # Doubly robust common channel: the direction is the device's own robust (median) shift,
            # which a minority of its traffic cannot steer; the peers only decide how far along it to
            # go, up to the device's own robust magnitude. Byzantine peers can scale, not steer.
            st.g_ema = (1 - al) * st.g_ema + al * np.asarray(own_dmed)
            st.gn_ema = (1 - al) * st.gn_ema + al * own_noise
            ng = float(np.linalg.norm(st.g_ema))
            if pol.signif:     # significance of the device's OWN robust shift: no peer can move it
                w = _weight(ng / max(st.gn_ema * shrink, 1e-12), pol.z0, pol.z1)
            if ng > 0:
                u = st.g_ema / ng
                lam = float(np.clip(st.m_ema @ u / ng, 0.0, 1.0))
                a = w * lam * ng * u
            else:
                a = np.zeros(D)
            a_s = ws * lam_s * st.ms_ema
        else:
            a, a_s = w * lam * st.m_ema, ws * lam_s * st.ms_ema
        if pol.common_budget:
            a = project_ball(st.C + a, (pol.B0c + pol.Bc * tj) * rho) - st.C
            lim = pol.B0cs + pol.Bcs * tj
            a_s = float(np.clip(st.Cs + a_s, -lim, lim)) - st.Cs
        st.log["m_norm"] = float(np.linalg.norm(m) / rho)
    r, r_s = np.asarray(dmu) - a, dls - a_s
    if pol.residual == "budget" and pol.joint:
        L = pol.B0 + pol.B * tj
        Rn, Rsn = st.R + r, st.Rs + r_s
        used = float(np.linalg.norm(Rn)) / rho + abs(Rsn)
        k = min(1.0, L / used) if used > 0 else 1.0       # shrink the accumulated residual until it fits
        r_app, r_s_app = k * Rn - st.R, k * Rsn - st.Rs
    elif pol.residual == "budget":
        r_app = project_ball(st.R + r, (pol.B0 + pol.B * tj) * rho) - st.R
        lim = pol.B0s + pol.Bs * tj
        r_s_app = float(np.clip(st.Rs + r_s, -lim, lim)) - st.Rs
    elif pol.residual == "discard":
        r_app, r_s_app = np.zeros(D), 0.0
    else:
        r_app, r_s_app = r, r_s
    if pol.s_floor > 0:
        # Coverage floor: cancel as much of this cycle's shrinking as needed (residual first). Increments only
        # move toward zero, so both budgets still hold.
        deficit = np.log(pol.s_floor) - (st.Cs + st.Rs + a_s + r_s_app)
        if deficit > 0:
            k = min(deficit, max(-r_s_app, 0.0)); r_s_app += k; deficit -= k
            a_s += min(deficit, max(-a_s, 0.0))
    st.C, st.Cs = st.C + a, st.Cs + a_s
    st.R, st.Rs = st.R + r_app, st.Rs + r_s_app
    st.log.update(lam=lam, w=w, ws=ws, a=float(np.linalg.norm(a) / rho), r_app=float(np.linalg.norm(r_app) / rho),
                  R=float(np.linalg.norm(st.R) / rho), C=float(np.linalg.norm(st.C) / rho), Rs=st.Rs, Cs=st.Cs)
    return a + r_app, a_s + r_s_app


# ---------------------------------------------------------------- random inputs
CHANNELS = (("R", "B0", "B", True), ("Rs", "B0s", "Bs", False), ("C", "B0c", "Bc", True), ("Cs", "B0cs", "Bcs", False))


def random_inputs(rng, rho, drift):
    """One cycle's inputs: own proposal (sometimes a large push, as a poisoner would cause), peers (honest
    drift plus noise, sometimes Byzantine, K anywhere from 0 to 9)."""
    big = rng.random() < 0.3
    dmu = rng.normal(size=D) * rho * (rng.uniform(0.3, 3.0) if big else rng.uniform(0.0, 0.1)) + drift
    dls = float(rng.normal() * (0.5 if big else 0.02))
    K = int(rng.integers(0, 10))
    peers = [drift + rng.normal(size=D) * rho * 0.02 for _ in range(K)]
    if K and rng.random() < 0.2:
        peers[0] = rng.normal(size=D) * rho * 20                          # a Byzantine peer
    pls = [float(rng.normal() * 0.05) for _ in range(K)]
    along = float(rng.normal() * rho * 0.1 + (drift @ drift) ** 0.5)
    dmed = dmu + rng.normal(size=D) * 0.01 * rho
    return dmu, dls, peers, pls, along, dmed, float(abs(rng.normal()) * 0.01 * rho)


def trajectory(pol, seed, T=250, tj0=None):
    """Run foa_step on a random sequence; returns {channel: array (T+1, ...)} and the reference offsets."""
    rng = np.random.default_rng(seed)
    rho = float(rng.uniform(0.5, 20.0))
    tj0 = int(rng.integers(0, 20000)) if tj0 is None else tj0          # random device age at the window start
    st = FoaState(D)
    drift = rng.normal(size=D) * rho * float(rng.choice([0.0, 0.01, 0.1, 0.5]))
    traj = {c[0]: [copy.deepcopy(getattr(st, c[0]))] for c in CHANNELS}
    gap = {c[0]: [] for c in CHANNELS}
    for t in range(T):
        dmu, dls, peers, pls, along, dmed, noise = random_inputs(rng, rho, drift)
        foa_step(st, pol, rho, tj0 + t, dmu, dls, peers, pls, along, dmed, noise)
        for name, w, r, vec in CHANNELS:
            traj[name].append(copy.deepcopy(getattr(st, name)))
            if pol.tether:
                d = getattr(st, name) - getattr(st, name + "ref")
                gap[name].append(float(np.linalg.norm(d)) / rho if vec else abs(d))
    return rho, {k: np.array(v, dtype=np.float64) for k, v in traj.items()}, gap


def max_window_ratio(X, width, rate, rho):
    """max over t, k >= 1 of ||X(t+k) - X(t)|| / ((2 width + rate k) rho)."""
    X = X.reshape(len(X), -1)
    worst = 0.0
    for k in range(1, len(X)):
        mv = np.linalg.norm(X[k:] - X[:-k], axis=1).max()
        worst = max(worst, mv / ((2 * width + rate * k) * rho))
    return worst


POLS = [("default", {}), ("floor", dict(s_floor=1.0)), ("joint", dict(joint=True)),
        ("own", dict(common_dir="own")), ("nosig_nolam", dict(signif=False, lam_gate=False))]


# ---------------------------------------------------------------- (a) window guarantee
@pytest.mark.parametrize("label,kw", POLS)
def test_window_guarantee_any_age(label, kw):
    pol = replace(POLICIES["foa"], **kw)
    assert pol.tether
    for seed in range(6):
        rho, traj, gap = trajectory(pol, 100 * seed + len(label))
        for name, w, r, vec in CHANNELS:
            width, rate = getattr(pol, w), getattr(pol, r)
            scale = rho if vec else 1.0
            if pol.joint and name in ("R", "Rs"):
                continue                                              # checked jointly below
            assert max_window_ratio(traj[name], width, rate, scale) <= 1.0 + 1e-9, (label, seed, name)
            assert max(gap[name]) <= width + 1e-9, (label, seed, name)   # X stays in its tether ball/interval
        if pol.joint:     # ||dR||/rho + |dRs| <= 2 B0 + B k over any window
            R, Rs = traj["R"], traj["Rs"]
            for k in range(1, len(R)):
                mv = np.linalg.norm(R[k:] - R[:-k], axis=1) / rho + np.abs(Rs[k:] - Rs[:-k])
                assert mv.max() <= 2 * pol.B0 + pol.B * k + 1e-9


def test_window_guarantee_independent_of_age_and_v1_is_not():
    """Same inputs at age 0 and age 5000: v2 trajectories are identical (the age does not enter), v1's
    budget at age 5000 lets the residual jump far beyond the v2 window bound in one cycle."""
    v2 = POLICIES["foa"]
    _, young, _ = trajectory(v2, 7, T=120, tj0=0)
    _, old, _ = trajectory(v2, 7, T=120, tj0=5000)
    for name in young:
        assert np.array_equal(young[name], old[name])
    v1 = POLICIES["foa_v1"]
    rho, old1, _ = trajectory(v1, 7, T=120, tj0=5000)
    assert max_window_ratio(old1["R"], v1.B0, v1.B, rho) > 3.0


def test_honest_device_drift_within_rate_is_followed_exactly():
    """A device-only drift of at most `rate` per cycle (no peers) is applied in full, forever."""
    pol = POLICIES["foa"]
    rho = 3.0
    st = FoaState(D)
    u = np.ones(D) / np.sqrt(D)
    for t in range(3000):
        out, ols = foa_step(st, pol, rho, t, 0.99 * pol.B * rho * u, 0.99 * pol.Bs, [], [])
        assert np.allclose(out, 0.99 * pol.B * rho * u, rtol=0, atol=1e-12) and abs(ols - 0.99 * pol.Bs) < 1e-12


def test_floor_never_leaves_the_tether_interval():
    pol = replace(POLICIES["foa"], s_floor=1.0)
    for seed in range(5):
        rho, traj, gap = trajectory(pol, 900 + seed)
        assert max(gap["Rs"]) <= pol.B0s + 1e-12 and max(gap["Cs"]) <= pol.B0cs + 1e-12
        assert np.all(traj["Cs"] + traj["Rs"] >= -1e-12)                  # the floor itself still holds


# ---------------------------------------------------------------- (b) tether off == v1, bit for bit
V1_POLS = [("default", {}), ("floor", dict(s_floor=1.0)), ("joint", dict(joint=True)), ("joint_floor", dict(joint=True, s_floor=1.0)),
           ("own", dict(common_dir="own")), ("nocb", dict(common_budget=False)), ("discard", dict(residual="discard")),
           ("full", dict(residual="full")), ("meanlam", dict(robust_lam=False)), ("nolam", dict(lam_gate=False)),
           ("nosig", dict(signif=False)), ("mean", dict(agg="mean")), ("cwmed", dict(agg="cwmed"))]


@pytest.mark.parametrize("label,kw", V1_POLS)
def test_tether_off_reproduces_v1_exactly(label, kw):
    pol = replace(POLICIES["foa_v1"], **kw)
    assert not pol.tether
    for seed in range(4):
        rng = np.random.default_rng(seed)
        rho = float(rng.uniform(0.5, 20.0))
        a, b = FoaState(D), FoaState(D)
        drift = rng.normal(size=D) * rho * 0.05
        tj0 = int(rng.integers(0, 3000))
        for t in range(200):
            args = random_inputs(rng, rho, drift)
            dmu, dls, peers, pls, along, dmed, noise = args
            o1 = foa_step_v1(a, pol, rho, tj0 + t, dmu, dls, peers, pls, along, dmed, noise)
            o2 = foa_step(b, pol, rho, tj0 + t, dmu, dls, peers, pls, along, dmed, noise)
            assert np.array_equal(o1[0], o2[0]) and o1[1] == o2[1], (label, seed, t)
            for k in ("C", "R", "m_ema", "p_ema", "g_ema", "Cs", "Rs", "ms_ema", "ps_ema", "pa_ema", "gn_ema", "sig_ema", "sigs_ema"):
                assert np.array_equal(getattr(a, k), getattr(b, k)), (label, seed, t, k)
            assert np.all(b.Rref == 0) and np.all(b.Cref == 0) and b.Rsref == 0 and b.Csref == 0


# ---------------------------------------------------------------- (c) stalled peers abstain (M1)
def _sim(pol, n=7, seed=0, cycles=30):
    streams = [SynthStream(i, seed=seed) for i in range(n)]
    members = [Member(s.short, f"v{i}") for i, s in enumerate(streams)]
    v = np.ones(D) / np.sqrt(D) * 6
    sim = FleetSim(members, streams, SynthWorld(common=(v, 5, 60)), pol, cycles=cycles, seed=seed)
    sim.run()
    return sim


def _apply(sim, i, inbox, t=29):
    s2 = copy.deepcopy(sim)
    prop = s2.dets[i].propose(s2.streams[i].train(t, s2.world.params(t, i)), "auto", None)
    s2._nbatch = [200] * s2.n
    s2.apply_foa(i, t, prop, inbox)
    return s2


def test_threshold():
    pol = POLICIES["foa"]
    assert peer_counts(20, 200, pol) and not peer_counts(19, 200, pol)
    assert peer_counts(34, 333, pol) and not peer_counts(33, 333, pol)       # a poisoned batch of 200 + 133
    assert peer_counts(5, 30, pol) and not peer_counts(4, 30, pol)           # floor of 5 for small batches
    assert peer_counts(200, 200, pol)                                        # what Byzantine frames claim


@pytest.mark.parametrize("name", ["foa", "foa_v1"])
def test_stalled_peer_does_not_change_consensus(name):
    sim = _sim(POLICIES[name])
    rng = np.random.default_rng(3)
    honest = [(j, rng.normal(size=D) * 0.05 + 0.1, float(rng.normal() * 0.01), 150) for j in (1, 2, 3)]
    stalled = [(4, np.zeros(D), 0.0, 0), (5, np.zeros(D), 0.0, 19)]          # silent-like and just below 20
    base = _apply(sim, 0, honest)
    with_stalled = _apply(sim, 0, honest + stalled)
    for k in ("C", "R", "m_ema", "Cs", "Rs", "ms_ema", "sig_ema", "sigs_ema", "Rref", "Cref"):
        assert np.array_equal(getattr(base.st[0], k), getattr(with_stalled.st[0], k)), k
    assert np.array_equal(base.dets[0].mu, with_stalled.dets[0].mu) and base.dets[0].s == with_stalled.dets[0].s
    assert with_stalled.stats["m1_frames"] == base.stats["m1_frames"] + 2
    # without M1 the zero votes do enter the consensus (the flaw M1 removes)
    no_m1 = replace(POLICIES[name], abstain=False)
    sim2 = _sim(no_m1)
    a, b = _apply(sim2, 0, honest), _apply(sim2, 0, honest + stalled)
    assert not np.array_equal(a.st[0].m_ema, b.st[0].m_ema)


def test_too_few_valid_peers_means_no_consensus():
    """K_eff below k_min after M1: no common step at all, as with silent peers."""
    sim = _sim(POLICIES["foa"])
    honest = [(1, np.ones(D) * 0.1, 0.0, 150)]
    stalled = [(4, np.zeros(D), 0.0, 3), (5, np.zeros(D), 0.0, 3)]
    a, b = _apply(sim, 0, honest), _apply(sim, 0, honest + stalled)
    assert np.array_equal(a.st[0].m_ema, sim.st[0].m_ema)                    # K_eff = 1 < k_min: EMA untouched
    assert np.array_equal(a.st[0].m_ema, b.st[0].m_ema) and np.array_equal(a.dets[0].mu, b.dets[0].mu)
    assert b.stats["m1_kmin"] == a.stats["m1_kmin"] + 1


def test_byzantine_frames_unaffected_by_m1():
    from attacks import Byzantine, TrafficAttacker
    streams = [SynthStream(i, seed=0) for i in range(7)]
    members = [Member(s.short, f"v{i}", byzantine=(i in (1, 2))) for i, s in enumerate(streams)]
    byz = Byzantine([1, 2], 0, "atk", t0=5)
    sim = FleetSim(members, streams, SynthWorld(), POLICIES["foa"], cycles=20, byzantine=byz,
                   attackers=[TrafficAttacker(0, "atk", "boundary", 0.3, t0=5)], seed=0)
    for t in (0, 10):        # before and during the Byzantine attack: their frames claim n_core = 200
        inb = sim._gossip(t, [None] * 7)
        byz = [[f for f in box if f[0] in (1, 2)] for box in inb]
        assert sum(map(len, byz)) > 0
        assert all(len(sim.usable_peers(b)) == len(b) for b in byz)


def test_fleet_stalled_device_is_left_out():
    """A device that jumps far away (all of its traffic alarmed, n_core = 0) is left out of every other
    device's consensus each cycle; with M1 the others then match the run where that device sends nothing."""
    def run(pol, idio, drop):
        streams = [SynthStream(i, seed=1) for i in range(7)]
        members = [Member(s.short, f"v{i}") for i, s in enumerate(streams)]
        v = np.ones(D) / np.sqrt(D) * 6
        sim = FleetSim(members, streams, SynthWorld(common=(v, 10, 80), idio=idio), pol, cycles=100, seed=1)
        if drop:     # device 3 silent from the jump on: its frames never reach anyone
            orig = sim._gossip
            def g(t, props):
                inb = orig(t, props)
                return [[f for f in box if f[0] != 3 or t < 21] for box in inb]
            sim._gossip = g
        return sim, sim.run(eval_target={i: "atk" for i in range(7)})
    jump = {3: (np.ones(D) * 10, 20, 21)}
    s_stall, o_stall = run(POLICIES["foa"], jump, False)
    s_silent, o_silent = run(POLICIES["foa"], jump, True)
    others = [0, 1, 2, 4, 5, 6]
    assert o_stall["m1"][21:, others].min() >= 1                              # device 3's frame dropped by everyone
    assert o_stall["m1"][:21].sum() == 0
    assert np.array_equal(o_stall["disp"][:, others], o_silent["disp"][:, others])
    assert np.array_equal(o_stall["spread"][:, others], o_silent["spread"][:, others])
