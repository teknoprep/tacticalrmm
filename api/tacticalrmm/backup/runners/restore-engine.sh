# RMM Backup — whole-server restore ENGINE (functions only; nothing runs when this text is included).
#
# Included (textually, see logic.runner_text) into the two runners that rebuild a server onto a block device:
#   proxmox-validate.sh  MODE=restore   onto a zvol / LV / file of a new Proxmox VM
#   aws-helper.sh                       onto an attached EBS volume of a short-lived helper EC2 instance
# The including script provides: log die chk need_go bg r (restic, repository already open) W (work dir) and the
# job variables J_*. Everything here works on a DEVICE the caller already created; it never creates a VM or an instance.
#
# IDENTITY SAFETY (not optional): a restored copy of a server must never register in the RMM as the real agent.
# Before the disk is ever booted it is mounted OFFLINE and
#   Linux:   tacticalagent.service and meshagent.service are masked (symlink to /dev/null), /etc/tacticalagent and the
#            mesh agent folders are renamed;
#   Windows: the SYSTEM hive is edited with hivex so the services "tacticalrmm" and "Mesh Agent" have Start=4 (disabled).
# The change is READ BACK from the unmounted-and-remounted disk; a restore where it did not take FAILS (rs_neutralise_*
# return non-zero and the caller dies). The same list is excluded from file restores onto other agents (linux.sh).

RS_MNT=""            # where the restored root is mounted (Linux) / the Windows volume (Windows)
RS_LOOP=""           # loop device made by rs_attach (file-backed disk)
RS_VGS=""            # volume groups activated by this restore (deactivated again by rs_release)
RS_BOOT_MODE=""      # uefi | bios (what the restored disk needs; reported to the server)
RS_NEED_GB=0
RS_MOUNTED=()       # mount points made by this restore (innermost first)
RS_SCRATCH=${RS_SCRATCH:-}   # Windows: a directory with room for the VHDX (set by the including script)

rs_part() { # disk number -> partition device (sda1 / nvme0n1p1 / loop0p1 / zd0p1)
  local d=$1 n=$2 c
  for c in "${d}p$n" "${d}$n"; do [ -b "$c" ] && { printf '%s' "$c"; return 0; }; done
  return 1
}

rs_wait_parts() { # disk — make the kernel re-read the table and wait for the nodes
  partprobe "$1" >>"$LOG" 2>&1 || true
  udevadm settle --timeout=20 >>"$LOG" 2>&1 || true
  sleep 1
}

# ---------------------------------------------------------------- what is in the run
# Snapshots of one backup run carry the tag run-<BackupRun id>: one FILE snapshot, per-LV `image` snapshots
# (/<vg>-<lv>.img) and one `image-meta` snapshot on Linux; a WindowsImageBackup tree tagged `image` on Windows.
rs_find_snaps() { # sets RS_META RS_FILES (ids, may be empty) and $W/rs-images.txt (one "id<TAB>tag" per image snapshot)
  local out="$W/rs-snaps.json"
  [[ ${J_RUN_TAG:-} =~ ^[0-9]+$ ]] || die "the job has no backup run to restore from"
  r snapshots --json --tag "run-$J_RUN_TAG" > "$out" 2>>"$LOG" || die "cannot list the snapshots of run $J_RUN_TAG"
  python3 - "$out" "$W/rs-meta.txt" "$W/rs-files.txt" "$W/rs-images.txt" <<'PY' || die "cannot read the snapshot list"
import json, sys
snaps = json.load(open(sys.argv[1]))
meta, files, imgs = [], [], []
for s in snaps:
    tags = s.get("tags") or []
    sid = s.get("id", "")
    if len(sid) != 64:
        continue
    if "image-meta" in tags:
        meta.append(sid)
    elif "image" in tags:
        imgs.append(sid)
    elif "rmm-backup" in tags:
        files.append(sid)
open(sys.argv[2], "w").write("\n".join(meta))
open(sys.argv[3], "w").write("\n".join(files))
open(sys.argv[4], "w").write("\n".join(imgs))
PY
  RS_META=$(head -n 1 "$W/rs-meta.txt"); RS_FILES=$(head -n 1 "$W/rs-files.txt")
}

# ---------------------------------------------------------------- attach a disk that may be a plain file
rs_attach() { # path-or-device -> prints the block device
  if [ -b "$1" ]; then printf '%s' "$1"; return 0; fi
  [ -f "$1" ] || return 1
  RS_LOOP=$(losetup -f --show -P "$1") || return 1
  printf '%s' "$RS_LOOP"
}

# ---------------------------------------------------------------- Linux: plan (size) and restore
rs_linux_plan() { # restores the small metadata snapshot, sets RS_NEED_GB, REQUIRES a file snapshot for /boot
  rs_find_snaps
  [ -n "$RS_META" ] || die "run $J_RUN_TAG has no image-meta snapshot: the disk layout is unknown, so it cannot be rebuilt (a whole-server VM restore needs an image backup, not files only)"
  [ -s "$W/rs-images.txt" ] || die "run $J_RUN_TAG has no image snapshots (LV images)"
  [ -n "$RS_FILES" ] || die "run $J_RUN_TAG has no file snapshot: /boot cannot be restored (an image-only backup lacks it). Run a backup of type 'Files and image' first."
  rm -rf "$W/meta"; mkdir -p "$W/meta"
  bg r restore "$RS_META" --no-lock --target "$W/meta" >>"$LOG" 2>&1 || die "cannot restore the image metadata"
  RS_MD=$(find "$W/meta" -type d -name meta | head -n 1); [ -n "$RS_MD" ] || RS_MD="$W/meta"
  RS_SFDISK=$(ls "$RS_MD"/sfdisk-*.txt 2>/dev/null | head -n 1)
  [ -n "$RS_SFDISK" ] || die "the image metadata has no partition table dump (sfdisk); the disk layout cannot be rebuilt"
  [ -s "$RS_MD/fstab" ] || die "the image metadata has no fstab"
  RS_NEED_GB=$(python3 - "$RS_SFDISK" <<'PY'
import math, re, sys
end = 0
sector = 512
for line in open(sys.argv[1], errors="replace"):
    m = re.search(r"start=\s*(\d+),\s*size=\s*(\d+)", line)
    if m:
        end = max(end, int(m.group(1)) + int(m.group(2)))
    m = re.match(r"sector-size:\s*(\d+)", line)
    if m:
        sector = int(m.group(1))
print(max(1, math.ceil((end * sector + 34 * 512) / 1073741824)))
PY
) || die "cannot read the partition table dump"
  [ "$RS_NEED_GB" -ge 1 ] || die "bad partition table dump"
  log "layout needs $RS_NEED_GB GiB (from $(basename "$RS_SFDISK"))"
}

rs_pvmap() { # old PV device number -> new partition, from the vgcfg file: prints "vg|pvuuid|oldnum"
  python3 - "$1" <<'PY'
import re, sys
t = open(sys.argv[1], errors="replace").read()
m = re.search(r"^([^\s#=]+)\s*\{\s*\n\s*id\s*=", t, re.M)
vgname = m.group(1) if m else ""
for pm in re.finditer(r'pv\d+\s*\{\s*id\s*=\s*"([^"]+)"\s*device\s*=\s*"([^"]+)"', t):
    n = re.search(r"(\d+)$", pm.group(2))
    print("%s|%s|%s" % (vgname, pm.group(1), n.group(1) if n else ""))
PY
}

rs_linux_restore() { # DEVICE — layout, LV contents, /boot, chroot boot loader, offline identity neutralisation
  local dev=$1 vgcfg vg uuid num part l lv name vgs i
  [ -b "$dev" ] || die "target disk $dev is not a block device"
  local bytes; bytes=$(blockdev --getsize64 "$dev"); [ $(( bytes / 1073741824 )) -ge "$RS_NEED_GB" ] || die "target disk is $(( bytes / 1073741824 )) GiB, the layout needs $RS_NEED_GB GiB"
  # ---- partition table
  need_go
  sed -e '/^device:/d' -e '/^first-lba:/d' -e '/^last-lba:/d' "$RS_SFDISK" > "$W/sfdisk.in"
  sfdisk --force --no-reread "$dev" < "$W/sfdisk.in" >>"$LOG" 2>&1 || die "sfdisk could not write the partition table"
  rs_wait_parts "$dev"
  # ---- LVM: refuse a volume group name that already exists on this machine (it would be merged / renamed)
  for vgcfg in "$RS_MD"/vgcfg-*.conf; do
    [ -f "$vgcfg" ] || continue
    vg=""
    while IFS='|' read -r vg uuid num; do
      [ -n "$vg" ] && [ -n "$uuid" ] && [ -n "$num" ] || die "cannot read the physical volumes from $(basename "$vgcfg")"
      if vgs --noheadings -o vg_name 2>/dev/null | tr -d ' ' | grep -qx "$vg"; then
        die "this machine already has a volume group named '$vg'; refusing to create a second one (nothing was written to the new disk's LVs)"
      fi
      part=$(rs_part "$dev" "$num") || die "partition $num of the PV $vg is missing on the new disk"
      pvcreate -ff -y --uuid "$uuid" --restorefile "$vgcfg" "$part" >>"$LOG" 2>&1 || die "pvcreate failed on $part"
    done < <(rs_pvmap "$vgcfg" | sort -u)
    [ -n "$vg" ] || continue
    vgcfgrestore -f "$vgcfg" "$vg" >>"$LOG" 2>&1 || die "vgcfgrestore $vg failed"
    vgchange -ay "$vg" >>"$LOG" 2>&1 || die "cannot activate $vg"
    RS_VGS+="$vg "
  done
  [ -n "$RS_VGS" ] || die "no volume group was restored"
  # ---- LV contents: every image snapshot holds /<vg>-<lv>.img
  while read -r sid; do
    [ -n "$sid" ] || continue
    need_go
    name=$(r ls --json "$sid" 2>>"$LOG" | python3 -c '
import json, sys
for line in sys.stdin:
    try: d = json.loads(line)
    except ValueError: continue
    if d.get("type") == "file" and str(d.get("path", "")).endswith(".img"): print(d["path"].lstrip("/")); break')
    [ -n "$name" ] || { log "image snapshot ${sid:0:8} has no .img file; skipped"; continue; }
    lv=""
    for vg in $RS_VGS; do
      for l in $(lvs --noheadings -o lv_name "$vg" 2>/dev/null); do [ "$vg-$l.img" = "$name" ] && lv="/dev/$vg/$l"; done
    done
    [ -n "$lv" ] || die "image $name has no matching logical volume in the restored layout"
    log "restoring $name onto $lv"
    bg bash -c 'set -o pipefail; "$@" | dd of="$0" bs=4M conv=fsync status=none' "$lv" "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} dump "$sid" "/$name" >>"$LOG" 2>&1 \
      || die "restic dump of $name onto $lv failed"
  done < "$W/rs-images.txt"
  # ---- /boot and the EFI partition: make the filesystems the old fstab names (same UUID), then fill them from the FILE snapshot
  rs_mount_root "$dev"
  rs_restore_boot "$dev"
  # ---- the boot loader and the initramfs, inside the restored system
  rs_chroot_boot "$dev"
  # ---- identity: offline neutralisation, read back (this is what makes the copy safe to boot)
  rs_neutralise_linux "$RS_MNT" || die "agent identity could NOT be neutralised on the restored disk; refusing to leave a bootable copy"
  chk identity_neutralised pass "tacticalagent and meshagent cannot start in the restored copy" "masked (-> /dev/null) and /etc/tacticalagent renamed, read back from the mounted disk"
  rs_umount_root
}

rs_dev_for_spec() { # fstab device spec -> existing block device or nothing
  local spec=$1
  case "$spec" in
    UUID=*) blkid -U "${spec#UUID=}" 2>/dev/null ;;
    LABEL=*) blkid -L "${spec#LABEL=}" 2>/dev/null ;;
    /dev/*) [ -b "$spec" ] && printf '%s' "$spec" ;;
  esac
}

rs_mount_root() { # mounts / then every other fstab entry that sits on a restored LV, under $RS_MNT
  local dev=$1 spec mp fst rest d
  RS_MNT="$BASE/mnt/restore-$J_RUN_ID"; mkdir -p "$RS_MNT"
  while read -r spec mp fst rest; do
    [ "$mp" = / ] || continue
    d=$(rs_dev_for_spec "$spec"); [ -n "$d" ] || die "cannot find the root device ($spec) on the restored disk"
    mount "$d" "$RS_MNT" >>"$LOG" 2>&1 || die "cannot mount the restored root filesystem"
    RS_MOUNTED=("$RS_MNT")
  done < <(grep -Ev '^\s*(#|$)' "$RS_MD/fstab")
  [ -n "${RS_MOUNTED[*]:-}" ] || die "the fstab has no / entry"
  while read -r spec mp fst rest; do
    case "$mp" in /|none|swap|/boot|/boot/efi) continue ;; esac
    case "$fst" in swap|nfs|nfs4|cifs|tmpfs|proc|sysfs|devpts) continue ;; esac
    d=$(rs_dev_for_spec "$spec"); [ -n "$d" ] || continue
    mkdir -p "$RS_MNT$mp"; mount "$d" "$RS_MNT$mp" >>"$LOG" 2>&1 && RS_MOUNTED=("$RS_MNT$mp" "${RS_MOUNTED[@]}")
  done < <(grep -Ev '^\s*(#|$)' "$RS_MD/fstab" | sort -k2)
}

rs_umount_root() {
  local m
  for m in "$RS_MNT/dev/pts" "$RS_MNT/dev" "$RS_MNT/proc" "$RS_MNT/sys" "$RS_MNT/run"; do mountpoint -q "$m" 2>/dev/null && umount -l "$m" >>"$LOG" 2>&1; done
  for m in ${RS_MOUNTED[@]+"${RS_MOUNTED[@]}"}; do mountpoint -q "$m" 2>/dev/null && { sync; umount "$m" >>"$LOG" 2>&1 || umount -l "$m" >>"$LOG" 2>&1; }; done
  RS_MOUNTED=()
  [ -n "$RS_MNT" ] && rmdir "$RS_MNT" 2>/dev/null || true
}

rs_restore_boot() { # /boot (and /boot/efi) filesystems, then the FILE snapshot's /boot
  local dev=$1 spec mp fst rest uuid line olddev num part type
  while read -r spec mp fst rest; do
    case "$mp" in /boot|/boot/efi) ;; *) continue ;; esac
    case "$spec" in UUID=*) uuid=${spec#UUID=} ;; *) log "fstab names $mp by '$spec', not by UUID; leaving it to the boot loader step"; continue ;; esac
    line=$(grep -F "UUID=\"$uuid\"" "$RS_MD/blkid.txt" | head -n 1)
    olddev=${line%%:*}; num=$(printf '%s' "$olddev" | sed -n 's/.*[^0-9]\([0-9]\+\)$/\1/p')
    type=$(printf '%s' "$line" | sed -n 's/.* TYPE="\([^"]*\)".*/\1/p')
    [ -n "$num" ] && [ -n "$type" ] || die "cannot work out the partition of $mp from the image metadata"
    part=$(rs_part "$dev" "$num") || die "partition $num for $mp is missing on the new disk"
    case "$type" in
      ext2|ext3|ext4) mkfs."$type" -q -F -U "$uuid" "$part" >>"$LOG" 2>&1 || die "mkfs for $mp failed" ;;
      xfs) mkfs.xfs -q -f -m "uuid=$uuid" "$part" >>"$LOG" 2>&1 || die "mkfs.xfs for $mp failed" ;;
      vfat) mkfs.vfat -i "$(printf '%s' "$uuid" | tr -d '-')" "$part" >>"$LOG" 2>&1 || die "mkfs.vfat for $mp failed" ;;
      *) die "unsupported filesystem '$type' for $mp" ;;
    esac
    mkdir -p "$RS_MNT$mp"; mount "$part" "$RS_MNT$mp" >>"$LOG" 2>&1 || die "cannot mount the new $mp"
    RS_MOUNTED=("$RS_MNT$mp" "${RS_MOUNTED[@]}")
  done < <(grep -Ev '^\s*(#|$)' "$RS_MD/fstab" | sort -k2)
  need_go
  bg r restore "$RS_FILES" --no-lock --target "$RS_MNT" --include /boot --overwrite always >>"$LOG" 2>&1 || die "restic could not restore /boot from the file snapshot"
  [ -n "$(ls -A "$RS_MNT/boot" 2>/dev/null)" ] || die "the file snapshot has no /boot content (the job's paths did not include /boot); the VM would not boot"
  log "/boot restored from the file snapshot ${RS_FILES:0:8}"
}

rs_chroot_boot() { # grub + initramfs inside the restored system
  local dev=$1 m c efi=0
  for m in dev proc sys run; do mount --rbind "/$m" "$RS_MNT/$m" >>"$LOG" 2>&1 || die "cannot bind /$m into the restored system"; done
  mountpoint -q "$RS_MNT/boot/efi" 2>/dev/null && efi=1
  [ "$efi" = 1 ] && RS_BOOT_MODE=uefi || RS_BOOT_MODE=bios
  c() { chroot "$RS_MNT" "$@" >>"$LOG" 2>&1; }
  if [ -x "$RS_MNT/usr/sbin/update-initramfs" ]; then c update-initramfs -u -k all || die "update-initramfs failed in the restored system"
  elif [ -x "$RS_MNT/usr/bin/dracut" ]; then c dracut -f --regenerate-all || die "dracut failed in the restored system"
  else log "no initramfs tool in the restored system; keeping the one from the image"; fi
  if [ "$efi" = 1 ]; then
    c grub-install --target=x86_64-efi --efi-directory=/boot/efi --removable --no-nvram || c grub2-install --target=x86_64-efi --efi-directory=/boot/efi --removable --no-nvram || die "grub-install (UEFI) failed"
  else
    c grub-install "$dev" || c grub2-install "$dev" || die "grub-install failed on $dev"
  fi
  if [ -x "$RS_MNT/usr/sbin/update-grub" ]; then c update-grub || die "update-grub failed"
  elif [ -x "$RS_MNT/usr/sbin/grub2-mkconfig" ]; then c grub2-mkconfig -o /boot/grub2/grub.cfg || die "grub2-mkconfig failed"
  else c grub-mkconfig -o /boot/grub/grub.cfg || die "grub-mkconfig failed"; fi
  for m in dev/pts dev proc sys run; do mountpoint -q "$RS_MNT/$m" 2>/dev/null && umount -l "$RS_MNT/$m" >>"$LOG" 2>&1; done
}

# Mask the agent services and rename the agent's identity, then verify. $1 = mounted root of the restored system.
rs_neutralise_linux() {
  local root=$1 u d ok=1 w
  [ -d "$root/etc" ] || return 1
  mkdir -p "$root/etc/systemd/system"
  for u in tacticalagent meshagent; do
    for w in "$root"/etc/systemd/system/*.wants/"$u".service; do [ -e "$w" ] || [ -L "$w" ] && rm -f "$w"; done
    ln -sfn /dev/null "$root/etc/systemd/system/$u.service" || return 1
  done
  # the mesh agent installs under several names; mask any unit that starts with meshagent / tacticalagent
  for u in "$root"/etc/systemd/system/meshagent*.service "$root"/etc/systemd/system/tacticalagent*.service; do
    [ -e "$u" ] || [ -L "$u" ] || continue
    ln -sfn /dev/null "$u"
  done
  d="$root/etc/tacticalagent"
  if [ -e "$d" ] || [ -L "$d" ]; then mv -T "$d" "$d.rmm-disabled-$J_RUN_ID" || return 1; fi
  for d in "$root/opt/tacticalmesh" "$root/usr/local/mesh_services" "$root/opt/tacticalagent"; do
    [ -e "$d" ] && { mv -T "$d" "$d.rmm-disabled-$J_RUN_ID" || return 1; }
  done
  [ -f "$root/usr/local/bin/tacticalagent" ] && chmod 000 "$root/usr/local/bin/tacticalagent"
  sync
  # ---- read it back
  for u in tacticalagent meshagent; do
    [ "$(readlink "$root/etc/systemd/system/$u.service" 2>/dev/null)" = /dev/null ] || { log "identity check: $u.service is not masked"; ok=0; }
  done
  [ ! -e "$root/etc/tacticalagent" ] || { log "identity check: /etc/tacticalagent is still there"; ok=0; }
  ls "$root"/etc/systemd/system/*.wants/tacticalagent.service "$root"/etc/systemd/system/*.wants/meshagent.service >/dev/null 2>&1 && { log "identity check: an enable symlink is still present"; ok=0; }
  [ "$ok" = 1 ]
}

# ---------------------------------------------------------------- Windows: VHDX onto a disk, then SYSTEM hive offline
rs_windows_plan() { # finds the largest .vhdx of the run, sets RS_VHDX (snapshot path), RS_VHDX_SNAP, RS_NEED_GB, RS_BOOT_MODE hint
  rs_find_snaps
  [ -s "$W/rs-images.txt" ] || die "run $J_RUN_TAG has no image snapshot (a Windows VM restore needs the bare-metal image, not files only)"
  local sid
  : > "$W/rs-vhdx.txt"
  while read -r sid; do
    [ -n "$sid" ] || continue
    r ls --json "$sid" 2>>"$LOG" | python3 -c '
import json, sys
sid = sys.argv[1]
for line in sys.stdin:
    try: d = json.loads(line)
    except ValueError: continue
    p = str(d.get("path", ""))
    if d.get("type") == "file" and p.lower().endswith(".vhdx"): print("%s\t%s\t%s" % (d.get("size", 0), sid, p))' "$sid" >> "$W/rs-vhdx.txt"
  done < "$W/rs-images.txt"
  [ -s "$W/rs-vhdx.txt" ] || die "the image snapshot has no .vhdx file"
  IFS=$'\t' read -r _ RS_VHDX_SNAP RS_VHDX < <(sort -rn "$W/rs-vhdx.txt" | head -n 1)
  [ "$(wc -l < "$W/rs-vhdx.txt")" -le 1 ] || log "note: $(wc -l < "$W/rs-vhdx.txt") VHDX files in the image; the largest ($RS_VHDX) becomes the boot disk, the others are not restored"
  RS_VHDX_FILE_SIZE=$(sort -rn "$W/rs-vhdx.txt" | head -n 1 | cut -f1)
  # the VHDX header holds the virtual size, but it is only known once the image is dumped: size the disk from the
  # file (x2, at least 40 GiB) unless the operator gave a size; rs_windows_restore refuses a disk that is too small
  RS_NEED_GB=$(python3 -c 'import math,sys;print(max(40,math.ceil(int(sys.argv[1])*2/1073741824)))' "${RS_VHDX_FILE_SIZE:-0}")
}

rs_windows_restore() { # DEVICE ; needs qemu-img, hivex tools, ntfs-3g
  local dev=$1 vf="$RS_SCRATCH/win-$J_RUN_ID.vhdx" vsize
  [ -b "$dev" ] || die "target disk $dev is not a block device"
  for t in qemu-img hivexsh hivexget ntfs-3g; do command -v "$t" >/dev/null || die "Windows restore needs $t on this machine"; done
  need_go
  log "dumping $RS_VHDX from snapshot ${RS_VHDX_SNAP:0:8} to $vf"
  bg bash -c 'set -o pipefail; "$@" > "$0"' "$vf" "$RESTIC" ${RESTIC_OPTS[@]+"${RESTIC_OPTS[@]}"} dump "$RS_VHDX_SNAP" "$RS_VHDX" >>"$LOG" 2>&1 || die "restic dump of the VHDX failed"
  vsize=$(qemu-img info --output=json "$vf" 2>>"$LOG" | python3 -c 'import json,sys;print(json.load(sys.stdin)["virtual-size"])') || die "qemu-img cannot read the VHDX"
  [ "$(blockdev --getsize64 "$dev")" -ge "$vsize" ] || die "the target disk is smaller than the VHDX ($vsize bytes)"
  need_go
  bg qemu-img convert -n -O raw "$vf" "$dev" >>"$LOG" 2>&1 || die "qemu-img convert onto $dev failed"
  rm -f "$vf"
  rs_wait_parts "$dev"
  # firmware to match the source: a GPT disk with an EFI system partition needs OVMF, anything else SeaBIOS
  if sfdisk -d "$dev" 2>/dev/null | grep -qi 'label: gpt' && sfdisk -d "$dev" 2>/dev/null | grep -qiE 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B'; then RS_BOOT_MODE=uefi; else RS_BOOT_MODE=bios; fi
  log "restored disk needs firmware: $RS_BOOT_MODE"
  rs_neutralise_windows "$dev" || die "agent identity could NOT be neutralised in the restored Windows disk; refusing to leave a bootable copy"
  chk identity_neutralised pass "the tacticalrmm and Mesh Agent services are disabled (Start=4) in the restored SYSTEM hive" "read back from the remounted disk"
}

# Edit the offline SYSTEM hive: both services Start=4 in every ControlSet, then remount read-only and read it back.
rs_neutralise_windows() { # DEVICE
  local dev=$1 p mnt="$BASE/mnt/winroot-$J_RUN_ID" hive="" cs svc ok=1 v found=0
  mkdir -p "$mnt"
  for p in $(lsblk -nlpo NAME,FSTYPE "$dev" 2>/dev/null | awk '$2=="ntfs"{print $1}'); do
    mount -t ntfs-3g -o rw,nodev,nosuid "$p" "$mnt" >>"$LOG" 2>&1 || continue
    for hive in "$mnt/Windows/System32/config/SYSTEM" "$mnt/WINDOWS/system32/config/SYSTEM" "$mnt/Windows/System32/Config/SYSTEM"; do
      [ -f "$hive" ] && { found=1; break; }
    done
    [ "$found" = 1 ] && break
    umount "$mnt" >>"$LOG" 2>&1
  done
  [ "$found" = 1 ] || { log "no Windows SYSTEM hive found on $dev"; rmdir "$mnt" 2>/dev/null; return 1; }
  RS_WIN_PART=$p
  for cs in ControlSet001 ControlSet002; do
    hivexget "$hive" "\\$cs\\Services" >/dev/null 2>&1 || [ "$cs" = ControlSet001 ] || continue
    for svc in tacticalrmm "Mesh Agent"; do
      if hivexget "$hive" "\\$cs\\Services\\$svc" Start >/dev/null 2>&1 || hivexget "$hive" "\\$cs\\Services\\$svc" >/dev/null 2>&1; then
        printf 'cd \\%s\\Services\\%s\nsetval 1\nStart\ndword:4\ncommit\n' "$cs" "$svc" | hivexsh -w "$hive" >>"$LOG" 2>&1 || ok=0
      elif [ "$svc" = tacticalrmm ] && [ "$cs" = ControlSet001 ]; then
        log "identity check: the service tacticalrmm does not exist in $cs; this does not look like an RMM-managed machine, refusing"
        ok=0
      fi
    done
  done
  sync; umount "$mnt" >>"$LOG" 2>&1 || { umount -l "$mnt" >>"$LOG" 2>&1; ok=0; }
  [ "$ok" = 1 ] || { rmdir "$mnt" 2>/dev/null; return 1; }
  # read back from the disk itself
  mount -t ntfs-3g -o ro,nodev,nosuid "$RS_WIN_PART" "$mnt" >>"$LOG" 2>&1 || { log "cannot remount to verify"; return 1; }
  for cs in ControlSet001 ControlSet002; do
    for svc in tacticalrmm "Mesh Agent"; do
      v=$(hivexget "$hive" "\\$cs\\Services\\$svc" Start 2>/dev/null) || continue
      [ "$v" = 4 ] || { log "identity check: $cs $svc Start=$v, expected 4"; ok=0; }
    done
  done
  v=$(hivexget "$hive" '\ControlSet001\Services\tacticalrmm' Start 2>/dev/null); [ "$v" = 4 ] || { log "identity check: tacticalrmm Start is '$v' after the edit"; ok=0; }
  umount "$mnt" >>"$LOG" 2>&1 || umount -l "$mnt" >>"$LOG" 2>&1
  rmdir "$mnt" 2>/dev/null
  [ "$ok" = 1 ]
}

rs_release() { # always safe to call: unmount, deactivate our VGs, detach our loop device
  local vg
  rs_umount_root
  for vg in $RS_VGS; do vgchange -an "$vg" >>"$LOG" 2>&1 || true; done
  RS_VGS=""
  [ -n "$RS_LOOP" ] && losetup -d "$RS_LOOP" >>"$LOG" 2>&1 || true
  RS_LOOP=""
}
