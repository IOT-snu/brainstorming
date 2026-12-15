/* Copy to foa_secrets.h (same folder) and fill in the SAME network name and password as the ESP32
   gateway's gw_secrets.h (AP_SSID, AP_PASS). foa_secrets.h is git-ignored: never commit it.
   With foa_secrets.h in place, foa_config.h needs no editing. */
#define WIFI_SSID "your-ssid"
#define WIFI_PASS "your-password"
