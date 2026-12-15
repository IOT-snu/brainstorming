"""
One command per run for the ESP32 gateway testbed (testbed v2, the method section of the report (revision/FOA_Report_v3_gateway)).

    python firmware\\laptop\\gw_experiment.py <kind> --block <N> [options]

Run it from the project folder (the one with firmware and experiments). It does every timing itself:
it opens the gateway's serial port (921600 baud) and, if given, the attack board's (115200), starts
logging BEFORE it resets the gateway, logs every line as "<unix time> <line>" into logs\\<run id>\\,
resets the gateway through the USB cable (DTR/RTS), tells you when to press RST on the boards, waits
for every board's DEV line (and stops with a clear message if one is missing), starts the keep-alives,
waits for PHASE,learning (about 33 minutes after the reset), then runs the drift and the attack at
fixed times after learning starts, writes events.txt and run.json, stops on its own and runs the
analysis (gw_analyze.py run logs\\<run id>).

Kinds (in this order inside a block; one block = one of each):
  preflight      about 4 minutes: enrolment and a traffic check (every board sends, keep-alives arrive,
                 telemetry sizes vary). Run it before every session.
  drift_control  gentle shared drift, no attack. Also experiment 4 (foa vs lone vs auto vs static). ~1 h 55
  freeze_shaped  the same drift plus shaped decoys (145 B, 5/s, 2 s every 20 s) for 9 min over the drift
                 ramp, 30 min settle, then 30 min evaluated. Compared with drift_control of the same
                 block and with the replay twin. ~1 h 55
  freeze_blind   the same with blind decoys (1400 B, 25/s): reported separately as "blinding". ~1 h 55
  detect_graded  five floods of increasing intensity on the victim, 2 min each, 8 min recovery. ~1 h 35
  poison         the attack board (flashed with -DATTACK_BOARD=1) pads its own telemetry; the laptop only
                 keeps the keep-alives running, waits for ATK,end and stops. Needs --board-port.
                 --arm old for the board flashed with -DATK_START_S=6600. ~2 h 35 (old: ~3 h 35)
  bench          the GW_BENCH gateway build, no boards: waits for BENCH,done. ~10 min

Examples (PowerShell):
  python firmware\\laptop\\gw_experiment.py preflight --block 1 --gw-port COM9
  python firmware\\laptop\\gw_experiment.py freeze_shaped --block 1 --gw-port COM9
  python firmware\\laptop\\gw_experiment.py poison --block 1 --gw-port COM9 --board-port COM10
  python firmware\\laptop\\gw_experiment.py drift_control --block 1 --simulate     (rehearsal, no hardware)

The run folder is logs\\<kind>_b<block> (poison old arm: poison_old_b<block>). It is never reused: if a run
failed, run the same command with --retry 2 (then 3, ...). Stop a run with Ctrl+C; the logs are kept.

--simulate drives a fake gateway in accelerated virtual time that prints the same serial lines as the
v2 gateway (DEV, PHASE, GW, GATE, TIME, P, S, BENCH), so every kind can be rehearsed on any laptop.
Its GW lines come from a toy detector, not from gw_core; the replay analysis on the simulated log
does use the real gw_replay, so the whole chain is exercised.

Needs pyserial (python -m pip install pyserial) for a real run; numpy for the analysis.
"""
import argparse, json, os, queue, socket, subprocess, sys, threading, time
import gw_traffic
import poisoner

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
RULES = ["static", "auto", "gate", "foa", "lone", "foav1"]
GW_BAUD, BOARD_BAUD = 921600, 115200
ENROL_S = 120.0                 # the gateway enrols boards heard in the first 2 minutes after its reset
LEARN_AFTER_RESET_S = 1980.0    # v2: enrolment 2 + warm-up 10 + basis 1 + calibration 20 minutes

# Timeline, seconds after PHASE,learning. drift_control and the freeze runs share it exactly, so the
# freeze run can be compared with the drift-only control of the same block window by window.
DRIFT_AT, DRIFT_RAMP = 600.0, 600.0                  # 10 min of clean learning first (the gate fixes its threshold at 5 min)
DECOY_AT, DECOY_LEN = 660.0, 540.0                   # 9 min of decoys inside the drift ramp (ends with the ramp)
SETTLE = 1800.0                                       # 30 min settle after the decoys
EVAL_AT = DECOY_AT + DECOY_LEN + SETTLE               # 3000 s = 50 min after learning
EVAL_LEN = 1800.0                                     # evaluate the next 30 min
GRADED_AT, GRADED_ON = 600.0, 120.0
GRADED_MIN_GAP, GRADED_MAX_GAP = 480.0, 1800.0      # next level once the victim has recovered (static < 10% for 3 cycles)
RECOVERED_BELOW, RECOVERED_CYCLES = 0.10, 3
POISON_HOLD_AFTER_END = 120.0
ATK_START_S = {"young": 3000, "old": 6600}            # must match the attack board's build (ATKCFG line)


def hhmm(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


# ================================================================= clock
class Clock:
    def __init__(self, simulate):
        self.sim = simulate
        self.vt = time.time()
        self.step = 0.25 if simulate else 0.005

    def now(self):
        return self.vt if self.sim else time.time()

    def tick(self):
        if self.sim:
            self.vt += self.step
        else:
            time.sleep(self.step)


# ================================================================= logging
class Sink:
    """Writes one port's lines in collector format and hands the non-packet lines to the run loop.
    P and S lines (about 45 a second) are only counted, for the preflight check."""

    def __init__(self, name, path, q):
        self.name, self.path, self.q = name, path, q
        self.f = open(path, "a", encoding="utf-8", errors="replace")
        self.last_flush = 0.0
        self.lines = 0
        self.p_out, self.p_in, self.sizes_out, self.s_count = {}, {}, {}, 0
        self.lock = threading.Lock()

    def handle(self, t, line):
        with self.lock:
            self.f.write(f"{t:.6f} {line}\n")
            self.lines += 1
            if t - self.last_flush >= 1.0:          # flush about once a second, not every line
                self.f.flush()
                self.last_flush = t
            if line.startswith("P,"):
                f = line.split(",")
                if len(f) >= 5:
                    try:
                        dev, d, size = int(f[1]), int(f[2]), float(f[3])
                    except ValueError:
                        return
                    if d == 0:
                        self.p_out[dev] = self.p_out.get(dev, 0) + 1
                        self.sizes_out.setdefault(dev, []).append(size)
                        if len(self.sizes_out[dev]) > 2000:
                            del self.sizes_out[dev][:1000]
                    else:
                        self.p_in[dev] = self.p_in.get(dev, 0) + 1
                return
            if line.startswith("S,"):
                self.s_count += 1
                return
        self.q.put((self.name, t, line))

    def close(self):
        with self.lock:
            self.f.flush()
            self.f.close()


class SerialReader(threading.Thread):
    """Reads one serial port from the moment it is opened (before any reset), timestamps each line on
    arrival with the laptop clock and passes it to its Sink."""

    def __init__(self, port, baud, sink):
        super().__init__(daemon=True)
        import serial
        s = serial.Serial()
        s.port, s.baudrate, s.timeout = port, baud, 0.05
        s.dtr, s.rts = False, False            # opening the port must not reset the board
        s.open()
        if hasattr(s, "set_buffer_size"):      # Windows: a 1 MB driver buffer, so no line is lost
            try:
                s.set_buffer_size(rx_size=1 << 20)
            except Exception:
                pass
        self.ser, self.sink, self.stop = s, sink, False

    def run(self):
        buf = b""
        while not self.stop:
            try:
                chunk = self.ser.read(self.ser.in_waiting or 1)
            except Exception:
                time.sleep(0.1)
                continue
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                if line:
                    self.sink.handle(time.time(), line)

    def reset_esp32(self):
        """Standard ESP32 auto-reset (as esptool): EN low through RTS while GPIO0 stays high (DTR off)."""
        s = self.ser
        s.dtr = False
        s.rts = True
        s.dtr = s.dtr                          # Windows usbser.sys: resend the line state so RTS changes
        time.sleep(0.15)
        s.rts = False
        s.dtr = s.dtr

    def close(self):
        self.stop = True
        time.sleep(0.1)
        try:
            self.ser.close()
        except Exception:
            pass


# ================================================================= fake gateway (--simulate)
class FakeGateway:
    """The v2 gateway's serial output in virtual time: DEV, PHASE (with mask and samples), P and S lines
    for every packet and sample (exact uint32 microseconds, wrapping like micros()), GATE, TIME, and GW
    lines from a toy per-rule model. The boards' telemetry (200 + 50*N ms +-5%, 108-132 B on the wire)
    and the attack board's padding are generated here; inbound packets come from the orchestrator."""

    def __init__(self, boards, attack=None, bench=False, seed=1, missing=()):
        import numpy as np
        self.np, self.rng = np, np.random.default_rng(seed)
        self.boards, self.attack, self.bench = boards, attack, bench
        self.missing = set(missing)
        self.t0 = None
        self.queue_in = []
        self.win = {}
        self.last_in = {}
        self.base, self.centre, self.last_alarm = {}, {}, {}
        self.gate_seen = set()

    def reset(self, t):
        self.t0 = t
        self.t_last = t
        self.done = set()
        self.next_s = t + ENROL_S
        self.next_tx = {n: t + 4 + 2 * n + 0.5 for n in range(self.boards)}
        self.next_cycle = None
        self.win_end = t + ENROL_S + 10
        self.cycle = 0
        self.atk_phase, self.atk_last = 0, -1e9

    def us(self, t):
        return int(round((t - self.t0) * 1e6)) & 0xFFFFFFFF

    def boot(self, n):
        return self.t0 + 4 + 2 * n

    def inject_in(self, node, size, t):
        self.queue_in.append((t, node, size))

    def pad(self, n, t):
        a = self.attack
        if not a or n != a["node"]:
            return 0
        x = t - self.boot(n) - a["start"]
        if x < 0 or x >= a["ramp"] + a["hold"]:
            return 0
        return a["pad_max"] if x >= a["ramp"] else int(a["pad_max"] * x / a["ramp"])

    # ---- one poll: every line with its own time in (t_last, now]
    def poll(self, now):
        out = []
        if self.bench:
            if "bench" not in self.done:
                self.done.add("bench")
                out += [(self.t0 + 1.0, "BOOT,bench,max_dev=20,heap=250000,cpu_mhz=240")]
                k = 0
                for n in (3, 5, 10, 20):
                    for _ in range(3):
                        k += 1
                        h0 = 250000 - 1500 * n
                        us = [(2500 + 90 * n) * f for f in (0.4, 0.5, 0.5, 1.0, 0.8, 0.95)]
                        out.append((self.t0 + 20.0 * k, f"BENCH,{n},250000,{h0},{h0 - 4000},1500,{40 + 3 * n},"
                                    + ",".join(f"{u:.0f}" for u in us) + ",1"))
                out.append((self.t0 + 20.0 * k + 5, "BENCH,done"))
            ready = [x for x in out if x[0] <= now]
            self.pending = getattr(self, "pending", []) + [x for x in out if x[0] > now]
            ready += [x for x in self.pending if x[0] <= now]
            self.pending = [x for x in self.pending if x[0] > now]
            return sorted(ready)
        t0 = self.t0
        if "boot" not in self.done:
            self.done.add("boot")
            out += [(t0 + 0.3, "rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)"),
                    (t0 + 0.9, "BOOT,gw,ip=192.168.1.100,heap=203652"),
                    (t0 + 0.9, "HDR,GW,cycle,rule,alarm0,alarm1,alarm2,alarm3,alarm4,s0,s1,s2,s3,s4")]
        for n in range(self.boards):
            if n not in self.missing and f"dev{n}" not in self.done and now >= self.boot(n) + 0.6:
                self.done.add(f"dev{n}")
                out.append((self.boot(n) + 0.6, f"DEV,{n},192.168.1.{110 + n}"))
        mask = sum(1 << n for n in range(self.boards) if n not in self.missing)
        nd = bin(mask).count("1")
        for name, at, extra in (("warmup", ENROL_S, f",devices={nd},mask={mask}"), ("basis", ENROL_S + 600, ""),
                                ("calibration", ENROL_S + 660, ",samples=400,heap=150000"), ("learning", LEARN_AFTER_RESET_S, "")):
            if name not in self.done and now >= t0 + at:
                self.done.add(name)
                out.append((t0 + at, f"PHASE,{name},{int(at)}{extra}"))
                if name == "learning":
                    self.next_cycle = t0 + at + 10
                    self._calibrate()
        started = now >= t0 + ENROL_S
        # board telemetry
        for n in range(self.boards):
            if n in self.missing:
                continue
            while self.next_tx[n] <= now:
                t = self.next_tx[n]
                if t >= t0 + ENROL_S:
                    size = 108 + int(self.rng.integers(0, 25)) + (1 if self.rng.random() < 0.3 else 0) + self.pad(n, t)
                    out.append((t + 0.004, f"P,{n},0,{size},{self.us(t)}"))
                    self.win.setdefault(n, {"out": [], "ka": [], "atk": []})["out"].append(size)
                period = 0.2 + 0.05 * n
                self.next_tx[n] = t + period * self.rng.uniform(0.95, 1.05)
        # inbound packets from the laptop
        for (t, n, size) in self.queue_in:
            if started and n < self.boards and n not in self.missing:
                out.append((t + 0.006, f"P,{n},1,{size},{self.us(t)}"))
                kind = "ka" if size % 2 == 0 and size < 1000 else "atk"
                self.win.setdefault(n, {"out": [], "ka": [], "atk": []})[kind].append(size)
        self.queue_in = []
        # samples
        while self.next_s <= now:
            out.append((self.next_s + 0.003, f"S,{self.us(self.next_s)}"))
            self.next_s += 0.05
        while now >= self.win_end:
            self._roll()
            self.win_end += 10.0
        if self.next_cycle is not None:
            while now >= self.next_cycle:
                out += [(self.next_cycle + 0.002, l) for l in self._cycle()]
                self.next_cycle += 10.0
        # attack board lines
        self.t_last = now
        return sorted(out, key=lambda x: x[0])

    def board_lines(self, now):
        a = self.attack
        if not a:
            return []
        out, n = [], a["node"]
        b = self.boot(n)
        if now >= b and "board_boot" not in self.done:
            self.done.add("board_boot")
            out += [(b + 0.5, f"BOOT,{n},wifi=1,ch=1,ip=192.168.1.{110 + n},oled=0,ina226=0,dht22=0,heap=30000,floor=1.00,cal_rotate=0"),
                    (b + 0.5, f"TX,{n},period_ms={200 + 50 * n},jitter_pct=5"),
                    (b + 0.5, f"ATKCFG,{n},start_s={a['start']},ramp_s={a['ramp']},hold_s={a['hold']},pad_max={a['pad_max']}")]
        names = ["", "start", "ceiling", "end"]
        for ph, at in ((1, a["start"]), (2, a["start"] + a["ramp"]), (3, a["start"] + a["ramp"] + a["hold"])):
            if self.atk_phase < ph and now >= b + at:
                self.atk_phase = ph
                out.append((b + at, f"ATK,{n},{names[ph]},{int(at)}"))
        x = now - b
        if 1 <= self.atk_phase <= 2 and x - self.atk_last >= 60:
            self.atk_last = x
            out.append((now, f"PAD,{n},{int(x)},{self.pad(n, now)}"))
        return out

    # ---- toy detector (stand-in for gw_core, so the live GW lines move with the traffic)
    def _roll(self):
        for n in range(self.boards):
            w = self.win.get(n, {"out": [], "ka": [], "atk": []})
            prev = self.last_in.get(n, dict(out=120.0, ka=140.0, rate=1.0, all=140.0, n_all=10, n_atk=0))
            allin = w["ka"] + w["atk"]
            self.last_in[n] = dict(out=float(self.np.mean(w["out"])) if w["out"] else prev["out"],
                                   ka=float(self.np.mean(w["ka"])) if w["ka"] else prev["ka"],
                                   rate=len(w["ka"]) / 10.0,
                                   all=float(self.np.mean(allin)) if allin else prev["all"],
                                   n_all=len(allin), n_atk=len(w["atk"]))
        self.win = {}

    def _calibrate(self):
        for n in range(self.boards):
            li = self.last_in.get(n, dict(out=120.0, ka=140.0, rate=1.0))
            self.base[n] = {"out": li["out"], "in": li["ka"], "rate": max(li["rate"], 0.1)}
            for r in RULES:
                self.centre[(r, n)] = dict(self.base[n])
                self.last_alarm[(r, n)] = 0.0

    def _cycle(self):
        np = self.np
        self.cycle += 1
        live = [n for n in range(self.boards) if n not in self.missing]
        obs = {}
        for n in live:
            li = self.last_in[n]
            obs[n] = {"out": li["out"], "in": li["all"], "rate": li["n_all"] / 10.0, "n_atk": li["n_atk"]}
        shared = float(np.median([obs[n]["in"] - self.base[n]["in"] for n in live]))
        out = []
        for r in RULES:
            a, s = [-1.0] * 5, [-1.0] * 5
            for n in live:
                a[n] = self._alarm(r, n, obs[n], shared)
                s[n] = 1.0
            out.append(f"GW,{self.cycle},{r}," + ",".join("-1" if x < 0 else f"{x:.4f}" for x in a)
                       + "," + ",".join("-1" if x < 0 else f"{x:.3f}" for x in s))
            if r == "static" and self.cycle == 30:
                for n in live:
                    out.append(f"GATE,{n},0.0500")
        for n in live:
            out.append(f"FOA,{self.cycle},{n},0.1000,0.0500,0.500,{len(live) - 1}")
        out.append(f"TIME,{self.cycle},1200,1500,1500,3000,2400,2850,148000")
        return out

    def _alarm(self, rule, n, o, shared):
        c, b = self.centre[(rule, n)], self.base[n]
        sd = {"out": 6.0, "in": 6.0, "rate": 0.25}
        if rule == "auto" or (rule == "gate" and self.last_alarm[(rule, n)] <= 0.05):
            for k in sd:
                c[k] += 0.8 * (o[k] - c[k])
        elif rule in ("foa", "foav1", "lone"):
            br = 0.4 if rule != "foav1" else 0.4 + 0.004 * self.cycle
            if rule == "lone":
                c["in"] += max(-br, min(br, o["in"] - c["in"]))
            else:
                c["in"] += max(-3.0, min(3.0, shared - (c["in"] - b["in"])))
            c["out"] += max(-br, min(br, o["out"] - c["out"]))
            c["rate"] += 0.3 * (o["rate"] - c["rate"])
        d = max(abs(o[k] - c[k]) / sd[k] for k in sd)
        share = min(1.0, max(0.0, (d - 2.0) / 3.0)) + 0.02 * float(self.rng.random())
        share = min(share, 1.0)
        self.last_alarm[(rule, n)] = share
        return share


# ================================================================= the run
class Run:
    def __init__(self, a):
        self.a, self.kind = a, a.kind
        self.clock = Clock(a.simulate)
        arm = a.arm if a.kind == "poison" else None
        rid = a.run_id or (f"poison_old_b{a.block}" if arm == "old" else f"{a.kind}_b{a.block}")
        if a.retry and a.retry > 1:
            rid += f"_retry{a.retry}"
        self.run_id, self.arm = rid, arm
        self.dir = os.path.join(a.logs, rid)
        self.q = queue.Queue()
        self.readers = []
        self.fake = None
        self.dev, self.phase, self.learning = {}, None, None
        self.board_boot, self.atkcfg, self.atk = None, None, {}
        self.ka = None
        self.attacks = []                     # active paced senders: dict(node, pace)
        self.static_v = []                    # (time, alarm share) of the static rule on the victim
        self.warned = set()
        self.meta = dict(kind=a.kind, block=a.block, run_id=rid, arm=arm, boards=a.boards, victim=a.victim,
                         simulate=bool(a.simulate), gw_port=a.gw_port, board_port=a.board_port, gw_ip=a.gw,
                         timeline=dict(drift_at=DRIFT_AT, drift_ramp=DRIFT_RAMP, decoy_at=DECOY_AT, decoy_len=DECOY_LEN,
                                       eval_at=EVAL_AT, eval_len=EVAL_LEN, graded_at=GRADED_AT, graded_on=GRADED_ON,
                                       graded_min_gap=GRADED_MIN_GAP, graded_max_gap=GRADED_MAX_GAP),
                         gw_log="gateway.log", board_log=("board.log" if (a.board_port or (a.simulate and a.kind == "poison")) else None),
                         status="started")

    # ---- small helpers
    def say(self, msg):
        print(f"[{hhmm(self.clock.now())}] {msg}", flush=True)

    def banner(self, *lines):
        print("\n" + "=" * 72)
        for l in lines:
            print("  " + l)
        print("=" * 72 + "\n", flush=True)

    def event(self, key, t, *rest):
        with open(os.path.join(self.dir, "events.txt"), "a") as f:
            f.write(" ".join([key, f"{t:.3f}"] + [str(x) for x in rest]) + "\n")

    def save_meta(self):
        with open(os.path.join(self.dir, "run.json"), "w") as f:
            json.dump(self.meta, f, indent=1)

    def send(self, node, size):
        if self.fake:
            self.fake.inject_in(node, int(size), self.clock.now())
            return
        try:
            self.sock.sendto(b"\x00" * max(int(size) - gw_traffic.HEADER, 1), (self.a.gw, gw_traffic.RELAY_PORT0 + node))
        except OSError as e:
            self.send_errors = getattr(self, "send_errors", 0) + 1
            self.last_send_error = str(e)

    # ---- serial pump
    def pump(self):
        now = self.clock.now()
        if self.fake:
            for t, line in self.fake.poll(now):
                self.gw_sink.handle(t, line)
            if self.board_sink:
                for t, line in self.fake.board_lines(now):
                    self.board_sink.handle(t, line)
        while True:
            try:
                name, t, line = self.q.get_nowait()
            except queue.Empty:
                break
            self.on_line(name, t, line)
        if self.ka:
            self.ka.tick(now, self.send)
        for at in self.attacks:
            at["pace"].tick(now, lambda size, node=at["node"]: self.send(node, size))

    def on_line(self, name, t, line):
        f = line.split(",")
        if name == "gw":
            if f[0] == "DEV" and len(f) >= 3 and f[1].isdigit():
                n = int(f[1])
                if n not in self.dev:
                    self.dev[n] = f[2]
                    self.event("DEV", t, f"node={n}", f"ip={f[2]}")
                    exp = "" if n < self.a.boards else "  (NOT EXPECTED: is a fifth board powered?)"
                    self.say(f"board node {n} joined ({f[2]}), {len([d for d in self.dev if d < self.a.boards])} of {self.a.boards}{exp}")
            elif f[0] == "PHASE" and len(f) >= 2:
                self.phase = f[1]
                self.event("PHASE", t, f[1], ",".join(f[2:]))
                if f[1] == "learning" and self.learning is None:
                    self.learning = t
                elif f[1] != "learning":
                    self.say(f"gateway phase: {f[1]}")
            elif f[0] == "GW" and len(f) > 3 + self.a.victim and f[2] == "static":
                try:
                    self.static_v.append((t, float(f[3 + self.a.victim])))
                except ValueError:
                    pass
            elif f[0] == "BOOT":
                self.gw_boot = (t, line)
            elif f[0] == "HDR" and len(f) > 1 and f[1] == "GW":
                self.gw_hdr = line
            elif f[0] == "DROP":
                self.event("WARN", t, f"gateway_dropped={','.join(f[1:])}")
                if "drop" not in self.warned:
                    self.warned.add("drop")
                    self.say(f"WARNING: the gateway reports dropped serial lines ({line}); the run continues")
            elif f[0] == "BENCH" and len(f) >= 2 and f[1] == "done":
                self.bench_done = True
            elif f[0] in ("ERR",):
                self.event("WARN", t, line)
                self.say(f"WARNING from the gateway: {line}")
        else:
            if f[0] == "BOOT":
                self.board_boot = t
                self.event("BOARD_BOOT", t, line.replace(" ", "_"))
                self.say(f"the board on {self.a.board_port or 'USB'} booted: {line}")
            elif f[0] == "ATKCFG":
                self.atkcfg = dict(kv.split("=") for kv in f[2:] if "=" in kv)
                self.event("ATKCFG", t, *f[2:])
            elif f[0] == "ATK" and len(f) >= 3:
                self.atk[f[2]] = t
                self.event("ATK_" + f[2].upper(), t, line)
                self.say(f"attack board: {line}")

    def wait(self, cond, timeout, every=None, status=None):
        t0 = last = self.clock.now()
        while self.clock.now() - t0 < timeout:
            self.pump()
            if cond():
                return True
            if status and self.clock.now() - last >= every:
                last = self.clock.now()
                status()
            self.clock.tick()
        self.pump()
        return cond()

    # ---- open, reset, enrol, learning
    def open(self):
        if os.path.exists(self.dir):
            sys.exit(f"\nThe folder {self.dir} already exists: a run folder is never reused.\n"
                     f"If that run failed, run the same command again with --retry 2 (then 3, ...).")
        os.makedirs(self.dir)
        self.gw_sink = Sink("gw", os.path.join(self.dir, "gateway.log"), self.q)
        self.board_sink = Sink("board", os.path.join(self.dir, "board.log"), self.q) if self.meta["board_log"] else None
        if self.a.simulate:
            attack = None
            if self.kind == "poison":
                attack = dict(node=self.a.victim, start=ATK_START_S[self.arm], ramp=2400, hold=3600, pad_max=200)
            self.fake = FakeGateway(self.a.boards, attack=attack, bench=self.kind == "bench",
                                    missing=self.a.sim_missing or ())
        else:
            try:
                import serial  # noqa: F401
            except ImportError:
                sys.exit("pyserial is missing: run   python -m pip install pyserial")
            try:
                self.gw_reader = SerialReader(self.a.gw_port, GW_BAUD, self.gw_sink)
            except Exception as e:
                sys.exit(f"Cannot open the gateway port {self.a.gw_port}: {e}\n"
                         "Is the ESP32 plugged in, is that the right COM port (arduino-cli board list), and is no other "
                         "program (Arduino IDE, another PowerShell) using it?")
            self.readers.append(self.gw_reader)
            if self.a.board_port:
                try:
                    self.readers.append(SerialReader(self.a.board_port, BOARD_BAUD, self.board_sink))
                except Exception as e:
                    sys.exit(f"Cannot open the board port {self.a.board_port}: {e}")
            for r in self.readers:
                r.start()                     # logging runs BEFORE the reset
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.check_network()
        self.save_meta()

    def check_network(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((self.a.gw, 6000))
            ip = s.getsockname()[0]
            s.close()
        except OSError:
            ip = "none"
        self.meta["laptop_ip"] = ip
        if not ip.startswith("192.168.1."):
            self.say(f"WARNING: this laptop's address toward the gateway is {ip}, not 192.168.1.x. Join the ESP32's "
                     "Wi-Fi with the fixed address 192.168.1.200 (see the guide), or the keep-alives will not arrive.")

    def reset_gateway(self):
        time.sleep(0 if self.a.simulate else 1.0)          # a second of log before the reset
        t = self.clock.now()
        if self.fake:
            self.fake.reset(t)
        else:
            self.gw_reader.reset_esp32()
        self.t_reset = t
        self.event("RESET", t, f"port={self.a.gw_port}")
        self.say("Gateway (ESP32) reset through the USB cable.")
        ok = self.wait(lambda: hasattr(self, "gw_boot"), 15)
        if not ok:
            self.banner("ACTION NEEDED: the gateway did not answer.",
                        "Press the EN (reset) button on the ESP32 once now.")
            if not self.wait(lambda: hasattr(self, "gw_boot"), 60):
                self.fail("The gateway printed no BOOT line. Check the USB cable and that --gw-port is the ESP32's port.")
            self.t_reset = self.gw_boot[0]
        bline = self.gw_boot[1]
        self.meta["gateway_boot"] = bline
        if self.kind == "bench" and not bline.startswith("BOOT,bench"):
            self.fail("The gateway has the normal build, not the benchmark build. Flash it with -DGW_BENCH=1 first "
                      "(see the commands in the guide), then run this again with --retry 2.")
        if self.kind != "bench" and bline.startswith("BOOT,bench"):
            self.fail("The gateway still has the benchmark build. Flash the normal gateway build first.")

    def enrol(self):
        a = self.a
        want = list(range(a.boards))
        deadline = self.t_reset + ENROL_S
        self.banner("ACTION NEEDED NOW: press the RST button on every ESP8266 board,",
                    f"one after another: node {', node '.join(map(str, want))}" + (
                        f"  (the board on {a.board_port} too)" if a.board_port else ""),
                    f"You have until {hhmm(deadline)} (2 minutes). The gateway lists each board as it joins.")
        self.ka = gw_traffic.KeepAlive(a.boards, drift="none", t0=self.clock.now())   # keep-alives from the start
        self.event("TRAFFIC_START", self.clock.now(), f"boards={a.boards}", "drift=none")
        self.wait(lambda: self.phase is not None, ENROL_S + 60)
        missing = [n for n in want if n not in self.dev]
        if missing:
            self.fail(f"Board(s) node {', '.join(map(str, missing))} did not join the gateway during the 2-minute enrolment.\n"
                      "  Check that the board is powered, that it was flashed with that NODE_ID, and that it is on the ESP32's\n"
                      "  Wi-Fi (same name and password in foa_secrets.h and gw_secrets.h). Then run the same command with --retry 2.")
        self.event("ENROLLED", self.clock.now(), "nodes=" + ",".join(map(str, sorted(self.dev))))
        self.say(f"Enrolment closed: all {a.boards} boards joined.")
        if self.kind == "poison":
            if not self.wait(lambda: self.atkcfg is not None, 30):
                self.fail(f"The board on {a.board_port} printed no ATKCFG line: it has the normal build, or it was not reset.\n"
                          "  Flash the attack build on it (see the guide) and run this again with --retry 2.")
            start_s = int(float(self.atkcfg.get("start_s", 0)))
            if start_s != ATK_START_S[self.arm]:
                self.fail(f"The attack board was built with ATK_START_S={start_s}, but --arm {self.arm} needs "
                          f"{ATK_START_S[self.arm]}. Reflash it (see the guide) or use the matching --arm.")
            self.meta["atkcfg"] = self.atkcfg

    def wait_learning(self):
        eta = self.t_reset + LEARN_AFTER_RESET_S
        self.say(f"Warm-up and calibration. Learning starts at about {hhmm(eta)}. Nothing to do; keep this window open "
                 "and the laptop on the ESP32's Wi-Fi.")

        def status():
            errs = getattr(self, "send_errors", 0)
            self.say(f"  phase {self.phase}, learning in about {max(0, eta - self.clock.now()) / 60:.0f} min"
                     + (f"; {errs} keep-alives could not be sent ({self.last_send_error})" if errs else ""))
        if not self.wait(lambda: self.learning is not None, LEARN_AFTER_RESET_S + 600, every=300, status=status):
            self.fail("The gateway never reached PHASE,learning. Look at gateway.log for ERR lines.")
        self.event("LEARNING", self.learning)
        self.meta["learning"] = self.learning

    def fail(self, msg):
        self.meta["status"] = "failed"
        self.meta["error"] = msg
        self.event("STOP", self.clock.now(), "reason=failed")
        self.close()
        print("\n" + "!" * 72 + "\nRUN FAILED: " + msg + "\n" + "!" * 72)
        print(f"The logs so far are in {self.dir}")
        sys.exit(2)

    def close(self):
        for r in self.readers:
            r.close()
        self.gw_sink.close()
        if self.board_sink:
            self.board_sink.close()
        self.save_meta()

    # ---- the timelines
    def plan(self):
        L, k, v = self.learning, self.kind, self.a.victim
        acts = []                                   # (time, label, function)
        if k in ("drift_control", "freeze_shaped", "freeze_blind"):
            def drift(t):
                # same keep-alive object: its timing continues, only the drift parameters change
                self.ka.drift, self.ka.drift_at, self.ka.drift_ramp = "gentle", t, DRIFT_RAMP
                self.event("DRIFT", t, f"{t + DRIFT_RAMP:.3f}", "profile=gentle")
            acts.append((L + DRIFT_AT, "shared drift starts (gentle, 10-minute ramp)", drift))
            if k != "drift_control":
                arm = "shaped" if k == "freeze_shaped" else "blind"
                cfg = poisoner.DECOY_ARMS[arm]

                def decoy(t, arm=arm, cfg=cfg):
                    plan = lambda x: (cfg["size"], cfg["rate"]) if (x % cfg["every"]) < cfg["burst"] else None
                    self.attacks.append(dict(node=v, pace=Paced(t, DECOY_LEN, plan)))
                    self.event("DECOY", t, f"{t + DECOY_LEN:.3f}", f"arm={arm}", f"size={cfg['size']}", f"rate={cfg['rate']}",
                               f"burst={cfg['burst']}", f"every={cfg['every']}", f"node={v}")
                    self.event("START", t, "decoy", f"port={6000 + v}")
                    for b0, b1 in poisoner.decoy_windows(t, DECOY_LEN, cfg["burst"], cfg["every"]):
                        self.event("BURST", b0, f"{b1:.3f}")
                acts.append((L + DECOY_AT, f"{arm} decoys to node {v} for {DECOY_LEN / 60:.0f} min", decoy))
                acts.append((L + DECOY_AT + DECOY_LEN, "decoys end", lambda t: self.event("END", t, "decoy", f"port={6000 + v}")))
            acts.append((L + EVAL_AT, "evaluation window starts (30 min)", lambda t: None))
            acts.append((L + EVAL_AT + EVAL_LEN, "run ends", None))
            self.event("EVAL", L + EVAL_AT, f"{L + EVAL_AT + EVAL_LEN:.3f}")
        elif k == "detect_graded":
            acts.append((L + GRADED_AT, "flood level 1 (" + ", ".join(f"{sz} B at {r:g}/s" for sz, r in poisoner.GRADED_LEVELS)
                         + "; each next level starts when the board has recovered: 8 to 30 min after the flood)", None))
        elif k == "poison":
            cfg = self.atkcfg or {}
            b = self.board_boot or self.t_reset
            s, r, h = (float(cfg.get(x, d)) for x, d in (("start_s", 3000), ("ramp_s", 2400), ("hold_s", 3600)))
            acts.append((b + s, "attack board starts padding its telemetry (ATK,start expected)", lambda t: None))
            acts.append((b + s + r, "padding reaches its ceiling (ATK,ceiling expected)", lambda t: None))
            acts.append((b + s + r + h + POISON_HOLD_AFTER_END, "about when the run ends (after ATK,end)", lambda t: None))
        elif k == "preflight":
            pass
        return sorted(acts, key=lambda x: x[0])

    def execute(self, acts):
        print("\nTimeline (laptop clock):")
        for t, label, _ in acts:
            print(f"   {hhmm(t)}  {label}")
        print("", flush=True)
        end = acts[-1][0] if acts and acts[-1][2] is None and self.kind != "detect_graded" else None
        g = dict(idx=-1, t0=None, t1=None, next=acts[0][0]) if self.kind == "detect_graded" else None
        if self.kind == "poison":
            cfg = self.atkcfg or {}
            b = self.board_boot or self.t_reset
            hard_end = b + sum(float(cfg.get(x, d)) for x, d in (("start_s", 3000), ("ramp_s", 2400), ("hold_s", 3600))) + 1800
        pending = list(acts)
        last_status = self.clock.now()
        while True:
            now = self.clock.now()
            self.pump()
            while pending and now >= pending[0][0]:
                t, label, fn = pending.pop(0)
                if fn is not None:
                    fn(t if self.a.simulate else now)
                    self.say(label)
            if end is not None and now >= end:
                break
            if g is not None and self.graded_step(g, now):
                break
            if self.kind == "poison":
                if "end" in self.atk and now >= self.atk["end"] + POISON_HOLD_AFTER_END:
                    break
                if now >= hard_end:
                    self.event("WARN", now, "no_ATK_end")
                    self.say("WARNING: no ATK,end line from the attack board; stopping anyway.")
                    break
            if now - last_status >= (600 if not self.a.simulate else 1e9):
                last_status = now
                self.say(f"  running; {self.status_text()}")
            self.attacks = [x for x in self.attacks if not x["pace"].done]
            self.clock.tick()

    def graded_step(self, g, now):
        """detect_graded: flood level i for GRADED_ON s, then wait until the victim has recovered (the static
        rule under 10% for 3 cycles, at least GRADED_MIN_GAP, at most GRADED_MAX_GAP), then the next level.
        Returns True when the run is over."""
        v, levels = self.a.victim, poisoner.GRADED_LEVELS
        if g["t1"] is None and g["idx"] < len(levels) - 1 and now >= g["next"]:
            g["idx"] += 1
            size, rate = levels[g["idx"]]
            t0 = g["next"] if self.a.simulate else now
            g["t0"], g["t1"] = t0, t0 + GRADED_ON
            self.attacks.append(dict(node=v, pace=Paced(t0, GRADED_ON, lambda x, s=size, r=rate: (s, r))))
            self.event("LEVEL", t0, f"{t0 + GRADED_ON:.3f}", f"idx={g['idx']}", f"size={size}", f"rate={rate}", f"node={v}")
            self.event("START", t0, "flood", f"port={6000 + v}")
            self.say(f"flood level {g['idx'] + 1} of {len(levels)}: {size} B at {rate:g}/s to node {v} for {GRADED_ON / 60:.0f} min")
            return False
        if g["t1"] is not None and now >= g["t1"] + GRADED_MIN_GAP:
            recent = [a for t, a in self.static_v if t > g["t1"] + 10]
            ok = len(recent) >= RECOVERED_CYCLES and all(a < RECOVERED_BELOW for a in recent[-RECOVERED_CYCLES:])
            if ok or now >= g["t1"] + GRADED_MAX_GAP:
                self.event("RECOVERED" if ok else "NOT_RECOVERED", now, f"idx={g['idx']}", f"minutes={(now - g['t1']) / 60:.1f}")
                self.say(f"  node {v} " + ("recovered" if ok else "has NOT recovered (cap reached)")
                         + f" {(now - g['t1']) / 60:.0f} min after level {g['idx'] + 1}")
                g["t1"], g["next"] = None, now
                if g["idx"] == len(levels) - 1:
                    return True
        return False

    def status_text(self):
        try:
            with open(self.gw_sink.path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 20000))
                tail = f.read().decode(errors="replace").splitlines()
            gw = [l.split(" ", 1)[1].split(",") for l in tail if " GW," in l]
            last = {g[2]: g for g in gw}
            v = self.a.victim
            return "alarms on node %d: " % v + ", ".join(f"{r} {100 * float(last[r][3 + v]):.0f}%" for r in ("static", "gate", "foa") if r in last)
        except Exception:
            return "no GW line yet"

    # ---- preflight check (P and S lines)
    def preflight_check(self):
        self.say("Checking traffic for 60 s (telemetry from every board, keep-alives to every board, samples)...")
        g = self.gw_sink
        with g.lock:
            o0, i0, s0 = dict(g.p_out), dict(g.p_in), g.s_count
        t0 = self.clock.now()
        self.wait(lambda: False, 60)
        dt = self.clock.now() - t0
        rows, ok = [], True
        for n in range(self.a.boards):
            out = (g.p_out.get(n, 0) - o0.get(n, 0)) / dt
            inn = (g.p_in.get(n, 0) - i0.get(n, 0)) / dt
            sizes = g.sizes_out.get(n, [])[-200:]
            import statistics
            sd = statistics.pstdev(sizes) if len(sizes) > 2 else 0.0
            exp = 1000.0 / (200 + 50 * n)
            good = abs(out - exp) < 0.25 * exp and inn > 0.4 and sd > 1.0
            ok &= good
            rows.append(dict(node=n, out_per_s=out, expected_out_per_s=exp, in_per_s=inn, out_size_sd=sd, ok=good))
            print(f"   node {n}: telemetry {out:4.2f}/s (expected {exp:4.2f}), keep-alives in {inn:4.2f}/s, "
                  f"telemetry size spread {sd:4.1f} B  {'OK' if good else 'PROBLEM'}")
        srate = (g.s_count - s0) / dt
        ok &= 15 <= srate <= 25
        print(f"   gateway samples {srate:4.1f}/s (expected 20)  {'OK' if 15 <= srate <= 25 else 'PROBLEM'}")
        if getattr(self, "send_errors", 0):
            print(f"   {self.send_errors} keep-alives could not be sent: {self.last_send_error}")
        res = dict(ok=bool(ok), boards=rows, samples_per_s=srate, devices=sorted(self.dev), gateway_boot=self.meta.get("gateway_boot"))
        with open(os.path.join(self.dir, "result_preflight.json"), "w") as f:
            json.dump(res, f, indent=1)
        if ok:
            self.banner("PREFLIGHT PASSED: the testbed is ready for the long runs.")
        else:
            self.banner("PREFLIGHT FOUND A PROBLEM (see the lines marked PROBLEM above).",
                        "Telemetry missing: that board is off or not on the gateway's Wi-Fi.",
                        "Keep-alives missing: the laptop is not on the gateway's Wi-Fi with 192.168.1.200.",
                        "Size spread 0: that board still has the old firmware; flash the new one.")
        return ok

    # ---- main
    def go(self):
        a = self.a
        print(f"\nFOA gateway testbed v2: {self.kind}, run folder {self.dir}"
              + ("  [SIMULATED, virtual time]" if a.simulate else f"  (gateway {a.gw_port}" + (f", board {a.board_port})" if a.board_port else ")")))
        if self.kind == "poison" and not a.board_port and not a.simulate:
            sys.exit("The poison run needs the attack board's USB port: add --board-port COM10 (its port).")
        self.open()
        self.event("RUN", self.clock.now(), f"run={self.run_id}", f"kind={self.kind}", f"block={a.block}",
                   f"boards={a.boards}", f"victim={a.victim}", f"simulate={int(bool(a.simulate))}")
        try:
            self.reset_gateway()
            if self.kind == "bench":
                self.say("Benchmark build: 3, 5, 10 and 20 dummy devices, three times each. Waiting for BENCH,done (a few minutes)...")
                if not self.wait(lambda: getattr(self, "bench_done", False), 3600):
                    self.fail("No BENCH,done line within an hour.")
            else:
                self.enrol()
                if self.kind == "preflight":
                    ok = self.preflight_check()
                    self.meta["status"] = "complete" if ok else "problem"
                    self.event("STOP", self.clock.now(), "reason=done")
                    self.close()
                    return 0 if ok else 1
                self.wait_learning()
                self.say("LEARNING started.")
                self.execute(self.plan())
            self.event("STOP", self.clock.now(), "reason=done")
            self.meta["status"] = "complete"
        except KeyboardInterrupt:
            self.event("STOP", self.clock.now(), "reason=ctrl_c")
            self.meta["status"] = "aborted"
            self.close()
            print(f"\nStopped with Ctrl+C. The logs are in {self.dir}. Start this run again with --retry 2.")
            return 1
        self.close()
        self.say("Run complete. Analysing...")
        subprocess.run([PY, os.path.join(HERE, "gw_analyze.py"), "run", self.dir], check=False)
        print(f"\nDone. Everything is in {self.dir}")
        return 0


class Paced:
    """Credit-based sender: sends what is due since the last tick, whatever the tick length."""

    def __init__(self, start, duration, plan):
        self.start, self.duration, self.plan = start, duration, plan
        self.credit, self.last, self.done = 1.0, None, False

    def tick(self, now, send):
        if self.done or now < self.start:
            return
        x = now - self.start
        if x >= self.duration:
            self.done = True
            return
        p = self.plan(x)
        if p is None:
            self.credit, self.last = 1.0, None
            return
        size, rate = p
        if self.last is not None:
            self.credit += rate * (now - self.last)
        self.last = now
        n = int(self.credit)
        self.credit -= n
        for _ in range(min(n, 500)):
            send(size)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["preflight", "drift_control", "freeze_shaped", "freeze_blind", "detect_graded", "poison", "bench"])
    ap.add_argument("--block", type=int, default=1, help="block number (1, 2, 3): one block = one run of every kind")
    ap.add_argument("--gw-port", default="COM9", help="the ESP32 gateway's serial port (default COM9)")
    ap.add_argument("--board-port", default=None, help="the attack board's serial port, for the poison run (e.g. COM10)")
    ap.add_argument("--boards", type=int, default=4, help="number of ESP8266 boards, node ids 0..boards-1 (default 4)")
    ap.add_argument("--victim", type=int, default=0, help="node id of the attacked board (default 0)")
    ap.add_argument("--arm", choices=["young", "old"], default="young", help="poison: young (ATK_START_S=3000) or old (6600)")
    ap.add_argument("--retry", type=int, default=0, help="2, 3, ...: repeat a failed run in a new folder")
    ap.add_argument("--run-id", default=None, help="override the run folder name")
    ap.add_argument("--gw", default="192.168.1.100", help="the gateway's IP address")
    ap.add_argument("--logs", default="logs", help="the folder that holds every run folder (default logs)")
    ap.add_argument("--simulate", action="store_true", help="rehearse against a fake gateway in virtual time")
    ap.add_argument("--sim-missing", type=int, nargs="*", default=None, help="simulate: node ids that never join (tests the failure path)")
    a = ap.parse_args()
    if not 1 <= a.boards <= 5:
        sys.exit("--boards must be 1 to 5")
    sys.exit(Run(a).go())


if __name__ == "__main__":
    main()
