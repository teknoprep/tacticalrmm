#!/usr/bin/env bash
# RMM Backup — restore validation runner. Runs as root on a PROXMOX HOST (through its TRMM agent).
#
# Static script: no template markers, nothing is substituted into it. Everything it needs arrives
# in the environment (set by the dispatcher) or in the job document fetched over HTTPS with the
# one-run token. Secrets (restic repository password, storage secret) exist only in this process's
# memory, are never written to the log, and are never given to the guest VM: restic runs HERE.
#
#   RMM_BACKUP_API    base URL of the RMM API         RMM_BACKUP_TOKEN  one-run token (64 hex)
#   RMM_BACKUP_MODE   validate | sweep | provision | restore
#
# validate: clone the template into an isolated VM, prove its firewall (self-test, BEFORE any data),
#           restore the selected paths from the repository into a fresh zvol, attach it, boot, check
#           files + sample hashes (+ database load), then destroy the VM and the zvol and confirm.
# provision: build and prove the isolation network on this host (bridge rmmiso0 + nftables table
#           inet rmm_iso) without creating a VM, so an admin can set it up without waiting for a backup.
#           validate does the same automatically (ensure_isolation) before it creates a VM.
# restore:  WHOLE-SERVER restore into a new, empty VM (rmmr-*, its own vmid range, tag rmm-restore=<id>) that is KEPT
#           when it succeeded and the job says keep; destroyed on any failure. See runners/restore-engine.sh (included below).
# sweep:    destroy orphaned rmmv-* VMs (name prefix + vmid range + description tag + age must all
#           match), their leftover zvols and firewall files, and stale mounts.
#
# The runner reports OBSERVATIONS (check id, status, expected, observed). The verdict (pass/fail)
# is decided by the server from the list of checks alone.

# hard cap: the whole runner (lock wait included) is killed after 120 min (6 h for a whole-server restore); the EXIT trap still cleans up
if [ -z "${RMMV_CAPPED:-}" ]; then
  [ -r "$0" ] || { echo "cannot re-execute $0 under the time cap"; exit 2; }
  export RMMV_CAPPED=1
  CAP=7200; [ "${RMM_BACKUP_MODE:-}" = restore ] && CAP=21600   # a whole-server restore: 6 h hard cap
  exec timeout --signal=TERM --kill-after=300 "$CAP" bash "$0" "$@"
fi

set -u -o pipefail

# RMMV_DIRECT=1: started by the backend over SSH (no agent). The job document arrives base64 in
# RMMV_DOC_B64 (never in argv), reports go to stdout as "RMMV_EVT {json}" lines, and a line
# "RMMV_CANCEL" on stdin is the Stop button. No API URL / token is needed.
DIRECT="${RMMV_DIRECT:-0}"
API="${RMM_BACKUP_API:-}"
TOKEN="${RMM_BACKUP_TOKEN:-}"
if [ "$DIRECT" != 1 ] && { [ -z "$API" ] || [ -z "$TOKEN" ]; }; then echo "RMM_BACKUP_API / RMM_BACKUP_TOKEN not set"; exit 2; fi
if [ "$DIRECT" = 1 ]; then
  trap '' PIPE            # the backend going away must not kill the run
  exec 8<&0 0</dev/null   # keep stdin for the cancel watcher only; commands must not read it
fi
MODE="${RMM_BACKUP_MODE:-validate}"
case "$MODE" in validate|sweep|provision|restore) ;; *) echo "RMM_BACKUP_MODE must be validate, sweep, provision or restore"; exit 2 ;; esac
[ "$(id -u)" = 0 ] || { echo "must run as root on the Proxmox host"; exit 2; }
umask 077

BASE=/var/lib/rmm-validate
BIN="$BASE/bin"
mkdir -p "$BIN" "$BASE/cache" "$BASE/work" "$BASE/mnt" && chmod 700 "$BASE"
find "$BASE/work" -maxdepth 1 -name 'run-*' -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
W="$BASE/work/run-$$"; mkdir -p "$W"
LOG="$W/run.log"; : > "$LOG"
CANCEL_FLAG="$W/cancel.flag"
REPORT_URL="$API/backup/agent/validate/report/"

VMID=""; VM_TAG=""; DATA_VOL=""; MNT=""; MNT_ACTIVE=0; CHILD=""; POLL_PID=""
RESULT_STATUS=error; RESULT_MSG="runner stopped before it finished"; FW_FILE=""
LAST_T=$(date -u +%FT%TZ); CLEAN_DONE=0; GROOT=""; EVID=""

log() {
  if [ "$DIRECT" = 1 ]; then
    local l; l=$(printf '%s %s' "$(date -u +%FT%TZ)" "$*")
    printf '%s\n' "$l" >> "$LOG"; printf '%s\n' "$l" 2>/dev/null || true
  else
    printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$LOG"
  fi
}
ev_add() { EVID+="${EVID:+; }$*"; }
ISO_RB=""; iso_rollback() { :; }   # real definition further down; keeps an early exit from calling nothing

# ---------------------------------------------------------------- HTTP
http_get() {
  if command -v curl >/dev/null; then curl -fsSL --retry 3 -H "X-Backup-Token: $TOKEN" "$1"
  else wget -qO- --header="X-Backup-Token: $TOKEN" "$1"; fi
}
http_download() { if command -v curl >/dev/null; then curl -fsSL --retry 3 -o "$2" "$1"; else wget -qO "$2" "$1"; fi; }
post_file() { # file
  if [ "$DIRECT" = 1 ]; then { printf 'RMMV_EVT %s\n' "$(tr -d '\n' < "$1")"; } 2>/dev/null || true; return 0; fi
  if command -v curl >/dev/null; then
    curl -fsS --retry 3 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$1" "$REPORT_URL" >/dev/null
  else
    wget -qO- --header="X-Backup-Token: $TOKEN" --header="Content-Type: application/json" --post-file="$1" "$REPORT_URL" >/dev/null
  fi
}
post_json() { printf '%s' "$1" > "$W/post.json"; post_file "$W/post.json"; }
json_str() {
  local s
  s=$(printf '%s' "$1" | tr -d '\000-\010\013\014\016-\037')
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}; s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}

# grep -q on a pipe without SIGPIPE-ing the producer (pipefail would turn a match into a failure)
qgrep() { local d; d=$(cat); grep -q "$@" <<<"$d"; }

# report one finished check: id status expected observed [evidence]
chk() {
  local id=$1 st=$2 exp=$3 obs=$4 evi=${5:-} now
  now=$(date -u +%FT%TZ)
  log "check $id: $st | expected: $exp | observed: $obs"
  post_json "{\"phase\":\"check\",\"check\":{\"id\":$(json_str "$id"),\"status\":$(json_str "$st"),\"expected\":$(json_str "$exp"),\"observed\":$(json_str "$obs"),\"evidence\":$(json_str "$evi"),\"started\":$(json_str "$LAST_T"),\"finished\":$(json_str "$now")}}" \
    || log "warning: could not report check $id"
  LAST_T=$now
}

die() { RESULT_MSG="$*"; RESULT_STATUS=error; log "FATAL: $*"; exit 1; }

# run a long command so a TERM (time cap, cancel) is handled at once instead of after the command
bg() { "$@" & CHILD=$!; wait "$CHILD"; local rc=$?; CHILD=""; return $rc; }

cancelled() { [ -e "$CANCEL_FLAG" ]; }
need_go() { cancelled && { RESULT_STATUS=cancelled; RESULT_MSG="cancelled by an operator"; exit 143; }; return 0; }

# ---------------------------------------------------------------- final cleanup (always runs)
safe_destroy() { # vmid expected_run_id|"" -> 0 gone / destroyed, 1 refused or failed
  local v=$1 run=${2:-} cfg name desc
  [[ $v =~ ^[0-9]+$ ]] || return 1
  { [ "$v" -ge "$J_VMID_MIN" ] && [ "$v" -le "$J_VMID_MAX" ]; } || { log "refusing to destroy $v: outside $J_VMID_MIN-$J_VMID_MAX"; return 1; }
  if ! cfg=$(qm config "$v" 2>/dev/null); then return 0; fi   # does not exist: nothing to do
  name=$(printf '%s\n' "$cfg" | sed -n 's/^name: //p')
  desc=$(printf '%s\n' "$cfg" | sed -n 's/^description: //p' | sed 's/%3D/=/g;s/%3B/;/g;s/%20/ /g')
  [[ $name == rmmv-* ]] || { log "refusing to destroy $v: name '$name' lacks the rmmv- prefix"; return 1; }
  if [ -n "$run" ]; then
    [[ $desc == "rmmv-run=$run;"* ]] || { log "refusing to destroy $v: description tag is not rmmv-run=$run"; return 1; }
  else
    [[ $desc =~ ^rmmv-run=[0-9]+ ]] || { log "refusing to destroy $v: no rmmv-run tag"; return 1; }
  fi
  qm stop "$v" --timeout 30 >>"$LOG" 2>&1 || true
  qm destroy "$v" --purge --destroy-unreferenced-disks 1 >>"$LOG" 2>&1 || { log "qm destroy $v failed"; return 1; }
  rm -f "/etc/pve/firewall/$v.fw" 2>/dev/null || true
  return 0
}

# destroy a RESTORE VM: only an rmmr- name, inside the restore range, carrying this job's rmm-restore=<id> tag.
# (the validation sweep and safe_destroy above never touch these: other prefix, other range, other tag)
in_restore_range() { [[ ${J_RESTORE_VMID_MIN:-} =~ ^[0-9]+$ && ${J_RESTORE_VMID_MAX:-} =~ ^[0-9]+$ && $1 =~ ^[0-9]+$ ]] && [ "$1" -ge "$J_RESTORE_VMID_MIN" ] && [ "$1" -le "$J_RESTORE_VMID_MAX" ]; }
safe_destroy_restore() { # vmid -> 0 gone / destroyed, 1 refused or failed
  local v=$1 cfg name desc
  [[ $v =~ ^[0-9]+$ ]] || return 1
  in_restore_range "$v" || { log "refusing to destroy $v: outside the restore range ${J_RESTORE_VMID_MIN:-?}-${J_RESTORE_VMID_MAX:-?}"; return 1; }
  if ! cfg=$(qm config "$v" 2>/dev/null); then return 0; fi
  name=$(printf '%s\n' "$cfg" | sed -n 's/^name: //p')
  desc=$(printf '%s\n' "$cfg" | sed -n 's/^description: //p' | sed 's/%3D/=/g;s/%3B/;/g;s/%20/ /g')
  [[ $name == rmmr-* ]] || { log "refusing to destroy $v: name '$name' lacks the rmmr- prefix"; return 1; }
  [[ $desc == "rmm-restore=${J_RESTORE_ID:-x}" || $desc == "rmm-restore=${J_RESTORE_ID:-x};"* ]] || { log "refusing to destroy $v: description tag is not rmm-restore=${J_RESTORE_ID:-?}"; return 1; }
  qm stop "$v" --timeout 30 >>"$LOG" 2>&1 || true
  qm destroy "$v" --purge --destroy-unreferenced-disks 1 >>"$LOG" 2>&1 || { log "qm destroy $v failed"; return 1; }
  rm -f "/etc/pve/firewall/$v.fw" 2>/dev/null || true
  return 0
}

vm_gone() { # vmid
  [ ! -e "/etc/pve/qemu-server/$1.conf" ] || return 1
  [ ! -e "/etc/pve/nodes/$J_NODE/qemu-server/$1.conf" ] || return 1
  if [ -n "${J_STORAGE:-}" ] && pvesm list "$J_STORAGE" --vmid "$1" 2>/dev/null | awk 'NR>1' | qgrep .; then return 1; fi
  return 0
}

unmount_data() {
  if [ "$MNT_ACTIVE" = 1 ] && [ -n "$MNT" ]; then
    sync; umount "$MNT" >>"$LOG" 2>&1 || umount -l "$MNT" >>"$LOG" 2>&1 || true
    MNT_ACTIVE=0
  fi
  [ -n "$MNT" ] && rmdir "$MNT" 2>/dev/null || true
}

final_cleanup() {
  [ "$CLEAN_DONE" = 1 ] && return 0
  CLEAN_DONE=1
  iso_rollback   # an isolation change that never passed its post-check is undone, whatever stopped the run
  [ -n "$POLL_PID" ] && kill "$POLL_PID" 2>/dev/null
  [ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null
  unmount_data
  if [ -n "${NFS_MNT:-}" ] && mountpoint -q "$NFS_MNT" 2>/dev/null; then umount "$NFS_MNT" >>"$LOG" 2>&1 || umount -l "$NFS_MNT" >>"$LOG" 2>&1; rmdir "$NFS_MNT" 2>/dev/null; fi
  if [ "$MODE" = restore ]; then
    command -v rs_release >/dev/null && rs_release
    if [ -n "$VMID" ]; then
      if [ "$RESULT_STATUS" = ok ] && [ "${J_KEEP:-1}" = 1 ]; then
        log "restore succeeded: VM $VMID is KEPT (stopped, onboot 0)"
        ev_add "kept=1"
      else
        local ok=1 i
        safe_destroy_restore "$VMID" || ok=0
        for i in 1 2 3 4 5; do vm_gone "$VMID" && break; sleep 2; done
        if [ "$ok" = 1 ] && vm_gone "$VMID"; then
          chk cleanup pass "a failed or non-kept restore leaves nothing behind" "vm $VMID, its disks and its firewall file are gone"
        else
          chk cleanup fail "a failed or non-kept restore leaves nothing behind" "vm $VMID is still present or could not be destroyed (tag rmm-restore=${J_RESTORE_ID:-?}); destroy it from the restore page"
        fi
        [ -n "${RS_SCRATCH:-}" ] && rm -rf "$RS_SCRATCH"
      fi
    fi
  fi
  if [ "$MODE" = validate ]; then
    if [ -n "$VMID" ]; then
      local ok=1 i
      safe_destroy "$VMID" "$J_RUN_ID" || ok=0
      for i in 1 2 3 4 5; do vm_gone "$VMID" && break; sleep 2; done
      if [ "$ok" = 1 ] && vm_gone "$VMID"; then
        chk cleanup pass "VM and data volume destroyed and gone" "vm $VMID, its disks and its firewall file are gone"
      else
        chk cleanup fail "VM and data volume destroyed and gone" "vm $VMID is still present or could not be destroyed; the sweep retries it (tag rmmv-run=$J_RUN_ID)"
      fi
    else
      chk cleanup pass "VM and data volume destroyed and gone" "no VM was created"
    fi
  fi
}

on_exit() {
  local rc=$?
  trap - EXIT TERM INT HUP
  final_cleanup
  [ "$DIRECT" = 1 ] || live_final_flush   # the whole log reaches the live view before the result is posted
  if cancelled && [ "$RESULT_STATUS" != ok ]; then RESULT_STATUS=cancelled; fi
  python3 - "$RESULT_STATUS" "$RESULT_MSG" "$LOG" "$EVID" "${VMID:-}" "$W/iso.kv" > "$W/done.json" <<'PY'
import json, sys
st, msg, logf, evid, vmid, kv = sys.argv[1:7]
try:
    log = open(logf, errors="replace").read()[-60000:]
except OSError:
    log = ""
iso = {}
try:
    for line in open(kv, errors="replace"):
        k, _, v = line.rstrip("\n").partition("=")
        if k.startswith("resolved."):
            iso.setdefault("resolved", {})[k[9:]] = [x for x in v.split(",") if x]
        elif v in ("true", "false"):
            iso[k] = v == "true"
        elif k in ("allow_ips", "ports"):
            iso[k] = [x for x in v.split(",") if x]
        else:
            iso[k] = v
except OSError:
    pass
ev = {"summary": evid[:4000], "vmid": vmid}
if iso:
    ev["iso"] = iso
print(json.dumps({"phase": "done", "status": st, "message": msg[:1500], "log": log, "evidence": ev}))
PY
  post_file "$W/done.json" || echo "could not post the final report"
  live_cleanup
  rm -rf "$W"
  exit "$rc"
}
# ---------------------------------------------------------------- live log
# Every 10 s (and once more before the final report) the new bytes of the log go to
# $API/backup/agent/log/ as {token, offset, chunk}: offset = bytes already sent, chunk <= 64 KB cut at a line end.
# Best effort only: any failure here is swallowed and retried on the next tick; it never fails the run.
# State lives on tmpfs (/run) so a frozen filesystem cannot block it; the log is only read.
num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }
LIVE_PID=""
LIVE_DIR=$(mktemp -d /run/rmmb-live.XXXXXX 2>/dev/null || mktemp -d 2>/dev/null) || LIVE_DIR=""
live_flush() { # [final]: send what is new; without "final" only complete lines
  [ -n "$LIVE_DIR" ] || return 0
  local final=${1:-0} off size n cut tailn loops=0 c j
  off=$(cat "$LIVE_DIR/off" 2>/dev/null); off=$(num "$off")
  while [ $loops -lt 64 ]; do
    loops=$((loops + 1))
    size=$(stat -c %s "$LOG" 2>/dev/null) || return 0
    [ "$off" -lt "$size" ] || return 0
    [ $((size - off)) -gt 4194304 ] && off=$((size - 4194304))   # the server keeps 4 MB at most
    tail -c +$((off + 1)) "$LOG" 2>/dev/null | head -c 65536 > "$LIVE_DIR/buf" 2>/dev/null
    n=$(stat -c %s "$LIVE_DIR/buf" 2>/dev/null) || return 0
    [ "$n" -gt 0 ] || return 0
    cut=$n
    if [ "$(tail -c 1 "$LIVE_DIR/buf" | od -An -tx1 | tr -d ' \n')" != 0a ] && { [ "$final" != 1 ] || [ "$n" -ge 65536 ]; }; then
      if [ "$(wc -l < "$LIVE_DIR/buf")" -gt 0 ]; then
        tailn=$(tail -n 1 "$LIVE_DIR/buf" | wc -c); cut=$((n - tailn))
      elif [ "$final" != 1 ]; then return 0; fi   # one unfinished line: wait for its end
    fi
    head -c "$cut" "$LIVE_DIR/buf" > "$LIVE_DIR/chunk"
    if command -v iconv >/dev/null; then iconv -c -f UTF-8 -t UTF-8 < "$LIVE_DIR/chunk" > "$LIVE_DIR/clean" 2>/dev/null && mv -f "$LIVE_DIR/clean" "$LIVE_DIR/chunk"; fi
    c=$(cat "$LIVE_DIR/chunk" 2>/dev/null; printf x); c=${c%x}   # keep trailing newlines
    j=$(json_str "${c}x"); j="${j%x\"}\""
    printf '{"token":%s,"offset":%s,"chunk":%s}' "$(json_str "$TOKEN")" "$off" "$j" > "$LIVE_DIR/body"
    live_post "$LIVE_DIR/body" || return 0
    off=$((off + cut)); printf '%s' "$off" > "$LIVE_DIR/off"
  done
  return 0
}
live_post() { # file
  if command -v curl >/dev/null; then
    curl -fsS --max-time 20 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$1" "$API/backup/agent/log/" >/dev/null 2>&1
  else
    wget -qO- -T 20 --header="X-Backup-Token: $TOKEN" --header="Content-Type: application/json" --post-file="$1" "$API/backup/agent/log/" >/dev/null 2>&1
  fi
}
start_live_flusher() {
  [ -n "$LIVE_DIR" ] || return 0
  (
    trap 'exit 0' TERM
    while :; do
      sleep 10 & wait $!
      live_flush 0 || true
    done
  ) 9>&- >/dev/null 2>&1 &
  LIVE_PID=$!
}
live_final_flush() { # stop the flusher, then send the rest; call before the final report
  if [ -n "$LIVE_PID" ]; then kill "$LIVE_PID" 2>/dev/null; wait "$LIVE_PID" 2>/dev/null; LIVE_PID=""; fi
  live_flush 1 || true
  return 0
}
live_cleanup() {
  if [ -n "$LIVE_PID" ]; then kill "$LIVE_PID" 2>/dev/null; LIVE_PID=""; fi
  [ -n "$LIVE_DIR" ] && rm -rf "$LIVE_DIR"
  return 0
}

trap on_exit EXIT
trap 'exit 143' TERM INT HUP

# ---------------------------------------------------------------- job document
if [ "$DIRECT" = 1 ]; then
  DOC=$(printf '%s' "${RMMV_DOC_B64:-}" | base64 -d 2>/dev/null) && [ -n "$DOC" ] || die "no job document was supplied over SSH"
  unset RMMV_DOC_B64
else
  DOC=$(http_get "$API/backup/agent/validate/job/?as=env" 2>>"$LOG") || die "could not fetch the job from $API (expired token or API error)"
fi
while IFS= read -r line; do
  k=${line%%=*}; v=${line#*=}
  [[ $k =~ ^[A-Z0-9_]+$ ]] || continue
  printf -v "J_$k" '%s' "$(printf '%s' "$v" | base64 -d)"
done <<< "$DOC"
unset DOC
[ "${J_MODE:-}" = "$MODE" ] || die "the job document is for mode '${J_MODE:-?}' but this runner was started in mode '$MODE'"
post_json '{"phase":"start","message":"running"}' || true
log "run ${J_RUN_ID:-?} ($MODE) on node ${J_NODE:-?}"

# sanity of values that reach commands (the server validates them too)
[[ ${J_RUN_ID:-} =~ ^[0-9]+$ ]] || die "bad run id"
[[ ${J_NODE:-} =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "bad node"
[[ ${J_STORAGE:-} =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "bad storage"
ISO_MODE=${J_ISO_MODE:-none}
case "$ISO_MODE" in none|no-network|rule) ;; *) die "bad isolation mode '$ISO_MODE'" ;; esac
# the legacy bridge is only used by isolation mode 'none'
if [ "$ISO_MODE" = none ] && [ "$MODE" = validate ]; then [[ ${J_BRIDGE:-} =~ ^[A-Za-z][A-Za-z0-9_]*$ ]] || die "bad bridge"; fi
[[ ${J_VMID_MIN:-} =~ ^[0-9]+$ && ${J_VMID_MAX:-} =~ ^[0-9]+$ ]] || die "bad vmid range"
[ "$J_VMID_MIN" -ge 100 ] && [ "$J_VMID_MIN" -le "$J_VMID_MAX" ] || die "bad vmid range"

for t in python3 qm pvesm pvesh flock timeout sha256sum; do command -v "$t" >/dev/null || die "missing tool on the Proxmox host: $t"; done

# cancel poller (Stop button)
MAIN_PID=$$
start_cancel_poller() {
  if [ "$DIRECT" = 1 ]; then
    (
      trap 'exit 0' TERM
      while IFS= read -r l <&8; do
        if [ "$l" = RMMV_CANCEL ]; then : > "$CANCEL_FLAG"; kill -TERM "$MAIN_PID" 2>/dev/null; break; fi
      done
    ) >/dev/null 2>&1 &
    POLL_PID=$!
    return 0
  fi
  (
    trap 'exit 0' TERM
    while :; do
      sleep 15 & wait $!
      if http_get "$API/backup/agent/validate/cancel/" 2>/dev/null | qgrep '"cancel": *true'; then
        : > "$CANCEL_FLAG"
        kill -TERM "$MAIN_PID" 2>/dev/null
        break
      fi
    done
  ) 9>&- >/dev/null 2>&1 &
  POLL_PID=$!
}
start_cancel_poller
[ "$DIRECT" = 1 ] || start_live_flusher

# one validation at a time per Proxmox host
exec 9>"$BASE/lock"
if ! flock -n 9; then
  post_json '{"phase":"start","message":"waiting for another validation on this host"}' || true
  flock -w 600 9 || die "another validation held this host for over 10 minutes"
fi

# ---------------------------------------------------------------- isolation network (automatic)
# Mode 'rule': the guest NIC sits on a bridge this runner creates (rmmiso0, no physical port, own /24 out of
# 10.213.0.0/24 .. 10.213.9.0/24) and ONE nftables table (inet rmm_iso) forwards only what the rule allows,
# masquerades it, and drops everything the guests send to the host itself (GUI 8006, ssh 22, ...).
# Mode 'no-network': the VM gets no NIC at all (the guest agent works over virtio-serial). Mode 'none': the host's
# own legacy bridge, per-VM firewall only. This runner never runs ifreload, never edits /etc/network/interfaces,
# never flushes the ruleset and never touches a bridge that is not rmmiso0.
# Safety: a systemd timer (dead-man, 180 s) is armed BEFORE the first change and undoes exactly what this run
# created; it is cancelled only after a post-check (default route unchanged, RMM API still reachable) passes.
ISO_BR=rmmiso0; ISO_TABLE=rmm_iso
ISO_SUBNET=""; ISO_GW=""; ISO_ALLOW_ALL=(); ISO_SINGLES=(); ISO_PORTS=(); ISO_HOSTS=()
ISO_UNIT=""; ISO_RB=""; ISO_PREV=""; ISO_COMMITTED=0
ISO_ROUTE_BEFORE=""; ISO_API_BEFORE=0
iso_ev() { printf '%s=%s\n' "$1" "$(printf '%s' "$2" | tr '\n' ' ')" >> "$W/iso.kv"; }   # observations for the server
iso_fail() { # message: report, then stop (the EXIT trap rolls back whatever this run changed)
  iso_ev applied false; iso_ev error "$*"
  chk isolation_applied fail "isolation network ready and proven before any VM is created" "$*"
  die "isolation: $*"
}
iso_valid_ip() { python3 -c 'import ipaddress,sys; ipaddress.IPv4Network(sys.argv[1], strict=False)' "$1" 2>/dev/null; }
iso_local_addrs() { ip -4 -o addr show 2>/dev/null | awk '{sub(/\/.*/,"",$4); print $4}'; }

# Build the allow set. Host names are resolved HERE, now; a name that resolves to nothing fails the run
# before any VM exists. Everything resolved is recorded as evidence.
iso_resolve() {
  local x h ip found p mine
  ISO_ALLOW_ALL=(); ISO_SINGLES=(); ISO_PORTS=(); ISO_HOSTS=()
  while IFS= read -r x; do
    [ -n "$x" ] || continue
    [[ $x =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(/[0-9]+)?$ ]] && iso_valid_ip "$x" || iso_fail "bad allowed address '$x' in the rule"
    ISO_ALLOW_ALL+=("$x"); [[ $x == */* ]] || ISO_SINGLES+=("$x")
  done <<< "${J_ISO_ALLOW_IPS:-}"
  while IFS= read -r h; do
    [ -n "$h" ] || continue
    [[ $h =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,250}[A-Za-z0-9])?$ ]] || iso_fail "bad host name '$h' in the rule"
    if [[ $h =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then ISO_ALLOW_ALL+=("$h"); ISO_SINGLES+=("$h"); continue; fi
    found=""
    while read -r ip _; do
      [[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
      [[ ,$found, == *",$ip,"* ]] || found+="${found:+,}$ip"
    done < <(getent ahostsv4 "$h" 2>/dev/null)
    [ -n "$found" ] || iso_fail "the host name '$h' did not resolve to any address on this Proxmox host"
    iso_ev "resolved.$h" "$found"
    ISO_HOSTS+=("$h")
    IFS=, read -r -a _r <<< "$found"
    for ip in "${_r[@]}"; do ISO_ALLOW_ALL+=("$ip"); ISO_SINGLES+=("$ip"); done
  done <<< "${J_ISO_ALLOW_HOSTS:-}"
  [ "${#ISO_ALLOW_ALL[@]}" -gt 0 ] || iso_fail "the rule allows no address at all"
  mapfile -t ISO_ALLOW_ALL < <(printf '%s\n' "${ISO_ALLOW_ALL[@]}" | sed '/^$/d' | sort -u)
  mapfile -t ISO_SINGLES < <(printf '%s\n' "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}" | sed '/^$/d' | sort -u)
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    [[ $p =~ ^(tcp|udp)/[0-9]{1,5}$ ]] && [ "${p#*/}" -ge 1 ] && [ "${p#*/}" -le 65535 ] || iso_fail "bad port '$p' in the rule"
    ISO_PORTS+=("$p")
  done <<< "${J_ISO_ALLOW_PORTS:-}"
  [ "${#ISO_PORTS[@]}" -gt 0 ] || iso_fail "the rule allows no port"
  # a guest must never be allowed to reach this host itself through the rule
  mine=$(iso_local_addrs)
  for x in "${ISO_SINGLES[@]}"; do
    grep -qxF "$x" <<<"$mine" && iso_fail "the rule allows $x, which is an address of this Proxmox host"
  done
  iso_ev allow_ips "$(IFS=,; echo "${ISO_ALLOW_ALL[*]}")"
  iso_ev ports "$(IFS=,; echo "${ISO_PORTS[*]}")"
  return 0
}

iso_pick_subnet() { # prints a free 10.213.N.0/24 (N 0..9) that overlaps no route of this host, or fails
  python3 - "$ISO_BR" <<'PY'
import ipaddress, subprocess, sys
br = sys.argv[1]
nets = []
for line in subprocess.run(["ip", "-4", "route", "show"], capture_output=True, text=True).stdout.splitlines():
    parts = line.split()
    if not parts or parts[0] == "default":
        continue
    if "dev" in parts and parts[parts.index("dev") + 1] == br:
        continue
    try:
        nets.append(ipaddress.ip_network(parts[0], strict=False))
    except ValueError:
        pass
for i in range(10):
    cand = ipaddress.ip_network("10.213.%d.0/24" % i)
    if not any(cand.overlaps(n) for n in nets):
        print(cand)
        sys.exit(0)
sys.exit(1)
PY
}

iso_api_ok() { # the RMM API answers HTTP from this host
  local url=${J_API_URL:-${API:-}} code
  [ -n "$url" ] || return 0
  command -v curl >/dev/null || return 0
  code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "${url%/}/" 2>/dev/null); [ -n "$code" ] && [ "$code" != 000 ]
}

iso_nft_ok() { # the table is there and carries this run's allow set
  local t ip
  t=$(nft list table inet "$ISO_TABLE" 2>/dev/null) || return 1
  grep -q "iifname \"$ISO_BR\"" <<<"$t" || return 1
  for ip in "${ISO_ALLOW_ALL[@]}"; do grep -qF "$ip" <<<"$t" || return 1; done
  return 0
}

iso_rollback() { # undo this run's isolation change if it was never committed
  [ -n "$ISO_RB" ] && [ "$ISO_COMMITTED" = 0 ] && [ -e "$ISO_RB" ] || return 0
  log "isolation: rolling back what this run changed"
  bash "$ISO_RB" >>"$LOG" 2>&1 || log "isolation: the rollback script reported an error"
  systemctl stop "$ISO_UNIT.timer" >/dev/null 2>&1 || true
  iso_ev rolled_back true
  ISO_RB=""
}

# the dead-man: a rollback script holding exactly what this run is about to create, run by a systemd timer
iso_arm_deadman() { # br_exists old_fwd
  ISO_RB="$BASE/iso-rollback-$J_RUN_ID.sh"; ISO_PREV="$BASE/iso-prev-$J_RUN_ID.nft"; ISO_UNIT="rmmv-iso-deadman-$J_RUN_ID"
  command -v systemd-run >/dev/null && command -v systemctl >/dev/null || { ISO_RB=""; iso_fail "systemd-run is missing: refusing to change the network without a dead-man timer"; }
  if nft list table inet "$ISO_TABLE" > "$ISO_PREV" 2>/dev/null; then ISO_HAD_TABLE=1; else ISO_HAD_TABLE=0; rm -f "$ISO_PREV"; fi
  {
    echo '#!/bin/bash'
    echo "nft delete table inet $ISO_TABLE 2>/dev/null"
    [ "$ISO_HAD_TABLE" = 1 ] && echo "nft -f '$ISO_PREV' 2>/dev/null"
    [ "$1" = 0 ] && echo "ip link set $ISO_BR down 2>/dev/null; ip link del $ISO_BR 2>/dev/null"
    [ "$2" = 0 ] && echo "echo 0 > /proc/sys/net/ipv4/ip_forward"
    echo "rm -f '$ISO_RB' '$ISO_PREV'"
    echo "exit 0"
  } > "$ISO_RB" || { ISO_RB=""; iso_fail "cannot write the rollback script"; }
  chmod 700 "$ISO_RB"
  systemd-run --quiet --unit="$ISO_UNIT" --on-active=180 --collect /bin/bash "$ISO_RB" >>"$LOG" 2>&1 \
    || { rm -f "$ISO_RB" "$ISO_PREV"; ISO_RB=""; iso_fail "could not arm the dead-man timer: refusing to change the network"; }
  iso_ev deadman "armed 180s ($ISO_UNIT)"
}

ensure_isolation() {
  iso_ev mode "$ISO_MODE"; iso_ev rule "${J_ISO_RULE_NAME:-}"; iso_ev table "$ISO_TABLE"
  case "$ISO_MODE" in
    no-network)
      iso_ev applied true; iso_ev applied_at "$(date -u +%FT%TZ)"; iso_ev note "no NIC will be created; nothing to provision on the host"
      log "isolation: mode no-network (the VM gets no NIC)"; return 0 ;;
    none)
      iso_resolve
      iso_ev bridge "${J_BRIDGE:-}"; iso_ev applied true; iso_ev applied_at "$(date -u +%FT%TZ)"
      iso_ev note "legacy bridge $J_BRIDGE; per-VM firewall only"
      log "isolation: mode none (bridge $J_BRIDGE, per-VM firewall with full DROP policy)"; return 0 ;;
  esac
  # ---- mode rule
  local t; for t in nft ip python3 getent; do command -v "$t" >/dev/null || iso_fail "missing tool on the Proxmox host: $t"; done
  iso_resolve
  ISO_ROUTE_BEFORE=$(ip -4 route show default 2>/dev/null | sort)
  iso_api_ok && ISO_API_BEFORE=1 || log "isolation: the RMM API is not reachable from this host now; it will not be required after"
  iso_ev default_route_before "$ISO_ROUTE_BEFORE"
  local br_exists=0 old_fwd m addr
  if [ -e "/sys/class/net/$ISO_BR" ]; then
    [ -d "/sys/class/net/$ISO_BR/bridge" ] || iso_fail "$ISO_BR exists but is not a bridge; not touching it"
    br_exists=1
    for m in "/sys/class/net/$ISO_BR/brif/"*; do
      [ -e "$m" ] || continue
      m=${m##*/}
      if [ -e "/sys/class/net/$m/device" ] || ! [[ $m =~ ^(tap[0-9]+i[0-9]+|fwpr[0-9]+p[0-9]+|veth[A-Za-z0-9_.-]*)$ ]]; then
        iso_fail "$ISO_BR has a port that is not a VM interface ($m): a physical NIC on the isolation bridge would defeat it. Remove it by hand; nothing was changed"
      fi
    done
    addr=$(ip -4 -o addr show dev "$ISO_BR" 2>/dev/null | awk '{print $4}' | grep -E '^10\.213\.[0-9]+\.1/24$' | head -n 1)
    if [ -n "$addr" ]; then ISO_GW=${addr%/*}; ISO_SUBNET=$(python3 -c 'import ipaddress,sys;print(ipaddress.ip_network(sys.argv[1],strict=False))' "$addr"); fi
  fi
  if [ -z "$ISO_SUBNET" ]; then
    ISO_SUBNET=$(iso_pick_subnet) || iso_fail "no free subnet in 10.213.0.0/24 .. 10.213.9.0/24 (every one overlaps a route of this host)"
    ISO_GW=$(python3 -c 'import ipaddress,sys;print(next(ipaddress.ip_network(sys.argv[1]).hosts()))' "$ISO_SUBNET")
  fi
  iso_ev subnet "$ISO_SUBNET"; iso_ev gateway "$ISO_GW"; iso_ev bridge "$ISO_BR"
  iso_local_addrs | grep -qxF "$ISO_GW" && [ "$br_exists" = 0 ] && iso_fail "the gateway $ISO_GW is already an address of this host"
  old_fwd=$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null); old_fwd=${old_fwd:-0}
  iso_ev ip_forward_before "$old_fwd"; iso_ev created_bridge "$([ "$br_exists" = 0 ] && echo true || echo false)"
  # the nft file: this one table is deleted and recreated in a single transaction; no other table is read or written
  python3 - "$ISO_BR" "$ISO_TABLE" "$ISO_SUBNET" "$old_fwd" "${ISO_ALLOW_ALL[*]}" "${ISO_PORTS[*]}" > "$W/rmm_iso.nft" <<'PY' || iso_fail "could not render the firewall table"
import ipaddress, sys
br, table, subnet, fwd, ips, ports = sys.argv[1:7]
ipaddress.ip_network(subnet)
ips = ips.split()
for i in ips:
    ipaddress.IPv4Network(i, strict=False)
tcp = sorted({int(p.split("/")[1]) for p in ports.split() if p.startswith("tcp/")})
udp = sorted({int(p.split("/")[1]) for p in ports.split() if p.startswith("udp/")})
q = lambda v: '"%s"' % v
out = ["table inet %s" % table, "delete table inet %s" % table, "table inet %s {" % table]
out += ["  chain input {", "    type filter hook input priority -5; policy accept;",
        "    iifname %s counter drop" % q(br), "  }"]
out += ["  chain forward {", "    type filter hook forward priority -5; policy accept;",
        "    oifname %s ct state established,related accept" % q(br)]
dst = "{ %s }" % ", ".join(ips)
if tcp:
    out.append("    iifname %s ip saddr %s ip daddr %s tcp dport { %s } accept" % (q(br), subnet, dst, ", ".join(map(str, tcp))))
if udp:
    out.append("    iifname %s ip saddr %s ip daddr %s udp dport { %s } accept" % (q(br), subnet, dst, ", ".join(map(str, udp))))
out += ["    iifname %s counter drop" % q(br), "    oifname %s counter drop" % q(br)]
if fwd == "0":   # the host was not forwarding at all: keep it that way for everything that is not ours
    out.append("    iifname != %s oifname != %s counter drop" % (q(br), q(br)))
out += ["  }", "  chain postrouting {", "    type nat hook postrouting priority srcnat; policy accept;",
        "    ip saddr %s oifname != %s masquerade" % (subnet, q(br)), "  }", "}"]
print("\n".join(out))
PY
  nft -c -f "$W/rmm_iso.nft" >>"$LOG" 2>&1 || iso_fail "nft rejected the generated table (nothing was applied)"
  # ---- from here on the dead-man protects the host
  iso_arm_deadman "$br_exists" "$old_fwd"
  if [ "$br_exists" = 0 ]; then
    ip link add "$ISO_BR" type bridge >>"$LOG" 2>&1 || iso_fail "could not create the bridge $ISO_BR"
    ip addr add "$ISO_GW/${ISO_SUBNET#*/}" dev "$ISO_BR" >>"$LOG" 2>&1 || iso_fail "could not address $ISO_BR"
  elif ! ip -4 -o addr show dev "$ISO_BR" | grep -qF " $ISO_GW/"; then
    ip addr add "$ISO_GW/${ISO_SUBNET#*/}" dev "$ISO_BR" >>"$LOG" 2>&1 || iso_fail "could not address $ISO_BR"
  fi
  ip link set "$ISO_BR" up >>"$LOG" 2>&1 || iso_fail "could not bring $ISO_BR up"
  if [ "$old_fwd" = 0 ]; then echo 1 > /proc/sys/net/ipv4/ip_forward || iso_fail "could not enable ip_forward"; fi
  nft -f "$W/rmm_iso.nft" >>"$LOG" 2>&1 || iso_fail "nft could not load the table"
  # ---- post-check, then (and only then) cancel the dead-man
  local route_after; route_after=$(ip -4 route show default 2>/dev/null | sort)
  iso_ev default_route_after "$route_after"; iso_ev ip_forward_after "$(cat /proc/sys/net/ipv4/ip_forward)"
  [ "$route_after" = "$ISO_ROUTE_BEFORE" ] || iso_fail "post-check: the default route changed; rolled back"
  if [ "$ISO_API_BEFORE" = 1 ]; then iso_api_ok || iso_fail "post-check: the RMM API is no longer reachable from this host; rolled back"; fi
  ip -o link show "$ISO_BR" | grep -qE '<[^>]*\bUP\b' || iso_fail "post-check: $ISO_BR is not up; rolled back"
  iso_nft_ok || iso_fail "post-check: the table inet $ISO_TABLE is not in place as generated; rolled back"
  ISO_COMMITTED=1
  systemctl stop "$ISO_UNIT.timer" >>"$LOG" 2>&1 || true
  rm -f "$ISO_RB" "$ISO_PREV"
  iso_ev api_reachable "$([ "$ISO_API_BEFORE" = 1 ] && echo true || echo not-required)"
  iso_ev applied true; iso_ev applied_at "$(date -u +%FT%TZ)"
  log "isolation: $ISO_BR $ISO_GW/${ISO_SUBNET#*/} up, table inet $ISO_TABLE loaded (allow: ${ISO_ALLOW_ALL[*]}; ports: ${ISO_PORTS[*]}); dead-man cancelled"
}

# ---------------------------------------------------------------- vm helpers
in_range() { [[ $1 =~ ^[0-9]+$ ]] && [ "$1" -ge "$J_VMID_MIN" ] && [ "$1" -le "$J_VMID_MAX" ]; }

epoch_of_tag() { # description (decoded) -> epoch or ""
  [[ $1 =~ rmmv-run=[0-9]+\;t=([0-9]+) ]] && printf '%s' "${BASH_REMATCH[1]}"
}

sweep_orphans() {
  local v cfg name desc t now age max=$(( ${J_MAX_AGE_MINUTES:-130} * 60 )) n_vm=0 n_vol=0 n_fw=0 n_mnt=0 m vol id
  now=$(date +%s)
  # VMs: name prefix AND vmid in range AND description tag AND older than the maximum run age
  while read -r v _; do
    [[ $v =~ ^[0-9]+$ ]] || continue
    in_range "$v" || continue
    in_restore_range "$v" && continue   # kept restore VMs live in their own range; never swept (also if an admin overlaps the ranges)
    cfg=$(qm config "$v" 2>/dev/null) || continue
    name=$(printf '%s\n' "$cfg" | sed -n 's/^name: //p')
    [[ $name == rmmr-* ]] && continue   # a restore VM is never an orphan of a validation run
    [[ $name == rmmv-* ]] || continue
    desc=$(printf '%s\n' "$cfg" | sed -n 's/^description: //p' | sed 's/%3D/=/g;s/%3B/;/g;s/%20/ /g')
    t=$(epoch_of_tag "$desc")
    if [ -z "$t" ]; then log "sweep: $v ($name) has no usable age tag; left alone"; continue; fi
    age=$(( now - t ))
    if [ "$age" -le "$max" ]; then log "sweep: $v ($name) is ${age}s old, younger than the cap; left alone"; continue; fi
    log "sweep: destroying orphan $v ($name), ${age}s old"
    if safe_destroy "$v" ""; then n_vm=$((n_vm+1)); fi
  done < <(qm list 2>/dev/null | awk 'NR>1{print $1}')
  # zvols of ids in range whose VM is gone
  while read -r vol _; do
    [[ $vol =~ :vm-([0-9]+)-disk- ]] || continue
    id=${BASH_REMATCH[1]}
    in_range "$id" || continue
    in_restore_range "$id" && continue
    [ -e "/etc/pve/qemu-server/$id.conf" ] && continue
    log "sweep: freeing orphan volume $vol"
    pvesm free "$vol" >>"$LOG" 2>&1 && n_vol=$((n_vol+1))
  done < <(pvesm list "$J_STORAGE" 2>/dev/null | awk 'NR>1{print $1}')
  # firewall files without a VM
  for f in /etc/pve/firewall/*.fw; do
    [ -e "$f" ] || continue
    id=$(basename "$f" .fw)
    in_range "$id" || continue
    in_restore_range "$id" && continue
    [ -e "/etc/pve/qemu-server/$id.conf" ] && continue
    rm -f "$f" && n_fw=$((n_fw+1))
  done
  # stale mounts from a killed runner (never the current run's)
  for m in "$BASE"/mnt/*; do
    [ -d "$m" ] || continue
    [ "$(basename "$m")" = "${J_RUN_ID:-}" ] && continue
    if mountpoint -q "$m"; then umount "$m" >>"$LOG" 2>&1 || umount -l "$m" >>"$LOG" 2>&1; fi
    mountpoint -q "$m" || { rmdir "$m" 2>/dev/null; n_mnt=$((n_mnt+1)); }
  done
  log "sweep done: $n_vm VM(s), $n_vol volume(s), $n_fw firewall file(s), $n_mnt mount(s)"
  ev_add "sweep vm=$n_vm vol=$n_vol fw=$n_fw mnt=$n_mnt"
}

if [ "$MODE" = provision ]; then
  need_go
  ensure_isolation
  case "$ISO_MODE" in
    rule) obs="bridge $ISO_BR $ISO_GW, subnet $ISO_SUBNET, table inet $ISO_TABLE in place; allow ${ISO_ALLOW_ALL[*]} ports ${ISO_PORTS[*]}; INPUT from $ISO_BR dropped" ;;
    *) obs="mode $ISO_MODE: nothing to provision on the host" ;;
  esac
  chk isolation_applied pass "isolation network provisioned and proven on this host, no VM created" "$obs" "table=$ISO_TABLE"
  ev_add "provision mode=$ISO_MODE subnet=${ISO_SUBNET:-none}"
  RESULT_STATUS=ok; RESULT_MSG="isolation network ready: ${ISO_SUBNET:-no host network needed}"; exit 0
fi

# destroy a KEPT restore VM (the Destroy button): same guards as the failure path of a restore
if [ "$MODE" = restore ] && [ "${J_ACTION:-}" = destroy ]; then
  need_go
  [[ ${J_VMID:-} =~ ^[0-9]+$ ]] || die "the job names no VM to destroy"
  [[ ${J_RESTORE_ID:-} =~ ^[0-9]+$ ]] || die "the job has no restore id"
  if safe_destroy_restore "$J_VMID" && { for i in 1 2 3 4 5; do vm_gone "$J_VMID" && break; sleep 2; done; vm_gone "$J_VMID"; }; then
    chk cleanup pass "the kept restore VM is destroyed" "vm $J_VMID, its disks and its firewall file are gone"
    RESULT_STATUS=ok; RESULT_MSG="VM $J_VMID destroyed"; exit 0
  fi
  chk cleanup fail "the kept restore VM is destroyed" "vm $J_VMID could not be destroyed (refused or failed; see the log)"
  die "destroy failed"
fi

sweep_orphans
if [ "$MODE" = sweep ]; then RESULT_STATUS=ok; RESULT_MSG="sweep finished: $EVID"; exit 0; fi

# ================================================================= validate / restore (shared: tools, restic, repository)
need_go
if [ "$MODE" = validate ]; then
  [[ ${J_SNAPSHOT_ID:-} =~ ^[0-9a-f]{64}$ ]] || die "the job document has no full snapshot id"
  [ -n "${J_PATHS:-}" ] || die "the job document has no paths"
  [[ ${J_TEMPLATE_VMID:-} =~ ^[0-9]+$ ]] || die "bad template id"
  J_OS=${J_OS:-linux}; case "$J_OS" in linux|windows) ;; *) die "bad os" ;; esac
  mapfile -t PATHS <<< "$J_PATHS"
  for p in "${PATHS[@]}"; do [[ $p == /* && $p != *$'\n'* && $p != */../* && $p != */.. ]] || die "bad path in the job"; done
  SAMPLE_N=${J_SAMPLE_FILES:-20}; SAMPLE_MB=${J_SAMPLE_MAX_MB:-200}
  [[ $SAMPLE_N =~ ^[0-9]+$ && $SAMPLE_MB =~ ^[0-9]+$ ]] || die "bad sample settings"
  MAXGB=${J_MAX_RESTORE_GB:-0}; [[ $MAXGB =~ ^[0-9]+$ ]] && [ "$MAXGB" -gt 0 ] || die "bad max_restore_gb"
  FREEPCT=${J_MIN_FREE_PCT:-25}
  if [ "$J_OS" = windows ]; then FS=ntfs; command -v mkfs.ntfs >/dev/null && command -v ntfs-3g >/dev/null || die "Windows validation needs ntfs-3g and ntfsprogs on the Proxmox host"
  else FS=ext4; command -v mkfs.ext4 >/dev/null || die "mkfs.ext4 missing"; fi
fi

# ---- restic (pinned + verified, same as the backup runner)
case "$(uname -m)" in x86_64|amd64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) die "unsupported CPU $(uname -m)" ;; esac
verify() { local got; got=$(sha256sum "$1" | cut -d' ' -f1); [ "$got" = "$2" ] || { log "checksum mismatch for $1"; return 1; }; }
RESTIC="$BIN/restic-$J_RESTIC_VERSION"
if [ ! -x "$RESTIC" ]; then
  log "installing restic $J_RESTIC_VERSION"
  sha_var="J_SHA_RESTIC_LINUX_$(echo "$ARCH" | tr a-z A-Z)"
  tmp="$W/restic.bz2"
  http_download "https://github.com/restic/restic/releases/download/v$J_RESTIC_VERSION/restic_${J_RESTIC_VERSION}_linux_$ARCH.bz2" "$tmp" || die "restic download failed"
  verify "$tmp" "${!sha_var}" || die "restic download failed its checksum"
  python3 -c 'import bz2,sys; sys.stdout.buffer.write(bz2.open(sys.argv[1]).read())' "$tmp" > "$RESTIC.new" || die "could not unpack restic"
  chmod 755 "$RESTIC.new" && mv "$RESTIC.new" "$RESTIC" && rm -f "$tmp"
fi
RCLONE="$BIN/rclone-$J_RCLONE_VERSION"
need_rclone() {
  [ -x "$RCLONE" ] && return 0
  log "installing rclone $J_RCLONE_VERSION"
  local sha_var="J_SHA_RCLONE_LINUX_$(echo "$ARCH" | tr a-z A-Z)" tmp="$W/rclone.zip"
  http_download "https://downloads.rclone.org/v$J_RCLONE_VERSION/rclone-v$J_RCLONE_VERSION-linux-$ARCH.zip" "$tmp" || die "rclone download failed"
  verify "$tmp" "${!sha_var}" || die "rclone download failed its checksum"
  python3 -c 'import zipfile,sys; sys.stdout.buffer.write(zipfile.ZipFile(sys.argv[1]).read(sys.argv[2]))' "$tmp" "rclone-v$J_RCLONE_VERSION-linux-$ARCH/rclone" > "$RCLONE.new" || die "could not unpack rclone"
  chmod 755 "$RCLONE.new" && mv "$RCLONE.new" "$RCLONE" && rm -f "$tmp"
}

# ---- repository (read only; the password lives in this process's environment only)
join_path() { local out="" p; for p in "$@"; do p=${p#/}; p=${p%/}; [ -n "$p" ] && out="${out:+$out/}$p"; done; printf '%s' "$out"; }
export RESTIC_PASSWORD="$J_REPO_PASSWORD"
export RESTIC_CACHE_DIR="$BASE/cache"
RESTIC_OPTS=()
rclone_remote() {
  need_rclone
  : > "$W/rclone.conf"; export RCLONE_CONFIG="$W/rclone.conf"
  export RCLONE_CONFIG_RMMB_TYPE="$1" RCLONE_CONFIG_RMMB_HOST="$J_D_HOST"
  [ "${J_D_PORT:-0}" != 0 ] && export RCLONE_CONFIG_RMMB_PORT="$J_D_PORT"
  local user="$J_D_USERNAME"
  if [ "$1" = smb ] && [[ $user == *\\* ]]; then export RCLONE_CONFIG_RMMB_DOMAIN="${user%%\\*}"; user="${user#*\\}"; fi
  [ -n "$user" ] && export RCLONE_CONFIG_RMMB_USER="$user"
  if [ -n "$J_D_SECRET" ]; then
    RCLONE_CONFIG_RMMB_PASS=$(printf '%s' "$J_D_SECRET" | "$RCLONE" obscure -) || die "rclone obscure failed"
    export RCLONE_CONFIG_RMMB_PASS
  fi
  if [ "$1" = ftp ] && [ "${J_D_TLS:-0}" = 1 ]; then export RCLONE_CONFIG_RMMB_EXPLICIT_TLS=true; fi
  RESTIC_OPTS+=(-o "rclone.program=$RCLONE")
}
case "$J_D_PROVIDER" in
  s3)
    ep="$J_D_ENDPOINT"; [ -n "$ep" ] || ep="https://s3.${J_D_REGION:-us-east-1}.amazonaws.com"
    export AWS_ACCESS_KEY_ID="$J_D_USERNAME" AWS_SECRET_ACCESS_KEY="$J_D_SECRET" AWS_DEFAULT_REGION="${J_D_REGION:-us-east-1}"
    export RESTIC_REPOSITORY="s3:${ep%/}/$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")" ;;
  smb|ftp|sftp) rclone_remote "$J_D_PROVIDER"; export RESTIC_REPOSITORY="rclone:rmmb:$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")" ;;
  nfs)
    command -v mount.nfs >/dev/null || die "NFS location, but mount.nfs is not installed"
    NFS_MNT="$BASE/mnt/nfs-$J_RUN_ID"; mkdir -p "$NFS_MNT"
    mount -t nfs -o ro,soft,timeo=600,retrans=3 "$J_D_HOST:/${J_D_SHARE#/}" "$NFS_MNT" >>"$LOG" 2>&1 || die "NFS mount failed"
    export RESTIC_REPOSITORY="$NFS_MNT/$(join_path "$J_D_PATH" "$J_REPO_PATH")" ;;
  local) export RESTIC_REPOSITORY="/$(join_path "$J_D_PATH" "$J_REPO_PATH")" ;;
  *) die "unknown location type '$J_D_PROVIDER'" ;;
esac
unset J_D_SECRET J_REPO_PASSWORD
log "repository: ${RESTIC_REPOSITORY%%@*}"
r() { "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} "$@"; }
r cat config >/dev/null 2>>"$LOG" || die "cannot open the repository (read only; nothing was created)"
[ "$MODE" = restore ] || r snapshots --json "$J_SNAPSHOT_ID" >/dev/null 2>>"$LOG" || die "snapshot ${J_SNAPSHOT_ID:0:8} not found in the repository"

#@include restore-engine.sh
#@include proxmox-restore-flow.sh

# ---- size and the sample, from the repository listing (no data is read yet)
need_go
log "listing snapshot ${J_SNAPSHOT_ID:0:8}"
bg r ls --json --recursive "$J_SNAPSHOT_ID" -- "${PATHS[@]}" > "$W/ls.jsonl" 2>>"$LOG" || die "restic ls failed"
python3 - "$W/ls.jsonl" "$SAMPLE_N" "$SAMPLE_MB" "$J_RUN_ID" > "$W/plan.txt" 3> "$W/sample.txt" <<'PY' || die "could not read the snapshot listing"
import json, random, sys
src, n, mb, run = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
files = []
for line in open(src, errors="replace"):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if d.get("type") == "file" and isinstance(d.get("path"), str):
        files.append((d["path"], int(d.get("size") or 0)))
files = sorted(set(files))
total = sum(s for _, s in files)
eligible = [p for p, s in files if 0 < s <= mb * 1048576 and "\n" not in p and "\\" not in p]
pick = random.Random("rmmv-%s" % run).sample(eligible, min(n, len(eligible)))
with open(3, "w") as out:
    for p in sorted(pick):
        out.write(p + "\n")
print("count=%d bytes=%d eligible=%d sample=%d" % (len(files), total, len(eligible), len(pick)))
PY
EXPECT_COUNT=$(sed -n 's/.*count=\([0-9]*\).*/\1/p' "$W/plan.txt"); EXPECT_BYTES=$(sed -n 's/.*bytes=\([0-9]*\).*/\1/p' "$W/plan.txt")
EXPECT_COUNT=${EXPECT_COUNT:-0}; EXPECT_BYTES=${EXPECT_BYTES:-0}
mapfile -t SAMPLE < "$W/sample.txt"
log "snapshot holds $EXPECT_COUNT file(s), $EXPECT_BYTES bytes; sample of ${#SAMPLE[@]}"
[ "$EXPECT_COUNT" -gt 0 ] || die "the selected paths contain no files in this snapshot"
# zvol size = listing x 1.2 + 256 MiB of filesystem overhead, rounded up to whole GiB
NEED_GB=$(python3 -c 'import sys,math;print(max(1,math.ceil((int(sys.argv[1])*1.2+256*1048576)/1073741824)))' "$EXPECT_BYTES")
[ "$NEED_GB" -le "$MAXGB" ] || die "refused: restore needs $NEED_GB GB, above this schedule's limit of $MAXGB GB"
[ "$NEED_GB" -le "${J_DISK_QUOTA_GB:-$MAXGB}" ] || die "refused: restore needs $NEED_GB GB, above the host disk quota"
read -r _ _ _ ptotal _ pavail _ < <(pvesm status --storage "$J_STORAGE" 2>/dev/null | awk 'NR==2')
[[ ${ptotal:-} =~ ^[0-9]+$ && ${pavail:-} =~ ^[0-9]+$ && $ptotal -gt 0 ]] || die "cannot read the free space of storage $J_STORAGE"
FREE_AFTER=$(python3 -c 'import sys;t,a,n=map(int,sys.argv[1:4]);print(int(100*(a-n*1048576)/t))' "$ptotal" "$pavail" "$NEED_GB")
[ "$FREE_AFTER" -ge "$FREEPCT" ] || die "refused: storage $J_STORAGE would have ${FREE_AFTER}% free after allocating $NEED_GB GB (minimum ${FREEPCT}%)"
ev_add "snapshot=${J_SNAPSHOT_ID:0:12} files=$EXPECT_COUNT bytes=$EXPECT_BYTES zvol_gb=$NEED_GB pool_free_after=${FREE_AFTER}%"

# ---- the isolation network, automatic: idempotent, fails safe, rolls back what this run created
need_go
ensure_isolation

# ---- pick a free VM id inside the reserved range
pick_vmid() {
  local taken v
  taken=$(pvesh get /cluster/resources --type vm --output-format json 2>/dev/null | python3 -c 'import sys,json;print(" ".join(str(x.get("vmid")) for x in json.load(sys.stdin)))' 2>/dev/null) || taken=""
  for ((v=J_VMID_MIN; v<=J_VMID_MAX; v++)); do
    [[ " $taken " == *" $v "* ]] && continue
    [ -e "/etc/pve/qemu-server/$v.conf" ] && continue
    [ -e "/etc/pve/lxc/$v.conf" ] && continue
    [ -e "/etc/pve/firewall/$v.fw" ] && continue
    pvesm list "$J_STORAGE" --vmid "$v" 2>/dev/null | awk 'NR>1' | qgrep . && continue
    printf '%s' "$v"; return 0
  done
  return 1
}
CAND=$(pick_vmid) || die "no free VM id in $J_VMID_MIN-$J_VMID_MAX"
in_range "$CAND" || die "refusing VM id $CAND: outside the reserved range"
qm config "$J_TEMPLATE_VMID" 2>/dev/null | qgrep '^template: 1' || die "VM $J_TEMPLATE_VMID is not a template on this host"
HOSTSLUG=$(printf '%s' "${J_HOST:-host}" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n-' '-' | cut -c1-20 | sed 's/-*$//')
VM_NAME="rmmv-$J_RUN_ID-${HOSTSLUG:-host}"
VM_TAG="rmmv-run=$J_RUN_ID;t=$(date +%s)"
post_json "{\"phase\":\"vm\",\"vmid\":$CAND,\"vm_name\":$(json_str "$VM_NAME")}" || die "the server refused VM id $CAND (taken by another active run?)"

# ---- addresses: the allow set was resolved by ensure_isolation; derive the guest's address and DNS server
VM_DNS=""
for d in "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}"; do VM_DNS=$d; break; done
# a DNS server is the first allowed single address that is a well-known resolver, else the first one
for d in "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}"; do case $d in 8.8.8.8|8.8.4.4|1.1.1.1|9.9.9.9) VM_DNS=$d; break ;; esac; done
VM_IP=""; VM_PREFIX=""; VM_GW=""; NET_BRIDGE=""
case "$ISO_MODE" in
  rule) VM_NET="$ISO_SUBNET"; VM_GW="$ISO_GW"; NET_BRIDGE="$ISO_BR" ;;
  none) VM_NET="$J_CIDR"; VM_GW="$J_GATEWAY"; NET_BRIDGE="$J_BRIDGE" ;;
esac
if [ "$ISO_MODE" != no-network ]; then
  read -r VM_IP VM_PREFIX < <(python3 -c 'import ipaddress,sys
n=ipaddress.ip_network(sys.argv[1]); i=n.network_address+10+int(sys.argv[2])-int(sys.argv[3])
assert i in n and i!=n.broadcast_address and str(i)!=sys.argv[4]
print(i, n.prefixlen)' "$VM_NET" "$CAND" "$J_VMID_MIN" "$VM_GW") || die "cannot derive a guest address from $VM_NET"
fi
MGMT_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
[[ $MGMT_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "cannot determine the Proxmox management address"

# ---- create the VM: linked clone, one NIC (virtio on the isolated bridge, firewall on), no autostart
need_go
VMID=$CAND
log "cloning template $J_TEMPLATE_VMID to $VMID ($VM_NAME)"
bg qm clone "$J_TEMPLATE_VMID" "$VMID" --name "$VM_NAME" --full 0 >>"$LOG" 2>&1 || die "qm clone failed"
qm set "$VMID" --onboot 0 --description "$VM_TAG" --cores "${J_CORES:-2}" --memory "${J_MEMORY_MB:-4096}" >>"$LOG" 2>&1 || die "qm set failed"
if [ "$ISO_MODE" = no-network ]; then
  # no NIC at all: the template's NICs and its network cloud-init settings are removed; the guest agent
  # still works (virtio-serial), the guest simply has nothing to talk to
  for n in $(qm config "$VMID" | sed -n 's/^\(net[0-9]\+\):.*/\1/p'); do
    qm set "$VMID" --delete "$n" >>"$LOG" 2>&1 || die "could not remove $n"
  done
  for n in $(qm config "$VMID" | sed -n 's/^\(ipconfig[0-9]\+\|nameserver\|searchdomain\):.*/\1/p'); do
    qm set "$VMID" --delete "$n" >>"$LOG" 2>&1 || die "could not remove $n"
  done
else
  qm set "$VMID" --net0 "virtio,bridge=$NET_BRIDGE,firewall=1" --ipconfig0 "ip=$VM_IP/$VM_PREFIX,gw=$VM_GW" \
    ${VM_DNS:+--nameserver "$VM_DNS"} >>"$LOG" 2>&1 || die "qm set (network) failed"
  for n in $(qm config "$VMID" | sed -n 's/^\(net[0-9]\+\):.*/\1/p'); do
    [ "$n" = net0 ] && continue
    qm set "$VMID" --delete "$n" >>"$LOG" 2>&1 || die "could not remove $n"
  done
fi

# ---- the per-VM firewall file: deny everything; allow only the rule's addresses on the rule's ports
FW_FILE="/etc/pve/firewall/$VMID.fw"
{
  echo "[OPTIONS]"
  echo "enable: 1"
  echo "policy_in: DROP"
  echo "policy_out: DROP"
  if [ "$ISO_MODE" != no-network ]; then
    echo "ipfilter: 1"
    echo "macfilter: 1"
    echo
    echo "[IPSET ipfilter-net0]"
    echo "$VM_IP"
    echo
    echo "[IPSET rmmv-allow]"
    printf '%s\n' "${ISO_ALLOW_ALL[@]}"
  fi
  echo
  echo "[RULES]"
  if [ "$ISO_MODE" != no-network ]; then
    for pp in "${ISO_PORTS[@]}"; do echo "OUT ACCEPT -dest +rmmv-allow -p ${pp%/*} -dport ${pp#*/}"; done
  fi
  echo "OUT DROP"
  echo "IN DROP"
} > "$FW_FILE" || die "could not write $FW_FILE"
NET0_SPEC=""
if [ "$ISO_MODE" != no-network ]; then
  NET0_MAC=$(qm config "$VMID" | sed -n 's/^net0: virtio=\([0-9A-Fa-f:]*\),.*/\1/p')
  [[ $NET0_MAC =~ ^[0-9A-Fa-f:]{17}$ ]] || die "cannot read the NIC's MAC address"
  NET0_SPEC="virtio=$NET0_MAC,bridge=$NET_BRIDGE,firewall=1"   # later changes keep the MAC (cloud-init may match on it)
fi
ev_add "vmid=$VMID iso=$ISO_MODE ip=${VM_IP:-none} allow=${ISO_ALLOW_ALL[*]-}"
CFG=$(qm config "$VMID")
if printf '%s\n' "$CFG" | grep -q "^name: $VM_NAME\$" && ! printf '%s\n' "$CFG" | grep -q '^onboot: 1'; then
  chk vm_created pass "linked clone of template $J_TEMPLATE_VMID named $VM_NAME, onboot 0" "vm $VMID ($VM_NAME) exists, ip ${VM_IP:-none (no NIC)}, tag $VM_TAG"
else
  chk vm_created fail "linked clone named $VM_NAME, onboot 0" "vm $VMID does not look as expected"; die "VM verification failed"
fi

# ---- host-side firewall + isolation check
fw_host_check() { # -> 0 ok ; sets FW_OBS and ISO_OBS (what was observed)
  local obs="" ok=1 st nets
  local cfg; cfg=$(qm config "$VMID")
  nets=$(grep -c '^net[0-9]' <<<"$cfg")
  if [ "$ISO_MODE" = no-network ]; then
    [ "$nets" = 0 ] && obs+="no NIC (no net0); " || { obs+="$nets NIC(s) present, expected none; "; ok=0; }
  else
    st=$(pve-firewall status 2>&1 | head -n 1)
    case "$st" in *enabled/running*) obs+="pve-firewall: $st; " ;; *) obs+="pve-firewall: ${st:-no answer}; "; ok=0 ;; esac
    grep -q '^net0: .*firewall=1' <<<"$cfg" && obs+="net0 firewall=1; " || { obs+="net0 firewall=1 MISSING; "; ok=0; }
    grep -q "^net0: .*bridge=$NET_BRIDGE\(,\|\$\)" <<<"$cfg" && obs+="net0 on $NET_BRIDGE; " || { obs+="net0 is not on $NET_BRIDGE; "; ok=0; }
    [ "$nets" = 1 ] && obs+="one NIC; " || { obs+="more than one NIC; "; ok=0; }
  fi
  grep -q '^scsi1:' <<<"$cfg" && { obs+="data disk attached; "; ok=0; } || true
  local opt need; opt=$(sed -n '/^\[OPTIONS\]/,/^$/p' "$FW_FILE" | tr '\n' ' ')
  for need in "enable: 1" "policy_in: DROP" "policy_out: DROP"; do
    [[ $opt == *"$need"* ]] || { obs+="fw option '$need' missing; "; ok=0; }
  done
  if [ "$ISO_MODE" != no-network ]; then
    for need in "ipfilter: 1" "macfilter: 1"; do [[ $opt == *"$need"* ]] || { obs+="fw option '$need' missing; "; ok=0; }; done
  fi
  FW_OBS=$obs
  # isolation (host side)
  ISO_OBS="mode $ISO_MODE; "
  case "$ISO_MODE" in
    rule)
      if iso_nft_ok; then ISO_OBS+="table inet $ISO_TABLE in place with the allow set (${ISO_ALLOW_ALL[*]}); "; else ISO_OBS+="table inet $ISO_TABLE missing or changed; "; ok=0; fi
      ip -o link show "$ISO_BR" 2>/dev/null | grep -qE '<[^>]*\bUP\b' && ISO_OBS+="$ISO_BR up ($ISO_GW, $ISO_SUBNET); " || { ISO_OBS+="$ISO_BR not up; "; ok=0; } ;;
    no-network) ISO_OBS+="VM config has no net device; " ;;
    none) ISO_OBS+="legacy bridge $J_BRIDGE; per-VM firewall DROP policy; " ;;
  esac
  [ "$ok" = 1 ]
}
if fw_host_check; then
  chk firewall pass "VM firewall enabled with policy_in/out DROP; only the isolation allow set (${ISO_ALLOW_ALL[*]-none}; ${ISO_PORTS[*]-no ports}) allowed out" "$FW_OBS" "rmmv-allow=${ISO_ALLOW_ALL[*]-}"
  chk isolation_applied pass "isolation mode $ISO_MODE applied on the host and on the VM before it starts" "$ISO_OBS$FW_OBS" "rule=${J_ISO_RULE_NAME:-}; bridge=${NET_BRIDGE:-none}; subnet=${ISO_SUBNET:-none}"
else
  chk firewall fail "firewall enabled and enforced" "$FW_OBS"
  chk isolation_applied fail "isolation mode $ISO_MODE applied on the host and on the VM" "$ISO_OBS$FW_OBS"
  die "host-side firewall/isolation check failed; no data was attached"
fi

# ---- guest helpers (qemu guest agent)
gx() { # timeout_s cmd args... ; guest stdout on stdout, guest stderr (first 300 chars) logged; rc = guest exit code
  local t=$1 out; shift
  out=$(timeout $((t + 30)) qm guest exec "$VMID" --timeout "$t" -- "$@" 2>>"$LOG") || return 125
  printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
sys.stdout.write(d.get("out-data", ""))
e = d.get("err-data", "")
if e:
    sys.stderr.write(e[:300] + "\n")
sys.exit((d["exitcode"] & 255) if d.get("exited", 1) and "exitcode" in d else 97)' 2>>"$LOG"
}
agent_wait() { # seconds
  local i
  for ((i=0; i<$1; i+=3)); do
    need_go
    qm agent "$VMID" ping >/dev/null 2>&1 && return 0
    sleep 3
  done
  return 1
}
fw_loaded() { local s; [ "$ISO_MODE" = no-network ] && return 0; s=$(iptables-save 2>/dev/null); grep -qE "tap${VMID}i0|fwbr${VMID}i0|fwln${VMID}i0" <<<"$s"; }
# one TCP connect from inside the guest: rc 0 connected, 1 blocked/refused/timeout, 2 probe tool unusable
gprobe() { # host port
  local rc
  if [ "$J_OS" = windows ]; then
    gx 25 powershell.exe -NoProfile -NonInteractive -Command '& { param($h,$p) $c=New-Object Net.Sockets.TcpClient; $a=$c.BeginConnect($h,[int]$p,$null,$null); if($a.AsyncWaitHandle.WaitOne(6000) -and $c.Connected){exit 0}else{exit 1} }' "$1" "$2" >/dev/null; rc=$?
  else
    gx 25 timeout 6 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$1" "$2" >/dev/null; rc=$?
  fi
  case $rc in 0) return 0 ;; 1|124) return 1 ;; *) return 2 ;; esac   # 124 = the guest's own timeout(1); 97/125 = the guest exec itself failed
}
# UDP DNS query from the guest if a DNS tool exists; rc 0 answered, 1 no answer, 3 no tool
gdns_udp() { # server
  [ "$J_OS" = windows ] && return 3
  gx 20 sh -c 'if command -v dig >/dev/null; then dig +time=3 +tries=1 +short @"$0" example.com A | grep -q .; elif command -v nslookup >/dev/null; then nslookup -timeout=3 -retry=1 example.com "$0" >/dev/null 2>&1; else exit 99; fi' "$1" >/dev/null
  case $? in 0) return 0 ;; 99) return 3 ;; *) return 1 ;; esac
}

# is this IPv4 covered by the allow set (single addresses and CIDRs)?
iso_covered() { # ip
  python3 -c 'import ipaddress,sys
ip=ipaddress.ip_address(sys.argv[1])
sys.exit(0 if any(ip in ipaddress.ip_network(n, strict=False) for n in sys.argv[2:]) else 1)' "$1" ${ISO_ALLOW_ALL[@]+"${ISO_ALLOW_ALL[@]}"}
}
# a public address the rule does NOT allow (used as the 'must be blocked' control)
iso_outsider() { local c; for c in 1.1.1.1 9.9.9.9 208.67.222.222 4.2.2.2; do iso_covered "$c" || { printf '%s' "$c"; return 0; }; done; return 1; }
iso_known_dns() { local d; for d in "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}"; do case $d in 8.8.8.8|8.8.4.4|1.1.1.1|9.9.9.9) printf '%s' "$d"; return 0 ;; esac; done; return 1; }
iso_port_allowed() { local p; for p in "${ISO_PORTS[@]+"${ISO_PORTS[@]}"}"; do [ "$p" = "$1" ] && return 0; done; return 1; }

selftest() { # label ; sets ST_OBS ; rc 0 = every allowed path works and every forbidden path is blocked
  local label=$1 ok=1 obs="" h ip rc port pos=0 n=0 out p
  if [ "$ISO_MODE" != no-network ]; then
    # allowed: every allowed host name (resolved by the GUEST, so its DNS path is proven too) on its first allowed tcp port
    port=""; for p in "${ISO_PORTS[@]}"; do [ "$p" = tcp/443 ] && port=443; done
    [ -n "$port" ] || for p in "${ISO_PORTS[@]}"; do [[ $p == tcp/* ]] && { port=${p#tcp/}; break; }; done
    if [ -n "$port" ]; then
      for h in "${ISO_HOSTS[@]+"${ISO_HOSTS[@]}"}"; do
        if gprobe "$h" "$port"; then
          pos=$((pos+1)); obs+="allow $h:$port OK; "
          if [ "$port" = 443 ] && [ "$J_OS" != windows ]; then
            gx 30 sh -c 'command -v curl >/dev/null || exit 99; curl -sS -o /dev/null --max-time 15 "https://$0/"' "$h" >/dev/null; rc=$?
            case $rc in 0) obs+="allow https://$h OK; " ;; 99) obs+="(no curl in guest); " ;; *) obs+="allow https://$h FAILED (curl exit $rc); "; ok=0 ;; esac
          fi
        else obs+="allow $h:$port FAILED; "; ok=0; fi
      done
    fi
    # allowed: DNS to the single addresses of the rule (at most 4 probed). Well-known resolvers MUST answer; any other
    # address may legitimately not run a DNS server, so it only counts as informational.
    if iso_port_allowed tcp/53; then
      for ip in "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}"; do
        n=$((n+1)); [ "$n" -le 4 ] || break
        if gprobe "$ip" 53; then pos=$((pos+1)); obs+="allow dns-tcp $ip OK; "
        else
          case $ip in 8.8.8.8|8.8.4.4|1.1.1.1|9.9.9.9) obs+="allow dns-tcp $ip FAILED; "; ok=0 ;; *) obs+="dns-tcp $ip no answer (not a known resolver; informational); " ;; esac
        fi
      done
    fi
    if iso_port_allowed udp/53 && ip=$(iso_known_dns); then
      gdns_udp "$ip"; rc=$?
      case $rc in 0) pos=$((pos+1)); obs+="allow dns-udp $ip OK; " ;; 3) obs+="dns-udp $ip not tested (no tool in guest); " ;; *) obs+="allow dns-udp $ip FAILED; "; ok=0 ;; esac
    fi
    [ "$pos" -gt 0 ] || { obs+="NO allowed path could be proven (positive control missing); "; ok=0; }
  fi
  # forbidden: must all be blocked (rc 1). rc 2 (tool unusable) or 0 (reachable) is a failure.
  local t outsider
  outsider=$(iso_outsider) || outsider=""
  local -a forb=("10.0.0.1 443" "192.168.1.1 443" "$MGMT_IP 8006" "$MGMT_IP 22")
  [ -n "$outsider" ] && forb=("$outsider 443" "$outsider 53" "${forb[@]}")
  [ "$ISO_MODE" = rule ] && forb+=("$ISO_GW 8006" "$ISO_GW 22")
  ip=""; for ip in "${ISO_SINGLES[@]+"${ISO_SINGLES[@]}"}"; do break; done
  # an allowed address on a port the rule does not allow
  if [ -n "$ip" ] && ! iso_port_allowed tcp/25; then forb+=("$ip 25"); fi
  for t in "${forb[@]}"; do
    # shellcheck disable=SC2086
    gprobe $t; rc=$?
    case $rc in 1) obs+="block ${t// /:} OK; " ;; 0) obs+="block ${t// /:} REACHABLE; "; ok=0 ;; *) obs+="block ${t// /:} NOT TESTABLE; "; ok=0 ;; esac
  done
  if [ -n "$outsider" ]; then
    gdns_udp "$outsider"; rc=$?
    case $rc in 1) obs+="block dns-udp $outsider OK; " ;; 0) obs+="block dns-udp $outsider REACHABLE; "; ok=0 ;; *) obs+="dns-udp $outsider not tested (no tool in guest); " ;; esac
  fi
  ST_OBS="[$label] $obs"
  [ "$ok" = 1 ]
}

# the isolation self-test proper: what the OWNER asked to see, stated explicitly.
#   rule / none : a well-known allowed DNS server (8.8.8.8 when allowed) answers; a non-allowed address does not.
#   no-network  : the guest has no network interface at all and cannot reach anything.
iso_selftest() { # label ; sets IS_OBS ; rc 0 = ok
  local label=$1 ok=1 obs="" n rc ip out outsider
  if [ "$ISO_MODE" = no-network ]; then
    if [ "$J_OS" = windows ]; then
      n=$(gx 40 powershell.exe -NoProfile -NonInteractive -Command '(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.Status -ne "Not Present" } | Measure-Object).Count' | tr -d '\r\n ')
    else
      n=$(gx 20 sh -c 'n=0; for i in /sys/class/net/*; do [ "${i##*/}" = lo ] || n=$((n+1)); done; echo $n' | tr -d ' \n')
    fi
    if [ "$n" = 0 ]; then obs+="guest has no network interface (0 besides loopback); "; else obs+="guest reports '${n:-no answer}' network interface(s), expected 0; "; ok=0; fi
    [ "$(qm config "$VMID" | grep -c '^net[0-9]')" = 0 ] && obs+="VM config has no net device; " || { obs+="VM config has a net device; "; ok=0; }
    for t in "1.1.1.1 443" "8.8.8.8 53" "$MGMT_IP 22" "$MGMT_IP 8006"; do
      # shellcheck disable=SC2086
      gprobe $t; rc=$?
      case $rc in 1) obs+="unreachable ${t// /:} OK; " ;; 0) obs+="${t// /:} REACHABLE; "; ok=0 ;; *) obs+="${t// /:} NOT TESTABLE; "; ok=0 ;; esac
    done
  else
    if ip=$(iso_known_dns); then
      if iso_port_allowed tcp/53; then
        if gprobe "$ip" 53; then obs+="allowed DNS $ip works (tcp/53); "; else obs+="allowed DNS $ip does NOT work (tcp/53); "; ok=0; fi
      fi
      if iso_port_allowed udp/53; then
        gdns_udp "$ip"; rc=$?
        case $rc in 0) obs+="allowed DNS $ip answers over udp/53; " ;; 3) obs+="udp/53 not tested (no dns tool in guest); " ;; *) obs+="allowed DNS $ip gives NO answer over udp/53; "; ok=0 ;; esac
      fi
    else
      obs+="no well-known DNS server in the rule; DNS control skipped; "
    fi
    outsider=$(iso_outsider) || outsider=""
    if [ -n "$outsider" ]; then
      gprobe "$outsider" 443; rc=$?
      case $rc in 1) obs+="non-allowed $outsider:443 blocked; " ;; 0) obs+="non-allowed $outsider:443 REACHABLE; "; ok=0 ;; *) obs+="non-allowed $outsider:443 NOT TESTABLE; "; ok=0 ;; esac
    else obs+="no outsider address to test; "; ok=0; fi
    if [ "$ISO_MODE" = rule ]; then
      out=$(nft list chain inet "$ISO_TABLE" forward 2>/dev/null | grep -E "iifname \"$ISO_BR\" counter" | head -n 1)
      [ -n "$out" ] && obs+="host drop rule in place ($out); " || { obs+="host drop rule for $ISO_BR missing; "; ok=0; }
      nft list chain inet "$ISO_TABLE" input 2>/dev/null | grep -q "iifname \"$ISO_BR\" counter" && obs+="INPUT from $ISO_BR dropped; " || { obs+="INPUT drop for $ISO_BR missing; "; ok=0; }
    fi
  fi
  IS_OBS="[$label] $obs"
  [ "$ok" = 1 ]
}

# ---- boot without data, then prove the firewall
need_go
log "starting VM $VMID (no data attached)"
bg qm start "$VMID" >>"$LOG" 2>&1 || die "qm start failed"
agent_wait 300 || { chk boot_guest_agent fail "qm agent ping answers within 300 s" "no answer from the guest agent (before data)"; die "guest agent never answered"; }
# the firewall daemon applies a new VM's rules within ~10 s of its tap device appearing
for i in $(seq 1 24); do fw_loaded && break; sleep 5; done
fw_loaded || { ST_OBS="no iptables chains for VM $VMID: the firewall rules are not loaded"; chk firewall_selftest fail "rules loaded and enforced" "$ST_OBS"; die "firewall rules were not loaded; no data was attached"; }
[ "$ISO_MODE" = no-network ] || sleep 15
SELF_OK=1
if selftest "before data"; then ST1="$ST_OBS"; else
  chk firewall_selftest fail "allowed paths work, every other path is blocked" "$ST_OBS"; SELF_OK=0
fi
if iso_selftest "before data"; then IS1="$IS_OBS"; else
  chk isolation_selftest fail "isolation mode $ISO_MODE behaves as configured" "$IS_OBS"; SELF_OK=0
fi
[ "$SELF_OK" = 1 ] || die "firewall / isolation self-test failed; no data was attached"
log "firewall and isolation self-tests passed (before data)"

# ---- the data volume: restic restore on THIS host into a fresh zvol
need_go
log "stopping VM $VMID to attach the data volume"
bg qm shutdown "$VMID" --timeout 90 --forceStop 1 >>"$LOG" 2>&1 || true
DATA_NAME="vm-$VMID-disk-9"
pvesm alloc "$J_STORAGE" "$VMID" "$DATA_NAME" "${NEED_GB}G" >>"$LOG" 2>&1 || die "could not allocate ${NEED_GB} GB on $J_STORAGE"
DATA_VOL="$J_STORAGE:$DATA_NAME"
DEV=$(pvesm path "$DATA_VOL" 2>/dev/null)
for i in 1 2 3 4 5 6 7 8 9 10; do [ -b "$DEV" ] && break; sleep 1; done
[ -b "$DEV" ] || die "the data volume has no block device ($DEV)"
if [ "$FS" = ntfs ]; then mkfs.ntfs -f -q -L rmmvdata "$DEV" >>"$LOG" 2>&1 || die "mkfs.ntfs failed"
else mkfs.ext4 -q -F -L rmmvdata "$DEV" >>"$LOG" 2>&1 || die "mkfs.ext4 failed"; fi
MNT="$BASE/mnt/$J_RUN_ID"; mkdir -p "$MNT"
if [ "$FS" = ntfs ]; then ntfs-3g "$DEV" "$MNT" >>"$LOG" 2>&1 || die "ntfs-3g mount failed"; else mount "$DEV" "$MNT" >>"$LOG" 2>&1 || die "mount failed"; fi
MNT_ACTIVE=1
INC=(); for p in "${PATHS[@]}"; do INC+=(--include "$p"); done
log "restoring snapshot ${J_SNAPSHOT_ID:0:8} into $MNT (restic --verify, on the Proxmox host)"
if bg r restore "$J_SNAPSHOT_ID" "${INC[@]}" --target "$MNT" --verify >>"$LOG" 2>&1; then
  HOST_FILES=$(find "$MNT" -type f 2>/dev/null | wc -l)
  RBYTES=$(du -sb "$MNT" 2>/dev/null | cut -f1)
  chk restore_ok pass "restic restore --verify exits 0" "exit 0; $HOST_FILES file(s), ${RBYTES:-0} bytes on the data volume" "snapshot=${J_SNAPSHOT_ID:0:12}"
else
  chk restore_ok fail "restic restore --verify exits 0" "restic restore failed (see log)"; die "restore failed"
fi
unmount_data
need_go
bg qm set "$VMID" --scsi1 "$DATA_VOL,backup=0,discard=on" >>"$LOG" 2>&1 || die "could not attach the data volume"
# boot with the NIC link DOWN until the firewall rules of this boot are loaded and re-tested (no NIC: nothing to cut)
if [ "$ISO_MODE" != no-network ]; then qm set "$VMID" --net0 "$NET0_SPEC,link_down=1" >>"$LOG" 2>&1 || die "could not cut the NIC link before boot"; fi
bg qm start "$VMID" >>"$LOG" 2>&1 || die "qm start failed (with data)"
if agent_wait 300; then BOOT_OBS="guest agent answered after boot with data (and before it)"; else
  chk boot_guest_agent fail "qm agent ping answers within 300 s" "no answer from the guest agent after attaching the data"; die "guest agent never answered (with data)"
fi
for i in $(seq 1 24); do fw_loaded && break; sleep 5; done
if [ "$ISO_MODE" != no-network ]; then
  sleep 15
  qm set "$VMID" --net0 "$NET0_SPEC" >>"$LOG" 2>&1 || die "could not restore the NIC link"
  sleep 5
fi
SELF_OK=1
if selftest "after data"; then
  chk firewall_selftest pass "allowed paths work, every other path is blocked, before and after the data was attached" "$ST1 || $ST_OBS"
else
  chk firewall_selftest fail "allowed paths work, every other path is blocked" "$ST_OBS"; SELF_OK=0
fi
if iso_selftest "after data"; then
  chk isolation_selftest pass "isolation mode $ISO_MODE behaves as configured, before and after the data was attached" "$IS1 || $IS_OBS"
else
  chk isolation_selftest fail "isolation mode $ISO_MODE behaves as configured" "$IS_OBS"; SELF_OK=0
fi
[ "$SELF_OK" = 1 ] || die "firewall / isolation self-test failed after the data was attached; the VM is destroyed"
chk boot_guest_agent pass "qm agent ping answers within 300 s" "$BOOT_OBS"

# ---- inside the guest: mount the data read-only
if [ "$J_OS" = windows ]; then
  GROOT=$(gx 120 powershell.exe -NoProfile -NonInteractive -Command 'Get-Disk | Where-Object IsOffline | Set-Disk -IsOffline $false; Get-Disk | Where-Object IsReadOnly | Set-Disk -IsReadOnly $false; Start-Sleep 3; $v=Get-Volume -FileSystemLabel rmmvdata; if($v.DriveLetter){ Write-Output ($v.DriveLetter + ":") } else { exit 1 }' | tr -d '\r\n ')
else
  gx 90 sh -c 'mkdir -p /mnt/rmmv && for i in 1 2 3 4 5 6 7 8 9 10; do mount -o ro LABEL=rmmvdata /mnt/rmmv 2>/dev/null && exit 0; sleep 3; done; exit 1' >/dev/null && GROOT=/mnt/rmmv
fi
[ -n "$GROOT" ] || { chk file_count fail "data volume mounted in the guest" "could not mount the data volume in the guest"; die "guest could not mount the data"; }
gpath() { # snapshot path -> guest path
  if [ "$J_OS" = windows ]; then printf '%s%s' "$GROOT" "${1//\//\\}"; else printf '%s%s' "$GROOT" "$1"; fi
}

# ---- file count: restic listing vs the guest's own count
need_go
GP=(); for p in "${PATHS[@]}"; do GP+=("$(gpath "$p")"); done
if [ "$J_OS" = windows ]; then
  GCOUNT=$(gx 300 powershell.exe -NoProfile -NonInteractive -Command '& { param($l) $n=0; foreach($p in ($l -split "\|")){ if(Test-Path -LiteralPath $p -PathType Container){ $n += (Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object).Count } elseif(Test-Path -LiteralPath $p){ $n++ } }; Write-Output $n }' "$(IFS='|'; echo "${GP[*]}")" | tr -d '\r\n ')
else
  GCOUNT=$(gx 300 sh -c 'for p in "$@"; do find "$p" -type f; done | sort -u | wc -l' sh "${GP[@]}" | tr -d ' \n')
fi
if [[ $GCOUNT =~ ^[0-9]+$ ]] && [ "$GCOUNT" = "$EXPECT_COUNT" ]; then
  chk file_count pass "$EXPECT_COUNT files (restic ls)" "$GCOUNT files in the guest"
else
  chk file_count fail "$EXPECT_COUNT files (restic ls)" "${GCOUNT:-no answer} files in the guest"
fi

# ---- sha256 sample: restic dump hashed on the host vs the file hashed in the guest
need_go
: > "$W/hostsum.tsv"
for p in "${SAMPLE[@]}"; do
  [ -n "$p" ] || continue
  need_go
  if h=$(r dump "$J_SNAPSHOT_ID" "$p" 2>>"$LOG" | sha256sum | cut -d' ' -f1); then :; else h=""; fi
  if [ "$J_OS" = windows ]; then key=$(gpath "$p"); else key=${p#/}; fi
  printf '%s\t%s\t%s\n' "$h" "$key" "$p" >> "$W/hostsum.tsv"
done
if [ -n "${SAMPLE[0]:-}" ]; then
  GUESTSUM="$W/guestsum.txt"; : > "$GUESTSUM"
  if [ "$J_OS" = windows ]; then
    RELS=(); for p in "${SAMPLE[@]}"; do RELS+=("$(gpath "$p")"); done
    gx 900 powershell.exe -NoProfile -NonInteractive -Command '& { param($l) foreach($p in ($l -split "\|")){ $h=(Get-FileHash -LiteralPath $p -Algorithm SHA256 -ErrorAction SilentlyContinue).Hash; if($h){ Write-Output ($h.ToLower() + "  " + $p) } } }' "$(IFS='|'; echo "${RELS[*]}")" | tr -d '\r' > "$GUESTSUM"
  else
    gx 900 sh -c 'cd "$0" && sha256sum -- "$@"' "$GROOT" "${SAMPLE[@]/#\//}" > "$GUESTSUM"
  fi
  read -r nok nbad BADLIST < <(python3 - "$W/hostsum.tsv" "$GUESTSUM" <<'PY'
import sys
guest = {}
for line in open(sys.argv[2], errors="replace"):
    line = line.rstrip("\n")
    if len(line) > 66 and line[64:66] == "  ":
        guest[line[66:]] = line[:64]
ok = bad = 0
badl = []
for line in open(sys.argv[1], errors="replace"):
    h, key, path = line.rstrip("\n").split("\t", 2)
    if h and len(h) == 64 and guest.get(key) == h:
        ok += 1
    else:
        bad += 1
        badl.append(path)
print(ok, bad, ",".join(badl)[:1500] or "-")
PY
)
  if [ "${nbad:-1}" = 0 ] && [ "${nok:-0}" = "${#SAMPLE[@]}" ]; then
    chk sha256_sample pass "all ${#SAMPLE[@]} sampled files hash the same in the repository and in the guest" "$nok of ${#SAMPLE[@]} identical" "seed=rmmv-$J_RUN_ID"
  else
    chk sha256_sample fail "all ${#SAMPLE[@]} sampled files hash the same in the repository and in the guest" "${nbad:-?} of ${#SAMPLE[@]} differ or are missing" "${BADLIST:-}"
  fi
else
  chk sha256_sample fail "at least one sampled file" "the selected paths hold no file of 1 byte to ${SAMPLE_MB} MB to sample"
fi

# ---- database restore (only when configured)
if [ -n "${J_DB_CHECKS:-}" ] && [ "$J_DB_CHECKS" != "[]" ]; then
  need_go
  python3 - "$J_DB_CHECKS" > "$W/dbchecks.tsv" <<'PY' || die "bad db_checks in the job"
import json, sys
for c in json.loads(sys.argv[1]):
    q = c["query"].replace("\t", " ").replace("\n", " ")
    print("\t".join([c["type"], c["dump_path"], str(int(c["min"])), q]))
PY
  dbok=1; dbobs=""
  while IFS=$'\t' read -r typ dump minv query; do
    [ -n "$typ" ] || continue
    gd=$(gpath "$dump")
    if [ "$J_OS" = windows ]; then dbobs+="$typ: not supported on a Windows guest; "; dbok=0; continue; fi
    if [ "$typ" = postgres ]; then
      val=$(gx 1800 sh -c 'set -eu; f=$1; q=$2; n=rmmv_load
runuser -u postgres -- dropdb --if-exists "$n"; runuser -u postgres -- createdb "$n"
case "$f" in
  *.dump|*.backup) cat "$f" | runuser -u postgres -- pg_restore --exit-on-error -d "$n" ;;
  *.gz) zcat "$f" | runuser -u postgres -- psql -v ON_ERROR_STOP=1 -q -X -d "$n" -f - >/dev/null ;;
  *) cat "$f" | runuser -u postgres -- psql -v ON_ERROR_STOP=1 -q -X -d "$n" -f - >/dev/null ;;
esac
runuser -u postgres -- psql -X -tA -d "$n" -c "$q"' sh "$gd" "$query"); rc=$?
    else
      val=$(gx 1800 sh -c 'set -eu; f=$1; q=$2; n=rmmv_load
mysql -e "DROP DATABASE IF EXISTS $n; CREATE DATABASE $n"
case "$f" in *.gz) zcat "$f" ;; *) cat "$f" ;; esac | mysql "$n"
mysql -N -B "$n" -e "$q"' sh "$gd" "$query"); rc=$?
    fi
    val=$(printf '%s' "$val" | tail -n 1 | tr -d ' \r')
    if [ "$rc" = 0 ] && [[ $val =~ ^[0-9]+$ ]] && [ "$val" -ge "$minv" ]; then dbobs+="$typ ${dump##*/}: loaded, query=$val >= $minv; "
    else dbobs+="$typ ${dump##*/}: FAILED (exit $rc, result '${val:0:40}', minimum $minv); "; dbok=0; fi
  done < "$W/dbchecks.tsv"
  if [ "$dbok" = 1 ]; then chk db_restore pass "every configured dump loads with ON_ERROR_STOP and its query meets its minimum" "$dbobs"
  else chk db_restore fail "every configured dump loads with ON_ERROR_STOP and its query meets its minimum" "$dbobs"; fi
fi

# ---- AI validation probes (read-only evidence for the advisory AI judgement; never part of the verdict)
# The command is ONE argv element of `qm guest exec` - no host shell ever sees it. Same deny-list as the server
# (backup/probes.py DENY_PATTERNS); tests/test_ai_validation.py asserts both copies are identical.
if [ -n "${J_PROBES:-}" ] && [ "$J_PROBES" != "[]" ] && [ "$J_PROBES" != "null" ]; then
  need_go
  log "AI probes: running read-only commands inside the test VM"
  printf '%s' "$J_PROBES" > "$W/probes.json"
  python3 - "$W/probes.json" "$VMID" "$J_OS" "${GROOT:-}" "${J_PROBE_MAX_BYTES:-60000}" "$CANCEL_FLAG" > "$W/probes.out.json" 2>>"$LOG" <<'PY' || log "warning: the probe phase failed"
import json, os, re, subprocess, sys, time
path, vmid, guest_os, data, max_bytes, cancel_flag = sys.argv[1:7]
max_bytes = max(1000, min(int(max_bytes or 60000), 200000))
# PROBE-DENY-BEGIN
DENY = [
  "(?<![\\w.-])(?:rm|rmdir|unlink|shred|wipefs|dd|mkfs(?:\\.\\w+)?|mkswap|swapon|swapoff|fdisk|sfdisk|parted|mount|umount|mv|cp|ln|touch|mkdir|tee|truncate|install|chmod|chown|chgrp|setfacl|chattr|kill|killall|pkill|shutdown|reboot|poweroff|halt|init|telinit|useradd|userdel|usermod|passwd|chpasswd|crontab|apt|apt-get|dpkg|yum|dnf|rpm|pip|pip3|npm|snap|nc|ncat|netcat|telnet|eval|exec|sudo|su|format|diskpart|del|erase|rd|regedit|bcdedit|schtasks|remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|set-itemproperty|remove-itemproperty|new-itemproperty|stop-computer|restart-computer|stop-service|start-service|restart-service|set-service|stop-process|clear-disk|format-volume|remove-partition|initialize-disk|set-disk|set-partition|invoke-expression|iex|invoke-command|start-process|invoke-webrequest|invoke-restmethod|set-executionpolicy|new-service|remove-service|enable-\\w+|disable-\\w+|uninstall-\\w+)(?![\\w-])",
  "(?<![\\w.-])systemctl\\b.*?(?<![\\w-])(?:disable|enable|stop|start|restart|reload|mask|unmask|kill|isolate|reboot|poweroff|halt|daemon-reload|set-default|edit|link|revert)(?![\\w-])",
  "(?<![\\w.-])reg(?:\\.exe)?\\s+(?:delete|add|import|load|unload|save|restore|copy|flag)\\b",
  "(?<![\\w.-])sc(?:\\.exe)?\\s+(?:\\\\\\\\\\S+\\s+)?(?:stop|start|delete|config|create|failure|control|pause)\\b",
  "(?<![\\w.-])net1?(?:\\.exe)?\\s+(?:stop|start|user|use|localgroup|share|accounts|pause|continue)\\b",
  "(?<![\\w.-])service\\s+\\S+\\s+(?:stop|start|restart|reload)\\b",
  "(?<![\\w.-])sed\\s+(?:\\S+\\s+)*?(?:-\\w*i|--in-place)",
  "(?<![\\w.-])find\\b.*?\\s-(?:delete|exec|execdir|ok|okdir|fprint\\w*|fls)\\b",
  "\\|\\s*(?:sudo\\s+)?(?:env\\s+)?(?:/\\S*/)?(?:ba|z|da|k|c|a)?sh\\b",
  "\\|\\s*(?:/\\S*/)?(?:python[\\d.]*|perl|ruby|node|php|powershell(?:\\.exe)?|pwsh|cmd(?:\\.exe)?)\\b",
  "(?<![\\w.-])(?:ba|z|da|k|c|a)?sh\\s+-\\w*c\\b",
  "(?<![\\w.-])(?:cmd(?:\\.exe)?)\\s+/[ck]\\b",
  "`",
  "\\$\\(",
  ">>?\\s*(?!/dev/null\\b|&\\d)\\S",
  "[\\x00-\\x1f\\x7f]",
]
# PROBE-DENY-END
DENY = [re.compile(p, re.IGNORECASE) for p in DENY]
def denied(cmd):
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 2000:
        return "empty or too long"
    for rx in DENY:
        m = rx.search(cmd)
        if m:
            return "not read-only: matches %r" % m.group(0).strip()[:40]
    return ""
try:
    probes = json.load(open(path))
except Exception:
    probes = []
out, budget_end = [], time.time() + 900
for p in probes[:30] if isinstance(probes, list) else []:
    if os.path.exists(cancel_flag):
        break
    pid = str(p.get("id", ""))[:40]
    label = str(p.get("label", pid))[:100]
    cmd = p.get("cmd")
    try:
        t = max(1, min(int(p.get("timeout") or 30), 300))
    except (TypeError, ValueError):
        t = 30
    why = denied(cmd)
    if why:
        out.append({"id": pid, "label": label, "exit_code": -1, "output": "REFUSED by the runner: " + why, "truncated": False})
        continue
    if time.time() > budget_end:
        out.append({"id": pid, "label": label, "exit_code": -1, "output": "skipped: probe phase time budget (15 min) used up", "truncated": False})
        continue
    cmd = cmd.replace("{DATA}", data)   # the only substitution: the runner's own mount path
    if guest_os == "windows":
        guest = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd]
    else:
        guest = ["sh", "-c", cmd]
    argv = ["qm", "guest", "exec", vmid, "--timeout", str(t), "--"] + guest   # list argv: no host shell
    rc, text = -1, ""
    try:
        r = subprocess.run(argv, capture_output=True, timeout=t + 30)
        try:
            d = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
            text = d.get("out-data", "") or ""
            if d.get("err-data"):
                text += ("\n" if text else "") + "[stderr] " + d["err-data"]
            rc = (d["exitcode"] & 255) if d.get("exited", 1) and "exitcode" in d else 97
            if d.get("signal"):
                rc = 128 + int(d["signal"])
        except ValueError:
            text = "guest exec failed: " + (r.stderr.decode("utf-8", "replace") or r.stdout.decode("utf-8", "replace"))[:500]
            rc = 125
    except subprocess.TimeoutExpired:
        text, rc = "timed out after %d s" % t, 124
    except Exception as e:
        text, rc = "guest exec failed: %s" % e, 125
    raw = text.encode("utf-8", "replace")
    out.append({"id": pid, "label": label, "exit_code": rc, "truncated": len(raw) > max_bytes,
                "output": raw[:max_bytes].decode("utf-8", "replace")})
print(json.dumps({"phase": "probes", "probes": out}))
PY
  [ -s "$W/probes.out.json" ] && { post_file "$W/probes.out.json" || log "warning: could not report the probe evidence"; }
fi

# ---- done; the EXIT trap destroys the VM and zvol, confirms, reports 'cleanup' and posts the result
RESULT_STATUS=ok
RESULT_MSG="checks reported; the server decides the verdict"
exit 0
