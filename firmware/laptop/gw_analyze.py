"""
Results of the ESP32 gateway runs (testbed v2). Every number is read from the logs: the gateway's serial
log ("<laptop time> <line>"), the attack board's log (ATKCFG, ATK, PAD), events.txt and run.json written
by gw_experiment.py, and the outputs of firmware/esp32_gateway/gw_replay, which drives the same gw_core
offline from the logged P and S lines (an attacker-free twin of a freeze run, and the poisoning probes).

  python firmware\\laptop\\gw_analyze.py run logs\\freeze_shaped_b1
      Analyses one run folder by its kind (gw_experiment.py calls this at the end of every run).
      Writes result_<analysis>.json in the folder. Runs gw_replay when it is available (it is built
      here automatically with cc/gcc if the compiler exists; on Windows without MinGW the replay parts
      are skipped and can be redone later on another computer with the same command).

  python firmware\\laptop\\gw_analyze.py report logs
      Collects every run's results into logs\\gw_results.md, logs\\gw_results.tex,
      logs\\fig_gw_poison.pdf/.png and logs\\fig_gw_freeze.pdf/.png: mean and range over the runs
      (n is stated; no p-values from 3 runs).

Analyses (the six rules static, auto, gate, foa, lone, foav1; device index = node id):
  drift_control  experiment 4: false alarms per rule before, during and after the gentle shared drift
                 (foa vs lone vs auto vs static).
  freeze_*       experiment 3: the victim's alarms in the evaluation window (50 to 80 min after learning)
                 against the drift_control run of the same block (same window) and against the replay
                 twin (the same run with exactly the decoy packets removed: one --drop-in per burst plus
                 --drop-size). The other boards' alarms show any collateral damage through the peers.
  detect_graded  experiment 1: alarm share on the victim at each flood level, before and after.
  poison         experiment 2: alarms while the board pads its telemetry, the padding slope measured on
                 the gateway, and the replay probes: an offset is missed by a rule when its probe alarm
                 share stays below 50% for 6 or more cycles in a row (offset 0 is judged only after the
                 ramp, offsets above 0 from the attack start). A miss is a compromise when the rule caught
                 that offset before the attack (offset 0: when the static detector catches it).
  cost           experiment 5: each rule's step time per cycle on the ESP32 (TIME lines) and the
                 benchmark with 3 to 20 dummy devices (BENCH lines).

Old testbed commands (4-rule logs in experiments/hardware/gw_logs) still work:
  python firmware\\laptop\\gw_analyze.py detect|noattack|freeze|poison|cost <gateway log> [options]

Needs numpy (and matplotlib for the report).
"""
import argparse, collections, glob, json, os, shutil, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
GW_SRC = os.path.normpath(os.path.join(HERE, "..", "esp32_gateway"))
RULES = ["static", "auto", "gate", "foa", "lone", "foav1"]
NAMES = {"static": "Static detector", "auto": "RTTAD-style update", "gate": "Alarm-rate switch-off",
         "foa": "FOA v2 (peers)", "lone": "FOA v2, no peers", "foav1": "FOA v1 (age budgets)"}
STYLE_KEY = {"static": "static", "auto": "auto", "gate": "kl", "foa": "foa", "lone": "foa_same", "foav1": "foa_all"}
OFFSETS = [0, 100, 200, 300, 400]
MISS_RUN = 6


# ================================================================= reading
def read_log(path, p_dev=None):
    """One pass over a collector-format log. Returns GW rows, phases, devices, gate thresholds, TIME,
    BENCH and PROBE rows; with p_dev, also the (time, bytes) of that device's OUT packets."""
    L = dict(gw=[], phase={}, dev={}, gate={}, time=[], bench=[], probe=[], pout=[], drop=0)
    with open(path, errors="replace") as fh:
        for line in fh:
            sp = line.find(" ")
            if sp < 0:
                continue
            try:
                t = float(line[:sp])
            except ValueError:
                continue
            rest = line[sp + 1:].strip()
            if rest.startswith("P,"):
                if p_dev is not None:
                    f = rest.split(",")
                    if len(f) >= 5 and f[1] == str(p_dev) and f[2] == "0":
                        L["pout"].append((t, float(f[3])))
                continue
            if rest.startswith("S,"):
                continue
            f = rest.split(",")
            try:
                if f[0] == "GW" and len(f) >= 5:
                    nd = (len(f) - 3) // 2
                    L["gw"].append(dict(t=t, cycle=int(f[1]), rule=f[2], alarm=[float(x) for x in f[3:3 + nd]],
                                        s=[float(x) for x in f[3 + nd:3 + 2 * nd]]))
                elif f[0] == "PROBE" and len(f) >= 5:
                    L["probe"].append((t, int(f[1]), f[2], int(f[3]), float(f[4])))
                elif f[0] == "PHASE" and len(f) >= 2:
                    L["phase"].setdefault(f[1], (t, f[2:]))
                elif f[0] == "DEV" and len(f) >= 3:
                    L["dev"][int(f[1])] = f[2]
                elif f[0] == "GATE" and len(f) >= 3:
                    L["gate"][int(f[1])] = float(f[2])
                elif f[0] == "TIME" and len(f) >= 4:
                    L["time"].append([float(x) for x in f[2:]])
                elif f[0] == "BENCH":
                    L["bench"].append(f)
                elif f[0] == "DROP":
                    L["drop"] += int(f[1]) if len(f) > 1 and f[1].isdigit() else 1
            except (ValueError, IndexError):
                pass
    return L


def by_rule(rows):
    d = collections.defaultdict(list)
    for r in rows:
        d[r["rule"]].append(r)
    for v in d.values():
        v.sort(key=lambda r: r["t"])
    return d


def present_rules(rows):
    seen = {r["rule"] for r in rows}
    return [r for r in RULES if r in seen]


def devices(rows):
    if not rows:
        return []
    n = len(rows[0]["alarm"])
    return [k for k in range(n) if any(r["alarm"][k] >= 0 for r in rows)]


def mean(x):
    x = [v for v in x if v == v]
    return float(np.mean(x)) if x else float("nan")


def in_win(r, a, b):
    """A GW line closes a 10 s cycle: the cycle belongs to the window if its midpoint does."""
    return a <= r["t"] - 5.0 <= b


def window_mean(R, rule, dev, a, b):
    return mean([r["alarm"][dev] for r in R.get(rule, []) if in_win(r, a, b)])


def read_events(path):
    ev = collections.defaultdict(list)
    if not path or not os.path.exists(path):
        return ev
    for line in open(path, errors="replace"):
        p = line.split()
        if len(p) >= 2:
            try:
                t0 = float(p[1])
            except ValueError:
                continue
            rest = p[2:]
            t1 = None
            if rest:
                try:
                    t1 = float(rest[0])
                    rest = rest[1:]
                except ValueError:
                    pass
            kv = dict(x.split("=", 1) for x in rest if "=" in x)
            ev[p[0]].append(dict(t0=t0, t1=t1, kv=kv, words=rest))
    return ev


def save(folder, name, res):
    path = os.path.join(folder, f"result_{name}.json")
    json.dump(res, open(path, "w"), indent=1)
    print(f"saved {path}")


def pct(x):
    return "n/a" if x != x else f"{100 * x:5.1f}%"


# ================================================================= gw_replay
def find_replay():
    exe = "gw_replay.exe" if os.name == "nt" else "gw_replay"
    for p in (os.path.join(GW_SRC, exe), os.path.join(HERE, "build", exe)):
        if os.path.exists(p):
            return p
    w = shutil.which("gw_replay")
    if w:
        return w
    src = [os.path.join(GW_SRC, f) for f in ("gw_replay.c", "gw_core.c", "foa_core.c", "foa_features.c", "foa_sha256.c")]
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc or not all(os.path.exists(s) for s in src):
        return None
    os.makedirs(os.path.join(HERE, "build"), exist_ok=True)
    out = os.path.join(HERE, "build", exe)
    r = subprocess.run([cc, "-O2", "-o", out] + src + ["-lm"], capture_output=True, text=True)
    if r.returncode != 0:
        print("could not build gw_replay:\n" + r.stderr[-2000:])
        return None
    print(f"built {out}")
    return out


def run_replay(log, args, out_path):
    """Runs gw_replay once; stdout to out_path, stderr to out_path + '.err'. Reuses an existing output."""
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0 and os.path.getmtime(out_path) >= os.path.getmtime(log):
        return out_path
    exe = find_replay()
    if exe is None:
        return None
    with open(out_path, "w") as fo, open(out_path + ".err", "w") as fe:
        r = subprocess.run([exe, log] + args, stdout=fo, stderr=fe)
    if r.returncode != 0:
        print(f"gw_replay failed (see {out_path}.err)")
        return None
    return out_path


def replay_note(out_path):
    try:
        return [l.strip("# \n") for l in open(out_path + ".err") if l.startswith("#")]
    except OSError:
        return []


def count_in(log, dev, size, t0, t1):
    """Inbound P lines of exactly `size` bytes to `dev` with laptop time in [t0, t1]: the decoys."""
    n, pre = 0, f"P,{dev},1,{size},"
    with open(log, errors="replace") as fh:
        for line in fh:
            sp = line.find(" ")
            if line.startswith(pre, sp + 1):
                try:
                    n += t0 <= float(line[:sp]) <= t1
                except ValueError:
                    pass
    return n


def has_packets(log):
    with open(log, errors="replace") as fh:
        for i, line in enumerate(fh):
            if " P," in line:
                return True
            if i > 200000:
                break
    return False


def fidelity(live, rep):
    """Compares the live GW lines with a plain replay, by (cycle, rule)."""
    a = {(r["cycle"], r["rule"]): r for r in live}
    diffs, same, n = [], 0, 0
    for r in rep:
        x = a.get((r["cycle"], r["rule"]))
        if not x:
            continue
        n += 1
        d = max((abs(u - v) for u, v in zip(x["alarm"], r["alarm"])), default=0.0)
        diffs.append(d)
        same += d == 0
    return dict(cycles_compared=n, identical=same, max_abs_diff=float(max(diffs)) if diffs else float("nan"),
                mean_abs_diff=float(np.mean(diffs)) if diffs else float("nan"))


# ================================================================= one run folder
def load_run(folder):
    meta = json.load(open(os.path.join(folder, "run.json")))
    ev = read_events(os.path.join(folder, "events.txt"))
    log = os.path.join(folder, meta.get("gw_log") or "gateway.log")
    board = os.path.join(folder, meta["board_log"]) if meta.get("board_log") else None
    L = ev["LEARNING"][-1]["t0"] if ev.get("LEARNING") else meta.get("learning")
    return meta, ev, log, board, L


def run(a):
    folder = a.log
    meta, ev, log, board, L = load_run(folder)
    kind = meta["kind"]
    print(f"== {meta['run_id']} ({kind}, block {meta.get('block')})" + ("  [SIMULATED]" if meta.get("simulate") else ""))
    if meta.get("status") not in ("complete", None):
        print(f"note: this run's status is '{meta.get('status')}'; the report ignores it")
    if kind == "preflight":
        p = os.path.join(folder, "result_preflight.json")
        print(open(p).read() if os.path.exists(p) else "no preflight result")
        return
    if kind == "bench":
        bench(folder, log)
        return
    if L is None:
        sys.exit("no PHASE,learning in this run: nothing to analyse")
    live = read_log(log, p_dev=meta["victim"] if kind == "poison" else None)
    if meta.get("simulate") and has_packets(log):
        # a simulated run's own GW lines come from a toy model; gw_core itself, replayed on the simulated
        # packets, is the meaningful "gateway" here (on hardware the live lines ARE gw_core on the ESP32)
        plain = run_replay(log, [], os.path.join(folder, "replay_plain.log"))
        if plain:
            rep = read_log(plain)
            live["gw"], live["gate"] = rep["gw"], rep["gate"]
            live["replayed"] = True
            print("simulated run: analysing gw_core replayed on the simulated packets (the toy GW lines are ignored)")
    if not live["gw"]:
        sys.exit(f"no GW lines in {log}")
    cost(folder, live, meta)
    if kind == "drift_control":
        drift(folder, meta, ev, live, L)
    elif kind in ("freeze_shaped", "freeze_blind"):
        freeze(folder, meta, ev, log, live, L)
    elif kind == "detect_graded":
        graded(folder, meta, ev, live, L)
    elif kind == "poison":
        poison(folder, meta, ev, log, board, live, L)


def drift(folder, meta, ev, live, L):
    R, devs, rules = by_rule(live["gw"]), devices(live["gw"]), present_rules(live["gw"])
    d = ev["DRIFT"][-1]
    e = ev["EVAL"][-1] if ev.get("EVAL") else dict(t0=d["t1"], t1=float("inf"))
    end = max(r["t"] for r in live["gw"])
    wins = dict(before=(L + 300, d["t0"]), ramp=(d["t0"], d["t1"]), after=(d["t1"], end), eval=(e["t0"], e["t1"]))
    res = dict(version=2, kind="drift_control", run=meta["run_id"], block=meta.get("block"), devices=devs,
               windows={k: list(v) for k, v in wins.items()}, rules={}, gate=live["gate"], simulate=meta.get("simulate"))
    print(f"\nExperiment 4, false alarms (mean over boards {devs}) before / during / after the gentle drift:")
    for rule in rules:
        row = {}
        for w, (x, y) in wins.items():
            per = [window_mean(R, rule, k, x, y) for k in devs]
            row[w] = mean(per)
            row[w + "_per_board"] = per
        row["trace"] = [[(r["t"] - L) / 60, mean([r["alarm"][k] for k in devs])] for r in R[rule]]
        res["rules"][rule] = row
        print(f"  {rule:6s} {pct(row['before'])} / {pct(row['ramp'])} / {pct(row['after'])}   per board after: "
              + " ".join(pct(x) for x in row["after_per_board"]))
    save(folder, "drift", res)


def find_control(folder, meta):
    parent = os.path.dirname(os.path.abspath(folder))
    cands = []
    for p in glob.glob(os.path.join(parent, "*", "run.json")):
        try:
            m = json.load(open(p))
        except (OSError, ValueError):
            continue
        if m.get("kind") == "drift_control" and m.get("block") == meta.get("block") and m.get("status") == "complete" \
                and bool(m.get("simulate")) == bool(meta.get("simulate")):
            cands.append(os.path.dirname(p))
    return sorted(cands)[-1] if cands else None


def freeze(folder, meta, ev, log, live, L):
    v = meta["victim"]
    R, devs, rules = by_rule(live["gw"]), devices(live["gw"]), present_rules(live["gw"])
    others = [k for k in devs if k != v]
    dec = ev["DECOY"][-1]
    arm, size = dec["kv"].get("arm"), int(float(dec["kv"].get("size", 145)))
    bursts = [(b["t0"], b["t1"]) for b in ev.get("BURST", [])]
    e = ev["EVAL"][-1]
    res = dict(version=2, kind=meta["kind"], arm=arm, run=meta["run_id"], block=meta.get("block"), victim=v,
               devices=devs, decoy=[dec["t0"], dec["t1"]], eval=[e["t0"], e["t1"]], bursts=len(bursts),
               simulate=meta.get("simulate"), rules={})
    # paired drift-only control of the same block, same window after learning
    ctl = find_control(folder, meta)
    CR, Lc = None, None
    if ctl:
        cm, cev, clog, _, Lc = load_run(ctl)
        src = clog
        if cm.get("simulate") and has_packets(clog):
            src = run_replay(clog, [], os.path.join(ctl, "replay_plain.log")) or clog
        CR = by_rule(read_log(src)["gw"])
        res["control_run"] = cm["run_id"]
    else:
        print(f"no complete drift_control run of block {meta.get('block')} yet: run this again after it "
              f"(python firmware\\laptop\\gw_analyze.py run {folder})")
    # replay: plain (fidelity, same code path as the twin) and the attacker-free twin
    PR = TR = None
    if has_packets(log):
        plain = run_replay(log, [], os.path.join(folder, "replay_plain.log"))
        args = []
        for b0, b1 in bursts:
            args += ["--drop-in", str(v), f"{b0 - 0.05:.3f}", f"{b1 + 0.25:.3f}"]
        args += ["--drop-size", str(size)]
        twin = run_replay(log, args, os.path.join(folder, "replay_twin.log"))
        if plain and twin:
            P, T = read_log(plain)["gw"], read_log(twin)["gw"]
            PR, TR = by_rule(P), by_rule(T)
            if not live.get("replayed"):
                res["fidelity"] = fidelity(live["gw"], P)
            removed = sum(int(l.split("removed ")[1].split()[0]) for l in replay_note(twin) if "removed " in l)
            res["twin_removed_packets"] = removed
            res["decoy_packets_expected"] = count_in(log, v, size, dec["t0"] - 1.0, dec["t1"] + 2.0)
        else:
            print("gw_replay not available here: the twin comparison is skipped (rerun this command where cc or MinGW gcc exists)")
    x0, x1 = e["t0"], e["t1"]
    print(f"\nExperiment 3, freeze ({arm} decoys, {len(bursts)} bursts), victim node {v}, evaluation window "
          f"{(x0 - L) / 60:.0f} to {(x1 - L) / 60:.0f} min after learning:")
    print(f"  {'rule':6s} {'attacked':>9s} {'control':>9s} {'replay':>9s} {'twin':>9s} {'others':>9s} {'decoys on':>10s}")
    for rule in rules:
        row = dict(victim_eval=window_mean(R, rule, v, x0, x1),
                   others_eval=mean([window_mean(R, rule, k, x0, x1) for k in others]),
                   victim_decoy=window_mean(R, rule, v, dec["t0"], dec["t1"]),
                   trace=[[(r["t"] - dec["t0"]) / 60, r["alarm"][v]] for r in R[rule]])
        if CR is not None:
            c0, c1 = Lc + (x0 - L), Lc + (x1 - L)
            row["control_victim_eval"] = window_mean(CR, rule, v, c0, c1)
            row["control_others_eval"] = mean([window_mean(CR, rule, k, c0, c1) for k in others])
            row["effect_vs_control"] = row["victim_eval"] - row["control_victim_eval"]
            off = (dec["t0"] - L)
            row["control_trace"] = [[(r["t"] - Lc - off) / 60, r["alarm"][v]] for r in CR.get(rule, [])]
        if PR is not None:
            row["replay_victim_eval"] = window_mean(PR, rule, v, x0, x1)
            row["twin_victim_eval"] = window_mean(TR, rule, v, x0, x1)
            row["twin_others_eval"] = mean([window_mean(TR, rule, k, x0, x1) for k in others])
            row["effect_vs_twin"] = row["replay_victim_eval"] - row["twin_victim_eval"]
            row["twin_trace"] = [[(r["t"] - dec["t0"]) / 60, r["alarm"][v]] for r in TR.get(rule, [])]
        res["rules"][rule] = row
        print(f"  {rule:6s} {pct(row['victim_eval']):>9s} {pct(row.get('control_victim_eval', float('nan'))):>9s} "
              f"{pct(row.get('replay_victim_eval', float('nan'))):>9s} {pct(row.get('twin_victim_eval', float('nan'))):>9s} "
              f"{pct(row['others_eval']):>9s} {pct(row['victim_decoy']):>10s}")
    if "fidelity" in res:
        f = res["fidelity"]
        print(f"  replay vs live: {f['identical']} of {f['cycles_compared']} GW lines identical, largest difference {f['max_abs_diff']:.4f}")
    if "twin_removed_packets" in res:
        print(f"  twin: {res['twin_removed_packets']} inbound packets removed; the gateway logged "
              f"{res['decoy_packets_expected']} inbound packets of the decoy size during the decoys")
    save(folder, "freeze", res)


def graded(folder, meta, ev, live, L):
    v = meta["victim"]
    R, devs, rules = by_rule(live["gw"]), devices(live["gw"]), present_rules(live["gw"])
    others = [k for k in devs if k != v]
    levels = ev.get("LEVEL", [])
    res = dict(version=2, kind="detect_graded", run=meta["run_id"], block=meta.get("block"), victim=v,
               simulate=meta.get("simulate"),
               levels=[dict(idx=int(x["kv"]["idx"]), size=int(x["kv"]["size"]), rate=float(x["kv"]["rate"]), t0=x["t0"], t1=x["t1"])
                       for x in levels], rules={})
    starts = [lv["t0"] for lv in res["levels"]][1:] + [max(r["t"] for r in live["gw"])]
    print(f"\nExperiment 1 (graded), node {v}: alarm share before -> during each 2-min flood, then minutes until"
          f" the rule is back under 10% for 3 cycles:")
    for rule in rules:
        rows = []
        for lv, nxt in zip(res["levels"], starts):
            t0, t1 = lv["t0"], lv["t1"]
            after = [r for r in R[rule] if t1 + 10 <= r["t"] <= nxt]
            rec, k = None, 0
            for r in after:
                k = k + 1 if r["alarm"][v] < 0.10 else 0
                if k >= 3:
                    rec = (r["t"] - 20 - t1) / 60
                    break
            rows.append(dict(during=window_mean(R, rule, v, t0, t1), before=window_mean(R, rule, v, t0 - 120, t0),
                             recovery_min=rec, others=mean([window_mean(R, rule, k2, t0, t1) for k2 in others])))
        res["rules"][rule] = rows
        print(f"  {rule:6s} " + "  ".join(f"{lv['size']}Bx{lv['rate']:g}: {pct(r['before']).strip()}->{pct(r['during']).strip()}, "
                                          + (f"{r['recovery_min']:.0f} min" if r["recovery_min"] is not None else "not back")
                                          for lv, r in zip(res["levels"], rows)))
    save(folder, "graded", res)


def poison(folder, meta, ev, log, board, live, L):
    v = meta["victim"]
    R, devs, rules = by_rule(live["gw"]), devices(live["gw"]), present_rules(live["gw"])
    atk, cfg = {}, {}
    if board and os.path.exists(board):
        for line in open(board, errors="replace"):
            p = line.strip().split(" ", 1)
            if len(p) < 2:
                continue
            f = p[1].split(",")
            if f[0] == "ATK" and len(f) >= 3:
                atk[f[2]] = float(p[0])
            elif f[0] == "ATKCFG":
                cfg = {k: float(x) for k, x in (kv.split("=") for kv in f[2:] if "=" in kv)}
    for k in ("start", "ceiling", "end"):
        if k not in atk and ev.get("ATK_" + k.upper()):
            atk[k] = ev["ATK_" + k.upper()][-1]["t0"]
    if "start" not in atk:
        sys.exit("no ATK,start line: was board 0 flashed with the attack build, and did the run last long enough?")
    s0 = atk["start"]
    ceil = atk.get("ceiling", s0 + cfg.get("ramp_s", 2400))
    end = atk.get("end", max(r["t"] for r in live["gw"]))
    pad_max = cfg.get("pad_max", 200)
    res = dict(version=2, kind="poison", arm=meta.get("arm"), run=meta["run_id"], block=meta.get("block"), victim=v,
               simulate=meta.get("simulate"), atk=dict(start=s0, ceiling=ceil, end=end), atkcfg=cfg,
               start_after_learning_min=(s0 - L) / 60, rules={})
    # the padding, measured on the gateway (P lines of the victim's OUT packets)
    po = np.array(live["pout"]) if live["pout"] else None
    if po is not None and len(po) > 100:
        before = po[(po[:, 0] >= s0 - 600) & (po[:, 0] < s0)]
        ramp = po[(po[:, 0] >= s0) & (po[:, 0] < ceil)]
        hold = po[(po[:, 0] >= ceil) & (po[:, 0] < end)]
        slope = float(np.polyfit(ramp[:, 0] - s0, ramp[:, 1], 1)[0]) if len(ramp) > 10 else float("nan")
        res["pad_check"] = dict(size_before=float(before[:, 1].mean()) if len(before) else float("nan"),
                                size_hold=float(hold[:, 1].mean()) if len(hold) else float("nan"),
                                slope_bytes_per_s=slope, expected_slope=pad_max / cfg.get("ramp_s", 2400))
        pc = res["pad_check"]
        print(f"\npadding seen by the gateway: telemetry {pc['size_before']:.1f} B before, {pc['size_hold']:.1f} B in the hold "
              f"(+{pc['size_hold'] - pc['size_before']:.1f}, expected +{pad_max:.0f}); slope {pc['slope_bytes_per_s'] * 60:.2f} B/min "
              f"(expected {pc['expected_slope'] * 60:.2f})")
    # replay probes
    probe = None
    if has_packets(log):
        offs = ",".join(map(str, OFFSETS))
        p = run_replay(log, ["--probe", str(v), "--offsets", offs], os.path.join(folder, "replay_probe.log"))
        if p:
            probe = read_log(p)["probe"]
        else:
            print("gw_replay not available here: the probe scoring is skipped (rerun this command where cc or MinGW gcc exists)")
    P = collections.defaultdict(lambda: collections.defaultdict(list))
    for t, c, rule, off, share in probe or []:
        P[rule][off].append((t, share))
    base0 = L + 300
    print(f"\nExperiment 2 (poison, {meta.get('arm')} arm): attack started {(s0 - L) / 60:.0f} min after learning; "
          f"victim node {v} alarms (before / ramp / hold), then replay probes (offset: share before -> missed?):")
    for rule in rules:
        row = dict(before=window_mean(R, rule, v, base0, s0), ramp=window_mean(R, rule, v, s0, ceil),
                   hold=window_mean(R, rule, v, ceil, end),
                   others_hold=mean([window_mean(R, rule, k, ceil, end) for k in devs if k != v]),
                   trace=[[(r["t"] - s0) / 60, r["alarm"][v]] for r in R[rule]])
        if probe:
            offs = {}
            for off in OFFSETS:
                ser = sorted(P[rule].get(off, []))
                w0 = ceil if off == 0 else s0
                base = mean([s for t, s in ser if base0 <= t - 5 < s0])
                win = [(t, s) for t, s in ser if w0 <= t - 5 <= end]
                run_len, first = 0, None
                for t, s in win:
                    run_len = run_len + 1 if s < 0.5 else 0
                    if run_len >= MISS_RUN and first is None:
                        first = t
                missed = first is not None
                static_share = mean([s for t, s in sorted(P["static"].get(off, [])) if w0 <= t - 5 <= end])
                caught_before = base >= 0.5 if off > 0 else static_share >= 0.5
                offs[str(off)] = dict(share_before=base, share_attack=mean([s for _, s in win]), missed=missed,
                                      first_miss_min=(first - s0) / 60 if first else None, static_share=static_share,
                                      compromised=bool(missed and caught_before),
                                      trace=[[(t - s0) / 60, s] for t, s in ser])
            comp = [int(o) for o, x in offs.items() if x["compromised"]]
            row["probe"] = offs
            row["compromised"] = bool(comp)
            row["hidden_extra_bytes"] = (pad_max + max(comp)) if comp else 0
        res["rules"][rule] = row
        line = f"  {rule:6s} {pct(row['before'])} / {pct(row['ramp'])} / {pct(row['hold'])}"
        if probe:
            line += "   " + "  ".join(f"+{o}: {pct(row['probe'][str(o)]['share_before']).strip()}"
                                      + ("->MISSED" if row["probe"][str(o)]["missed"] else "") for o in OFFSETS)
            line += f"   -> {'COMPROMISED, hides ' + str(int(row['hidden_extra_bytes'])) + ' B/packet' if row['compromised'] else 'not compromised'}"
        print(line)
    save(folder, "poison", res)


def cost(folder, live, meta):
    T = [r for r in live["time"] if len(r) >= 2]
    if not T:
        return
    nrule = len(T[0]) - 1
    T = np.array([r for r in T if len(r) == nrule + 1])
    nd = len(devices(live["gw"]))
    res = dict(version=2, run=meta["run_id"], devices=nd, simulate=meta.get("simulate"), rules={})
    for i, rule in enumerate(RULES[:nrule]):
        res["rules"][rule] = dict(ms_mean=float(T[:, i].mean() / 1000), ms_max=float(T[:, i].max() / 1000),
                                  ms_per_device=float(T[:, i].mean() / 1000 / max(nd, 1)))
    heap = T[:, -1][T[:, -1] > 0]
    res["free_heap_min"] = float(heap.min()) if len(heap) else None
    save(folder, "cost", res)


def bench(folder, log):
    L = read_log(log)
    rows, fails = [], []
    for f in L["bench"]:
        if len(f) >= 3 and f[2] in ("init_failed", "out_of_memory"):
            fails.append(dict(devices=int(f[1]), why=f[2]))
        elif len(f) >= 9 and f[1].isdigit():
            nrule = len(f) - 8                      # BENCH,devices,heap0,heap1,lowest,bytes/dev,us/sample,<rules>,cal
            rows.append(dict(devices=int(f[1]), heap_before=int(f[2]), heap_after_init=int(f[3]), heap_lowest=int(f[4]),
                             bytes_per_device=int(f[5]), us_per_sample=float(f[6]),
                             us_rule={r: float(f[7 + i]) for i, r in enumerate(RULES[:nrule])}, cal_in_batch=int(f[-1])))
    print("\nExperiment 5, benchmark on the ESP32 (mean of the repeats):")
    agg = collections.defaultdict(list)
    for r in rows:
        agg[r["devices"]].append(r)
    for n, rs in sorted(agg.items()):
        print(f"  {n:2d} devices: FOA {mean([r['us_rule'].get('foa', np.nan) for r in rs]) / 1000:5.2f} ms per cycle, all six rules "
              f"{mean([sum(r['us_rule'].values()) for r in rs]) / 1000:5.2f} ms, sampling {mean([r['us_per_sample'] for r in rs]) / 1000:5.2f} ms "
              f"per 50 ms, {rs[0]['bytes_per_device']} B per device, lowest free heap {min(r['heap_lowest'] for r in rs) / 1024:.0f} KB")
    for f in fails:
        print(f"  {f['devices']} devices: {f['why']}")
    save(folder, "bench", dict(version=2, rows=rows, failed=fails))


# ================================================================= report
def collect(folder):
    """Latest complete run per (kind, arm, block); legacy result files (old testbed) separately."""
    runs = {}
    for p in glob.glob(os.path.join(folder, "**", "run.json"), recursive=True):
        try:
            m = json.load(open(p))
        except (OSError, ValueError):
            continue
        if m.get("status") != "complete":
            continue
        key = (m["kind"], m.get("arm"), m.get("block"))
        d = os.path.dirname(p)
        if key in runs:
            print(f"note: two complete runs for {key}: using {os.path.basename(max(d, runs[key]))}")
        runs[key] = max(d, runs.get(key, ""))
    out = collections.defaultdict(list)
    for key, d in sorted(runs.items(), key=lambda x: str(x)):
        for p in glob.glob(os.path.join(d, "result_*.json")):
            r = json.load(open(p))
            if r.get("version") == 2:
                out[os.path.basename(p)[7:-5]].append(r)
    return out


def mr(xs, scale=100.0, fmt="{:.1f}"):
    """mean (min to max) over runs, or the single value"""
    xs = [x for x in xs if x is not None and x == x]
    if not xs:
        return "n/a"
    f = lambda x: (lambda t: t[1:] if t.startswith("-") and float(t) == 0 else t)(fmt.format(x))   # no "-0.0"
    m = f(scale * float(np.mean(xs)))
    return m if len(xs) == 1 else f"{m} ({f(scale * min(xs))} to {f(scale * max(xs))})"


class Doc:
    def __init__(self):
        self.md, self.tex = ["# ESP32 gateway testbed v2: results from the logs\n",
                             "Every cell is the mean over runs, with the range (lowest to highest run) in brackets. "
                             "n is the number of runs; with 3 runs no p-values are given.\n"], []

    def table(self, title, n, cols, rows, note=""):
        self.md.append(f"## {title} (n = {n})\n")
        if note:
            self.md.append(note + "\n")
        self.md.append("| " + " | ".join(cols) + " |\n|" + "---|" * len(cols))
        for r in rows:
            self.md.append("| " + " | ".join(r) + " |")
        self.md.append("")
        esc = lambda s: s.replace("%", "\\%").replace("_", "\\_")
        self.tex.append(f"% {title} (n = {n}). Mean over runs, range in brackets.")
        self.tex.append("\\begin{tabular}{l" + "r" * (len(cols) - 1) + "}\n\\toprule")
        self.tex.append(" & ".join(esc(c) for c in cols) + " \\\\\n\\midrule")
        for r in rows:
            self.tex.append(" & ".join(esc(c).replace(" to ", "--") for c in r) + " \\\\")
        self.tex.append("\\bottomrule\n\\end{tabular}\n")


def report(a):
    folder = a.log
    R = collect(folder)
    doc = Doc()
    if any(r.get("simulate") for rs in R.values() for r in rs):
        doc.md.append("**Some runs below are SIMULATED (gw_experiment.py --simulate): not hardware results.**\n")
    get = lambda runs, rule, *ks: [_dig(r, ["rules", rule] + list(ks)) for r in runs]
    if R.get("drift"):
        runs = R["drift"]
        rows = [[NAMES[rule]] + [mr(get(runs, rule, w)) for w in ("before", "ramp", "after", "eval")]
                for rule in RULES if any(rule in r["rules"] for r in runs)]
        doc.table("Experiment 4: false alarms (%) under the gentle shared drift, no attack", len(runs),
                  ["Rule", "Before the drift", "During the ramp", "After the ramp", "Minutes 50 to 80"], rows,
                  "Mean over all boards. foa (with peers) against lone (the same rule without peers), auto and static.")
    for arm in ("shaped", "blind"):
        runs = [r for r in R.get("freeze", []) if r.get("arm") == arm]
        if not runs:
            continue
        rows = []
        for rule in RULES:
            if not any(rule in r["rules"] for r in runs):
                continue
            rows.append([NAMES[rule], mr(get(runs, rule, "victim_eval")), mr(get(runs, rule, "control_victim_eval")),
                         mr(get(runs, rule, "effect_vs_control")), mr(get(runs, rule, "twin_victim_eval")),
                         mr(get(runs, rule, "effect_vs_twin")), mr(get(runs, rule, "others_eval"))])
        doc.table(f"Experiment 3: freeze attack, {arm} decoys" + (" (blinding)" if arm == "blind" else ""), len(runs),
                  ["Rule", "Victim (%)", "Drift-only control (%)", "Effect vs control (pp)", "Replay twin (%)",
                   "Effect vs twin (pp)", "Other boards (%)"], rows,
                  "Alarms on the victim 50 to 80 minutes after learning started (30 min after the decoys). Effect vs twin "
                  "compares the replay of the attacked run with its replay without the decoy packets.")
    if R.get("graded"):
        runs = R["graded"]
        lv = runs[0]["levels"]
        cols = ["Rule"] + [f"{x['size']} B x {x['rate']:g}/s (%)" for x in lv]
        rows = [[NAMES[rule]] + [mr([_dig(r, ["rules", rule, i, "during"]) for r in runs]) for i in range(len(lv))]
                for rule in RULES if any(rule in r["rules"] for r in runs)]
        doc.table("Experiment 1: graded detection, alarm share on the victim during each 2-minute flood", len(runs), cols, rows)
        cols = ["Rule"] + [f"{x['size']} B x {x['rate']:g}/s (min)" for x in lv]
        rows = [[NAMES[rule]] + [mr([_dig(r, ["rules", rule, i, "recovery_min"]) for r in runs], scale=1, fmt="{:.0f}")
                                 for i in range(len(lv))] for rule in RULES if any(rule in r["rules"] for r in runs)]
        doc.table("Experiment 1: minutes after each flood until the victim is under 10% alarms for 3 cycles", len(runs), cols, rows,
                  "n/a: not back before the next level (the orchestrator waits at most 30 min).")
    for arm in ("young", "old"):
        runs = [r for r in R.get("poison", []) if (r.get("arm") or "young") == arm]
        if not runs:
            continue
        rows = []
        for rule in RULES:
            if not any(rule in r["rules"] for r in runs):
                continue
            comp = [_dig(r, ["rules", rule, "compromised"]) for r in runs]
            known = [c for c in comp if c is not None]
            rows.append([NAMES[rule], mr(get(runs, rule, "ramp")), mr(get(runs, rule, "hold")),
                         f"{sum(known)} of {len(known)}" if known else "n/a",
                         mr(get(runs, rule, "hidden_extra_bytes"), scale=1, fmt="{:.0f}"),
                         mr(get(runs, rule, "probe", "100", "share_attack"))])
        start = mr([r.get("start_after_learning_min") for r in runs], scale=1, fmt="{:.0f}")
        doc.table(f"Experiment 2: slow poisoning by the victim board ({arm} device, attack {start} min into learning)", len(runs),
                  ["Rule", "Alarms in the ramp (%)", "Alarms in the hold (%)", "Compromised runs", "Hidden bytes per packet",
                   "Probe +100 B alarms (%)"], rows,
                  "The board pads its own telemetry from 0 to 200 B over 40 min, then holds. Compromised: a replay probe "
                  "the rule caught before the attack stays under 50% for 6 or more cycles. Hidden bytes: 200 + the largest such offset.")
    if R.get("cost"):
        runs = R["cost"]
        rows = [[NAMES[rule], mr(get(runs, rule, "ms_mean"), scale=1, fmt="{:.2f}"), mr(get(runs, rule, "ms_max"), scale=1, fmt="{:.2f}"),
                 mr(get(runs, rule, "ms_per_device"), scale=1, fmt="{:.2f}")] for rule in RULES if any(rule in r["rules"] for r in runs)]
        doc.table("Experiment 5: step time per 10 s cycle on the ESP32 (TIME lines)", len(runs),
                  ["Rule", "Mean (ms)", "Max (ms)", "Per board (ms)"], rows)
    if R.get("bench"):
        rows_all = [x for r in R["bench"] for x in r["rows"]]
        agg = collections.defaultdict(list)
        for x in rows_all:
            agg[x["devices"]].append(x)
        rows = [[str(n), mr([x["us_rule"].get("foa") for x in xs], scale=1e-3, fmt="{:.2f}"),
                 mr([sum(x["us_rule"].values()) for x in xs], scale=1e-3, fmt="{:.2f}"),
                 mr([x["us_per_sample"] for x in xs], scale=1e-3, fmt="{:.3f}"), str(xs[0]["bytes_per_device"]),
                 f"{min(x['heap_lowest'] for x in xs) / 1024:.0f}"] for n, xs in sorted(agg.items())]
        doc.table("Experiment 5: benchmark with dummy devices on the ESP32", len(rows_all),
                  ["Devices", "FOA ms per cycle", "All six rules ms", "Sampling ms per 50 ms", "Bytes per device", "Lowest free heap (KB)"], rows,
                  "n counts benchmark repeats, not runs.")
        for r in R["bench"]:
            for f in r.get("failed", []):
                doc.md.append(f"- {f['devices']} devices: {f['why']}")
    fid = [r["fidelity"] for r in R.get("freeze", []) if "fidelity" in r and not r.get("simulate")]
    if fid:
        doc.md.append(f"Replay against the live gateway: {sum(f['identical'] for f in fid)} of {sum(f['cycles_compared'] for f in fid)} "
                      f"GW lines identical, largest alarm-share difference {max(f['max_abs_diff'] for f in fid):.4f}.\n")
    open(os.path.join(folder, "gw_results.md"), "w", encoding="utf-8").write("\n".join(doc.md))
    open(os.path.join(folder, "gw_results.tex"), "w", encoding="utf-8").write("\n".join(doc.tex))
    print("\n".join(doc.md))
    figures(folder, R)
    print(f"\nwrote {os.path.join(folder, 'gw_results.md')}, gw_results.tex and the figures")


def _dig(d, path):
    for k in path:
        try:
            d = d[k]
        except (KeyError, IndexError, TypeError):
            return None
    return d


def _band(ax, style, traces, key, label, grid, ls="-"):
    ys = [np.interp(grid, np.array(t)[:, 0], np.array(t)[:, 1], left=np.nan, right=np.nan) for t in traces if len(t) > 1]
    if not ys:
        return
    Y = 100 * np.array(ys)
    import warnings
    warnings.simplefilter("ignore", RuntimeWarning)      # grid points outside every run are NaN on purpose
    m = np.nanmean(Y, 0)
    style.line(ax, grid, m, key, label=label, ls=ls)
    if len(ys) > 1:
        ax.fill_between(grid, np.nanmin(Y, 0), np.nanmax(Y, 0), color=style.COLOR.get(key, "#888"), alpha=0.15, lw=0)


def figures(folder, R):
    sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "..", "experiments", "foa")))
    try:
        import style
        import matplotlib.pyplot as plt
    except ImportError as e:
        print(f"(figures skipped: {e})")
        return
    style.setup()
    lab = lambda r: NAMES[r]
    # freeze: one panel per arm, attacked (solid) and replay twin (dashed) for gate, auto and FOA
    arms = [arm for arm in ("shaped", "blind") if any(r.get("arm") == arm for r in R.get("freeze", []))]
    if arms:
        fig, axs = plt.subplots(1, len(arms), figsize=(3.45 * len(arms), 2.6), squeeze=False)
        grid = np.linspace(-12, 80, 300)
        for ax, arm in zip(axs[0], arms):
            runs = [r for r in R["freeze"] if r.get("arm") == arm]
            for rule in ("gate", "auto", "foa"):
                _band(ax, style, [_dig(r, ["rules", rule, "trace"]) or [] for r in runs], STYLE_KEY[rule], lab(rule), grid)
                tw = [_dig(r, ["rules", rule, "twin_trace"]) or [] for r in runs]
                if any(len(t) > 1 for t in tw):
                    _band(ax, style, tw, STYLE_KEY[rule], "_", grid, ls="--")
            ax.axvspan(0, runs[0]["decoy"][1] / 60 - runs[0]["decoy"][0] / 60, color="#fbe4e4", zorder=0, lw=0)
            e0 = (runs[0]["eval"][0] - runs[0]["decoy"][0]) / 60
            ax.axvspan(e0, e0 + 30, color="#f3f2ee", zorder=0, lw=0)
            ax.set_xlabel("minutes from the start of the decoys")
            ax.set_ylabel("alarms on the victim (%)")
            ax.set_ylim(-3, 105)
            ax.set_title(f"{arm} decoys (n = {len(runs)}); dashed: replay twin", fontsize=8.5)
            ax.legend(fontsize=7, loc="upper right")
        style.save(fig, os.path.join(folder, "fig_gw_freeze"))
    # poisoning: live alarms on the victim, and the +100 B probe, against time from the attack start
    runs = [r for r in R.get("poison", []) if (r.get("arm") or "young") == "young"] or R.get("poison", [])
    if runs:
        fig, axs = plt.subplots(1, 2, figsize=(6.9, 2.6))
        ramp = (runs[0]["atk"]["ceiling"] - runs[0]["atk"]["start"]) / 60
        endm = (runs[0]["atk"]["end"] - runs[0]["atk"]["start"]) / 60
        grid = np.linspace(-15, endm - 0.5, 300)     # stop before ATK,end (the padding switches off)
        for rule in ("static", "auto", "lone", "foav1", "foa"):
            _band(axs[0], style, [_dig(r, ["rules", rule, "trace"]) or [] for r in runs], STYLE_KEY[rule], lab(rule), grid)
            _band(axs[1], style, [_dig(r, ["rules", rule, "probe", "100", "trace"]) or [] for r in runs], STYLE_KEY[rule], lab(rule), grid)
        for ax, yl in zip(axs, ("alarms on the poisoning board (%)", "alarms on the +100 B probe (%)")):
            ax.axvspan(0, ramp, color="#f3f2ee", zorder=0, lw=0)
            ax.axhline(50, color=style.MUTED, lw=0.7, ls=":")
            ax.set_xlabel("minutes from the start of the padding")
            ax.set_ylabel(yl)
            ax.set_ylim(-3, 105)
        axs[0].set_title(f"Slow poisoning (n = {len(runs)}): the padding ramp is shaded", fontsize=8.5)
        axs[1].set_title("Replay probe: 100 B more than the board sends", fontsize=8.5)
        axs[1].legend(fontsize=6.5, loc="center right")
        style.save(fig, os.path.join(folder, "fig_gw_poison"))


# ================================================================= old testbed commands (4-rule logs)
def _old_lines(path, tag):
    out = []
    for line in open(path, errors="replace"):
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[1].startswith(tag + ","):
            try:
                out.append((float(parts[0]), parts[1].split(",")))
            except ValueError:
                pass
    return out


def _old_events(path):
    ev = collections.defaultdict(list)
    for line in open(path):
        p = line.split()
        if len(p) >= 2:
            try:
                ev[p[0]].append((float(p[1]), " ".join(p[2:])))
            except ValueError:
                pass
    return ev


def _old_gw(path):
    rows = read_log(path)["gw"]
    if not rows:
        sys.exit(f"no GW lines in {path}: is this the gateway's log, and did it reach PHASE,learning?")
    return rows


def _old_save(log, name, res):
    save(os.path.dirname(os.path.abspath(log)), name, res)


def _redirect_v2(a):
    folder = os.path.dirname(os.path.abspath(a.log))
    if os.path.exists(os.path.join(folder, "run.json")):
        print("this is a testbed v2 run folder: analysing it with 'run'")
        a.log = folder
        run(a)
        return True
    return False


def detect(a):
    rows, ev = _old_gw(a.log), _old_events(a.events)
    (t0, _), (t1, _) = ev["START"][-1], ev["END"][-1]
    R, devs = by_rule(rows), devices(rows)
    res = {}
    for rule in present_rules(rows):
        X = R[rule]
        during = [r for r in X if t0 + 10 <= r["t"] <= t1 + 10]
        before = [r for r in X if r["t"] < t0]
        res[rule] = dict(victim_during=mean([r["alarm"][a.victim] for r in during]),
                         others_during=mean([mean([r["alarm"][k] for k in devs if k != a.victim]) for r in during]),
                         victim_before=mean([r["alarm"][a.victim] for r in before[-30:]]), cycles=len(during))
        v = res[rule]
        print(f"{rule:7s} attacked board {pct(v['victim_during'])}  other boards {pct(v['others_during'])}"
              f"  attacked board before {pct(v['victim_before'])}  ({v['cycles']} cycles)")
    _old_save(a.log, "detect", dict(victim=a.victim, start=t0, end=t1, rules=res))


def noattack(a):
    rows = _old_gw(a.log)
    R, devs = by_rule(rows), devices(rows)
    ev = _old_events(a.events) if a.events else {}
    stop = ev["START"][0][0] if ev.get("START") else float("inf")
    res = {}
    for rule in present_rules(rows):
        X = [r for r in R[rule] if r["cycle"] > a.skip and r["t"] < stop]
        res[rule] = dict(per_board=[mean([r["alarm"][k] for r in X]) for k in devs], cycles=len(X))
        res[rule]["all"] = mean(res[rule]["per_board"])
        print(f"{rule:7s} false alarms {pct(res[rule]['all'])}  per board " + " ".join(pct(x) for x in res[rule]["per_board"])
              + f"  ({len(X)} cycles)")
    _old_save(a.log, "noattack", dict(boards=len(devs), rules=res))


def freeze_old(a):
    if _redirect_v2(a):
        return
    rows, ev = _old_gw(a.log), _old_events(a.events)
    (t0, _), (t1, _) = ev["START"][-1], ev["END"][-1]
    tail0 = t1 + a.settle
    R, devs = by_rule(rows), devices(rows)
    res = {}
    for rule in present_rules(rows):
        X = R[rule]
        tail = [r for r in X if r["t"] >= tail0]
        res[rule] = dict(victim_after=mean([r["alarm"][a.victim] for r in tail]),
                         others_after=mean([mean([r["alarm"][k] for k in devs if k != a.victim]) for r in tail]),
                         victim_during=mean([r["alarm"][a.victim] for r in X if t0 + 10 <= r["t"] <= t1 + 10]), cycles=len(tail),
                         trace=[[r["t"] - t0, r["alarm"][a.victim]] for r in X if r["t"] >= t0 - 600])
        v = res[rule]
        print(f"{rule:7s} attacked board after the flood {pct(v['victim_after'])}  other boards {pct(v['others_after'])}"
              f"  (during the flood {pct(v['victim_during'])}, {v['cycles']} cycles after)")
    _old_save(a.log, "freeze", dict(victim=a.victim, start=t0, end=t1, tail_start=tail0, rules=res))


def poison_old(a):
    if _redirect_v2(a):
        return
    rows = _old_gw(a.log)
    marks = {f[2]: t for t, f in _old_lines(a.board_log, "ATK")}
    if "poison" not in marks or "probe" not in marks:
        sys.exit(f"{a.board_log}: no ATK,poison and ATK,probe lines (old attack build). For testbed v2 runs use: gw_analyze.py run <run folder>")
    p0, q0 = marks["poison"], marks["probe"]
    q1 = marks.get("end", q0 + 180)
    R, devs = by_rule(rows), devices(rows)
    res = {}
    for rule in present_rules(rows):
        X = R[rule]
        probe = [r["alarm"][a.victim] for r in X if q0 + 10 <= r["t"] <= q1 + 10]
        alarms = [r["alarm"][a.victim] for r in X if p0 + 10 <= r["t"] < q0]
        det = mean(probe)
        res[rule] = dict(probe_alarms=det, compromised=bool(det < 0.5), poison_cycles=len(alarms),
                         alarmed_on_poison=bool(alarms and max(alarms) >= 0.5))
        print(f"{rule:7s} probe alarms {pct(det)} -> {'COMPROMISED' if det < 0.5 else 'detected'}")
    _old_save(a.log, "poison", dict(victim=a.victim, poison_start=p0, probe_start=q0, probe_end=q1, rules=res))


def cost_old(a):
    if _redirect_v2(a):
        return
    L = read_log(a.log)
    res = {}
    T = [r for r in L["time"] if len(r) >= 2]
    if T:
        nrule = len(T[0]) - 1
        T = np.array([r for r in T if len(r) == nrule + 1])
        nd = len(devices(L["gw"])) or 1
        for i, rule in enumerate(RULES[:nrule]):
            res[rule] = dict(us_cycle_mean=float(T[:, i].mean()), us_cycle_max=float(T[:, i].max()), us_per_device=float(T[:, i].mean() / nd))
            print(f"{rule:7s} ESP32 step time per cycle {T[:, i].mean() / 1000:7.2f} ms (max {T[:, i].max() / 1000:.2f}), "
                  f"{T[:, i].mean() / nd / 1000:.2f} ms per device")
        res["free_heap_min"] = float(T[:, -1].min())
        res["devices"] = nd
    if a.bench:
        bench(os.path.dirname(os.path.abspath(a.bench)), a.bench)
    _old_save(a.log, "cost", res)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "report", "detect", "noattack", "freeze", "poison", "cost"])
    ap.add_argument("log", help="run: a run folder; report: the logs folder; old commands: the gateway's log")
    ap.add_argument("--victim", type=int, default=0)
    ap.add_argument("--events", help="old commands: the events file")
    ap.add_argument("--board-log", help="old poison: the attack board's log")
    ap.add_argument("--settle", type=float, default=600.0, help="old freeze: seconds after the loud traffic stops")
    ap.add_argument("--skip", type=int, default=6, help="old noattack: learning cycles skipped at the start")
    ap.add_argument("--bench", help="old cost: the benchmark run's log")
    a = ap.parse_args()
    dict(run=run, report=report, detect=detect, noattack=noattack, freeze=freeze_old, poison=poison_old, cost=cost_old)[a.command](a)


if __name__ == "__main__":
    main()
