"""
Held-out runs (seeds 2 to 11) of the 2024-2026 baselines re-implemented in baselines.py (MedBN-style,
Adaptive-NAD-style, Mateen-style with a fooled and with an oracle labeller, BALANCE-style), on the same grids
as the main experiments, appended to results_floor/<exp>.pkl so every table compares them on identical
tasks. Their settings are the papers' defaults; nothing was tuned on our side (revision/NEW_BASELINES.md).

    OMP_NUM_THREADS=1 FOA_FLOOR=1 python3 newbase_run.py E3 E16 E2 E1 ... [--jobs 8]
Writes results_floor/<exp>_newbase.pkl, then appends its rows to results_floor/<exp>.pkl (once: rows of these
policies already in the file are replaced) and rewrites the CSV.
"""
import argparse, csv, multiprocessing as mp, os, pickle, time
import experiments as E

NEW = ["medbn", "anad", "mateen_fooled", "mateen_oracle", "balance"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("exps", nargs="+")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--policies", default=None, help="comma list (default: the five new baselines)")
    a = ap.parse_args()
    global NEW
    if a.policies:
        NEW = a.policies.split(",")
    for name in E.data.available():
        E.data.raw(name)
    E.space()
    for e in a.exps:
        tasks = [dict(t, policies=list(NEW), traces=False) for t in E.grid(e, 10)]
        t0, rows = time.time(), []
        with mp.get_context("fork").Pool(a.jobs) as pool:
            for k, rs in enumerate(pool.imap_unordered(E.run_task, tasks, chunksize=1)):
                rows += rs
                if (k + 1) % max(1, len(tasks) // 10) == 0:
                    print(f"{e}: {k + 1}/{len(tasks)} tasks, {time.time() - t0:.0f}s", flush=True)
        pickle.dump(rows, open(os.path.join(E.RES, f"{e}_newbase.pkl"), "wb"))
        base_p = os.path.join(E.RES, f"{e}.pkl")
        base = [x for x in pickle.load(open(base_p, "rb")) if x[0].get("policy") not in NEW]
        base += rows
        pickle.dump(base, open(base_p + ".tmp", "wb")); os.replace(base_p + ".tmp", base_p)   # atomic for readers
        keys = []
        for r, _ in base:
            keys += [k for k in r if k not in keys]
        with open(os.path.join(E.RES, f"{e}.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys); w.writeheader()
            for r, _ in base:
                w.writerow({k: (round(v, 5) if isinstance(v, float) else v) for k, v in r.items()})
        print(f"{e}: {len(tasks)} tasks, {len(rows)} runs in {time.time() - t0:.0f}s; appended to {e}.pkl", flush=True)
    print("NEWBASEDONE", flush=True)


if __name__ == "__main__":
    main()
