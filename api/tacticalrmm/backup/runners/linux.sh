#!/usr/bin/env bash
# RMM backup runner — Linux. Dispatched by the RMM backup module; edit it in the source tree
# (backup/runners/linux.sh), not in the Script Manager: the module overwrites the hidden script.
#
# Input (env, set by the dispatcher): RMM_BACKUP_API, RMM_BACKUP_TOKEN (one run, expires).
# Everything else (paths, destination, repo password) is fetched with that token, so nothing
# secret is in the script body, its arguments, or the TRMM audit log.
# Needs: bash, curl or wget, base64, sha256sum; bzip2 or python3 (restic download); unzip or
# python3 (rclone, only for SMB/FTP/SFTP); mount.nfs for NFS.
#
# Consistent backups (all optional; default = a plain live backup, exactly as before).
# Env, set by the dispatcher (or the job document as J_CONSISTENCY, J_IMAGE_MODE, ...):
#   RMM_BACKUP_CONSISTENCY  none|crash|app     (default none)
#   RMM_BACKUP_BACKUPTYPE   files|image|both   (job document default: files; the legacy value systemstate runs as files;
#                           image/both need consistency)
#   RMM_BACKUP_INCLUDE_SYSTEMSTATE  1 = Windows system state: logged and skipped here ("system state is Windows-only")
#   RMM_BACKUP_ALL_DRIVES   1 = back up every local filesystem found with findmnt instead of the job's paths
#                           (also when the path list is empty). Local types only (ext4 xfs btrfs vfat ntfs3 ntfs
#                           zfs f2fs); never /dev /proc /sys /run /tmp /var/tmp, this runner's dirs or the repository.
#   RMM_BACKUP_IMAGE_MODE   off|image|both     (legacy local override of BACKUPTYPE; the server no longer sends it)
#   RMM_BACKUP_INCLUDE_MEDIA   none (default) | all | selected. Removable and network volumes (see media_enum below) are
#                           EXCLUDED unless this is on. all = every one connected at run time, re-detected on every run;
#                           selected = the entries of RMM_BACKUP_MEDIA_PATHS that are mounted right now (the rest are skipped
#                           with one log line, never an error). Media are backed up by a SECOND restic run (tags rmm-backup,
#                           run-<id>, job-<id>, media); a failure of that run makes the result warn, never ok.
#   RMM_BACKUP_MEDIA_PATHS  JSON [{"kind":"removable|network|fixed","path":"/media/u/USB","label":"..."}] (needs jq or python3)
#   RMM_BACKUP_MODE=media   no repository: lists the connected removable / network volumes and posts them (the web form's "Scan now")
# The job document carries the EFFECTIVE settings for this host (job + the host's override); a variable
# set here in the agent's own environment still wins over it (break-glass).
# HARD RULE: raw devices and pseudo filesystems are never read. Every path is backed up with restic
# --one-file-system and /dev /proc /sys /run /tmp /var/tmp plus the runner's work dirs are always excluded.
#   RMM_BACKUP_DB_HOOKS     JSON list, e.g. [{"type":"postgres","database":"odoo"},
#                           {"type":"mariadb","database":"shop"},{"type":"sqlite","path":"/srv/x.db"}]
#                           (needs jq; sqlserver hooks belong to the Windows runner and are skipped)
#   RMM_BACKUP_FREEZE_MAX   seconds a filesystem may stay frozen before the watchdog thaws it (10)
#   RMM_BACKUP_COW_PERCENT  snapshot copy-on-write size as % of the origin LV (15)
# Browse + restore (set by the dispatcher; default backup):
#   RMM_BACKUP_MODE=list     read-only: `restic snapshots --json` (+ up to 20 `restic stats` for snapshots without a summary) or `restic ls --json <snap> <dir>`
#                            (not recursive). No init, no host lock, no restic repo lock, fails when the
#                            repository does not exist. The result is posted back as JSON, at most 5000 entries.
#   RMM_BACKUP_MODE=restore  files: `restic restore <snap> --include <path>... --target <dir> --verify`
#                            (never --delete; no overwrite unless the job says overwrite and then only the
#                            original paths). image: `restic dump <snap> <image>` into a NEW file, sha256-checked.
#                            Takes the host lock like a backup, so a restore never runs beside one.
# TEST ONLY (never set in production):
#   RMM_BACKUP_TEST_SLEEP_IN_FREEZE=<sec>  sleep that long inside the freeze window, after the
#                                          snapshots exist (to test the watchdog)
#   RMM_BACKUP_TEST_VERIFY_IMAGE=1         after each image backup, compare sha256 of the restic
#                                          dump with the still-existing snapshot LV (log only)
# PostgreSQL hooks run a CHECKPOINT before the freeze (no backup mode, no backup_label): the result is
# crash-consistent ("crash"); "app" needs a MariaDB (FTWRL held over the snapshot) or sqlite (.backup) hook.
# Result keys added to the report: consistency_achieved (none|crash|app|inconsistent),
# snapshot_backend (lvm|unsupported|none), freeze_ms, hook_results ({"postgres:db":"ok|failed"}),
# volumes_seen ([{"path":"/","fstype":"ext4","size":bytes}] — the local filesystems found, for the host drive picker).
set -uo pipefail
umask 077

API="${RMM_BACKUP_API:-}"
TOKEN="${RMM_BACKUP_TOKEN:-}"
if [ -z "$API" ] || [ -z "$TOKEN" ]; then echo "RMM_BACKUP_API / RMM_BACKUP_TOKEN not set"; exit 2; fi

MODE="${RMM_BACKUP_MODE:-backup}"
case "$MODE" in backup|list|restore|media) ;; *) echo "RMM_BACKUP_MODE must be backup, list, restore or media"; exit 2 ;; esac
LIST_MAX=5000

BASE=/var/lib/rmm-backup
BIN="$BASE/bin"
mkdir -p "$BIN" "$BASE/cache" "$BASE/work" && chmod 700 "$BASE"
# one log per runner process: a second job queued behind the host lock must not write into the
# log of the run that holds it (and old logs of killed runners are swept)
find "$BASE/work" -maxdepth 1 -name 'run-*.log' -mmin +1440 -delete 2>/dev/null || true
LOG="$BASE/work/run-$$.log"
: > "$LOG"
T0=$(date +%s)
CANCEL_FLAG="$BASE/work/cancel-$$.flag"; POLL_PID=""   # the cancel poller creates the flag when the operator pressed Stop
rm -f "$CANCEL_FLAG"

# consistency state (reported even when the feature is off)
ACHIEVED=none; SNAP_BACKEND=none; FREEZE_MS=0
# run summary (reported on every backup; empty = unknown, sent as null)
S_CHANGED=""; S_UNMOD=""; S_DELETED=""; S_BYTES_NEW=""; S_BYTES_REMOVED=""; S_TOTAL_FILES=""; DIFF_PARENT=""
WARNS=(); SKIP_P=(); SKIP_R=()
warn_add() { [ ${#WARNS[@]} -lt 50 ] && WARNS+=("$(printf '%s' "$1" | cut -c1-500)"); return 0; }
skip_add() { [ ${#SKIP_P[@]} -lt 200 ] && { SKIP_P+=("$(printf '%s' "$1" | cut -c1-500)"); SKIP_R+=("$(printf '%s' "$2" | cut -c1-200)"); }; return 0; }
declare -A HOOK_RES=(); HOOK_ORDER=()
FREEZE_ACTIVE=0; LOGBUF=""
# docker state (reported on every run)
DOCKER_DETECTED=false; DOCKER_CONTAINERS=0; DOCKER_PROJECTS=(); DOCKER_FILES=()
DOCKER_EXPORT="$BASE/export"   # not under work/: work/ is excluded from every backup, this is backed up

# Inside the freeze window nothing may be written to a (possibly frozen) filesystem, so log lines
# are kept in a variable and flushed after the thaw.
log() {
  local line; line="$(date -u +%FT%TZ) $*"
  if [ "$FREEZE_ACTIVE" = 1 ]; then LOGBUF+="$line"$'\n'; return 0; fi
  printf '%s\n' "$line" | tee -a "$LOG"
}
flush_logbuf() {
  [ "$FREEZE_ACTIVE" = 1 ] && return 0
  [ -n "$LOGBUF" ] && { printf '%s' "$LOGBUF" | tee -a "$LOG"; LOGBUF=""; }
  return 0
}

# ---------------------------------------------------------------- HTTP
http_get() { # url -> stdout
  if command -v curl >/dev/null; then curl -fsSL --retry 3 -H "X-Backup-Token: $TOKEN" "$1"
  else wget -qO- --header="X-Backup-Token: $TOKEN" "$1"; fi
}
http_download() { # url file
  if command -v curl >/dev/null; then curl -fsSL --retry 3 -o "$2" "$1"
  else wget -qO "$2" "$1"; fi
}
http_post_json() { # url body
  if command -v curl >/dev/null; then
    curl -fsS --retry 3 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" -d "$2" "$1" >/dev/null
  else
    wget -qO- --header="X-Backup-Token: $TOKEN" --header="Content-Type: application/json" --post-data="$2" "$1" >/dev/null
  fi
}
json_str() {
  local s
  s=$(printf '%s' "$1" | tr -d '\000-\010\013\014\016-\037')
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}; s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}
num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }

# ---------------------------------------------------------------- progress telemetry
# `##PROGRESS {json}` lines go into the log next to the human lines; the server parses them out of the live log and does
# not store them. Keys (all optional but action): action, pct (0-100), done / total (bytes), eta (s), files, and the throughput
# keys speed (bytes/s over the last sample window), avg (bytes/s since the current target started), run_avg (bytes/s over the
# whole run so far), target (the volume / source path being backed up; stays on the phase lines that follow).
PHASE=""
PROG_TARGET=""
progress_line() { # action [pct done total eta files]; empty argument = not known
  local a=${1//[^A-Za-z0-9 ,.()\/+:_-]/}; shift
  local line="##PROGRESS {\"action\":\"$a\""
  [ -n "${1:-}" ] && line+=",\"pct\":$1"
  [ -n "${2:-}" ] && line+=",\"done\":$2"
  [ -n "${3:-}" ] && line+=",\"total\":$3"
  [ -n "${4:-}" ] && line+=",\"eta\":$4"
  [ -n "${5:-}" ] && line+=",\"files\":$5"
  [ -n "$PROG_TARGET" ] && line+=",\"target\":$(json_str "$PROG_TARGET")"
  line+="}"
  if [ "$FREEZE_ACTIVE" = 1 ]; then LOGBUF+="$line"$'\n'; else printf '%s\n' "$line" >> "$LOG"; fi
  return 0
}
phase() { PHASE="$1"; progress_line "$1"; }
hum_bytes() { awk -v b="${1:-0}" 'BEGIN{split("B KiB MiB GiB TiB",u," ");i=1;while(b>=1024&&i<5){b/=1024;i++}printf (i==1?"%d %s":"%.1f %s"),b,u[i]}'; }
hum_secs() { local s=${1:-0}; if [ "$s" -ge 3600 ]; then printf '%dh%02dm' $((s/3600)) $((s%3600/60)); elif [ "$s" -ge 60 ]; then printf '%dm%02ds' $((s/60)) $((s%60)); else printf '%ds' "$s"; fi; }
jnum() { printf '%s' "$1" | sed -n "s/.*\"$2\": *\([0-9][0-9.eE+-]*\).*/\1/p" | head -n 1; }
# one background follower per restic run: restic writes its --json status lines to $1; every ~2 s the newest one becomes a
# human line plus a ##PROGRESS line (cap: one per 2 s, so the log does not flood)
PROG_PID=""
# Throughput is computed here from (done, now). 3rd argument = the target (volume / path root); 4th = "attr": restic's
# current_files may then move the target to the longest source path that holds the file (it must hold for two samples).
# Without a file in the status line the target stays the one given, nothing is invented.
progress_watch_start() { # file [action] [target] [attr]
  progress_watch_stop
  local f=$1 act=${2:-${PHASE:-backing up files}} tgt=${3:-} attr=${4:-}
  local paths="$BASE/work/paths" carry=0
  [ -n "$tgt" ] && PROG_TARGET=$tgt
  [ -s "$BASE/work/prog.carry" ] && carry=$(num "$(cat "$BASE/work/prog.carry" 2>/dev/null)")
  [ -n "${RUN_T0:-}" ] || RUN_T0=$(date +%s)
  (
    trap 'exit 0' TERM
    last=""; t0=$(date +%s); d0=0; pt=$t0; pd=0; cand=""; cur=$tgt; rt0=$RUN_T0
    while :; do
      sleep 2 & wait $!
      st=$(tail -c 16384 "$f" 2>/dev/null | grep '"message_type":"status"' | tail -n 1)
      [ -n "$st" ] && [ "$st" != "$last" ] || continue
      last=$st
      pf=$(jnum "$st" percent_done); bd=$(jnum "$st" bytes_done); bt=$(jnum "$st" total_bytes)
      eta=$(jnum "$st" seconds_remaining); fd=$(jnum "$st" files_done)
      pct=""; [ -n "$pf" ] && pct=$(awk -v p="$pf" 'BEGIN{printf "%.1f", p*100}')
      bd=${bd%%.*}; bt=${bt%%.*}; eta=${eta%%.*}; fd=${fd%%.*}
      now=$(date +%s); spd=""; avg=""; ravg=""
      if [ -n "$bd" ]; then
        [ "$bd" -lt "$pd" ] && { d0=0; pd=0; }
        if [ "$attr" = attr ] && [ -s "$paths" ]; then
          cf=$(printf '%s' "$st" | sed -n 's/.*"current_files": *\["\([^"]*\)".*/\1/p' | head -n 1)
          c=""
          if [ -n "$cf" ]; then
            while IFS= read -r sp; do
              [ -n "$sp" ] || continue
              case "$cf" in "$sp"|"${sp%/}"/*) [ ${#sp} -gt ${#c} ] && c=$sp ;; esac
            done < "$paths"
          fi
          if [ -n "$c" ] && [ "$c" != "$cur" ]; then
            if [ "$c" = "$cand" ]; then cur=$c; t0=$now; d0=$bd; cand=""; else cand=$c; fi
          elif [ -n "$c" ]; then cand=""; fi
        fi
        dt=$((now-pt)); [ "$dt" -ge 1 ] && { spd=$(( (bd-pd)/dt )); [ "$spd" -lt 0 ] && spd=0; }
        ta=$((now-t0)); [ "$ta" -ge 1 ] && { avg=$(( (bd-d0)/ta )); [ "$avg" -lt 0 ] && avg=0; }
        tr=$((now-rt0)); [ "$tr" -ge 1 ] && ravg=$(( (carry+bd)/tr ))
        pt=$now; pd=$bd
        printf '%s\n' "$bd" > "$BASE/work/prog.last"
      fi
      hl="progress: ${act}"; [ -n "$cur" ] && hl+=" [$cur]"; [ -n "$pct" ] && hl+=" ${pct}%"
      [ -n "$bd" ] && hl+=" $(hum_bytes "$bd")"; [ -n "$bt" ] && [ "${bt:-0}" -gt 0 ] && hl+=" of $(hum_bytes "$bt")"
      [ -n "$spd" ] && hl+=", $(hum_bytes "$spd")/s"; [ -n "$avg" ] && hl+=", avg $(hum_bytes "$avg")/s"
      [ -n "$fd" ] && hl+=", $fd files"; [ -n "$eta" ] && hl+=", ETA $(hum_secs "$eta")"
      printf '%s %s\n' "$(date -u +%FT%TZ)" "$hl" >> "$LOG"
      a=${act//[^A-Za-z0-9 ,.()\/+:_-]/}
      l="##PROGRESS {\"action\":\"$a\""
      [ -n "$pct" ] && l+=",\"pct\":$pct"; [ -n "$bd" ] && l+=",\"done\":$bd"; [ -n "$bt" ] && l+=",\"total\":$bt"
      [ -n "$eta" ] && l+=",\"eta\":$eta"; [ -n "$fd" ] && l+=",\"files\":$fd"
      [ -n "$spd" ] && l+=",\"speed\":$spd"; [ -n "$avg" ] && l+=",\"avg\":$avg"; [ -n "$ravg" ] && l+=",\"run_avg\":$ravg"
      [ -n "$cur" ] && l+=",\"target\":$(json_str "$cur")"
      printf '%s}\n' "$l" >> "$LOG"
    done
  ) 9>&- >/dev/null 2>&1 &
  PROG_PID=$!
}
progress_watch_stop() {
  if [ -n "$PROG_PID" ]; then kill "$PROG_PID" 2>/dev/null; wait "$PROG_PID" 2>/dev/null; PROG_PID=""; fi
  # the bytes of this restic run join the run-level total (the next restic run counts from 0 again)
  if [ -s "$BASE/work/prog.last" ]; then
    printf '%s\n' $(( $(num "$(cat "$BASE/work/prog.carry" 2>/dev/null)") + $(num "$(cat "$BASE/work/prog.last" 2>/dev/null)") )) > "$BASE/work/prog.carry"
    rm -f "$BASE/work/prog.last"
  fi
  return 0
}
nnum() { case "$1" in ''|*[!0-9]*) echo null ;; *) echo "$1" ;; esac; }   # unknown stays null
warns_json() {
  local out="[" w first=1
  for w in ${WARNS[@]+"${WARNS[@]}"}; do [ "$first" = 1 ] || out+=","; first=0; out+="$(json_str "$w")"; done
  printf '%s]' "$out"
}
skipped_json() {
  local out="[" i first=1
  for i in "${!SKIP_P[@]}"; do
    [ "$first" = 1 ] || out+=","; first=0
    out+="{\"path\":$(json_str "${SKIP_P[$i]}"),\"reason\":$(json_str "${SKIP_R[$i]}")}"
  done
  printf '%s]' "$out"
}

hook_results_json() {
  local out="{" n first=1
  for n in ${HOOK_ORDER[@]+"${HOOK_ORDER[@]}"}; do
    [ "$first" = 1 ] || out+=","; first=0
    out+="$(json_str "$n"):$(json_str "${HOOK_RES[$n]}")"
  done
  printf '%s}' "$out"
}

docker_projects_json() {
  local out="[" d first=1
  for d in ${DOCKER_PROJECTS[@]+"${DOCKER_PROJECTS[@]}"}; do
    [ "$first" = 1 ] || out+=","; first=0
    out+="$(json_str "$d")"
  done
  printf '%s]' "$out"
}

# list / restore state
LIST_NODES="$BASE/work/list-$$.nodes"; LIST_SNAPS="$BASE/work/list-$$.snaps"; LIST_BODY="$BASE/work/list-$$.body"
LIST_TRUNC=false; RES_FILES=0; RES_BYTES=0; RESTORE_PARTIAL=""

post_file() { # url file  (a listing can be far larger than one argv word)
  if command -v curl >/dev/null; then
    curl -fsS --retry 3 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$2" "$1" >/dev/null
  else
    wget -qO- --header="X-Backup-Token: $TOKEN" --header="Content-Type: application/json" --post-file="$2" "$1" >/dev/null
  fi
}

report_read() { # status message — the report of a list or restore run
  local status="$1" msg="$2"
  {
    printf '{"phase":"done","status":%s,"message":%s,' "$(json_str "$status")" "$(json_str "$msg")"
    if [ "$MODE" = media ]; then
      [ "$status" = ok ] && printf '"media":%s,' "$(media_json)"
    elif [ "$MODE" = list ]; then
      printf '"op":%s,"truncated":%s,' "$(json_str "${J_OP:-}")" "$LIST_TRUNC"
      if [ "$status" = ok ] && [ "${J_OP:-}" = ls ]; then
        printf '"entries":['; [ -s "$LIST_NODES" ] && paste -sd, "$LIST_NODES"; printf '],'
      elif [ "$status" = ok ]; then
        printf '"snapshots":'; if [ -s "$LIST_SNAPS" ]; then cat "$LIST_SNAPS"; else printf '[]'; fi; printf ','
        printf '"sizes":{%s},' "${LIST_SIZES:-}"
      fi
    else
      printf '"files_restored":%s,"bytes_restored":%s,' "$(num "$RES_FILES")" "$(num "$RES_BYTES")"
    fi
    printf '"log":%s}' "$(json_str "$(tail -n 300 "$LOG")")"
  } > "$LIST_BODY"
  post_file "$API/backup/agent/report/" "$LIST_BODY" || echo "could not post the result to $API"
  rm -f "$LIST_BODY"
}

# ---------------------------------------------------------------- live log
# Every 10 s (and once more before the final report) the new bytes of the log go to
# $API/backup/agent/log/ as {token, offset, chunk}: offset = bytes already sent, chunk <= 64 KB cut at a line end.
# Offsets are BYTES (stat / tail -c). A rejection (409 carries the `offset` the server wants) RESETS the sent-offset to
# the server's value and the rest is resent from there; the log stays in the local file. After 3 rejections in a row the
# runner stops posting and copies the undelivered rest to $LIVE_DIR/../rmmb-undelivered-<pid>.log (see live_giveup).
# Best effort only: any failure here is swallowed and retried on the next tick; it never fails the run.
# State lives on tmpfs (/run) so a frozen filesystem cannot block it; the log is only read.
LIVE_PID=""
LIVE_DIR=$(mktemp -d /run/rmmb-live.XXXXXX 2>/dev/null || mktemp -d 2>/dev/null) || LIVE_DIR=""
live_flush() { # [final]: send what is new; without "final" only complete lines
  [ -n "$LIVE_DIR" ] || return 0
  local final=${1:-0} off size n cut tailn loops=0 c j want
  [ -e "$LIVE_DIR/gaveup" ] && return 0
  off=$(cat "$LIVE_DIR/off" 2>/dev/null); off=$(num "$off")
  while [ $loops -lt 64 ]; do
    loops=$((loops + 1))
    size=$(stat -c %s "$LOG" 2>/dev/null) || return 0
    [ "$off" -le "$size" ] || off=$size
    [ "$off" -lt "$size" ] || return 0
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
    if ! live_post "$LIVE_DIR/body"; then
      LIVE_FAILS=$((LIVE_FAILS + 1))
      want=$(tr -d '\n' < "$LIVE_DIR/resp" 2>/dev/null | sed -n 's/.*"offset"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p')
      if [ -n "$want" ]; then [ "$want" -le "$size" ] || want=$size; printf '%s' "$want" > "$LIVE_DIR/off"; fi   # resume where the server says
      [ "$LIVE_FAILS" -ge 3 ] && live_giveup
      return 0
    fi
    LIVE_FAILS=0
    off=$((off + cut)); printf '%s' "$off" > "$LIVE_DIR/off"
  done
  return 0
}
LIVE_FAILS=0
live_giveup() { # delivery abandoned: keep the undelivered rest of the log in a local file, never fail the run
  local o; o=$(num "$(cat "$LIVE_DIR/off" 2>/dev/null)")
  LIVE_UNDELIVERED="/var/tmp/rmmb-undelivered-$$.log"
  tail -c +$((o + 1)) "$LOG" > "$LIVE_UNDELIVERED" 2>/dev/null || true
  printf '%s' "$LIVE_UNDELIVERED" > "$LIVE_DIR/gaveup"
}
live_post() { # file; true only on HTTP 200. The response body lands in $LIVE_DIR/resp (a 409 holds the offset to resume at)
  : > "$LIVE_DIR/resp"
  if command -v curl >/dev/null; then
    [ "$(curl -sS --max-time 20 -o "$LIVE_DIR/resp" -w '%{http_code}' -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$1" "$API/backup/agent/log/" 2>/dev/null)" = 200 ]
  else
    wget -qO "$LIVE_DIR/resp" -T 20 --content-on-error --header="X-Backup-Token: $TOKEN" --header="Content-Type: application/json" --post-file="$1" "$API/backup/agent/log/" >/dev/null 2>&1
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
  if [ -n "$LIVE_DIR" ] && [ -e "$LIVE_DIR/gaveup" ]; then
    live_giveup   # refresh with the final lines
    log "the live log could not be delivered to the server (3 rejections in a row); the undelivered part is in $(cat "$LIVE_DIR/gaveup"). The backup itself was not affected."
  fi
  return 0
}
live_cleanup() {
  if [ -n "$LIVE_PID" ]; then kill "$LIVE_PID" 2>/dev/null; LIVE_PID=""; fi
  [ -n "$LIVE_DIR" ] && rm -rf "$LIVE_DIR"
  return 0
}

VOLUMES_JSON='[]'
REPORTED=0
report_done() { # status message
  local status="$1" msg="$2" dur=$(( $(date +%s) - T0 ))
  progress_watch_stop
  local act=finished
  if [ -e "$CANCEL_FLAG" ]; then
    local by; by=$(head -c 100 "$CANCEL_FLAG" 2>/dev/null | tr -cd 'A-Za-z0-9._@ -')
    status=cancelled; act=cancelled; msg="cancelled by ${by:-an operator} at ${PHASE:-start} (restic stopped, snapshots and mounts cleaned up)"
    # restic unlocks the repository itself on SIGINT; if a lock survived the stop, remove it once (stale locks only)
    if [ "$MODE" = backup ] && [ -n "${RESTIC_REPOSITORY:-}" ] && type r >/dev/null 2>&1; then
      timeout 120 "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} unlock >>"$LOG" 2>&1 </dev/null || true
    fi
  elif [ "$status" = error ]; then act=failed; fi
  log "result: $status — $msg"
  progress_line "$act" 100
  live_final_flush   # everything up to and including the result line reaches the live log before the report
  if [ "$MODE" != backup ]; then report_read "$status" "$msg"; REPORTED=1; return 0; fi
  local body
  body="{\"phase\":\"done\",\"status\":$(json_str "$status"),\"message\":$(json_str "$msg"),"
  body+="\"bytes_added\":$(num "${S_ADDED:-0}"),\"total_bytes\":$(num "${S_TOTAL:-0}"),"
  body+="\"files_new\":$(num "${S_FILES_NEW:-0}"),\"snapshots\":$(num "${S_SNAPS:-0}"),"
  body+="\"snapshot_id\":$(json_str "${S_SNAP:-}"),\"duration_seconds\":$dur,"
  body+="\"files_changed\":$(nnum "$S_CHANGED"),\"files_unmodified\":$(nnum "$S_UNMOD"),\"files_deleted\":$(nnum "$S_DELETED"),"
  body+="\"bytes_new_files\":$(nnum "$S_BYTES_NEW"),\"bytes_removed\":$(nnum "$S_BYTES_REMOVED"),\"total_files\":$(nnum "$S_TOTAL_FILES"),"
  body+="\"diff_parent\":$(json_str "$DIFF_PARENT"),\"warnings\":$(warns_json),\"skipped\":$(skipped_json),"
  body+="\"consistency_achieved\":$(json_str "$ACHIEVED"),\"snapshot_backend\":$(json_str "$SNAP_BACKEND"),"
  body+="\"freeze_ms\":$(num "$FREEZE_MS"),\"hook_results\":$(hook_results_json),"
  body+="\"docker_detected\":$DOCKER_DETECTED,\"docker_projects\":$(docker_projects_json),\"docker_containers\":$(num "$DOCKER_CONTAINERS"),"
  body+="\"volumes_seen\":${VOLUMES_JSON:-[]},"
  body+="\"log\":$(json_str "$(tail -n 300 "$LOG")")}"
  http_post_json "$API/backup/agent/report/" "$body" || echo "could not post the result to $API"
  REPORTED=1
}
fail() { report_done error "$1"; exit 1; }

# ---------------------------------------------------------------- consistent backups (LVM snapshots)
# State. Everything here is idempotent so the EXIT trap can run it twice.
TMPD=""                       # tmpfs scratch dir (/run): fifos, plan, watchdog flag. Never a frozen fs.
FROZEN=(); SNAP_CREATED=()    # mounts currently frozen / "vg/rmmb_lv" snapshots created by this run
WD_PID=""; USE_SNAP=0; HOOKS_STAGED=0; POST_FAIL=0; WD_FIRED=0
declare -A HOOK_PID=() SESS_W=() SESS_R=()
IMG_SNAPS=(); IMG_FAIL=""
H_TYPE=(); H_DB=(); H_PATH=(); H_NAME=()
SNAP_LVS=(); SNAP_WHY=""; FREEZE_ORDER=(); PARTIAL_LIVE=""
declare -A SNAP_MNT_LV=() SNAP_LV_MNT=() SNAP_LV_FS=() SNAP_COW=() MNT_FS=() MNT_SRC=()
ALL_MNTS=()

# LVM warns about the inherited host-lock fd 9 on every call; give its tools no such fd
lvs() { command lvs "$@" 9>&-; }
vgs() { command vgs "$@" 9>&-; }
pvs() { command pvs "$@" 9>&-; }
lvremove() { command lvremove "$@" 9>&-; }
vgcfgbackup() { command vgcfgbackup "$@" 9>&-; }

tick() { # sets TICK to epoch milliseconds (no fork when bash has EPOCHREALTIME)
  if [ -n "${EPOCHREALTIME:-}" ]; then TICK=$(( ${EPOCHREALTIME/[.,]/} / 1000 ))
  else TICK=$(( $(date +%s%N) / 1000000 )); fi
}

close_fds() { # in a subshell: drop every inherited fd >2 (flock fd 9, hook fifos) so a detached child holds nothing
  local f n
  for f in /proc/self/fd/*; do
    n=${f##*/}
    case $n in 0|1|2|255|'') ;; *) eval "exec $n>&-" 2>/dev/null ;; esac
  done
}

# The watchdog is a separate session and does not depend on the runner: after FREEZE_MAX it
# thaws every frozen mount and kills the hook sessions; if the runner is dead it also removes
# the snapshots and the scratch dir.
WD_CODE='
secs=$1; rpid=$2; hpids=$3; snaps=$4; tmpd=$5; shift 5
trap '"'"'kill "$sp" 2>/dev/null; exit 0'"'"' TERM
sleep "$secs" & sp=$!
wait "$sp"
: > "$tmpd/wd_fired" 2>/dev/null
for m in "$@"; do fsfreeze -u "$m" >/dev/null 2>&1; done
for p in $hpids; do pkill -TERM -P "$p" 2>/dev/null; kill "$p" 2>/dev/null; done
if ! kill -0 "$rpid" 2>/dev/null; then
  for s in $snaps; do lvremove -f "$s" >/dev/null 2>&1; done
  rm -rf "$tmpd"
fi
'

hook_names() { [ ${#HOOK_PID[@]} -gt 0 ] && printf '%s\n' "${!HOOK_PID[@]}"; return 0; }

start_watchdog() {
  local lv snaps="" hp="" n
  for lv in "${SNAP_LVS[@]}"; do snaps+=" ${lv%/*}/rmmb_${lv#*/}"; done
  for n in $(hook_names); do hp+=" ${HOOK_PID[$n]}"; done
  rm -f "$TMPD/wd_fired"
  ( close_fds; exec setsid bash -c "$WD_CODE" rmmb-watchdog "$FREEZE_MAX" "$$" "$hp" "$snaps" "$TMPD" \
      "${FREEZE_ORDER[@]}" </dev/null >/dev/null 2>&1 ) &
  WD_PID=$!
  kill -0 "$WD_PID" 2>/dev/null
}
kill_watchdog() {
  [ -n "$WD_PID" ] || return 0
  kill "$WD_PID" 2>/dev/null   # its TERM trap stops the sleep and exits without thawing
  WD_PID=""
}

thaw_all() { # thaw every mount we froze, children first
  local i m
  for (( i=${#FROZEN[@]}-1; i>=0; i-- )); do
    m=${FROZEN[$i]}
    "${FSFREEZE:-fsfreeze}" -u "$m" 2>/dev/null || log "fsfreeze -u $m: failed (already thawed?)"
  done
  FROZEN=()
}

thaw_quiet() { # fsfreeze -u on everything we froze or were about to freeze; errors ignored, no logging
  local i
  for (( i=${#FROZEN[@]}-1; i>=0; i-- )); do "${FSFREEZE:-fsfreeze}" -u "${FROZEN[$i]}" >/dev/null 2>&1 9>&-; done
  for (( i=${#FREEZE_ORDER[@]}-1; i>=0; i-- )); do "${FSFREEZE:-fsfreeze}" -u "${FREEZE_ORDER[$i]}" >/dev/null 2>&1 9>&-; done
  FROZEN=()
}

remove_snapshots() {
  local s tries
  for s in ${SNAP_CREATED[@]+"${SNAP_CREATED[@]}"}; do
    tries=0
    until lvremove -f "$s" >/dev/null 2>&1 || ! lvs "$s" >/dev/null 2>&1; do
      tries=$((tries+1)); [ $tries -ge 8 ] && { log "could not remove snapshot $s — remove it by hand: lvremove -f $s"; break; }
      sleep 1
    done
  done
  SNAP_CREATED=()
}

consistency_cleanup() {
  [ -n "$TMPD$WD_PID" ] || [ ${#FROZEN[@]} -gt 0 ] || [ ${#SNAP_CREATED[@]} -gt 0 ] || [ ${#HOOK_PID[@]} -gt 0 ] || return 0
  # thaw every mount of the freeze set, silently (no log write to a possibly frozen fs), before the
  # watchdog goes: a signal can land between fsfreeze and the bookkeeping, so FROZEN alone is not trusted
  thaw_quiet
  FREEZE_ACTIVE=0
  kill_watchdog
  hooks_kill
  remove_snapshots
  [ -d "$BASE/hooks" ] && rm -rf "$BASE/hooks" "$BASE/meta"
  [ -n "$TMPD" ] && rm -rf "$TMPD"; TMPD=""
  flush_logbuf
}

# ---- hook sessions: one long-lived client per hook, talking over fifos in $TMPD
hook_session_start() { # name cmd...   (cmd runs as root unless the caller wraps it in sudo)
  local n=$1 fdw fdr; shift
  mkfifo "$TMPD/$n.in" "$TMPD/$n.out" || return 1
  ( close_fds; cd / ; exec "$@" < "$TMPD/$n.in" > "$TMPD/$n.out" 2> "$TMPD/$n.err" ) &
  HOOK_PID[$n]=$!
  exec {fdw}<>"$TMPD/$n.in"; exec {fdr}<>"$TMPD/$n.out"   # read-write: never blocks on a dead peer
  SESS_W[$n]=$fdw; SESS_R[$n]=$fdr
}
sess_send() { printf '%s\n' "$2" >&"${SESS_W[$1]}" 2>/dev/null; }
sess_wait() { # name sentinel limit-seconds ; output lines before the sentinel in SESS_OUT
  local n=$1 want=$2 limit=$3 line rc waited=0
  SESS_OUT=""
  while :; do
    IFS= read -r -t 1 -u "${SESS_R[$n]}" line; rc=$?
    if [ $rc -eq 0 ]; then
      [ "$line" = "$want" ] && return 0
      SESS_OUT+="$line"$'\n'
    elif [ $rc -gt 128 ]; then
      waited=$((waited+1))
      kill -0 "${HOOK_PID[$n]}" 2>/dev/null || return 1
      [ "$waited" -ge "$limit" ] && return 1
    else return 1; fi
  done
}
sess_err() { [ -s "$TMPD/$1.err" ] && tr '\n' ' ' < "$TMPD/$1.err" | cut -c1-300; }
sess_close() { # name — close our ends, kill the client
  local n=$1 fd
  if [ -n "${HOOK_PID[$n]:-}" ]; then
    pkill -TERM -P "${HOOK_PID[$n]}" 2>/dev/null; kill "${HOOK_PID[$n]}" 2>/dev/null
    unset "HOOK_PID[$n]"
  fi
  if [ -n "${SESS_W[$n]:-}" ]; then fd=${SESS_W[$n]}; exec {fd}>&-; unset "SESS_W[$n]"; fi
  if [ -n "${SESS_R[$n]:-}" ]; then fd=${SESS_R[$n]}; exec {fd}>&-; unset "SESS_R[$n]"; fi
}
hooks_kill() { # idempotent; ends every session (a closed mariadb session drops its table lock)
  local n
  for n in $(hook_names); do
    case $n in my_*) sess_send "$n" 'UNLOCK TABLES;' ;; esac
    sess_close "$n"
  done
}

pg_prefix() { if command -v sudo >/dev/null; then PGP=(sudo -n -u postgres); else PGP=(runuser -u postgres --); fi; }

hook_set() { HOOK_RES[$1]=$2; local x; for x in ${HOOK_ORDER[@]+"${HOOK_ORDER[@]}"}; do [ "$x" = "$1" ] && return 0; done; HOOK_ORDER+=("$1"); }

# pre-freeze part of each hook. Returns non-zero when a hook failed.
pre_hooks() {
  local i t d p name stage ver rc=0 dest hash bin
  mkdir -p "$BASE/hooks"; chmod 700 "$BASE/hooks"
  for i in "${!H_TYPE[@]}"; do
    t=${H_TYPE[$i]}; d=${H_DB[$i]}; p=${H_PATH[$i]}; name=${H_NAME[$i]}
    case $t in
      postgres)   # validated here; the CHECKPOINT itself runs last, right before the freeze (below)
        if ! [[ $d =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$ ]]; then log "hook $name: bad database name"; hook_set "$name" failed; rc=1; continue; fi
        command -v psql >/dev/null || { log "hook $name: psql not installed"; hook_set "$name" failed; rc=1; continue; }
        ;;
      mariadb)
        if ! [[ $d =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$ ]]; then log "hook $name: bad database name"; hook_set "$name" failed; rc=1; continue; fi
        bin=$(command -v mariadb || command -v mysql) || { log "hook $name: no mariadb/mysql client"; hook_set "$name" failed; rc=1; continue; }
        command -v mariabackup >/dev/null && log "hook $name: mariabackup is installed but not used in this version; using FLUSH TABLES WITH READ LOCK + snapshot"
        hook_session_start "my_$d" "$bin" -n -N -B -D "$d" || { hook_set "$name" failed; rc=1; continue; }
        sess_send "my_$d" 'SELECT @@version;'; sess_send "my_$d" "SELECT 'RMMB_END';"
        if ! sess_wait "my_$d" RMMB_END 30; then log "hook $name: cannot connect: $(sess_err "my_$d")"; hook_set "$name" failed; rc=1; continue; fi
        ver=${SESS_OUT%%.*}
        sess_send "my_$d" 'FLUSH TABLES WITH READ LOCK;'; sess_send "my_$d" "SELECT 'RMMB_END';"
        if ! sess_wait "my_$d" RMMB_END 90; then log "hook $name: could not take the global read lock: $(sess_err "my_$d")"; hook_set "$name" failed; rc=1; continue; fi
        if [ "$(num "${ver//[!0-9]/}")" -ge 11 ]; then stage='SHOW BINLOG STATUS;'; else stage='SHOW MASTER STATUS;'; fi
        sess_send "my_$d" "$stage"; sess_send "my_$d" "SELECT 'RMMB_END';"
        if ! sess_wait "my_$d" RMMB_END 30; then log "hook $name: $stage failed: $(sess_err "my_$d")"; hook_set "$name" failed; rc=1; continue; fi
        mkdir -p "$BASE/hooks/$d"
        { printf '# %s at %s (server %s)\n' "${stage%;}" "$(date -u +%FT%TZ)" "$ver"; if [ -n "$SESS_OUT" ]; then printf '%s' "$SESS_OUT"; else echo "(binary logging is off)"; fi; } > "$BASE/hooks/$d/binlog_status"
        HOOKS_STAGED=1
        log "hook $name: global read lock held"
        ;;
      sqlite)
        hash=$(printf '%s' "$p" | cksum | cut -d' ' -f1)
        if [ -z "$p" ] || [[ $p != /* ]] || [[ $p == *\'* ]] || [ ! -f "$p" ]; then log "hook $name: database file missing or unsafe name"; hook_set "$name" failed; rc=1; continue; fi
        command -v sqlite3 >/dev/null || { log "hook $name: sqlite3 not installed"; hook_set "$name" failed; rc=1; continue; }
        dest="$BASE/hooks/sqlite-$hash/${p##*/}"; mkdir -p "${dest%/*}"; rm -f "$dest"
        if sqlite3 "$p" ".backup '$dest'" 2>>"$LOG"; then hook_set "$name" ok; HOOKS_STAGED=1; log "hook $name: copy staged"
        else log "hook $name: sqlite3 .backup failed"; hook_set "$name" failed; rc=1; fi
        ;;
    esac
  done
  # PostgreSQL: no backup mode and no backup_label (without a WAL archive a label-based restore fails
  # with "WAL ends before end of online backup"). The snapshot is crash-consistent; a CHECKPOINT just
  # before the freeze flushes dirty buffers, which keeps crash recovery after a restore short.
  for i in "${!H_TYPE[@]}"; do
    [ "${H_TYPE[$i]}" = postgres ] || continue
    d=${H_DB[$i]}; name=${H_NAME[$i]}
    [ -z "${HOOK_RES[$name]:-}" ] || continue   # already failed above
    pg_prefix
    if out=$(cd / && timeout 120 "${PGP[@]}" psql -X -q -d "$d" -c 'CHECKPOINT' 2>&1 9>&-); then
      mkdir -p "$BASE/hooks/$d"
      printf '%s\n' "PostgreSQL restore = restore the whole datadir (data + pg_wal) from this snapshot and start it." \
        "It recovers by crash recovery from the snapshot, exactly as after a power cut." \
        "Do NOT place a backup_label in the datadir (there is none here, and one would make recovery fail with" \
        "'WAL ends before end of online backup' because no WAL archive exists)." > "$BASE/hooks/$d/README.txt"
      HOOKS_STAGED=1; hook_set "$name" ok; log "hook $name: CHECKPOINT done"
    else
      log "hook $name: CHECKPOINT failed: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"; hook_set "$name" failed; rc=1
    fi
  done
  return $rc
}
# after the thaw: end backup mode / release locks. Failures are recorded, never fatal.
post_hooks() {
  local i t d name
  for i in "${!H_TYPE[@]}"; do
    t=${H_TYPE[$i]}; d=${H_DB[$i]}; name=${H_NAME[$i]}
    case $t in
      mariadb)
        [ -n "${HOOK_PID[my_$d]:-}" ] || { [ -n "${HOOK_RES[$name]:-}" ] || hook_set "$name" failed; continue; }
        sess_send "my_$d" 'UNLOCK TABLES;'; sess_send "my_$d" "SELECT 'RMMB_END';"
        if sess_wait "my_$d" RMMB_END 30; then hook_set "$name" ok; log "hook $name: lock released"
        else log "hook $name: UNLOCK failed (session closed instead)"; hook_set "$name" failed; POST_FAIL=1; fi
        sess_close "my_$d"
        ;;
    esac
  done
}

# ---- resolving paths to LVM volumes
load_mounts() {
  local t fs src
  ALL_MNTS=(); MNT_FS=(); MNT_SRC=()
  while IFS=' ' read -r t fs src; do
    printf -v t '%b' "$t"
    [ -n "${MNT_FS[$t]+x}" ] || ALL_MNTS+=("$t")
    MNT_FS[$t]=$fs; MNT_SRC[$t]=$src
  done < <(findmnt -rn -o TARGET,FSTYPE,SOURCE)
}
under() { # child parent
  if [ "$2" = / ]; then [ "$1" != / ]; else [[ $1 == "$2"/* ]]; fi
}
is_real_fs() { case "$1" in ext2|ext3|ext4|xfs|btrfs|zfs|vfat|exfat|ntfs|ntfs3|f2fs|jfs|reiserfs|nfs|nfs4|cifs|smb3|fuseblk) return 0 ;; esac; return 1; }

# classify one mount point: 0 = snapshot-able LVM ext4/xfs (recorded), 1 = not
lvm_classify() {
  local t=$1 fs=${MNT_FS[$1]:-} src=${MNT_SRC[$1]:-} info vg lv attr
  SNAP_WHY=""
  case $fs in ext4|xfs) ;; *) SNAP_WHY="$t is $fs (only ext4/xfs on LVM can be snapshotted)"; return 1 ;; esac
  case $src in /dev/*) ;; *) SNAP_WHY="$t is on $src, not an LVM volume"; return 1 ;; esac
  info=$(lvs --noheadings --separator '|' -o vg_name,lv_name,lv_attr "$src" 2>/dev/null | head -n 1 | tr -d ' ')
  [ -n "$info" ] || { SNAP_WHY="$t ($src) is not an LVM logical volume"; return 1; }
  IFS='|' read -r vg lv attr <<< "$info"
  case ${attr:0:1} in -|o) ;; *) SNAP_WHY="$t ($vg/$lv) is a $attr volume (thin/snapshot/cache volumes are not supported)"; return 1 ;; esac
  if [ -z "${SNAP_LV_MNT[$vg/$lv]:-}" ]; then
    SNAP_LVS+=("$vg/$lv"); SNAP_LV_MNT[$vg/$lv]=$t; SNAP_LV_FS[$vg/$lv]=$fs; SNAP_MNT_LV[$t]="$vg/$lv"
  fi
  return 0
}

resolve_snapshots() { # fills SNAP_*; returns 1 with SNAP_WHY when this job cannot be snapshotted
  local p rp cont m
  SNAP_LVS=(); SNAP_LV_MNT=(); SNAP_LV_FS=(); SNAP_MNT_LV=(); PARTIAL_LIVE=""
  local tool
  for tool in lvs vgs lvcreate lvremove fsfreeze findmnt unshare chroot; do
    command -v "$tool" >/dev/null || { SNAP_WHY="$tool is not installed"; return 1; }
  done
  load_mounts
  while IFS= read -r p; do
    [ -z "$p" ] && continue
    rp=$(readlink -f "$p") || rp=$p
    cont=$(findmnt -n -o TARGET -T "$rp" 2>/dev/null | head -n 1); printf -v cont '%b' "$cont"
    [ -n "$cont" ] || { SNAP_WHY="cannot find the mount holding $p"; return 1; }
    [ -n "${SNAP_MNT_LV[$cont]:-}" ] || lvm_classify "$cont" || return 1
    # mounts below the path: restic would cross into them, so they must show the snapshot too
    for m in "${ALL_MNTS[@]}"; do
      under "$m" "$rp" || continue
      [ -n "${SNAP_MNT_LV[$m]:-}" ] && continue
      is_real_fs "${MNT_FS[$m]}" || continue
      if lvm_classify "$m"; then :; else
        PARTIAL_LIVE+=" $m(${MNT_FS[$m]})"
      fi
    done
  done < "$BASE/work/paths"
  [ ${#SNAP_LVS[@]} -gt 0 ] || { SNAP_WHY="no snapshot-able volume holds the paths"; return 1; }
  return 0
}

sweep_stale() { # leftovers of a killed runner (we hold the host lock, so none can be live)
  local lv vg seen=" " name attr
  for lv in "${SNAP_LVS[@]}"; do
    vg=${lv%/*}; case $seen in *" $vg "*) continue ;; esac; seen+="$vg "
    while read -r name attr; do
      case $name in rmmb_*) case ${attr:0:1} in s|S) log "removing stale snapshot $vg/$name"; lvremove -f "$vg/$name" >>"$LOG" 2>&1 ;; esac ;; esac
    done < <(lvs --noheadings -o lv_name,lv_attr "$vg" 2>/dev/null)
  done
  find /run -maxdepth 1 -name 'rmmb.*' -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
}

space_check() { # cow = origin * COW_PERCENT / 100, per VG; never freeze when it does not fit
  local lv vg size ext cow free; declare -A need=()
  for lv in "${SNAP_LVS[@]}"; do
    vg=${lv%/*}
    size=$(lvs --noheadings --nosuffix --units b -o lv_size "$lv" | tr -d ' '); size=${size%%.*}
    ext=$(vgs --noheadings --nosuffix --units b -o vg_extent_size "$vg" | tr -d ' '); ext=${ext%%.*}
    size=$(num "$size"); ext=$(num "$ext"); [ "$ext" -gt 0 ] || ext=4194304
    cow=$(( size * COW_PERCENT / 100 )); [ "$cow" -lt 4194304 ] && cow=4194304
    cow=$(( (cow + ext - 1) / ext * ext ))
    SNAP_COW[$lv]=$cow; need[$vg]=$(( ${need[$vg]:-0} + cow ))
  done
  for vg in "${!need[@]}"; do
    free=$(vgs --noheadings --nosuffix --units b -o vg_free "$vg" | tr -d ' '); free=$(num "${free%%.*}")
    if [ "${need[$vg]}" -gt "$free" ]; then
      SNAP_WHY="not enough free space in VG $vg for snapshots: need ${need[$vg]} bytes (${COW_PERCENT}% of the volumes), $free free"
      return 1
    fi
  done
  return 0
}

# ---- the freeze window. Nothing in here writes to disk: logs are buffered, scratch is tmpfs.
freeze_and_snapshot() {
  local m lv failmsg="" t0 t1 snap
  mapfile -t FREEZE_ORDER < <(for m in "${!SNAP_MNT_LV[@]}"; do printf '%s\n' "$m"; done | LC_ALL=C sort)
  FSFREEZE=$(command -v fsfreeze); LVCREATE=$(command -v lvcreate)
  start_watchdog || { SNAP_WHY="could not start the freeze watchdog"; return 1; }
  FREEZE_ACTIVE=1
  tick; t0=$TICK
  for m in "${FREEZE_ORDER[@]}"; do
    # record BEFORE freezing: a signal handled right after fsfreeze returns must still find it in FROZEN
    FROZEN+=("$m")
    if ! "$FSFREEZE" -f "$m" 2>"$TMPD/err" 9>&-; then
      FROZEN=("${FROZEN[@]:0:${#FROZEN[@]}-1}"); failmsg="fsfreeze -f $m failed"; break
    fi
  done
  if [ -z "$failmsg" ]; then
    for lv in "${SNAP_LVS[@]}"; do
      # record BEFORE creating (remove_snapshots tolerates a name that never came to exist)
      SNAP_CREATED+=("${lv%/*}/rmmb_${lv#*/}")
      if ! "$LVCREATE" -s -y -A n -n "rmmb_${lv#*/}" -L "${SNAP_COW[$lv]}b" "/dev/$lv" >"$TMPD/lvout" 2>"$TMPD/err" 9>&-; then
        failmsg="lvcreate for $lv failed"; break
      fi
    done
  fi
  if [ -z "$failmsg" ] && [ -n "${RMM_BACKUP_TEST_SLEEP_IN_FREEZE:-}" ]; then sleep "$RMM_BACKUP_TEST_SLEEP_IN_FREEZE" 9>&- & wait $!; fi   # wait: a trapped signal is handled at once
  thaw_all
  tick; t1=$TICK
  FREEZE_ACTIVE=0
  kill_watchdog
  FREEZE_MS=$(( t1 - t0 ))
  [ -e "$TMPD/wd_fired" ] && WD_FIRED=1
  flush_logbuf
  if [ -n "$failmsg" ]; then
    SNAP_WHY="$failmsg: $(tr '\n' ' ' < "$TMPD/err" 2>/dev/null | cut -c1-300)"
    remove_snapshots
    return 1
  fi
  command -v udevadm >/dev/null && udevadm settle -t 10 2>/dev/null
  for snap in "${SNAP_CREATED[@]}"; do
    [ -b "/dev/$snap" ] || { SNAP_WHY="snapshot device /dev/$snap did not appear"; remove_snapshots; return 1; }
  done
  log "snapshots created: ${SNAP_CREATED[*]}; filesystems frozen for ${FREEZE_MS} ms"
  return 0
}

# ---- file mode on the snapshots: a private mount namespace shows each snapshot at the original
# mount point, so restic records the original paths. The chroot is a copy of "/" with the
# snapshots bound in; the runner's own work dir (and a local repository) stay live and writable.
build_ns_plan() {
  local NR="$TMPD/nr" SD="$TMPD/snap" plan="$TMPD/plan" s m x i=0 top lv
  mkdir -p "$NR" "$SD"
  printf 'R\t/\t%s\n' "$NR" > "$plan"
  mapfile -t SORTED < <(for s in "${!SNAP_MNT_LV[@]}"; do printf '%d %s\n' "${#s}" "$s"; done | sort -n | cut -d' ' -f2-)
  for s in "${SORTED[@]}"; do
    lv=${SNAP_MNT_LV[$s]}; i=$((i+1))
    printf 'M\t%s\t/dev/%s/rmmb_%s\t%s\n' "${SNAP_LV_FS[$lv]}" "${lv%/*}" "${lv#*/}" "$SD/$i" >> "$plan"
    printf 'B\t%s\t%s\n' "$SD/$i" "$NR$s" >> "$plan"
    for m in "${ALL_MNTS[@]}"; do               # live mounts that sat below this one come back
      under "$m" "$s" || continue
      [ -n "${SNAP_MNT_LV[$m]:-}" ] && continue
      top=1
      for x in "${ALL_MNTS[@]}"; do under "$x" "$s" && under "$m" "$x" && { top=0; break; }; done
      [ $top = 1 ] && printf 'R\t%s\t%s\n' "$m" "$NR$m" >> "$plan"
    done
  done
  printf 'R\t%s\t%s\n' "$BASE" "$NR$BASE" >> "$plan"
  case "$J_D_PROVIDER" in local) printf 'R\t%s\t%s\n' "$RESTIC_REPOSITORY" "$NR$RESTIC_REPOSITORY" >> "$plan" ;; esac
}
NS_INNER='
plan=$1; nr=$2; shift 2
while IFS=$'"'"'\t'"'"' read -r op a b c; do
  case $op in
    M) mkdir -p "$c"
       if [ "$a" = xfs ]; then o=ro,nouuid,norecovery; else o=ro,noload; fi
       mount -t "$a" -o "$o" "$b" "$c" || { echo "namespace setup: mount $b failed" >&2; exit 97; } ;;
    B) mount --bind "$a" "$b" || { echo "namespace setup: bind $a failed" >&2; exit 97; } ;;
    R) mount --rbind "$a" "$b" || { echo "namespace setup: rbind $a failed" >&2; exit 97; } ;;
  esac
done < "$plan"
exec chroot "$nr" "$@"
'

# ---- image mode
image_backup() { # one restic snapshot per snapshotted LV (stdin), then the metadata
  local lv vg n name js sid h1 h2
  for lv in "${SNAP_LVS[@]}"; do
    vg=${lv%/*}; n=${lv#*/}; name="$vg-$n.img"; js="$BASE/work/image-$vg-$n.json"
    log "image backup: /dev/$vg/rmmb_$n -> $name"
    PROG_TARGET="/dev/$vg/$n"
    phase "image pass: $name"
    progress_watch_start "$js" "image pass" "/dev/$vg/$n"
    r backup --json --host "$J_HOST" --tag rmm-backup --tag "run-$J_RUN_ID" ${JOBTAG[@]+"${JOBTAG[@]}"} --tag image ${LIMIT[@]+"${LIMIT[@]}"} \
      --stdin-from-command --stdin-filename "$name" -- dd "if=/dev/$vg/rmmb_$n" bs=4M status=none > "$js" 2>>"$LOG"
    rc=$?; progress_watch_stop
    summary=$(grep '"message_type":"summary"' "$js" | tail -n 1)
    [ $rc -eq 0 ] || { grep '"message_type":"error"' "$js" | head -n 5 >> "$LOG"; IMG_FAIL="image of $lv failed (exit $rc)"; return 1; }
    sid=$(field snapshot_id)
    IMG_SNAPS+=("${sid:0:8}")
    S_ADDED=$(( $(num "${S_ADDED:-0}") + $(num "$(field data_added_packed)") ))
    S_TOTAL=$(( $(num "${S_TOTAL:-0}") + $(num "$(field total_bytes_processed)") ))
    S_FILES_NEW=$(( $(num "${S_FILES_NEW:-0}") + $(num "$(field files_new)") ))
    [ -n "${S_SNAP:-}" ] || S_SNAP=$sid
    if [ "${RMM_BACKUP_TEST_VERIFY_IMAGE:-}" = 1 ]; then   # TEST ONLY
      h1=$(r dump "$sid" "/$name" 2>>"$LOG" | sha256sum | cut -d' ' -f1)
      h2=$(dd "if=/dev/$vg/rmmb_$n" bs=4M status=none | sha256sum | cut -d' ' -f1)
      if [ "$h1" = "$h2" ]; then log "image-verify $name: MATCH sha256=$h1"; else log "image-verify $name: MISMATCH restic=$h1 lv=$h2"; fi
    fi
  done
  return 0
}

meta_backup() {
  local md="$BASE/meta" lv vg pv disk seen=" "
  rm -rf "$md"; mkdir -p "$md"
  for lv in "${SNAP_LVS[@]}"; do
    vg=${lv%/*}; case $seen in *" $vg "*) continue ;; esac; seen+="$vg "
    vgcfgbackup -f "$md/vgcfg-$vg.conf" "$vg" >>"$LOG" 2>&1 || log "metadata: vgcfgbackup $vg failed"
    for pv in $(pvs --noheadings -o pv_name -S "vg_name=$vg" 2>/dev/null); do
      disk=$(lsblk -no PKNAME "$pv" 2>/dev/null | head -n 1); [ -n "$disk" ] && disk=/dev/$disk || disk=$pv
      sfdisk -d "$disk" > "$md/sfdisk-${disk##*/}.txt" 2>>"$LOG" || log "metadata: sfdisk -d $disk: no partition table (whole-disk PV?)"
    done
  done
  blkid > "$md/blkid.txt" 2>/dev/null
  cp -p /etc/fstab "$md/fstab" 2>/dev/null
  { lvs -a -o+devices,lv_uuid; echo; vgs; echo; pvs; } > "$md/lvm.txt" 2>&1
  { findmnt; echo; cat /proc/mounts; } > "$md/mounts.txt" 2>&1
  r backup --json --one-file-system --host "$J_HOST" --tag rmm-backup --tag "run-$J_RUN_ID" ${JOBTAG[@]+"${JOBTAG[@]}"} --tag image-meta "$md" > "$BASE/work/meta.json" 2>>"$LOG" \
    || { log "metadata backup failed"; return 1; }
  log "metadata backed up"
  return 0
}

# ---- orchestration: sets USE_SNAP=1 when snapshots exist. Never freezes unless the space check passed.
consistency_fallback() { # reason — live copy for file mode, refusal for image mode
  ACHIEVED=inconsistent
  hooks_kill
  if [ "$IMAGE_MODE" != off ]; then fail "image backup needs an LVM snapshot, which is not possible: $1"; fi
  log "WARNING: consistent backup not possible ($1) — copying live files, result is INCONSISTENT"
}

# "app" is claimed only for hooks that give application-level consistency: MariaDB (FLUSH TABLES WITH
# READ LOCK held across the snapshot, released OK afterwards) and sqlite (the .backup copy was made).
# PostgreSQL gives crash consistency only, so a PostgreSQL-only job is "crash".
app_claim_ok() {
  local i n=0 name
  for i in "${!H_TYPE[@]}"; do
    case ${H_TYPE[$i]} in
      mariadb|sqlite) name=${H_NAME[$i]}; [ "${HOOK_RES[$name]:-}" = ok ] || return 1; n=$((n+1)) ;;
    esac
  done
  [ "$n" -gt 0 ]
}

prepare_snapshots() {
  USE_SNAP=0
  local want=$CONSISTENCY; [ "$want" = none ] && want=crash   # image mode implies a snapshot
  TMPD=$(mktemp -d /run/rmmb.XXXXXX 2>/dev/null) && [ "$(findmnt -n -o FSTYPE -T "$TMPD")" = tmpfs ] \
    || { TMPD=$(mktemp -d /dev/shm/rmmb.XXXXXX 2>/dev/null) || { SNAP_BACKEND=unsupported; consistency_fallback "no tmpfs scratch space in /run or /dev/shm"; return 0; }; }
  chmod 700 "$TMPD"
  if ! resolve_snapshots; then
    SNAP_BACKEND=unsupported
    consistency_fallback "$SNAP_WHY"; return 0
  fi
  SNAP_BACKEND=lvm
  if [ "$IMAGE_MODE" != off ] && [ -n "$PARTIAL_LIVE" ]; then log "note: image mode covers the LVM volumes only; other mounts below the paths are not imaged:$PARTIAL_LIVE"; fi
  sweep_stale
  if ! space_check; then consistency_fallback "$SNAP_WHY"; return 0; fi
  if [ "$CONSISTENCY" = app ] && [ ${#H_TYPE[@]} -gt 0 ]; then
    if ! pre_hooks; then consistency_fallback "a database hook failed"; return 0; fi
  fi
  if ! freeze_and_snapshot; then consistency_fallback "$SNAP_WHY"; return 0; fi
  [ "$CONSISTENCY" = app ] && [ ${#H_TYPE[@]} -gt 0 ] && post_hooks
  USE_SNAP=1
  if [ "$WD_FIRED" = 1 ]; then ACHIEVED=inconsistent; log "WARNING: the freeze watchdog fired (> ${FREEZE_MAX}s) — treating the snapshot as inconsistent"
  elif [ -n "$PARTIAL_LIVE" ]; then ACHIEVED=inconsistent; log "WARNING: not snapshot-able, copied live:$PARTIAL_LIVE"
  elif [ "$CONSISTENCY" = app ] && [ "$POST_FAIL" = 0 ] && app_claim_ok; then ACHIEVED=app
  else ACHIEVED=crash; fi
  [ "$CONSISTENCY" = app ] && [ "$POST_FAIL" = 1 ] && log "WARNING: a database hook failed after the snapshot; the snapshot is crash-consistent only"
  return 0
}

cleanup() {
  trap '' INT TERM HUP   # a second signal must not interrupt the cleanup
  [ -n "$POLL_PID" ] && kill "$POLL_PID" 2>/dev/null   # stop the cancel poller (the flag file stays until the end)
  consistency_cleanup   # first: thaw anything frozen, so the log/report below cannot hang
  [ "$REPORTED" = 1 ] || report_done error "runner exited unexpectedly (see log)"
  if [ -n "${NFS_MNT:-}" ] && mountpoint -q "$NFS_MNT"; then umount "$NFS_MNT" || umount -l "$NFS_MNT"; fi
  rm -rf "$DOCKER_EXPORT"   # may hold expanded compose config (secrets): never left behind
  [ -n "$RESTORE_PARTIAL" ] && rm -f -- "$RESTORE_PARTIAL"   # a half-written image is never left looking like a good one
  rm -f "$LIST_NODES" "$LIST_SNAPS" "$LIST_BODY" "$BASE/work/restore.json"
  rm -f "$BASE/work/paths" "$BASE/work/excludes" "$BASE/work/backup.json" "$BASE/work/media.json" "$BASE/work/media-excludes" "$BASE"/work/image-*.json "$BASE/work/meta.json" "$LOG" "$CANCEL_FLAG"
  live_cleanup
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# one runner at a time per host: a second job waits (up to 2h) instead of failing
# (list mode takes no lock: it only reads, and must answer while a backup runs)
if [ "$MODE" != list ] && [ "$MODE" != media ]; then exec 9>"$BASE/lock"; fi
if [ "$MODE" != list ] && [ "$MODE" != media ] && command -v flock >/dev/null && ! flock -n 9; then
  http_post_json "$API/backup/agent/report/" \
    '{"phase":"start","message":"waiting for another backup run on this host"}' || true
  if ! flock -w 7200 9; then
    REPORTED=1
    http_post_json "$API/backup/agent/report/" \
      '{"phase":"done","status":"error","message":"another backup run held the host lock for over 2h"}'
    exit 1
  fi
fi

# ---------------------------------------------------------------- cancel (Stop button)
# Every 10 s ask the API whether the operator stopped this run. If so: flag file (holds who), SIGINT to restic (and
# its children), then TERM the runner, whose trap runs the normal cleanup (thaw, hooks, LVM snapshots).
MAIN_PID=$$
descendants() { local c; for c in $(pgrep -P "$1" 2>/dev/null); do echo "$c"; descendants "$c"; done; }
stop_restic() { # [signal]: SIGINT first (restic unlocks the repository and drops the unfinished snapshot), TERM later
  local sig=${1:-INT} p comm
  for p in $(descendants "$MAIN_PID"); do
    comm=$(cat "/proc/$p/comm" 2>/dev/null) || continue
    case $comm in restic*) kill -"$sig" "$p" 2>/dev/null ;; esac
  done
}
start_cancel_poller() {
  (
    trap 'exit 0' TERM
    termed=0
    while :; do
      if [ "$termed" = 0 ]; then sleep 10 & else sleep 2 & fi
      wait $!
      if [ "$termed" -gt 0 ]; then   # asked politely already: after ~20 s without an exit, TERM
        termed=$((termed + 1)); [ "$termed" -gt 10 ] && stop_restic TERM
        continue
      fi
      ans=$(http_get "$API/backup/agent/cancel/" 2>/dev/null)
      if printf '%s' "$ans" | grep -q '"cancel": *true'; then
        by=$(printf '%s' "$ans" | sed -n 's/.*"by": *"\([^"]*\)".*/\1/p' | tr -cd 'A-Za-z0-9._@ -')
        printf '%s\n' "${by:-an operator}" > "$CANCEL_FLAG"
        printf '%s %s\n' "$(date -u +%FT%TZ)" "cancel requested by ${by:-an operator}: stopping restic" >> "$LOG"
        stop_restic INT
        kill -TERM "$MAIN_PID" 2>/dev/null
        termed=1
      fi
    done
  ) 9>&- >/dev/null 2>&1 &
  POLL_PID=$!
}

# ---------------------------------------------------------------- removable / network media
# >>> media-enum
# ONE enumeration for the scan (the web form's "Scan now") and for the backup run. It reads /proc/mounts and prints one
# record per volume, fields separated by \001: kind path device fs size free label
#   network   any cifs / nfs / nfs4 / smbfs mount
#   removable a real block device mounted below /media, /mnt or /run/media/**
# Never listed: /proc /sys /dev, /run (but /run/media/** is where desktops mount USB drives), loop and snap mounts, pseudo
# filesystems. Test hooks (never set in production): RMM_BACKUP_TEST_MOUNTS / _LABELS / _NOBLOCKCHECK.
MEDIA_SEP=$'\001'
media_isblock() { [ "${RMM_BACKUP_TEST_NOBLOCKCHECK:-}" = 1 ] || [ -b "$1" ]; }
media_label() { # device -> its label from /dev/disk/by-label, "" when there is none
  local d="${RMM_BACKUP_TEST_LABELS:-/dev/disk/by-label}" l real want
  [ -d "$d" ] || return 0
  want=$(readlink -f "$1" 2>/dev/null) || return 0
  for l in "$d"/*; do
    [ -e "$l" ] || continue
    real=$(readlink -f "$l" 2>/dev/null)
    if [ "$real" = "$want" ]; then printf '%b' "${l##*/}"; return 0; fi
  done
  return 0
}
media_enum() {
  local mounts="${RMM_BACKUP_TEST_MOUNTS:-/proc/mounts}" dev mp fs rest kind st bs blocks avail size free label seen=$'\n'
  [ -r "$mounts" ] || return 0
  while read -r dev mp fs rest; do
    mp=$(printf '%b' "$mp"); dev=$(printf '%b' "$dev")   # /proc/mounts writes a space as \040
    case $mp in /*) ;; *) continue ;; esac
    case $mp in /proc|/proc/*|/sys|/sys/*|/dev|/dev/*) continue ;; esac
    case $mp in /run/media|/run/media/*) ;; /run|/run/*) continue ;; esac
    case $mp in /snap|/snap/*|/var/snap|/var/snap/*|/var/lib/snapd|/var/lib/snapd/*) continue ;; esac
    case $dev in /dev/loop*|loop*) continue ;; esac
    case $fs in squashfs|proc|sysfs|devtmpfs|devpts|tmpfs|ramfs|cgroup|cgroup2|overlay|autofs|binfmt_misc|securityfs|debugfs|tracefs|configfs|mqueue|hugetlbfs|pstore|bpf|fusectl|efivarfs|rpc_pipefs|nsfs|selinuxfs|fuse.gvfsd-fuse|fuse.portal) continue ;; esac
    kind=""
    case $fs in
      cifs|nfs|nfs4|smbfs) kind=network ;;
      *) case $mp in /media/*|/mnt/*|/run/media/*) case $dev in /*) media_isblock "$dev" && kind=removable ;; esac ;; esac ;;
    esac
    [ -n "$kind" ] || continue
    case "$seen" in *$'\n'"$mp"$'\n'*) continue ;; esac
    seen+="$mp"$'\n'
    size=0; free=0; bs=0; blocks=0; avail=0
    st=$(timeout 10 stat -f -c '%S %b %a' "$mp" 2>/dev/null) && read -r bs blocks avail <<< "$st"
    size=$(( $(num "$bs") * $(num "$blocks") )); free=$(( $(num "$bs") * $(num "$avail") ))
    label=""; [ "$kind" = removable ] && label=$(media_label "$dev")
    printf '%s\001%s\001%s\001%s\001%s\001%s\001%s\n' "$kind" "$mp" "$dev" "$fs" "$size" "$free" "$label"
  done < "$mounts"
}
media_json() { # the enumeration as the JSON list the API stores: [{"kind","path","device","fs","size","free","label"}]
  local out="[" first=1 k p d f z fr l
  while IFS=$MEDIA_SEP read -r k p d f z fr l; do
    [ -n "$k" ] || continue
    [ "$first" = 1 ] || out+=","; first=0
    out+="{\"kind\":$(json_str "$k"),\"path\":$(json_str "$p"),\"device\":$(json_str "$d"),\"fs\":$(json_str "$f"),\"size\":$(num "$z"),\"free\":$(num "$fr"),\"label\":$(json_str "$l")}"
  done < <(media_enum)
  printf '%s]' "$out"
}
media_hum() { awk -v b="$(num "$1")" 'BEGIN{split("B KiB MiB GiB TiB",u," ");i=1;while(b>=1024&&i<5){b/=1024;i++};f=(i==1)?"%d %s":"%.1f %s";printf f,b,u[i]}'; }
media_sel_rows() { # JSON list -> "kind<SEP>path<SEP>label" lines
  if command -v jq >/dev/null 2>&1; then
    printf '%s' "$1" | jq -r '.[]? | select(type=="object") | [(.kind // "removable"), (.path // ""), (.label // "")] | join("\u0001")'
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import json,sys
for e in json.loads(sys.argv[1] or "[]"):
    if isinstance(e, dict):
        print("\x01".join([str(e.get("kind") or "removable"), str(e.get("path") or ""), str(e.get("label") or "")]))' "$1"
  else
    return 3
  fi
}
# media_select <all|selected> [selection-json]: fills MEDIA_INCL (enumeration records of the live volumes to read, always
# removable/network) and MEDIA_FIXED (explicitly selected fixed paths, which stay in the ordinary pass). A selected medium
# that is not mounted is skipped with ONE log line; it is never an error. Returns 1 only when the selection cannot be read.
media_select() {
  local mode="$1" sel="${2:-[]}" rows line k p d f z fr l e ek ep el hit used=0 n=0 keep=()
  MEDIA_INCL=(); MEDIA_FIXED=()
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    IFS=$MEDIA_SEP read -r k p d f z fr l <<< "$line"
    case "$p" in "$BASE"|"$BASE"/*) continue ;; esac   # this runner's own folders (the NFS destination mounts below them)
    if [ -n "${RESTIC_REPOSITORY:-}" ] && [ "${RESTIC_REPOSITORY%/}" = "${p%/}" ]; then
      log "media: $p not read: it is the backup repository"; continue
    fi
    keep+=("$line")
  done < <(media_enum)
  if [ "$mode" = all ]; then
    MEDIA_INCL=(${keep[@]+"${keep[@]}"})
  else
    rows=$(media_sel_rows "$sel") || return 1
    while IFS=$MEDIA_SEP read -r ek ep el; do
      [ -n "$ep" ] || continue
      if [ "$ek" = fixed ]; then MEDIA_FIXED+=("$ep"); continue; fi
      hit=""
      for line in ${keep[@]+"${keep[@]}"}; do   # mount path first, then device
        IFS=$MEDIA_SEP read -r k p d f z fr l <<< "$line"
        [ "${p%/}" = "${ep%/}" ] && { hit=$line; break; }
      done
      if [ -z "$hit" ]; then
        for line in ${keep[@]+"${keep[@]}"}; do
          IFS=$MEDIA_SEP read -r k p d f z fr l <<< "$line"
          [ "$d" = "$ep" ] && { hit=$line; break; }
        done
      fi
      if [ -z "$hit" ]; then
        log "media: $ep${el:+ [$el]} is not connected right now: skipped"
        type skip_add >/dev/null 2>&1 && skip_add "$ep" "removable or network medium not connected"
        continue
      fi
      case $'\n'"${MEDIA_INCL[*]-}" in *"$hit"*) continue ;; esac   # picked twice
      MEDIA_INCL+=("$hit")
    done <<< "$rows"
  fi
  for line in ${MEDIA_INCL[@]+"${MEDIA_INCL[@]}"}; do
    IFS=$MEDIA_SEP read -r k p d f z fr l <<< "$line"
    z=$(num "$z"); fr=$(num "$fr"); e=$(( z > fr ? z - fr : 0 )); used=$(( used + e )); n=$((n + 1))
    log "media: $k $p${l:+ [$l]} ($f, size $(media_hum "$z"), used $(media_hum "$e"))"
  done
  log "media to read: $(media_hum "$used") in $n volume(s)"
  return 0
}
# media_excludes <root>...: the exclude list of the media pass. System paths always; the runner's folders and the repository
# (which may sit on a medium); the job's own excludes EXCEPT those that are, or sit above, a selected medium root (an
# exclude of /mnt or /run or * must not swallow the medium the operator chose). Everything below a root stays excludable.
media_excludes() {
  local e r drop
  printf '%s\n' /proc /sys /dev "$BASE/work" "$BASE/bin" "$BASE/cache" "$BASE/mnt"
  case "${RESTIC_REPOSITORY:-}" in /*) printf '%s\n' "${RESTIC_REPOSITORY%/}" ;; esac
  while IFS= read -r e; do
    [ -n "$e" ] || continue
    drop=0
    for r in "$@"; do
      r=${r%/}
      case "$r" in "${e%/}"|"${e%/}"/*) drop=1 ;; esac
      # shellcheck disable=SC2053
      [[ $r == $e ]] && drop=1
    done
    [ "$drop" = 1 ] || printf '%s\n' "$e"
  done <<< "${J_EXCLUDES:-}"
}
# media_result <restic-exit> <detail>: fold the media pass into STATUS / MSG. Never silently ok, never an error.
media_result() {
  case "$1" in
    0) return 0 ;;
    3) [ "$STATUS" = ok ] && STATUS=warn; MSG="$MSG; media backup: some files could not be read"; warn_add "media backup: some files could not be read (restic exit 3)" ;;
    *) [ "$STATUS" = ok ] && STATUS=warn; MSG="$MSG; media backup failed: ${2:-restic exit $1}"; warn_add "media backup failed: ${2:-restic exit $1}" ;;
  esac
  return 0
}
# <<< media-enum

# ---------------------------------------------------------------- job document
DOC=$(http_get "$API/backup/agent/job/?as=env" 2>>"$LOG") || fail "could not fetch the job from $API (expired token or API error — see log)"
while IFS= read -r line; do
  k=${line%%=*}; v=${line#*=}
  [[ $k =~ ^[A-Z0-9_]+$ ]] || continue
  printf -v "J_$k" '%s' "$(printf '%s' "$v" | base64 -d)"
done <<< "$DOC"
unset DOC
[ "${J_MODE:-backup}" = "$MODE" ] || fail "the job document is for mode '${J_MODE:-backup}' but this runner was started in mode '$MODE'"
http_post_json "$API/backup/agent/report/" '{"phase":"start","message":"running"}' || true
log "job '$J_JOB' run $J_RUN_ID on $J_HOST -> $J_D_PROVIDER (mode $MODE)"
start_cancel_poller
[ "$MODE" = list ] || [ "$MODE" = media ] || start_live_flusher   # a browse listing or a media scan has no log to stream
if [ "$MODE" = media ]; then   # the scan: same enumeration as a backup run uses, no repository, no lock
  log "scanning for connected removable and network volumes"
  report_done ok "scan finished: $(media_enum | grep -c .) volume(s)"
  exit 0
fi

# ---------------------------------------------------------------- docker detection
# detected = docker CLI present AND (/var/lib/docker exists OR `docker compose ls` works).
# Only directory names and counts are collected and reported; never env values or file contents.
detect_docker() {
  command -v docker >/dev/null 2>&1 || return 0
  if [ -d /var/lib/docker ] || timeout 20 docker compose ls >/dev/null 2>&1; then DOCKER_DETECTED=true; else return 0; fi
  local n; n=$(timeout 20 docker ps -a --format '{{.Names}}' 2>/dev/null | sed '/^$/d' | wc -l)
  DOCKER_CONTAINERS=$(num "$(printf '%s' "$n" | tr -d ' ')")
  if command -v jq >/dev/null 2>&1; then
    local line cfgs first dir seen=$'\n'
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      cfgs=${line#*$'\t'}; first=${cfgs%%,*}; first=${first# }
      case $first in /*) ;; *) continue ;; esac
      dir=$(dirname "$first")
      case "$seen" in *$'\n'"$dir"$'\n'*) continue ;; esac
      seen+="$dir"$'\n'
      [ ${#DOCKER_PROJECTS[@]} -lt 50 ] || break
      DOCKER_PROJECTS+=("$dir"); DOCKER_FILES+=("$cfgs")
    done < <(timeout 20 docker compose ls -a --format json 2>/dev/null | jq -r '.[]? | [(.Name // ""), (.ConfigFiles // "")] | join("\t")' 2>/dev/null)
  fi
  log "docker detected: ${#DOCKER_PROJECTS[@]} compose project(s), $DOCKER_CONTAINERS container(s)"
}
[ "$MODE" = backup ] && { detect_docker || true; }

# ---------------------------------------------------------------- consistency settings
cfg() { local e="RMM_BACKUP_$1" j="J_RMM_BACKUP_$1" o="J_$1"; printf '%s' "${!e:-${!j:-${!o:-$2}}}"; }
CONSISTENCY=$(cfg CONSISTENCY none | tr A-Z a-z)
BACKUPTYPE=$(cfg BACKUPTYPE '' | tr A-Z a-z)
ALL_DRIVES=$(cfg ALL_DRIVES 0)
if [ -z "$BACKUPTYPE" ]; then   # only a local RMM_BACKUP_IMAGE_MODE (break-glass) or a document without BACKUPTYPE gets here
  case "$(printf '%s' "${RMM_BACKUP_IMAGE_MODE:-off}" | tr A-Z a-z)" in
    off) BACKUPTYPE=files ;; image) BACKUPTYPE=image ;; both) BACKUPTYPE=both ;;
    *) fail "RMM_BACKUP_IMAGE_MODE must be off, image or both (got '$RMM_BACKUP_IMAGE_MODE')" ;;
  esac
elif [ -n "${RMM_BACKUP_IMAGE_MODE:-}" ] && [ -z "${RMM_BACKUP_BACKUPTYPE:-}" ]; then
  case "$(printf '%s' "$RMM_BACKUP_IMAGE_MODE" | tr A-Z a-z)" in
    off) BACKUPTYPE=files ;; image) BACKUPTYPE=image ;; both) BACKUPTYPE=both ;;
    *) fail "RMM_BACKUP_IMAGE_MODE must be off, image or both (got '$RMM_BACKUP_IMAGE_MODE')" ;;
  esac
fi
case $BACKUPTYPE in
  files) IMAGE_MODE=off ;; image) IMAGE_MODE=image ;; both) IMAGE_MODE=both ;;
  systemstate) log "note: backup type 'System state' is Windows-only; this Linux host runs a normal Files backup instead"; BACKUPTYPE=files; IMAGE_MODE=off ;;
  *) fail "backup type must be files, image or both (got '$BACKUPTYPE')" ;;
esac
case $ALL_DRIVES in 1|true|yes|on) ALL_DRIVES=1 ;; *) ALL_DRIVES=0 ;; esac
INCLUDE_SYSTEMSTATE=$(cfg INCLUDE_SYSTEMSTATE 0 | tr A-Z a-z)
case $INCLUDE_SYSTEMSTATE in 1|true|yes|on)
  [ "$MODE" = backup ] && log "system state is Windows-only; skipped on this host" ;;   # never an error, never fails the run
esac
DB_HOOKS=$(cfg DB_HOOKS '')
FREEZE_MAX=$(cfg FREEZE_MAX 10)
COW_PERCENT=$(cfg COW_PERCENT 15)
case $CONSISTENCY in none|crash|app) ;; *) fail "RMM_BACKUP_CONSISTENCY must be none, crash or app (got '$CONSISTENCY')" ;; esac
case $FREEZE_MAX in ''|*[!0-9]*|0) fail "RMM_BACKUP_FREEZE_MAX must be a whole number of seconds (got '$FREEZE_MAX')" ;; esac
case $COW_PERCENT in ''|*[!0-9]*|0) fail "RMM_BACKUP_COW_PERCENT must be a whole number 1-100 (got '$COW_PERCENT')" ;; esac
[ "$COW_PERCENT" -le 100 ] || COW_PERCENT=100
if [ "$CONSISTENCY" = app ] && [ -n "$(printf '%s' "$DB_HOOKS" | tr -d ' \t\r\n')" ] && [ "$(printf '%s' "$DB_HOOKS" | tr -d ' \t\r\n')" != '[]' ]; then
  command -v jq >/dev/null || fail "RMM_BACKUP_DB_HOOKS is set but jq is not installed on this host — install jq (apt/dnf/pacman install jq) and run the job again"
  printf '%s' "$DB_HOOKS" | jq -e 'type=="array"' >/dev/null 2>&1 || fail "RMM_BACKUP_DB_HOOKS is not a JSON list"
  while IFS=$'\001' read -r t d p; do
    case $t in
      postgres|mariadb|sqlite) H_TYPE+=("$t"); H_DB+=("$d"); H_PATH+=("$p"); H_NAME+=("$t:${d:-$p}") ;;
      sqlserver) log "hook sqlserver:${d:-$p}: SQL Server hooks belong to the Windows runner — skipped" ;;
      *) fail "unknown database hook type '$t' in RMM_BACKUP_DB_HOOKS" ;;
    esac
  done < <(printf '%s' "$DB_HOOKS" | jq -r '.[] | [(.type // ""), (.database // ""), (.path // "")] | join("\u0001")')
elif [ -n "$DB_HOOKS" ] && [ "$CONSISTENCY" != app ]; then
  log "database hooks are only used with consistency=app; ignoring them"
fi

# ---------------------------------------------------------------- engines (pinned + verified)
case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  aarch64|arm64) ARCH=arm64 ;;
  *) fail "unsupported CPU architecture $(uname -m)" ;;
esac

verify() { # file sha
  local got; got=$(sha256sum "$1" | cut -d' ' -f1)
  [ "$got" = "$2" ] || { log "checksum mismatch for $1: $got"; return 1; }
}

RESTIC="$BIN/restic-$J_RESTIC_VERSION"
if [ ! -x "$RESTIC" ]; then
  log "installing restic $J_RESTIC_VERSION"
  sha_var="J_SHA_RESTIC_LINUX_$(echo "$ARCH" | tr a-z A-Z)"
  tmp="$BASE/work/restic.bz2"
  http_download "https://github.com/restic/restic/releases/download/v$J_RESTIC_VERSION/restic_${J_RESTIC_VERSION}_linux_$ARCH.bz2" "$tmp" \
    || fail "restic download failed"
  verify "$tmp" "${!sha_var}" || fail "restic download failed its checksum"
  if command -v bzip2 >/dev/null; then bzip2 -dc "$tmp" > "$RESTIC.new"
  elif command -v python3 >/dev/null; then python3 -c 'import bz2,sys; sys.stdout.buffer.write(bz2.open(sys.argv[1]).read())' "$tmp" > "$RESTIC.new"
  else fail "need bzip2 or python3 to unpack restic"; fi
  chmod 755 "$RESTIC.new" && mv "$RESTIC.new" "$RESTIC" && rm -f "$tmp"
fi

RCLONE="$BIN/rclone-$J_RCLONE_VERSION"
need_rclone() {
  [ -x "$RCLONE" ] && return 0
  log "installing rclone $J_RCLONE_VERSION"
  local sha_var="J_SHA_RCLONE_LINUX_$(echo "$ARCH" | tr a-z A-Z)" tmp="$BASE/work/rclone.zip"
  http_download "https://downloads.rclone.org/v$J_RCLONE_VERSION/rclone-v$J_RCLONE_VERSION-linux-$ARCH.zip" "$tmp" \
    || fail "rclone download failed"
  verify "$tmp" "${!sha_var}" || fail "rclone download failed its checksum"
  local member="rclone-v$J_RCLONE_VERSION-linux-$ARCH/rclone"
  if command -v unzip >/dev/null; then unzip -p "$tmp" "$member" > "$RCLONE.new"
  elif command -v python3 >/dev/null; then python3 -c 'import zipfile,sys; sys.stdout.buffer.write(zipfile.ZipFile(sys.argv[1]).read(sys.argv[2]))' "$tmp" "$member" > "$RCLONE.new"
  else fail "need unzip or python3 to unpack rclone"; fi
  chmod 755 "$RCLONE.new" && mv "$RCLONE.new" "$RCLONE" && rm -f "$tmp"
}

# ---------------------------------------------------------------- repository
join_path() { local out="" p; for p in "$@"; do p=${p#/}; p=${p%/}; [ -n "$p" ] && out="${out:+$out/}$p"; done; printf '%s' "$out"; }

export RESTIC_PASSWORD="$J_REPO_PASSWORD"
export RESTIC_CACHE_DIR="$BASE/cache"
RESTIC_OPTS=()

rclone_remote() { # type
  need_rclone
  : > "$BASE/work/rclone.conf"   # empty: everything comes from RCLONE_CONFIG_RMMB_* (silences "not found")
  export RCLONE_CONFIG="$BASE/work/rclone.conf"
  export RCLONE_CONFIG_RMMB_TYPE="$1"
  export RCLONE_CONFIG_RMMB_HOST="$J_D_HOST"
  [ "${J_D_PORT:-0}" != 0 ] && export RCLONE_CONFIG_RMMB_PORT="$J_D_PORT"
  local user="$J_D_USERNAME"
  if [ "$1" = smb ] && [[ $user == *\\* ]]; then
    export RCLONE_CONFIG_RMMB_DOMAIN="${user%%\\*}"; user="${user#*\\}"
  fi
  [ -n "$user" ] && export RCLONE_CONFIG_RMMB_USER="$user"
  if [ -n "$J_D_SECRET" ]; then
    RCLONE_CONFIG_RMMB_PASS=$(printf '%s' "$J_D_SECRET" | "$RCLONE" obscure -) || fail "rclone obscure failed"
    export RCLONE_CONFIG_RMMB_PASS
  fi
  if [ "$1" = ftp ] && [ "$J_D_TLS" = 1 ]; then export RCLONE_CONFIG_RMMB_EXPLICIT_TLS=true; fi
  RESTIC_OPTS+=(-o "rclone.program=$RCLONE")
}

case "$J_D_PROVIDER" in
  s3)
    ep="$J_D_ENDPOINT"
    [ -n "$ep" ] || ep="https://s3.${J_D_REGION:-us-east-1}.amazonaws.com"
    export AWS_ACCESS_KEY_ID="$J_D_USERNAME" AWS_SECRET_ACCESS_KEY="$J_D_SECRET"
    export AWS_DEFAULT_REGION="${J_D_REGION:-us-east-1}"
    export RESTIC_REPOSITORY="s3:${ep%/}/$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")"
    ;;
  smb)  rclone_remote smb;  export RESTIC_REPOSITORY="rclone:rmmb:$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")" ;;
  ftp)  rclone_remote ftp;  export RESTIC_REPOSITORY="rclone:rmmb:$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")" ;;
  sftp) rclone_remote sftp; export RESTIC_REPOSITORY="rclone:rmmb:$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")" ;;
  nfs)
    command -v mount.nfs >/dev/null || fail "NFS location, but mount.nfs is not installed (nfs-common / nfs-utils)"
    NFS_MNT="$BASE/mnt/$J_RUN_ID"; mkdir -p "$NFS_MNT"
    mount -t nfs -o soft,timeo=600,retrans=3 "$J_D_HOST:/${J_D_SHARE#/}" "$NFS_MNT" 2>>"$LOG" || fail "NFS mount of $J_D_HOST:$J_D_SHARE failed"
    export RESTIC_REPOSITORY="$NFS_MNT/$(join_path "$J_D_PATH" "$J_REPO_PATH")"
    [ "$MODE" = backup ] && mkdir -p "$RESTIC_REPOSITORY"
    ;;
  local)
    export RESTIC_REPOSITORY="/$(join_path "$J_D_PATH" "$J_REPO_PATH")"
    [ "$MODE" = backup ] && mkdir -p "$RESTIC_REPOSITORY"
    ;;
  *) fail "unknown destination type '$J_D_PROVIDER'" ;;
esac
unset J_D_SECRET J_REPO_PASSWORD
log "repository: ${RESTIC_REPOSITORY%%@*}"

r() { "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} "$@"; }

phase "opening the repository"
if ! r cat config >/dev/null 2>>"$LOG"; then
  # list and restore only ever read: a missing repository is an error, never a reason to create one
  [ "$MODE" = backup ] || fail "no repository found for this host on this location (nothing was created)"
  log "no repository yet — initialising"
  phase "repo init"
  if ! r init >>"$LOG" 2>&1; then
    # behind restic, rclone only says "exit status 1"; ask rclone directly for the real cause
    # (e.g. 'failed to make FTP connection ... 530'). Lines naming pass/obscure never leave the host.
    why=""
    if [ -n "${RCLONE_CONFIG_RMMB_TYPE:-}" ]; then
      why=$("$RCLONE" lsd rmmb: --retries 1 --low-level-retries 1 --contimeout 20s --timeout 30s 2>&1 \
        | grep -E 'ERROR|CRITICAL|Failed|failed' | grep -viE 'pass(word)? *[=:]|obscure' | tail -n 1)
      [ -n "$why" ] && log "rclone probe: $why"
    fi
    [ -n "$why" ] || why=$(grep -E 'Fatal|error' "$LOG" | tail -n 1)
    why=$(printf '%s' "$why" | sed -E 's/^.*(CRITICAL|ERROR) *: *//; s/(Fatal: )+/Fatal: /' | cut -c1-300)
    hint=""
    [ "$J_D_PROVIDER" = ftp ] && [ "$J_D_TLS" = 1 ] && [[ $why == *530* ]] && hint=" (FTPS is on: the server may not support explicit TLS)"
    fail "could not open or create the repository$hint: ${why:-see log}"
  fi
fi
[ "$MODE" = backup ] && { r unlock >>"$LOG" 2>&1 || true; }   # removes only stale locks

# ---------------------------------------------------------------- list (browse) and restore
jfield() { printf '%s' "$1" | sed -n "s/.*\"$2\":\"\{0,1\}\([^,\"}]*\).*/\1/p"; }
is_hex64() { [[ $1 =~ ^[0-9a-f]{64}$ ]]; }
bad_path() { [[ $1 != /* || $1 =~ [[:cntrl:]] || $1 == *'/../'* || $1 == */.. ]]; }

run_list() {
  local rc
  case "${J_OP:-}" in
    snapshots)
      log "listing snapshots (read-only)"
      r snapshots --no-lock --json > "$LIST_SNAPS" 2>>"$LOG"; rc=$?
      [ $rc -eq 0 ] || fail "restic snapshots failed (exit $rc) — see log"
      [ "$(stat -c %s "$LIST_SNAPS")" -le 8000000 ] || fail "too many snapshots to list in one answer"
      # snapshots without a "summary" (old restic): size from `restic stats --mode restore-size`, newest 20 only,
      # once; a failure just leaves that size unknown. One record per line: the top-level "time" starts a record.
      LIST_SIZES=""
      local sid sz n=0
      while IFS= read -r sid; do
        sz=$(r stats --no-lock "$sid" --mode restore-size --json 2>>"$LOG" | sed -n 's/.*"total_size":\([0-9]*\).*/\1/p' | head -n 1)
        [ -n "$sz" ] && LIST_SIZES="${LIST_SIZES:+$LIST_SIZES,}\"$sid\":$sz"
        n=$((n + 1)); [ $n -ge 20 ] && break
      done < <(sed 's/{"time":/\n{"time":/g' "$LIST_SNAPS" | grep -v '"summary":' | grep '"id":"[0-9a-f]\{64\}"' \
                 | sed -n 's/^{"time":"\([^"]*\)".*"id":"\([0-9a-f]\{64\}\)".*/\1 \2/p' | sort -r | head -n 20 | cut -d' ' -f2)
      ;;
    ls)
      is_hex64 "${J_SNAPSHOT_ID:-}" || fail "snapshot id must be 64 hex characters"
      local dir="${J_PATH:-/}"; [ -n "$dir" ] || dir=/
      bad_path "$dir" && fail "bad path"
      log "listing ${dir} of snapshot ${J_SNAPSHOT_ID:0:8} (one level, read-only)"
      # restic lists the folder itself first, then its children: keep one line more than the cap for it
      r ls --no-lock --json "$J_SNAPSHOT_ID" "$dir" 2>>"$LOG" | grep '"struct_type":"node"' | head -n $((LIST_MAX + 2)) > "$LIST_NODES"
      rc=${PIPESTATUS[0]}
      # 141 = restic stopped by SIGPIPE once we had enough lines: that is the cap, not a failure
      [ $rc -eq 0 ] || [ $rc -eq 141 ] || fail "restic ls failed (exit $rc) — see log"
      if [ "$(wc -l < "$LIST_NODES")" -gt $((LIST_MAX + 1)) ]; then
        head -n $((LIST_MAX + 1)) "$LIST_NODES" > "$LIST_NODES.cut" && mv "$LIST_NODES.cut" "$LIST_NODES"
        LIST_TRUNC=true
        log "listing cut at $LIST_MAX entries"
      fi
      ;;
    *) fail "unknown list operation '${J_OP:-}'" ;;
  esac
  report_done ok "listed"
}

# Whole-server restore (J_FULL=1): every path of the snapshot, MINUS this machine's own identity and runtime files.
# These are excluded ALWAYS, whatever the job document says (the document's list is merged in, never trusted alone):
# restoring another server's /etc/tacticalagent would make this machine act as that server in the RMM.
AGENT_NEVER_RESTORE=(
  /etc/tacticalagent /etc/mesh '/etc/mesh*' /opt/tacticalmesh /opt/tacticalagent /usr/local/mesh_services
  /usr/local/bin/tacticalagent /etc/systemd/system/tacticalagent.service '/etc/systemd/system/meshagent*'
  '/etc/systemd/system/*.wants/tacticalagent.service' '/etc/systemd/system/*.wants/meshagent*'
  /var/lib/rmm-backup /var/lib/rmm-validate /var/lib/rmmv-scratch /var/tmp/rmm-restore
)

restore_full_checks() { # sets FULL_EXCLUDES (array); fails unless the snapshot is a FILE snapshot with room on the target
  local tags total avail need x
  tags=$(r snapshots --json "$J_SNAPSHOT_ID" 2>>"$LOG") || fail "cannot read snapshot ${J_SNAPSHOT_ID:0:8}"
  case "$tags" in *'"image"'*|*'"image-meta"'*) fail "snapshot ${J_SNAPSHOT_ID:0:8} is a disk image snapshot, not a file snapshot; a whole-server file restore needs the file snapshot of the run" ;; esac
  FULL_EXCLUDES=("${AGENT_NEVER_RESTORE[@]}")
  while IFS= read -r x; do [ -n "$x" ] && FULL_EXCLUDES+=("$x"); done <<< "${J_EXCLUDES:-}"
  total=$(r stats "$J_SNAPSHOT_ID" --mode restore-size --json 2>>"$LOG" | sed -n 's/.*"total_size":\([0-9]*\).*/\1/p' | head -n 1)
  [ -n "$total" ] && [ "$total" -gt 0 ] 2>/dev/null || fail "cannot determine the size of the snapshot; nothing was restored"
  FULL_TOTAL=$total
}

restore_full_space() { # dir bytes overwrite — free space on the target filesystem before anything is written
  local d=$1 total=$2 ow=$3 avail need
  while [ ! -d "$d" ]; do d=$(dirname -- "$d"); done
  avail=$(df -B1 --output=avail -- "$d" 2>/dev/null | tail -n 1 | tr -d ' ')
  [ -n "$avail" ] || fail "cannot read the free space of $d"
  if [ "$ow" = 1 ]; then need=$(( total / 20 + 1073741824 )); else need=$(( total + total / 20 + 268435456 )); fi
  [ "$avail" -ge "$need" ] || fail "not enough free space on $d: $avail bytes free, $need needed ($total bytes in the snapshot); nothing was restored"
  log "free space on $d: $avail bytes, needed $need"
}

restore_files() {
  local target args p out rc summary x
  is_hex64 "${J_SNAPSHOT_ID:-}" || fail "snapshot id must be 64 hex characters"
  args=(restore "$J_SNAPSHOT_ID" --no-lock --json --verify)
  if [ "${J_FULL:-0}" = 1 ]; then
    restore_full_checks
    for x in "${FULL_EXCLUDES[@]}"; do args+=(--exclude "$x"); done
    log "whole-server restore: all paths of the snapshot; excluded: ${AGENT_NEVER_RESTORE[*]}"
  else
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    bad_path "$p" && fail "refusing a path that is not absolute or has control characters or '..'"
    [ "$p" = / ] && fail "refusing to restore '/' as a whole"
    args+=(--include "$p")
  done <<< "$J_PATHS"
  fi
  [ "${#args[@]}" -gt 6 ] || fail "no paths to restore"
  if [ "${J_OVERWRITE:-0}" = 1 ]; then
    target=/
    log "restoring over the ORIGINAL locations (overwrite confirmed by the operator); nothing is deleted"
  else
    target="$J_TARGET_PATH"
    bad_path "$target" && fail "target must be an absolute path"
    case "$target" in /|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*) fail "target $target is not allowed" ;; esac
    if [ -e "$target" ] || [ -L "$target" ]; then
      if [ -L "$target" ] || [ ! -d "$target" ] || [ -n "$(ls -A -- "$target" 2>/dev/null)" ]; then
        fail "target $target exists and is not an empty folder — nothing was restored"
      fi
    fi
    mkdir -p -- "$target" || fail "cannot create $target"
    args+=(--overwrite never)
    log "restoring into $target (new folder)"
  fi
  if [ "${J_FULL:-0}" = 1 ]; then restore_full_space "$target" "$FULL_TOTAL" "${J_OVERWRITE:-0}"; fi
  out="$BASE/work/restore.json"
  r "${args[@]}" --target "$target" > "$out" 2>>"$LOG"; rc=$?
  summary=$(grep '"message_type":"summary"' "$out" | tail -n 1)
  grep '"message_type":"error"' "$out" | head -n 20 >> "$LOG"
  RES_FILES=$(num "$(jfield "$summary" files_restored)"); RES_BYTES=$(num "$(jfield "$summary" bytes_restored)")
  [ $rc -eq 0 ] || fail "restic restore failed (exit $rc) — see log; files already written stay in $target"
  if [ "$RES_FILES" -eq 0 ]; then report_done warn "restore finished but no files were restored (nothing matched in the snapshot?)"; return 0; fi
  report_done ok "restored $RES_FILES file(s), $RES_BYTES bytes into $target, verified"
}

restore_image() {
  local p target pd rpd rt sha want rc
  is_hex64 "${J_SNAPSHOT_ID:-}" || fail "snapshot id must be 64 hex characters"
  p=$(printf '%s\n' "$J_PATHS" | sed -n '1p')
  bad_path "$p" && fail "bad image path"
  target="$J_TARGET_PATH"
  bad_path "$target" && fail "image target must be an absolute file path"
  pd=$(dirname -- "$target")
  case "$pd" in /dev|/dev/*|/proc|/proc/*|/sys|/sys/*) fail "image target must not be under /dev, /proc or /sys" ;; esac
  mkdir -p -- "$pd" || fail "cannot create $pd"
  rpd=$(readlink -f -- "$pd") || fail "cannot resolve $pd"
  rt="$rpd/$(basename -- "$target")"
  case "$rt" in /dev|/dev/*|/proc|/proc/*|/sys|/sys/*) fail "image target must not be under /dev, /proc or /sys" ;; esac
  if [ -e "$target" ] || [ -L "$target" ] || [ -b "$target" ] || [ -c "$target" ]; then
    fail "image target $target already exists — choose a new file name; nothing was written"
  fi
  log "restoring image ${p} of snapshot ${J_SNAPSHOT_ID:0:8} to the file $rt"
  RESTORE_PARTIAL="$rt"
  ( set -o noclobber; r dump --no-lock "$J_SNAPSHOT_ID" "$p" > "$rt" 2>>"$LOG" ); rc=$?
  if [ $rc -ne 0 ]; then rm -f -- "$rt"; RESTORE_PARTIAL=""; fail "restic dump failed (exit $rc) — the partial file was removed"; fi
  RES_BYTES=$(stat -c %s -- "$rt"); RES_FILES=1
  sha=$(sha256sum -- "$rt" | cut -d' ' -f1)
  want=$(r snapshots --no-lock --json "$J_SNAPSHOT_ID" 2>>"$LOG" | grep -o 'sha256:[0-9a-f]\{64\}' | head -n 1)
  want=${want#sha256:}
  RESTORE_PARTIAL=""
  if [ -z "$want" ]; then
    report_done warn "image written to $rt ($RES_BYTES bytes, sha256 $sha); the snapshot records no sha256 to check it against (restic itself verified every block it read)"
  elif [ "$want" = "$sha" ]; then
    report_done ok "image written to $rt ($RES_BYTES bytes), sha256 $sha matches the one recorded in the snapshot"
  else
    report_done error "image written to $rt but its sha256 $sha differs from the recorded $want"
    exit 1
  fi
}

if [ "$MODE" = list ]; then run_list; exit 0; fi
if [ "$MODE" = restore ]; then
  case "${J_KIND:-}" in
    files|server) restore_files ;;
    image) restore_image ;;
    *) fail "unknown restore kind '${J_KIND:-}'" ;;
  esac
  exit 0
fi

# ---------------------------------------------------------------- backup
# Paths that are NEVER backed up: devices, pseudo filesystems, scratch space, this runner's own dirs
# and the repository itself. The same list filters the all-drives discovery and the job's explicit
# paths, and goes into restic's exclude file. (hooks/ meta/ export/ under $BASE stay: they are staged to be backed up.)
HARD_EXCL=(/dev /proc /sys /run /tmp /var/tmp "$BASE/work" "$BASE/bin" "$BASE/cache" "$BASE/mnt")
case "${RESTIC_REPOSITORY:-}" in /*) HARD_EXCL+=("${RESTIC_REPOSITORY%/}") ;; esac
path_excluded() { # path -> 0 when it is, or is below, a never-backed-up path
  local p="${1%/}" e; [ -n "$p" ] || p=/
  for e in "${HARD_EXCL[@]}"; do
    case "$p" in "$e"|"$e"/*) return 0 ;; esac
  done
  return 1
}
VOLS=()   # "path<TAB>fstype<TAB>sizebytes"
discover_volumes() { # local filesystems only: findmnt, then a whitelist of fs types
  local target fstype source t size seen=$'\n' media_seen=$'\n'
  media_seen+=$(media_enum | cut -d "$MEDIA_SEP" -f2)$'\n'   # removable / network media are never "all drives": they are opt-in
  command -v findmnt >/dev/null || { log "findmnt not found: cannot discover drives"; return 1; }
  while read -r target fstype source; do
    case $fstype in ext4|xfs|btrfs|vfat|ntfs3|ntfs|zfs|f2fs) ;; *) continue ;; esac
    case $source in /dev/loop*|loop*) continue ;; esac            # loop / snap images
    t=$(printf '%b' "$target")                                    # findmnt -r escapes spaces as \x20
    case $t in /*) ;; *) continue ;; esac
    case $t in /snap|/snap/*|/var/snap|/var/snap/*|/var/lib/snapd/snap|/var/lib/snapd/snap/*|/dev|/dev/*) continue ;; esac
    path_excluded "$t" && continue
    case "$media_seen" in *$'\n'"$t"$'\n'*) log "not an ordinary drive (removable or network medium): $t — only read when removable & network media are enabled"; continue ;; esac
    case "$seen" in *$'\n'"$t"$'\n'*) continue ;; esac
    seen+="$t"$'\n'
    size=$(num "$(df -B1 --output=size "$t" 2>/dev/null | tail -n 1 | tr -d ' ')")
    VOLS+=("$t"$'\t'"$fstype"$'\t'"$size")
  done < <(findmnt -rn -o TARGET,FSTYPE,SOURCE 2>/dev/null)
  return 0
}
volumes_json() {
  local out="[" v first=1 t f z
  for v in ${VOLS[@]+"${VOLS[@]}"}; do
    IFS=$'\t' read -r t f z <<< "$v"
    [ "$first" = 1 ] || out+=","; first=0
    out+="{\"path\":$(json_str "$t"),\"fstype\":$(json_str "$f"),\"size\":$(num "$z")}"
  done
  printf '%s]' "$out"
}
discover_volumes || true
VOLUMES_JSON=$(volumes_json)
[ "$MODE" = backup ] && log "volumes seen: ${#VOLS[@]} local filesystem(s)"

: > "$BASE/work/paths"; : > "$BASE/work/excludes"
rm -f "$BASE/work/prog.carry" "$BASE/work/prog.last"
missing=()
if [ "$ALL_DRIVES" = 1 ] || ! printf '%s' "$J_PATHS" | grep -q '[^[:space:]]'; then
  log "all drives: backing up every local filesystem found (each one separately, never crossing into another)"
  for v in ${VOLS[@]+"${VOLS[@]}"}; do printf '%s\n' "${v%%$'\t'*}" >> "$BASE/work/paths"; done
  for v in "${HARD_EXCL[@]}"; do
    [ -e "$v" ] || continue
    case $v in
      /dev|/proc|/sys|/run) skip_add "$v" "excluded: pseudo filesystem" ;;
      /tmp|/var/tmp) skip_add "$v" "excluded: scratch space" ;;
      "$BASE"/*) skip_add "$v" "excluded: backup runner files" ;;
      *) skip_add "$v" "excluded: the backup repository itself" ;;
    esac
  done
  [ -s "$BASE/work/paths" ] || fail "all drives: no local filesystem was found to back up (findmnt saw none of ext4/xfs/btrfs/vfat/ntfs/zfs/f2fs)"
else
  while IFS= read -r p; do
    [ -z "$p" ] && continue
    if path_excluded "$p"; then log "skipping $p: device, pseudo-filesystem, scratch and runner paths are never backed up"; skip_add "$p" "excluded: device, pseudo filesystem, scratch or runner path"; continue; fi
    if [ -e "$p" ]; then printf '%s\n' "$p" >> "$BASE/work/paths"; else missing+=("$p"); skip_add "$p" "path does not exist"; fi
  done <<< "$J_PATHS"
fi
{ printf '%s\n' "${HARD_EXCL[@]}"; printf '%s\n' "$J_EXCLUDES" | sed '/^$/d'; } > "$BASE/work/excludes"
[ -s "$BASE/work/paths" ] || fail "none of the job's paths exist on this host (or all are excluded system paths): $(echo "$J_PATHS" | tr '\n' ' ')"
[ ${#missing[@]} -gt 0 ] && log "skipping paths that do not exist: ${missing[*]}"

# ---------------------------------------------------------------- optional: Docker configs
# RMM_BACKUP_INCLUDE_DOCKER=1 adds /docker, /etc/docker, the compose project dirs and an export of
# the docker configuration. /var/lib/docker (image layers, runtime data) is deliberately NOT added.
INCLUDE_DOCKER=$(cfg INCLUDE_DOCKER "${J_RMM_BACKUP_INCLUDE_DOCKER:-0}")
docker_export() {
  local d="$DOCKER_EXPORT" i p f name cf args ids
  rm -rf "$d"; (umask 077; mkdir -p "$d/docker-compose-config") || { log "docker export: cannot create the staging directory"; return 1; }
  chmod 700 "$d"
  ids=$(timeout 60 docker ps -aq 2>/dev/null)
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    timeout 120 docker inspect $ids > "$d/docker-inspect.json" 2>/dev/null || log "docker export: docker inspect failed"
  else
    echo '[]' > "$d/docker-inspect.json"
  fi
  timeout 60 docker images --format '{{.Repository}}:{{.Tag}}' > "$d/docker-images.txt" 2>/dev/null || true
  timeout 60 docker volume ls --format '{{.Name}}' > "$d/docker-volumes.txt" 2>/dev/null || true
  for i in "${!DOCKER_PROJECTS[@]}"; do
    p=${DOCKER_PROJECTS[$i]}; args=()
    IFS=, read -ra cf <<< "${DOCKER_FILES[$i]}"
    for f in "${cf[@]}"; do f=${f# }; [ -f "$f" ] && args+=(-f "$f"); done
    if [ ${#args[@]} -eq 0 ]; then
      for f in compose.yml compose.yaml docker-compose.yml; do [ -f "$p/$f" ] && { args=(-f "$p/$f"); break; }; done
    fi
    [ ${#args[@]} -gt 0 ] || continue
    name=$(printf '%s' "${p#/}" | tr -c 'A-Za-z0-9._-' '_')
    # output goes straight to the file; stderr is discarded, so nothing from it can reach the log
    (cd "$p" && timeout 60 docker compose "${args[@]}" config > "$d/docker-compose-config/$name.yml" 2>/dev/null) \
      || { log "docker export: compose config failed for $p"; rm -f "$d/docker-compose-config/$name.yml"; }
  done
  return 0
}
if [ "$INCLUDE_DOCKER" = 1 ]; then
  if [ "$DOCKER_DETECTED" = true ]; then
    log "including Docker configs in this backup"
    phase "docker config export"
    if docker_export; then
      for p in /docker /etc/docker ${DOCKER_PROJECTS[@]+"${DOCKER_PROJECTS[@]}"}; do
        [ -e "$p" ] || continue
        case $p in /docker|/docker/*) [ "$p" = /docker ] || continue ;; esac
        printf '%s\n' "$p" >> "$BASE/work/paths"
      done
      printf '%s\n' "$DOCKER_EXPORT" >> "$BASE/work/paths"
    fi
  else
    log "Docker configs requested but Docker was not detected on this host; skipped"
  fi
fi

# ---------------------------------------------------------------- optional: removable and network media
# off by default. The same enumeration as the scan is run NOW, so a drive plugged in since the job was saved is found
# (all) and a selected one that was unplugged is skipped (selected). Fixed volumes that were picked stay in the ordinary pass.
MEDIA_MODE=$(cfg INCLUDE_MEDIA none | tr A-Z a-z)
[ "$MEDIA_MODE" = none ] || phase "media enumeration"
MEDIA_INCL=(); MEDIA_FIXED=(); MEDIA_FAILED=""
case "$MEDIA_MODE" in
  all|selected)
    log "removable and network media: $MEDIA_MODE"
    if ! media_select "$MEDIA_MODE" "$(cfg MEDIA_PATHS '[]')"; then
      MEDIA_FAILED="cannot read the media selection (RMM_BACKUP_MEDIA_PATHS is not valid JSON, or jq and python3 are both missing)"
      log "media: $MEDIA_FAILED"
    fi
    for p in ${MEDIA_FIXED[@]+"${MEDIA_FIXED[@]}"}; do
      if path_excluded "$p"; then log "media: fixed volume $p is a system path: skipped"; skip_add "$p" "excluded: system path"
      elif [ -e "$p" ]; then printf '%s\n' "$p" >> "$BASE/work/paths"; log "media: fixed volume $p joins the ordinary backup"
      else log "media: fixed volume $p is not present: skipped"; skip_add "$p" "path does not exist"; fi
    done ;;
  none) ;;
  *) log "RMM_BACKUP_INCLUDE_MEDIA '$MEDIA_MODE' is not none, all or selected: media stay excluded"; MEDIA_MODE=none ;;
esac

JOBTAG=(); PARENT_ARG=()
case "$(cfg JOB_ID "")" in ''|*[!0-9]*) ;; *) JOBTAG=(--tag "job-$(cfg JOB_ID "")") ;; esac
PARENT=$(cfg PARENT ""); is_hex64 "$PARENT" && PARENT_ARG=(--parent "$PARENT") || PARENT=""
LIMIT=()
[ "$(num "$J_LIMIT_UPLOAD_KIB")" -gt 0 ] && LIMIT=(--limit-upload "$J_LIMIT_UPLOAD_KIB")

field() { printf '%s' "$summary" | sed -n "s/.*\"$1\":\"\{0,1\}\([^,\"}]*\).*/\1/p"; }

# Consistent backup: snapshot first (none = skip all of this, exactly the old live backup)
if [ "$CONSISTENCY" != none ] || [ "$IMAGE_MODE" != off ]; then phase "LVM snapshot / freeze"; prepare_snapshots; fi
[ "$HOOKS_STAGED" = 1 ] && [ -d "$BASE/hooks" ] && printf '%s\n' "$BASE/hooks" >> "$BASE/work/paths"

# --json is what the live progress and the summary parse; an ancient restic without it falls back to its text summary
RJSON=--json
"$RESTIC" backup --help 2>&1 | grep -q -e '--json' || { RJSON=""; log "this restic has no backup --json: live progress is limited to phases"; }

# the job's common root: the one source path, or the longest directory all of them share
paths_root() {
  local r="" p
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    p=${p%/}; [ -n "$p" ] || p=/
    if [ -z "$r" ]; then r=$p; continue; fi
    while [ "$r" != / ] && [ "$p" != "$r" ] && [ "${p#"$r"/}" = "$p" ]; do r=$(dirname "$r"); done
  done < "$BASE/work/paths"
  printf '%s' "${r:-/}"
}
live_backup() {
  progress_watch_start "$BASE/work/backup.json" "backing up files" "$(paths_root)" attr
  r backup $RJSON --one-file-system --host "$J_HOST" --tag rmm-backup --tag "run-$J_RUN_ID" ${JOBTAG[@]+"${JOBTAG[@]}"} \
    ${PARENT_ARG[@]+"${PARENT_ARG[@]}"} ${LIMIT[@]+"${LIMIT[@]}"} \
    --files-from "$BASE/work/paths" --exclude-file "$BASE/work/excludes" \
    > "$BASE/work/backup.json" 2>>"$LOG"
  local rc=$?; progress_watch_stop; return $rc
}
snapshot_backup() { # restic inside the namespace that shows the snapshots at the original mount points
  local cmd=("$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} backup $RJSON --one-file-system --host "$J_HOST" --tag rmm-backup --tag "run-$J_RUN_ID" \
    ${JOBTAG[@]+"${JOBTAG[@]}"} ${PARENT_ARG[@]+"${PARENT_ARG[@]}"} ${LIMIT[@]+"${LIMIT[@]}"} --files-from "$BASE/work/paths" --exclude-file "$BASE/work/excludes")
  build_ns_plan
  mkdir -p "$BASE/work/tmp"
  progress_watch_start "$BASE/work/backup.json" "backing up files" "$(paths_root)" attr
  TMPDIR="$BASE/work/tmp" unshare --mount --propagation private bash -c "$NS_INNER" rmmb-ns "$TMPD/plan" "$TMPD/nr" "${cmd[@]}" \
    > "$BASE/work/backup.json" 2>>"$LOG"
  local rc=$?; progress_watch_stop; return $rc
}

# text summary of a restic without --json: sets the same S_* values the JSON summary does
size_bytes() { awk -v n="$1" -v u="$2" 'BEGIN{m["B"]=1;m["KiB"]=1024;m["MiB"]=1048576;m["GiB"]=1073741824;m["TiB"]=1099511627776;printf "%.0f", n*(u in m?m[u]:1)}'; }
text_summary() { # file
  local f=$1 l n u
  S_SNAP=$(sed -n 's/.*snapshot \([0-9a-f]\{8,64\}\) saved.*/\1/p' "$f" | tail -n 1)
  l=$(grep 'Added to the repository:' "$f" | tail -n 1)
  n=$(printf '%s' "$l" | sed -n 's/.*(\([0-9.]*\) \([KMGT]*i*B\) stored).*/\1 \2/p'); [ -n "$n" ] || n=$(printf '%s' "$l" | sed -n 's/.*repository: \([0-9.]*\) \([KMGT]*i*B\).*/\1 \2/p')
  [ -n "$n" ] && S_ADDED=$(size_bytes ${n% *} ${n#* })
  l=$(grep 'processed [0-9]* files' "$f" | tail -n 1)
  n=$(printf '%s' "$l" | sed -n 's/.*processed [0-9]* files, \([0-9.]*\) \([KMGT]*i*B\).*/\1 \2/p')
  [ -n "$n" ] && S_TOTAL=$(size_bytes ${n% *} ${n#* })
  S_TOTAL_FILES=$(printf '%s' "$l" | sed -n 's/.*processed \([0-9]*\) files.*/\1/p')
  l=$(grep '^Files:' "$f" | tail -n 1)
  S_FILES_NEW=$(printf '%s' "$l" | sed -n 's/.*Files: *\([0-9]*\) new.*/\1/p')
  S_CHANGED=$(printf '%s' "$l" | sed -n 's/.* \([0-9]*\) changed.*/\1/p')
  S_UNMOD=$(printf '%s' "$l" | sed -n 's/.* \([0-9]*\) unmodified.*/\1/p')
}

rc=0; STATUS=ok; MSG=""
if [ "$IMAGE_MODE" != image ]; then
  log "backup starting"
  phase "file pass"
  if [ "$USE_SNAP" = 1 ]; then
    log "backing up the snapshots (original paths, read-only)"
    snapshot_backup; rc=$?
    if [ $rc -eq 97 ]; then
      [ "$IMAGE_MODE" = off ] || fail "could not mount the snapshots for the file backup (see log)"
      log "WARNING: could not set up the snapshot view — falling back to a live copy, INCONSISTENT"
      ACHIEVED=inconsistent; USE_SNAP=0
      live_backup; rc=$?
    fi
  else
    live_backup; rc=$?
  fi
  summary=$(grep '"message_type":"summary"' "$BASE/work/backup.json" | tail -n 1)
  # data_added_packed = what the repository actually grew by (after compression); data_added also
  # counts tree metadata uncompressed, so on a first run it exceeds the bytes processed
  S_ADDED=$(field data_added_packed); [ -n "$S_ADDED" ] || S_ADDED=$(field data_added)
  S_TOTAL=$(field total_bytes_processed)
  S_FILES_NEW=$(field files_new); S_SNAP=$(field snapshot_id)
  S_CHANGED=$(field files_changed); S_UNMOD=$(field files_unmodified); S_TOTAL_FILES=$(field total_files_processed)
  if [ -z "$RJSON" ]; then text_summary "$BASE/work/backup.json"; tail -n 40 "$BASE/work/backup.json" >> "$LOG"; fi
  grep '"message_type":"error"' "$BASE/work/backup.json" | head -n 20 >> "$LOG"
  # restic error items -> skipped paths (what could not be read)
  while IFS=$'\t' read -r ip ir; do
    [ -n "$ip" ] && skip_add "$ip" "${ir:-could not be read}"
  done < <(grep '"message_type":"error"' "$BASE/work/backup.json" | head -n 200 | sed -n \
    's/.*"error":{"message":"\(\([^"\\]\|\\.\)*\)".*"item":"\(\([^"\\]\|\\.\)*\)".*/\3\t\1/p; s/.*"error":{"Op":"\([^"]*\)","Path":"\(\([^"\\]\|\\.\)*\)".*"item":"\(\([^"\\]\|\\.\)*\)".*/\4\t\1 failed/p' \
    | sed 's/\\\\/\\/g; s/\\"/"/g')

  MSG="snapshot ${S_SNAP:0:8}"; [ -n "$S_SNAP" ] || MSG="snapshot ?"
  case $rc in
    0) ;;
    3) STATUS=warn; MSG="$MSG, but some files could not be read (see log)"; warn_add "some files could not be read (restic exit 3)" ;;
    *) fail "restic backup failed (exit $rc) — see log" ;;
  esac
  [ ${#missing[@]} -gt 0 ] && { STATUS=warn; MSG="$MSG; missing paths: ${missing[*]}"; warn_add "missing paths: ${missing[*]}"; }

  # delta against ONE parent: new/changed/unmodified from restic's own summary, deleted from restic diff
  if [ -n "$PARENT" ] && is_hex64 "$S_SNAP"; then
    DIFF_PARENT=$PARENT
    log "diff against parent ${PARENT:0:8}"
    timeout 900 "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} diff --json "$PARENT" "$S_SNAP" 2>>"$LOG" \
      | grep '"message_type":"statistics"' | tail -n 1 > "$BASE/work/diff.stats"
    drc=${PIPESTATUS[0]}
    dstat=$(cat "$BASE/work/diff.stats" 2>/dev/null); rm -f "$BASE/work/diff.stats"
    rem=$(printf '%s' "$dstat" | sed -n 's/.*"removed":{\([^}]*\)}.*/\1/p')
    add=$(printf '%s' "$dstat" | sed -n 's/.*"added":{\([^}]*\)}.*/\1/p')
    rf=$(printf '%s' "$rem" | sed -n 's/.*"files":\([0-9]*\).*/\1/p'); rb=$(printf '%s' "$rem" | sed -n 's/.*"bytes":\([0-9]*\).*/\1/p')
    ab=$(printf '%s' "$add" | sed -n 's/.*"bytes":\([0-9]*\).*/\1/p')
    if [ "$drc" = 0 ] && [ -n "$rf" ] && [ -n "$rb" ]; then
      S_DELETED=$rf; S_BYTES_REMOVED=$rb; S_BYTES_NEW=$ab
    else
      S_DELETED=""; S_BYTES_REMOVED=""; S_BYTES_NEW=""
      warn_add "restic diff against parent ${PARENT:0:8} failed (exit $drc): deleted files unknown"
      log "restic diff failed (exit $drc); deleted files are unknown"
    fi
  elif is_hex64 "$S_SNAP"; then
    S_DELETED=0; S_BYTES_REMOVED=0; S_BYTES_NEW=$(field total_bytes_processed)   # first backup of this job: everything is new
  fi
fi

# ---------------------------------------------------------------- media pass (a second, live restic run)
# Removable FAT/exFAT and network shares cannot be snapshotted (no LVM snapshot of a USB stick or a share), so they are
# NOT in the pass above: this is a plain live backup of the media roots, same repository, tagged `media`.
if [ -n "$MEDIA_FAILED" ]; then
  media_result 99 "$MEDIA_FAILED"
elif [ ${#MEDIA_INCL[@]} -gt 0 ]; then
  MROOTS=(); for line in "${MEDIA_INCL[@]}"; do IFS=$MEDIA_SEP read -r k p d f z fr l <<< "$line"; MROOTS+=("$p"); done
  media_excludes "${MROOTS[@]}" > "$BASE/work/media-excludes"
  log "media backup starting (live, no snapshot): ${MROOTS[*]}"
  phase "media pass"
  progress_watch_start "$BASE/work/media.json" "media pass" "$(IFS=,; printf '%s' "${MROOTS[*]}")"
  r backup --json --one-file-system --host "$J_HOST" --tag rmm-backup --tag "run-$J_RUN_ID" ${JOBTAG[@]+"${JOBTAG[@]}"} --tag media \
    ${LIMIT[@]+"${LIMIT[@]}"} --exclude-file "$BASE/work/media-excludes" "${MROOTS[@]}" > "$BASE/work/media.json" 2>>"$LOG"
  mrc=$?; progress_watch_stop
  summary=$(grep '"message_type":"summary"' "$BASE/work/media.json" | tail -n 1)
  grep '"message_type":"error"' "$BASE/work/media.json" | head -n 20 >> "$LOG"
  M_SNAP=$(field snapshot_id); M_ADDED=$(field data_added_packed); [ -n "$M_ADDED" ] || M_ADDED=$(field data_added); M_TOTAL=$(field total_bytes_processed)
  rm -f "$BASE/work/media.json" "$BASE/work/media-excludes"
  if [ "$mrc" = 0 ] || [ "$mrc" = 3 ]; then
    log "media backup: snapshot ${M_SNAP:0:8}, read $(media_hum "$M_TOTAL"), added $(media_hum "$M_ADDED") to the repository"
    MSG="$MSG; media snapshot ${M_SNAP:0:8} (${#MROOTS[@]} volume(s), read $(media_hum "$M_TOTAL"), added $(media_hum "$M_ADDED"))"
    media_result "$mrc"
  else
    media_result "$mrc" "restic exit $mrc, see log"
  fi
fi

if [ "$IMAGE_MODE" != off ] && [ "$USE_SNAP" = 1 ]; then
  if ! image_backup; then fail "$IMG_FAIL — see log"; fi
  meta_backup || { STATUS=warn; MSG="$MSG; image metadata backup failed"; warn_add "image metadata backup failed"; }
  if [ "$IMAGE_MODE" = image ]; then MSG="image snapshot(s) ${IMG_SNAPS[*]}"; else MSG="$MSG; image snapshot(s) ${IMG_SNAPS[*]}"; fi
fi

if [ "$USE_SNAP" = 1 ]; then   # a snapshot whose copy-on-write area overflowed is invalid ("S")
  for snapname in "${SNAP_CREATED[@]}"; do
    sattr=$(lvs --noheadings -o lv_attr "$snapname" 2>/dev/null | tr -d ' ')
    if [ "${sattr:0:1}" = S ]; then
      STATUS=error; ACHIEVED=inconsistent
      MSG="$MSG; SNAPSHOT $snapname OVERFLOWED during the backup — this backup is not valid, raise RMM_BACKUP_COW_PERCENT"
    fi
  done
fi
rm -rf "$DOCKER_EXPORT"   # the export is in the repository now
consistency_cleanup   # snapshots, scratch and staging are done with; the repo is all that remains
if [ "$CONSISTENCY" != none ] || [ "$IMAGE_MODE" != off ]; then
  MSG="$MSG; consistency: $ACHIEVED ($SNAP_BACKEND$([ "$USE_SNAP" = 1 ] && echo ", frozen $FREEZE_MS ms"))"
  if [ "$ACHIEVED" = inconsistent ]; then warn_add "backup is not consistent (snapshot or freeze did not hold)"; [ "$STATUS" = ok ] && STATUS=warn; fi
  for n in ${HOOK_ORDER[@]+"${HOOK_ORDER[@]}"}; do
    [ "${HOOK_RES[$n]}" = ok ] || { [ "$STATUS" = ok ] && STATUS=warn; MSG="$MSG; hook $n FAILED"; warn_add "hook $n failed"; }
  done
fi

# ---------------------------------------------------------------- retention + validation
FORGET=(forget --host "$J_HOST" --tag rmm-backup --keep-daily "$J_KEEP_DAILY" --keep-weekly "$J_KEEP_WEEKLY" --keep-monthly "$J_KEEP_MONTHLY")
[ "$J_PRUNE" = 1 ] && FORGET+=(--prune)
phase "$([ "$J_PRUNE" = 1 ] && echo 'forget / prune' || echo 'forget (retention)')"
log "retention: ${FORGET[*]}"
if ! r "${FORGET[@]}" >>"$LOG" 2>&1; then STATUS=warn; MSG="$MSG; retention failed"; warn_add "retention (forget) failed"; fi
# extract snapshots (files copied out of an image for a restore, host rmm-extract) are never touched by the forget above
# (it only matches --tag rmm-backup); one that was not forgotten after its restore is removed here after 2 days
r forget --host rmm-extract --tag rmm-extract --keep-within 2d >>"$LOG" 2>&1 || true

CHECK=(check)
[ -n "$J_CHECK_SUBSET" ] && CHECK+=("--read-data-subset=$J_CHECK_SUBSET")
phase "check"
log "validation: ${CHECK[*]}"
if ! r "${CHECK[@]}" >>"$LOG" 2>&1; then
  STATUS=error; MSG="$MSG; REPOSITORY CHECK FAILED — do not trust this repo until investigated"
else
  MSG="$MSG; check ok${J_CHECK_SUBSET:+ (read $J_CHECK_SUBSET of data)}"
fi

phase "report"
S_SNAPS=$(r snapshots --host "$J_HOST" --json 2>>"$LOG" | grep -o '"short_id"' | wc -l)
report_done "$STATUS" "$MSG"
[ "$STATUS" = error ] && exit 1
exit 0
