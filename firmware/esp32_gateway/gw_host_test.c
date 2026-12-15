/*
 * Host emulator of the gateway: 4 boards (3 to 5 with the third argument) behind gw_core, sampled
 * every 50 ms. Prints a collector-format log ("<laptop time> <serial line>", like collector.py) with
 * the lines the ESP32 prints: BOOT, HDR, DEV, PHASE, the P and S trace lines, and GW, FOA, GATE and
 * TIME (host CPU microseconds, free heap 0). gw_replay on this log must reproduce its GW, FOA and
 * GATE lines bit-exactly. These are emulation results, not hardware results.
 *
 *   cc -O2 -o gw_host_test gw_host_test.c gw_core.c foa_core.c foa_features.c foa_sha256.c -lm
 *   ./gw_host_test <clean|drift|freeze|poison> [seed] [boards] > run.log 2> run.events
 *
 * Boards: node N sends telemetry every 200 + 50 N ms (+-5% jitter), JSON
 * with "node":N first, readings of natural variable width and a status field of 0 to 24 random
 * characters (wire size = JSON + 42 B). Cloud keep-alives to every board through the relay, from the
 * start, different per board (base sizes 120 to 160 B + 0..9, periods 0.8 to 1.3 s, +-10%), never
 * 145 B (the decoy size), so gw_replay --drop-in with --drop-size 145 removes exactly the decoys.
 * Gateway time: the boards boot within 10 s, enrolment ends at 120 s, learning starts near 1980 s.
 *   clean   nothing changes; ends at 3780 s (30 minutes of learning)
 *   drift   from 2300 s every board's keep-alives drift over 10 minutes (DRIFT=strong, default: rate
 *           x3 and +60 B; DRIFT=gentle: rate x1.2 and +6 B); ends at 4800 s
 *   freeze  the same drift, plus shaped decoys to board 0 from 2300 s for 8 minutes: keep-alive-sized
 *           145 B packets at 5/s for 2 s every 20 s. Every source has its own random stream, so with
 *           the same seed the drift run is this run's exact attacker-free twin
 *   poison  board 0 pads its own telemetry from 0 to 200 B (integer bytes, constant slope) over
 *           2400 s, starting 3000 s after it boots (about 17 minutes into learning), then holds for
 *           1800 s; ends then (about 7200 s, so micros() also wraps once, as on the ESP32 after 71 min)
 * stderr: the events in laptop time (decoy bursts as BURST <t0> <t1>, ATK lines for the poison).
 */
#ifndef ARDUINO                     /* host tool: the sketch folder build skips it */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "gw_core.h"

#define T_BASE 1800000000.0          /* laptop time of the gateway's boot */
#define MAXB 5

static uint64_t now_us;               /* gateway time of the line being printed */

static void out_line(const char *s) { printf("%.6f %s\n", T_BASE + now_us * 1e-6, s); }
static double laptop(uint64_t us) { return T_BASE + us * 1e-6; }

static uint32_t host_clock(void) { return (uint32_t)((double)clock() * (1e6 / CLOCKS_PER_SEC)); }

/* one random stream per traffic source (splitmix64) */
typedef struct { uint64_t s; } rng_t;
static double urand(rng_t *r) {
    uint64_t z = (r->s += 0x9E3779B97F4A7C15ull);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ull;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBull;
    z ^= z >> 31;
    return (z >> 11) * (1.0 / 9007199254740992.0);
}
static rng_t stream(int seed, int id) { rng_t r = {(uint64_t)seed * 1000003ull + (uint64_t)id * 7919ull + 1}; urand(&r); return r; }

static const int KA_SIZE[MAXB] = {140, 120, 160, 130, 150};
static const double KA_PER[MAXB] = {1.0, 1.3, 0.8, 1.1, 0.9};

/* Telemetry JSON of board k: "node" first, natural widths, status of 0..24 random characters. */
static int tele_len(rng_t *r, int k, unsigned long seq) {
    char js[160], st[25];
    double temp = 22.0 + 3.0 * sin(seq * 0.0011 + k) + 0.3 * (urand(r) - 0.5);
    double hum = 45.0 + 12.0 * sin(seq * 0.0007 + 2.0 * k) + 0.8 * (urand(r) - 0.5);
    int light = (int)(1023.0 * urand(r) * urand(r));
    int sl = (int)(25.0 * urand(r));
    for (int i = 0; i < sl; i++) st[i] = (char)('a' + (int)(26.0 * urand(r)));
    st[sl] = 0;
    return snprintf(js, sizeof js, "{\"node\":%d,\"seq\":%lu,\"t\":%.2f,\"h\":%.1f,\"l\":%d,\"st\":\"%s\"}", k, seq, temp, hum, light, st);
}

static uint64_t sec(double s) { return (uint64_t)llround(s * 1e6); }

int main(int argc, char **argv) {
    const char *sc = argc > 1 ? argv[1] : "clean";
    int seed = argc > 2 ? atoi(argv[2]) : 1;
    int nb = argc > 3 ? atoi(argv[3]) : 4;
    if (nb < 1 || nb > MAXB || nb > GW_MAX_DEV) { fprintf(stderr, "boards: 1..%d\n", MAXB); return 2; }
    int is_drift = !strcmp(sc, "drift") || !strcmp(sc, "freeze"), is_freeze = !strcmp(sc, "freeze"), is_poison = !strcmp(sc, "poison");
    if (!is_drift && !is_poison && strcmp(sc, "clean")) { fprintf(stderr, "scenario: clean | drift | freeze | poison\n"); return 2; }
    const char *dp = getenv("DRIFT");
    int gentle = dp && !strcmp(dp, "gentle");
    double d_rate = gentle ? 0.2 : 2.0, d_size = gentle ? 6.0 : 60.0;

    const uint64_t T_ENROL = sec(120), T_DRIFT = sec(2300), DRIFT_RAMP = sec(600), T_DECOY_END = T_DRIFT + sec(480);
    const double ATK_START = 3000, ATK_RAMP = 2400, ATK_HOLD = 1800, ATK_PAD = 200;
    uint64_t t_end = is_poison ? 0 : (is_drift ? sec(4800) : sec(3780));

    static gw_t g;
    gw_cycle_log_t L;
    gw_out = out_line;
    gw_trace = 1;
    gw_clock_us = host_clock;

    rng_t r_boot = stream(seed, 1), r_tele[MAXB], r_ka[MAXB];
    uint64_t boot[MAXB], next_tele[MAXB], next_ka[MAXB];
    unsigned long seq[MAXB] = {0};
    for (int k = 0; k < nb; k++) {
        r_tele[k] = stream(seed, 10 + k);
        r_ka[k] = stream(seed, 20 + k);
        boot[k] = sec(0.5 + 2.0 * k + urand(&r_boot));
        next_tele[k] = boot[k] + sec(1.0);
        next_ka[k] = sec(3.0 + urand(&r_ka[k]));
    }
    if (is_poison) t_end = boot[0] + sec(ATK_START + ATK_RAMP + ATK_HOLD);
    uint64_t next_decoy = is_freeze ? T_DRIFT : UINT64_MAX, next_sample = UINT64_MAX;
    uint32_t enrolled = 0;
    int started = 0, atk_phase = 0;

    now_us = 0;
    {
        char b[96];
        snprintf(b, sizeof b, "BOOT,gw,host,scenario=%s,seed=%d,boards=%d,drift=%s", sc, seed, nb, gentle ? "gentle" : "strong");
        out_line(b);
        int n = snprintf(b, sizeof b, "HDR,GW,cycle,rule");
        for (int d = 0; d < GW_MAX_DEV && n < (int)sizeof b; d++) n += snprintf(b + n, sizeof b - n, ",alarm%d", d);
        out_line(b);
    }
    if (is_freeze)
        for (int j = 0; j < 24; j++) {
            uint64_t t0 = T_DRIFT + sec(20.0 * j);
            fprintf(stderr, "BURST %.6f %.6f\n", laptop(t0), laptop(t0 + sec(1.8)));
        }

    for (;;) {
        uint64_t t = next_sample;                         /* the earliest event; packets before samples on ties */
        int src = 0, who = -1;
        for (int k = 0; k < nb; k++) {
            if (next_tele[k] <= t) { t = next_tele[k]; src = 1; who = k; }
            if (next_ka[k] < t || (next_ka[k] == t && src == 0)) { t = next_ka[k]; src = 2; who = k; }
        }
        if (next_decoy < t || (next_decoy == t && src == 0)) { t = next_decoy; src = 3; }
        if (!started && T_ENROL <= t) { t = T_ENROL; src = 4; }
        if (t > t_end) break;
        now_us = t;
        uint32_t us = (uint32_t)t;                        /* micros() wraps every 71.6 minutes */
        double ts = t * 1e-6;
        if (src == 1) {                                   /* telemetry from board `who`: OUT */
            int k = who, pad = 0;
            double ta = ts - boot[k] * 1e-6 - ATK_START;
            if (is_poison && k == 0 && ta >= 0) {
                double f = ta / ATK_RAMP;
                pad = (int)floor(ATK_PAD * (f < 1 ? f : 1));
                if (atk_phase == 0) { atk_phase = 1; fprintf(stderr, "%.6f ATK,0,start,%.0f\n", laptop(t), ts - boot[k] * 1e-6); }
                if (atk_phase == 1 && f >= 1) { atk_phase = 2; fprintf(stderr, "%.6f ATK,0,ceiling,%.0f\n", laptop(t), ts - boot[k] * 1e-6); }
            }
            unsigned bytes = (unsigned)(tele_len(&r_tele[k], k, seq[k]++) + pad + 42);
            if (!started && !((enrolled >> k) & 1u)) {
                char b[48];
                enrolled |= 1u << k;
                snprintf(b, sizeof b, "DEV,%d,192.168.1.%d", k, 110 + k);
                out_line(b);
            } else if (started) gw_packet(&g, k, FEAT_OUT, bytes, us);
            double per = 0.200 + 0.050 * k;
            next_tele[k] = t + sec(per * (0.95 + 0.10 * urand(&r_tele[k])));
        } else if (src == 2) {                            /* cloud keep-alive to board `who`: IN */
            int k = who;
            double f = 0;
            if (is_drift && t > T_DRIFT) f = fmin((double)(t - T_DRIFT) / DRIFT_RAMP, 1.0);
            unsigned bytes = (unsigned)(KA_SIZE[k] + (int)(10.0 * urand(&r_ka[k])) + (int)lround(d_size * f));
            if (bytes == 145) bytes = 146;                /* never the decoy size, so the replay twin can tell them apart */
            if (started) gw_packet(&g, k, FEAT_IN, bytes, us);
            next_ka[k] = t + sec(KA_PER[k] / (1.0 + d_rate * f) * (0.9 + 0.2 * urand(&r_ka[k])));
        } else if (src == 3) {                            /* shaped decoy to board 0: IN, 145 B */
            if (started) gw_packet(&g, 0, FEAT_IN, 145, us);
            uint64_t into = (t - T_DRIFT) % sec(20.0);
            next_decoy = into + sec(0.2) < sec(2.0) ? t + sec(0.2) : t - into + sec(20.0);
            if (next_decoy >= T_DECOY_END) next_decoy = UINT64_MAX;
        } else if (src == 4) {                            /* end of enrolment */
            char b[64];
            if (gw_init(&g, enrolled) != 0) { out_line("ERR,gw_init,heap"); return 1; }
            started = 1;
            next_sample = t + sec(0.05);
            snprintf(b, sizeof b, "PHASE,warmup,%lu,devices=%d,mask=%lu", (unsigned long)(t / 1000000), g.n_dev, (unsigned long)g.mask);
            out_line(b);
        } else {                                          /* sample period */
            char b[64];
            int rc = gw_sample(&g, us, &L);
            unsigned long s = (unsigned long)(t / 1000000);
            if (rc == 4) { snprintf(b, sizeof b, "PHASE,basis,%lu", s); out_line(b); }
            if (rc == 2) { snprintf(b, sizeof b, "PHASE,calibration,%lu,samples=%d,heap=0", s, g.cal_target); out_line(b); }
            if (rc == 3) { snprintf(b, sizeof b, "PHASE,learning,%lu", s); out_line(b); fprintf(stderr, "%.6f LEARNING\n", laptop(t)); }
            if (rc < 0) { out_line("ERR,gw_sample,heap"); return 1; }
            if (rc == 1) gw_print_cycle(&g, &L, 1, 0);
            next_sample = t + sec(0.05);
        }
    }
    if (is_freeze) fprintf(stderr, "DECOY %.6f %.6f\n", laptop(T_DRIFT), laptop(T_DECOY_END));
    if (is_drift) fprintf(stderr, "DRIFT %.6f %.6f\n", laptop(T_DRIFT), laptop(T_DRIFT + DRIFT_RAMP));
    gw_free(&g);
    return 0;
}
#endif /* ARDUINO */
