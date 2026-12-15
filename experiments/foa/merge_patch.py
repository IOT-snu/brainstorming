"""Replace the rows of the policies in <exp>_patch.pkl inside <exp>.pkl (and rewrite <exp>.csv).
Rows are matched on every field except the measured ones, so a patch run must use the same grid.
    FOA_FLOOR=1 FOA_ONLY=foa,foa_v1 python3 experiments.py E3 --jobs 8 && FOA_FLOOR=1 python3 merge_patch.py E3"""
import csv, os, pickle, sys
import experiments as E

ID = ("exp", "policy", "seed", "victim", "mode", "p", "scenario", "device", "infected", "drift", "attacker", "kind", "f",
      "K", "traffic", "loss", "k", "frac", "focal", "age", "join", "detector", "inst", "ip", "fleet")


def key(r):
    return tuple((k, str(r.get(k))) for k in ID)


for e in sys.argv[1:]:
    base = os.path.join(E.RES, f"{e}.pkl"); patch = os.path.join(E.RES, f"{e}_patch.pkl")
    rows, new = pickle.load(open(base, "rb")), pickle.load(open(patch, "rb"))
    pols = {r["policy"] for r, _ in new}
    idx = {}
    for i, (r, _) in enumerate(rows):
        if r["policy"] in pols:
            idx.setdefault(key(r), []).append(i)
    nk = {}
    for r, tr in new:
        nk.setdefault(key(r), []).append((r, tr))
    assert set(idx) == set(nk), f"{e}: keys differ ({len(set(idx) ^ set(nk))})"
    for k, ii in idx.items():
        assert len(ii) == len(nk[k]) == 1, f"{e}: ambiguous key {k}"
        for i, rt in zip(ii, nk[k]):
            rows[i] = rt
    pickle.dump(rows, open(base, "wb"))
    keys = []
    for r, _ in rows:
        keys += [k for k in r if k not in keys]
    with open(os.path.join(E.RES, f"{e}.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys); w.writeheader()
        for r, _ in rows:
            w.writerow({k: (round(v, 5) if isinstance(v, float) else v) for k, v in r.items()})
    print(f"{e}: replaced {sum(len(v) for v in idx.values())} rows of {sorted(pols)}")
