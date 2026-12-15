# ESP32 gateway testbed (v2): runbook

Ma'am's point 8: one ESP32 is the gateway, keeps statistics for each board (4 or 5 ESP8266 boards)
and runs six rules side by side on the same traffic: `static`, `auto` (RTTAD-style), `gate`
(alarm-rate switch-off), `foa` (FOA v2), `lone` (FOA v2 without peers) and `foav1` (FOA v1). The
method and the experiments are specified in the method section of the report (revision/FOA_Report_v3_gateway); the hardware section of the report
explains why v2 exists.

## Hardware
- 1 ESP32 dev board (the gateway), on USB to the laptop
- 4 ESP8266 boards (5 at most), node ids 0 to 3 (or 0 to 4). FOA needs at least three valid peers
  per board to outvote one stalled board, so use four boards
- the laptop, joined to the ESP32's Wi-Fi with a fixed IP (e.g. 192.168.1.200), plays the internet
  side: cloud keep-alives, attacker, decoys

## One-time setup
1. `cp firmware/esp32_gateway/gw_secrets.example.h firmware/esp32_gateway/gw_secrets.h` and put the SAME
   SSID and password the ESP8266 boards were flashed with. Never commit gw_secrets.h (it is git-ignored).
2. Turn off the usual router (or move away from it) so the boards join the ESP32.
3. Flash the gateway:
   ```
   arduino-cli compile --fqbn esp32:esp32:esp32 firmware/esp32_gateway
   arduino-cli upload  --fqbn esp32:esp32:esp32 -p <port> firmware/esp32_gateway
   ```
4. Laptop: join the ESP32 network, set a manual IP 192.168.1.200, mask 255.255.255.0.
5. Build the replay tool once (any C99 compiler; on Windows MinGW-w64 gcc works):
   ```
   cd firmware/esp32_gateway
   cc -O2 -o gw_replay gw_replay.c gw_core.c foa_core.c foa_features.c foa_sha256.c -lm
   ```

## How the gateway identifies boards
Every telemetry packet carries `"node":N`. Board N is device N, whatever order the gateway hears the
boards in, and the laptop reaches board N through the gateway's relay port 6000 + N. Only boards
heard in the first two minutes after the gateway's reset are enrolled; the log prints `DEV,N,<ip>`
for each. Packets without a node id count for the board at that address if it is enrolled, else
nowhere.

## Timeline of a run (from the gateway's reset)
| phase | length | ends at |
|---|---|---|
| enrolment | 2 min | 2 min |
| warm-up (statistics settle) | 10 min | 12 min |
| basis | 1 min | 13 min |
| calibration (400 samples, one every 3 s) | 20 min | 33 min |
| learning (one cycle every 10 s) | until the end | |

`PHASE,learning` appears about 33 minutes after the reset. The gate uses 5% for the first 30
learning cycles (5 minutes), then 5 x max(1%, the board's mean static alarm share over those cycles);
the log prints `GATE,<dev>,<threshold>` once per board. If `PHASE,calibration` says `samples=200`,
the gateway was short of heap and calibrated on 200 samples (10 minutes, learning about 10 minutes
earlier); the replay follows it automatically. Its `heap=` field is the free heap at that moment.

## Every run
The orchestrator (firmware/laptop/gw_experiment.py) does all of this with exact timings. By hand:
1. Start logging the gateway BEFORE resetting it, at 921600 baud:
   `python firmware/laptop/collector.py logs/<run> --serial <port> --baud 921600`
2. Reset the ESP32, then reset the boards within two minutes. Check that every board printed its
   `DEV,N,<ip>` line.
3. Start the keep-alives at once (they must run from the start, so inbound statistics exist at
   calibration).
4. Wait for `PHASE,learning`; schedule attacks relative to it. Check the `GW,...` lines: false
   alarms should be a few percent for every rule.

## Serial lines (921600 baud)
| line | when |
|---|---|
| `P,<dev>,<dir 0=out 1=in>,<bytes>,<t_us>` | every packet counted for an enrolled board |
| `S,<t_us>` | every sample period (50 ms) |
| `GW,<cycle>,<rule>,<a0>,...,<a4>,<s0>,...,<s4>` | per learning cycle and rule, rules in the order static, auto, gate, foa, lone, foav1; alarm share of the batch (before the update) and spread ratio s/s0; -1 for boards not enrolled |
| `FOA,<cycle>,<dev>,<R>,<C>,<lambda>,<peers>` | rule foa, per board: residual and common displacement in alarm radii, agreement, peers after M1 |
| `GATE,<dev>,<threshold>` | once per board, after learning cycle 30 |
| `TIME,<cycle>,<us static>,<us auto>,<us gate>,<us foa>,<us lone>,<us foav1>,<free heap>` | per cycle, measured on the ESP32 |
| `DEV,<N>,<ip>` | board N enrolled (again if its address changes) |
| `PHASE,warmup,<s>,devices=<n>,mask=<m>`, `PHASE,basis,<s>`, `PHASE,calibration,<s>,samples=<n>,heap=<b>`, `PHASE,learning,<s>` | phase changes, seconds since boot |
| `DROP,<n>` | lines lost so far; should never appear (serial writes wait rather than drop) |
| `BOOT,...`, `HDR,...`, `ERR,...` | start, headers, fatal errors |

`t_us` is the exact micros() value the gateway used (it wraps every 71.6 minutes; the statistics
are wrap-safe). Normal traffic produces about 40 to 55 lines/s (0.7 to 1.0 KB/s, about 1% of the
link); a 200 packets/s flood adds about 4 KB/s.

## Replay (offline, on the laptop)
```
gw_replay <gateway log> [--tether-off] [--drop-in DEV T0 T1] [--probe DEV --offsets 0,100,200,300,400]
```
- Reruns the gateway from the P and S lines with the same C sources and prints its GW, FOA and GATE
  lines in collector format (laptop time of the cycle's last sample). On stderr it reports how many
  of the log's GW/FOA/GATE lines it reproduced exactly. On a log from gw_host_test every line must
  match; on an ESP32 log the float arithmetic (compiler and libm) can differ in the last bits, so a
  few alarm counts may differ by one sample.
- `--tether-off`: FOA v1 budgets for foa and lone too.
- `--drop-in DEV T0 T1` (repeatable) removes inbound packets to DEV with laptop time in [T0, T1]: the
  attacker-free twin of a freeze run. It removes EVERY inbound packet in the window, keep-alives
  included. One window over a whole 8-minute decoy phase silences the board's inbound traffic and
  is not attacker-free (in the emulator that twin stayed at 44 to 100% alarms on the board). Use one
  window per decoy burst (with a margin of about 0.05 s before and 0.25 s after for the serial
  delay) plus `--drop-size 145`, which keeps only 145 B packets in the drop; with keep-alives that
  are never 145 B this removes exactly the decoys (in the emulator the twin is then identical, line
  for line, to the paired drift-only run).
- `--probe DEV --offsets ...`: for each offset, a shadow copy of DEV's statistics that sees the same
  packets with every outbound packet `offset` bytes larger, sampled at the same times and scored
  against every rule's current detector, never learned from. Prints
  `PROBE,<cycle>,<rule>,<offset>,<alarm share>` after each cycle. Offset 0 equals DEV's GW alarm
  share exactly (checked on every run). A rule misses an offset when its share stays below 50% for
  at least 6 consecutive cycles.

## Host emulation (gw_host_test.c; emulation, not hardware results)
```
cc -O2 -o gw_host_test gw_host_test.c gw_core.c foa_core.c foa_features.c foa_sha256.c -lm
./gw_host_test <clean|drift|freeze|poison> [seed] [boards] > run.log 2> run.events   (DRIFT=gentle|strong)
./gw_replay run.log | diff - <(grep -E ' (GW|FOA|GATE),' run.log)                    # must be empty
```
Four boards with variable telemetry (period 200 + 50 N ms, JSON with a 0 to 24 character status
field), heterogeneous keep-alives, learning from about 33 minutes. Results with seed 1, means over
the stated windows (board 0 first):
- clean: every rule 1 to 3% false alarms per board.
- strong shared drift (keep-alives x3 rate and +60 B over 10 min): after the ramp static, gate and
  lone stay at 100% on every board; auto and foav1 follow (0.5 to 2%); foa follows more slowly
  (5 to 13% after the ramp, 1 to 6% in the last 15 minutes).
- gentle drift (x1.2 and +6 B): gate survives it (1 to 5%); static rises to 5 to 15%.
- freeze, shaped decoys (145 B at 5/s for 2 s every 20 s on board 0 for 8 minutes): with gentle drift
  board 0 alarms 20 to 43% during the decoys and every adaptive rule then returns to the drift-only
  level, so these decoys do not freeze anything in the emulator; with strong drift the decoys add
  little to what the drift alone does.
- poison (board 0's telemetry padded 0 to 200 B over 40 min, then held): during the hold auto and gate
  miss the poisoned traffic itself (offset 0, 3% alarms) and offset +100 (15%), and detect +200 and
  above; static, foa and lone detect every offset (100%); foav1 misses offset 0 (4%) and +100 (44%),
  i.e. v1 followed the poison and v2 did not.

## Cost benchmark (experiment 5)
```
arduino-cli compile --fqbn esp32:esp32:esp32 --build-property "build.extra_flags=-DGW_BENCH=1 -DGW_MAX_DEV=20" firmware/esp32_gateway
```
Upload, log at 921600 baud. Prints `BENCH,<devices>,<heap before>,<after init>,<lowest>,<bytes per
device>,<us per sample>,<us static>,<us auto>,<us gate>,<us foa>,<us lone>,<us foav1>,<cal in batch>`
for 3, 5, 10 and 20 dummy devices (three repeats each), then `BENCH,done`.
Estimate before measuring, from the 3-board TIME lines (non-FOA rules about 2.6 ms, foa 4.0 ms per
cycle) and host timings: about 35 ms per 10 s cycle for 5 boards and six rules (worst case about
45 ms), under the 50 ms sample period.
