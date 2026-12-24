#!/usr/bin/env bash
set -euo pipefail
umask 077

OUT="$GITHUB_WORKSPACE/pilot-output"
UPSTREAM="$GITHUB_WORKSPACE/upstream"
mkdir -p "$OUT"

adb root >/dev/null
adb wait-for-device
until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; do
  sleep 2
done
test "$(adb shell id -u | tr -d '\r')" = "0"

APP_APK=$(find "$UPSTREAM/app/build/outputs/apk/appCore/debug" -maxdepth 1 -name '*.apk' | head -n 1)
TEST_APK=$(find "$UPSTREAM/app/build/outputs/apk/androidTest" -name '*.apk' | head -n 1)
test -n "$APP_APK"
test -n "$TEST_APK"
adb install -r "$APP_APK"
adb install -r "$TEST_APK"

# External sampling is locked off. Resolve the installed app UID and restrict
# only that UID via a dedicated chain, leaving adb/emulator control (other UIDs)
# untouched. The self-built cases may reach only 127.0.0.1 on loopback; every
# other app outbound path (DNS, private networks, public internet, IPv6) is rejected.
APP_UID=$(adb shell pm list packages -U io.legato.kazusa.debug | tr -d '\r' \
  | sed -n 's/^package:io\.legato\.kazusa\.debug uid:\([0-9][0-9]*\)$/\1/p' | head -n 1)
case "$APP_UID" in
  ''|*[!0-9]*)
    echo "Unable to resolve target app UID for network isolation." >&2
    exit 1
    ;;
esac
adb shell 'iptables -N MD3_PILOT_OUT'
adb shell 'iptables -A MD3_PILOT_OUT -o lo -d 127.0.0.1/32 -j ACCEPT'
adb shell 'iptables -A MD3_PILOT_OUT -j REJECT'
adb shell "iptables -I OUTPUT 1 -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT"
{
  printf 'target_uid=%s\n' "$APP_UID"
  adb shell 'iptables -S OUTPUT'
  adb shell 'iptables -S MD3_PILOT_OUT'
} > "$OUT/emulator-network-policy.txt"
if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
  adb shell 'ip6tables -N MD3_PILOT_OUT6'
  adb shell 'ip6tables -A MD3_PILOT_OUT6 -j REJECT'
  adb shell "ip6tables -I OUTPUT 1 -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT6"
  {
    adb shell 'ip6tables -S OUTPUT'
    adb shell 'ip6tables -S MD3_PILOT_OUT6'
  } >> "$OUT/emulator-network-policy.txt"
else
  adb shell 'sysctl -w net.ipv6.conf.all.disable_ipv6=1' \
    >> "$OUT/emulator-network-policy.txt"
fi

adb shell mkdir -p /sdcard/Android/data/io.legato.kazusa.debug/files
adb push "$OUT/pilot-samples.json" \
  /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-samples.json

RUNNER=$(adb shell pm list instrumentation | tr -d '\r' \
  | grep 'target=io.legato.kazusa.debug)' \
  | head -n 1 | awk '{sub(/^instrumentation:/, "", $1); print $1}')
test -n "$RUNNER"

# Raw instrumentation output can contain upstream Debug.log bodies. Keep it out
# of artifacts/logs and delete it after the runner captures the exit status.
RAW_LOG="$RUNNER_TEMP/md3-instrumentation.raw"
set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.Md3PilotInstrumentedTest \
  -e md3Samples /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-samples.json \
  -e md3Upstream "$UPSTREAM_COMMIT" \
  "$RUNNER" > "$RAW_LOG" 2>&1
INSTRUMENT_STATUS=$?
set -e
rm -f "$RAW_LOG"

adb pull /sdcard/Android/data/io.legato.kazusa.debug/files/md3-pilot-summary.json \
  "$OUT/pilot-summary.json" || true
if [ "$INSTRUMENT_STATUS" -ne 0 ]; then
  echo "Instrumentation failed with exit status $INSTRUMENT_STATUS; raw output was not retained or uploaded." >&2
  exit "$INSTRUMENT_STATUS"
fi
test -f "$OUT/pilot-summary.json"
python3 -B "$GITHUB_WORKSPACE/tools/md3_pilot.py" verify-summary \
  --summary "$OUT/pilot-summary.json" \
  --expected-samples "$SAMPLE_COUNT" \
  --upstream-commit "$UPSTREAM_COMMIT" \
  --output "$OUT/gate.json"
