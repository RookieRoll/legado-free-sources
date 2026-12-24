#!/usr/bin/env bash
set -euo pipefail

OUT="$GITHUB_WORKSPACE/pilot-output"
UPSTREAM="$GITHUB_WORKSPACE/upstream"

adb root >/dev/null
adb wait-for-device
until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; do
  sleep 2
done
test "$(adb shell id -u | tr -d '\r')" = "0"

# Allow loopback and DNS only; reject private, link-local, metadata and other
# non-public IPv4 destinations. IPv6 is filtered, or disabled if unavailable.
adb shell 'iptables -F OUTPUT'
adb shell 'iptables -P OUTPUT ACCEPT'
adb shell 'iptables -A OUTPUT -o lo -j ACCEPT'
adb shell 'iptables -A OUTPUT -d 10.0.2.3/32 -p udp --dport 53 -j ACCEPT'
adb shell 'iptables -A OUTPUT -d 10.0.2.3/32 -p tcp --dport 53 -j ACCEPT'
for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 \
  172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 \
  198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4; do
  adb shell "iptables -A OUTPUT -d $net -j REJECT"
done
adb shell 'iptables -S OUTPUT' > "$OUT/emulator-network-policy.txt"
if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
  adb shell 'ip6tables -F OUTPUT'
  adb shell 'ip6tables -P OUTPUT ACCEPT'
  adb shell 'ip6tables -A OUTPUT -o lo -j ACCEPT'
  adb shell 'ip6tables -A OUTPUT -d fc00::/7 -j REJECT'
  adb shell 'ip6tables -A OUTPUT -d fe80::/10 -j REJECT'
  adb shell 'ip6tables -A OUTPUT -d 2001:db8::/32 -j REJECT'
  adb shell 'ip6tables -S OUTPUT' >> "$OUT/emulator-network-policy.txt"
else
  adb shell 'sysctl -w net.ipv6.conf.all.disable_ipv6=1' \
    >> "$OUT/emulator-network-policy.txt"
fi

APP_APK=$(find "$UPSTREAM/app/build/outputs/apk/appCore/debug" -maxdepth 1 -name '*.apk' | head -n 1)
TEST_APK=$(find "$UPSTREAM/app/build/outputs/apk/androidTest" -name '*.apk' | head -n 1)
test -n "$APP_APK"
test -n "$TEST_APK"
adb install -r "$APP_APK"
adb install -r "$TEST_APK"

adb shell mkdir -p /sdcard/Android/data/io.legato.kazusa.debug/files
adb push "$OUT/pilot-samples.json" \
  /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-samples.json

RUNNER=$(adb shell pm list instrumentation | tr -d '\r' \
  | grep 'target=io.legato.kazusa.debug)' \
  | head -n 1 | awk '{sub(/^instrumentation:/, "", $1); print $1}')
test -n "$RUNNER"

set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.Md3PilotInstrumentedTest \
  -e md3Samples /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-samples.json \
  -e md3Upstream "$UPSTREAM_COMMIT" \
  "$RUNNER" | tee "$OUT/instrumentation.txt"
INSTRUMENT_STATUS=${PIPESTATUS[0]}
set -e

adb pull /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-summary.json \
  "$OUT/pilot-summary.json" || true
if [ "$INSTRUMENT_STATUS" -ne 0 ]; then
  exit "$INSTRUMENT_STATUS"
fi
test -f "$OUT/pilot-summary.json"
python3 -B "$GITHUB_WORKSPACE/tools/md3_pilot.py" verify-summary \
  --summary "$OUT/pilot-summary.json" \
  --expected-samples "$SAMPLE_COUNT" \
  --upstream-commit "$UPSTREAM_COMMIT" \
  --output "$OUT/gate.json"
