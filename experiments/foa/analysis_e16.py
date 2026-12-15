"""Summary of E16 (infected device poisons its own detector, share 0.5 to 0.9) next to E3 (share 0.1 to 0.4).
Writes results/E16.txt."""
import os, pickle
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, os.environ.get("FOA_RESDIR", "results"))
POLS = ["auto", "or", "frozen", "kl", "foa"]
NAME = dict(auto="RTTAD-style update", or_="DriftXpert-style gate", frozen="WARDEN-style reserve", kl="Alarm switch-off", foa="FOA")


def first(v):
    return v[0] if isinstance(v, (list, tuple)) else v


def load(e):
    return [r for r, _ in pickle.load(open(os.path.join(RES, f"{e}.pkl"), "rb"))]


def rate(rows, **f):
    v = [r["compromised_attr"] for r in rows if all(r.get(k) == x for k, x in f.items()) and r.get("compromised_attr") is not None]
    return (100 * float(np.mean(v)), len(v)) if v else (float("nan"), 0)


def main():
    e16, e3 = load("E16"), load("E3")
    L = ["Victims compromised (%), strong drift, 7 victims, 10 held-out seeds (attack-attributable)"]
    L.append(f"{'rule':24s} " + " ".join(f"p={p:<5}" for p in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.75, 0.9)) + "  | E16 all  bound")
    for pol in POLS:
        cells = [rate(e3, policy=pol, p=p)[0] for p in (0.1, 0.2, 0.3, 0.4)] + [rate(e16, policy=pol, p=p)[0] for p in (0.5, 0.6, 0.75, 0.9)]
        allr, n = rate(e16, policy=pol)
        bv = sum(int(r.get("bound_violations") or 0) for r in e16 if r["policy"] == pol)
        L.append(f"{NAME.get(pol if pol != 'or' else 'or_'):24s} " + " ".join(f"{c:7.1f}" for c in cells) + f"  | {allr:5.1f} (n={n})  {bv}")
    L.append("")
    L.append("E16 by attacker (all shares 0.5 to 0.9):")
    for pol in POLS:
        L.append(f"{NAME.get(pol if pol != 'or' else 'or_'):24s} " + " ".join(f"{m}={rate(e16, policy=pol, mode=m)[0]:5.1f}" for m in ("boundary", "core", "mimicry")))
    L.append("")
    L.append("Median cycles to compromise (compromised runs only), E16:")
    for pol in POLS:
        t = [first(r["ttc_attr"]) for r in e16 if r["policy"] == pol and first(r.get("ttc_attr")) is not None]
        L.append(f"{NAME.get(pol if pol != 'or' else 'or_'):24s} median {np.median(t) if t else float('nan'):6.1f}  min {min(t) if t else float('nan')}  runs {len(t)}")
    txt = "\n".join(L)
    open(os.path.join(RES, "E16.txt"), "w").write(txt + "\n")
    print(txt)


if __name__ == "__main__":
    main()
