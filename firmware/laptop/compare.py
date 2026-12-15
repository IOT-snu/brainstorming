"""
Automatic method comparison on the live testbed, run from the laptop.

It runs one method after another with no hands on the keyboard. For each method it:
  1. resets all three boards (so they recalibrate from clean traffic),
  2. tells every board which rule to run (RULE=..., accepted only during warm-up),
  3. waits for them to calibrate and settle to a clean baseline,
  4. fires the same attack at Node 1 for a fixed time,
  5. logs every board to logs/<run>/<rule>/, then moves to the next method.

The boards all run the SAME firmware; the rule only changes how each board folds updates
in. So this is an apples-to-apples comparison on real hardware: identical boards, identical
traffic, identical attack, only the defence changes.

Methods available (as built into the firmware):
  foa     Fleet-Orthogonal Adaptation (ours)
  ciota   CIoTA baseline: agree with same-model peers by median, no poisoning model
  lone    lone device: each board adapts on its own, ignores peers
  nopeers budget only: FOA step without using peers
  static  never learns (frozen model)

Example:
  python3 compare.py logs/compare1 --serial COM10 COM11 COM12 \
      --rules foa ciota lone static --attack boiling --ramp 120 \
      --baseline 420 --attack-dur 150 --post 60

What to read afterwards: for each method it prints the mean alarm fraction during the attack
and the final displacement (how far the board's "normal" was pushed). A defence that gets
poisoned shows its normal drifting (large displacement) and/or staying quiet; FOA should keep
the displacement small and alarm on the real attack.
"""
import argparse, glob, os, subprocess, sys, threading, time

TELEMETRY_PORT = 5005
POISONER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poisoner.py")


def reset_board(ser):
    """Pulse the NodeMCU auto-reset line so the board reboots and recalibrates."""
    try:
        ser.setDTR(False); ser.setRTS(True); time.sleep(0.1)
        ser.setRTS(False); time.sleep(0.05)
    except Exception:
        pass


def start_fleet(out_dir, ports, baud, rule, node1_ip):
    """Reset every board, push RULE=<rule> during warm-up, and log each board plus UDP telemetry
    to out_dir until the returned shutdown() is called. Returns (found_ip, shutdown); found_ip["ip"]
    fills in from Node 1's BOOT line if node1_ip was not given."""
    import serial
    os.makedirs(out_dir, exist_ok=True)
    stop = threading.Event()
    found_ip = {"ip": node1_ip}
    sers = []

    def pump(port, idx):
        time.sleep(1.5 * idx)          # stagger: reset boards one at a time, not all at once
        try:
            s = serial.Serial(port, baud, timeout=1)
        except Exception as e:
            print(f"  !! cannot open {port}: {e}", flush=True); return
        sers.append(s)
        reset_board(s)
        logf = open(os.path.join(out_dir, os.path.basename(port) + ".log"), "a",
                    encoding="utf-8", errors="replace")
        t_rule = time.time()
        with logf:
            while not stop.is_set():
                line = s.readline().decode(errors="replace").strip()
                if not line:
                    # keep nudging the rule in during warm-up (it locks at calibration)
                    if time.time() - t_rule < 20:
                        try: s.write((f"RULE={rule}\n").encode())
                        except Exception: pass
                        time.sleep(0.5)
                    continue
                logf.write(f"{time.time():.6f} {line}\n"); logf.flush()
                if "BOOT,1," in line and "ip=" in line and not found_ip["ip"]:
                    try:
                        found_ip["ip"] = line.split("ip=", 1)[1].split(",", 1)[0]
                        print(f"  found Node 1 at {found_ip['ip']}", flush=True)
                    except Exception: pass
                if line.startswith("CAL,"):
                    print(f"  {os.path.basename(port)}: calibrated", flush=True)

    def udp_sink():
        # UDP telemetry sink, so the boards' telemetry does not pile up
        import socket
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.settimeout(1.0)
        try: u.bind(("0.0.0.0", TELEMETRY_PORT))
        except Exception: return
        with open(os.path.join(out_dir, "telemetry.log"), "a", encoding="utf-8", errors="replace") as f:
            while not stop.is_set():
                try:
                    data, addr = u.recvfrom(2048)
                    f.write(f"{time.time():.6f} {addr[0]} {len(data)}\n"); f.flush()
                    if not found_ip["ip"]:
                        found_ip["ip"] = addr[0]
                except Exception:
                    continue

    for idx, p in enumerate(ports):
        threading.Thread(target=pump, args=(p, idx), daemon=True).start()
    threading.Thread(target=udp_sink, daemon=True).start()

    def shutdown():
        stop.set(); time.sleep(1.5)
        for s in sers:
            try: s.close()
            except Exception: pass
    return found_ip, shutdown


def run_one(out_dir, ports, baud, rule, node1_ip, attack, ramp, share,
            baseline, attack_dur, post, probe, level_args=()):
    """level_args: extra poisoner flags for stealth (--ceiling-size, --ceiling-rate,
    --probe-size, --probe-rate), as found by sweep.py."""
    found_ip, shutdown = start_fleet(out_dir, ports, baud, rule, node1_ip)

    print(f"\n==== {rule.upper()} ====  warming up and calibrating ({baseline}s)", flush=True)
    time.sleep(baseline)

    ip = found_ip["ip"]
    t_attack = time.time()
    if not ip:
        print("  !! no Node 1 IP (give --node1-ip). Skipping the attack for this run.", flush=True)
    else:
        print(f"  attacking {ip} with {attack} for {attack_dur}s", flush=True)
        cmd = [sys.executable, POISONER, "--node", ip, "--mode", attack,
               "--duration", str(attack_dur), "--share", str(share)]
        if attack in ("boiling", "pulse", "stealth"):
            cmd += ["--ramp", str(ramp)]
        if attack == "stealth":
            cmd += ["--probe", str(probe)] + list(level_args)
        subprocess.call(cmd)

    t_cooldown = time.time()
    print(f"  cooling down ({post}s) - this is the recovery window, attacker is gone", flush=True)
    time.sleep(post)
    t_end = time.time()

    # Stamp the exact phase boundaries so the report can bucket cycles into poison / probe /
    # recovery by wall-clock, instead of guessing by position.
    try:
        with open(os.path.join(out_dir, "phases.txt"), "w", encoding="utf-8") as pf:
            pf.write(f"attack_start {t_attack:.6f}\n")
            if attack == "stealth":
                pf.write(f"probe_start {t_attack + attack_dur - probe:.6f}\n")
            pf.write(f"cooldown_start {t_cooldown:.6f}\n")
            pf.write(f"run_end {t_end:.6f}\n")
    except Exception:
        pass

    shutdown()


def stats(folder):
    """Attack-sensitive summary from the FOA,... lines: alarm fraction and final displacement.

    Pure Python (no numpy needed on the laptop). Drops serial-corrupted lines: a valid cycle has
    node 0/1/2, alarm and s_ratio in [0,1], peers in [0,8] and displacement in [0,1000]. Garbage
    from USB buffer overruns (impossible alarm/displacement values) is counted and discarded."""
    rows, bad = {}, {}
    for p in glob.glob(os.path.join(folder, "*.log")):
        for line in open(p, encoding="utf-8", errors="replace"):
            i = line.find("FOA,")
            if i < 0:
                continue
            v = line[i:].strip().split(",")
            # FOA,node,cycle,n,alarm,n_core,peers,lam,w,R,C,s_ratio,disp,...
            if len(v) < 13:
                continue
            node = v[1]
            try:
                alarm, peers, disp = float(v[4]), float(v[6]), float(v[12])
            except ValueError:
                bad[node] = bad.get(node, 0) + 1
                continue
            if node in ("0", "1", "2") and 0.0 <= alarm <= 1.0 and 0.0 <= peers <= 8.0 and 0.0 <= disp <= 1000.0:
                rows.setdefault(node, []).append((alarm, peers, disp))
            else:
                bad[node] = bad.get(node, 0) + 1
    out = {}
    for node, r in rows.items():
        if len(r) < 3:
            continue
        k = max(5, len(r) // 3)
        alarm = sum(x[0] for x in r[-k:]) / len(r[-k:])     # alarm fraction over the last third
        disp = max(x[2] for x in r)                         # how far normal was pushed
        peers = sum(x[1] for x in r) / len(r)
        out[node] = (len(r), alarm, disp, peers, bad.get(node, 0))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--serial", nargs="+", required=True)
    ap.add_argument("--rules", nargs="+", default=["foa", "ciota", "lone", "static"])
    ap.add_argument("--attack", "--attacks", dest="attacks", nargs="+", default=["boiling"],
                    choices=["boiling", "pulse", "decoy", "flood", "stealth"], help="one or more attacks; every method runs against each")
    ap.add_argument("--ramp", type=float, default=120.0)
    ap.add_argument("--share", type=float, default=0.3)
    ap.add_argument("--node1-ip", default=None, help="Node 1 IP; auto-detected from BOOT line if omitted")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--baseline", type=float, default=420.0, help="warm-up+calibration+settle before the attack")
    ap.add_argument("--attack-dur", type=float, default=150.0)
    ap.add_argument("--post", type=float, default=60.0, help="recovery window after the attack stops (boards keep logging)")
    ap.add_argument("--probe", type=float, default=120.0, help="stealth: length of the probe at the end of the attack")
    ap.add_argument("--ceiling-size", type=int, help="stealth: poison packet size (from sweep.py)")
    ap.add_argument("--ceiling-rate", type=float, help="stealth: poison packets/s (from sweep.py)")
    ap.add_argument("--probe-size", type=int, help="stealth: probe packet size (from sweep.py)")
    ap.add_argument("--probe-rate", type=float, help="stealth: probe packets/s (from sweep.py)")
    ap.add_argument("--summarise", action="store_true", help="just print the comparison of an existing run")
    a = ap.parse_args()

    level_args = []
    for flag, val in (("--ceiling-size", a.ceiling_size), ("--ceiling-rate", a.ceiling_rate),
                      ("--probe-size", a.probe_size), ("--probe-rate", a.probe_rate)):
        if val is not None:
            level_args += [flag, str(val)]

    multi = len(a.attacks) > 1
    def folder(atk, rule):
        return os.path.join(a.out_dir, atk, rule) if multi else os.path.join(a.out_dir, rule)

    if not a.summarise:
        n = len(a.rules) * len(a.attacks)
        total = n * (a.baseline + a.attack_dur + a.post) / 60.0
        print(f"Attacks: {', '.join(a.attacks)}   Methods: {', '.join(a.rules)}   ({n} runs)")
        print(f"Estimated total time: about {total:.0f} minutes ({total/60:.1f} h). Leave it running.\n")
        k = 0
        for atk in a.attacks:
            for rule in a.rules:
                k += 1
                print(f"\n#### run {k}/{n}: attack={atk} method={rule}", flush=True)
                try:
                    run_one(folder(atk, rule), a.serial, a.baud, rule, a.node1_ip,
                            atk, a.ramp, a.share, a.baseline, a.attack_dur, a.post, a.probe, level_args)
                except Exception as e:          # one bad run must not kill the night
                    print(f"  !! run failed: {e}", flush=True)
                    time.sleep(10)

    lines = ["================  COMPARISON  ================"]
    for atk in a.attacks:
        lines.append(f"\nattack = {atk}")
        lines.append(f"{'method':>8} {'node':>4} {'cycles':>6} {'alarm%':>7} {'displacement':>12} {'peers':>5} {'corrupt':>7}")
        for rule in a.rules:
            s = stats(folder(atk, rule))
            if not s:
                lines.append(f"{rule:>8}   (no data)"); continue
            for node, (n_, alarm, disp, peers, corrupt) in sorted(s.items()):
                lines.append(f"{rule:>8} {node:>4} {n_:6d} {100*alarm:7.1f} {disp:12.3f} {peers:5.2f} {corrupt:7d}")
    lines += ["", "Read it like this: a defence that was poisoned shows a large displacement",
              "(its 'normal' was dragged toward the attack) and/or a low alarm fraction on a",
              "real attack. FOA should keep displacement small and alarm on the flood."]
    text = "\n".join(lines)
    print("\n" + text)
    try:
        os.makedirs(a.out_dir, exist_ok=True)
        with open(os.path.join(a.out_dir, "RESULTS.txt"), "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"\nSaved to {os.path.join(a.out_dir, 'RESULTS.txt')}")
    except Exception:
        pass

if __name__ == "__main__":
    main()
