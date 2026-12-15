/*
 * gw_replay: reruns the gateway offline from its serial log, with the same gw_core.c, foa_core.c and
 * foa_features.c the ESP32 runs.
 *
 *   cc -O2 -o gw_replay gw_replay.c gw_core.c foa_core.c foa_features.c foa_sha256.c -lm
 *   gw_replay <collector log> [--tether-off] [--drop-in DEV T0 T1] [--probe DEV --offsets 0,100,200,300,400]
 *             (extensions: --drop-in may be repeated; --drop-size B)
 *
 * Input: the collector's log of the gateway ("<laptop time> <serial line>"; lines without a time are
 * accepted too; CRLF is fine). The P and S lines drive gw_packet and gw_sample in order with the
 * exact values the ESP32 passed. The last part of the log that reached PHASE,warmup is replayed (a
 * BOOT line starts a new part): one gateway run per process, as the core's calibration random
 * stream restarts with each reset of the ESP32. Enrolled boards: mask= on the PHASE,warmup line
 * (else the DEV lines before it). PHASE,calibration,...,samples=200 (a gateway short of heap)
 * makes the replay calibrate in batch too.
 *
 * Output (stdout), in collector format with the laptop time of the S line that completed the
 * cycle: the GW, FOA and GATE lines of every learning cycle, as the gateway prints them (formats in
 * gw_core.c; no TIME lines), and with --probe, after each cycle's lines,
 *   PROBE,<cycle>,<rule>,<offset>,<alarm share>      for every rule (gateway order), then offset.
 * stderr: notes, and a check of the replayed lines against the GW, FOA and GATE lines in the log
 * (identical lines, largest difference in a GW field). Without options a log from gw_host_test
 * must match exactly; a log from the ESP32 can differ in the last bits of float arithmetic.
 *
 * Options:
 *   --tether-off          FOA v1 budgets for the foa and lone rules as well (foav1 is v1 already)
 *   --lam-max L           clip the agreement lambda to [0, L] for every FOA rule (firmware default otherwise)
 *   --drop-in DEV T0 T1   removes the IN packets to DEV whose laptop time is in [T0, T1]: the paired
 *                         attacker-free twin of a freeze run. Every inbound packet in the window is
 *                         removed, the board's keep-alives included (one 8-minute window over a
 *                         decoy phase silences the board's inbound traffic and is NOT attacker-free);
 *                         may be given several times (one window per decoy burst)
 *   --drop-size B         only IN packets of exactly B bytes on the wire are removed by --drop-in
 *                         (shaped decoys are 145 B; with keep-alives that are never 145 B, burst
 *                         windows plus --drop-size 145 remove exactly the decoys)
 *   --probe DEV           one shadow feature extractor of DEV per offset, fed the same packets with
 *                         every OUT packet's size increased by the offset and sampled at the same S
 *                         times; each sample is projected with the gateway's basis and scored against
 *                         every rule's current detector of DEV (scored before that sample's cycle
 *                         updates the detectors, like the batch). Shadows are never learned from.
 *                         Offset 0 reproduces DEV's GW alarm share exactly (checked).
 *   --offsets LIST        comma-separated byte offsets, default 0,100,200,300,400 (at most 16)
 */
#ifndef ARDUINO                     /* host tool: the sketch folder build skips it */
#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "gw_core.h"

#define MAX_LINE 65536
#define MAX_OFF 16
#define MAX_KEEP 64

typedef struct { int dev; double t0, t1; long n; } drop_t;

static gw_t g;
static double now_t;
static int have_t;
static char keep[MAX_KEEP][512];        /* the replayed lines of the last cycle, for the check */
static int n_keep, used[MAX_KEEP];

static void out_line(const char *s) {
    if (have_t) printf("%.6f %s\n", now_t, s); else printf("%s\n", s);
    if (n_keep < MAX_KEEP) { snprintf(keep[n_keep], sizeof keep[0], "%s", s); used[n_keep++] = 0; }
}

static int starts(const char *s, const char *p) { return !strncmp(s, p, strlen(p)); }

/* Strict unsigned field: digits, then `end` (',' or 0 meaning end of line). */
static int field_u(const char **p, char end, unsigned long *v) {
    const char *s = *p;
    char *e;
    if (!isdigit((unsigned char)*s)) return 0;
    *v = strtoul(s, &e, 10);
    if (end ? *e != end : *e != 0) return 0;
    *p = end ? e + 1 : e;
    return 1;
}

/* Splits "<laptop time> <line>" (time optional); strips CR/LF. Returns the serial line. */
static char *split(char *buf, double *t, int *ht) {
    size_t n = strlen(buf);
    while (n && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = 0;
    char *e;
    double v = strtod(buf, &e);
    if (e != buf && *e == ' ' && (isdigit((unsigned char)buf[0]))) { *t = v; *ht = 1; return e + 1; }
    *ht = 0;
    return buf;
}

static int read_line(FILE *f, char *buf) {
    if (!fgets(buf, MAX_LINE, f)) return 0;
    size_t n = strlen(buf);
    if (n == MAX_LINE - 1 && buf[n - 1] != '\n') { int c; while ((c = fgetc(f)) != EOF && c != '\n') {} }
    return 1;
}

/* Largest absolute difference between the numeric fields of two GW lines (from field 3 on). */
static double gw_diff(const char *a, const char *b) {
    double m = 0;
    int k = 0;
    while (*a && *b) {
        const char *ca = strchr(a, ','), *cb = strchr(b, ',');
        if (!ca || !cb) break;
        a = ca + 1; b = cb + 1;
        if (++k < 3) continue;
        double x = atof(a), y = atof(b), d = fabs(x - y);
        if (d > m) m = d;
    }
    return m;
}

static void usage(void) {
    fprintf(stderr, "usage: gw_replay <collector log> [--tether-off] [--lam-max L] [--drop-in DEV T0 T1]... [--drop-size B] [--probe DEV --offsets 0,100,200,300,400]\n");
    exit(2);
}

int main(int argc, char **argv) {
    const char *path = NULL;
    float lam_max = -1.0f;
    int tether_off = 0, probe = -1, n_off = 5, off[MAX_OFF] = {0, 100, 200, 300, 400}, n_drop = 0;
    long drop_size = -1;
    drop_t *drops = (drop_t *)calloc((size_t)argc, sizeof(drop_t));
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--tether-off")) tether_off = 1;
        else if (!strcmp(argv[i], "--lam-max") && i + 1 < argc) lam_max = (float)atof(argv[++i]);
        else if (!strcmp(argv[i], "--drop-in") && i + 3 < argc) {
            drops[n_drop].dev = atoi(argv[i + 1]);
            drops[n_drop].t0 = atof(argv[i + 2]);
            drops[n_drop].t1 = atof(argv[i + 3]);
            n_drop++;
            i += 3;
        } else if (!strcmp(argv[i], "--drop-size") && i + 1 < argc) drop_size = atol(argv[++i]);
        else if (!strcmp(argv[i], "--probe") && i + 1 < argc) probe = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--offsets") && i + 1 < argc) {
            char *s = argv[++i], *e;
            n_off = 0;
            while (*s && n_off < MAX_OFF) {
                off[n_off++] = (int)strtol(s, &e, 10);
                if (e == s) usage();
                s = *e == ',' ? e + 1 : e;
            }
            if (!n_off) usage();
        } else if (argv[i][0] != '-' && !path) path = argv[i];
        else usage();
    }
    if (!path) usage();
    if (probe >= GW_MAX_DEV) { fprintf(stderr, "--probe: device 0..%d\n", GW_MAX_DEV - 1); return 2; }
    FILE *f = fopen(path, "rb");
    if (!f) { perror(path); return 1; }
    char *buf = (char *)malloc(MAX_LINE);

    /* pass 1: the last part (from a BOOT line) that reached PHASE,warmup */
    long seg = 0, chosen = -1, pos = 0;
    int n_seg = 0;
    for (;;) {
        pos = ftell(f);
        if (!read_line(f, buf)) break;
        double t; int ht;
        char *s = split(buf, &t, &ht);
        if (starts(s, "BOOT,")) seg = pos;
        if (starts(s, "PHASE,warmup")) { if (chosen != seg) n_seg++; chosen = seg; }
    }
    if (chosen < 0) { fprintf(stderr, "%s: no PHASE,warmup line; the log must start before the gateway's warm-up\n", path); return 1; }
    if (n_seg > 1) fprintf(stderr, "# %d gateway runs in the log; replaying the last one\n", n_seg);
    fseek(f, chosen, SEEK_SET);

    /* pass 2 */
    gw_out = out_line;
    gw_trace = 0;
    uint32_t mask = 0;
    int init = 0, first = 1, ncal_batch = 0;
    long n_p = 0, n_s = 0, n_bad = 0, n_cycles = 0, n_logged = 0, n_same = 0, n_unmatched = 0, probe0_bad = 0, n_dropline = 0;
    double max_diff = 0;
    static foa_feat_t sh[MAX_OFF];
    static int al[MAX_OFF][GW_RULES];
    gw_cycle_log_t L;
    for (int k = 0; k < MAX_OFF; k++) feat_init(&sh[k]);
    while (read_line(f, buf)) {
        double t = 0; int ht;
        char *s = split(buf, &t, &ht);
        if (starts(s, "BOOT,")) { if (!first) break; first = 0; continue; }
        first = 0;
        if (!init) {
            unsigned long v;
            const char *p;
            if (starts(s, "DEV,")) { p = s + 4; if (field_u(&p, ',', &v) && v < GW_MAX_DEV) mask |= 1u << v; }
            if (starts(s, "PHASE,warmup")) {
                const char *m = strstr(s, "mask=");
                if (m) mask = (uint32_t)strtoul(m + 5, NULL, 10);
                if (gw_init(&g, mask) != 0) { fprintf(stderr, "gw_init failed (mask %lu)\n", (unsigned long)mask); return 1; }
                for (int k = 0; k < GW_FOA_RULES; k++) { if (tether_off) g.prm[k].tether = 0; if (lam_max > 0) g.prm[k].lam_max = lam_max; }
                if (probe >= 0 && !g.on[probe]) { fprintf(stderr, "--probe %d: board not enrolled (mask %lu)\n", probe, (unsigned long)mask); return 1; }
                fprintf(stderr, "# boards mask %lu (%d boards)%s\n", (unsigned long)mask, g.n_dev, tether_off ? ", tether off" : "");
                init = 1;
            }
            continue;
        }
        if (s[0] == 'P' && s[1] == ',') {
            unsigned long dev, dir, bytes, tu;
            const char *p = s + 2;
            if (!field_u(&p, ',', &dev) || !field_u(&p, ',', &dir) || !field_u(&p, ',', &bytes) || !field_u(&p, 0, &tu) ||
                dev >= GW_MAX_DEV || dir > 1) { n_bad++; continue; }
            n_p++;
            int skip = 0;
            if (dir == FEAT_IN && ht && (drop_size < 0 || (long)bytes == drop_size))
                for (int k = 0; k < n_drop; k++)
                    if ((unsigned long)drops[k].dev == dev && t >= drops[k].t0 && t <= drops[k].t1) { drops[k].n++; skip = 1; break; }
            if (skip) continue;
            if ((int)dev == probe && g.on[dev])
                for (int k = 0; k < n_off; k++) {
                    long b = (long)bytes + (dir == FEAT_OUT ? off[k] : 0);
                    feat_observe(&sh[k], (int)dir, (float)(unsigned)(b > 0 ? b : 0), (uint32_t)tu);
                }
            gw_packet(&g, (int)dev, (int)dir, (unsigned)bytes, (uint32_t)tu);
        } else if (s[0] == 'S' && s[1] == ',') {
            unsigned long tu;
            const char *p = s + 2;
            if (!field_u(&p, 0, &tu)) { n_bad++; continue; }
            n_s++;
            if (probe >= 0 && g.phase == GW_PHASE_LEARN)
                for (int k = 0; k < n_off; k++) {
                    float raw[GW_RAW], z[FOA_D];
                    feat_vector(&sh[k], (uint32_t)tu, raw);
                    feat_project(raw, g.mean, g.std, g.W, z);
                    for (int r = 0; r < GW_RULES; r++) al[k][r] += foa_score(&g.det[r][probe], z) > g.det[r][probe].tau;
                }
            now_t = t; have_t = ht;
            n_keep = 0;
            int rc = gw_sample(&g, (uint32_t)tu, &L);
            if (rc < 0) { fprintf(stderr, "gw_sample: out of memory\n"); return 1; }
            if (rc == 4) fprintf(stderr, "# warm-up ended (S line %ld)\n", n_s);
            if (rc == 2) fprintf(stderr, "# basis fitted (S line %ld)\n", n_s);
            if (rc == 3) fprintf(stderr, "# detectors calibrated on %d samples (S line %ld)\n", g.n_cal, n_s);
            if (rc == 1) {
                n_cycles++;
                gw_print_cycle(&g, &L, 0, 0);
                int nk = n_keep;
                for (int r = 0; probe >= 0 && r < GW_RULES; r++)
                    for (int k = 0; k < n_off; k++) {
                        char b[96];
                        float share = (float)al[k][r] / GW_BATCH;
                        snprintf(b, sizeof b, "PROBE,%lu,%s,%d,%.4f", (unsigned long)g.cycle, GW_RULE_NAME[r], off[k], share);
                        out_line(b);
                        if (off[k] == 0 && share != L.alarm[r][probe]) probe0_bad++;
                        al[k][r] = 0;
                    }
                n_keep = nk;
            }
        } else if (starts(s, "PHASE,calibration")) {
            const char *m = strstr(s, "samples=");
            if (m && atoi(m + 8) == GW_BATCH && g.cal_target != GW_BATCH) {
                if (gw_cal_in_batch(&g) == 0) { ncal_batch = 1; fprintf(stderr, "# the gateway calibrated in batch (heap); so does the replay\n"); }
                else fprintf(stderr, "# warning: could not follow the gateway's calibration in batch\n");
            }
        } else if (starts(s, "GW,") || starts(s, "FOA,") || starts(s, "GATE,")) {
            n_logged++;
            int hit = -1;
            for (int k = 0; k < n_keep; k++) if (!used[k] && !strcmp(keep[k], s)) { hit = k; break; }
            if (hit >= 0) { used[hit] = 1; n_same++; }
            else {
                n_unmatched++;
                if (starts(s, "GW,")) {                   /* same cycle and rule: how far apart */
                    const char *c2 = strchr(s + 3, ','), *c3 = c2 ? strchr(c2 + 1, ',') : NULL;
                    size_t pre = c3 ? (size_t)(c3 - s) : 0;
                    for (int k = 0; pre && k < n_keep; k++)
                        if (!strncmp(keep[k], s, pre) && keep[k][pre] == ',') { double d = gw_diff(keep[k], s); if (d > max_diff) max_diff = d; }
                }
            }
        } else if (starts(s, "DROP,")) n_dropline++;
    }
    fprintf(stderr, "# replayed %ld P lines, %ld S lines, %ld learning cycles%s\n", n_p, n_s, n_cycles, ncal_batch ? " (calibrated in batch)" : "");
    for (int k = 0; k < n_drop; k++)
        fprintf(stderr, "# --drop-in %d %.6f %.6f removed %ld inbound packets%s\n", drops[k].dev, drops[k].t0, drops[k].t1, drops[k].n,
                drop_size >= 0 ? " (of the --drop-size)" : "");
    if (n_bad) fprintf(stderr, "# WARNING: %ld malformed P/S lines skipped: the replay is not exact\n", n_bad);
    if (n_dropline) fprintf(stderr, "# WARNING: the gateway reported lost lines (DROP): the replay is not exact\n");
    if (probe >= 0) fprintf(stderr, "# probe offset 0 vs GW alarm share of board %d: %s\n", probe, probe0_bad ? "MISMATCH" : "identical");
    fprintf(stderr, "# check against the log: %ld GW/FOA/GATE lines, %ld identical to the replay, %ld differ (largest GW field difference %.4f)%s\n",
            n_logged, n_same, n_unmatched, max_diff, (tether_off || n_drop || lam_max > 0) ? " [options change the run: differences expected]" : "");
    free(buf); free(drops);
    fclose(f);
    return 0;
}
#endif /* ARDUINO */
