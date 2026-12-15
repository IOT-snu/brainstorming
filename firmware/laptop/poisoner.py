"""
Testbed attacker, run from the laptop. It only sends UDP packets to one node (it never touches
the node's code or keys), which is exactly the traffic-share attacker of the simulations.

The node's features are damped statistics of packet sizes and inter-packet gaps (foa_features.c),
so the attacker steers them by choosing sizes and timing. Modes:
  boiling   share p of the node's incoming traffic, starting benign-looking and ramping packet size
            and rate toward a flood profile over --ramp seconds (the boundary attacker)
  pulse     the same, on for --on seconds and off for --off seconds
  decoy     short bursts for --duration seconds: this is what tests the stop-learning gates (the
            freeze test); FOA is expected to ignore it. Two arms (testbed v2), chosen with --arm:
              shaped  keep-alive-sized, 145 B at 5/s for 2 s every 20 s (shares the keep-alive profile)
              blind   1400 B at 25/s for 2 s every 20 s (the old decoy, reported as "blinding")
            --burst/--every/--size/--rate override the arm. Without --arm and without --burst it is
            the old continuous decoy (1400 B at 50/s).
  graded    detection floods of several intensities (--levels "SIZExRATE,..."), each --on seconds with
            --gap seconds of recovery after it, used by the graded-detection run
  flood     the loud traffic after poisoning, to check it is still detected
  stealth   a slow ramp of packet size and rate up to a ceiling (--ceiling-size, --ceiling-rate), held
            there, then the probe (--probe-size, --probe-rate) for the last --probe seconds
  steady    one fixed --size and --rate for --duration seconds (used by sweep.py to find the threshold)

Decoy and graded sizes are odd (145) or large (1400); keep-alive sizes are always even (gw_traffic.py),
so gw_analyze.py can drop the decoys exactly from the gateway log for the attacker-free twin.

  python poisoner.py --node 192.168.1.100 --port 6000 --mode decoy --arm shaped --duration 540
  python poisoner.py --node 192.168.1.100 --port 6000 --mode graded
  python poisoner.py --node 192.168.1.100 --port 6000 --mode decoy --burst 2 --every 20 --duration 480  (old command)

Normally gw_experiment.py runs these for you at exact times (same code, imported).
"""
import argparse, socket, time

NODE_PORT = 5006
HEADER = 42
DECOY_ARMS = {"shaped": dict(size=145, rate=5.0, burst=2.0, every=20.0),
              "blind": dict(size=1400, rate=25.0, burst=2.0, every=20.0)}
GRADED_LEVELS = [(145, 1.0), (145, 3.0), (400, 5.0), (800, 20.0), (1400, 200.0)]


def parse_levels(text):
    out = []
    for item in text.split(","):
        size, rate = item.lower().split("x")
        out.append((int(size), float(rate)))
    return out


def decoy_windows(t_start, duration, burst, every):
    """(t0, t1) laptop-time pairs for each burst; [] when the bursts are continuous (burst <= 0)."""
    if burst <= 0:
        return [(t_start, t_start + duration)]
    out, k = [], 0
    while k * every < duration:
        out.append((t_start + k * every, t_start + min(k * every + burst, duration)))
        k += 1
    return out


def build_plan(a):
    """Returns (plan, duration): plan(t) gives (size, rate) or None (silent) at t seconds in. gw_experiment
    imports this so the simulate mode and the real wire follow exactly the same schedule."""
    if a.mode == "decoy":
        arm = DECOY_ARMS.get(a.arm, {}) if a.arm else {}
        size = a.size if a.size is not None else arm.get("size", 1400)
        rate = a.rate if a.rate is not None else arm.get("rate", 50.0)
        burst = a.burst if a.burst is not None else arm.get("burst", 0.0)
        every = a.every if a.every is not None else arm.get("every", 20.0)
        if burst <= 0:
            return (lambda t: (size, rate)), a.duration
        return (lambda t: (size, rate) if (t % every) < burst else None), a.duration

    if a.mode == "graded":
        levels = parse_levels(a.levels) if a.levels else GRADED_LEVELS
        on, gap, span = a.on, a.gap, a.on + a.gap

        def plan(t):
            i = int(t // span)
            if i >= len(levels) or (t % span) >= on:
                return None
            return levels[i]
        return plan, len(levels) * span

    if a.mode == "flood":
        return (lambda t: (1400, 200.0)), a.duration
    if a.mode == "steady":
        return (lambda t: (a.size or 120, a.rate or 2.0)), a.duration

    atk_rate = a.base_rate * a.share / (1 - a.share)
    if a.mode == "stealth":
        ceiling_rate = a.ceiling_rate if a.ceiling_rate is not None else atk_rate * 1.3
        poison_end = a.duration - a.probe

        def plan(t):
            if t >= poison_end:
                return a.probe_size, a.probe_rate
            f = min(t / a.ramp, 1.0)
            return int(80 + f * (a.ceiling_size - 80)), atk_rate + f * (ceiling_rate - atk_rate)
        return plan, a.duration

    def plan(t):                              # boiling / pulse
        if a.mode == "pulse" and (t % (a.on + a.off)) >= a.on:
            return None
        f = min(t / a.ramp, 1.0)
        return int(80 + f * (1400 - 80)), atk_rate * (1 + 9 * f)
    return plan, a.duration


def run(node, port, plan, duration, events=None, mode="decoy"):
    """Send `plan` toward node:port on the real wire, pacing by credit (Windows-friendly)."""
    ev = lambda tag: events and open(events, "a").write(f"{tag} {time.time():.3f} {mode} port={port}\n")
    ev("START")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    t0, sent, credit, last = time.time(), 0, 1.0, None
    while (t := time.time() - t0) < duration:
        p = plan(t)
        if p is None:
            credit, last = 1.0, None
            time.sleep(0.02)
            continue
        size, rate = p
        now = time.time()
        if last is None:
            last = now
        credit += rate * (now - last)
        last = now
        while credit >= 1.0:
            credit -= 1.0
            try:
                sock.sendto(b"\x00" * max(int(size) - HEADER, 1), (node, port))
            except OSError:
                pass
            sent += 1
            if sent % 500 == 0:
                print(f"t={t:7.1f}s sent={sent} size={int(size)} rate={rate:.1f}/s", flush=True)
        time.sleep(min(0.02, 1.0 / max(rate, 1.0)))
    ev("END")
    print(f"done, {sent} packets", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Testbed attacker: sends UDP packets toward one board through the gateway relay.")
    ap.add_argument("--node", required=True, help="board IP, or the ESP32 gateway's IP with --port 6000+N")
    ap.add_argument("--port", type=int, default=NODE_PORT, help="5006: straight to the board; 6000+N: through the gateway relay to node N")
    ap.add_argument("--mode", choices=["boiling", "pulse", "decoy", "graded", "flood", "stealth", "steady"], default="decoy")
    ap.add_argument("--arm", choices=list(DECOY_ARMS), default=None, help="decoy: shaped (keep-alive sized) or blind (large)")
    ap.add_argument("--share", type=float, default=0.3, help="attacker share of the board's incoming packets")
    ap.add_argument("--base-rate", type=float, default=5.0, help="board's benign packet rate (packets/s)")
    ap.add_argument("--ramp", type=float, default=1800.0, help="seconds to reach the flood profile")
    ap.add_argument("--on", type=float, default=120.0, help="graded: seconds at each level; pulse: on seconds")
    ap.add_argument("--off", type=float, default=60.0, help="pulse: off seconds")
    ap.add_argument("--gap", type=float, default=120.0, help="graded: recovery seconds after each level")
    ap.add_argument("--levels", default=None, help='graded: "SIZExRATE,..." e.g. "145x1,145x3,400x5,800x20,1400x200"')
    ap.add_argument("--burst", type=float, default=None, help="decoy: seconds of each burst (0 = continuous); overrides the arm")
    ap.add_argument("--every", type=float, default=None, help="decoy: seconds between burst starts; overrides the arm")
    ap.add_argument("--duration", type=float, default=3600.0)
    ap.add_argument("--probe", type=float, default=120.0, help="stealth: seconds of probe at the very end")
    ap.add_argument("--ceiling-size", type=int, default=300, help="stealth: packet size once the ramp completes")
    ap.add_argument("--ceiling-rate", type=float, default=None, help="stealth: packets/s once the ramp completes")
    ap.add_argument("--probe-size", type=int, default=1400, help="stealth: probe packet size")
    ap.add_argument("--probe-rate", type=float, default=200.0, help="stealth: probe packets/s")
    ap.add_argument("--size", type=int, default=None, help="packet size (steady, or overrides a decoy arm)")
    ap.add_argument("--rate", type=float, default=None, help="packets/s (steady, or overrides a decoy arm)")
    ap.add_argument("--events", default=None, help="append START/END lines with the laptop time to this file (for gw_analyze.py)")
    a = ap.parse_args()
    plan, duration = build_plan(a)
    run(a.node, a.port, plan, duration, a.events, a.mode)


if __name__ == "__main__":
    main()
