"""
Fleet-Orthogonal Adaptation: the per-device update rule (Algorithm 1 in the paper), as a pure
function of the device's own proposal, its verified peer frames and its FOA state. The C
implementation (firmware/esp8266_foa/foa_core.c; the ESP32 copy is identical) mirrors this function
line by line and is tested against it.

Given own proposal (d, e) = (centre shift, log-spread change) and peer proposals {(d_j, e_j)}:
  m   = geometric median of peer shifts              (honest-majority robust)
  w   = significance of the smoothed consensus       (no common step while peers only see noise)
  lam = agreement of the device's own traffic with it, measured robustly: the median projection of
        its own core points on the consensus direction (an attacker holding under half the batch can
        neither cancel nor fake it), smoothed, divided by the consensus size, clipped to [0, 1]
  a   = w * lam * m_smoothed                          common part, with its own budget (C, Cs)
  r   = d - a                                         residual, device-specific, with its own budget (R, Rs)
  Budgets, v2 (pol.tether=True, the default): tethered. Each budgeted quantity X in {R, Rs, C, Cs} has a
        reference X_ref (0 at join). Every cycle, before the channel's step is projected,
            X_ref <- X_ref + shrink(X - X_ref, rate * rho)        (follows X at most `rate` per cycle)
            X_new  = projection of X + step onto the ball (vector) / interval (scalar) of radius
                     width * rho around X_ref
        with (width, rate) = (B0, B) for R, (B0s, Bs) for Rs, (B0c, Bc) for C, (B0cs, Bcs) for Cs; no rho
        for the log spreads; shrink(v, r) = v if ||v|| <= r else v r/||v||. Over ANY window of k cycles,
        ||X(t+k) - X(t)|| <= (2 width + rate k) rho, whatever the device's age; honest device-only drift of
        up to `rate` per cycle is still followed exactly.
  Budgets, v1 (pol.tether=False, policy "foa_v1"): grow with the device's age tj,
        ||C + a|| <= (B0c + Bc tj) rho, |Cs + a_s| <= B0cs + Bcs tj, ||R|| <= (B0 + B tj) rho,
        |Rs| <= B0s + Bs tj, so a device that has been quiet for a long time has headroom that an
        attacker can spend at the single-device rule's speed.
  pol.joint=True (ablation) uses one joint residual budget ||R||/rho + |Rs| <= B0 + B tj (v1), or
        ||R - Rref||/rho + |Rs - Rsref| <= B0 with the pair of references moving jointly by at most B (v2).
  floor (pol.s_floor > 0): cancel this cycle's shrinking, residual first, so s >= s_floor * s0.
        It only moves increments toward zero (never inflates the spread beyond calibration, so it
        cannot help an attacker). v1: every budget still holds. v2: the previous Rs (Cs) lies inside the
        new tether interval (the reference only moves toward it), so the floored value stays inside too;
        were it ever pushed outside, the floor wins (there is no re-projection after it). Off by default in
        fleet.py; 1.0 in the floor runs (FOA_FLOOR=1) and in the firmware (S_FLOOR).
  mu += a + r_applied ; log s += a_s + r_s_applied.
Invariant (Theorem 1): mu(t) = mu0 + C(t) + R(t), log(s(t)/s0) = Cs(t) + Rs(t), and
  v2: ||R - Rref|| <= B0 rho, |Rs - Rsref| <= B0s, ||Rref(t+k) - Rref(t)|| <= B k rho, |Rsref(t+k) - Rsref(t)| <= Bs k
  v1: ||R(t)|| <= (B0 + B tj) rho, |Rs(t)| <= B0s + Bs tj.
Budgets are in units of the device's calibrated alarm radius rho = tau * s0, so the same B means
the same fraction of the detector's acceptance region on every device, whatever its traffic shape.
Stalled peers (M1) are filtered by the caller (fleet.py) before this function sees the inbox.
"""
from dataclasses import dataclass, field
import numpy as np

from robust import aggregate, project_ball


@dataclass
class FoaState:
    D: int
    C: np.ndarray = None
    R: np.ndarray = None
    Cs: float = 0.0
    Rs: float = 0.0
    m_ema: np.ndarray = None
    p_ema: np.ndarray = None
    ms_ema: float = 0.0
    ps_ema: float = 0.0
    pa_ema: float = 0.0
    g_ema: np.ndarray = None
    gn_ema: float = 0.0
    sig_ema: float = 0.0
    sigs_ema: float = 0.0
    Rref: np.ndarray = None      # v2 tether references, 0 at join
    Cref: np.ndarray = None
    Rsref: float = 0.0
    Csref: float = 0.0
    log: dict = field(default_factory=dict)

    def __post_init__(self):
        z = lambda: np.zeros(self.D)
        self.C, self.R, self.m_ema, self.p_ema, self.g_ema = z(), z(), z(), z(), z()
        self.Rref, self.Cref = z(), z()


def _weight(z, z0, z1):
    return float(np.clip((z - z0) / (z1 - z0), 0.0, 1.0))


def shrink(v, r):
    """v if ||v|| <= r else v * r / ||v|| (scalars: v clipped to [-r, r])."""
    if np.ndim(v) == 0:
        return float(min(max(v, -r), r))
    n = float(np.linalg.norm(v))
    return v if n <= r else v * (r / n)


def tether_ball(x, step, ref, radius):
    """The step actually applied so that x + step lies in the ball of `radius` around ref (unchanged if inside)."""
    v = x + step - ref
    n = float(np.linalg.norm(v))
    return step if n <= radius else ref + v * (radius / n) - x


def tether_interval(x, step, ref, half):
    """Scalar version: x + step clipped to [ref - half, ref + half] (unchanged if inside)."""
    y = x + step
    if ref - half <= y <= ref + half:
        return step
    return float(min(max(y, ref - half), ref + half)) - x


def consensus_direction(st):
    """Unit direction of the smoothed consensus, used by the device to measure its own robust agreement."""
    n = float(np.linalg.norm(st.m_ema))
    return st.m_ema / n if n > 0 else None


def foa_step(st, pol, rho, tj, dmu, dls, peer_dmu, peer_dls, own_along=0.0, own_dmed=None, own_noise=0.0):
    """Returns (applied centre shift, applied log-spread change) and updates st in place.
    rho: calibrated alarm radius tau*s0; tj: cycles since the device joined (budgets use it only in v1,
    pol.tether=False); peer_*: verified peer proposals that did not abstain (M1, filtered by the caller);
    own_along: eta * median projection of the device's core points on consensus_direction(st) (taken
    before this call), i.e. how far its own traffic moved along the fleet's drift."""
    al = pol.alpha
    D = st.D
    a, a_s, lam, w, ws = np.zeros(D), 0.0, 0.0, 0.0, 0.0
    K = len(peer_dmu)
    tether = getattr(pol, "tether", True)
    if tether:
        # v2: every reference follows its quantity at most `rate` per cycle, before any projection.
        if pol.joint:                       # the residual pair moves jointly: ||dR||/rho + |dRs| <= B
            dR, dRs = st.R - st.Rref, st.Rs - st.Rsref
            used = float(np.linalg.norm(dR)) / rho + abs(dRs)
            k = min(1.0, pol.B / used) if used > 0 else 1.0
            st.Rref, st.Rsref = st.Rref + k * dR, st.Rsref + k * dRs
        else:
            st.Rref = st.Rref + shrink(st.R - st.Rref, pol.B * rho)
            st.Rsref = st.Rsref + shrink(st.Rs - st.Rsref, pol.Bs)
        st.Cref = st.Cref + shrink(st.C - st.Cref, pol.Bc * rho)
        st.Csref = st.Csref + shrink(st.Cs - st.Csref, pol.Bcs)
    if K >= pol.k_min:
        M = np.asarray(peer_dmu, dtype=np.float64); S = np.asarray(peer_dls, dtype=np.float64)
        m = aggregate(M, pol.agg)
        ms = float(np.median(S))
        sig = float(np.median(np.linalg.norm(M - m, axis=1))) / np.sqrt(K)
        sig_s = 1.25 * 1.4826 * float(np.median(np.abs(S - ms))) / np.sqrt(K)
        st.m_ema = (1 - al) * st.m_ema + al * m
        st.ms_ema = (1 - al) * st.ms_ema + al * ms
        st.sig_ema = (1 - al) * st.sig_ema + al * sig
        st.sigs_ema = (1 - al) * st.sigs_ema + al * sig_s
        ema_noise = np.sqrt(al / (2 - al))                  # noise of an EMA relative to one sample
        if pol.signif:
            w = _weight(np.linalg.norm(st.m_ema) / max(st.sig_ema * ema_noise, 1e-12), pol.z0, pol.z1)
            ws = _weight(abs(st.ms_ema) / max(st.sigs_ema * ema_noise, 1e-12), pol.z0, pol.z1)
        else:
            w = ws = 1.0
        st.p_ema = (1 - al) * st.p_ema + al * np.asarray(dmu)
        st.ps_ema = (1 - al) * st.ps_ema + al * dls
        st.pa_ema = (1 - al) * st.pa_ema + al * own_along
        nm2 = float(st.m_ema @ st.m_ema)
        if nm2 > 0:
            if not pol.lam_gate:
                lam = 1.0
            elif pol.robust_lam:
                lam = float(np.clip(st.pa_ema / np.sqrt(nm2), 0.0, getattr(pol, "lam_max", 1.0)))
            else:
                lam = float(np.clip(st.p_ema @ st.m_ema / nm2, 0.0, 1.0))
        lam_s = 0.0
        if st.ms_ema != 0:
            lam_s = float(np.clip(st.ps_ema / st.ms_ema, 0.0, 1.0)) if pol.lam_gate else 1.0
        if pol.common_dir == "own" and own_dmed is not None:
            # Doubly robust common channel: the direction is the device's own robust (median) shift,
            # which a minority of its traffic cannot steer; the peers only decide how far along it to
            # go, up to the device's own robust magnitude. Byzantine peers can scale, not steer.
            st.g_ema = (1 - al) * st.g_ema + al * np.asarray(own_dmed)
            st.gn_ema = (1 - al) * st.gn_ema + al * own_noise
            ng = float(np.linalg.norm(st.g_ema))
            if pol.signif:     # significance of the device's OWN robust shift: no peer can move it
                w = _weight(ng / max(st.gn_ema * ema_noise, 1e-12), pol.z0, pol.z1)
            if ng > 0:
                u = st.g_ema / ng
                lam = float(np.clip(st.m_ema @ u / ng, 0.0, 1.0))
                a = w * lam * ng * u
            else:
                a = np.zeros(D)
            a_s = ws * lam_s * st.ms_ema
        else:
            a, a_s = w * lam * st.m_ema, ws * lam_s * st.ms_ema
        if not getattr(pol, "cs_grow", True):
            a_s = min(a_s, 0.0)             # the common channel never widens the spread (v2): spread was the attackers' lever
        if pol.common_budget and tether:
            a = tether_ball(st.C, a, st.Cref, pol.B0c * rho)
            a_s = tether_interval(st.Cs, a_s, st.Csref, pol.B0cs)
        elif pol.common_budget:
            a = project_ball(st.C + a, (pol.B0c + pol.Bc * tj) * rho) - st.C
            lim = pol.B0cs + pol.Bcs * tj
            a_s = float(np.clip(st.Cs + a_s, -lim, lim)) - st.Cs
        st.log["m_norm"] = float(np.linalg.norm(m) / rho)
    r, r_s = np.asarray(dmu) - a, dls - a_s
    if pol.residual == "budget" and tether and pol.joint:
        Rn, Rsn = st.R + r - st.Rref, st.Rs + r_s - st.Rsref
        used = float(np.linalg.norm(Rn)) / rho + abs(Rsn)
        if used <= pol.B0:
            r_app, r_s_app = r, r_s
        else:                               # shrink the offset from the references until it fits
            k = pol.B0 / used
            r_app, r_s_app = st.Rref + k * Rn - st.R, st.Rsref + k * Rsn - st.Rs
    elif pol.residual == "budget" and tether:
        r_app = tether_ball(st.R, r, st.Rref, pol.B0 * rho)
        r_s_app = tether_interval(st.Rs, r_s, st.Rsref, pol.B0s)
    elif pol.residual == "budget" and pol.joint:
        L = pol.B0 + pol.B * tj
        Rn, Rsn = st.R + r, st.Rs + r_s
        used = float(np.linalg.norm(Rn)) / rho + abs(Rsn)
        k = min(1.0, L / used) if used > 0 else 1.0       # shrink the accumulated residual until it fits
        r_app, r_s_app = k * Rn - st.R, k * Rsn - st.Rs
    elif pol.residual == "budget":
        r_app = project_ball(st.R + r, (pol.B0 + pol.B * tj) * rho) - st.R
        lim = pol.B0s + pol.Bs * tj
        r_s_app = float(np.clip(st.Rs + r_s, -lim, lim)) - st.Rs
    elif pol.residual == "discard":
        r_app, r_s_app = np.zeros(D), 0.0
    else:
        r_app, r_s_app = r, r_s
    if pol.s_floor > 0:
        # Coverage floor: cancel as much of this cycle's shrinking as needed (residual first). Increments only
        # move toward zero, so both budgets still hold (v1), and with the tether the floored value lies
        # between the previous value and the projected one, both inside the tether interval (v2). It can
        # never inflate the spread beyond calibration; were it to leave the interval, the floor wins.
        deficit = np.log(pol.s_floor) - (st.Cs + st.Rs + a_s + r_s_app)
        if deficit > 0:
            k = min(deficit, max(-r_s_app, 0.0)); r_s_app += k; deficit -= k
            a_s += min(deficit, max(-a_s, 0.0))
    st.C, st.Cs = st.C + a, st.Cs + a_s
    st.R, st.Rs = st.R + r_app, st.Rs + r_s_app
    st.log.update(lam=lam, w=w, ws=ws, a=float(np.linalg.norm(a) / rho), r_app=float(np.linalg.norm(r_app) / rho),
                  R=float(np.linalg.norm(st.R) / rho), C=float(np.linalg.norm(st.C) / rho), Rs=st.Rs, Cs=st.Cs,
                  K=K)
    return a + r_app, a_s + r_s_app
