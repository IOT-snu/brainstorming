/*
 * Fleet-Orthogonal Adaptation (FOA): on-device detector and update rule, portable C99.
 *
 * Mirrors experiments/foa/detector.py (propose, auto rule) and experiments/foa/foa_rule.py
 * (foa_step) and is tested against them by firmware/host_test.c. No heap, no libc beyond math.h
 * and string.h, single-precision floats only (the ESP32 FPU is single precision).
 *
 * Memory: one detector = 4 * (2*16 + 8) = 160 bytes; one FOA state = 4 * (6*16 + 11) = 428 bytes
 * (v2 added the four tether references, 136 bytes).
 *
 * FOA v2 (tether = 1, the default): every budgeted quantity X (residual displacement R, residual
 * log-spread Rs, common displacement C, common log-spread Cs) has a reference X_ref that follows X at
 * most `rate` per cycle, and X is projected onto the ball/interval of radius `width` around X_ref:
 *     X_ref <- X_ref + shrink(X - X_ref, rate*rho);   X <- proj_{||X - X_ref|| <= width*rho}(X + step)
 * with (width, rate) = (B0, B) for R, (B0s, Bs) for Rs, (B0c, Bc) for C, (B0cs, Bcs) for Cs
 * (no rho for the log-spreads). So over ANY k cycles ||X(t+k) - X(t)|| <= (2*width + rate*k)*rho,
 * whatever the device's age. tether = 0 reproduces v1 (budgets width + rate*tj, tj = age).
 */
#ifndef FOA_CORE_H
#define FOA_CORE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define FOA_D 16
#define FOA_MAX_PEERS 16
#ifndef FOA_MAX_BATCH
#if defined(ESP8266) || defined(ARDUINO_ARCH_ESP8266)
#define FOA_MAX_BATCH 256            /* the ESP8266 has about 80 KB of RAM */
#else
#define FOA_MAX_BATCH 512
#endif
#endif
#define FOA_ABSTAIN_MIN 5            /* M1: a peer abstains below max(5, batch/10) core points */
#define FOA_FRAME_BYTES 92
#define FOA_TAG_BYTES 16
#define FOA_FRAME_VERSION 1

typedef struct {
    float mu0[FOA_D], mu[FOA_D];
    float s0, s, tau, c, kappa, beta, f0, eta;
} foa_detector_t;

typedef struct {
    float dmu[FOA_D];
    float dls;
    uint16_t n_acc, n_core;
    float alarm;
    float along;                 /* eta * median projection of core points on the consensus direction */
} foa_proposal_t;

typedef struct {
    float B0, B, B0s, Bs;        /* residual budget: displacement (alarm radii) and log spread */
    float B0c, Bc, B0cs, Bcs;    /* common-channel budget (alarm radii, log spread)            */
    float alpha, z0, z1;         /* EMA weight and significance ramp                           */
    float s_floor;               /* coverage floor: spread never below s_floor * s0 (0 = off) */
    float lam_max;               /* agreement lambda clipped to [0, lam_max]                   */
    uint8_t k_min, lam_gate, signif, common_budget, robust_lam;
    uint8_t cs_grow;             /* 0 = the common channel may only shrink the spread            */
    uint8_t tether;              /* 1 = v2 (default): budgets tethered to slowly moving references;
                                    0 = v1: budgets grow with the device's age tj                  */
} foa_params_t;

typedef struct {
    float C[FOA_D], R[FOA_D], m_ema[FOA_D], p_ema[FOA_D];
    float Cs, Rs, ms_ema, ps_ema, pa_ema, sig_ema, sigs_ema;
    float lam, w;                /* last agreement and significance, for logging              */
    float Rref[FOA_D], Cref[FOA_D], Rsref, Csref;   /* v2 tether references (0 at join)     */
} foa_state_t;

enum { FOA_OK = 0, FOA_ERR_LEN = -1, FOA_ERR_VERSION = -2, FOA_ERR_TAG = -3, FOA_ERR_STALE = -4 };

void foa_default_params(foa_params_t *p);
void foa_state_init(foa_state_t *st);

/* On-device calibration from clean traffic (mirrors detector.py's constructor; beta uses a
   different random stream, so it agrees with Python only statistically). Uses scratch of n floats. */
int foa_calibrate(foa_detector_t *d, const float *X, int n, float *scratch, float eta);

float foa_score(const foa_detector_t *d, const float *x);
/* u: unit consensus direction from foa_consensus_direction(), or NULL before any consensus. */
void foa_propose(const foa_detector_t *d, const float *X, int n, const float *u, foa_proposal_t *out);
int foa_consensus_direction(const foa_state_t *st, float *u);
void foa_geometric_median(const float *M, int K, int iters, float *out);
void foa_step(foa_state_t *st, const foa_params_t *p, float rho, uint32_t tj, const foa_proposal_t *own,
              const float *peer_dmu, const float *peer_dls, int K, float *out_dmu, float *out_dls);
/* rho is the calibrated alarm radius tau * s0: budgets are fractions of it. tj (cycles since join) is
   used only when p->tether == 0 (v1). The K peers passed must already be filtered with
   foa_peer_counts (M1): the caller drops abstaining peers before the call. */
/* M1, stalled peers abstain: 1 if a peer proposal with n_core core points (out of a batch of `batch`
   samples) may enter the consensus, i.e. n_core >= max(5, 0.1 * batch). */
int foa_peer_counts(uint16_t n_core, int batch);
void foa_apply(foa_detector_t *d, const float *dmu, float dls);

/* Authenticated gossip frame, byte-identical to experiments/foa/gossip.py. */
void foa_frame_pack(uint8_t frame[FOA_FRAME_BYTES], uint8_t sender, uint32_t cycle, const float *dmu, float dls,
                    uint16_t n_core, const uint8_t key[32]);
uint8_t foa_frame_sender(const uint8_t *frame);
int foa_frame_verify(const uint8_t *frame, size_t len, const uint8_t key[32], uint32_t cycle,
                     float *dmu, float *dls, uint16_t *n_core);

#ifdef __cplusplus
}
#endif
#endif
