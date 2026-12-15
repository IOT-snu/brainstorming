/*
 * FOA node firmware for ESP8266 (NodeMCU / Wemos D1 mini), Arduino core esp8266 3.x.
 * One firmware for all five boards; only NODE_ID differs. Each board detects what is attached:
 *   INA226 (I2C 0x40-0x4F, auto-detected) -> also acts as the energy monitor, printing PWR lines about 25 times a second
 *   SSD1306 OLED (I2C 0x3C) -> live status screen
 *   DHT22 on D5        -> real temperature and humidity in the telemetry (dummy values if absent)
 *   LEDs on D6 (red) and D7 (green) -> red while the last batch raised alarms, green otherwise
 *
 * Wiring (NodeMCU pin names): I2C SDA = D2 (GPIO4), SCL = D1 (GPIO5); DHT22 data = D5 (GPIO14);
 * red LED = D6 (GPIO12), green LED = D7 (GPIO13), each through a 220 ohm resistor to GND.
 *
 * Telemetry (testbed v2): one UDP JSON packet to COLLECTOR_IP:COLLECTOR_PORT every 200 + 50*NODE_ID ms
 * (+-5% jitter), "node":N first (the ESP32 gateway enrols the board by it), then readings with their
 * natural widths and a status field of 0 to 24 random characters, so packet sizes vary like a real device's.
 *
 * Every cycle: sample traffic features, propose an update, broadcast a 92-byte HMAC frame over
 * ESP-NOW, collect peers' frames (peers with too few core samples abstain, method v2 M1), apply the
 * FOA step, print one CSV line ("FOA,...") over Serial.
 *
 * Build:  arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 --build-property "build.extra_flags=-DNODE_ID=0" firmware/esp8266_foa
 * Attack build (the infected device of experiment 2, see attack_step below):
 *         --build-property "build.extra_flags=-DNODE_ID=0 -DATTACK_BOARD=1"
 */
#include <ESP8266WiFi.h>
#include <WiFiUdp.h>
#include <espnow.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <DHT.h>

#undef B0   /* Arduino's binary.h defines B0; it is a budget field name in foa_core.h */
extern "C" {
#include "foa_core.h"
#include "foa_features.h"
}
#include "foa_config.h"
#ifndef S_FLOOR
#define S_FLOOR 1.0f        /* coverage floor; build with -DS_FLOOR=0.0f to reproduce the collapse */
#endif
#ifndef WARMUP_MS
#define WARMUP_MS 180000     /* let the slow traffic statistics settle before calibrating */
#endif
#ifndef CAL_EVERY
#define CAL_EVERY 10         /* keep every 10th sample, so calibration spans 150 s */
#endif
#ifndef CAL_ROTATE
#define CAL_ROTATE 0         /* 1: keep samples at gaps 9,9,9,13 (mean 10) so the stride cannot alias the 200 ms telemetry */
#endif

/* Trial settings, sent by the laptop over Serial before calibration ends (firmware/laptop/foa_trials.py):
     RULE=foa      FOA (default)
     RULE=lone     lone device: apply the board's own proposal in full, coverage floor kept, peers ignored
     RULE=nopeers  budget only: FOA step with peers ignored (common part zero, residual budget kept)
     RULE=static   never learn (still scores and gossips)
     RULE=ciota    CIoTA baseline: geometric median of own + same-model peers' proposals, applied in
                   full with no poisoning model; falls back to the board's own update below a quorum of 3
     BAD=1         also broadcast, each cycle, forged frames (wrong key) in the other boards' names and one replayed old peer frame
   Settings lock when calibration finishes, so a run never changes rule midway. */
enum { RULE_FOA = 0, RULE_LONE = 1, RULE_NOPEERS = 2, RULE_STATIC = 3, RULE_CIOTA = 4 };
static const char *RULE_NAME[] = {"foa", "lone", "nopeers", "static", "ciota"};
#define RULE_COUNT 5
static int rule = RULE_FOA;
static bool bad_frames = false;
static float lone_ls = 0.0f;          /* lone rule: cumulative log-spread change, for the floor */
static uint8_t last_peer_frame[FOA_FRAME_BYTES];
static bool have_peer_frame = false;

#define PIN_DHT 14      /* D5 */
#define PIN_RED 12      /* D6 */
#define PIN_GREEN 13    /* D7 */
static uint8_t INA_ADDR = 0x40;   /* found at boot: any address 0x40-0x4F answering with TI's ID */
#define OLED_ADDR 0x3C
#define R_SHUNT 0.1f    /* "R100" on the CJMCU-226 board */

/* Freshness: boards boot at different times, so their cycle counters differ. A frame is fresh if its
   cycle number is higher than the last one accepted from that sender (blocks replays); a sender that
   has been silent for PEER_RESET_MS may restart from a lower number (it rebooted). */
#define PEER_RESET_MS 60000
static uint32_t peer_cycle[N_NODES], peer_ms[N_NODES];
static bool peer_known[N_NODES];

static foa_detector_t det;
static foa_state_t st;
static foa_params_t prm;
static foa_feat_t fx;
static WiFiUDP udp;
static Adafruit_SSD1306 oled(128, 64, &Wire, -1);
static DHT dht(PIN_DHT, DHT22);
static bool has_oled = false, has_ina = false, has_dht = false;
static float temp_c = 22.0f, hum = 45.0f;

static float batch[BATCH * FOA_D];
static float *calbuf = nullptr, *scratch = nullptr;
static int nb = 0, ncal = 0, cal_target = CAL_CYCLES * BATCH;
static bool calibrated = false;
static uint32_t cycle = 0, t_join = 0;
static float last_alarm = 0.0f;
static int last_peers = 0;

/* ESP-NOW receive callback runs in the system context: copy into a ring, verify in loop(). */
#define RING 16
static uint8_t ring[RING][FOA_FRAME_BYTES];
static volatile int ring_head = 0, ring_tail = 0;
static uint8_t BROADCAST[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

static void on_recv(uint8_t *mac, uint8_t *data, uint8_t len) {
    (void)mac;
    if (len != FOA_FRAME_BYTES) return;
    int nxt = (ring_head + 1) % RING;
    if (nxt != ring_tail) { memcpy(ring[ring_head], data, FOA_FRAME_BYTES); ring_head = nxt; }
}

static bool ring_pop(uint8_t *out) {
    bool ok = false;
    noInterrupts();
    if (ring_tail != ring_head) { memcpy(out, ring[ring_tail], FOA_FRAME_BYTES); ring_tail = (ring_tail + 1) % RING; ok = true; }
    interrupts();
    return ok;
}

/* ---------------------------------------------------------------- INA226 energy monitor */
static bool i2c_present(uint8_t addr) { Wire.beginTransmission(addr); return Wire.endTransmission() == 0; }

static void ina_write(uint8_t reg, uint16_t v) {
    Wire.beginTransmission(INA_ADDR); Wire.write(reg); Wire.write(v >> 8); Wire.write(v & 0xFF); Wire.endTransmission();
}

static uint16_t ina_read(uint8_t reg) {
    Wire.beginTransmission(INA_ADDR); Wire.write(reg); Wire.endTransmission(false);
    Wire.requestFrom(INA_ADDR, 2);
    uint16_t hi = Wire.read(), lo = Wire.read();
    return (hi << 8) | lo;
}

static void ina_setup() {
    bool ok = false;
    for (uint8_t a = 0x40; a <= 0x4F && !ok; a++) {
        INA_ADDR = a;
        ok = i2c_present(a) && ina_read(0xFE) == 0x5449;   /* manufacturer ID "TI" */
    }
    if (!ok) return;
    /* averages 16, bus and shunt conversion 1.1 ms each, continuous: one result every ~35 ms */
    ina_write(0x00, 0x4527);
    has_ina = true;
}

static void ina_sample() {
    float shunt_uV = (int16_t)ina_read(0x01) * 2.5f;      /* LSB 2.5 uV */
    float bus_mV = ina_read(0x02) * 1.25f;                /* LSB 1.25 mV */
    float mA = shunt_uV / 1000.0f / R_SHUNT;
    Serial.printf("PWR,%lu,%.0f,%.0f,%.2f,%.1f\n", (unsigned long)micros(), bus_mV, shunt_uV, mA, mA * bus_mV / 1000.0f);
}

/* ---------------------------------------------------------------- display and LEDs */
static void progress() {          /* one line every 10 s until calibration is done */
    static uint32_t last = 0;
    if (calibrated || millis() - last < 10000) return;
    last = millis();
    if (millis() < WARMUP_MS) Serial.printf("WARMUP,%lu s left\n", (unsigned long)((WARMUP_MS - millis()) / 1000));
    else Serial.printf("CALIBRATING,%d/%d\n", ncal, cal_target);
}

static void show() {
    bool alarm = last_alarm > 0.05f;
    digitalWrite(PIN_RED, alarm ? HIGH : LOW);
    digitalWrite(PIN_GREEN, alarm ? LOW : HIGH);
    if (!has_oled) return;
    oled.clearDisplay();
    oled.setTextSize(1); oled.setTextColor(SSD1306_WHITE); oled.setCursor(0, 0);
    oled.printf("FOA node %d  cyc %lu\n", NODE_ID, (unsigned long)cycle);
    if (!calibrated && millis() < WARMUP_MS) {
        oled.printf("\nWarming up...\n%lu s left\n", (unsigned long)((WARMUP_MS - millis()) / 1000));
    } else if (!calibrated) {
        oled.printf("\nCalibrating...\n%d / %d samples\n", ncal, cal_target);
    } else {
        float R = 0, C = 0;
        for (int i = 0; i < FOA_D; i++) { R += st.R[i] * st.R[i]; C += st.C[i] * st.C[i]; }
        float rho = det.tau * det.s0;
        oled.printf("peers %d  %.1fC %.0f%%\n", last_peers, temp_c, hum);
        oled.setTextSize(2); oled.setCursor(0, 20);
        oled.print(alarm ? "ALARM" : "normal");
        oled.setTextSize(1); oled.setCursor(0, 40);
        oled.printf("alarms %.1f%%\n", 100.0f * last_alarm);
        oled.printf("C %.2f R %.2f lam %.2f\n", sqrtf(C) / rho, sqrtf(R) / rho, st.lam);
    }
    oled.display();
}

/* ---------------------------------------------------------------- traffic and learning */
static void read_commands() {           /* "RULE=lone", "BAD=1"; accepted only before calibration ends */
    static char line[32];
    static int n = 0;
    while (Serial.available()) {
        char ch = (char)Serial.read();
        if (ch != '\n' && ch != '\r') { if (n < (int)sizeof line - 1) line[n++] = ch; continue; }
        line[n] = 0;
        if (n == 0) continue;
        n = 0;
        if (calibrated) { Serial.printf("CFG,%d,locked,%s\n", NODE_ID, line); continue; }
        if (!strncmp(line, "RULE=", 5)) {
            for (int r = 0; r < RULE_COUNT; r++) if (!strcmp(line + 5, RULE_NAME[r])) rule = r;
        } else if (!strncmp(line, "BAD=", 4)) {
            bad_frames = line[4] == '1';
        }
        Serial.printf("CFG,%d,rule=%s,bad=%d,cal_rotate=%d\n", NODE_ID, RULE_NAME[rule], bad_frames, CAL_ROTATE);
    }
}

/* ---------------------------------------------------------------- self-poisoning (infected-device test)
 * Built only with -DATTACK_BOARD=1; the normal build contains none of this. The board plays a hacked
 * device that leaks a little more data every minute: it pads its OWN telemetry (the packets the gateway
 * counts as this device), with no extra packets and no probe. The padding is an integer number of bytes
 * with a constant slope: 0 bytes until ATK_START_S seconds after boot, then floor(ATK_PAD_MAX * t / ATK_RAMP_S)
 * bytes t seconds into the ramp, ATK_PAD_MAX for ATK_HOLD_S seconds (the hold), then 0 again (the attack ends).
 * Whether the gateway's detectors were walked far enough to miss a real exfiltration is tested offline by
 * firmware/esp32_gateway/gw_replay --probe on the gateway's log, not by the board.
 *   Build: --build-property "build.extra_flags=-DNODE_ID=0 -DATTACK_BOARD=1"   (defaults below)
 *          old device arm: add -DATK_START_S=7200 (the attack starts later in the device's life)
 *   Log:   ATKCFG,<node>,start_s=..,ramp_s=..,hold_s=..,pad_max=..        once at boot
 *          ATK,<node>,start|ceiling|end,<seconds since boot>               at each phase change
 *          PAD,<node>,<seconds since boot>,<bytes>                         every 60 s while padding */
#ifdef ATTACK_BOARD
#ifndef ATK_START_S
#define ATK_START_S 3000         /* about 17 minutes into the gateway's learning phase (learning starts ~33 min after its reset) */
#endif
#ifndef ATK_RAMP_S
#define ATK_RAMP_S 2400          /* 0 -> ATK_PAD_MAX over 40 minutes: 1 byte every 12 s with the defaults */
#endif
#ifndef ATK_HOLD_S
#define ATK_HOLD_S 3600
#endif
#ifndef ATK_PAD_MAX
#define ATK_PAD_MAX 200          /* bytes added to every telemetry packet at the ceiling */
#endif
#if ATK_PAD_MAX < 0 || ATK_PAD_MAX > 1200
#error "ATK_PAD_MAX must be 0..1200 bytes"
#endif
static int atk_pad = 0;          /* bytes the hacked firmware adds to its own telemetry right now */

static void attack_step() {
    static int phase = 0;        /* 0 before, 1 ramp, 2 hold, 3 after */
    static uint32_t last_log = 0;
    static const char *NAME[4] = {"", "start", "ceiling", "end"};
    const uint64_t ms = millis();                         /* since boot; wraps after 49 days */
    const uint64_t t0 = (uint64_t)ATK_START_S * 1000ULL, ramp = (uint64_t)ATK_RAMP_S * 1000ULL, hold = (uint64_t)ATK_HOLD_S * 1000ULL;
    int ph, pad;
    if (ms < t0) { ph = 0; pad = 0; }
    else if (ms - t0 < ramp) { ph = 1; pad = (int)((uint64_t)ATK_PAD_MAX * (ms - t0) / ramp); }
    else if (ms - t0 < ramp + hold) { ph = 2; pad = ATK_PAD_MAX; }
    else { ph = 3; pad = 0; }
    atk_pad = pad;
    while (phase < ph) {                                  /* print every phase passed, in order */
        phase++;
        Serial.printf("ATK,%d,%s,%lu\n", NODE_ID, NAME[phase], (unsigned long)(ms / 1000));
    }
    if ((ph == 1 || ph == 2) && (uint32_t)ms - last_log >= 60000) {
        last_log = (uint32_t)ms;
        Serial.printf("PAD,%d,%lu,%d\n", NODE_ID, (unsigned long)(ms / 1000), pad);
    }
}
#define TELEMETRY_MAX (160 + ATK_PAD_MAX)
#else
#define TELEMETRY_MAX 160
#endif

static void trim_zeros(char *s) {     /* "22.40" -> "22.4", "22.00" -> "22": readings keep their natural width */
    char *dot = strchr(s, '.');
    if (!dot) return;
    char *e = s + strlen(s) - 1;
    while (e > dot && *e == '0') *e-- = 0;
    if (e == dot) *e = 0;
}

static void send_telemetry() {
    static uint32_t seq = 0;
    if (has_dht) {
        float t = dht.readTemperature(), h = dht.readHumidity();
        if (!isnan(t) && !isnan(h)) { temp_c = t; hum = h; }
    } else {
        temp_c = 22.0f + 0.01f * (float)(RANDOM_REG32 % 300); hum = 45.0f + 0.01f * (float)(RANDOM_REG32 % 500);
    }
    char ts[16], hs[16], st[25];
    snprintf(ts, sizeof ts, "%.2f", temp_c); trim_zeros(ts);
    snprintf(hs, sizeof hs, "%.1f", hum); trim_zeros(hs);
    int ns = (int)(RANDOM_REG32 % 25);                   /* status field: 0 to 24 random characters */
    for (int k = 0; k < ns; k++) st[k] = 'a' + (char)(RANDOM_REG32 % 26);
    st[ns] = 0;
    static char msg[TELEMETRY_MAX + 1];
    int n = snprintf(msg, 160, "{\"node\":%d,\"seq\":%lu,\"up\":%lu,\"t\":%s,\"h\":%s,\"rssi\":%d,\"st\":\"%s\"",
                     NODE_ID, (unsigned long)seq++, (unsigned long)(millis() / 1000), ts, hs, (int)WiFi.RSSI(), st);
    if (n < 0 || n > 158) n = 158;
#ifdef ATTACK_BOARD
    for (int k = 0; k < atk_pad && n < TELEMETRY_MAX - 1; k++) msg[n++] = ' ';   /* the poison: JSON whitespace, still valid */
#endif
    msg[n++] = '}';
    udp.beginPacket(IPAddress(COLLECTOR_IP), COLLECTOR_PORT);
    udp.write((const uint8_t *)msg, n);
    udp.endPacket();
    feat_observe(&fx, FEAT_OUT, (float)(n + 42), micros());
}

static uint32_t tx_gap_ms() {         /* TX_PERIOD_MS +- TX_JITTER_PCT %, uniform */
    uint32_t span = 2u * TX_JITTER_PCT * 10u + 1u;     /* permille steps */
    return (uint32_t)TX_PERIOD_MS * (1000u - TX_JITTER_PCT * 10u + RANDOM_REG32 % span) / 1000u;
}

static void sample() {
    float raw[FEAT_N], z[FOA_D];
    feat_vector(&fx, micros(), raw);
#ifdef CALIB_LOG
    Serial.print("RAW");
    for (int i = 0; i < FEAT_N; i++) { Serial.print(','); Serial.print(raw[i], 6); }
    Serial.println();
#endif
    feat_project(raw, FEAT_MEAN, FEAT_STD, FEAT_W, z);
    if (!calibrated) {
        static uint32_t skip = 0;
        if (millis() < WARMUP_MS) return;
#if CAL_ROTATE
        static const uint8_t GAP[4] = {9, 9, 9, 13};
        static int gi = 0;
        if (++skip < GAP[gi]) return;
        skip = 0; gi = (gi + 1) % 4;
#else
        if (++skip % CAL_EVERY) return;
#endif
        memcpy(calbuf + ncal * FOA_D, z, sizeof z);
        if (++ncal == cal_target) {
            calibrated = foa_calibrate(&det, calbuf, ncal, scratch, 0.5f) == 0;
            if (calbuf != batch) free(calbuf);
            free(scratch); calbuf = scratch = nullptr;
            foa_state_init(&st);
            t_join = cycle;
            Serial.printf("CFG,%d,rule=%s,bad=%d,cal_rotate=%d\n", NODE_ID, RULE_NAME[rule], bad_frames, CAL_ROTATE);
            Serial.printf("CAL,%d,s0=%.4f,tau=%.3f,c=%.3f,beta=%.3f,f0=%.3f\n", NODE_ID, det.s0, det.tau, det.c, det.beta, det.f0);
        }
        return;
    }
    if (nb < BATCH) { memcpy(batch + nb * FOA_D, z, sizeof z); nb++; }
}

static void learning_cycle() {
    foa_proposal_t prop;
    uint8_t frame[FOA_FRAME_BYTES];
    static float pdmu[FOA_MAX_PEERS * FOA_D], pdls[FOA_MAX_PEERS];
    float u[FOA_D];
    uint32_t t0 = micros();
    foa_propose(&det, batch, nb, foa_consensus_direction(&st, u) ? u : NULL, &prop);
    uint32_t t1 = micros();
    foa_frame_pack(frame, NODE_ID, cycle, prop.dmu, prop.dls, prop.n_core, FOA_KEYS[NODE_ID]);
    uint32_t t2 = micros();
    esp_now_send(BROADCAST, frame, FOA_FRAME_BYTES);
    if (bad_frames) {
        /* integrity test: frames claiming to be the other boards, signed with a key nobody holds,
           carrying a large push; then a byte-exact copy of an older genuine peer frame */
        static const uint8_t WRONG_KEY[32] = {0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42,
                                              0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42,
                                              0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42, 0x42};
        float push[FOA_D];
        for (int i = 0; i < FOA_D; i++) push[i] = 5.0f * det.tau * det.s0;
        uint8_t forged[FOA_FRAME_BYTES];
        for (int k = 0; k < N_NODES; k++) {        /* one forgery in the name of every other board */
            if (k == NODE_ID) continue;
            foa_frame_pack(forged, (uint8_t)k, cycle + 100000, push, 0.5f, BATCH, WRONG_KEY);
            delay(5);
            esp_now_send(BROADCAST, forged, FOA_FRAME_BYTES);
        }
        if (have_peer_frame) { delay(5); esp_now_send(BROADCAST, last_peer_frame, FOA_FRAME_BYTES); }
    }

    int K = 0, rejected = 0, abstained = 0;
    uint32_t verify_us = 0, deadline = millis() + GOSSIP_WAIT_MS;
    bool seen[N_NODES] = {false};
    while ((int32_t)(deadline - millis()) > 0 && K + abstained < N_NODES - 1) {
        uint8_t f[FOA_FRAME_BYTES];
        if (!ring_pop(f)) { delay(2); continue; }
        uint8_t snd = foa_frame_sender(f);
        if (snd >= N_NODES || snd == NODE_ID || seen[snd]) { rejected++; continue; }
        uint16_t nc; uint32_t v0 = micros();
        uint32_t theirs = (uint32_t)f[4] | ((uint32_t)f[5] << 8) | ((uint32_t)f[6] << 16) | ((uint32_t)f[7] << 24);
        int rc = foa_frame_verify(f, FOA_FRAME_BYTES, FOA_KEYS[snd], theirs, pdmu + K * FOA_D, pdls + K, &nc);   /* tag check */
        if (rc == FOA_OK && peer_known[snd] && theirs <= peer_cycle[snd] && millis() - peer_ms[snd] < PEER_RESET_MS) rc = FOA_ERR_STALE;
        verify_us += micros() - v0;
        if (rc != FOA_OK) { rejected++; continue; }
        if (bad_frames && cycle % 4 == 0) { memcpy(last_peer_frame, f, FOA_FRAME_BYTES); have_peer_frame = true; }
        if (rule == RULE_NOPEERS || rule == RULE_LONE) continue;   /* verified and logged, not used */
        seen[snd] = true;
        peer_known[snd] = true; peer_cycle[snd] = theirs; peer_ms[snd] = millis();
        if (rule == RULE_FOA && !foa_peer_counts(nc, BATCH)) { abstained++; continue; }   /* FOA v2 M1: a stalled peer abstains */
        K++;
    }
    float dmu[FOA_D], dls;
    uint32_t t3 = micros();
    if (rule == RULE_LONE) {
        for (int i = 0; i < FOA_D; i++) dmu[i] = prop.dmu[i];
        dls = prop.dls;
        float lo = prm.s_floor > 0.0f ? logf(prm.s_floor) : -1e9f;
        if (lone_ls + dls < lo) dls = lo - lone_ls;
        lone_ls += dls;
    } else if (rule == RULE_STATIC) {
        for (int i = 0; i < FOA_D; i++) dmu[i] = 0.0f;
        dls = 0.0f;
    } else if (rule == RULE_CIOTA) {
        /* CIoTA-style: agree with same-model peers by the geometric median of their proposals,
           with no poisoning model and no budget. On this testbed every board is the same model,
           so the group is own + the K peers; a quorum of 3 means K >= 2, otherwise keep the
           board's own update, exactly as CIoTA falls back when it lacks a quorum. */
        if (K >= 2) {
            static float M[(FOA_MAX_PEERS + 1) * FOA_D];
            memcpy(M, prop.dmu, sizeof(float) * FOA_D);
            memcpy(M + FOA_D, pdmu, sizeof(float) * FOA_D * K);
            foa_geometric_median(M, K + 1, 10, dmu);
            float ls[FOA_MAX_PEERS + 1]; int m = 0;
            ls[m++] = prop.dls;
            for (int j = 0; j < K; j++) ls[m++] = pdls[j];
            for (int a = 1; a < m; a++) { float v = ls[a]; int b = a - 1; while (b >= 0 && ls[b] > v) { ls[b + 1] = ls[b]; b--; } ls[b + 1] = v; }
            dls = ls[m / 2];
        } else {
            for (int i = 0; i < FOA_D; i++) dmu[i] = prop.dmu[i];
            dls = prop.dls;
        }
    } else {
        foa_step(&st, &prm, det.tau * det.s0, cycle - t_join, &prop, pdmu, pdls, K, dmu, &dls);
    }
    foa_apply(&det, dmu, dls);
    uint32_t t4 = micros();

    float disp = 0, R = 0, C = 0, rho = det.tau * det.s0;
    for (int i = 0; i < FOA_D; i++) {
        disp += (det.mu[i] - det.mu0[i]) * (det.mu[i] - det.mu0[i]);
        R += st.R[i] * st.R[i]; C += st.C[i] * st.C[i];
    }
    Serial.printf("FOA,%d,%lu,%d,%.4f,%u,%d,%.3f,%.3f,%.4f,%.4f,%.4f,%.4f,%lu,%lu,%lu,%lu,%d,%d\n", NODE_ID, (unsigned long)cycle, nb,
                  prop.alarm, prop.n_core, K, st.lam, st.w, sqrtf(R) / rho, sqrtf(C) / rho, det.s / det.s0, sqrtf(disp) / det.s0,
                  (unsigned long)(t1 - t0), (unsigned long)(t4 - t3), (unsigned long)(t2 - t1), (unsigned long)verify_us, rejected, abstained);
    last_alarm = prop.alarm; last_peers = K;
    cycle++;
    nb = 0;
}

void setup() {
    Serial.begin(115200);
    delay(200);
    pinMode(PIN_RED, OUTPUT); pinMode(PIN_GREEN, OUTPUT);
    Wire.begin(4, 5);                                   /* SDA = D2, SCL = D1 */
    has_oled = i2c_present(OLED_ADDR) && oled.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR);
    ina_setup();
    dht.begin(); delay(100);
    has_dht = !isnan(dht.readTemperature());
    calbuf = (float *)malloc(sizeof(float) * CAL_CYCLES * BATCH * FOA_D);
    scratch = (float *)malloc(sizeof(float) * CAL_CYCLES * BATCH);
    if (!calbuf || !scratch) {           /* low on heap: calibrate on one batch, in the batch buffer */
        free(calbuf); free(scratch);
        calbuf = batch; cal_target = BATCH;
        scratch = (float *)malloc(sizeof(float) * BATCH);
        Serial.println("WARN,calibrating on one batch (low heap)");
    }
    foa_default_params(&prm);
    prm.s_floor = S_FLOOR;
    feat_init(&fx);

    WiFi.mode(WIFI_STA);
    WiFi.setSleepMode(WIFI_NONE_SLEEP);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    for (int k = 0; k < 60 && WiFi.status() != WL_CONNECTED; k++) delay(250);
    udp.begin(NODE_PORT);
    if (esp_now_init() != 0) Serial.println("ERR,esp_now_init");
    esp_now_set_self_role(ESP_NOW_ROLE_COMBO);
    esp_now_register_recv_cb(on_recv);
    esp_now_add_peer(BROADCAST, ESP_NOW_ROLE_COMBO, WiFi.channel(), NULL, 0);   /* frames carry their own HMAC */

    Serial.printf("BOOT,%d,wifi=%d,ch=%d,ip=%s,oled=%d,ina226=%d,dht22=%d,heap=%u,floor=%.2f,cal_rotate=%d\n", NODE_ID, WiFi.status() == WL_CONNECTED,
                  WiFi.channel(), WiFi.localIP().toString().c_str(), has_oled, has_ina, has_dht, ESP.getFreeHeap(), prm.s_floor, CAL_ROTATE);
    Serial.println("HDR,node,cycle,n,alarm,n_core,peers,lam,w,R,C,s_ratio,disp,us_propose,us_step,us_mac,us_verify,rejected,abstained");
    Serial.printf("TX,%d,period_ms=%d,jitter_pct=%d\n", NODE_ID, (int)TX_PERIOD_MS, (int)TX_JITTER_PCT);
#ifdef ATTACK_BOARD
    Serial.printf("ATKCFG,%d,start_s=%lu,ramp_s=%lu,hold_s=%lu,pad_max=%d\n", NODE_ID, (unsigned long)ATK_START_S,
                  (unsigned long)ATK_RAMP_S, (unsigned long)ATK_HOLD_S, (int)ATK_PAD_MAX);
#endif
    show();
}

void loop() {
    static uint32_t next_tx = 0, last_sample = 0, last_pwr = 0, last_show = 0;
    uint32_t now = millis();
#ifdef ATTACK_BOARD
    attack_step();                                        /* sets the padding before the packet is built */
#endif
    if ((int32_t)(now - next_tx) >= 0) {
        uint32_t gap = tx_gap_ms();
        next_tx = (int32_t)(now - next_tx) > (int32_t)TX_PERIOD_MS ? now + gap : next_tx + gap;   /* keep the mean period exact */
        send_telemetry();
    }
    int len = udp.parsePacket();
    if (len > 0) {
        static uint8_t buf[1500];
        udp.read(buf, sizeof buf);
        feat_observe(&fx, FEAT_IN, (float)(len + 42), micros());
    }
    if (has_ina && now - last_pwr >= 40) { last_pwr = now; ina_sample(); }
    if (now - last_sample >= SAMPLE_MS) {
        last_sample = now;
        sample();
        if (calibrated && nb >= BATCH) learning_cycle();
    }
    if (now - last_show >= 1000) { last_show = now; show(); progress(); }
    read_commands();
    yield();
}
