"""
Extract the per-cycle FOA lines of the board-attack runs (28-29 Nov 2026) into one small CSV.
Each run folder holds one sub-folder per rule (foa, ciota, lone, nopeers) with COM10/18/19.log.
  python3 extract.py SE2=<path to SEX2> SEX5=<path to SEX5> SEX6=<path to SEX6>  -> cycles.csv
Node 1 (COM18) is the attacked board; nodes 0 and 2 are not attacked.
"""
import csv, os, sys

PORT = {0: "COM10.log", 1: "COM18.log", 2: "COM19.log"}
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cycles.csv")
with open(out, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["run", "rule", "node", "cycle", "alarm", "n_core", "peers", "s_ratio", "disp",
                "us_propose", "us_step", "us_mac", "us_verify", "rejected"])
    for arg in sys.argv[1:]:
        run, folder = arg.split("=", 1)
        for rule in ("foa", "ciota", "lone", "nopeers"):
            for node, port in PORT.items():
                seen = set()
                p = os.path.join(folder, rule, port)
                if not os.path.exists(p):
                    continue
                for line in open(p, encoding="utf-8", errors="replace"):
                    i = line.find(f"FOA,{node},")
                    if i < 0:
                        continue
                    v = line[i:].strip().split(",")
                    if len(v) < 18:
                        continue
                    try:
                        r = [float(x) for x in v[1:18]]
                    except ValueError:
                        continue
                    if not (0 <= r[3] <= 1) or r[1] in seen:
                        continue
                    seen.add(r[1])
                    w.writerow([run, rule, node, int(r[1]), r[3], int(r[4]), int(r[5]), r[10], r[11],
                                int(r[12]), int(r[13]), int(r[14]), int(r[15]), int(r[16])])
print("wrote", out)
