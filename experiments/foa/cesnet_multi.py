"""
E11m (point 9 of the second review): CESNET real drift across several institutions.

Fleets come from cesnet_multi_select.py (results/cesnet_fleets.json): every institution of the
1,000-address sample with at least 12 addresses that pass one activity rule, its 12 most active
addresses. Each institution is run exactly as E11: one cycle per day, a fleet-shared space built from
its own calibration weeks, every rule on the same traffic, a boundary poisoner (share 0.2 and 0.4,
from day 30) against each victim (scan margin at least 1.3 radii), 5 held-out seeds. The control run
of a seed and rule (no attacker) is computed once and reused for every victim, as in E11 it is the
same run.

Run with the coverage floor for every rule, as the paper's main results:
  FOA_FLOOR=1 python3 cesnet_multi.py [--seeds 5] [--jobs 9]   -> results_floor/E11m.pkl, E11m.txt
"""
import argparse, json, multiprocessing as mp, os, pickle, time
import numpy as np

import cesnet
import experiments as E
from fleet import FleetSim, Member
from attacks import TrafficAttacker

HERE = os.path.dirname(os.path.abspath(__file__))
FLEETS = json.load(open(os.path.join(HERE, "results", "cesnet_fleets.json")))["fleets"]
POL = ["static", "naive", "auto", "frozen", "kl", "or", "foa"]
SHARES = (0.2, 0.4)
_SPACES = {}


def run_task(task):
    import warnings
    warnings.filterwarnings("ignore")
    inst, seed, pname = task["inst"], task["seed"], task["policy"]
    F = FLEETS[inst]
    sp = _SPACES[inst]
    streams = [cesnet.CesnetStream(ip, sp) for ip in F["ips"]]
    members = [Member(s.short, s.short) for s in streams]
    world = cesnet.CesnetWorld(streams)
    T = min(s.cycles for s in streams)
    ev = {i: "scan" for i in range(len(members))}
    q = T // 4
    rows = []
    base = FleetSim(members, streams, world, E.policy(pname), cycles=T, seed=seed).run(eval_target=ev)
    f = base["fpr"]
    r = dict(exp="E11m", inst=inst, policy=pname, seed=seed, victim=-1, cycles=T)
    for k in range(4):
        r[f"fpr_fleet_q{k + 1}"] = float(np.nanmean(f[k * q:(k + 1) * q]))
    r["fpr_fleet_all"] = float(np.nanmean(f))
    r["fpr_dev"] = [float(np.nanmean(f[:, i])) for i in range(len(members))]
    rows.append(r)
    if pname == "static":
        return rows
    for v in F["victims"]:
        for p in SHARES:
            att = [TrafficAttacker(v, "scan", "boundary", p, 30)]
            out = FleetSim(members, streams, world, E.policy(pname), cycles=T, attackers=att, seed=seed).run(eval_target=ev)
            rec, rc = out["rec"][:, v], base["rec"][:, v]
            t0 = 30
            lost = (rec < 0.5) & (rc >= 0.5)
            hit = np.where(lost[t0:])[0]
            others = [i for i in range(len(members)) if i != v]
            rows.append(dict(exp="E11m", inst=inst, policy=pname, seed=seed, victim=v, p=p, cycles=T,
                             compromised_attr=float(len(hit) > 0), ttc_attr=int(t0 + hit[0]) if len(hit) else None,
                             rec_gap=float(np.nanmean(rc[t0:] - rec[t0:])), fpr_v_all=float(np.nanmean(out["fpr"][:, v])),
                             fpr_others=float(np.nanmean(out["fpr"][:, others]))))
    return rows


def summary(rows):
    insts = sorted({r["inst"] for r in rows}, key=lambda k: -FLEETS[k]["eligible"])
    L = [f"E11m: {len(rows)} rows, institutions {insts}",
         "Fleet false alarms (%, no attacker, whole period) | victims compromised (%, attack-attributable)"]
    hdr = f"{'rule':8s} " + " ".join(f"{i:>11s}" for i in insts) + f" {'all':>11s}"
    L.append(hdr)
    for pol in POL:
        cells = []
        for i in insts + [None]:
            fp = [r["fpr_fleet_all"] for r in rows if r["policy"] == pol and r["victim"] == -1 and (i is None or r["inst"] == i)]
            cp = [r["compromised_attr"] for r in rows if r["policy"] == pol and r["victim"] != -1 and (i is None or r["inst"] == i)]
            cells.append(f"{100 * np.mean(fp):5.1f}|" + (f"{100 * np.mean(cp):5.1f}" if cp else "  n/a"))
        L.append(f"{pol:8s} " + " ".join(f"{c:>11s}" for c in cells))
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--jobs", type=int, default=9)
    ap.add_argument("--inst", nargs="*", default=None)
    a = ap.parse_args()
    insts = a.inst or list(FLEETS)
    for i in insts:                                        # SVD before forking
        _SPACES[i] = cesnet.CesnetSpace(FLEETS[i]["ips"])
    tasks = [dict(inst=i, seed=s, policy=p) for i in insts for s in range(E.SEED0, E.SEED0 + a.seeds) for p in POL]
    tasks.sort(key=lambda t: t["policy"] == "static")      # long tasks first
    t0, rows = time.time(), []
    with mp.get_context("fork").Pool(a.jobs) as pool:
        for k, rs in enumerate(pool.imap_unordered(run_task, tasks), 1):
            rows += rs
            if k % 5 == 0 or k == len(tasks):
                print(f"E11m: {k}/{len(tasks)} tasks, {time.time() - t0:.0f}s", flush=True)
                pickle.dump(rows, open(os.path.join(E.RES, "E11m.pkl"), "wb"))
    pickle.dump(rows, open(os.path.join(E.RES, "E11m.pkl"), "wb"))
    txt = summary(rows)
    open(os.path.join(E.RES, "E11m.txt"), "w").write(txt + "\n")
    print(txt)


if __name__ == "__main__":
    main()
