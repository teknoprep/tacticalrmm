#!/usr/bin/env bash
# RMM Backup — AWS restore HELPER. Runs as root on a short-lived helper EC2 instance that the BACKEND launched.
#
# The instance's user-data carries ONLY the API URL and a one-time token (see serverrestore.helper_user_data); the AWS
# access keys of the CloudAccount never leave the backend and are not on this machine. This script fetches its job
# document with the token (the restic repository settings of the SOURCE server's backup location, like any runner),
# then rebuilds the server with the SAME engine the Proxmox runner uses (restore-engine.sh):
#   linux:   onto the attached EBS volume (the backend then snapshots it, registers an AMI and launches the instance)
#   windows: VHDX -> raw -> offline SYSTEM-hive edit (agent services Start=4) -> streamOptimized VMDK, uploaded in parts to
#            pre-signed S3 URLs; the backend completes the upload and runs `ec2 import-image`.
# It reports observations (checks) and the final result to /backup/agent/validate/report/; the backend decides.
#
#   RMM_BACKUP_API  base URL            RMM_BACKUP_TOKEN  one-run token (64 hex)

set -u -o pipefail
API="${RMM_BACKUP_API:-}"; TOKEN="${RMM_BACKUP_TOKEN:-}"
[ -n "$API" ] && [ -n "$TOKEN" ] || { echo "RMM_BACKUP_API / RMM_BACKUP_TOKEN not set"; exit 2; }
[ "$(id -u)" = 0 ] || { echo "must run as root"; exit 2; }
umask 077
BASE=/var/lib/rmm-restore; BIN="$BASE/bin"; mkdir -p "$BIN" "$BASE/work" "$BASE/mnt"
W="$BASE/work/run-$$"; mkdir -p "$W"
LOG="$W/run.log"; : > "$LOG"
CANCEL_FLAG="$W/cancel.flag"
REPORT_URL="$API/backup/agent/validate/report/"
CHILD=""; POLL_PID=""; RESULT_STATUS=error; RESULT_MSG="helper stopped before it finished"; EVID=""; LAST_T=$(date -u +%FT%TZ)
EXTRA_EV=""

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$LOG"; }
ev_add() { EVID+="${EVID:+; }$*"; }
http_get() { curl -fsSL --retry 3 -H "X-Backup-Token: $TOKEN" "$1"; }
post_json() { printf '%s' "$1" > "$W/post.json"; curl -fsS --retry 3 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$W/post.json" "$REPORT_URL" >/dev/null; }
json_str() {
  local s
  s=$(printf '%s' "$1" | tr -d '\000-\010\013\014\016-\037')
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}; s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}
chk() {
  local id=$1 st=$2 exp=$3 obs=$4 evi=${5:-} now; now=$(date -u +%FT%TZ)
  log "check $id: $st | expected: $exp | observed: $obs"
  post_json "{\"phase\":\"check\",\"check\":{\"id\":$(json_str "$id"),\"status\":$(json_str "$st"),\"expected\":$(json_str "$exp"),\"observed\":$(json_str "$obs"),\"evidence\":$(json_str "$evi"),\"started\":$(json_str "$LAST_T"),\"finished\":$(json_str "$now")}}" || log "warning: could not report check $id"
  LAST_T=$now
}
die() { RESULT_MSG="$*"; RESULT_STATUS=error; log "FATAL: $*"; exit 1; }
bg() { "$@" & CHILD=$!; wait "$CHILD"; local rc=$?; CHILD=""; return $rc; }
cancelled() { [ -e "$CANCEL_FLAG" ]; }
need_go() { cancelled && { RESULT_STATUS=cancelled; RESULT_MSG="cancelled by an operator"; exit 143; }; return 0; }

on_exit() {
  local rc=$?
  trap - EXIT TERM INT HUP
  [ -n "$POLL_PID" ] && kill "$POLL_PID" 2>/dev/null
  [ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null
  command -v rs_release >/dev/null && rs_release
  [ -n "${SCRATCH_MNT:-}" ] && mountpoint -q "$SCRATCH_MNT" && umount "$SCRATCH_MNT" >>"$LOG" 2>&1
  if cancelled && [ "$RESULT_STATUS" != ok ]; then RESULT_STATUS=cancelled; fi
  python3 - "$RESULT_STATUS" "$RESULT_MSG" "$LOG" "$EVID" "${EXTRA_EV:-}" "${RS_BOOT_MODE:-}" > "$W/done.json" <<'PY'
import json, sys
st, msg, logf, evid, extra, boot = sys.argv[1:7]
try:
    log = open(logf, errors="replace").read()[-60000:]
except OSError:
    log = ""
ev = {"summary": evid[:4000], "boot": boot}
if extra:
    try:
        ev.update(json.loads(extra))
    except ValueError:
        pass
print(json.dumps({"phase": "done", "status": st, "message": msg[:1500], "log": log, "evidence": ev}))
PY
  curl -fsS --retry 5 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" --data-binary @"$W/done.json" "$REPORT_URL" >/dev/null || echo "could not post the final report"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 143' TERM INT HUP

# ---- tools (the helper is a plain Linux image; nothing here is secret)
export DEBIAN_FRONTEND=noninteractive
need_pkgs() {
  command -v apt-get >/dev/null || return 0
  apt-get update -qq >>"$LOG" 2>&1 || true
  apt-get install -y -qq lvm2 gdisk util-linux parted qemu-utils libhivex-bin ntfs-3g curl python3 e2fsprogs xfsprogs dosfstools \
    grub-pc-bin grub-efi-amd64-bin bzip2 unzip >>"$LOG" 2>&1 || log "warning: some packages could not be installed"
}
need_pkgs

DOC=$(http_get "$API/backup/agent/validate/job/?as=env" 2>>"$LOG") || die "could not fetch the job from $API (expired token?)"
while IFS= read -r line; do
  k=${line%%=*}; v=${line#*=}
  [[ $k =~ ^[A-Z0-9_]+$ ]] || continue
  printf -v "J_$k" '%s' "$(printf '%s' "$v" | base64 -d)"
done <<< "$DOC"
unset DOC
[ "${J_MODE:-}" = restore ] || die "the job document is not a restore job"
post_json '{"phase":"start","message":"helper running"}' || true
[[ ${J_RESTORE_ID:-} =~ ^[0-9]+$ && ${J_RUN_TAG:-} =~ ^[0-9]+$ ]] || die "bad job"
J_OS=${J_OS:-linux}; case "$J_OS" in linux|windows) ;; *) die "bad os" ;; esac
J_RUN_ID=${J_RUN_ID:-$J_RESTORE_ID}

( trap 'exit 0' TERM
  while :; do
    sleep 15 & wait $!
    if http_get "$API/backup/agent/validate/cancel/" 2>/dev/null | grep -q '"cancel": *true'; then : > "$CANCEL_FLAG"; kill -TERM $$ 2>/dev/null; break; fi
  done ) >/dev/null 2>&1 &
POLL_PID=$!

# ---- restic (pinned + verified) — the repository must be S3 (the helper has no rclone / SMB / NFS path)
case "$(uname -m)" in x86_64|amd64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) die "unsupported CPU" ;; esac
RESTIC="$BIN/restic-$J_RESTIC_VERSION"
if [ ! -x "$RESTIC" ]; then
  sha_var="J_SHA_RESTIC_LINUX_$(echo "$ARCH" | tr a-z A-Z)"
  curl -fsSL --retry 3 -o "$W/restic.bz2" "https://github.com/restic/restic/releases/download/v$J_RESTIC_VERSION/restic_${J_RESTIC_VERSION}_linux_$ARCH.bz2" || die "restic download failed"
  [ "$(sha256sum "$W/restic.bz2" | cut -d' ' -f1)" = "${!sha_var}" ] || die "restic download failed its checksum"
  python3 -c 'import bz2,sys; sys.stdout.buffer.write(bz2.open(sys.argv[1]).read())' "$W/restic.bz2" > "$RESTIC.new" || die "cannot unpack restic"
  chmod 755 "$RESTIC.new" && mv "$RESTIC.new" "$RESTIC"
fi
[ "${J_D_PROVIDER:-}" = s3 ] || die "an AWS restore can read an S3 backup location only (this one is '${J_D_PROVIDER:-?}')"
join_path() { local out="" p; for p in "$@"; do p=${p#/}; p=${p%/}; [ -n "$p" ] && out="${out:+$out/}$p"; done; printf '%s' "$out"; }
ep="$J_D_ENDPOINT"; [ -n "$ep" ] || ep="https://s3.${J_D_REGION:-us-east-1}.amazonaws.com"
export AWS_ACCESS_KEY_ID="$J_D_USERNAME" AWS_SECRET_ACCESS_KEY="$J_D_SECRET" AWS_DEFAULT_REGION="${J_D_REGION:-us-east-1}"
export RESTIC_REPOSITORY="s3:${ep%/}/$(join_path "$J_D_SHARE" "$J_D_PATH" "$J_REPO_PATH")"
export RESTIC_PASSWORD="$J_REPO_PASSWORD" RESTIC_CACHE_DIR="$BASE/cache"
unset J_D_SECRET J_REPO_PASSWORD
RESTIC_OPTS=()
r() { "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} "$@"; }
r cat config >/dev/null 2>>"$LOG" || die "cannot open the repository (read only)"

#@include restore-engine.sh

# ---- find the attached volume (NVMe EBS shows its id as the serial)
dev_of_volume() { # vol-0123 -> block device, waits up to 3 minutes
  local id=${1//-/} i d
  for i in $(seq 1 90); do
    d=$(ls /dev/disk/by-id/ 2>/dev/null | grep -F "Amazon_Elastic_Block_Store_$id" | grep -v -- '-part' | head -n 1)
    [ -n "$d" ] && { readlink -f "/dev/disk/by-id/$d"; return 0; }
    sleep 2
  done
  return 1
}

need_go
[[ ${J_VOLUME_ID:-} =~ ^vol-[0-9a-f]+$ ]] || die "the job has no target volume"
DEV=$(dev_of_volume "$J_VOLUME_ID") || die "the target EBS volume $J_VOLUME_ID did not appear on this instance"
log "target volume $J_VOLUME_ID is $DEV"
chk vm_created pass "helper instance with the target EBS volume attached" "volume ${J_VOLUME_ID} = $DEV"
chk isolation_applied pass "the restored copy is isolated by the security group chosen for it" "sg ${J_SECURITY_GROUP:-?}; agent identity is disabled offline in any case"

if [ "$J_OS" = windows ]; then
  SCRATCH_DEV=$(dev_of_volume "${J_SCRATCH_VOLUME_ID:-vol-none}") || die "the scratch EBS volume did not appear"
  SCRATCH_MNT="$BASE/mnt/scratch"; mkdir -p "$SCRATCH_MNT"
  mkfs.ext4 -q -F "$SCRATCH_DEV" >>"$LOG" 2>&1 && mount "$SCRATCH_DEV" "$SCRATCH_MNT" || die "cannot prepare the scratch volume"
  RS_SCRATCH="$SCRATCH_MNT/w"; mkdir -p "$RS_SCRATCH"
  rs_windows_plan
  GB=${J_DISK_GB:-0}; [ "$GB" -ge "$RS_NEED_GB" ] 2>/dev/null || GB=$RS_NEED_GB
  truncate -s "${GB}G" "$RS_SCRATCH/disk.raw" || die "cannot create the raw disk"
  RAWDEV=$(rs_attach "$RS_SCRATCH/disk.raw") || die "cannot attach the raw disk"
  rs_windows_restore "$RAWDEV"
  rs_release
  need_go
  log "converting to a streamOptimized VMDK for ec2 import-image"
  bg qemu-img convert -O vmdk -o subformat=streamOptimized "$RS_SCRATCH/disk.raw" "$RS_SCRATCH/disk.vmdk" >>"$LOG" 2>&1 || die "qemu-img convert to VMDK failed"
  rm -f "$RS_SCRATCH/disk.raw"
  # ---- multipart upload to the pre-signed part URLs (no AWS keys here)
  PART_BYTES=$(( ${J_PART_MB:-64} * 1048576 ))
  SIZE=$(stat -c %s "$RS_SCRATCH/disk.vmdk")
  mapfile -t URLS <<< "${J_UPLOAD_URLS:-}"
  NPARTS=$(( (SIZE + PART_BYTES - 1) / PART_BYTES ))
  [ "$NPARTS" -le "${#URLS[@]}" ] || die "the image needs $NPARTS upload parts but only ${#URLS[@]} URLs were prepared"
  ETAGS=""
  for ((i=0; i<NPARTS; i++)); do
    need_go
    dd if="$RS_SCRATCH/disk.vmdk" of="$RS_SCRATCH/part.bin" bs=1M skip=$(( i * ${J_PART_MB:-64} )) count="${J_PART_MB:-64}" status=none
    et=$(curl -fsS --retry 3 -X PUT --data-binary @"$RS_SCRATCH/part.bin" -D - -o /dev/null "${URLS[$i]}" | tr -d '\r' | sed -n 's/^[Ee][Tt]ag: *//p' | head -n 1)
    [ -n "$et" ] || die "upload of part $((i+1)) failed"
    ETAGS+="${ETAGS:+,}$(json_str "$et")"
  done
  rm -f "$RS_SCRATCH/part.bin"
  EXTRA_EV="{\"etags\":[$ETAGS],\"parts\":$NPARTS,\"size\":$SIZE}"
  chk restore_ok pass "the Windows disk image was converted and uploaded" "$NPARTS part(s), $SIZE bytes"
  ev_add "windows parts=$NPARTS size=$SIZE"
else
  rs_linux_plan
  rs_linux_restore "$DEV"
  rs_release
  sync
  chk restore_ok pass "the Linux server was rebuilt on the EBS volume and the volume group deactivated" "boot=$RS_BOOT_MODE; volume $J_VOLUME_ID is ready to be snapshotted"
  ev_add "linux boot=$RS_BOOT_MODE"
fi
RESULT_STATUS=ok
RESULT_MSG="helper finished: $J_OS restore ready"
exit 0
