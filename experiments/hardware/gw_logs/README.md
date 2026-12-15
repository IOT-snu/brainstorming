# Gateway runs (ESP32 gateway, ESP8266 devices)

One folder per run, `<kind>_b<block>`. `gateway.log` is stored gzip-compressed (`gunzip -k gateway.log.gz`);
`events.txt` holds the laptop's timeline, `result_*.json` the analysis, `run.json` the settings. Every packet is
logged, so `firmware/esp32_gateway/gw_replay.c` reproduces a run offline.

| Run | Boards | Result |
|---|---|---|
| `drift_control_b1` (experiment 4, no attack, gentle drift) | 5 | evaluation-window false alarms: static 3.2%, RTTAD-style 0.7%, gate 0.8%, FOA 0.8%, FOA without peers 0.7%, FOA v1 0.8%; FOA costs 7.9 ms per 10 s cycle for five devices (others 4.3 to 4.5 ms); minimum free heap 99.7 KB; 480 cycles, no dropped lines; offline replay matches the logged alarm rates |
| `exp1_run*`, `exp3_run*`, `exp2_pilot_retry1`, `normal_telemetry_20261214_01` | 3 | first gateway runs with the v1 firmware, which exposed the faults fixed in v2 |
