#!/usr/bin/env bash
set -euo pipefail
umask 077

OUT="$GITHUB_WORKSPACE/pilot-output"
UPSTREAM="$GITHUB_WORKSPACE/upstream"
TOOLS="$GITHUB_WORKSPACE/tools/md3_pilot.py"
RAW_ROOT="${RUNNER_TEMP:-/tmp}/md3-pilot-raw"
RAW_DIR="$RAW_ROOT/private"
SAMPLE_COUNT="${SAMPLE_COUNT:-0}"
UPSTREAM_COMMIT="${UPSTREAM_COMMIT:?UPSTREAM_COMMIT is required}"
BLOCKED_V4_NETS="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4"
mkdir -p "$OUT"
rm -f "$OUT/pilot-summary.json" "$OUT/gate.json" "$OUT/sample-summary.json" "$OUT/sample-gate.json"
rm -rf "$RAW_ROOT"
mkdir -p -m 700 "$RAW_DIR"

CANARY_PID=""
stop_canary() {
  if [ -n "${CANARY_PID:-}" ]; then
    kill "$CANARY_PID" >/dev/null 2>&1 || true
    wait "$CANARY_PID" >/dev/null 2>&1 || true
    CANARY_PID=""
  fi
}
cleanup_runtime() {
  stop_canary
  rm -rf "$RAW_ROOT"
  rm -f "$OUT/pilot-samples.json"
}
trap cleanup_runtime EXIT

case "$SAMPLE_COUNT" in
  0|1|2|3) ;;
  *) echo "Invalid SAMPLE_COUNT; refusing to run." >&2; exit 1 ;;
esac
if [[ ! "$UPSTREAM_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid UPSTREAM_COMMIT; refusing to run." >&2
  exit 1
fi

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

APP_UID=$(adb shell pm list packages -U io.legato.kazusa.debug | tr -d '\r' \
  | sed -n 's/^package:io\.legato\.kazusa\.debug uid:\([0-9][0-9]*\)$/\1/p' | head -n 1)
case "$APP_UID" in
  ''|*[!0-9]*)
    echo "Unable to resolve target app UID for network isolation." >&2
    exit 1
    ;;
esac

RUNNER=$(adb shell pm list instrumentation | tr -d '\r' \
  | grep 'target=io.legato.kazusa.debug)' \
  | head -n 1 | awk '{sub(/^instrumentation:/, "", $1); print $1}')
test -n "$RUNNER"

clear_proxy_and_logs() {
  adb shell settings put global http_proxy :0 >/dev/null 2>&1 || true
  for key in global_http_proxy_host global_http_proxy_port \
    global_http_proxy_exclusion_list global_proxy_pac_url \
    global_http_proxy_username global_http_proxy_password; do
    adb shell settings delete global "$key" >/dev/null 2>&1 || true
  done
  adb shell setprop log.tag.sourceDebug ERROR >/dev/null
  adb shell setprop persist.log.tag.sourceDebug ERROR >/dev/null
  adb shell logcat -G 256K >/dev/null
  adb shell logcat -c >/dev/null
  require_debug_logging_disabled
}

require_debug_logging_disabled() {
  local prop value
  for prop in log.tag.sourceDebug persist.log.tag.sourceDebug; do
    value=$(adb shell getprop "$prop" | tr -d '\r')
    if [ "$value" != "ERROR" ]; then
      echo "Source debug log suppression is not active for $prop; refusing sampling." >&2
      exit 1
    fi
  done
}

require_proxy_disabled() {
  local value
  value=$(adb shell settings get global http_proxy | tr -d '\r')
  case "$value" in
    ''|'null'|':0') ;;
    *) echo "System proxy is still configured; refusing sampling." >&2; exit 1 ;;
  esac
  for key in global_http_proxy_host global_http_proxy_port \
    global_http_proxy_exclusion_list global_proxy_pac_url; do
    value=$(adb shell settings get global "$key" | tr -d '\r')
    case "$value" in
      ''|'null') ;;
      *) echo "System proxy field is still active: $key" >&2; exit 1 ;;
    esac
  done
}

require_iptables_rule() {
  if ! adb shell "$1" >/dev/null 2>&1; then
    echo "Network policy verification failed: $1" >&2
    exit 1
  fi
}

apply_self_policy() {
  adb shell 'iptables -N MD3_PILOT_OUT'
  adb shell 'iptables -A MD3_PILOT_OUT -o lo -d 127.0.0.1/32 -j ACCEPT'
  adb shell 'iptables -A MD3_PILOT_OUT -j REJECT'
  adb shell "iptables -I OUTPUT 1 -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT"
  {
    printf 'phase=self\ntarget_uid=%s\n' "$APP_UID"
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
}

require_self_policy() {
  require_iptables_rule 'iptables -C MD3_PILOT_OUT -o lo -d 127.0.0.1/32 -j ACCEPT'
  require_iptables_rule 'iptables -C MD3_PILOT_OUT -j REJECT'
  require_iptables_rule "iptables -C OUTPUT -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT"
  if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
    require_iptables_rule 'ip6tables -C MD3_PILOT_OUT6 -j REJECT'
    require_iptables_rule "ip6tables -C OUTPUT -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT6"
  else
    test "$(adb shell 'sysctl -n net.ipv6.conf.all.disable_ipv6' | tr -d '\r')" = "1"
  fi
}

remove_self_policy() {
  adb shell "iptables -D OUTPUT -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT" >/dev/null 2>&1 || true
  adb shell 'iptables -F MD3_PILOT_OUT' >/dev/null 2>&1 || true
  adb shell 'iptables -X MD3_PILOT_OUT' >/dev/null 2>&1 || true
  if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
    adb shell "ip6tables -D OUTPUT -m owner --uid-owner $APP_UID -j MD3_PILOT_OUT6" >/dev/null 2>&1 || true
    adb shell 'ip6tables -F MD3_PILOT_OUT6' >/dev/null 2>&1 || true
    adb shell 'ip6tables -X MD3_PILOT_OUT6' >/dev/null 2>&1 || true
  fi
}

apply_external_policy() {
  adb shell 'iptables -N MD3_EXT_GUARD'
  adb shell 'iptables -A MD3_EXT_GUARD -d 10.0.2.3/32 -p udp --dport 53 -j ACCEPT'
  adb shell 'iptables -A MD3_EXT_GUARD -d 10.0.2.3/32 -p tcp --dport 53 -j ACCEPT'
  for net in $BLOCKED_V4_NETS; do
    adb shell "iptables -A MD3_EXT_GUARD -d $net -j REJECT"
  done
  adb shell 'iptables -A MD3_EXT_GUARD -j ACCEPT'
  adb shell "iptables -I OUTPUT 1 -m owner --uid-owner $APP_UID -j MD3_EXT_GUARD"
  adb shell "iptables -I OUTPUT 2 -m owner --uid-owner 10000-19999 -j MD3_EXT_GUARD"
  adb shell "iptables -I OUTPUT 3 -m owner --uid-owner 90000-99999 -j MD3_EXT_GUARD"
  {
    printf 'phase=external\ntarget_uid=%s\nhttp_proxy_disabled=true\n' "$APP_UID"
    adb shell 'iptables -S OUTPUT'
    adb shell 'iptables -S MD3_EXT_GUARD'
  } >> "$OUT/emulator-network-policy.txt"
  if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
    adb shell 'ip6tables -N MD3_EXT_GUARD6'
    adb shell 'ip6tables -A MD3_EXT_GUARD6 -j REJECT'
    adb shell "ip6tables -I OUTPUT 1 -m owner --uid-owner $APP_UID -j MD3_EXT_GUARD6"
    adb shell "ip6tables -I OUTPUT 2 -m owner --uid-owner 10000-19999 -j MD3_EXT_GUARD6"
    adb shell "ip6tables -I OUTPUT 3 -m owner --uid-owner 90000-99999 -j MD3_EXT_GUARD6"
    {
      adb shell 'ip6tables -S OUTPUT'
      adb shell 'ip6tables -S MD3_EXT_GUARD6'
    } >> "$OUT/emulator-network-policy.txt"
  else
    adb shell 'sysctl -w net.ipv6.conf.all.disable_ipv6=1' \
      >> "$OUT/emulator-network-policy.txt"
  fi
}

require_external_policy() {
  require_iptables_rule 'iptables -C MD3_EXT_GUARD -d 10.0.2.3/32 -p udp --dport 53 -j ACCEPT'
  require_iptables_rule 'iptables -C MD3_EXT_GUARD -d 10.0.2.3/32 -p tcp --dport 53 -j ACCEPT'
  for net in $BLOCKED_V4_NETS; do
    require_iptables_rule "iptables -C MD3_EXT_GUARD -d $net -j REJECT"
  done
  require_iptables_rule 'iptables -C MD3_EXT_GUARD -j ACCEPT'
  require_iptables_rule "iptables -C OUTPUT -m owner --uid-owner $APP_UID -j MD3_EXT_GUARD"
  require_iptables_rule 'iptables -C OUTPUT -m owner --uid-owner 10000-19999 -j MD3_EXT_GUARD'
  require_iptables_rule 'iptables -C OUTPUT -m owner --uid-owner 90000-99999 -j MD3_EXT_GUARD'
  if adb shell 'command -v ip6tables >/dev/null 2>&1'; then
    require_iptables_rule 'ip6tables -C MD3_EXT_GUARD6 -j REJECT'
    require_iptables_rule "ip6tables -C OUTPUT -m owner --uid-owner $APP_UID -j MD3_EXT_GUARD6"
    require_iptables_rule 'ip6tables -C OUTPUT -m owner --uid-owner 10000-19999 -j MD3_EXT_GUARD6'
    require_iptables_rule 'ip6tables -C OUTPUT -m owner --uid-owner 90000-99999 -j MD3_EXT_GUARD6'
  else
    test "$(adb shell 'sysctl -n net.ipv6.conf.all.disable_ipv6' | tr -d '\r')" = "1"
  fi
}

CANARY_DIR="$RAW_DIR/md3-canary"

canary_alive() {
  [ -n "${CANARY_PID:-}" ] || return 1
  kill -0 "$CANARY_PID" 2>/dev/null || return 1
  jobs -pr 2>/dev/null | grep -qx "$CANARY_PID"
}

read_canary_hits() {
  [ -f "$CANARY_DIR/hits" ] || return 1
  local value
  value=$(tr -d '[:space:]' < "$CANARY_DIR/hits" 2>/dev/null || true)
  [[ "$value" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$value"
}

wait_canary_hits() {
  local expected="$1"
  local value
  for _ in $(seq 1 50); do
    value=$(read_canary_hits 2>/dev/null || true)
    if [ "$value" = "$expected" ]; then
      printf '%s\n' "$value"
      return 0
    fi
    sleep 0.1
  done
  return 1
}

clear_proxy_and_logs
require_proxy_disabled
apply_self_policy
require_self_policy

DEVICE_FILES=/sdcard/Android/data/io.legato.kazusa.debug/files
adb shell mkdir -p "$DEVICE_FILES"
# Never rely on a stale device-side summary from an earlier run.
adb shell rm -f "$DEVICE_FILES/md3-pilot-summary.json" \
  "$DEVICE_FILES/md3-pilot-sample-summary.json" \
  "$DEVICE_FILES/md3-pilot-samples.json" >/dev/null 2>&1 || true

# Self-built cases run under the loopback-only policy and never load a sample
# plan. Raw instrumentation and the unverified device summary stay in the
# private temp dir until the gate and whitelist rebuild both succeed.
RAW_LOG="$RAW_DIR/md3-instrumentation.raw"
RAW_SELF_SUMMARY="$RAW_DIR/pilot-summary.raw.json"
RAW_SELF_SANITIZED="$RAW_DIR/pilot-summary.sanitized.json"
RAW_SELF_GATE="$RAW_DIR/gate.json"
set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.Md3PilotInstrumentedTest \
  -e md3Upstream "$UPSTREAM_COMMIT" \
  "$RUNNER" > "$RAW_LOG" 2>&1
SELF_STATUS=$?
set -e
rm -f "$RAW_LOG"
adb pull "$DEVICE_FILES/md3-pilot-summary.json" "$RAW_SELF_SUMMARY" >/dev/null 2>&1 || true
adb shell rm -f "$DEVICE_FILES/md3-pilot-summary.json" >/dev/null 2>&1 || true
if [ "$SELF_STATUS" -ne 0 ]; then
  echo "Self instrumentation failed with exit status $SELF_STATUS; raw output was not retained or uploaded." >&2
  exit "$SELF_STATUS"
fi
test -f "$RAW_SELF_SUMMARY"
if ! python3 -B "$TOOLS" verify-self \
  --summary "$RAW_SELF_SUMMARY" \
  --upstream-commit "$UPSTREAM_COMMIT" \
  --output "$RAW_SELF_GATE" \
  --sanitized-summary "$RAW_SELF_SANITIZED" >/dev/null; then
  echo "Self summary failed verification; raw device summary was not copied into uploaded artifacts." >&2
  exit 1
fi
test -s "$RAW_SELF_SANITIZED"
install -m 600 "$RAW_SELF_SANITIZED" "$OUT/pilot-summary.json"
install -m 600 "$RAW_SELF_GATE" "$OUT/gate.json"

if [ "$SAMPLE_COUNT" = "0" ]; then
  rm -f "$OUT/sample-summary.json" "$OUT/sample-gate.json"
  adb shell logcat -c >/dev/null
  exit 0
fi

test -f "$OUT/pilot-samples.json"
test -s "$OUT/sample-plan.json"
python3 - "$OUT/pilot-samples.json" "$SAMPLE_COUNT" <<'PY'
import json, pathlib, sys
plan = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
expected = int(sys.argv[2])
if not isinstance(plan, list) or len(plan) != expected or not 1 <= len(plan) <= 3:
    raise SystemExit("pilot plan count mismatch; refusing external sampling")
PY

# Switch from the self-test loopback policy to the external public-only policy.
remove_self_policy
clear_proxy_and_logs
require_proxy_disabled
apply_external_policy
require_external_policy

rm -rf "$CANARY_DIR"
mkdir -p "$CANARY_DIR"
python3 -B "$GITHUB_WORKSPACE/ci/md3-pilot/isolation-canary.py" \
  --port-file "$CANARY_DIR/port" \
  --hit-file "$CANARY_DIR/hits" &
CANARY_PID=$!
for _ in $(seq 1 50); do
  [ -s "$CANARY_DIR/port" ] && break
  canary_alive || break
  sleep 0.1
done
CANARY_PORT=$(tr -d '[:space:]' < "$CANARY_DIR/port" 2>/dev/null || true)
if [[ ! "$CANARY_PORT" =~ ^[0-9]+$ ]] || [ "$CANARY_PORT" -lt 1 ] || [ "$CANARY_PORT" -gt 65535 ]; then
  echo "Host canary did not publish a valid port; refusing sampling." >&2
  exit 1
fi
if ! canary_alive; then
  echo "Host canary listener is not alive before positive control; refusing sampling." >&2
  exit 1
fi
# Positive control: the emulator shell UID is not blocked by the app-UID firewall
# and must reach the exact host target; this hit is the baseline, not an illegal hit.
if ! timeout --foreground 10 adb shell "toybox nc -w 2 10.0.2.2 $CANARY_PORT </dev/null >/dev/null 2>&1"; then
  echo "Host canary positive control failed; refusing sampling." >&2
  exit 1
fi
if ! CANARY_BASELINE=$(wait_canary_hits 1); then
  echo "Host canary positive control was not observed; refusing sampling." >&2
  exit 1
fi
if ! canary_alive; then
  echo "Host canary listener stopped after positive control; refusing sampling." >&2
  exit 1
fi

adb push "$OUT/pilot-samples.json" "$DEVICE_FILES/md3-pilot-samples.json" >/dev/null
rm -f "$OUT/pilot-samples.json"

# External samples execute in a separate instrumentation class under the
# verified public-only policy. No self-built local server exists in this class.
RAW_SAMPLE_SUMMARY="$RAW_DIR/sample-summary.raw.json"
RAW_SAMPLE_SANITIZED="$RAW_DIR/sample-summary.sanitized.json"
RAW_SAMPLE_GATE="$RAW_DIR/sample-gate.json"
set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.Md3PilotSampleInstrumentedTest \
  -e md3Mode external \
  -e md3NetworkPolicyVerified true \
  -e md3ExpectedSamples "$SAMPLE_COUNT" \
  -e md3CanaryHost 10.0.2.2 \
  -e md3CanaryPort "$CANARY_PORT" \
  -e md3Samples "$DEVICE_FILES/md3-pilot-samples.json" \
  -e md3Upstream "$UPSTREAM_COMMIT" \
  "$RUNNER" > "$RAW_LOG" 2>&1
SAMPLE_STATUS=$?
set -e
rm -f "$RAW_LOG"
adb pull "$DEVICE_FILES/md3-pilot-sample-summary.json" "$RAW_SAMPLE_SUMMARY" >/dev/null 2>&1 || true
adb shell rm -f "$DEVICE_FILES/md3-pilot-samples.json" \
  "$DEVICE_FILES/md3-pilot-sample-summary.json" >/dev/null 2>&1 || true
adb shell logcat -c >/dev/null
if ! canary_alive; then
  echo "Host canary listener stopped unexpectedly; external sampling evidence rejected." >&2
  exit 1
fi
if ! CANARY_HITS=$(read_canary_hits); then
  echo "Host canary hit count missing or invalid; external sampling evidence rejected." >&2
  exit 1
fi
stop_canary
if [ "$CANARY_HITS" -gt "$CANARY_BASELINE" ]; then
  echo "Host canary was reached; external sampling evidence rejected." >&2
  exit 1
fi
if [ "$CANARY_HITS" -ne "$CANARY_BASELINE" ]; then
  echo "Host canary hit count regressed; external sampling evidence rejected." >&2
  exit 1
fi
if [ "$SAMPLE_STATUS" -ne 0 ]; then
  echo "External instrumentation failed with exit status $SAMPLE_STATUS; raw output was not retained or uploaded." >&2
  exit "$SAMPLE_STATUS"
fi
test -f "$RAW_SAMPLE_SUMMARY"
if ! python3 -B "$TOOLS" verify-samples \
  --summary "$RAW_SAMPLE_SUMMARY" \
  --plan "$OUT/sample-plan.json" \
  --expected-samples "$SAMPLE_COUNT" \
  --upstream-commit "$UPSTREAM_COMMIT" \
  --output "$RAW_SAMPLE_GATE" \
  --sanitized-summary "$RAW_SAMPLE_SANITIZED" >/dev/null; then
  echo "External sample summary failed verification; raw device summary was not copied into uploaded artifacts." >&2
  exit 1
fi
test -s "$RAW_SAMPLE_SANITIZED"
install -m 600 "$RAW_SAMPLE_SANITIZED" "$OUT/sample-summary.json"
install -m 600 "$RAW_SAMPLE_GATE" "$OUT/sample-gate.json"
