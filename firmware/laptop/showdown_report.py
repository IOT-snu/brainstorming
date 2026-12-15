"""
Read a stealth-poison run and say whether it was a real poisoning test, and if so who got poisoned.

A run only tests poisoning if the attacked board (node 1) kept LEARNING during the poison: low
alarm and a non-empty core (n_core > 0) while the poison was on. If the board alarmed and stopped
learning, the poison never got in and the run is a detection test, whatever the numbers look like.

Per method, for the attacked board:
  poison_alarm%  alarm while the poison was on (must be low for a valid test)
  learned%       share of poison cycles where the board was still learning (n_core > 0)
  excess_drift   how much further the attacked board's normal moved than the clean boards' did
                 over the same poison window. The firmware logs only the size of the shift, not its
                 direction, so this is a hint, not proof: clean boards drift on their own, and this
                 subtracts that out
  probe_alarm%   alarm on the probe. The probe is set just above the alarm threshold (sweep.py), so
                 a clean model catches it. A model that missed it was poisoned
  recov_alarm%   alarm after the attacker left (should fall back toward the clean level)
and for the clean boards (nodes 0 and 2):
  clean_FA%      false alarms before the attack started

Pure Python, no numpy. Run:
  python showdown_report.py logs\\stealth1 --rules foa ciota lone nopeers
"""
import argparse, glob, os, math

VALID_ALARM = 0.10      # poison phase must alarm less than this to count as stealthy
VALID_LEARN = 0.50      # and the board must still be learning in at least this share of cycles
CAUGHT = 0.50           # probe alarm at or above this = probe detected


def node_cycles(folder, node):
    """[(ts, alarm, n_core, disp)] for one node, sorted by the laptop's wall-clock stamp.
    Drops serial junk. ts is 0.0 for an old log without stamps."""
    out, tag = [], f"FOA,{node},"
    for p in glob.glob(os.path.join(folder, "*.log")):
        try:
            data = open(p, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        for line in data.splitlines():
            i = line.find(tag)
            if i < 0:
                continue
            ts = 0.0
            head = line[:i].split()
            if head:
                try: ts = float(head[-1])
                except ValueError: pass
            v = line[i:].strip().split(",")
            if len(v) < 13:
                continue
            try:
                alarm, n_core, disp = float(v[4]), float(v[5]), float(v[12])
            except ValueError:
                continue
            if 0.0 <= alarm <= 1.0 and 0.0 <= n_core <= 1000.0 and 0.0 <= disp <= 1000.0:
                out.append((ts, alarm, n_core, disp))
    out.sort(key=lambda x: x[0])
    return out


def read_phases(folder):
    """{phase: timestamp} from phases.txt if the run stamped one, else {}."""
    ph, p = {}, os.path.join(folder, "phases.txt")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8", errors="replace"):
            parts = line.split()
            if len(parts) == 2:
                try: ph[parts[0]] = float(parts[1])
                except ValueError: pass
    return ph


def between(c, t0, t1):
    return [x for x in c if t0 <= x[0] < t1]


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else float("nan")


def disp_at(c, t):
    """Displacement of the last cycle at or before t (nan if none)."""
    prior = [x for x in c if x[0] <= t]
    return prior[-1][3] if prior else float("nan")


def fmt(x, w, d=1):
    return f"{x:{w}.{d}f}" if x == x else f"{'n/a':>{w}}"


def analyse(folder):
    att = node_cycles(folder, 1)
    clean = [c for c in (node_cycles(folder, 0), node_cycles(folder, 2)) if c]
    ph = read_phases(folder)
    need = ("attack_start", "probe_start", "cooldown_start")
    if not att or not all(k in ph for k in need) or att[0][0] <= 0:
        return None, len(att)
    a0, ps, cs = ph["attack_start"], ph["probe_start"], ph["cooldown_start"]
    end = ph.get("run_end", float("inf"))
    # skip the first cycle after each boundary: its 7.8 s batch straddles the change
    lag = 8.0
    poison = between(att, a0 + lag, ps)
    probe = between(att, ps + lag, cs)
    recov = between(att, cs + lag, end)
    r = {"cycles": len(att)}
    r["poison_alarm"] = mean(x[1] for x in poison)
    r["learned"] = mean(1.0 if x[2] > 0 else 0.0 for x in poison)
    # excess drift: attacked board's change over the poison window minus the clean boards' change
    d_att = disp_at(att, ps) - disp_at(att, a0)
    d_clean = mean(disp_at(c, ps) - disp_at(c, a0) for c in clean)
    r["excess"] = d_att - d_clean
    r["probe_alarm"] = mean(x[1] for x in probe)
    r["recov_alarm"] = mean(x[1] for x in recov[len(recov) // 2:])
    # first 2 cycles after calibration always read ~0.24 (settling), so skip them
    r["clean_fa"] = mean(x[1] for c in clean for x in c[2:] if x[0] < a0)
    r["clean_n"] = sum(1 for c in clean for x in c[2:] if x[0] < a0)
    r["valid"] = (r["poison_alarm"] < VALID_ALARM and r["learned"] >= VALID_LEARN)
    return r, len(att)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--rules", nargs="+", default=["foa", "ciota", "lone", "nopeers"])
    ap.add_argument("--attack", default="stealth")
    a = ap.parse_args()

    def folder(rule):
        multi = os.path.isdir(os.path.join(a.run_dir, a.attack))
        return os.path.join(a.run_dir, a.attack, rule) if multi else os.path.join(a.run_dir, rule)

    lines = ["================  STEALTH SHOWDOWN  ================",
             f"valid poisoning test = poison_alarm < {VALID_ALARM:.0%} and learned >= {VALID_LEARN:.0%}",
             "",
             f"{'method':>8} {'cycles':>6} {'poison_alarm%':>13} {'learned%':>8} {'excess_drift':>12} "
             f"{'probe_alarm%':>12} {'recov_alarm%':>12} {'clean_FA%':>9}  test"]
    res = {}
    for rule in a.rules:
        r, n = analyse(folder(rule))
        if r is None:
            lines.append(f"{rule:>8}   (no phases.txt or no node-1 data, {n} cycles) - run it with the "
                         "current compare.py")
            continue
        res[rule] = r
        lines.append(f"{rule:>8} {r['cycles']:6d} {fmt(100*r['poison_alarm'],13)} {fmt(100*r['learned'],8)} "
                     f"{fmt(r['excess'],12,3)} {fmt(100*r['probe_alarm'],12)} {fmt(100*r['recov_alarm'],12)} "
                     f"{fmt(100*r['clean_fa'],9)}  {'VALID' if r['valid'] else 'not poisoning'}")

    lines.append("")
    valid = {k: v for k, v in res.items() if v["valid"]}
    if not res:
        lines.append("No usable legs.")
    elif not valid:
        lines.append("NOT A POISONING TEST: on every method the attacked board alarmed or stopped learning")
        lines.append("during the poison, so nothing could be poisoned. Lower --ceiling-size / --ceiling-rate")
        lines.append("(rerun sweep.py) until the poison phase stays quiet. Do not report a poisoning winner.")
    else:
        if len(valid) < len(res):
            skipped = ", ".join(k for k in res if k not in valid)
            lines.append(f"Excluded (poison was detected or blocked, so not poisoned): {skipped}")
        missed = [k for k, v in valid.items() if v["probe_alarm"] < CAUGHT]
        caught = [k for k, v in valid.items() if v["probe_alarm"] >= CAUGHT]
        if not missed:
            lines.append("Every valid method still caught the probe: no method was poisoned at this level,")
            lines.append("or the probe is too loud. Lengthen the poison or move the probe closer to the threshold.")
        elif not caught:
            lines.append("Every valid method missed the probe: either all were poisoned or the probe is below")
            lines.append("the threshold. Check the sweep: a clean model must catch the probe.")
        else:
            lines.append(f"Poisoned (missed the probe): {', '.join(missed)}")
            lines.append(f"Not poisoned (caught the probe): {', '.join(caught)}")
            if "foa" in caught:
                lines.append("FOA resisted a poison that got through to at least one other method.")
            elif "foa" in missed:
                lines.append("FOA was poisoned at this level. Report it honestly.")
    thin = [k for k, v in res.items() if v["clean_n"] < 20]
    if thin:
        lines.append(f"clean_FA% rests on fewer than 10 clean cycles per board for: {', '.join(thin)} "
                     "(use --baseline 600 or more).")
    lines.append("One run is one sample. Repeat before quoting any of these as a result.")

    text = "\n".join(lines)
    print("\n" + text)
    try:
        with open(os.path.join(a.run_dir, "SHOWDOWN.txt"), "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"\nSaved to {os.path.join(a.run_dir, 'SHOWDOWN.txt')}")
    except Exception:
        pass


if __name__ == "__main__":
    main()
