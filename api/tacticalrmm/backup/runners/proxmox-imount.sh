#!/usr/bin/env bash
# RMM Backup — IMAGE BROWSE session. Runs as root on a PROXMOX HOST (agent transport, or over SSH for a
# direct host), started for one ImageSession. It is NEVER run in Django and never on the client's machine.
#
#   RMM_BACKUP_API    base URL of the RMM API         RMM_BACKUP_TOKEN  one-session token (64 hex)
#
# What it does, in order (each step is refused with a clear message, nothing is attempted silently):
#   1. space check   required = image size (restic ls) x 1.1 must fit the scratch_dir free space after the
#                    min_free_pct reserve AND within scratch_quota_gb counting the other sessions/validations
#   2. dump          `restic dump` of the one .img/.vhdx -> sparse temp file (dd conv=sparse), mode 600, in a
#                    private temp dir that the EXIT trap always removes
#   3. attach        READ-ONLY: losetup -r -fP (.img) or qemu-nbd -r -f vhdx (.vhdx); blkid -p per partition
#   4. mount         READ-ONLY inside this process's private mount namespace (unshare -m), always
#                    nodev,nosuid,noexec; ext4 ro,noload; xfs ro,norecovery,nouuid; ntfs ntfs-3g ro (fallback ntfs3).
#                    LUKS / LVM-inside-image / unknown filesystems are reported "not browsable", never touched.
#   5. serve         the server hands browse requests (one folder level) and extract requests (copy the chosen
#                    paths out into an extract snapshot, tag rmm-extract, host rmm-extract) over HTTPS polling.
#   6. every path from the server is validated by realpath to stay under the mount point; nothing from the
#      mounted filesystem is ever executed or sourced; symlinks are never followed.
#   7. EXIT trap      unmount, detach loop / nbd, delete the temp image, ALWAYS (cancel, timeout, error, TERM).
#
# Why a separate script and not a mode of proxmox-validate.sh: that one is a linear run with a VM, the isolation
# network, a host lock and a 2 h cap; a browse session is a long-lived server loop with a 4 h cap and no VM.
# Sharing it would mean skipping most of its top half. The restic/rclone bootstrap below is the same code.
#
# Source with RMMI_LIB_ONLY=1 to get the functions without running anything (tests/test_image_browse.py does).

IMAGE_GIB=1073741824

# ---------------------------------------------------------------- state (used by the EXIT trap)
W=""; TMPD=""; IMG=""; LOOP=""; NBD=""; CHILD=""; CLEAN_DONE=0; POLL_PID=""
MROOT=""            # directory the filesystems are mounted below
MOUNTED=()          # mount points, in mount order
PART_NAMES=()       # "p1" ... or "fs" for an image that is one bare filesystem
PART_FS=()
PART_MNT=()
WHOLE=0             # 1 = the image is one bare filesystem (no partition table); / is its root
RESULT_STATUS=error; RESULT_MSG="runner stopped before it finished"
LOG=/dev/null

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$LOG" 2>/dev/null; }
die() { RESULT_MSG="$*"; RESULT_STATUS=error; log "FATAL: $*"; exit 1; }
json_str() {
  local s
  s=$(printf '%s' "$1" | tr -d '\000-\010\013\014\016-\037')
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}; s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}
qgrep() { local d; d=$(cat); grep -q "$@" <<<"$d"; }

# ---------------------------------------------------------------- path safety (pure functions; tested)
# bad_vpath: a path the server sent (virtual, absolute, no '..', no control characters)
bad_vpath() {
  case "$1" in
    /*) ;;
    *) return 0 ;;
  esac
  case "$1" in *$'\n'*|*$'\r'*|*$'\t'*) return 0 ;; esac
  [[ $1 =~ [[:cntrl:]] ]] && return 0
  case "/$1/" in */../*|*/./*) return 0 ;; esac
  return 1
}

# under_root <root> <path>: both already resolved; 0 when path is root or below it
under_root() {
  local root=${1%/} p=$2
  [ -n "$root" ] || return 1
  [ "$p" = "$root" ] && return 0
  case "$p" in "$root"/*) return 0 ;; esac
  return 1
}

# vmap <virtual path> -> prints the real path inside the mounted image, or fails. Prints nothing on failure.
# Whole-fs image: / is the filesystem root. Partitioned: /pN/... maps into the pN mount; "/" itself is virtual.
# The result is realpath-resolved (symlinks followed ON PURPOSE here: a link that leads out of the mount
# is thereby caught) and must stay below the partition's real mount point.
vmap() {
  local v=$1 first rest i base real broot
  bad_vpath "$v" && return 1
  v=$(printf '%s' "$v" | sed 's#//*#/#g'); [ "$v" = / ] || v=${v%/}
  if [ "$WHOLE" = 1 ]; then
    base=${PART_MNT[0]:-}; rest=$v; [ "$rest" = / ] && rest=""
  else
    [ "$v" = / ] && return 1
    first=${v#/}; first=${first%%/*}
    rest=${v#/"$first"}
    base=""
    for i in "${!PART_NAMES[@]}"; do
      [ "${PART_NAMES[$i]}" = "$first" ] && [ -n "${PART_MNT[$i]}" ] && base=${PART_MNT[$i]}
    done
  fi
  [ -n "$base" ] || return 1
  broot=$(realpath -e -- "$base") || return 1
  real=$(realpath -e -- "$base$rest") || return 1
  under_root "$broot" "$real" || return 1
  printf '%s' "$real"
}

# ---------------------------------------------------------------- cleanup (always)
session_cleanup() {
  [ "$CLEAN_DONE" = 1 ] && return 0
  CLEAN_DONE=1
  [ -n "$POLL_PID" ] && kill "$POLL_PID" 2>/dev/null
  if [ -n "$CHILD" ]; then pkill -TERM -P "$CHILD" 2>/dev/null; kill "$CHILD" 2>/dev/null; wait "$CHILD" 2>/dev/null; CHILD=""; fi
  local i m
  for (( i=${#MOUNTED[@]}-1; i>=0; i-- )); do
    m=${MOUNTED[$i]}
    umount "$m" >/dev/null 2>&1 || umount -l "$m" >/dev/null 2>&1 || true
  done
  MOUNTED=()
  if [ -n "$LOOP" ]; then losetup -d "$LOOP" >/dev/null 2>&1 || true; LOOP=""; fi
  if [ -n "$NBD" ]; then qemu-nbd -d "$NBD" >/dev/null 2>&1 || true; NBD=""; fi
  [ -n "$IMG" ] && rm -f -- "$IMG"
  [ -n "$MROOT" ] && rmdir "$MROOT"/* "$MROOT" 2>/dev/null
  [ -n "$TMPD" ] && rm -rf -- "$TMPD"
  IMG=""; TMPD=""
}

# ---------------------------------------------------------------- HTTP
http_get() { curl -fsS --retry 3 --max-time 60 -H "X-Backup-Token: $TOKEN" "$1"; }
http_download() { if command -v curl >/dev/null; then curl -fsSL --retry 3 -o "$2" "$1"; else wget -qO "$2" "$1"; fi; }
post_json() { # json
  [ -n "${W:-}" ] || return 0
  printf '%s' "$1" > "$W/post.json"
  curl -fsS --retry 3 --max-time 60 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" \
    --data-binary @"$W/post.json" "$API/backup/agent/image/report/" >/dev/null
}
status_post() { post_json "{\"phase\":\"status\",\"status\":$(json_str "$1"),\"message\":$(json_str "${2:-}")}" || true; }

on_exit() {
  local rc=$?
  trap - EXIT TERM INT HUP
  session_cleanup
  [ -n "${W:-}" ] && [ -e "$W/cancel.flag" ] && RESULT_STATUS=cancelled
  if [ -n "${TOKEN:-}" ] && [ -n "${W:-}" ]; then
    python3 - "$RESULT_STATUS" "$RESULT_MSG" "$LOG" > "$W/done.json" <<'PY'
import json, sys
st, msg, logf = sys.argv[1:4]
try:
    log = open(logf, errors="replace").read()[-30000:]
except OSError:
    log = ""
print(json.dumps({"phase": "done", "status": st, "message": msg[:1500], "log": log}))
PY
    curl -fsS --retry 3 --max-time 60 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" \
      --data-binary @"$W/done.json" "$API/backup/agent/image/report/" >/dev/null 2>&1 || true
    rm -rf -- "$W"
  fi
  exit "$rc"
}

# ---------------------------------------------------------------- space check (pure arithmetic; tested)
# space_verdict <image_bytes> <avail_bytes> <min_free_pct> <fs_total_bytes> <quota_gb> <in_use_bytes>
# prints "ok <required>" or "refused: <why>"; returns 0/1
space_verdict() {
  python3 - "$@" <<'PY'
import sys
size, avail, pct, total, quota_gb, in_use = (int(x) for x in sys.argv[1:7])
need = -(-size * 11 // 10)                       # ceil(size * 1.1)
reserve = total * pct // 100
GiB = 1 << 30
if need > avail - reserve:
    print("refused: needs %.1f GiB (image %.1f GiB x 1.1) but the scratch folder has %.1f GiB free after keeping %d%% (%.1f GiB) in reserve"
          % (need / GiB, size / GiB, max(0, avail - reserve) / GiB, pct, reserve / GiB)); sys.exit(1)
if in_use + need > quota_gb * GiB:
    print("refused: scratch quota %d GB: %.1f GiB already in use by other sessions/validations + %.1f GiB needed"
          % (quota_gb, in_use / GiB, need / GiB)); sys.exit(1)
print("ok %d" % need)
PY
}

# ---------------------------------------------------------------- listing (JSON shaped like `restic ls`)
# list_dir <real dir> <virtual dir> ; prints a JSON array of {name,path,type,size,mtime}. Symlinks are listed, never followed.
list_dir() {
  find "$1" -mindepth 1 -maxdepth 1 -printf '%y\t%s\t%T@\t%f\0' 2>/dev/null | python3 -c '
import sys, json, datetime
vdir = sys.argv[1]
T = {"f": "file", "d": "dir", "l": "symlink", "b": "dev", "c": "chardev", "p": "fifo", "s": "socket"}
out = []
for rec in sys.stdin.buffer.read().split(b"\0"):
    if not rec:
        continue
    parts = rec.split(b"\t", 3)
    if len(parts) != 4:
        continue
    y, size, mt, name = parts
    name = name.decode("utf-8", "replace")
    try:
        when = datetime.datetime.fromtimestamp(float(mt), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        when = ""
    out.append({"name": name, "path": (vdir.rstrip("/") + "/" + name), "type": T.get(y.decode(), "irregular"),
                "size": int(size) if size.isdigit() else 0, "mtime": when})
out.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
print(json.dumps(out))
' "$2"
}

list_virtual_root() { # partitions as folders
  local i out="" sep=""
  for i in "${!PART_NAMES[@]}"; do
    [ -n "${PART_MNT[$i]}" ] || continue
    out+="$sep{\"name\":\"${PART_NAMES[$i]}\",\"path\":\"/${PART_NAMES[$i]}\",\"type\":\"dir\",\"size\":0,\"mtime\":\"\"}"
    sep=","
  done
  printf '[%s]' "$out"
}

# ---------------------------------------------------------------- partitions + mounts
# mount_opts <fstype> -> prints the mount invocation words (type + options), or fails for an unsupported fs
fs_mount_args() {
  case "$1" in
    ext4) echo "-t ext4 -o ro,noload,nodev,nosuid,noexec" ;;
    ext3) echo "-t ext3 -o ro,noload,nodev,nosuid,noexec" ;;
    ext2) echo "-t ext2 -o ro,nodev,nosuid,noexec" ;;
    xfs) echo "-t xfs -o ro,norecovery,nouuid,nodev,nosuid,noexec" ;;
    vfat) echo "-t vfat -o ro,nodev,nosuid,noexec" ;;
    *) return 1 ;;
  esac
}

mount_one() { # dev fstype name -> sets PART_MNT[...] ; prints the not-browsable note on failure
  local dev=$1 fs=$2 name=$3 mp="$MROOT/$3" args
  mkdir -p -- "$mp" || return 1
  case "$fs" in
    ntfs)
      if command -v ntfs-3g >/dev/null && ntfs-3g -o ro,nodev,nosuid,noexec "$dev" "$mp" >>"$LOG" 2>&1; then MOUNTED+=("$mp"); return 0; fi
      if mount -t ntfs3 -o ro,nodev,nosuid,noexec "$dev" "$mp" >>"$LOG" 2>&1; then MOUNTED+=("$mp"); return 0; fi
      NOTE="NTFS volume could not be mounted read-only (ntfs-3g and ntfs3 both failed; hibernated or damaged?)"
      return 1 ;;
    crypto_LUKS|LVM2_member|bitlocker|BitLocker)
      NOTE="encrypted or LVM inside the image: not browsable"; return 1 ;;
    "") NOTE="no recognisable filesystem (reserved or unused partition)"; return 1 ;;
    swap|linux_raid_member|zfs_member) NOTE="$fs: not browsable"; return 1 ;;
  esac
  if ! args=$(fs_mount_args "$fs"); then NOTE="$fs: filesystem not supported for browsing"; return 1; fi
  # shellcheck disable=SC2086
  if mount $args "$dev" "$mp" >>"$LOG" 2>&1; then MOUNTED+=("$mp"); return 0; fi
  NOTE="$fs could not be mounted read-only"
  return 1
}

fs_of() { blkid -p -o value -s TYPE "$1" 2>/dev/null | head -n 1; }

# attach + identify + mount; fills PART_*; PARTS_JSON for the server
PARTS_JSON="[]"
attach_and_mount() {
  local dev=$1 kind=$2 pn pdev fs n size any=0 table json="" sep=""
  MROOT="$TMPD/m"; mkdir -p "$MROOT"
  table=$(blkid -p -o value -s PTTYPE "$dev" 2>/dev/null | head -n 1)
  if [ -z "$table" ]; then
    # one bare filesystem (a Linux LV image) -> the filesystem root is /
    WHOLE=1; fs=$(fs_of "$dev"); NOTE=""
    PART_NAMES=(fs); PART_FS=("$fs"); PART_MNT=("")
    if mount_one "$dev" "$fs" fs; then PART_MNT=("$MROOT/fs"); any=1; fi
    size=$(blockdev --getsize64 "$dev" 2>/dev/null || echo 0)
    json="{\"name\":\"\",\"fstype\":$(json_str "${fs:-unknown}"),\"size\":$size,\"browsable\":$([ $any = 1 ] && echo true || echo false),\"note\":$(json_str "${NOTE:-}")}"
  else
    udevadm settle --timeout=20 >/dev/null 2>&1 || true
    if [ "$kind" = nbd ]; then
      { partprobe "$dev" || blockdev --rereadpt "$dev"; } >/dev/null 2>&1 || true
      udevadm settle --timeout=20 >/dev/null 2>&1 || true
    fi
    for pdev in $(lsblk -nrpo NAME,TYPE "$dev" 2>/dev/null | awk '$2=="part"{print $1}'); do
      pn=${pdev##*[!0-9]}
      [[ $pn =~ ^[0-9]+$ ]] || continue
      fs=$(fs_of "$pdev"); NOTE=""; n="p$pn"
      size=$(blockdev --getsize64 "$pdev" 2>/dev/null || echo 0)
      PART_NAMES+=("$n"); PART_FS+=("$fs")
      if mount_one "$pdev" "$fs" "$n"; then
        PART_MNT+=("$MROOT/$n"); any=1
        json+="$sep{\"name\":\"$n\",\"fstype\":$(json_str "$fs"),\"size\":$size,\"browsable\":true,\"note\":\"\"}"
      else
        PART_MNT+=("")
        json+="$sep{\"name\":\"$n\",\"fstype\":$(json_str "${fs:-unknown}"),\"size\":$size,\"browsable\":false,\"note\":$(json_str "$NOTE")}"
      fi
      sep=","
    done
  fi
  PARTS_JSON="[$json]"
  [ $any = 1 ]
}

# ---------------------------------------------------------------- scratch + free space
scratch_ok() { # dir
  case "$1" in
    /|/boot|/boot/*|/etc|/etc/*|/usr|/usr/*|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*|/bin|/sbin|/lib|/root) return 1 ;;
    /*) return 0 ;;
    *) return 1 ;;
  esac
}

# sweep leftovers of an earlier session that died without its trap (kill -9, power loss): only dirs whose pid file
# names a process that no longer exists; loops on files inside them are detached first
sweep_stale() {
  local d pid l
  for d in "$SCRATCH"/imount-*; do
    [ -d "$d" ] || continue
    pid=$(cat "$d/pid" 2>/dev/null)
    [[ $pid =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null && continue
    for l in $(losetup -j "$d/image" -O NAME -n 2>/dev/null); do losetup -d "$l" 2>/dev/null; done
    umount -l "$d"/m/* 2>/dev/null
    rm -rf -- "$d"
    log "removed a stale session folder $d"
  done
}

# ---------------------------------------------------------------- main
main() {
  if [ -z "${RMMI_NS:-}" ]; then   # hard cap and a private mount namespace: if everything dies, so do the mounts
    [ -r "$0" ] || { echo "cannot re-execute $0"; exit 2; }
    exec env RMMI_NS=1 timeout --signal=TERM --kill-after=300 "$(( ${RMMI_CAP_SECONDS:-14700} ))" unshare -m --propagation private bash "$0" "$@"
  fi
  set -u -o pipefail
  API="${RMM_BACKUP_API:-}"; TOKEN="${RMM_BACKUP_TOKEN:-}"
  { [ -n "$API" ] && [ -n "$TOKEN" ]; } || { echo "RMM_BACKUP_API / RMM_BACKUP_TOKEN not set"; exit 2; }
  [ "$(id -u)" = 0 ] || { echo "must run as root on the Proxmox host"; exit 2; }
  umask 077
  BASE=/var/lib/rmm-validate; BIN="$BASE/bin"
  mkdir -p "$BIN" "$BASE/cache" "$BASE/work" && chmod 700 "$BASE"
  W="$BASE/work/imount-$$"; mkdir -p "$W"; LOG="$W/run.log"; : > "$LOG"
  trap on_exit EXIT
  trap 'exit 143' TERM INT HUP

  DOC=$(http_get "$API/backup/agent/image/job/?as=env" 2>>"$LOG") || die "could not fetch the session from $API (expired token or API error)"
  while IFS= read -r line; do
    k=${line%%=*}; v=${line#*=}
    [[ $k =~ ^[A-Z0-9_]+$ ]] || continue
    printf -v "J_$k" '%s' "$(printf '%s' "$v" | base64 -d)"
  done <<< "$DOC"
  unset DOC
  # cancel poller (Stop button, expiry): runs through the dump too, where the serving loop is not running yet
  MAIN_PID=$$
  (
    trap 'exit 0' TERM
    while :; do
      sleep 5 & wait $!
      if http_get "$API/backup/agent/image/cancel/" 2>/dev/null | grep -q '"cancel": *true'; then
        : > "$W/cancel.flag"; kill -TERM "$MAIN_PID" 2>/dev/null; break
      fi
    done
  ) >/dev/null 2>&1 &
  POLL_PID=$!
  [ "${J_MODE:-}" = imount ] || die "the document is not an image session"
  [[ ${J_RUN_ID:-} =~ ^[0-9]+$ ]] || die "bad session id"
  [[ ${J_SNAPSHOT_ID:-} =~ ^[0-9a-f]{64}$ ]] || die "the document has no full snapshot id"
  IMGPATH=${J_IMAGE_PATH:-}
  bad_vpath "$IMGPATH" && die "bad image path"
  case "${IMGPATH,,}" in *.img) KIND=img ;; *.vhdx) KIND=vhdx ;; *) die "the image must be a .img or .vhdx file" ;; esac
  SCRATCH=${J_SCRATCH_DIR:-}; scratch_ok "$SCRATCH" || die "bad scratch directory '$SCRATCH'"
  for t in python3 losetup blkid find realpath dd unshare curl lsblk; do command -v "$t" >/dev/null || die "missing tool on the Proxmox host: $t"; done
  [ "$KIND" = vhdx ] && { command -v qemu-nbd >/dev/null || die "a .vhdx needs qemu-nbd on the Proxmox host (apt install qemu-utils)"; }
  log "image session $J_RUN_ID: ${J_SNAPSHOT_ID:0:8} $IMGPATH"
  status_post mounting "preparing"

  # ---- restic (pinned + verified, same as the backup runner)
  case "$(uname -m)" in x86_64|amd64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) die "unsupported CPU $(uname -m)" ;; esac
  verify() { local got; got=$(sha256sum "$1" | cut -d' ' -f1); [ "$got" = "$2" ] || { log "checksum mismatch for $1"; return 1; }; }
  RESTIC="$BIN/restic-$J_RESTIC_VERSION"
  if [ ! -x "$RESTIC" ]; then
    log "installing restic $J_RESTIC_VERSION"
    sha_var="J_SHA_RESTIC_LINUX_$(echo "$ARCH" | tr a-z A-Z)"; tmp="$W/restic.bz2"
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
  join_path() { local out="" p; for p in "$@"; do p=${p#/}; p=${p%/}; [ -n "$p" ] && out="${out:+$out/}$p"; done; printf '%s' "$out"; }
  export RESTIC_PASSWORD="$J_REPO_PASSWORD" RESTIC_CACHE_DIR="$BASE/cache"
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
      NFS_MNT="$BASE/mnt/nfs-imount-$$"; mkdir -p "$NFS_MNT"; MOUNTED+=("$NFS_MNT")
      mount -t nfs -o ro,soft,timeo=600,retrans=3 "$J_D_HOST:/${J_D_SHARE#/}" "$NFS_MNT" >>"$LOG" 2>&1 || die "NFS mount failed"
      export RESTIC_REPOSITORY="$NFS_MNT/$(join_path "$J_D_PATH" "$J_REPO_PATH")" ;;
    local) export RESTIC_REPOSITORY="/$(join_path "$J_D_PATH" "$J_REPO_PATH")" ;;
    *) die "unknown location type '$J_D_PROVIDER'" ;;
  esac
  unset J_D_SECRET J_REPO_PASSWORD
  r() { "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} "$@"; }
  r cat config >/dev/null 2>>"$LOG" || die "cannot open the repository (nothing was changed)"
  r snapshots --json --no-lock "$J_SNAPSHOT_ID" 2>>"$LOG" | python3 -c '
import json,sys
d=json.load(sys.stdin)
sys.exit(0 if d and "image" in (d[0].get("tags") or []) else 1)' || die "snapshot ${J_SNAPSHOT_ID:0:8} was not found or is not tagged image"

  # ---- 1. space check
  size=$(r ls --json --no-lock "$J_SNAPSHOT_ID" -- "$IMGPATH" 2>>"$LOG" | python3 -c '
import json,sys
p=sys.argv[1]
for line in sys.stdin:
    try: d=json.loads(line)
    except ValueError: continue
    if d.get("type")=="file" and d.get("path")==p:
        print(int(d.get("size") or 0)); break' "$IMGPATH")
  [[ ${size:-} =~ ^[0-9]+$ ]] && [ "$size" -gt 0 ] || die "$IMGPATH is not a file in snapshot ${J_SNAPSHOT_ID:0:8}"
  mkdir -p "$SCRATCH" && chmod 700 "$SCRATCH" || die "cannot create $SCRATCH"
  sweep_stale
  read -r avail total < <(df -B1 --output=avail,size "$SCRATCH" | awk 'NR==2{print $1, $2}')
  verdict=$(space_verdict "$size" "${avail:-0}" "${J_MIN_FREE_PCT:-25}" "${total:-0}" "${J_SCRATCH_QUOTA_GB:-0}" "${J_SCRATCH_IN_USE_BYTES:-0}") \
    || die "${verdict:-space check failed}"
  NEED=${verdict#ok }
  log "image $IMGPATH is $size bytes; $NEED bytes reserved"
  post_json "{\"phase\":\"status\",\"status\":\"mounting\",\"message\":\"dumping the image from the repository\",\"scratch_bytes\":$NEED}" || true

  # ---- 2. dump to a sparse temp file in a private dir the trap always removes
  TMPD=$(mktemp -d "$SCRATCH/imount-XXXXXX") || die "cannot create a temp dir in $SCRATCH"
  chmod 700 "$TMPD"; echo $$ > "$TMPD/pid"
  IMG="$TMPD/image"; : > "$IMG"; chmod 600 "$IMG"
  ( set -o pipefail; r dump --no-lock "$J_SNAPSHOT_ID" "$IMGPATH" 2>>"$LOG" | dd of="$IMG" bs=4M conv=sparse iflag=fullblock status=none 2>>"$LOG" ) &
  CHILD=$!; wait "$CHILD"; rc=$?; CHILD=""
  [ $rc -eq 0 ] || die "restic dump of the image failed (exit $rc); the temp image was removed"
  [ "$(stat -c %s "$IMG")" -ge "$size" ] || die "the dumped image is shorter than the snapshot says"

  # ---- 3. attach read-only
  if [ "$KIND" = img ]; then
    LOOP=$(losetup -r -fP --show -- "$IMG") || die "could not attach the image read-only (losetup)"
    DEV=$LOOP; DK=loop
  else
    [ -e /sys/block/nbd0 ] || modprobe nbd max_part=16 >>"$LOG" 2>&1 || die "the nbd kernel module is not available"
    exec 7>/run/rmm-imount-nbd.lock; flock 7
    for c in /sys/block/nbd[0-9]*; do
      [ -e "$c/pid" ] && continue
      NBD="/dev/${c##*/}"
      qemu-nbd -r -f vhdx --connect="$NBD" -- "$IMG" >>"$LOG" 2>&1 && break
      NBD=""
    done
    flock -u 7; exec 7>&-
    [ -n "$NBD" ] || die "no free /dev/nbdN or qemu-nbd could not open the VHDX"
    for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(blockdev --getsize64 "$NBD" 2>/dev/null || echo 0)" -gt 0 ] && break; sleep 1; done
    DEV=$NBD; DK=nbd
  fi

  # ---- 4. identify + mount (read-only, private namespace)
  attach_and_mount "$DEV" "$DK" || { post_json "{\"phase\":\"ready\",\"ok\":false,\"parts\":$PARTS_JSON,\"scratch_bytes\":$NEED}" || true; die "nothing in this image can be browsed (encrypted, LVM inside the image, or an unsupported filesystem)"; }
  post_json "{\"phase\":\"ready\",\"ok\":true,\"parts\":$PARTS_JSON,\"scratch_bytes\":$NEED,\"mount_point\":$(json_str "$MROOT")}" || die "could not report the session as ready"
  log "ready: $PARTS_JSON"
  RESULT_STATUS=ok; RESULT_MSG="session ended"
  serve_loop
  exit 0
}

# ---------------------------------------------------------------- serving
decode_b64() { printf '%s' "$1" | base64 -d 2>/dev/null; }

do_browse() { # id vpath
  local id=$1 v=$2 real out
  if bad_vpath "$v"; then post_json "{\"phase\":\"listing\",\"id\":$id,\"ok\":false,\"error\":\"bad path\"}" || true; return; fi
  v=$(printf '%s' "$v" | sed 's#//*#/#g'); [ "$v" = / ] || v=${v%/}
  if [ "$WHOLE" != 1 ] && [ "$v" = / ]; then out=$(list_virtual_root)
  else
    if ! real=$(vmap "$v") || [ ! -d "$real" ]; then
      post_json "{\"phase\":\"listing\",\"id\":$id,\"ok\":false,\"error\":\"not a folder inside the image (or it leaves the image)\"}" || true; return
    fi
    out=$(list_dir "$real" "$v") || out="[]"
  fi
  printf '{"phase":"listing","id":%s,"ok":true,"entries":%s}' "$id" "$out" > "$W/listing.json"
  curl -fsS --retry 3 --max-time 120 -H "X-Backup-Token: $TOKEN" -H "Content-Type: application/json" \
    --data-binary @"$W/listing.json" "$API/backup/agent/image/report/" >/dev/null || log "could not post listing $id"
}

# extract <restore_id> <newline separated virtual paths>: copy the paths out of the mounted image into
# $SCRATCH/rmm-extract/r<id>/<virtual path> and put that into the repository as ONE snapshot (tag rmm-extract)
do_extract() {
  local rid=$1 paths=$2 ex real p rel fs i need free total sid rc part
  ex="$SCRATCH/rmm-extract/r$rid"
  fail() { post_json "{\"phase\":\"extract\",\"restore_id\":$rid,\"ok\":false,\"error\":$(json_str "$1")}" || true; rm -rf -- "$ex"; log "extract $rid: $1"; }
  rm -rf -- "$ex"; mkdir -p -- "$ex" && chmod 700 "$ex" || { fail "cannot create the extract folder"; return; }
  need=0
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    [ "$p" = / ] && { fail "refusing to extract the whole image"; return; }
    real=$(vmap "$p") || { fail "path not inside the image: $p"; return; }
    need=$(( need + $(du -sb -- "$real" 2>/dev/null | cut -f1) ))
  done <<< "$paths"
  read -r free total < <(df -B1 --output=avail,size "$SCRATCH" | awk 'NR==2{print $1, $2}')
  if [ "$need" -gt $(( free - total * ${J_MIN_FREE_PCT:-25} / 100 )) ]; then fail "the selection ($need bytes) does not fit the scratch space after the reserve"; return; fi
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    p=$(printf '%s' "$p" | sed 's#//*#/#g'); p=${p%/}
    real=$(vmap "$p") || { fail "path not inside the image: $p"; return; }
    part=""; fs=""
    if [ "$WHOLE" = 1 ]; then fs=${PART_FS[0]}; else part=${p#/}; part=${part%%/*}; for i in "${!PART_NAMES[@]}"; do [ "${PART_NAMES[$i]}" = "$part" ] && fs=${PART_FS[$i]}; done; fi
    mkdir -p -- "$ex$(dirname -- "$p")"
    # never dereference; NTFS/FAT carry data and timestamps only (no ACLs, owners, streams, xattrs)
    case "$fs" in
      ntfs|vfat) ( umask 022; cp -r --no-dereference --preserve=timestamps -- "$real" "$ex$p" ) 2>>"$LOG" || { fail "copy of $p failed"; return; } ;;
      *) cp -a --no-dereference -- "$real" "$ex$p" 2>>"$LOG" || { fail "copy of $p failed"; return; } ;;
    esac
  done <<< "$paths"
  r backup --json --host rmm-extract --tag rmm-extract --tag "restore-$rid" -- "$ex" > "$W/extract.json" 2>>"$LOG"; rc=$?
  rm -rf -- "$ex"
  [ $rc -eq 0 ] || { fail "restic backup of the extract failed (exit $rc)"; return; }
  sid=$(python3 -c '
import json,sys
sid=""
for line in open(sys.argv[1], errors="replace"):
    try: d=json.loads(line)
    except ValueError: continue
    if d.get("message_type")=="summary": sid=d.get("snapshot_id","")
print(sid)' "$W/extract.json")
  [[ $sid =~ ^[0-9a-f]{64}$ ]] || { fail "restic did not report the extract snapshot id"; return; }
  post_json "{\"phase\":\"extract\",\"restore_id\":$rid,\"ok\":true,\"snapshot_id\":\"$sid\",\"root\":$(json_str "$ex")}" || log "could not report extract $rid"
}

# forget one extract snapshot, only when it really is one (host rmm-extract + tag rmm-extract)
do_forget() { # restore_id snapshot_id
  local rid=$1 sid=$2
  [[ $sid =~ ^[0-9a-f]{64}$ ]] || return 0
  if r snapshots --json --no-lock "$sid" 2>>"$LOG" | python3 -c '
import json,sys
d=json.load(sys.stdin)
sys.exit(0 if d and d[0].get("hostname")=="rmm-extract" and "rmm-extract" in (d[0].get("tags") or []) and "rmm-backup" not in (d[0].get("tags") or []) else 1)'; then
    r forget "$sid" >>"$LOG" 2>&1 && log "forgot extract snapshot ${sid:0:8}"
  else
    log "not forgetting ${sid:0:8}: it is not an extract snapshot"
  fi
  post_json "{\"phase\":\"forgot\",\"restore_id\":$rid}" || true
}

serve_loop() {
  local resp fails=0 line kind a b
  while :; do
    if resp=$(http_get "$API/backup/agent/image/poll/" 2>>"$LOG"); then fails=0
    else fails=$((fails + 1)); [ $fails -ge 40 ] && { RESULT_STATUS=error; RESULT_MSG="the RMM API stopped answering"; return; }; sleep 5; continue; fi
    resp=$(printf '%s' "$resp" | python3 -c '
import json,sys,base64
try: d=json.load(sys.stdin)
except ValueError: print("WAIT"); sys.exit()
b=lambda s: base64.b64encode(s.encode()).decode()
if d.get("end"):
    print("END " + (d.get("why") or "ended")); sys.exit()
for x in d.get("browse", []):
    if isinstance(x.get("id"), int): print("BROWSE %d %s" % (x["id"], b(x.get("path") or "/")))
for x in d.get("extract", []):
    if isinstance(x.get("restore_id"), int): print("EXTRACT %d %s" % (x["restore_id"], b("\n".join(x.get("paths") or []))))
for x in d.get("forget", []):
    if isinstance(x.get("restore_id"), int) and isinstance(x.get("snapshot_id"), str): print("FORGET %d %s" % (x["restore_id"], x["snapshot_id"]))
print("WAIT")')
    while IFS= read -r line; do
      kind=${line%% *}; a=${line#* }
      case "$kind" in
        END) RESULT_MSG="session ended: ${a}"; case "$a" in cancelled*) RESULT_STATUS=cancelled ;; *) RESULT_STATUS=ok ;; esac; return ;;
        BROWSE) b=${a#* }; a=${a%% *}; do_browse "$a" "$(decode_b64 "$b")" ;;
        EXTRACT) b=${a#* }; a=${a%% *}; do_extract "$a" "$(decode_b64 "$b")" ;;
        FORGET) b=${a#* }; a=${a%% *}; do_forget "$a" "$b" ;;
      esac
    done <<< "$resp"
    sleep 3
  done
}

if [ -z "${RMMI_LIB_ONLY:-}" ]; then main "$@"; fi
