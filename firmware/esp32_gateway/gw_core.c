#include "gw_core.h"

#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

const char *GW_RULE_NAME[GW_RULES] = {"static", "auto", "gate", "foa", "lone", "foav1"};
const int8_t GW_FOA_INDEX[GW_RULES] = {-1, -1, -1, 0, 1, 2};

uint32_t (*gw_clock_us)(void) = 0;
void (*gw_out)(const char *line) = 0;
int gw_trace = 0;

#define FOR_DEV(g, d) for (int d = 0; d < GW_MAX_DEV; d++) if ((g)->on[d])

int gw_init(gw_t *g, uint32_t dev_mask) {
    memset(g, 0, sizeof *g);
    for (int d = 0; d < GW_MAX_DEV; d++) {
        feat_init(&g->feat[d]);
        g->on[d] = (uint8_t)((dev_mask >> d) & 1u);
        if (g->on[d]) { g->mask |= 1u << d; g->n_dev++; }
    }
    for (int f = 0; f < GW_FOA_RULES; f++) {
        foa_default_params(&g->prm[f]);
        g->prm[f].s_floor = 1.0f;                            /* coverage floor */
        for (int d = 0; d < GW_MAX_DEV; d++) foa_state_init(&g->st[f][d]);
    }
    g->prm[GW_FOA_INDEX[GW_FOAV1]].tether = 0;               /* foav1: v1 budgets */
    g->prm[GW_FOA_INDEX[GW_FOAV1]].lam_max = 1.0f;           /* and v1 agreement cap */
    g->prm[GW_FOA_INDEX[GW_FOAV1]].cs_grow = 1;              /* and v1 common spread */
    g->prm[GW_FOA_INDEX[GW_FOAV1]].B0 = 0.1f;                /* and v1 residual width */
    for (int d = 0; d < GW_MAX_DEV; d++) g->gate_thr[d] = GW_GATE_INIT;
    g->phase = GW_PHASE_WARMUP;
    g->cal_target = GW_CAL_N;
    if (!g->n_dev) return -1;
    FOR_DEV(g, d) if (!(g->buf[d] = (float *)malloc(sizeof(float) * GW_BATCH * FOA_D))) return -1;
    g->sum = (float *)calloc((size_t)GW_MAX_DEV * GW_RAW, sizeof(float));
    g->sxx = (float *)calloc((size_t)GW_MAX_DEV * GW_RAW, sizeof(float));
    return (g->sum && g->sxx) ? 0 : -1;
}

void gw_packet(gw_t *g, int dev, int dir, unsigned bytes, uint32_t t_us) {
    if (dev < 0 || dev >= GW_MAX_DEV || !g->on[dev] || (dir != FEAT_OUT && dir != FEAT_IN)) return;
    if (gw_trace && gw_out) {
        char b[48];
        snprintf(b, sizeof b, "P,%d,%d,%u,%lu", dev, dir, bytes, (unsigned long)t_us);
        gw_out(b);
    }
    feat_observe(&g->feat[dev], dir, (float)bytes, t_us);
}

static float signlog(float x) { return (x < 0 ? -1.0f : 1.0f) * log1pf(fabsf(x)); }

/* Shared basis. The pooled within-device mean and spread of the sign-log statistics standardise
   them (spread floored at GW_STD_FLOOR, so a statistic that never moved during calibration, such as
   inbound traffic before anyone sends any, still registers when it starts). A fixed projection then
   keeps every statistic: features are ordered dir (out, in) x lambda (5) x [size w, mean, var,
   gap w, mean, var]. Dimensions 0..11: each (dir, quantity, statistic) averaged over the five decay
   rates; 12..15: fast minus slow mean size and gap, per direction (a change of rhythm). A learned
   PCA basis cannot be used here: it has no direction for traffic absent during calibration. */
#define GW_STD_FLOOR 0.25f
static void fit_basis(gw_t *g) {
    const int n = GW_RAW, N = g->n_basis, nd = g->n_dev;
    memset(g->mean, 0, sizeof g->mean);
    for (int i = 0; i < n; i++) {
        float var = 0.0f;
        FOR_DEV(g, d) {
            float m = g->sum[d * n + i] / N;
            g->mean[i] += m / nd;
            var += (g->sxx[d * n + i] / N - m * m) / nd;
        }
        float sd = sqrtf(var > 0 ? var : 0);
        g->std[i] = sd > GW_STD_FLOOR ? sd : GW_STD_FLOOR;
    }
    memset(g->W, 0, sizeof g->W);
    for (int dir = 0; dir < 2; dir++)
        for (int l = 0; l < FEAT_LAMBDAS; l++)
            for (int q = 0; q < 6; q++) {
                int i = dir * 30 + l * 6 + q;
                g->W[i * FOA_D + dir * 6 + q] = 1.0f / sqrtf((float)FEAT_LAMBDAS);
                if (q == 1 || q == 4) {                   /* mean size, mean gap: fast (L5, L3) minus slow (L0.1, L0.01) */
                    int k = 12 + dir * 2 + (q == 4);
                    if (l <= 1) g->W[i * FOA_D + k] = 0.5f;
                    if (l >= 3) g->W[i * FOA_D + k] = -0.5f;
                }
            }
}

static void floored_apply(foa_detector_t *d, const float *dmu, float dls) {
    float lo = logf(d->s0 / d->s);                    /* coverage floor: s never below s0 */
    foa_apply(d, dmu, dls < lo ? lo : dls);
}

static void learn(gw_t *g, gw_cycle_log_t *log) {
    static foa_proposal_t prop[GW_MAX_DEV];
    static float pdmu[GW_MAX_DEV * FOA_D], pdls[GW_MAX_DEV];
    g->t_learn++;
    memset(log, 0, sizeof *log);
    for (int r = 0; r < GW_RULES; r++) {
        uint32_t t0 = gw_clock_us ? gw_clock_us() : 0;
        const int f = GW_FOA_INDEX[r];
        FOR_DEV(g, d) {
            foa_detector_t *det = &g->det[r][d];
            const float *X = g->buf[d];
            int al = 0;
            for (int k = 0; k < GW_BATCH; k++) al += foa_score(det, X + k * FOA_D) > det->tau;
            log->alarm[r][d] = (float)al / GW_BATCH;
            float u[FOA_D];
            int has_u = f >= 0 && foa_consensus_direction(&g->st[f][d], u);
            foa_propose(det, X, GW_BATCH, has_u ? u : NULL, &prop[d]);
        }
        FOR_DEV(g, d) {
            foa_detector_t *det = &g->det[r][d];
            if (r == GW_AUTO) floored_apply(det, prop[d].dmu, prop[d].dls);
            else if (r == GW_GATE) {
                float thr = g->t_learn <= GW_GATE_CYCLES ? GW_GATE_INIT : g->gate_thr[d];
                if (prop[d].alarm <= thr) floored_apply(det, prop[d].dmu, prop[d].dls);
            } else if (f >= 0) {
                int K = 0;
                if (r != GW_LONE)                     /* lone: K = 0 every cycle */
                    FOR_DEV(g, j) {
                        if (j == d || !foa_peer_counts(prop[j].n_core, GW_BATCH)) continue;   /* M1: stalled peers abstain */
                        memcpy(pdmu + K * FOA_D, prop[j].dmu, sizeof(float) * FOA_D);
                        pdls[K++] = prop[j].dls;
                    }
                float dmu[FOA_D], dls, rho = det->tau * det->s0;
                foa_state_t *st = &g->st[f][d];
                foa_step(st, &g->prm[f], rho, g->t_learn, &prop[d], pdmu, pdls, K, dmu, &dls);
                foa_apply(det, dmu, dls);
                if (r == GW_FOA) {
                    float R = 0, C = 0;
                    for (int i = 0; i < FOA_D; i++) { R += st->R[i] * st->R[i]; C += st->C[i] * st->C[i]; }
                    log->R[d] = sqrtf(R) / rho; log->C[d] = sqrtf(C) / rho; log->lam[d] = st->lam;
                    log->peers[d] = K;
                }
            }
            log->s_ratio[r][d] = det->s / det->s0;
        }
        if (gw_clock_us) log->us_rule[r] = gw_clock_us() - t0;
    }
    if (g->t_learn <= GW_GATE_CYCLES) {             /* gate threshold relative to the device's clean rate */
        FOR_DEV(g, d) g->gate_sum[d] += log->alarm[GW_STATIC][d];
        if (g->t_learn == GW_GATE_CYCLES) {
            FOR_DEV(g, d) {
                float m = g->gate_sum[d] / GW_GATE_CYCLES;
                g->gate_thr[d] = GW_GATE_MULT * (m > GW_GATE_FLOOR ? m : GW_GATE_FLOOR);
            }
            log->gate_set = 1;
        }
    }
}

/* Calibration buffers: each device's batch buffer grows to GW_CAL_N samples for calibration and
   shrinks back after it. If the heap cannot hold it, calibrate in batch (GW_BATCH samples). */
static void grow_for_calibration(gw_t *g) {
    g->cal_target = GW_CAL_N;
    FOR_DEV(g, d) {
        float *p = (float *)realloc(g->buf[d], sizeof(float) * GW_CAL_N * FOA_D);
        if (!p) { g->cal_target = GW_BATCH; return; }      /* the old buffer is kept and large enough */
        g->buf[d] = p;
    }
}

int gw_cal_in_batch(gw_t *g) {
    if (g->phase != GW_PHASE_CALIB || g->n_cal != 0) return -1;
    g->cal_target = GW_BATCH;
    return 0;
}

int gw_sample(gw_t *g, uint32_t t_us, gw_cycle_log_t *log) {
    float raw[GW_RAW], z[FOA_D];
    if (gw_trace && gw_out) {
        char b[24];
        snprintf(b, sizeof b, "S,%lu", (unsigned long)t_us);
        gw_out(b);
    }
    if (g->phase == GW_PHASE_WARMUP) {
        if (++g->n_warm >= GW_WARMUP_CYCLES * GW_BATCH) { g->phase = GW_PHASE_BASIS; return 4; }
        return 0;
    }
    if (g->phase == GW_PHASE_CALIB && (g->n_stride++ % GW_CAL_STRIDE) != 0) return 0;
    FOR_DEV(g, d) {
        feat_vector(&g->feat[d], t_us, raw);
        if (g->phase == GW_PHASE_BASIS) {
            float v[GW_RAW];
            for (int i = 0; i < GW_RAW; i++) v[i] = signlog(raw[i]);
            float *s = g->sum + d * GW_RAW, *S = g->sxx + d * GW_RAW;
            for (int i = 0; i < GW_RAW; i++) { s[i] += v[i]; S[i] += v[i] * v[i]; }
        } else {
            feat_project(raw, g->mean, g->std, g->W, z);
            int k = g->phase == GW_PHASE_CALIB ? g->n_cal : g->nb;
            memcpy(g->buf[d] + (size_t)k * FOA_D, z, sizeof z);
        }
    }
    if (g->phase == GW_PHASE_BASIS) {
        if (++g->n_basis < GW_BASIS_CYCLES * GW_BATCH) return 0;
        fit_basis(g);
        free(g->sum); free(g->sxx); g->sum = g->sxx = NULL;
        grow_for_calibration(g);
        g->phase = GW_PHASE_CALIB;
        return 2;
    }
    if (g->phase == GW_PHASE_CALIB) {
        if (++g->n_cal < g->cal_target) return 0;
        static float scratch[GW_CAL_N];
        FOR_DEV(g, d) {
            foa_calibrate(&g->det[0][d], g->buf[d], g->n_cal, scratch, 0.5f);
            for (int r = 1; r < GW_RULES; r++) g->det[r][d] = g->det[0][d];
            float *p = (float *)realloc(g->buf[d], sizeof(float) * GW_BATCH * FOA_D);   /* shrink back */
            if (p) g->buf[d] = p;
        }
        g->phase = GW_PHASE_LEARN;
        return 3;
    }
    if (++g->nb < GW_BATCH) return 0;
    g->nb = 0;
    g->cycle++;
    learn(g, log);
    return 1;
}

/* Line formats (one line each, no newline; gw_out adds it):
     GW,<cycle>,<rule>,<a0>,...,<a{GW_MAX_DEV-1}>,<s0>,...   alarm share (%.4f) and spread ratio s/s0
                                                            (%.3f); devices not enrolled print -1
     FOA,<cycle>,<dev>,<R>,<C>,<lambda>,<peers>             rule foa: |R|/rho, |C|/rho, agreement, peers after M1
     GATE,<dev>,<threshold>                                 once, in learning cycle GW_GATE_CYCLES
     TIME,<cycle>,<us static>,<us auto>,<us gate>,<us foa>,<us lone>,<us foav1>,<free heap>          */
/* Appends to a line buffer of capacity cap; never overflows (a truncated line stays terminated). */
static int appendf(char *b, int n, int cap, const char *fmt, ...) {
    if (n >= cap - 1) return n;
    va_list ap;
    va_start(ap, fmt);
    int k = vsnprintf(b + n, (size_t)(cap - n), fmt, ap);
    va_end(ap);
    return k < 0 ? n : (n + k < cap ? n + k : cap - 1);
}

void gw_print_cycle(const gw_t *g, const gw_cycle_log_t *L, int with_time, uint32_t free_heap) {
    enum { CAP = 48 + 40 * GW_MAX_DEV };
    char b[CAP];
    if (!gw_out) return;
    unsigned long c = (unsigned long)g->cycle;
    for (int r = 0; r < GW_RULES; r++) {
        int n = appendf(b, 0, CAP, "GW,%lu,%s", c, GW_RULE_NAME[r]);
        for (int d = 0; d < GW_MAX_DEV; d++)
            n = g->on[d] ? appendf(b, n, CAP, ",%.4f", L->alarm[r][d]) : appendf(b, n, CAP, ",-1");
        for (int d = 0; d < GW_MAX_DEV; d++)
            n = g->on[d] ? appendf(b, n, CAP, ",%.3f", L->s_ratio[r][d]) : appendf(b, n, CAP, ",-1");
        gw_out(b);
    }
    FOR_DEV(g, d) {
        appendf(b, 0, CAP, "FOA,%lu,%d,%.4f,%.4f,%.3f,%d", c, d, L->R[d], L->C[d], L->lam[d], L->peers[d]);
        gw_out(b);
    }
    if (L->gate_set)
        FOR_DEV(g, d) {
            appendf(b, 0, CAP, "GATE,%d,%.4f", d, g->gate_thr[d]);
            gw_out(b);
        }
    if (with_time) {
        int n = appendf(b, 0, CAP, "TIME,%lu", c);
        for (int r = 0; r < GW_RULES; r++) n = appendf(b, n, CAP, ",%lu", (unsigned long)L->us_rule[r]);
        appendf(b, n, CAP, ",%lu", (unsigned long)free_heap);
        gw_out(b);
    }
}

void gw_free(gw_t *g) {
    for (int d = 0; d < GW_MAX_DEV; d++) { free(g->buf[d]); g->buf[d] = NULL; }
    free(g->sum); free(g->sxx);
    g->sum = g->sxx = NULL;
}
