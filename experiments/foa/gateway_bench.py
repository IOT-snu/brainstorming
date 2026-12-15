"""
Gateway cost and scale benchmark (E17). One gateway keeps one detector per device and runs FOA across
them. For fleets of n devices (the nine N-BaIoT devices repeated; cost does not depend on which traffic
a device sees) we time one learning cycle on one CPU core:
  score + propose   every device scores its 200-sample batch and proposes an update (any adaptive rule pays this)
  FOA step          consensus over K peers, agreement, budgets (the only extra cost FOA adds)
Peers: K = 8, 32, or every device of another vendor ("all").

Run: python3 gateway_bench.py        writes results/E17.json
"""
import json, os, platform, time
import numpy as np

import data
from data import Stream, Space
from detector import make_detector
from fleet import POLICIES
from foa_rule import FoaState, foa_step, consensus_direction

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results", "E17.json")
SIZES = (10, 50, 100, 250, 500, 1000)
KS = (8, 32, "all")
CYCLES = 3


def main():
    devs = data.available()
    space = Space(devs)
    streams = [Stream(s, space, seed=2) for s in devs]
    vend = [data.INFO[s]["vendor"] for s in devs]
    pol = POLICIES["foa"]
    prm = dict(g=1.0, b=0.0, h=1.0)
    batches = [st.train(50, (1.0, 0.0, 1.0)) for st in streams]
    res = dict(cpu=platform.processor() or platform.machine(), python=platform.python_version(), rows=[])
    for kind in ("centroid", "iforest", "kitsune"):
        dets = [make_detector(st.cal, kind) for st in streams]
        for n in SIZES:
            idx = [i % len(devs) for i in range(n)]
            for K in KS:
                if kind != "centroid" and K != 32:
                    continue
                rng = np.random.default_rng(0)
                peers = []
                for i in range(n):
                    cand = [j for j in range(n) if j != i and vend[idx[j]] != vend[idx[i]]]
                    if K != "all" and len(cand) > K:
                        cand = list(rng.choice(cand, K, replace=False))
                    peers.append(cand)
                states = [FoaState(16) for _ in range(n)]
                t_prop, t_foa = [], []
                for c in range(CYCLES):
                    t0 = time.perf_counter()
                    props = []
                    for i in range(n):
                        d = dets[idx[i]]
                        u = consensus_direction(states[i])
                        props.append(d.propose(batches[idx[i]], "auto", u))
                    t1 = time.perf_counter()
                    for i in range(n):
                        p = props[i]
                        foa_step(states[i], pol, dets[idx[i]].rho, 50 + c, p.dmu, p.dls,
                                 [props[j].dmu for j in peers[i]], [props[j].dls for j in peers[i]],
                                 p.along, p.dmed, p.dmed_noise)
                    t2 = time.perf_counter()
                    t_prop.append(t1 - t0); t_foa.append(t2 - t1)
                row = dict(detector=kind, n=n, K=K if K != "all" else "all", mean_peers=float(np.mean([len(p) for p in peers])),
                           propose_ms=1e3 * float(np.median(t_prop)), foa_ms=1e3 * float(np.median(t_foa)))
                row["foa_us_per_device"] = 1e3 * row["foa_ms"] / n
                row["total_ms"] = row["propose_ms"] + row["foa_ms"]
                res["rows"].append(row)
                print(json.dumps(row), flush=True)
    # FOA v2 state per device, as foa_state_t in the C core: C, R, m_ema, p_ema, Rref, Cref (16 floats each) and
    # 11 scalars (Cs, Rs, ms_ema, ps_ema, pa_ema, sig_ema, sigs_ema, lam, w, Rsref, Csref) = 428 bytes in float32
    res["state_bytes_per_device_float32"] = 4 * (6 * 16 + 11)
    res["proposal_bytes"] = 4 * 17
    with open(OUT, "w") as f:
        json.dump(res, f, indent=1)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
