"""
E11f: CESNET real drift with and without the coverage floor (spread never below its calibrated value).

On CESNET the static detector raised fewer false alarms than every protected adaptive rule (E11). The
adaptive rules' false alarms rise in the second month and stay up, also without an attacker. This run
tests whether that comes from the same spread ratchet the boards showed (core-only learning may shrink
the spread freely on repetitive traffic): the same tasks as E11, each rule with and without the floor.
Same held-out seeds (2 to 6) and victims as E11.

Run: python3 cesnet_floor.py   -> results/E11f.pkl, results/E11f.txt
"""
import multiprocessing as mp, os, pickle
import numpy as np
import experiments as E
from fleet import variant

for base in ("auto", "frozen", "foa"):
    E.VARIANTS[f"{base}_floor"] = variant(base, f"{base}_floor", s_floor=1.0)
POL = ["static", "naive", "auto", "auto_floor", "frozen", "frozen_floor", "foa", "foa_floor"]
ATT = [p for p in POL if p != "static"]


def tasks(seeds=5):
    T = []
    for s in range(E.SEED0, E.SEED0 + seeds):
        T.append(dict(exp="E11f", seed=s, policies=POL, tags=dict(victim=-1)))
        for v in E.CESNET_VICTIMS:
            for p in (0.2, 0.4):
                T.append(dict(exp="E11f", seed=s, attackers=[dict(victim=v, p=p)], policies=ATT, tags=dict(victim=v, p=p)))
    return T


if __name__ == "__main__":
    import cesnet
    E._CSPACE = cesnet.CesnetSpace(E.CESNET_IPS)      # SVD before forking (LAPACK in a forked child can hang)
    with mp.get_context("fork").Pool(9) as pool:
        rows = [r for rs in pool.imap_unordered(E.run_cesnet_task, tasks()) for r in rs]
    pickle.dump(rows, open(os.path.join(E.RES, "E11f.pkl"), "wb"))
    m = lambda key, **f: 100 * np.nanmean([r[key] for r, _ in rows if all(r.get(a) == b for a, b in f.items()) and r.get(key) is not None])
    L = [f"{len(rows)} runs. Fleet FPR (no attacker): all, q1..q4 | victims compromised (attack-attributable)"]
    for p in POL:
        fp = " ".join(f"{m(k, policy=p, victim=-1):5.1f}" for k in ("fpr_fleet_all", "fpr_fleet_q1", "fpr_fleet_q2", "fpr_fleet_q3", "fpr_fleet_q4"))
        comp = f"{m('compromised_attr', policy=p):5.1f}" if p != "static" else "  n/a"
        L.append(f"{p:14s} {fp} | {comp}")
    open(os.path.join(E.RES, "E11f.txt"), "w").write("\n".join(L) + "\n")
    print("\n".join(L))
