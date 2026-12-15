"""
Benign inbound traffic for the gateway testbed: every board gets cloud keep-alives through the ESP32
gateway's relay (gateway:6000+N -> board with node id N), so inbound statistics exist from calibration
on, as for a real device.

Testbed v2: the keep-alives are heterogeneous (each board has its own period and size, like different
cloud services), every size is an EVEN number of bytes (the decoys of poisoner.py use odd or very large
sizes, so the analysis can remove them exactly for the attacker-free twin), and the shared honest drift
(a new cloud service version, applied to EVERY board at once) has two profiles:
    gentle   rate x1.0 -> x1.2 and +6 bytes over --drift-ramp seconds (default for testbed v2)
    strong   rate x1.0 -> x3.0 and +60 bytes (the old testbed's drift)

  python gw_traffic.py --gw 192.168.1.100 --boards 4                                     keep-alives only
  python gw_traffic.py --gw 192.168.1.100 --boards 4 --drift gentle --drift-at 1200 --drift-ramp 600
  python gw_traffic.py --gw 192.168.1.100 --boards 3 --drift-at 1200 --drift-ramp 600    (old command: strong drift)

Normally gw_experiment.py runs this for you (same code, in the same process, at exact times).
Prints one line per minute and a START line with the laptop time.
"""
import argparse, random, socket, time

# per node id: (period in seconds, size in bytes) at --rate 1 and --size 140
PROFILE = [(1.00, 140), (0.80, 124), (1.25, 156), (0.90, 132), (1.10, 148)]
DRIFT = {"none": (0.0, 0.0), "gentle": (0.2, 6.0), "strong": (2.0, 60.0)}   # (extra rate factor, extra bytes) at the end of the ramp
RELAY_PORT0 = 6000
HEADER = 42                     # the gateway counts UDP payload + 42 bytes of headers


DECOY_SIZES = (145,)            # wire sizes reserved for decoys: a keep-alive never has one of them


def even(x):
    """Keep-alive wire sizes are always even, so never 145 B (the shaped decoys) or any odd flood size;
    the freeze twin removes inbound packets of exactly the decoy size (gw_replay --drop-size)."""
    s = 2 * int(round(x / 2.0))
    return s + 2 if s in DECOY_SIZES else s


class KeepAlive:
    """Keep-alives to boards 0..boards-1. tick(now, send) sends what is due; send(node, size) puts one
    packet of `size` bytes (as the gateway counts it) on the wire toward node `node`."""

    def __init__(self, boards, rate=1.0, size=140, drift="none", drift_at=None, drift_ramp=600.0,
                 uniform=False, seed=None, t0=None):
        if not 1 <= boards <= len(PROFILE):
            raise ValueError(f"--boards must be 1 to {len(PROFILE)}")
        self.rng = random.Random(seed)
        self.boards, self.drift, self.drift_at, self.drift_ramp = boards, drift, drift_at, drift_ramp
        if uniform:              # the old testbed: same keep-alive for every board
            self.prof = [(1.0 / rate, size)] * boards
        else:
            self.prof = [(p / rate, size + (s - 140)) for p, s in PROFILE[:boards]]
        self.t0 = t0
        self.next = None
        self.sent = [0] * boards

    def factor(self, now):
        """Drift progress 0..1 at laptop time `now` (drift_at is an absolute laptop time here)."""
        if self.drift == "none" or self.drift_at is None or now < self.drift_at:
            return 0.0
        return min((now - self.drift_at) / max(self.drift_ramp, 1e-9), 1.0)

    def current(self, node, now):
        f = self.factor(now)
        gain, extra = DRIFT[self.drift]
        period, size = self.prof[node]
        return period / (1.0 + gain * f), size + extra * f

    def tick(self, now, send):
        if self.next is None:
            self.t0 = now if self.t0 is None else self.t0
            self.next = [now + self.rng.random() * self.prof[k][0] for k in range(self.boards)]
        for k in range(self.boards):
            while now >= self.next[k]:
                period, size = self.current(k, self.next[k])
                send(k, even(size + 2 * self.rng.randint(0, 5)))
                self.sent[k] += 1
                self.next[k] += period * self.rng.uniform(0.9, 1.1)
                if now - self.next[k] > 5.0:          # the laptop slept: do not send a burst to catch up
                    self.next[k] = now + period * self.rng.random()


class UdpOut:
    """Sends to the gateway's relay ports; counts errors instead of crashing (the laptop briefly loses
    the gateway's Wi-Fi while the ESP32 restarts)."""

    def __init__(self, gw_ip):
        self.gw = gw_ip
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.errors, self.last_error, self.packets = 0, None, 0

    def send(self, node, size):
        try:
            self.sock.sendto(b"\x00" * max(size - HEADER, 1), (self.gw, RELAY_PORT0 + node))
            self.packets += 1
        except OSError as e:
            self.errors += 1
            self.last_error = str(e)


def main():
    ap = argparse.ArgumentParser(description="Cloud keep-alives (and the shared honest drift) for every board, through the ESP32 gateway.")
    ap.add_argument("--gw", default="192.168.1.100", help="the gateway's IP address")
    ap.add_argument("--boards", type=int, default=3, help="number of boards, node ids 0..boards-1 (up to 5)")
    ap.add_argument("--rate", type=float, default=1.0, help="scales every board's keep-alive rate (1 = the built-in profiles)")
    ap.add_argument("--size", type=int, default=140, help="board 0's keep-alive size in bytes; the others are offset from it")
    ap.add_argument("--uniform", action="store_true", help="old testbed: the same keep-alive (--rate, --size) for every board")
    ap.add_argument("--drift", choices=["none", "gentle", "strong"], default=None,
                    help="shared drift profile; default: strong if --drift-at is given (old behaviour), otherwise none")
    ap.add_argument("--drift-at", type=float, default=None, help="seconds after start when the shared drift begins")
    ap.add_argument("--drift-ramp", type=float, default=600.0, help="seconds the drift takes to reach its full size")
    ap.add_argument("--duration", type=float, default=86400.0, help="seconds; default one day, stop it with Ctrl+C")
    ap.add_argument("--events", default=None, help="append a TRAFFIC_START line with the laptop time to this file")
    a = ap.parse_args()
    drift = a.drift or ("strong" if a.drift_at is not None else "none")
    t0 = time.time()
    ka = KeepAlive(a.boards, a.rate, a.size, drift, None if a.drift_at is None else t0 + a.drift_at, a.drift_ramp, a.uniform)
    out = UdpOut(a.gw)
    if a.events:
        with open(a.events, "a") as f:
            f.write(f"TRAFFIC_START {t0:.3f} drift_at={a.drift_at} drift={drift} boards={a.boards}\n")
    print(f"START,{t0:.3f}", flush=True)
    last_print = -60.0
    try:
        while (now := time.time()) - t0 < a.duration:
            ka.tick(now, out.send)
            el = now - t0
            if el - last_print >= 60:
                last_print = el
                p, s = ka.current(0, now)
                print(f"t={el:7.0f}s drift={ka.factor(now):.2f} board0 rate={1 / p:.2f}/s size={s:.0f}"
                      f" sent={out.packets} errors={out.errors}" + (f" ({out.last_error})" if out.errors else ""), flush=True)
            time.sleep(0.005)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
