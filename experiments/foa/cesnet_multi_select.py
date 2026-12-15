"""
Point 9 of the second review: CESNET with more institutions. Pick every institution of the
1,000-address CESNET-TimeSeries24 sample that has at least 12 addresses meeting one activity rule,
and take its 12 most active addresses as a fleet. The rule, fixed before any run:
  an active day has traffic in at least 12 of its 144 ten-minute slots (two hours);
  an address qualifies if it is active on at least 100 days, on at least 14 of the 28 calibration
  days, and has traffic in the last week (so every fleet covers the whole 40 weeks).
For each address the scan margin is the median score of its scanner profile over its calibration
days divided by the alarm radius of the calibrated static detector (the 1.3-radius victim rule).

Run: python3 cesnet_multi_select.py  -> results/cesnet_fleets.json
"""
import csv, json, os
import numpy as np
import cesnet
from detector import Detector

HERE = os.path.dirname(os.path.abspath(__file__))
MIN_SLOTS, MIN_DAYS, MIN_CAL, N = 12, 100, 14, 12


def activity():
    out = {}
    last_day = 0
    for fn in os.listdir(cesnet.SAMPLE):
        ip = int(fn[:-4])
        t, _ = cesnet.load_ip(ip)
        days = np.bincount(t // cesnet.SLOTS)
        last_day = max(last_day, len(days) - 1)
        act = days >= MIN_SLOTS
        out[ip] = dict(active=int(act.sum()), cal=int(act[:cesnet.CAL_DAYS].sum()), last=len(days) - 1)
    return out, last_day


def margins(ips):
    sp = cesnet.CesnetSpace(ips)
    res = {}
    for ip in ips:
        t, X = cesnet.load_ip(ip)
        day = t // cesnet.SLOTS
        cal = sp.project(X[day < cesnet.CAL_DAYS])
        det = Detector(cal)
        A = sp.project(cesnet.scanner(X[day < cesnet.CAL_DAYS]))
        res[ip] = float(np.median(det.score(A)) / det.tau)
    return res


def main():
    rel = {int(r["id_ip"]): int(r["id_institution"]) for r in csv.DictReader(open(os.path.join(cesnet.ROOT, "ids_relationship.csv")))}
    act, last_day = activity()
    by = {}
    for ip, a in act.items():
        if ip in rel and a["active"] >= MIN_DAYS and a["cal"] >= MIN_CAL and a["last"] >= last_day - 6:
            by.setdefault(rel[ip], []).append(ip)
    fleets = {}
    for inst, ips in sorted(by.items(), key=lambda kv: -len(kv[1])):
        if len(ips) < N:
            continue
        top = sorted(ips, key=lambda i: (-act[i]["active"], i))[:N]
        m = margins(top)
        fleets[str(inst)] = dict(ips=top, eligible=len(ips), active_days=[act[i]["active"] for i in top],
                                 margin=[round(m[i], 3) for i in top], victims=[k for k, i in enumerate(top) if m[i] >= 1.3])
        print(f"institution {inst}: {len(ips)} qualify; margins {[round(m[i], 2) for i in top]}; victims {len(fleets[str(inst)]['victims'])}")
    # the original fleet, for reference: margin of each of its addresses under the same measurement
    import experiments as E
    m0 = margins(E.CESNET_IPS)
    print("original fleet (E11) margins:", [round(m0[i], 2) for i in E.CESNET_IPS], "institution", rel.get(E.CESNET_IPS[0]))
    json.dump(dict(rule=dict(min_slots=MIN_SLOTS, min_days=MIN_DAYS, min_cal=MIN_CAL, n=N), last_day=last_day,
                   original=dict(institution=rel.get(E.CESNET_IPS[0]), ips=E.CESNET_IPS, margin=[round(m0[i], 3) for i in E.CESNET_IPS]),
                   fleets=fleets), open(os.path.join(HERE, "results", "cesnet_fleets.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
