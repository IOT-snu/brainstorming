"""
Record test vectors from the Python reference so host_test.c can check the C implementation.

Each case is one cycle of one device: detector state, its batch, its verified peer proposals (after
the caller's M1 filter, as foa_step receives them), and what Python computed (proposal, FOA output,
FOA state after, tether references included). Cases come from synthetic fleets with honest drift, a
boundary poisoner on the traced device, heavy packet loss (so the peer count varies and sometimes
falls below k_min), a late attacker on an older device, and a fast common drift with one peer that
stalls for good (so M1 leaves it out of the traced device's inbox). The file holds three sections:
FOA v2 (tether = 1) and FOA v1 (tether = 0) on the same scenarios, and FOA v2 with tight common-channel
budgets (so the common tether is active, which the default budgets rarely reach on synthetic drift);
host_test.c checks all of them.
Also records gossip frames for byte-level comparison.

Run from the repo root:  python3 firmware/make_vectors.py  ->  firmware/vectors.bin
"""
import os, struct, sys
import numpy as np
from dataclasses import replace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "experiments", "foa"))
from synth import SynthStream, SynthWorld, D
from fleet import FleetSim, Member, POLICIES
from attacks import TrafficAttacker
import gossip

FLOOR = float(os.environ.get("S_FLOOR", "1.0"))
# (seed, loss, cycles, attack start, first cycle kept, common drift (norm, t0, t1), stalled peer)
SCEN = ((0, 0.0, 160, 30, 0, (6, 30, 130), None),
        (1, 0.0, 160, 30, 0, (6, 30, 130), None),
        (2, 0.85, 160, 30, 0, (6, 30, 130), None),          # heavy loss: K varies, often below k_min
        (3, 0.0, 200, 150, 140, (6, 30, 130), None),        # device attacked late (v1's budgets have grown)
        (4, 0.0, 160, 30, 0, (8, 30, 40), 3))               # fast drift; peer 3 jumps away at 60 and stalls
TIGHT = dict(B0c=0.08, Bc=0.004, B0cs=0.002, Bcs=0.0001)
SECTIONS = ((replace(POLICIES["foa"], s_floor=FLOOR), SCEN),                     # v2
            (replace(POLICIES["foa_v1"], s_floor=FLOOR), SCEN),                  # v1
            (replace(POLICIES["foa"], s_floor=FLOOR, **TIGHT), (SCEN[0], SCEN[4])))   # v2, common tether active
F = lambda xs: struct.pack(f"<{len(xs)}f", *[float(x) for x in xs])
I = lambda *xs: struct.pack(f"<{len(xs)}i", *xs)
ST = ("C", "R", "m_ema", "p_ema")
SC = ("Cs", "Rs", "ms_ema", "ps_ema", "pa_ema", "sig_ema", "sigs_ema")
REF = ("Rref", "Cref")
REFS = ("Rsref", "Csref")


def state_bytes(st):
    return (b"".join(F(np.asarray(st[k])) for k in ST) + F([st[k] for k in SC])
            + b"".join(F(np.asarray(st[k])) for k in REF) + F([st[k] for k in REFS]))


def record(pol, seed, loss, cycles, t0, keep_from, drift, stalled, n=7):
    norm, d0, d1 = drift
    v = np.random.default_rng(seed).normal(size=D); v = v / np.linalg.norm(v) * norm
    streams = [SynthStream(i, seed=seed) for i in range(n)]
    members = [Member(s.short, f"v{i}") for i, s in enumerate(streams)]
    idio = {stalled: (np.ones(D) * 10, 60, 61)} if stalled is not None else None
    sim = FleetSim(members, streams, SynthWorld(common=(v, d0, d1), idio=idio), pol, cycles=cycles,
                   attackers=[TrafficAttacker(0, "atk", "boundary", 0.3, t0=t0)], loss=loss, seed=seed, trace_device=0)
    out = sim.run()
    return sim.dets[0], [c for c in sim.trace if c["t"] >= keep_from], int(out["m1"][keep_from:, 0].astype(bool).sum())


def section(pol, scenarios):
    cases, det, m1 = [], None, 0
    for sc in scenarios:
        det, tr, k = record(pol, *sc)
        cases += [(det, c) for c in tr]
        m1 += k
    out = bytearray()
    out += I(len(cases))
    d0 = cases[0][0]
    out += F(list(d0.mu0) + [d0.s0, d0.tau, d0.c, d0.kappa, d0.beta, d0.f0, d0.eta])
    out += F([pol.B0, pol.B, pol.B0s, pol.Bs, pol.B0c, pol.Bc, pol.B0cs, pol.Bcs, pol.alpha, pol.z0, pol.z1, pol.s_floor, getattr(pol, "lam_max", 1.0)])
    out += I(pol.k_min, int(pol.lam_gate), int(pol.signif), int(pol.common_budget), int(pol.robust_lam), int(pol.tether), int(getattr(pol, "cs_grow", True)))
    for det, c in cases:
        X, peers = c["batch"], c["peers"]
        out += I(c["tj"], len(X), len(peers))
        out += F(list(det.mu0) + [det.s0, det.tau, det.c, det.kappa, det.beta, det.f0, det.eta])
        out += F(list(c["mu"]) + [c["s"]])
        out += state_bytes(c["st_in"])
        out += F(X.ravel())
        out += F(np.array([p[0] for p in peers]).ravel()) + F([p[1] for p in peers])
        p = c["prop"]
        out += F(list(p.dmu) + [p.dls, p.along]) + I(p.n_core)
        out += F(list(c["out_dmu"]) + [c["out_dls"]])
        out += state_bytes(c["st_out"])
    return out, len(cases), m1


def main():
    out = bytearray(b"FOAV2\0\0\0")
    out += I(len(SECTIONS))
    n_cases = []
    for pol, scen in SECTIONS:
        sec, n, m1 = section(pol, scen)
        out += sec
        n_cases.append(f"{n} ({m1} with a peer left out by M1)")
    keys = gossip.keys(4, seed=9)
    rng = np.random.default_rng(5)
    frames = []
    for k in range(32):
        snd, cyc = k % 4, int(rng.integers(0, 1 << 31))
        dmu = rng.normal(size=D).astype(np.float32); dls = float(np.float32(rng.normal() * 0.01)); nc = int(rng.integers(0, 300))
        frames.append((snd, cyc, dmu, dls, nc, keys[snd], gossip.pack(snd, cyc, dmu, dls, nc, keys[snd])))
    out += I(len(frames))
    for snd, cyc, dmu, dls, nc, key, fr in frames:
        out += struct.pack("<BI", snd, cyc) + F(dmu) + F([dls]) + struct.pack("<H", nc) + key + fr
    path = os.path.join(HERE, "vectors.bin")
    open(path, "wb").write(bytes(out))
    print(f"wrote {path}: v2 {n_cases[0]}, v1 {n_cases[1]}, v2 tight common budgets {n_cases[2]} cycles; "
          f"{len(frames)} frames, {len(out)} bytes")


if __name__ == "__main__":
    main()
