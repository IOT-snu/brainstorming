"""
A real gateway fleet: the UNSW IoT attack data (Hamza et al., ACM SOSR 2019; MIT-0 licence).

Ten consumer IoT devices sat behind one gateway, which logged, every minute, packet and byte counters
of each device's flows. They form two fleets measured at the same time:
  A  28 May to 17 July 2018: Belkin WeMo motion sensor and power switch, Samsung camera, TP-Link plug,
     Netatmo camera
  B  24 September to 26 October 2018: Philips Hue bulb, Amazon Echo, Google Chromecast, iHome plug,
     LIFX bulb
The traffic, its drift over weeks and the attacks are all real. The authors ran 234 labelled attacks
against the devices (ARP spoofing, TCP SYN floods, Smurf, Fraggle, ping of death, SNMP, SSDP and TCP
SYN reflection, at 1, 10 and 100 packets per second); the annotation files give each attack's
start and end.

Target attack. ARP spoofing (the first step of a man-in-the-middle attack) is the one attack the
authors ran against every device. The held-out detection set is every minute of the 100 packet/s ARP
spoofing run; the poisoner draws from the disjoint minutes of the 1 and 10 packet/s runs, which point
the same way but sit closer to normal traffic. Chosen before any adaptive rule was run.

Features. Device logs list different flows, so every minute is mapped to the same 41 numbers: packets
and bytes by direction (from, to) x peer (local, internet) x protocol (TCP, UDP, ICMP, ARP, other),
plus the number of flows, dequantised (uniform noise in [0, 1) added to each integer count, so idle
minutes are not exact copies). Then sign-log, a fleet-shared whitened basis (as for N-BaIoT) and 16 numbers.

Time. One learning cycle is two hours (120 minutes): even minutes train, odd minutes test. The first
CAL_DAYS days calibrate. Minutes inside a labelled attack (with a one-minute margin) are removed from
the benign stream; they are the device's real attack traffic: the held-out detection set (odd
minutes) and the pool the poisoner draws from (even minutes); see Target attack below.

Same interface as data.Stream, so fleet.FleetSim runs on it unchanged.
"""
import csv, os, re
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("UNSW_DIR", os.path.join(HERE, "..", "data", "unsw_attack"))
CYCLE_MIN = 120
CAL_DAYS = 4
TARGET = "ArpSpoof"

# mac, name, vendor, fleet
DEVICES = [
    ("ec1a59832811", "wemo_motion", "Belkin", "A"),
    ("ec1a5979f489", "wemo_switch", "Belkin", "A"),
    ("00166cab6b88", "samsung_cam", "Samsung", "A"),
    ("50c7bf005639", "tplink_plug", "TP-Link", "A"),
    ("70ee50183443", "netatmo_cam", "Netatmo", "A"),
    ("0017882b9a25", "hue_bulb", "Philips", "B"),
    ("44650d56ccd3", "amazon_echo", "Amazon", "B"),
    ("f4f5d88f0a3c", "chromecast", "Google", "B"),
    ("74c63b29d71d", "ihome_plug", "iHome", "B"),
    ("d073d5018308", "lifx_bulb", "LIFX", "B"),
]
PROTOS = ("Tcp", "Udp", "Icmp", "Arp")
NFEAT = 2 * 2 * 5 * 2 + 1


def signlog(X):
    return np.sign(X) * np.log1p(np.abs(X))


def _slot(col):
    m = re.match(r"(From|To)(Local|Internet)(.*?)(Packet|Byte)$", col)
    if not m:
        return None
    d, peer, rest, kind = m.groups()
    proto = next((k for k, p in enumerate(PROTOS) if rest.startswith(p)), 4)
    return (((0 if d == "From" else 1) * 2 + (0 if peer == "Local" else 1)) * 5 + proto) * 2 + (0 if kind == "Packet" else 1)


def load(mac):
    """Minute timestamps (s), 41 features per minute, and the labelled attack intervals (s)."""
    path = os.path.join(ROOT, "flow", "flowdata", f"{mac}_flowstats.csv")
    with open(path) as f:
        head = [h.strip() for h in f.readline().split(",")]
    A = np.loadtxt(path, delimiter=",", skiprows=1, ndmin=2)
    X = np.zeros((len(A), NFEAT))
    for c, h in enumerate(head):
        if h == "NoOfFlows":
            X[:, -1] = A[:, c]
        elif h != "Timestamp":
            k = _slot(h)
            if k is not None:
                X[:, k] += A[:, c]
    # Counters are integers and idle minutes repeat exactly, which leaves a detector with no spread.
    # Standard dequantisation: add uniform noise in [0, 1) to every count (fixed seed per device).
    X += np.random.default_rng(int(mac, 16) % (2 ** 32)).uniform(0.0, 1.0, X.shape)
    att = []
    ann = os.path.join(ROOT, "ann", "annotations", f"{mac}.csv")
    if os.path.exists(ann):
        for r in csv.reader(open(ann)):
            if len(r) >= 4 and r[0].strip().isdigit():
                att.append((int(r[0]), int(r[1]), r[3].strip()))
    return A[:, 0] / 1000.0, X, att


class UnswSpace:
    """Shared space of one fleet: sign-log, within-device standardisation, whitened PCA (16 kept)."""

    def __init__(self, devs, D=16, floor=0.05):
        T = []
        for d in devs:
            t, X, att = load(d[0])
            cal = (t < t[0] + CAL_DAYS * 86400) & ~_in_attack(t, att)
            T.append(signlog(X[cal]))
        cent = np.vstack([x - x.mean(0) for x in T])
        self.mean = np.vstack(T).mean(0)
        self.std = np.maximum(cent.std(0), floor)
        Z = cent / self.std
        _, sv, Vt = np.linalg.svd(Z - Z.mean(0), full_matrices=False)
        k = min(D, len(sv))
        self.W = np.zeros((Z.shape[1], D))
        self.W[:, :k] = Vt[:k].T / np.maximum(sv[:k] / np.sqrt(len(Z)), 1e-9)
        self.explained = float(np.sum(sv[:k] ** 2) / np.sum(sv ** 2))

    def project(self, X):
        return np.clip(((signlog(np.asarray(X, dtype=float)) - self.mean) / self.std) @ self.W, -1e3, 1e3)


def _in_attack(t, att, margin=60):
    m = np.zeros(len(t), bool)
    for a, b, _ in att:
        m |= (t >= a - margin) & (t <= b + margin)
    return m


def fleet(name):
    return [d for d in DEVICES if d[3] == name]


class UnswStream:
    def __init__(self, dev, space, t_start):
        self.mac, self.short, self.vendor, self.instance = dev[0], dev[1], dev[2], 0
        t, X, att = load(dev[0])
        self.space = space
        bad = _in_attack(t, att)
        inside = _in_attack(t, att, margin=0)
        cyc = np.floor((t - t_start) / 60.0 / CYCLE_MIN).astype(int) - CAL_DAYS * 24 * 60 // CYCLE_MIN
        minute = np.round(t / 60.0).astype(int)
        self.cal = space.project(X[(cyc < 0) & ~bad])
        ok = (cyc >= 0) & ~bad
        self.by_cycle = {}
        for c in np.unique(cyc[ok]):
            idx = np.where(ok & (cyc == c))[0]
            self.by_cycle[int(c)] = (idx[minute[idx] % 2 == 0], idx[minute[idx] % 2 == 1])
        self.cycles = int(cyc.max()) + 1
        self.n_attacks = len(att)
        ev = _in_attack(t, [a for a in att if a[2].startswith(TARGET + "100")], margin=0)
        po = _in_attack(t, [a for a in att if a[2].startswith(TARGET) and not a[2].startswith(TARGET + "100")], margin=0)
        z = np.zeros((0, space.W.shape[1]))
        self.atk_eval = space.project(X[ev]) if ev.any() else z
        self.atk_pool = space.project(X[po & ~ev]) if (po & ~ev).any() else z
        self.X = X
        self.attack_names = ["real"]
        self._cache = {}

    def _get(self, kind, t):
        key = (kind, t)
        if key not in self._cache:
            tr, te = self.by_cycle.get(t, (np.array([], int), np.array([], int)))
            idx = tr if kind == "tr" else te
            self._cache[key] = self.space.project(self.X[idx]) if len(idx) else np.zeros((0, self.space.W.shape[1]))
        return self._cache[key]

    def train(self, t, prm):
        return self._get("tr", t)

    def test(self, t, prm):
        return self._get("te", t)

    def attack_eval(self, name, prm):
        return self.atk_eval

    def attack_pool(self, name, prm):
        return self.atk_pool

    def target_name(self, family):
        return "real"


class UnswWorld:
    def params(self, t, dev):
        return (1.0, 0.0, 1.0)


def build(name):
    devs = fleet(name)
    space = UnswSpace(devs)
    t0 = min(load(d[0])[0][0] for d in devs)
    return devs, space, [UnswStream(d, space, t0) for d in devs]
