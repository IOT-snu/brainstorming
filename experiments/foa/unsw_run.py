"""
E18: FOA on a real gateway fleet (UNSW IoT attack data, see unsw.py). Real traffic, real drift over
5 to 7 weeks, real devices of nine vendors behind one gateway, real ARP-spoofing attack traffic.
Modelled: only the poisoner (boundary, core and mimicry, from two days after calibration).

Victims: every device whose held-out ARP spoofing sits at least 1.3 alarm radii out under its
calibrated static detector (the rule of the main experiments): 8 of the 10 (Samsung camera 0.92 and
Hue bulb 0.97 stay in the fleet as peers only).
Each rule is run with and without the coverage floor where it applies. Held-out seeds 2 to 6.

Run: python3 unsw_run.py  -> results/E18.pkl, results/E18.txt
"""
import multiprocessing as mp, os, pickle, sys, time
import numpy as np

import experiments as E
from fleet import FleetSim, Member, variant
from attacks import TrafficAttacker
import unsw

for base in ("auto", "frozen", "foa"):
    E.VARIANTS[f"{base}_floor"] = variant(base, f"{base}_floor", s_floor=1.0)
POL = ["static", "naive", "auto", "auto_floor", "frozen", "kl", "or", "foa", "foa_floor"]
ATT = [p for p in POL if p != "static"]
VICTIMS = {"A": [0, 1, 3, 4], "B": [1, 2, 3, 4]}         # Samsung camera (0.92) and Hue bulb (0.97) excluded: margin < 1.3
T_ATT = 24                                                # two days after calibration
FLEETS = {}


def get(name):
    if name not in FLEETS:
        FLEETS[name] = unsw.build(name)
    return FLEETS[name]


def run_task(task):
    import warnings
    warnings.filterwarnings("ignore")
    devs, space, streams = get(task["fleet"])
    members = [Member(d[1], d[2]) for d in devs]
    world = unsw.UnswWorld()
    T = min(s.cycles for s in streams)
    attackers = [TrafficAttacker(a["victim"], "real", a["mode"], a["p"], T_ATT) for a in task.get("attackers", [])]
    victims = sorted({a.victim for a in attackers})
    others = [i for i in range(len(members)) if i not in victims]
    ev = {i: "real" for i in range(len(members))}
    q = T // 4
    rows = []
    for pname in task["policies"]:
        out = FleetSim(members, streams, world, E.policy(pname), cycles=T, attackers=attackers, seed=task["seed"]).run(eval_target=ev)
        r = dict(task.get("tags", {}), exp="E18", fleet=task["fleet"], policy=pname, seed=task["seed"])
        f = out["fpr"]
        for k in range(4):
            r[f"fpr_fleet_q{k + 1}"] = float(np.nanmean(f[k * q:(k + 1) * q][:, others]))
        r["fpr_fleet_all"] = float(np.nanmean(f[:, others]))
        tr = dict(fpr_fleet=np.nanmean(f[:, others], 1).astype(np.float32), fpr_dev=f.astype(np.float32))
        if victims:
            ctrl = FleetSim(members, streams, world, E.policy(pname), cycles=T, seed=task["seed"]).run(eval_target=ev)["rec"]
            rec, rc = out["rec"][:, victims], ctrl[:, victims]
            lost = (rec < 0.5) & (rc >= 0.5)
            hit = np.where(lost[T_ATT:, 0])[0]
            r["ttc_attr"] = int(T_ATT + hit[0]) if len(hit) else None
            r["compromised_attr"] = float(len(hit) > 0)
            r["fpr_v_all"] = float(np.nanmean(out["fpr"][:, victims]))
            tr["rec"] = rec[:, 0].astype(np.float32)
        rows.append((r, tr))
    return rows


def tasks(seeds=5):
    T = []
    for s in range(E.SEED0, E.SEED0 + seeds):
        for F in "AB":
            T.append(dict(fleet=F, seed=s, policies=POL, tags=dict(victim=-1)))
            for v in VICTIMS[F]:
                for mode in ("boundary", "core", "mimicry"):
                    for p in (0.2, 0.4):
                        T.append(dict(fleet=F, seed=s, attackers=[dict(victim=v, mode=mode, p=p)], policies=ATT,
                                      tags=dict(victim=v, mode=mode, p=p)))
    return T


def report(rows):
    def m(key, **f):
        v = [r[key] for r, _ in rows if all(r.get(a) == b for a, b in f.items()) and r.get(key) is not None]
        return 100 * np.nanmean(v) if v else float("nan")
    L = [f"{len(rows)} runs. Fleet false alarms, no attacker (%): all | q1 q2 q3 q4  ||  compromised (%): all, boundary, core, mimicry"]
    for F in ("A", "B", None):
        L.append(f"-- fleet {F or 'A+B'}")
        for p in POL:
            kw = dict(policy=p) if F is None else dict(policy=p, fleet=F)
            fp = f"{m('fpr_fleet_all', victim=-1, **kw):5.1f} | " + " ".join(f"{m(k, victim=-1, **kw):5.1f}" for k in ("fpr_fleet_q1", "fpr_fleet_q2", "fpr_fleet_q3", "fpr_fleet_q4"))
            cp = "  n/a" if p == "static" else " ".join(f"{m('compromised_attr', **kw, **({'mode': md} if md else {})):5.1f}" for md in (None, "boundary", "core", "mimicry"))
            L.append(f"{p:12s} {fp} || {cp}")
    return "\n".join(L)


if __name__ == "__main__":
    quick = "--quick" in sys.argv
    for F in "AB":
        get(F)                                        # SVD before forking
    TT = tasks(1 if quick else 5)
    if quick:
        TT = TT[:3]
    t0 = time.time()
    rows = []
    with mp.get_context("fork").Pool(9) as pool:
        for k, rs in enumerate(pool.imap_unordered(run_task, TT)):
            rows += rs
            if (k + 1) % 20 == 0:
                print(f"E18: {k + 1}/{len(TT)} tasks, {time.time() - t0:.0f}s", flush=True)
    name = "E18_quick" if quick else "E18"
    pickle.dump(rows, open(os.path.join(E.RES, f"{name}.pkl"), "wb"))
    txt = report(rows)
    open(os.path.join(E.RES, f"{name}.txt"), "w").write(txt + "\n")
    print(txt)
