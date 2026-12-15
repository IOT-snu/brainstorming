"""
Find the alarm threshold on the live testbed, so the stealth run can poison for real.

Poisoning only happens if the board keeps learning while the attacker feeds it: the poison has
to sit BELOW the alarm threshold. This script calibrates the fleet once, then hits Node 1 with a
grid of steady (packet size, rate) settings, quietest first, with a quiet gap between them. For
each setting it reports the alarm rate and whether the board was still learning (n_core > 0).

From that it recommends:
  poison level  the loudest setting that stayed quiet AND kept the board learning
  probe level   the quietest setting the board reliably alarms on
which you pass to 12_stealth_showdown.bat.

By default every setting gets a fresh reset and calibration, and the attack only starts once
the model has settled (--baseline 900: the slowest feature has a 100 s half-life, so the boards
spend ~6-7 min after calibrating catching up). A board that alarms freezes, and if it froze
before settling it never recovers, so back-to-back settings on one calibration (--no-reset)
only work with long gaps (--gap 600+). The sweep stops early once it has found a quiet setting
followed by a detected one.

  python sweep.py logs\\sweep1 --serial COM10 COM18 COM19 --node1-ip 172.20.10.5
  python sweep.py logs\\sweep1 --summarise        (re-read an earlier sweep)
"""
import argparse, os, subprocess, sys, time

from compare import start_fleet, POISONER
from showdown_report import node_cycles, between, mean, VALID_ALARM, VALID_LEARN, CAUGHT

LAG = 8.0        # skip the cycle whose 7.8 s batch straddles a change
BEFORE = 100.0   # seconds before each setting used as its "was the board quiet beforehand" check


def fire(ip, size, rate, duration):
    t0 = time.time()
    subprocess.call([sys.executable, POISONER, "--node", ip, "--mode", "steady",
                     "--size", str(size), "--rate", str(rate), "--duration", str(duration)],
                    stdout=subprocess.DEVNULL)
    return t0, time.time()


def window_stats(folder, t0, t1):
    """(alarm, learned, alarm_before, cycles) for node 1 over one attack window."""
    c = node_cycles(folder, 1)
    win = between(c, t0 + LAG, t1)
    before = between(c, t0 - BEFORE, t0)
    return (mean(x[1] for x in win), mean(1.0 if x[2] > 0 else 0.0 for x in win),
            mean(x[1] for x in before), len(win))


def summarise(out_dir):
    path = os.path.join(out_dir, "sweep_windows.txt")
    if not os.path.exists(path):
        print(f"no {path}"); return
    rows = []
    for line in open(path, encoding="utf-8"):
        size, rate, sub, t0, t1 = line.split("\t")
        rows.append((int(size), float(rate), sub, float(t0), float(t1)))

    lines = ["================  ALARM THRESHOLD SWEEP (node 1)  ================",
             f"{'size':>5} {'pkt/s':>6} {'alarm%':>7} {'learned%':>8} {'before%':>8}  note"]
    quiet, loud = [], []
    for size, rate, sub, t0, t1 in rows:
        alarm, learned, pre, nwin = window_stats(os.path.join(out_dir, sub), t0, t1)
        note = ""
        if not nwin:
            note = "no data"
        elif pre == pre and pre >= VALID_ALARM:
            note = "board was not quiet beforehand - ignore"
        elif alarm < VALID_ALARM and learned >= VALID_LEARN:
            note = "quiet and learning -> usable as poison"; quiet.append((size, rate))
        elif alarm >= CAUGHT:
            note = "detected -> usable as probe"; loud.append((size, rate))
        lines.append(f"{size:5d} {rate:6g} {100*alarm:7.1f} {100*learned:8.1f} {100*pre:8.1f}  {note}")

    lines.append("")
    poison = quiet[-1] if quiet else None                       # rows are quietest first
    probe = next((p for p in loud if poison is None or p[0] * p[1] > poison[0] * poison[1]), None)
    if poison is None:
        lines.append("No setting stayed quiet and learning. Try smaller sizes / lower rates "
                     "(e.g. --sizes 82 86 90 --rates 0.5 1).")
    if probe is None:
        lines.append("No setting was reliably detected. Add louder settings (e.g. --sizes 400 600).")
    if poison and probe:
        lines.append(f"poison level: size {poison[0]}, {poison[1]:g} pkt/s")
        lines.append(f"probe level:  size {probe[0]}, {probe[1]:g} pkt/s")
        lines.append("")
        lines.append("Give these to 12_stealth_showdown.bat, or run compare.py with:")
        lines.append(f"  --ceiling-size {poison[0]} --ceiling-rate {poison[1]:g} "
                     f"--probe-size {probe[0]} --probe-rate {probe[1]:g}")
    text = "\n".join(lines)
    print("\n" + text)
    with open(os.path.join(out_dir, "SWEEP.txt"), "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(f"\nSaved to {os.path.join(out_dir, 'SWEEP.txt')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--serial", nargs="+")
    ap.add_argument("--node1-ip", default=None)
    ap.add_argument("--rule", default="foa", help="rule the boards run during the sweep")
    ap.add_argument("--sizes", nargs="+", type=int, default=[80, 90, 120])
    ap.add_argument("--rates", nargs="+", type=float, default=[0.3, 0.75, 1.5], help="packets/s")
    ap.add_argument("--window", type=float, default=240.0, help="seconds per setting (~30 cycles)")
    ap.add_argument("--gap", type=float, default=600.0, help="--no-reset only: quiet seconds between settings")
    ap.add_argument("--baseline", type=float, default=900.0, help="warm-up + calibration + settle")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--no-reset", action="store_true", help="run all settings on one calibration (faster, less clean)")
    ap.add_argument("--no-early-stop", action="store_true", help="run every setting even after the threshold is found")
    ap.add_argument("--summarise", action="store_true")
    a = ap.parse_args()

    if a.summarise:
        summarise(a.out_dir); return
    if not a.serial:
        ap.error("--serial is required unless --summarise")

    grid = sorted(((s, r) for s in a.sizes for r in a.rates), key=lambda x: (x[0] * x[1], x[0]))
    reset = not a.no_reset
    per = (a.baseline + a.window) if reset else (a.window + a.gap)
    total = (len(grid) * per + (0 if reset else a.baseline)) / 60
    print(f"{len(grid)} settings, at most {total:.0f} minutes (stops early once the threshold is found). "
          "Quietest first.", flush=True)

    os.makedirs(a.out_dir, exist_ok=True)
    wf = open(os.path.join(a.out_dir, "sweep_windows.txt"), "w", encoding="utf-8")

    def record(size, rate, sub, t0, t1):
        wf.write(f"{size}\t{rate:g}\t{sub}\t{t0:.6f}\t{t1:.6f}\n"); wf.flush()

    seen_quiet = False
    if reset:
        for size, rate in grid:
            sub = f"s{size}_r{rate:g}"
            found, shutdown = start_fleet(os.path.join(a.out_dir, sub), a.serial, a.baud, a.rule, a.node1_ip)
            print(f"\n== size {size}, {rate:g} pkt/s: calibrating ({a.baseline:.0f}s)", flush=True)
            time.sleep(a.baseline)
            if not found["ip"]:
                print("  !! no Node 1 IP (give --node1-ip)"); shutdown(); return
            t0, t1 = fire(found["ip"], size, rate, a.window)
            shutdown()
            record(size, rate, sub, t0, t1)
            alarm, learned, pre, nwin = window_stats(os.path.join(a.out_dir, sub), t0, t1)
            print(f"   alarm {100*alarm:.1f}%  learned {100*learned:.1f}%  (before {100*pre:.1f}%)", flush=True)
            if alarm < VALID_ALARM and learned >= VALID_LEARN:
                seen_quiet = True
            elif alarm >= CAUGHT and seen_quiet and not a.no_early_stop:
                print("   threshold found, stopping early", flush=True)
                break
    else:
        found, shutdown = start_fleet(a.out_dir, a.serial, a.baud, a.rule, a.node1_ip)
        print(f"calibrating ({a.baseline:.0f}s)", flush=True)
        time.sleep(a.baseline)
        if not found["ip"]:
            print("  !! no Node 1 IP (give --node1-ip)"); shutdown(); return
        for size, rate in grid:
            print(f"== size {size}, {rate:g} pkt/s for {a.window:.0f}s, then {a.gap:.0f}s quiet", flush=True)
            t0, t1 = fire(found["ip"], size, rate, a.window)
            record(size, rate, ".", t0, t1)
            time.sleep(a.gap)
        shutdown()
    wf.close()
    summarise(a.out_dir)


if __name__ == "__main__":
    main()
