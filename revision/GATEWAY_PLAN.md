# FOA on the gateway: plan

## The setting in one paragraph
A home router, building edge box or factory switch already sees every device's traffic. It keeps
one anomaly detector per device (as Kitsune and DIoT do) and runs FOA across those detectors in
its own memory. Devices run nothing new, so unmodified cameras, doorbells and thermostats are
covered. N-BaIoT itself was captured this way, with the traffic mirrored at the network.

## Why this makes the paper stronger
| Ma'am's objection or a reviewer's question | Answer on the gateway |
|---|---|
| Real cameras won't run our ESP-NOW code | Nothing runs on the device |
| Why gossip and HMAC? | No longer needed. Proposals stay in gateway memory, and the HMAC result becomes *enrolment* (below) |
| How do you know a peer's vendor? | The gateway already identifies devices (MAC OUI, DHCP, MUD profile), so diverse peer groups need no setup |
| Heavy detectors? | A gateway has the compute, so Isolation Forest and Kitsune become first-class |
| What if the device itself is infected? | New E16: the device controls 50 to 90% of its own traffic |
| Does it scale? | New E17: measured cost for 10 to 1000 devices on one core |
| Poisoning on real hardware (point 10) | The gateway keeps per-device statistics for free; live testbed E19 below |

## How every existing result carries over (nothing is dropped)
- **Byzantine peers (E6)** become *compromised devices*. On a gateway the attacker only controls a device's traffic, and the gateway computes the proposal itself. Our simulated Byzantine peers send *arbitrary* vectors, a strictly stronger attacker, so these numbers are a conservative bound.
- **Sybil / no-HMAC (E6)** becomes *spoofed devices*: the attacker invents MAC addresses to add fake voters. With enrolment (only known devices vote) they are ignored (0%); without it they win every run (100%). The simulation is identical: unknown senders are dropped.
- **Frame loss (E6)** becomes *silent devices* (asleep, offline, too little traffic in a cycle).
- **Join (E9)** becomes *enrolling a new device*.
- **Boards** become *embedded validation*: the same rule in C costs 1.2 to 1.9 ms on an 80 MHz ESP8266, so it fits even the smallest gateways. The board runs found the spread collapse and the coverage floor, and detected every attack. All figures and tables are kept.
- All other results (liveness, safety, botnets, three detectors, freeze attack, CESNET) are unchanged, since none of them depends on the radio.

## New experiments (results)
| ID | What | Result |
|---|---|---|
| E16 | Infected device poisons its own detector, share 0.5 to 0.9 (strong drift, 3 poisoners, 7 victims, 10 held-out seeds, 840 runs per rule) | FOA compromised 44% vs 81% RTTAD-style and DriftXpert-style, 56% switch-off, 34% WARDEN-style (at 59% false alarms). Boundary poisoner: FOA 1% vs 87%. Median time to compromise: FOA 107 cycles vs 64. Movement bound held in every cycle. |
| E17 | Gateway cost, 10 to 1000 devices, one core of an M4, Python | FOA step 0.14 ms per device (K up to 32), so 0.14 s per cycle for 1000 devices; 0.56 s if every device compares with all other vendors. Adds 4% to Isolation Forest cost and 32% to Kitsune. State 356 B per device. |
| E18 | Real gateway: UNSW SOSR 2019 flow counters, 10 devices, 9 vendors, 7 + 5 weeks, real ARP spoofing as target, 5 held-out seeds | FOA + floor: 12.8% false alarms vs 14.1% static, boundary poisoner 0% vs 12.5% RTTAD-style; overall 27.5% vs 35.8% RTTAD-style + floor. WARDEN-style (21%) and switch-off (24%) lost fewer, at 21% false alarms. Core and mimicry win about a third of runs for every rule. |
| E19 | Live gateway testbed | Skipped for now (user). Software ready: experiments/foa/gateway.py + afterimage.py (pcap or live, per-MAC 115 features, FOA vs RTTAD-style vs static), tested on a synthetic capture only. |

Full UNSW pcaps (0.7 to 4 GB per day, 44 days) are not downloaded; only flow counters, annotations and device info (about 6 MB).

## Paper changes (v3, kept to 9 pages)
1. Title, abstract and keywords: gateway framing.
2. Fig. 1 redrawn: devices outside, one gateway box holding per-device detectors and FOA.
3. Threat model: trusted gateway; the attacker controls infected devices' traffic (any share), injects traffic toward victims and can spoof MACs; it cannot touch the gateway.
4. Design: peer groups from device identity; enrolment replaces HMAC; the algorithm loses its broadcast/verify lines.
5. "Attacks on the Gossip" becomes "Attacks Through Other Devices" (compromised, spoofed, silent).
6. New results: E16 and E17 (E18 and E19 when available).
7. Boards become "Embedded Validation".
8. Limitations: gateway compromise is out of scope (as for Kitsune and DIoT); multi-gateway federation is future work (the 68-byte proposal makes it cheap).
