"""
Packet reader and the 115 damped statistics of N-BaIoT / Kitsune, computed from raw packets, so the
gateway can run FOA on live traffic or on any pcap capture with the same features as the paper.

Pure Python and NumPy: classic libpcap files (Ethernet, or Linux cooked capture), IPv4 with TCP or UDP.

For every packet, at each decay rate L in (5, 3, 1, 0.1, 0.01) per second (weights decay as 2^(-L dt)):
  MI_dir   source MAC + IP:            weight, mean, variance of packet size
  H        source IP:                  weight, mean, variance of packet size
  HH       channel src IP -> dst IP:   weight, mean, std of size, and with the reverse channel:
                                       magnitude, radius, covariance, correlation
  HH_jit   channel src IP -> dst IP:   weight, mean, variance of the gap between packets
  HpHp     socket src IP:port -> dst IP:port: the same seven as HH
Column order matches N-BaIoT's features.txt (data.feature_names()).
"""
import math, struct
import numpy as np

LAMBDAS = (5.0, 3.0, 1.0, 0.1, 0.01)


class Stat1D:
    __slots__ = ("lam", "t", "w", "ls", "ss", "last_res")

    def __init__(self, lam, t):
        self.lam, self.t, self.w, self.ls, self.ss, self.last_res = lam, t, 0.0, 0.0, 0.0, 0.0

    def decay(self, t):
        dt = t - self.t
        if dt > 0:
            f = 2.0 ** (-self.lam * dt)
            self.w *= f; self.ls *= f; self.ss *= f; self.last_res *= f
            self.t = t

    def insert(self, x, t):
        self.decay(t)
        self.w += 1.0; self.ls += x; self.ss += x * x
        self.last_res = x - self.mean()

    def mean(self):
        return self.ls / self.w if self.w > 0 else 0.0

    def var(self):
        if self.w <= 0:
            return 0.0
        m = self.ls / self.w
        return abs(self.ss / self.w - m * m)


class Cov2D:
    """Decayed covariance between a channel and its reverse (Kitsune's 2D statistics)."""
    __slots__ = ("lam", "t", "sr", "w3")

    def __init__(self, lam, t):
        self.lam, self.t, self.sr, self.w3 = lam, t, 0.0, 0.0

    def update(self, res_a, res_b, t):
        dt = t - self.t
        if dt > 0:
            f = 2.0 ** (-self.lam * dt)
            self.sr *= f; self.w3 *= f; self.t = t
        self.sr += res_a * res_b
        self.w3 += 1.0

    def cov(self):
        return self.sr / self.w3 if self.w3 > 0 else 0.0


class AfterImage:
    def __init__(self, lambdas=LAMBDAS):
        self.lambdas = lambdas
        self.s1 = {}        # (kind, key, lam) -> Stat1D
        self.c2 = {}        # (kind, frozenset pair, lam) -> Cov2D
        self.last_t = {}    # channel -> time of its previous packet (for the jitter streams)

    def _s(self, kind, key, lam, t):
        k = (kind, key, lam)
        s = self.s1.get(k)
        if s is None:
            s = self.s1[k] = Stat1D(lam, t)
        return s

    def _two(self, kind, a, b, lam, x, t):
        sa, sb = self._s(kind, a, lam, t), self._s(kind, b, lam, t)
        sa.insert(x, t)
        sb.decay(t)
        k = (kind, (a, b) if a <= b else (b, a), lam)
        c = self.c2.get(k)
        if c is None:
            c = self.c2[k] = Cov2D(lam, t)
        c.update(sa.last_res, sb.last_res, t)
        ma, mb, va, vb = sa.mean(), sb.mean(), sa.var(), sb.var()
        cov = c.cov()
        den = math.sqrt(va * vb)
        return [sa.w, ma, math.sqrt(va), math.sqrt(ma * ma + mb * mb), math.sqrt(va + vb), cov, cov / den if den > 0 else 0.0]

    def update(self, t, smac, sip, dip, sport, dport, size):
        """Returns the 115 statistics of this packet in N-BaIoT's column order."""
        mi, h, hh, jit, hphp = [], [], [], [], []
        ch, rch = (sip, dip), (dip, sip)
        so, rso = (sip, sport, dip, dport), (dip, dport, sip, sport)
        prev = self.last_t.get(ch)
        gap = t - prev if prev is not None else 0.0
        self.last_t[ch] = t
        for lam in self.lambdas:
            s = self._s("MI", (smac, sip), lam, t); s.insert(size, t); mi += [s.w, s.mean(), s.var()]
            s = self._s("H", sip, lam, t); s.insert(size, t); h += [s.w, s.mean(), s.var()]
            hh += self._two("HH", ch, rch, lam, size, t)
            s = self._s("JIT", ch, lam, t); s.insert(gap, t); jit += [s.w, s.mean(), s.var()]
            hphp += self._two("HpHp", so, rso, lam, size, t)
        return mi + h + hh + jit + hphp


# ---------------------------------------------------------------------------------------- pcap reading
def read_pcap(path):
    """Yields (time_s, src_mac, dst_mac, src_ip, dst_ip, sport, dport, size) for IPv4 packets.
    path: a file name, or an open binary stream (e.g. the stdout of `tcpdump -w - -U`)."""
    import contextlib
    cm = open(path, "rb") if isinstance(path, (str, bytes)) else contextlib.nullcontext(path)
    with cm as f:
        gh = f.read(24)
        if len(gh) < 24:
            return
        magic = struct.unpack("<I", gh[:4])[0]
        if magic in (0xA1B2C3D4, 0xA1B23C4D):
            e = "<"
        elif magic in (0xD4C3B2A1, 0x4D3CB2A1):
            e = ">"
        else:
            raise ValueError(f"{path}: not a classic pcap file (pcapng is not supported; convert with editcap -F pcap)")
        nano = magic in (0xA1B23C4D, 0x4D3CB2A1)
        link = struct.unpack(e + "I", gh[20:24])[0]
        rec = struct.Struct(e + "IIII")
        while True:
            h = f.read(16)
            if len(h) < 16:
                return
            ts, tf, incl, orig = rec.unpack(h)
            buf = f.read(incl)
            t = ts + tf * (1e-9 if nano else 1e-6)
            if link == 1:                                   # Ethernet
                if len(buf) < 14:
                    continue
                dmac, smac, et = buf[0:6].hex(), buf[6:12].hex(), struct.unpack("!H", buf[12:14])[0]
                off = 14
                if et == 0x8100 and len(buf) >= 18:         # VLAN tag
                    et = struct.unpack("!H", buf[16:18])[0]; off = 18
            elif link == 113:                               # Linux cooked capture
                if len(buf) < 16:
                    continue
                smac, dmac, et, off = buf[6:12].hex(), "", struct.unpack("!H", buf[14:16])[0], 16
            else:
                continue
            if et != 0x0800 or len(buf) < off + 20:
                continue
            ihl = (buf[off] & 0x0F) * 4
            proto = buf[off + 9]
            sip, dip = ".".join(map(str, buf[off + 12:off + 16])), ".".join(map(str, buf[off + 16:off + 20]))
            sport = dport = 0
            if proto in (6, 17) and len(buf) >= off + ihl + 4:
                sport, dport = struct.unpack("!HH", buf[off + ihl:off + ihl + 4])
            yield t, smac, dmac, sip, dip, sport, dport, orig


def write_pcap(path, packets):
    """Writes Ethernet/IPv4/UDP packets (t, smac, dmac, sip, dip, sport, dport, size) for tests."""
    with open(path, "wb") as f:
        f.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
        for t, smac, dmac, sip, dip, sport, dport, size in packets:
            ip = bytes([0x45, 0]) + struct.pack("!H", size - 14) + bytes(5) + bytes([17]) + bytes(2) + \
                bytes(map(int, sip.split("."))) + bytes(map(int, dip.split(".")))
            udp = struct.pack("!HHHH", sport, dport, size - 34, 0)
            frame = bytes.fromhex(dmac) + bytes.fromhex(smac) + b"\x08\x00" + ip + udp
            frame += bytes(max(0, size - len(frame)))
            f.write(struct.pack("<IIII", int(t), int(round((t % 1) * 1e6)), len(frame), size) + frame)
