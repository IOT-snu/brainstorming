"""Keep the v2 lambda<=1 held-out rows as the foa_lam1 ablation: copy every 'foa' row of results_floor/<exp>.pkl
under policy 'foa_lam1' (run BEFORE the lambda<=3 patch replaces the 'foa' rows). Idempotent."""
import csv, os, pickle, sys
import experiments as E
for e in sys.argv[1:]:
    p = os.path.join(E.RES, f"{e}.pkl")
    rows = pickle.load(open(p, "rb"))
    if any(r["policy"] == "foa_lam1" for r, _ in rows):
        print(e, "already has foa_lam1"); continue
    add = [(dict(r, policy="foa_lam1"), tr) for r, tr in rows if r["policy"] == "foa"]
    rows += add
    pickle.dump(rows, open(p, "wb"))
    keys = []
    for r, _ in rows:
        keys += [k for k in r if k not in keys]
    with open(os.path.join(E.RES, f"{e}.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys); w.writeheader()
        for r, _ in rows:
            w.writerow({k: (round(v, 5) if isinstance(v, float) else v) for k, v in r.items()})
    print(e, "added", len(add), "foa_lam1 rows")
