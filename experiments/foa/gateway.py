"""
FOA on a real gateway: raw packets in, one detector per device, FOA across them.

The gateway reads packets from pcap files (offline, reproducible) or from a live interface (through
`tcpdump -w - -U`, which needs root), computes N-BaIoT's 115 damped statistics per packet
(afterimage.py) and gives each packet's row to the known device that sent or received it. Every
`cycle_s` seconds of packet time it ends a learning cycle:

  calibration   the first `calib_cycles` cycles: rows are only collected. Then a shared 16-D whitened
                basis is fitted on all devices' calibration rows (as data.Space does for N-BaIoT) and
                each device gets its own detector.
  every cycle   for each rule in RULES, each device scores its batch (alarm share is logged), proposes
                an update and applies it: "static" never adapts, "auto" applies its own proposal (the
                RTTAD-style update), "foa" runs the FOA step with the proposals of active, enrolled
                devices of other vendors as peers, with the coverage floor (as on the boards).

Every rule sees exactly the same packets. Output: one CSV row per (cycle, device, rule).

  python3 gateway.py --devices devices.json --pcap day1.pcap day2.pcap --out gw.csv
  sudo python3 gateway.py --devices devices.json --iface en0 --out live.csv

devices.json: {"devices": [{"mac": "aa:bb:cc:dd:ee:ff", "name": "cam1", "vendor": "A"}, ...],
               "cycle_s": 60, "calib_cycles": 30, "batch": 200, "min_rows": 10, "detector": "centroid"}
Optional per-device "enrolled": false keeps a device out of every peer group (spoofed or unknown).
"""
import argparse, copy, csv, json, subprocess, sys
from dataclasses import replace
import numpy as np

from afterimage import AfterImage, read_pcap
from detector import make_detector
from fleet import POLICIES
from foa_rule import FoaState, foa_step, consensus_direction
from data import signlog, D_PCA

RULES = ("static", "auto", "foa")


class LiveSpace:
    """Shared whitened basis fitted on calibration rows, each device centred on itself (data.Space)."""

    def __init__(self, per_device, floor=0.05):
        T = [signlog(np.asarray(X, dtype=np.float64)) for X in per_device]
        cent = np.vstack([t - t.mean(0) for t in T])
        self.mean = np.vstack(T).mean(0)
        self.std = np.maximum(cent.std(0), floor)
        Z = cent / self.std
        _, sv, Vt = np.linalg.svd(Z - Z.mean(0), full_matrices=False)
        k = min(D_PCA, len(sv))
        self.W = Vt[:k].T / np.maximum(sv[:k] / np.sqrt(len(Z)), 1e-9)
        self.explained = float(np.sum(sv[:k] ** 2) / np.sum(sv ** 2))

    def project(self, X):
        return np.clip(((signlog(np.asarray(X, dtype=np.float64)) - self.mean) / self.std) @ self.W, -1e3, 1e3)


class Gateway:
    def __init__(self, cfg, out, seed=0):
        self.devs = cfg["devices"]
        self.mac = {d["mac"].lower().replace(":", "").replace("-", ""): i for i, d in enumerate(self.devs)}
        self.cycle_s, self.calib_cycles = float(cfg.get("cycle_s", 60)), int(cfg.get("calib_cycles", 30))
        self.batch, self.min_rows = int(cfg.get("batch", 200)), int(cfg.get("min_rows", 10))
        self.kind = cfg.get("detector", "centroid")
        self.pol = replace(POLICIES["foa"], s_floor=1.0)
        self.ai = AfterImage()
        self.rng = np.random.default_rng(seed)
        self.n = len(self.devs)
        self.rows = [[] for _ in range(self.n)]
        self.calib = [[] for _ in range(self.n)]
        self.cycle, self.t_end, self.space = 0, None, None
        self.out = csv.writer(out)
        self.out.writerow(["cycle", "t_end", "device", "name", "rule", "rows", "alarm", "peers", "lam", "w", "R", "C"])

    # ------------------------------------------------------------------ packets
    def packet(self, t, smac, dmac, sip, dip, sport, dport, size):
        if self.t_end is None:
            self.t_end = t + self.cycle_s
        while t >= self.t_end:
            self.end_cycle()
            self.t_end += self.cycle_s
        who = {self.mac.get(smac), self.mac.get(dmac)} - {None}
        x = self.ai.update(t, smac, sip, dip, sport, dport, size)      # every packet updates the statistics
        for i in who:
            self.rows[i].append(x)

    # ------------------------------------------------------------------ cycles
    def _setup(self):
        ok = [i for i in range(self.n) if len(self.calib[i]) >= 50]
        self.space = LiveSpace([np.array(self.calib[i]) for i in ok])
        self.active_dev = ok
        self.dets = {}
        self.st = {}
        for i in ok:
            d = make_detector(self.space.project(np.array(self.calib[i])), self.kind)
            for r in RULES:
                self.dets[r, i] = copy.deepcopy(d)
                self.st[r, i] = FoaState(d.D)
        self.tj = 0
        missing = [self.devs[i]["name"] for i in range(self.n) if i not in ok]
        print(f"calibrated {len(ok)} devices, basis keeps {100 * self.space.explained:.1f}% of variance"
              + (f"; too little traffic to calibrate: {', '.join(missing)}" if missing else ""), file=sys.stderr)

    def _peers(self, i, active):
        me = self.devs[i]
        return [j for j in active if j != i and self.devs[j].get("vendor") != me.get("vendor")
                and self.devs[j].get("enrolled", True)]

    def end_cycle(self):
        self.cycle += 1
        if self.space is None:
            for i in range(self.n):
                self.calib[i] += self.rows[i]
            self.rows = [[] for _ in range(self.n)]
            if self.cycle >= self.calib_cycles:
                self._setup()
            return
        self.tj += 1
        X = {}
        for i in self.active_dev:
            R = self.rows[i]
            if len(R) >= self.min_rows:
                A = np.array(R)
                if len(A) > self.batch:
                    A = A[np.sort(self.rng.choice(len(A), self.batch, replace=False))]
                X[i] = self.space.project(A)
        self.rows = [[] for _ in range(self.n)]
        active = sorted(X)
        for rule in RULES:
            props = {}
            for i in active:
                det = self.dets[rule, i]
                alarm = float(np.mean(det.score(X[i]) > det.tau))
                props[i] = (det.propose(X[i], "auto", consensus_direction(self.st[rule, i])), alarm)
            for i in active:
                det, st = self.dets[rule, i], self.st[rule, i]
                p, alarm = props[i]
                peers, lg = [], {}
                if rule == "auto":
                    det.apply(p.dmu, p.dls)
                elif rule == "foa":
                    peers = self._peers(i, active)
                    dmu, dls = foa_step(st, self.pol, det.rho, self.tj, p.dmu, p.dls, [props[j][0].dmu for j in peers],
                                        [props[j][0].dls for j in peers], p.along, p.dmed, p.dmed_noise)
                    det.apply(dmu, dls)
                    lg = st.log
                self.out.writerow([self.cycle, f"{self.t_end:.3f}", i, self.devs[i]["name"], rule, len(X[i]), f"{alarm:.4f}",
                                   len(peers), f"{lg.get('lam', 0):.3f}", f"{lg.get('w', 0):.3f}", f"{lg.get('R', 0):.4f}",
                                   f"{lg.get('C', 0):.4f}"])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--devices", required=True)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pcap", nargs="+")
    src.add_argument("--iface")
    ap.add_argument("--out", default="gateway_log.csv")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    cfg = json.load(open(a.devices))
    with open(a.out, "w", newline="") as out:
        gw = Gateway(cfg, out, a.seed)
        if a.pcap:
            for path in a.pcap:
                for pkt in read_pcap(path):
                    gw.packet(*pkt)
        else:
            proc = subprocess.Popen(["tcpdump", "-i", a.iface, "-w", "-", "-U", "-n", "ip"], stdout=subprocess.PIPE)
            try:
                for pkt in read_pcap(proc.stdout):
                    gw.packet(*pkt)
                    out.flush()
            except KeyboardInterrupt:
                proc.terminate()
    print("wrote", a.out, file=sys.stderr)


if __name__ == "__main__":
    main()
