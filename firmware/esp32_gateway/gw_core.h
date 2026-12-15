/*
 * FOA on a gateway: per-device traffic statistics, a shared basis fitted on the gateway, one
 * detector per device and per rule, and the rules run side by side on the same traffic.
 * Portable C99. The same sources run on the ESP32 (esp32_gateway.ino), in the host emulator
 * (gw_host_test.c) and in the offline replay (gw_replay.c); the Arduino sketch only moves packets.
 *
 * Phases, with one sample per device every sample period (50 ms) and learning cycles of GW_BATCH
 * samples (10 s):
 *   enrol   (sketch) 2 min: boards heard in the first two minutes are enrolled by node id.
 *   warmup  GW_WARMUP_CYCLES cycles (10 min): statistics settle, nothing is kept.
 *   basis   GW_BASIS_CYCLES cycles (1 min): accumulate, per device, sums of the sign-log raw
 *           statistics and their squares; then standardise with the pooled within-device mean and
 *           spread and project with a fixed 16-D map that keeps every statistic (fit_basis).
 *   calib   GW_CAL_N = 400 projected samples, one every GW_CAL_STRIDE = 60 sample periods (3 s),
 *           so calibration spans 20 minutes; then each device's detector is calibrated. Without the
 *           heap for 400 samples per device it falls back to GW_BATCH samples (10 minutes); the
 *           sketch prints the count on the PHASE,calibration line and the replay follows it.
 *   learn   every cycle: for each rule and device, the alarm share of the batch under the current
 *           detector is logged, then the device proposes and the rule applies.
 * Learning therefore starts about 33 minutes after the gateway is reset (2 + 10 + 1 + 20).
 *
 * Rules, in this order (log names): static; auto (RTTAD-style: apply own proposal); gate
 * (alarm-rate switch-off: skip while the batch alarm share exceeds the device's gate threshold);
 * foa (FOA v2, tethered budgets, the other enrolled devices as peers); lone (FOA v2 with no peers:
 * K = 0 every cycle, only the residual budgets); foav1 (FOA v1, tether = 0, budgets growing with
 * age). Each FOA-type rule has its own foa_state_t per device. Peers abstain (M1): a peer's proposal
 * enters foa_step only if its n_core >= max(5, GW_BATCH/10) (foa_peer_counts), for foa and foav1.
 * Gate threshold: GW_GATE_INIT (5%) for the first GW_GATE_CYCLES (30) learning cycles, then
 * 5 x max(1%, the device's mean alarm share under the static rule over those cycles), fixed.
 * Every adaptive rule has the coverage floor (spread never below its calibrated value).
 *
 * Serial lines produced here (through gw_out): P and S trace lines (gw_trace = 1) and, through
 * gw_print_cycle, the GW, FOA, GATE and TIME lines of a learning cycle. Formats: gw_core.c.
 */
#ifndef GW_CORE_H
#define GW_CORE_H

#include <stdint.h>
#include "foa_core.h"
#include "foa_features.h"

#ifdef __cplusplus
extern "C" {
#endif

#ifndef GW_MAX_DEV
#define GW_MAX_DEV 5             /* device index = node id 0..GW_MAX_DEV-1; the cost benchmark builds with -DGW_MAX_DEV=20 */
#endif
#if GW_MAX_DEV > 32
#error "GW_MAX_DEV must be at most 32 (the enrolment mask is 32 bits)"
#endif
#define GW_RAW FEAT_N
#define GW_BATCH 200
#define GW_WARMUP_CYCLES 60      /* 10 min at 10 s cycles: the slowest statistic (lambda 0.01/s) reaches 98% */
#define GW_BASIS_CYCLES 6
#define GW_CAL_CYCLES 2          /* calibration keeps GW_CAL_N = GW_CAL_CYCLES*GW_BATCH samples ...  */
#define GW_CAL_N (GW_CAL_CYCLES * GW_BATCH)
#define GW_CAL_STRIDE 60         /* ... one every GW_CAL_STRIDE sample periods (3 s): 20 minutes      */
#define GW_GATE_CYCLES 30        /* gate: 5% for the first 30 learning cycles, then fixed per device */
#define GW_GATE_INIT 0.05f
#define GW_GATE_MULT 5.0f
#define GW_GATE_FLOOR 0.01f
#define GW_RULES 6
#define GW_FOA_RULES 3           /* foa, lone, foav1 */

enum { GW_STATIC = 0, GW_AUTO = 1, GW_GATE = 2, GW_FOA = 3, GW_LONE = 4, GW_FOAV1 = 5 };
extern const char *GW_RULE_NAME[GW_RULES];
/* Index of rule r among the FOA-type rules (into gw_t.st and gw_t.prm), or -1. */
extern const int8_t GW_FOA_INDEX[GW_RULES];
enum { GW_PHASE_WARMUP = -1, GW_PHASE_BASIS = 0, GW_PHASE_CALIB = 1, GW_PHASE_LEARN = 2 };

typedef struct {
    float alarm[GW_RULES][GW_MAX_DEV];      /* alarm share of this cycle's batch, before the update */
    float s_ratio[GW_RULES][GW_MAX_DEV];
    float R[GW_MAX_DEV], C[GW_MAX_DEV], lam[GW_MAX_DEV];   /* rule foa: FOA state, alarm radii */
    int peers[GW_MAX_DEV];                  /* rule foa: peers whose proposals entered (after M1) */
    int gate_set;                           /* 1 in the cycle the gate thresholds were fixed */
    uint32_t us_rule[GW_RULES];             /* time of each rule's step for all devices (0 without a clock) */
} gw_cycle_log_t;

typedef struct {
    int n_dev, phase, nb;
    uint32_t mask;                          /* bit k: node k enrolled */
    uint8_t on[GW_MAX_DEV];
    uint32_t cycle, t_learn;
    foa_feat_t feat[GW_MAX_DEV];
    /* basis */
    float *sum, *sxx;                       /* [dev][RAW] sums and sums of squares, basis phase only */
    int n_basis, n_warm, n_stride;
    float mean[GW_RAW], std[GW_RAW], W[GW_RAW * FOA_D];
    /* calibration and learning */
    int n_cal, cal_target;                  /* cal_target: GW_CAL_N, or GW_BATCH if the heap was short */
    float *buf[GW_MAX_DEV];                 /* per enrolled device: calibration samples, then the batch [GW_BATCH][D] */
    foa_detector_t det[GW_RULES][GW_MAX_DEV];
    foa_state_t st[GW_FOA_RULES][GW_MAX_DEV];
    foa_params_t prm[GW_FOA_RULES];         /* foa and lone: tether 1 (v2); foav1: tether 0 (v1) */
    float gate_thr[GW_MAX_DEV], gate_sum[GW_MAX_DEV];
} gw_t;

/* Optional microsecond clock (the sketch sets it to micros); used only to time each rule's step. */
extern uint32_t (*gw_clock_us)(void);
/* Line sink for everything gw_core prints (one line, no newline), or NULL for silence. */
extern void (*gw_out)(const char *line);
/* 1: gw_packet prints `P,<dev>,<dir>,<bytes>,<t_us>` and gw_sample `S,<t_us>` for the replay log. */
extern int gw_trace;

/* dev_mask: bit k set = node k enrolled (k < GW_MAX_DEV). Returns 0, or -1 if memory could not be
   allocated or no device is enrolled. */
int gw_init(gw_t *g, uint32_t dev_mask);
/* Releases everything gw_init and the phases allocated. */
void gw_free(gw_t *g);
/* One packet seen by the gateway: dir FEAT_OUT (sent by the device) or FEAT_IN (to the device),
   bytes on the wire (an integer, so the trace line is exact). Ignored for devices not enrolled. */
void gw_packet(gw_t *g, int dev, int dir, unsigned bytes, uint32_t t_us);
/* Called every sample period. Returns 1 when a learning cycle completed and *log was filled,
   2 when the basis was fitted, 3 when the detectors were calibrated, 4 when warm-up ended,
   otherwise 0 (-1 on a memory error). */
int gw_sample(gw_t *g, uint32_t t_us, gw_cycle_log_t *log);
/* Replay only: calibrate in batch (GW_BATCH samples), as a gateway that was short of heap did.
   Valid right after gw_sample returned 2; returns 0, or -1 if too late. */
int gw_cal_in_batch(gw_t *g);
/* Prints a completed cycle through gw_out: 6 GW lines, one FOA line per enrolled device, the GATE
   lines in the cycle the gate thresholds were fixed, and (with_time) the TIME line. */
void gw_print_cycle(const gw_t *g, const gw_cycle_log_t *L, int with_time, uint32_t free_heap);

#ifdef __cplusplus
}
#endif
#endif
