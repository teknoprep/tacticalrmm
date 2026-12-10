# ---- whole-server restore flow (MODE=restore). Included into proxmox-validate.sh AFTER the repository is open.
# Everything above (log, chk, die, bg, need_go, r, RESTIC, ensure_isolation, ...) and restore-engine.sh is in scope.
if [ "$MODE" = restore ]; then
  need_go
  J_OS=${J_OS:-linux}; case "$J_OS" in linux|windows) ;; *) die "bad os" ;; esac
  [[ ${J_RESTORE_ID:-} =~ ^[0-9]+$ ]] || die "the job document has no restore id"
  [[ ${J_RUN_TAG:-} =~ ^[0-9]+$ ]] || die "the job document has no backup run"
  [[ ${J_RESTORE_VMID_MIN:-} =~ ^[0-9]+$ && ${J_RESTORE_VMID_MAX:-} =~ ^[0-9]+$ ]] || die "bad restore vmid range"
  [ "$J_RESTORE_VMID_MIN" -ge 100 ] && [ "$J_RESTORE_VMID_MIN" -le "$J_RESTORE_VMID_MAX" ] || die "bad restore vmid range"
  case "$ISO_MODE" in rule|no-network) ;; *) die "a restored copy is never run with isolation '$ISO_MODE'" ;; esac
  for t in sfdisk partprobe blockdev losetup udevadm; do command -v "$t" >/dev/null || die "missing tool on the Proxmox host: $t"; done
  if [ "$J_OS" = linux ]; then
    for t in pvcreate vgcfgrestore vgchange lvs mkfs.ext4 chroot blkid; do command -v "$t" >/dev/null || die "Linux restore needs $t on the Proxmox host"; done
  fi
  RS_SCRATCH="${J_SCRATCH_DIR:-/var/lib/rmmv-scratch}/restore-$J_RESTORE_ID"; mkdir -p "$RS_SCRATCH" && chmod 700 "$RS_SCRATCH"

  # ---- plan: what disk does this server need?
  if [ "$J_OS" = windows ]; then rs_windows_plan; else rs_linux_plan; fi
  GB=$RS_NEED_GB
  if [ "${J_DISK_GB:-0}" -gt 0 ] 2>/dev/null; then
    [ "$J_DISK_GB" -ge "$GB" ] || die "refused: the disk size $J_DISK_GB GiB is below the $GB GiB this image needs"
    GB=$J_DISK_GB
  fi
  # ---- quota and free space BEFORE anything is allocated or written
  [ "$GB" -le "${J_DISK_QUOTA_GB:-$GB}" ] || die "refused: the restore needs $GB GiB, above the host disk quota of ${J_DISK_QUOTA_GB} GiB"
  read -r _ _ _ ptotal _ pavail _ < <(pvesm status --storage "$J_STORAGE" 2>/dev/null | awk 'NR==2')
  [[ ${ptotal:-} =~ ^[0-9]+$ && ${pavail:-} =~ ^[0-9]+$ && $ptotal -gt 0 ]] || die "cannot read the free space of storage $J_STORAGE"
  FREE_AFTER=$(python3 -c 'import sys;t,a,n=map(int,sys.argv[1:4]);print(int(100*(a-n*1048576)/t))' "$ptotal" "$pavail" "$GB")
  [ "$FREE_AFTER" -ge "${J_MIN_FREE_PCT:-25}" ] || die "refused: storage $J_STORAGE would have ${FREE_AFTER}% free after allocating $GB GiB (minimum ${J_MIN_FREE_PCT:-25}%)"
  if [ "$J_OS" = windows ]; then
    sfree=$(df -B1 --output=avail "$RS_SCRATCH" | tail -n 1 | tr -d ' ')
    [ "${sfree:-0}" -ge $(( ${RS_VHDX_FILE_SIZE:-0} + ${RS_VHDX_FILE_SIZE:-0} / 10 )) ] || die "refused: the scratch directory has $sfree bytes free, the VHDX needs ${RS_VHDX_FILE_SIZE}"
  fi
  ev_add "run=$J_RUN_TAG os=$J_OS disk_gb=$GB pool_free_after=${FREE_AFTER}%"

  # ---- isolation network (same automatic, self-proving provisioning as validation)
  need_go
  ensure_isolation

  # ---- the VM id: inside the restore range, and it must not exist
  rvm_taken() {
    local v=$1
    [ -e "/etc/pve/qemu-server/$v.conf" ] && return 0
    [ -e "/etc/pve/lxc/$v.conf" ] && return 0
    qm config "$v" >/dev/null 2>&1 && return 0
    [ -e "/etc/pve/firewall/$v.fw" ] && return 0
    pvesh get /cluster/resources --type vm --output-format json 2>/dev/null | python3 -c 'import sys,json;sys.exit(0 if int(sys.argv[1]) in [x.get("vmid") for x in json.load(sys.stdin)] else 1)' "$v" 2>/dev/null && return 0
    pvesm list "$J_STORAGE" --vmid "$v" 2>/dev/null | awk 'NR>1' | qgrep . && return 0
    return 1
  }
  if [ -n "${J_VMID:-}" ]; then
    [[ $J_VMID =~ ^[0-9]+$ ]] || die "bad vmid"
    in_restore_range "$J_VMID" || die "refusing VM id $J_VMID: outside the restore range $J_RESTORE_VMID_MIN-$J_RESTORE_VMID_MAX"
    rvm_taken "$J_VMID" && die "refusing VM id $J_VMID: a VM, disk or firewall file with that id already exists"
    CAND=$J_VMID
  else
    CAND=""
    for ((v=J_RESTORE_VMID_MIN; v<=J_RESTORE_VMID_MAX; v++)); do rvm_taken "$v" || { CAND=$v; break; }; done
    [ -n "$CAND" ] || die "no free VM id in the restore range $J_RESTORE_VMID_MIN-$J_RESTORE_VMID_MAX"
  fi
  HOSTSLUG=$(printf '%s' "${J_HOST:-host}" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n-' '-' | cut -c1-20 | sed 's/-*$//')
  VM_NAME="rmmr-$J_RESTORE_ID-${HOSTSLUG:-host}"
  VM_TAG="rmm-restore=$J_RESTORE_ID"
  post_json "{\"phase\":\"vm\",\"vmid\":$CAND,\"vm_name\":$(json_str "$VM_NAME")}" || die "the server refused VM id $CAND"

  # ---- create the EMPTY VM: no autostart, NIC only on the isolation bridge (none at all for no-network)
  need_go
  VMID=$CAND
  if [ "$J_OS" = windows ]; then DKEY=sata0; NICM=e1000; OST=win10; else DKEY=scsi0; NICM=virtio; OST=l26; fi
  qm create "$VMID" --name "$VM_NAME" --description "$VM_TAG" --onboot 0 --cores "${J_CORES:-2}" --memory "${J_MEMORY_MB:-4096}" \
    --ostype "$OST" --scsihw virtio-scsi-pci --agent 0 >>"$LOG" 2>&1 || die "qm create failed"
  NET_BRIDGE=""
  if [ "$ISO_MODE" = rule ]; then
    NET_BRIDGE="$ISO_BR"
    qm set "$VMID" --net0 "$NICM,bridge=$NET_BRIDGE,firewall=1" >>"$LOG" 2>&1 || die "could not add the NIC"
    FW_FILE="/etc/pve/firewall/$VMID.fw"
    {
      echo "[OPTIONS]"; echo "enable: 1"; echo "policy_in: DROP"; echo "policy_out: DROP"
      echo; echo "[IPSET rmmv-allow]"; printf '%s\n' "${ISO_ALLOW_ALL[@]}"
      echo; echo "[RULES]"
      for pp in "${ISO_PORTS[@]}"; do echo "OUT ACCEPT -dest +rmmv-allow -p ${pp%/*} -dport ${pp#*/}"; done
      echo "OUT DROP"; echo "IN DROP"
    } > "$FW_FILE" || die "could not write $FW_FILE"
  fi
  qm set "$VMID" --"$DKEY" "$J_STORAGE:$GB" >>"$LOG" 2>&1 || die "could not allocate the $GB GiB disk on $J_STORAGE"
  qm set "$VMID" --boot "order=$DKEY" >>"$LOG" 2>&1 || die "could not set the boot order"
  CFG=$(qm config "$VMID")
  if printf '%s\n' "$CFG" | grep -q "^name: $VM_NAME\$" && ! printf '%s\n' "$CFG" | grep -q '^onboot: 1' \
     && [ "$(printf '%s\n' "$CFG" | grep -c '^net[0-9]*:')" -le 1 ]; then
    chk vm_created pass "empty VM $VM_NAME, onboot 0, at most one NIC (on the isolation bridge)" "vm $VMID exists, tag $VM_TAG, bridge ${NET_BRIDGE:-none (no NIC)}"
  else
    chk vm_created fail "empty VM $VM_NAME, onboot 0, at most one NIC" "vm $VMID does not look as expected"; die "VM verification failed"
  fi
  chk isolation_applied pass "isolation mode $ISO_MODE applied before the disk is written" "mode $ISO_MODE; rule=${J_ISO_RULE_NAME:-}; bridge=${NET_BRIDGE:-none}; allow=${ISO_ALLOW_ALL[*]-}" "rmm.* and mesh.* are not in a restored copy's allow-list"
  ev_add "vmid=$VMID iso=$ISO_MODE allow=${ISO_ALLOW_ALL[*]-}"

  # ---- the disk
  VOL=$(qm config "$VMID" | sed -n "s/^$DKEY: \([^,]*\).*/\1/p")
  [ -n "$VOL" ] || die "cannot find the new disk in the VM config"
  DEVP=$(pvesm path "$VOL" 2>>"$LOG") || die "cannot resolve $VOL to a path"
  DEV=$(rs_attach "$DEVP") || die "cannot attach $DEVP"
  log "restoring onto $DEV ($VOL, $GB GiB)"
  need_go
  if [ "$J_OS" = windows ]; then rs_windows_restore "$DEV"; else rs_linux_restore "$DEV"; fi
  rs_release
  # firmware to match the source
  if [ "$RS_BOOT_MODE" = uefi ]; then
    qm set "$VMID" --machine q35 --bios ovmf --efidisk0 "$J_STORAGE:1,efitype=4m,pre-enrolled-keys=0" >>"$LOG" 2>&1 || die "could not set OVMF"
  else
    qm set "$VMID" --bios seabios >>"$LOG" 2>&1 || die "could not set SeaBIOS"
  fi
  chk restore_ok pass "the whole server was restored onto the new disk" "os=$J_OS firmware=$RS_BOOT_MODE disk=${GB}GiB; VM $VMID is stopped and has not been booted"
  ev_add "firmware=$RS_BOOT_MODE"
  RESULT_STATUS=ok
  RESULT_MSG="server restored into VM $VMID ($VM_NAME); stopped, never booted. Start it from Proxmox; the RMM agent in it is disabled."
  exit 0
fi

