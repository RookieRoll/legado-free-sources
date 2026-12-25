#!/usr/bin/env bash
set -euo pipefail
umask 077

OUT="$GITHUB_WORKSPACE/pilot-output"
DIAG_FILE="$OUT/pilot-diagnostic.json"
UPSTREAM="$GITHUB_WORKSPACE/upstream"
TOOLS="$GITHUB_WORKSPACE/tools/md3_pilot.py"
FULL_TOOLS="$GITHUB_WORKSPACE/tools/legado_full.py"
RAW_ROOT="${RUNNER_TEMP:-/tmp}/md3-pilot-raw"
RAW_DIR="$RAW_ROOT/private"
SAMPLE_COUNT="${SAMPLE_COUNT:-0}"
FULL_VALIDATION="${FULL_VALIDATION:-0}"
FULL_BATCHES="${FULL_BATCHES:-}"
FULL_SHARD_MODE="${FULL_SHARD_MODE:-0}"
FULL_SHARD_ID="${FULL_SHARD_ID:-}"
FULL_PLAN_SHA256="${FULL_PLAN_SHA256:-}"
FULL_CONTEXT_SHA256="${FULL_CONTEXT_SHA256:-}"
FULL_APK_MANIFEST_SHA256="${FULL_APK_MANIFEST_SHA256:-}"
FULL_SNAPSHOT_REL="${FULL_SNAPSHOT:-dist/refresh-20261220/legado-free-text-sources.json}"
case "$FULL_SNAPSHOT_REL" in
  /*|[A-Za-z]:/*) SNAPSHOT_FILE="$FULL_SNAPSHOT_REL" ;;
  *) SNAPSHOT_FILE="$GITHUB_WORKSPACE/$FULL_SNAPSHOT_REL" ;;
esac
UPSTREAM_COMMIT="${UPSTREAM_COMMIT:-}"
FULL_RESUME_DIR="${FULL_RESUME_DIR:-}"
FULL_JOB_STARTED_EPOCH="${FULL_JOB_STARTED_EPOCH:-$(date +%s)}"
FULL_JOB_TIMEOUT_SECONDS="${FULL_JOB_TIMEOUT_SECONDS:-21600}"
FULL_JOB_WRAPUP_RESERVE_SECONDS="${FULL_JOB_WRAPUP_RESERVE_SECONDS:-900}"
FULL_NOW_EPOCH="${FULL_NOW_EPOCH:-}"
FULL_CLOCK_FILE="${FULL_CLOCK_FILE:-}"
CURRENT_FULL_BATCH=""
BLOCKED_V4_NETS="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4"
DIAGNOSTIC_STAGE_ENUM="PRE_SCRIPT SCRIPT_BOOTSTRAP PREPARE_OUTPUT CONFIG_VALIDATE ADB_ROOT ADB_WAIT_DEVICE ADB_BOOT_CHECK ADB_ROOT_UID APK_FIND APK_INSTALL_APP APK_INSTALL_TEST APP_UID_RESOLVE RUNNER_RESOLVE PROXY_CLEAR DEBUG_LOG_SET_RUNTIME DEBUG_LOG_SET_PERSIST LOGCAT_LIMIT LOGCAT_CLEAR DEBUG_LOG_VERIFY PROXY_VERIFY SELF_POLICY_APPLY SELF_POLICY_VERIFY DEVICE_FILES_CLEAN SELF_RUN SELF_PULL SELF_VERIFY SELF_INSTALL EXTERNAL_PREPARE SELF_POLICY_REMOVE EXTERNAL_POLICY_APPLY EXTERNAL_POLICY_VERIFY CANARY_START CANARY_POSITIVE_CONTROL PLAN_PUSH EXTERNAL_RUN EXTERNAL_PULL CANARY_VERIFY EXTERNAL_RESULT_CHECK EXTERNAL_VERIFY EXTERNAL_INSTALL FULL_PREPARE FULL_BATCH_PREPARE FULL_BATCH_POLICY_VERIFY FULL_BATCH_PUSH FULL_BATCH_RUN FULL_BATCH_PULL FULL_BATCH_CANARY_VERIFY FULL_BATCH_RESULT_CHECK FULL_BATCH_VERIFY FULL_BATCH_INSTALL FULL_AGGREGATE FULL_MERGE FULL_INSTALL COMPLETE"
RAW_FULL_SUMMARY="$RAW_DIR/full-batch-summary.raw.json"
RAW_FULL_SANITIZED="$RAW_DIR/full-batch-summary.sanitized.json"
RAW_FULL_GATE="$RAW_DIR/full-batch-gate.json"
mkdir -p "$OUT"

CURRENT_STAGE="SCRIPT_BOOTSTRAP"
CANARY_PID=""

stage_valid() {
  case " $DIAGNOSTIC_STAGE_ENUM " in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

write_diagnostic() {
  local stage="$1" result="$2" code="${3:-}"
  if ! stage_valid "$stage"; then
    stage="SCRIPT_BOOTSTRAP"
    result="failed"
    code="1"
  fi
  case "$result" in
    running|failed|ok) ;;
    *) result="failed"; code="1" ;;
  esac
  if [ "$result" = "running" ]; then
    printf '{\n  "schema_version": 1,\n  "kind": "md3-pilot-diagnostic",\n  "stage": "%s",\n  "result": "running",\n  "exit_code": null\n}\n' \
      "$stage" > "$DIAG_FILE"
  else
    case "$code" in
      ''|*[!0-9]*) code="1" ;;
    esac
    printf '{\n  "schema_version": 1,\n  "kind": "md3-pilot-diagnostic",\n  "stage": "%s",\n  "result": "%s",\n  "exit_code": %s\n}\n' \
      "$stage" "$result" "$code" > "$DIAG_FILE"
  fi
}

set_stage() {
  local stage="$1"
  if ! stage_valid "$stage"; then
    echo "Invalid diagnostic stage; refusing to run." >&2
    exit 1
  fi
  CURRENT_STAGE="$stage"
  write_diagnostic "$CURRENT_STAGE" running ""
}

stop_canary() {
  if [ -n "${CANARY_PID:-}" ]; then
    kill "$CANARY_PID" >/dev/null 2>&1 || true
    wait "$CANARY_PID" >/dev/null 2>&1 || true
    CANARY_PID=""
  fi
}
cleanup_runtime() {
  stop_canary || true
  rm -rf "$RAW_ROOT" || true
  rm -f "$OUT/pilot-samples.json" || true
}
write_full_progress() {
  [ "${FULL_VALIDATION:-0}" = "1" ] || return 0
  [ -f "$OUT/full-plan.json" ] || return 0
  [ -f "$SNAPSHOT_FILE" ] || return 0
  mkdir -p -m 700 "$OUT/full-batches"
  python3 -B "$FULL_TOOLS" status \
    --plan "$OUT/full-plan.json" \
    --snapshot "$SNAPSHOT_FILE" \
    --upstream-commit "$UPSTREAM_COMMIT" \
    --batch-dir "$OUT/full-batches" \
    --output "$OUT/full-progress.json" \
    "$@" >/dev/null
}
full_now_epoch() {
  local value
  if [ -n "$FULL_CLOCK_FILE" ] && [ -f "$FULL_CLOCK_FILE" ]; then
    value=$(tr -d '[:space:]' < "$FULL_CLOCK_FILE" 2>/dev/null || true)
    case "$value" in
      ''|*[!0-9]*) ;;
      *) printf '%s\n' "$value"; return 0 ;;
    esac
  fi
  if [ -n "$FULL_NOW_EPOCH" ]; then
    printf '%s\n' "$FULL_NOW_EPOCH"
    return 0
  fi
  date +%s
}
on_exit() {
  local rc=$?
  trap - EXIT INT TERM
  if [ "$rc" -eq 0 ]; then
    write_diagnostic "$CURRENT_STAGE" ok 0 || true
  else
    write_diagnostic "$CURRENT_STAGE" failed "$rc" || true
    if [ "${FULL_VALIDATION:-0}" = "1" ] && [ -n "${CURRENT_FULL_BATCH:-}" ]; then
      write_full_progress --current-batch "$CURRENT_FULL_BATCH" --failed-batch "$CURRENT_FULL_BATCH" || true
    fi
  fi
  cleanup_runtime || true
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

set_stage "SCRIPT_BOOTSTRAP"
set_stage "PREPARE_OUTPUT"
rm -f "$OUT/pilot-summary.json" "$OUT/gate.json" "$OUT/sample-summary.json" "$OUT/sample-gate.json"
rm -f "$OUT/full-progress.json" "$OUT/full-results.json" "$OUT/full-report.json" "$OUT/full-report.md" "$OUT/full-gate.json"
rm -rf "$OUT/full-batches"
rm -rf "$RAW_ROOT"
mkdir -p -m 700 "$RAW_DIR"

set_stage "CONFIG_VALIDATE"
case "$SAMPLE_COUNT" in
  0|1|2|3) ;;
  *) echo "Invalid SAMPLE_COUNT; refusing to run." >&2; exit 1 ;;
esac
case "$FULL_VALIDATION" in
  0|1) ;;
  *) echo "Invalid FULL_VALIDATION; refusing to run." >&2; exit 1 ;;
esac
case "$FULL_SHARD_MODE" in
  0|1) ;;
  *) echo "Invalid FULL_SHARD_MODE; refusing to run." >&2; exit 1 ;;
esac
if [ "$FULL_VALIDATION" = "1" ] && [ "$SAMPLE_COUNT" != "0" ]; then
  echo "Full validation requires SAMPLE_COUNT=0." >&2
  exit 1
fi
if [ "$FULL_SHARD_MODE" = "1" ]; then
  if [ "$FULL_VALIDATION" != "1" ]; then
    echo "Shard mode requires FULL_VALIDATION=1; refusing to run." >&2
    exit 1
  fi
  if [ -z "$FULL_BATCHES" ]; then
    echo "Shard mode requires explicit FULL_BATCHES ownership; refusing to run." >&2
    exit 1
  fi
  if [[ ! "$FULL_SHARD_ID" =~ ^shard_[0-9]{2}$ ]]; then
    echo "Invalid FULL_SHARD_ID; refusing to run." >&2
    exit 1
  fi
  for shard_hash_name in FULL_PLAN_SHA256 FULL_CONTEXT_SHA256 FULL_APK_MANIFEST_SHA256; do
    shard_hash_value="${!shard_hash_name}"
    if [[ ! "$shard_hash_value" =~ ^[0-9a-f]{64}$ ]]; then
      echo "Invalid $shard_hash_name for shard; refusing to run." >&2
      exit 1
    fi
  done
fi
for number_name in FULL_JOB_STARTED_EPOCH FULL_JOB_TIMEOUT_SECONDS FULL_JOB_WRAPUP_RESERVE_SECONDS; do
  number_value="${!number_name}"
  case "$number_value" in
    ''|*[!0-9]*) echo "Invalid $number_name; refusing to run." >&2; exit 1 ;;
  esac
done
if [ "$FULL_JOB_TIMEOUT_SECONDS" -le "$FULL_JOB_WRAPUP_RESERVE_SECONDS" ]; then
  echo "Full job wrap-up reserve exceeds job timeout; refusing to run." >&2
  exit 1
fi
if [[ ! "$UPSTREAM_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Invalid UPSTREAM_COMMIT; refusing to run." >&2
  exit 1
fi

set_stage "ADB_ROOT"
adb root >/dev/null
set_stage "ADB_WAIT_DEVICE"
adb wait-for-device
set_stage "ADB_BOOT_CHECK"
until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; do
  sleep 2
done
set_stage "ADB_ROOT_UID"
test "$(adb shell id -u | tr -d '\r')" = "0"

set_stage "APK_FIND"
APP_APK=$(find "$UPSTREAM/app/build/outputs/apk/app/debug" -maxdepth 1 -name '*.apk' | head -n 1)
TEST_APK=$(find "$UPSTREAM/app/build/outputs/apk/androidTest" -name '*.apk' | head -n 1)
test -n "$APP_APK"
test -n "$TEST_APK"
set_stage "APK_INSTALL_APP"
adb install -r "$APP_APK"
set_stage "APK_INSTALL_TEST"
adb install -r "$TEST_APK"

set_stage "APP_UID_RESOLVE"
APP_UID=$(adb shell pm list packages -U com.legado.app.debug | tr -d '\r' \
  | awk '$0 ~ /^package:com\.legado\.app\.debug uid:[0-9]+$/ { sub(/^.* uid:/, "", $0); if (uid == "") uid = $0 } END { if (uid != "") print uid }')
case "$APP_UID" in
  ''|*[!0-9]*)
    echo "Unable to resolve target app UID for network isolation." >&2
    exit 1
    ;;
esac

set_stage "RUNNER_RESOLVE"
RUNNER=$(adb shell pm list instrumentation | tr -d '\r' \
  | awk 'index($0, "target=com.legado.app.debug)") { if (runner == "") { sub(/^instrumentation:/, "", $1); runner = $1 } } END { if (runner != "") print runner }')
test -n "$RUNNER"

clear_proxy_and_logs() {
  set_stage "PROXY_CLEAR"
  adb shell settings put global http_proxy :0 >/dev/null 2>&1 || true
  adb shell settings delete global http_proxy >/dev/null 2>&1 || true
  for key in global_http_proxy_host global_http_proxy_port \
    global_http_proxy_exclusion_list global_proxy_pac_url \
    global_http_proxy_username global_http_proxy_password; do
    adb shell settings delete global "$key" >/dev/null 2>&1 || true
  done
  set_stage "DEBUG_LOG_SET_RUNTIME"
  adb shell setprop log.tag.sourceDebug ERROR >/dev/null
  set_stage "DEBUG_LOG_SET_PERSIST"
  # The runtime property is the effective filter for this run; the persisted
  # property only affects reboot persistence and may be unsupported on some
  # images. Its write is best-effort, but it is read back separately and must
  # be empty or ERROR (readback failure blocks) so a residual DEBUG cannot
  # survive a reboot.
  adb shell setprop persist.log.tag.sourceDebug ERROR >/dev/null 2>&1 || true
  set_stage "LOGCAT_LIMIT"
  adb shell logcat -b default -G 256K >/dev/null
  set_stage "LOGCAT_CLEAR"
  adb shell logcat -b default -c >/dev/null
  set_stage "DEBUG_LOG_VERIFY"
  require_debug_logging_disabled
}

require_debug_logging_disabled() {
  local runtime_value persist_value
  if ! runtime_value=$(adb shell getprop log.tag.sourceDebug | tr -d '\r'); then
    echo "Runtime source debug log property readback failed; refusing sampling." >&2
    exit 1
  fi
  if [ "$runtime_value" != "ERROR" ]; then
    echo "Source debug log suppression is not active; refusing sampling." >&2
    exit 1
  fi
  if ! persist_value=$(adb shell getprop persist.log.tag.sourceDebug | tr -d '\r'); then
    echo "Persisted source debug log property readback failed; refusing sampling." >&2
    exit 1
  fi
  case "$persist_value" in
    ''|ERROR) ;;
    *)
      echo "Persisted source debug log suppression is unsafe; refusing sampling." >&2
      exit 1
      ;;
  esac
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
      *) echo "System proxy settings are still active; refusing sampling." >&2; exit 1 ;;
    esac
  done
}

require_iptables_rule() {
  if ! adb shell "$1" >/dev/null 2>&1; then
    echo "Network policy verification failed; refusing sampling." >&2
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

run_full_validation() {
  local canary_baseline="$1"
  local canary_port="$2"
  local batch_id expected_count batch_timeout batch_status canary_now selected_batches
  local raw_log="$RAW_DIR/md3-instrumentation.raw"
  set_stage "FULL_PREPARE"
  test -f "$OUT/full-plan.json"
  test -f "$SNAPSHOT_FILE"
  if ! python3 -B "$FULL_TOOLS" verify-plan \
    --plan "$OUT/full-plan.json" \
    --snapshot "$SNAPSHOT_FILE" >/dev/null; then
    echo "Full validation plan failed verification; refusing sampling." >&2
    exit 1
  fi
  mkdir -p -m 700 "$OUT/full-batches"
  python3 -B - "$OUT/full-plan.json" "$OUT/full-validation-context.json" "${GITHUB_SHA:-}" "$UPSTREAM_COMMIT" <<'PY'
import json
import pathlib
import sys

plan = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
context = {
    "schema_version": 1,
    "kind": "legado-full-context",
    "git_commit": sys.argv[3],
    "upstream_commit": sys.argv[4],
    "snapshot_sha256": plan["snapshot_sha256"],
    "seed": plan["seed"],
    "batch_size": plan["batch_size"],
    "batch_ids": [batch["batch_id"] for batch in plan["batches"]],
}
pathlib.Path(sys.argv[2]).write_text(
    json.dumps(context, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
    newline="\n",
)
PY
  if [ -n "$FULL_RESUME_DIR" ]; then
    if [ -z "${GITHUB_SHA:-}" ]; then
      echo "Resume requires GITHUB_SHA to bind the prior artifact to this commit." >&2
      exit 1
    fi
    if ! python3 -B "$FULL_TOOLS" resume-batches \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" \
      --upstream-commit "$UPSTREAM_COMMIT" \
      --resume-dir "$FULL_RESUME_DIR" \
      --target-batch-dir "$OUT/full-batches" \
      --expected-git-commit "${GITHUB_SHA:-}" \
      --output "$OUT/full-resume.json" >/dev/null; then
      echo "Resume artifact verification failed; refusing sampling." >&2
      exit 1
    fi
    if [ "$FULL_SHARD_MODE" = "1" ] && [ -n "$FULL_BATCHES" ]; then
      # A shard keeps only the verified resumed batches it owns; remaining
      # owned batches are executed, unowned resume evidence is not staged.
      python3 - "$OUT/full-batches" "$FULL_BATCHES" <<'PRUNE'
import pathlib, sys
batch_dir = pathlib.Path(sys.argv[1])
owned = {item.strip() for item in sys.argv[2].split(",") if item.strip()}
for path in batch_dir.glob("full-batch-*.json"):
    bid = path.name[len("full-batch-"):]
    bid = bid[:-len(".gate.json")] if bid.endswith(".gate.json") else bid[:-len(".json")]
    if bid not in owned:
        path.unlink()
PRUNE
    fi
  fi
  if [ -n "$FULL_BATCHES" ]; then
    if ! selected_batches=$(python3 -B "$FULL_TOOLS" batch-list \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" \
      --select "$FULL_BATCHES" | tr -d '\r'); then
      echo "Invalid full batch selection; refusing sampling." >&2
      exit 1
    fi
  else
    if ! selected_batches=$(python3 -B "$FULL_TOOLS" batch-list \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" | tr -d '\r'); then
      echo "Full batch list failed; refusing sampling." >&2
      exit 1
    fi
  fi
  if [ -z "$selected_batches" ]; then
    echo "No full batches selected; refusing sampling." >&2
    exit 1
  fi
  write_full_progress

  # Snapshot the batch ids before iterating.  Do not use `while read ... <<<`
  # around the loop: adb shell commands inside the loop inherit stdin and may
  # consume the remaining here-string (skipping later batches).
  local -a full_batch_ids=()
  while IFS= read -r batch_id; do
    [ -n "$batch_id" ] || continue
    full_batch_ids+=("$batch_id")
  done <<< "$selected_batches"
  if [ "${#full_batch_ids[@]}" -eq 0 ]; then
    echo "No full batches parsed; refusing sampling." >&2
    exit 1
  fi

  for batch_id in "${full_batch_ids[@]}"; do
    if [ -f "$OUT/full-batches/full-batch-$batch_id.json" ]; then
      echo "Full batch $batch_id already verified from resume artifact; skipping duplicate execution." >&2
      continue
    fi
    set_stage "FULL_BATCH_PREPARE"
    if ! read -r expected_count batch_timeout < <(python3 -B "$FULL_TOOLS" batch-meta \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" \
      --batch-id "$batch_id" | tr -d '\r'); then
      echo "Full batch metadata failed; refusing sampling." >&2
      exit 1
    fi
    case "$expected_count" in
      ''|*[!0-9]*) echo "Invalid full batch sample count; refusing sampling." >&2; exit 1 ;;
    esac
    case "$batch_timeout" in
      ''|*[!0-9]*) echo "Invalid full batch timeout; refusing sampling." >&2; exit 1 ;;
    esac
    if [ "$expected_count" -lt 1 ] || [ "$expected_count" -gt 50 ] || [ "$batch_timeout" -lt 1 ]; then
      echo "Full batch metadata out of range; refusing sampling." >&2
      exit 1
    fi
    full_now=$(full_now_epoch)
    full_elapsed=$((full_now - FULL_JOB_STARTED_EPOCH))
    if [ "$full_elapsed" -lt 0 ]; then full_elapsed=0; fi
    full_remaining=$((FULL_JOB_TIMEOUT_SECONDS - full_elapsed - FULL_JOB_WRAPUP_RESERVE_SECONDS))
    if [ "$full_remaining" -lt "$batch_timeout" ]; then
      echo "Full validation job budget insufficient for next batch $batch_id (elapsed ${full_elapsed}s, remaining ${full_remaining}s, batch_timeout ${batch_timeout}s, reserve ${FULL_JOB_WRAPUP_RESERVE_SECONDS}s); preserving verified batches for same-commit resume." >&2
      break
    fi
    CURRENT_FULL_BATCH="$batch_id"
    rm -f "$RAW_DIR/full-batch-plan.json" "$RAW_DIR/full-batch-samples.json" \
      "$RAW_FULL_SUMMARY" "$RAW_FULL_SANITIZED" "$RAW_FULL_GATE"
    if ! python3 -B "$FULL_TOOLS" batch-plan \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" \
      --batch-id "$batch_id" \
      --output "$RAW_DIR/full-batch-plan.json" >/dev/null; then
      echo "Full batch sanitized plan failed; refusing sampling." >&2
      exit 1
    fi
    if ! python3 -B "$FULL_TOOLS" batch-samples \
      --plan "$OUT/full-plan.json" \
      --snapshot "$SNAPSHOT_FILE" \
      --batch-id "$batch_id" \
      --output "$RAW_DIR/full-batch-samples.json" >/dev/null; then
      echo "Full batch device plan failed; refusing sampling." >&2
      exit 1
    fi

    set_stage "FULL_BATCH_POLICY_VERIFY"
    require_proxy_disabled
    require_debug_logging_disabled
    require_external_policy
    if ! canary_alive; then
      echo "Host canary listener stopped before full batch; refusing sampling." >&2
      exit 1
    fi
    if ! canary_now=$(read_canary_hits); then
      echo "Host canary hit count missing or invalid; full batch evidence rejected." >&2
      exit 1
    fi
    if [ "$canary_now" -ne "$canary_baseline" ]; then
      echo "Host canary state changed before full batch; refusing sampling." >&2
      exit 1
    fi

    set_stage "FULL_BATCH_PUSH"
    adb push "$RAW_DIR/full-batch-samples.json" "$DEVICE_FILES/md3-pilot-samples.json" >/dev/null
    rm -f "$RAW_DIR/full-batch-samples.json"

    set_stage "FULL_BATCH_RUN"
    set +e
    timeout --foreground "$batch_timeout" adb shell am instrument -w -r \
      -e class io.legado.app.LegadoPilotFullBatchInstrumentedTest \
      -e md3Mode full \
      -e md3BatchId "$batch_id" \
      -e md3NetworkPolicyVerified true \
      -e md3ExpectedSamples "$expected_count" \
      -e md3CanaryHost 10.0.2.2 \
      -e md3CanaryPort "$canary_port" \
      -e md3Samples "$DEVICE_FILES/md3-pilot-samples.json" \
      -e md3Upstream "$UPSTREAM_COMMIT" \
      "$RUNNER" > "$raw_log" 2>&1
    batch_status=$?
    set -e
    rm -f "$raw_log"

    set_stage "FULL_BATCH_PULL"
    adb pull "$DEVICE_FILES/md3-pilot-sample-summary.json" "$RAW_FULL_SUMMARY" >/dev/null 2>&1 || true
    adb shell rm -f "$DEVICE_FILES/md3-pilot-samples.json" \
      "$DEVICE_FILES/md3-pilot-sample-summary.json" >/dev/null 2>&1 || true
    adb shell logcat -b default -c >/dev/null

    set_stage "FULL_BATCH_CANARY_VERIFY"
    if ! canary_alive; then
      echo "Host canary listener stopped unexpectedly; full batch evidence rejected." >&2
      exit 1
    fi
    if ! canary_now=$(read_canary_hits); then
      echo "Host canary hit count missing or invalid; full batch evidence rejected." >&2
      exit 1
    fi
    if [ "$canary_now" -gt "$canary_baseline" ]; then
      echo "Host canary was reached; full batch evidence rejected." >&2
      exit 1
    fi
    if [ "$canary_now" -ne "$canary_baseline" ]; then
      echo "Host canary hit count regressed; full batch evidence rejected." >&2
      exit 1
    fi

    set_stage "FULL_BATCH_RESULT_CHECK"
    if [ "$batch_status" -ne 0 ]; then
      echo "Full batch instrumentation failed with exit status $batch_status; raw output was not retained or uploaded." >&2
      exit "$batch_status"
    fi

    set_stage "FULL_BATCH_VERIFY"
    if [ ! -f "$RAW_FULL_SUMMARY" ]; then
      echo "Full batch summary missing; raw device summary was not copied into uploaded artifacts." >&2
      exit 1
    fi
    if ! python3 -B "$FULL_TOOLS" verify-batch \
      --summary "$RAW_FULL_SUMMARY" \
      --plan "$RAW_DIR/full-batch-plan.json" \
      --batch-id "$batch_id" \
      --upstream-commit "$UPSTREAM_COMMIT" \
      --expected-samples "$expected_count" \
      --max-samples 50 \
      --output "$RAW_FULL_GATE" \
      --sanitized-summary "$RAW_FULL_SANITIZED" >/dev/null; then
      echo "Full batch summary failed verification; raw device summary was not copied into uploaded artifacts." >&2
      rm -f "$RAW_FULL_SUMMARY" "$RAW_FULL_SANITIZED" "$RAW_FULL_GATE"
      exit 1
    fi
    test -s "$RAW_FULL_SANITIZED"

    set_stage "FULL_BATCH_INSTALL"
    install -m 600 "$RAW_FULL_SANITIZED" "$OUT/full-batches/full-batch-$batch_id.json"
    install -m 600 "$RAW_FULL_GATE" "$OUT/full-batches/full-batch-$batch_id.gate.json"
    rm -f "$RAW_FULL_SUMMARY" "$RAW_FULL_SANITIZED" "$RAW_FULL_GATE" \
      "$RAW_DIR/full-batch-plan.json"
    CURRENT_FULL_BATCH=""
    write_full_progress --current-batch "$batch_id"
  done

  if ! canary_alive; then
    echo "Host canary listener stopped unexpectedly; full validation evidence rejected." >&2
    exit 1
  fi
  if ! canary_now=$(read_canary_hits) || [ "$canary_now" -ne "$canary_baseline" ]; then
    echo "Host canary state changed after full batches; full validation evidence rejected." >&2
    exit 1
  fi
  stop_canary

  if [ "$FULL_SHARD_MODE" = "1" ]; then
    # Shard jobs only execute their owned frozen batches and emit a sanitized
    # shard document; central aggregation/merge runs once in the aggregate job
    # after strict ownership/status/APK/context verification.
    set_stage "FULL_INSTALL"
    if ! python3 - "$OUT" "$FULL_SHARD_ID" "$FULL_BATCHES" "$FULL_PLAN_SHA256" \
      "$FULL_CONTEXT_SHA256" "$FULL_APK_MANIFEST_SHA256" "$UPSTREAM_COMMIT" \
      "${GITHUB_SHA:-}" "${GITHUB_RUN_ID:-}" "${GITHUB_RUN_ATTEMPT:-}" <<'PY'
import hashlib
import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
shard_id, batches, plan_sha, context_sha, apk_sha, upstream, git_commit, run_id, run_attempt = sys.argv[2:11]
assigned = [item.strip() for item in batches.split(",") if item.strip()]
batch_dir = out / "full-batches"
verified = sorted(
    path.name[len("full-batch-"):-len(".json")]
    for path in batch_dir.glob("full-batch-batch_*.json")
    if path.is_file() and not path.name.endswith(".gate.json")
)
errors = []
if not assigned or len(assigned) != len(set(assigned)):
    errors.append("SHARD_ASSIGNED_BATCHES_INVALID")
if sorted(verified) != sorted(assigned):
    errors.append("SHARD_VERIFIED_BATCHES_INCOMPLETE")
plan_path = out / "full-plan.json"
actual_plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest() if plan_path.is_file() else ""
if actual_plan_sha != plan_sha:
    errors.append("SHARD_PLAN_SHA_MISMATCH")
context_path = out / "full-freeze-context.json"
actual_context_sha = hashlib.sha256(context_path.read_bytes()).hexdigest() if context_path.is_file() else ""
if actual_context_sha != context_sha:
    errors.append("SHARD_CONTEXT_SHA_MISMATCH")
verification_path = out / "apk-pair-verification.json"
apk_verified = False
if verification_path.is_file():
    try:
        apk_verified = json.loads(verification_path.read_text(encoding="utf-8")).get("valid") is True
    except Exception:
        apk_verified = False
if not apk_verified:
    errors.append("SHARD_APK_NOT_VERIFIED")
snapshot_sha = ""
if plan_path.is_file():
    try:
        snapshot_sha = json.loads(plan_path.read_text(encoding="utf-8")).get("snapshot_sha256", "")
    except Exception:
        snapshot_sha = ""
document = {
    "schema_version": 1,
    "kind": "legado-full-shard",
    "shard_id": shard_id,
    "status": "ok" if not errors else "failed",
    "errors": errors,
    "assigned_batches": assigned,
    "verified_batches": verified,
    "plan_sha256": plan_sha,
    "context_sha256": context_sha,
    "snapshot_sha256": snapshot_sha,
    "apk_manifest_sha256": apk_sha,
    "upstream_commit": upstream,
    "git_commit": git_commit,
    "run_id": str(run_id),
    "run_attempt": str(run_attempt),
    "timed_out": False,
    "isolation_ok": True,
    "apk_verified": apk_verified,
}
(out / "full-shard.json").write_text(
    json.dumps(document, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8", newline="\n",
)
raise SystemExit(0 if not errors else 1)
PY
    then
      write_full_progress || true
      echo "Full validation shard document verification failed." >&2
      exit 1
    fi
    write_full_progress || true
    set_stage "COMPLETE"
    return 0
  fi

  set_stage "FULL_AGGREGATE"
  if ! python3 -B "$FULL_TOOLS" aggregate \
    --plan "$OUT/full-plan.json" \
    --snapshot "$SNAPSHOT_FILE" \
    --upstream-commit "$UPSTREAM_COMMIT" \
    --batch-dir "$OUT/full-batches" \
    --output "$OUT/full-results.json" \
    --gate-output "$OUT/full-gate.json" >/dev/null; then
    write_full_progress || true
    echo "Full validation aggregation failed; incomplete or unverified batches were not merged." >&2
    exit 1
  fi

  set_stage "FULL_MERGE"
  rm -f "$OUT/full-report.json" "$OUT/full-report.md"
  if ! python3 -B "$FULL_TOOLS" merge \
    --snapshot "$SNAPSHOT_FILE" \
    --results "$OUT/full-results.json" \
    --import-output "$RAW_DIR/full-local-import.json" \
    --report-json "$OUT/full-report.json" \
    --report-md "$OUT/full-report.md" >/dev/null; then
    echo "Full validation local report generation failed; local import JSON was not retained." >&2
    exit 1
  fi
  rm -f "$RAW_DIR/full-local-import.json"

  set_stage "FULL_INSTALL"
  write_full_progress || true
  set_stage "COMPLETE"
}

clear_proxy_and_logs
set_stage "PROXY_VERIFY"
require_proxy_disabled
set_stage "SELF_POLICY_APPLY"
apply_self_policy
set_stage "SELF_POLICY_VERIFY"
require_self_policy

set_stage "DEVICE_FILES_CLEAN"
DEVICE_FILES=/sdcard/Android/data/com.legado.app.debug/files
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
set_stage "SELF_RUN"
set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.LegadoPilotInstrumentedTest \
  -e md3Upstream "$UPSTREAM_COMMIT" \
  "$RUNNER" > "$RAW_LOG" 2>&1
SELF_STATUS=$?
set -e
rm -f "$RAW_LOG"
if [ "$SELF_STATUS" -ne 0 ]; then
  echo "Self instrumentation failed with exit status $SELF_STATUS; raw output was not retained or uploaded." >&2
  exit "$SELF_STATUS"
fi
set_stage "SELF_PULL"
adb pull "$DEVICE_FILES/md3-pilot-summary.json" "$RAW_SELF_SUMMARY" >/dev/null 2>&1 || true
adb shell rm -f "$DEVICE_FILES/md3-pilot-summary.json" >/dev/null 2>&1 || true
test -f "$RAW_SELF_SUMMARY"
set_stage "SELF_VERIFY"
if ! python3 -B "$TOOLS" verify-self \
  --summary "$RAW_SELF_SUMMARY" \
  --upstream-commit "$UPSTREAM_COMMIT" \
  --output "$RAW_SELF_GATE" \
  --sanitized-summary "$RAW_SELF_SANITIZED" >/dev/null; then
  echo "Self summary failed verification; raw device summary was not copied into uploaded artifacts." >&2
  exit 1
fi
test -s "$RAW_SELF_SANITIZED"
set_stage "SELF_INSTALL"
install -m 600 "$RAW_SELF_SANITIZED" "$OUT/pilot-summary.json"
install -m 600 "$RAW_SELF_GATE" "$OUT/gate.json"

if [ "$SAMPLE_COUNT" = "0" ] && [ "$FULL_VALIDATION" != "1" ]; then
  rm -f "$OUT/sample-summary.json" "$OUT/sample-gate.json"
  adb shell logcat -b default -c >/dev/null
  set_stage "COMPLETE"
  exit 0
fi

if [ "$FULL_VALIDATION" != "1" ]; then
  set_stage "EXTERNAL_PREPARE"
  test -f "$OUT/pilot-samples.json"
  test -s "$OUT/sample-plan.json"
  python3 - "$OUT/pilot-samples.json" "$SAMPLE_COUNT" <<'PY'
import json, pathlib, sys
plan = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
expected = int(sys.argv[2])
if not isinstance(plan, list) or len(plan) != expected or not 1 <= len(plan) <= 3:
    raise SystemExit("pilot plan count mismatch; refusing external sampling")
PY
fi

# Switch from the self-test loopback policy to the external public-only policy.
set_stage "SELF_POLICY_REMOVE"
remove_self_policy
clear_proxy_and_logs
set_stage "PROXY_VERIFY"
require_proxy_disabled
set_stage "EXTERNAL_POLICY_APPLY"
apply_external_policy
set_stage "EXTERNAL_POLICY_VERIFY"
require_external_policy

set_stage "CANARY_START"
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
set_stage "CANARY_POSITIVE_CONTROL"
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

if [ "$FULL_VALIDATION" = "1" ]; then
  run_full_validation "$CANARY_BASELINE" "$CANARY_PORT"
  exit 0
fi

set_stage "PLAN_PUSH"
adb push "$OUT/pilot-samples.json" "$DEVICE_FILES/md3-pilot-samples.json" >/dev/null
rm -f "$OUT/pilot-samples.json"

# External samples execute in a separate instrumentation class under the
# verified public-only policy. No self-built local server exists in this class.
RAW_SAMPLE_SUMMARY="$RAW_DIR/sample-summary.raw.json"
RAW_SAMPLE_SANITIZED="$RAW_DIR/sample-summary.sanitized.json"
RAW_SAMPLE_GATE="$RAW_DIR/sample-gate.json"
set_stage "EXTERNAL_RUN"
set +e
timeout --foreground 1800 adb shell am instrument -w -r \
  -e class io.legado.app.LegadoPilotSampleInstrumentedTest \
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
set_stage "EXTERNAL_PULL"
adb pull "$DEVICE_FILES/md3-pilot-sample-summary.json" "$RAW_SAMPLE_SUMMARY" >/dev/null 2>&1 || true
adb shell rm -f "$DEVICE_FILES/md3-pilot-samples.json" \
  "$DEVICE_FILES/md3-pilot-sample-summary.json" >/dev/null 2>&1 || true
adb shell logcat -b default -c >/dev/null
set_stage "CANARY_VERIFY"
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
set_stage "EXTERNAL_RESULT_CHECK"
if [ "$SAMPLE_STATUS" -ne 0 ]; then
  echo "External instrumentation failed with exit status $SAMPLE_STATUS; raw output was not retained or uploaded." >&2
  exit "$SAMPLE_STATUS"
fi
set_stage "EXTERNAL_VERIFY"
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
set_stage "EXTERNAL_INSTALL"
install -m 600 "$RAW_SAMPLE_SANITIZED" "$OUT/sample-summary.json"
install -m 600 "$RAW_SAMPLE_GATE" "$OUT/sample-gate.json"
set_stage "COMPLETE"
