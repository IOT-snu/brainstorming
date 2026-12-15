/*
 * FOA gateway on one ESP32 (ma'am's point 8): the ESP8266 boards are the devices.
 *
 * The ESP32 runs the Wi-Fi network the boards join (same SSID and password, gw_secrets.h) and takes
 * the collector address they send telemetry to (COLLECTOR_IP), so every packet a board sends ends
 * at the gateway. Boards are enrolled by node id: the telemetry JSON carries "node":N, and board N
 * is device N (0..GW_MAX_DEV-1) whatever order it is heard in; only boards heard in the first two
 * minutes are enrolled. Traffic TO board N goes through the gateway too: the laptop sends it to the
 * gateway's relay port 6000 + N, and the gateway forwards it to the board, like a home router
 * forwarding a port. The gateway keeps Kitsune-style statistics for each board (packets it sends,
 * packets it receives) and runs six rules side by side on the same traffic: static, auto
 * (RTTAD-style), gate (alarm-rate switch-off), foa (FOA v2), lone (FOA v2 without peers) and foav1
 * (FOA v1), all with the coverage floor (gw_core.c).
 *
 * Timeline after a reset: enrolment 2 min, warm-up 10 min, basis 1 min, calibration 20 min (400
 * samples, one every 3 s): learning starts about 33 minutes after the reset, then one learning
 * cycle every 10 s (200 samples of 50 ms).
 *
 * Serial at 921600 baud (collector.py --baud 921600), one line each:
 *   P,<dev>,<dir 0=out 1=in>,<bytes>,<t_us>   every packet counted for an enrolled board
 *   S,<t_us>                                  every sample period (50 ms)
 *       t_us is the exact micros() value passed to gw_packet / gw_sample: gw_replay.c reruns the
 *       gateway offline from these lines (twins, probes, rule variants)
 *   GW,<cycle>,<rule>,<a0>,...,<a4>,<s0>,...,<s4>   per learning cycle and rule (static, auto, gate,
 *       foa, lone, foav1): alarm share of the batch before the update, spread ratio s/s0; -1 for
 *       boards not enrolled
 *   FOA,<cycle>,<dev>,<R>,<C>,<lambda>,<peers>  rule foa, per board: |R|/rho, |C|/rho, agreement,
 *       peers whose proposals entered (after M1)
 *   GATE,<dev>,<threshold>                    once per board, after learning cycle 30
 *   TIME,<cycle>,<us static>,<us auto>,<us gate>,<us foa>,<us lone>,<us foav1>,<free heap>
 *       time of each rule's step for all boards in that cycle, measured on the ESP32 with micros()
 *   DEV,<N>,<ip>                              board N enrolled (printed again if its address changes)
 *   PHASE,warmup,<s>,devices=<n>,mask=<m>   PHASE,basis,<s>   PHASE,calibration,<s>,samples=<n>,heap=<b>
 *   PHASE,learning,<s>                        <s> = seconds since boot; samples=200 means the heap was
 *       short and the detectors calibrate on one batch (10 minutes) instead of 400 samples
 *   DROP,<n>                                  lines lost so far. Serial writes block when the 4 KB
 *       transmit buffer is full, so this should never appear; P and S lines are never skipped.
 *   BOOT,gw,...  HDR,...  ERR,...
 * Output rate: about 40 lines/s (1 KB/s) in normal traffic, about 5 KB/s during a 200 packets/s
 * flood; the link carries 92 KB/s.
 *
 * Cost benchmark (ma'am's experiment 5): build with
 *   --build-property "build.extra_flags=-DGW_BENCH=1 -DGW_MAX_DEV=20"
 * No Wi-Fi; dummy devices with telemetry-like traffic in virtual time, 3, 5, 10 and 20 devices. Prints
 *   BENCH,<devices>,<free heap before>,<after init>,<lowest>,<bytes per device>,<us per sample, all
 *   devices>,<us per learning cycle per rule: static,auto,gate,foa,lone,foav1>,<calibration in batch 0/1>
 *
 * Build (ESP32 Arduino core 3.x):
 *   arduino-cli compile --fqbn esp32:esp32:esp32 firmware/esp32_gateway
 * See gw_runbook.md for the experiments.
 */
#include <WiFi.h>
#include <WiFiUdp.h>
#include <stdarg.h>

#undef B0   /* Arduino's binary.h defines B0; it is a budget field name in foa_core.h */
#include "gw_core.h"

#define BAUD 921600
#define TX_BUFFER 4096            /* serial transmit ring: absorbs a cycle's lines without stalling the loop */

static uint32_t n_drop = 0;                /* lines whose write came back short */

static void out_line(const char *s) {     /* gw_out: one line; blocks (never drops) when the ring is full */
    size_t n = strlen(s);
    if (Serial.write((const uint8_t *)s, n) != n || Serial.write('\n') != 1) n_drop++;
}

static void outf(const char *fmt, ...) {
    char b[192];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(b, sizeof b, fmt, ap);
    va_end(ap);
    out_line(b);
}

static uint32_t clock_us(void) { return micros(); }
static gw_t gw;

#ifdef GW_BENCH
static void bench(int n) {
    gw_free(&gw);
    uint32_t h0 = ESP.getFreeHeap();
    if (gw_init(&gw, n >= 32 ? 0xFFFFFFFFu : (1u << n) - 1u) != 0) {
        outf("BENCH,%d,init_failed,heap=%u", n, (unsigned)h0);
        gw_free(&gw);
        return;
    }
    uint32_t h1 = ESP.getFreeHeap(), hmin = h1;
    uint32_t t = 0, next_tx[GW_MAX_DEV], next_in[GW_MAX_DEV];
    for (int d = 0; d < n; d++) { next_tx[d] = 7919u * d % 200000u; next_in[d] = 104729u * d % 1000000u; }
    uint64_t s_samp = 0, s_rule[GW_RULES] = {0};
    uint32_t n_samp = 0, cycles = 0, it = 0;
    gw_cycle_log_t L;
    while (cycles < 30) {
        t += 50000;                                   /* virtual 50 ms sample period */
        for (int d = 0; d < n; d++) {
            while (next_tx[d] <= t) {                 /* telemetry: 200 + 50 (d % 5) ms, 100..124 B */
                gw_packet(&gw, d, FEAT_OUT, 100 + esp_random() % 25, next_tx[d]);
                next_tx[d] += 200000 + 50000 * (d % 5) + esp_random() % 20000;
            }
            while (next_in[d] <= t) { gw_packet(&gw, d, FEAT_IN, 140 + esp_random() % 10, next_in[d]); next_in[d] += 900000 + esp_random() % 200000; }
        }
        bool learning = gw.phase == GW_PHASE_LEARN;
        uint32_t a = micros();
        int rc = gw_sample(&gw, t, &L);
        uint32_t dt = micros() - a;
        if (rc < 0) { outf("BENCH,%d,out_of_memory", n); break; }
        if (learning && rc == 1) { cycles++; for (int r = 0; r < GW_RULES; r++) s_rule[r] += L.us_rule[r]; }
        else if (learning) { s_samp += dt; n_samp++; }
        uint32_t h = ESP.getFreeHeap(); if (h < hmin) hmin = h;
        if ((++it & 255) == 0) delay(1);              /* let the idle task feed the watchdog */
    }
    if (cycles)
        outf("BENCH,%d,%u,%u,%u,%u,%.0f,%.0f,%.0f,%.0f,%.0f,%.0f,%.0f,%d", n, (unsigned)h0, (unsigned)h1, (unsigned)hmin,
             (unsigned)((h0 - hmin) / n), n_samp ? (double)s_samp / n_samp : 0.0, (double)s_rule[0] / cycles,
             (double)s_rule[1] / cycles, (double)s_rule[2] / cycles, (double)s_rule[3] / cycles, (double)s_rule[4] / cycles,
             (double)s_rule[5] / cycles, gw.cal_target == GW_BATCH);
    gw_free(&gw);
}

void setup() {
    Serial.setTxBufferSize(TX_BUFFER);
    Serial.begin(BAUD);
    delay(2000);
    gw_clock_us = clock_us;
    gw_out = NULL;                                    /* no P/S trace while benchmarking */
    outf("BOOT,bench,max_dev=%d,heap=%u,cpu_mhz=%u", GW_MAX_DEV, (unsigned)ESP.getFreeHeap(), (unsigned)getCpuFrequencyMhz());
    out_line("HDR,BENCH,devices,heap_before,heap_after_init,heap_lowest,bytes_per_device,us_per_sample,"
             "us_static,us_auto,us_gate,us_foa,us_lone,us_foav1,cal_in_batch");
    const int N[] = {3, 5, 10, 20};
    for (int k = 0; k < 4; k++) if (N[k] <= GW_MAX_DEV) for (int rep = 0; rep < 3; rep++) bench(N[k]);
    out_line("BENCH,done");
}

void loop() { delay(1000); }
#else
#include "gw_secrets.h"           /* AP_SSID, AP_PASS, AP_CHANNEL: copy gw_secrets.example.h; never commit the real one */

#define COLLECTOR_PORT 5005       /* boards send telemetry here (firmware/esp8266_foa/foa_config.h) */
#define NODE_PORT 5006            /* boards listen here */
#define RELAY_PORT0 6000          /* laptop -> gateway:6000+N -> board N */
#define SAMPLE_MS 50
#define ENROL_MS 120000           /* boards heard in the first two minutes are enrolled; later ones are not */
#define PKTS_PER_LOOP 8           /* datagrams taken from each socket per loop pass */

static const IPAddress GW_IP(192, 168, 1, 100);      /* = COLLECTOR_IP of the board firmware */
static const IPAddress GW_MASK(255, 255, 255, 0);
static const IPAddress DHCP_START(192, 168, 1, 110);

static WiFiUDP tele, relay[GW_MAX_DEV];
static IPAddress dev_ip[GW_MAX_DEV];
static uint32_t enrolled = 0;     /* bit N: board N enrolled */
static bool started = false;
static uint8_t buf[1500];

static void halt(void) { for (;;) delay(1000); }

/* Node id from the telemetry JSON: "node":N (spaces allowed around the colon); -1 if absent. */
static int node_id(const uint8_t *p, int n) {
    for (int i = 0; i + 6 < n; i++) {
        if (memcmp(p + i, "\"node\"", 6)) continue;
        int j = i + 6, v = 0, digits = 0;
        while (j < n && p[j] == ' ') j++;
        if (j >= n || p[j] != ':') continue;
        for (j++; j < n && p[j] == ' '; j++) {}
        while (j < n && p[j] >= '0' && p[j] <= '9' && digits < 4) { v = v * 10 + (p[j] - '0'); j++; digits++; }
        return digits ? v : -1;
    }
    return -1;
}

/* The board a telemetry datagram belongs to: its node id (enrolling it during the first two
   minutes); a datagram without an id counts for the enrolled board at that address, if any. */
static int board_of(const uint8_t *p, int n, IPAddress ip) {
    int k = node_id(p, n);
    if (k >= GW_MAX_DEV) return -1;
    if (k < 0) {
        for (int j = 0; j < GW_MAX_DEV; j++) if (((enrolled >> j) & 1u) && dev_ip[j] == ip) return j;
        return -1;
    }
    if ((enrolled >> k) & 1u) {
        if (dev_ip[k] != ip) { dev_ip[k] = ip; outf("DEV,%d,%s", k, ip.toString().c_str()); }   /* new address */
        return k;
    }
    if (!started && millis() < ENROL_MS) {
        enrolled |= 1u << k;
        dev_ip[k] = ip;
        outf("DEV,%d,%s", k, ip.toString().c_str());
        return k;
    }
    return -1;                    /* heard too late: not enrolled, counted nowhere */
}

void setup() {
    Serial.setTxBufferSize(TX_BUFFER);
    Serial.begin(BAUD);
    delay(300);
    gw_clock_us = clock_us;
    gw_out = out_line;
    gw_trace = 1;                 /* P and S lines for the replay */
    WiFi.mode(WIFI_AP);
    WiFi.softAPConfig(GW_IP, GW_IP, GW_MASK, DHCP_START);
    WiFi.softAP(AP_SSID, AP_PASS, AP_CHANNEL);
    WiFi.setSleep(false);
    tele.begin(COLLECTOR_PORT);
    for (int k = 0; k < GW_MAX_DEV; k++) relay[k].begin(RELAY_PORT0 + k);
    outf("BOOT,gw,ip=%s,heap=%u,baud=%d,max_dev=%d", WiFi.softAPIP().toString().c_str(), (unsigned)ESP.getFreeHeap(), BAUD, GW_MAX_DEV);
    char h[48 + 16 * GW_MAX_DEV];
    int n = snprintf(h, sizeof h, "HDR,GW,cycle,rule");
    for (int d = 0; d < GW_MAX_DEV; d++) n += snprintf(h + n, sizeof h - n, ",alarm%d", d);
    for (int d = 0; d < GW_MAX_DEV; d++) n += snprintf(h + n, sizeof h - n, ",s%d", d);
    out_line(h);
    out_line("HDR,TIME,cycle,us_static,us_auto,us_gate,us_foa,us_lone,us_foav1,free_heap");
}

void loop() {
    static uint32_t next_sample = 0;
    uint32_t now = millis();
    for (int i = 0; i < PKTS_PER_LOOP; i++) {              /* a board's own traffic: OUT */
        int len = tele.parsePacket();
        if (len <= 0) break;
        int n = tele.read(buf, sizeof buf);
        int k = board_of(buf, n > 0 ? n : 0, tele.remoteIP());
        if (k >= 0 && started) gw_packet(&gw, k, FEAT_OUT, (unsigned)(len + 42), micros());
    }
    for (int k = 0; k < GW_MAX_DEV; k++)                   /* traffic to board k: IN, forwarded */
        for (int i = 0; i < PKTS_PER_LOOP; i++) {
            int len = relay[k].parsePacket();
            if (len <= 0) break;
            int n = relay[k].read(buf, sizeof buf);
            if (!((enrolled >> k) & 1u) || n <= 0) continue;   /* no such board: dropped */
            if (started) gw_packet(&gw, k, FEAT_IN, (unsigned)(len + 42), micros());
            tele.beginPacket(dev_ip[k], NODE_PORT);
            tele.write(buf, n);
            tele.endPacket();
        }
    if (!started && now >= ENROL_MS) {
        if (!enrolled) { out_line("ERR,no_devices,power the boards and reset the gateway"); halt(); }
        if (gw_init(&gw, enrolled) != 0) { out_line("ERR,gw_init,heap"); halt(); }
        started = true;
        next_sample = now + SAMPLE_MS;
        outf("PHASE,warmup,%lu,devices=%d,mask=%lu", (unsigned long)(now / 1000), gw.n_dev, (unsigned long)gw.mask);
    }
    if (started && (int32_t)(now - next_sample) >= 0) {
        next_sample += SAMPLE_MS;                          /* fixed 20 Hz schedule; resync if far behind */
        if ((int32_t)(now - next_sample) > 10 * SAMPLE_MS) next_sample = now + SAMPLE_MS;
        gw_cycle_log_t L;
        int rc = gw_sample(&gw, micros(), &L);
        if (rc == 4) outf("PHASE,basis,%lu", (unsigned long)(now / 1000));
        if (rc == 2) outf("PHASE,calibration,%lu,samples=%d,heap=%u", (unsigned long)(now / 1000), gw.cal_target, (unsigned)ESP.getFreeHeap());
        if (rc == 3) outf("PHASE,learning,%lu", (unsigned long)(now / 1000));
        if (rc < 0) { out_line("ERR,gw_sample,heap"); halt(); }
        if (rc == 1) gw_print_cycle(&gw, &L, 1, ESP.getFreeHeap());
    }
    static uint32_t n_drop_said = 0;
    if (n_drop != n_drop_said) { n_drop_said = n_drop; outf("DROP,%lu", (unsigned long)n_drop); }
    delay(1);
}
#endif
