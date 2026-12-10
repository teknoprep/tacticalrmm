"""Restore validation on temporary Proxmox VMs: runs, the job document, dispatch and the verdict.

The runner (runners/proxmox-validate.sh) only *observes*: it reports checks with expected/observed
values. Whether a restore counts as proven is decided here, deterministically, from the list of
checks and nothing else (evaluate_validation). No AI, no free-text parsing, no runner-supplied
verdict.

Safety rules that live on the server (the runner enforces the same ones again on the host):
  * the VM id must be inside the host's reserved range (vmid_ok);
  * the disk a run may use is bounded by the host quota (quota_ok);
  * at most `max_concurrent` runs are active per host;
  * dispatch honours RMM_BACKUP_AGENT_ALLOWLIST like every other backup dispatch.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import logic
from .models import BackupRun, StorageBackend, ValidationHost, ValidationRun, ValidationSchedule

ACTIVE = ("pending", "dispatched", "running")
RUNNING = ("dispatched", "running")
FINISHED = ("ok", "warn", "error", "cancelled")

# a check must be reported with status "pass" for the run to pass. Missing = fail.
REQUIRED_CHECKS = (
    "vm_created",
    "firewall",
    "firewall_selftest",
    "boot_guest_agent",
    "restore_ok",
    "file_count",
    "sha256_sample",
    "cleanup",
)
DB_CHECK = "db_restore"             # additionally required when the run was planned with db_checks
KNOWN_CHECKS = REQUIRED_CHECKS + (DB_CHECK,)
CHECK_STATUSES = ("pass", "fail", "skip", "error")

RUN_MAX_MINUTES = 120               # hard cap, enforced by the runner (timeout + trap) and here
PENDING_EXPIRE_HOURS = 24
NOT_STARTED_MINUTES = 30            # dispatched, but the runner never said "start"
ORPHAN_MAX_AGE_MINUTES = RUN_MAX_MINUTES + 10
SWEEP_EVERY_HOURS = 23
TOKEN_TTL_HOURS = 4
VM_PREFIX = "rmmv-"


# --------------------------------------------------------------------------- verdict

def required_checks(run: ValidationRun) -> list[str]:
    req = list(REQUIRED_CHECKS)
    if (run.evidence or {}).get("plan", {}).get("db_checks"):
        req.append(DB_CHECK)
    return req


def evaluate_checks(checks, required) -> str:
    """'pass' iff every required check id is present with status 'pass'; otherwise 'fail'.

    If a check id was reported more than once, the LAST report counts.
    """
    seen = {}
    for c in checks if isinstance(checks, list) else []:
        if isinstance(c, dict) and isinstance(c.get("id"), str):
            seen[c["id"]] = c.get("status")
    return "pass" if all(seen.get(cid) == "pass" for cid in required) else "fail"


def evaluate_validation(run: ValidationRun) -> str:
    """Set and return run.verdict ('pass' | 'fail') from run.checks only. Does not save."""
    run.verdict = evaluate_checks(run.checks, required_checks(run))
    return run.verdict


# --------------------------------------------------------------------------- guards

def vmid_ok(host: ValidationHost, vmid) -> bool:
    """A VM id the runner may create or destroy: an int inside the host's reserved range."""
    if isinstance(vmid, bool) or not isinstance(vmid, int):
        return False
    return host.vmid_min <= vmid <= host.vmid_max


def disk_in_use_gb(host: ValidationHost, exclude_run_id=None) -> int:
    """Disk reserved by the active runs of this host (each reserves its planned max_restore_gb)."""
    qs = ValidationRun.objects.filter(pve_agent_id=host.agent_id, status__in=RUNNING, mode="validate")
    if exclude_run_id:
        qs = qs.exclude(pk=exclude_run_id)
    return sum(int((r.evidence or {}).get("plan", {}).get("max_restore_gb", 0) or 0) for r in qs)


def quota_ok(host: ValidationHost, need_gb: int, exclude_run_id=None) -> tuple[bool, str]:
    """(ok, reason). The run's reservation plus the active runs' must fit the host's disk quota."""
    if need_gb <= 0:
        return False, "max_restore_gb must be positive"
    if need_gb > host.disk_quota_gb:
        return False, f"max_restore_gb {need_gb} is above the host quota of {host.disk_quota_gb} GB"
    used = disk_in_use_gb(host, exclude_run_id)
    if used + need_gb > host.disk_quota_gb:
        return False, f"disk quota: {used} GB in use by running validations + {need_gb} GB > {host.disk_quota_gb} GB"
    return True, ""


def active_on_host(host: ValidationHost, exclude_run_id=None) -> int:
    qs = ValidationRun.objects.filter(pve_agent_id=host.agent_id, status__in=RUNNING)
    if exclude_run_id:
        qs = qs.exclude(pk=exclude_run_id)
    return qs.count()


# --------------------------------------------------------------------------- runs

def resolve_snapshot(schedule: ValidationSchedule):
    """(snapshot_id, snapshot_time) for the schedule, or None when there is nothing to restore.

    'latest_ok' = the snapshot of the newest ok/warn backup run of that host on that location.
    """
    if logic.HEX64.match(schedule.snapshot or ""):
        return schedule.snapshot, logic.cached_snapshot_time(schedule.backend_id, schedule.source_agent_id, schedule.snapshot)
    run = (
        BackupRun.objects.filter(
            agent_id=schedule.source_agent_id, backend_id=schedule.backend_id, status__in=["ok", "warn"]
        )
        .exclude(snapshot_id="")
        .order_by("-finished_at")
        .first()
    )
    if run is None or not logic.HEX64.match(run.snapshot_id or ""):
        return None
    return run.snapshot_id, run.finished_at


def new_run(schedule: ValidationSchedule, *, snapshot=None) -> ValidationRun:
    """A pending validation run. The plan is copied now so editing the schedule never changes a run."""
    tpl = schedule.template
    host = tpl.host
    snap = snapshot if snapshot is not None else resolve_snapshot(schedule)
    plan = {
        "schedule": schedule.name,
        "source_host": schedule.source_host,
        "paths": list(schedule.paths or []),
        "sample_files": schedule.sample_files,
        "sample_max_mb": schedule.sample_max_mb,
        "db_checks": list(schedule.db_checks or []),
        "max_restore_gb": schedule.max_restore_gb,
        "template": {
            "name": tpl.name, "os": tpl.os, "vmid": tpl.template_vmid,
            "cores": tpl.cores, "memory_mb": tpl.memory_mb, "features": list(tpl.features or []),
        },
    }
    run = ValidationRun.objects.create(
        schedule=schedule,
        client=schedule.client,
        backend=schedule.backend,
        mode="validate",
        source_agent_id=schedule.source_agent_id,
        snapshot_id=snap[0] if snap else "",
        snapshot_time=snap[1] if snap else None,
        template_name=tpl.name,
        pve_agent_id=host.agent_id,
        status="pending",
        evidence={"plan": plan},
    )
    if snap is None:
        finish(run, "error", "no successful backup with a snapshot id was found for this host on this location")
    return run


def new_sweep(host: ValidationHost) -> ValidationRun:
    return ValidationRun.objects.create(
        mode="sweep", pve_agent_id=host.agent_id, template_name="sweep", status="pending",
        evidence={"plan": {"max_restore_gb": 0}},
    )


def finish(run: ValidationRun, status: str, message: str, *, verdict: bool = True) -> None:
    """End a run. A validate run that actually started gets its verdict from its checks."""
    run.status = status
    run.message = (message or "")[:2000]
    run.finished_at = timezone.now()
    run.token = None
    fields = ["status", "message", "finished_at", "token"]
    if run.mode == "validate" and verdict and status != "cancelled" and run.started_at:
        evaluate_validation(run)
        fields.append("verdict")
    run.save(update_fields=fields)


# --------------------------------------------------------------------------- job document

def _plan(run: ValidationRun) -> dict:
    return (run.evidence or {}).get("plan", {})


def job_doc(run: ValidationRun) -> dict | None:
    """The document the Proxmox runner receives, served only to the holder of this run's token.

    It necessarily carries the repository password and storage secret for validate runs: restic runs
    on the Proxmox host, never in the guest. Those two values are never stored in a run, a log or an
    API response (see tests); the web API serializers do not expose this document at all.
    """
    host = ValidationHost.objects.filter(agent_id=run.pve_agent_id).first()
    if host is None:
        return None
    plan = _plan(run)
    tpl = plan.get("template", {})
    doc = {
        "run_id": run.id,
        "mode": run.mode,
        "job": f"validate {plan.get('schedule', '')}".strip() if run.mode == "validate" else "sweep",
        "host": plan.get("source_host", ""),
        "os": tpl.get("os", ""),
        "node": host.node,
        "storage": host.storage,
        "bridge": host.bridge,
        "cidr": host.cidr,
        "gateway": host.gateway,
        "vmid_min": host.vmid_min,
        "vmid_max": host.vmid_max,
        "min_free_pct": host.min_free_pct,
        "disk_quota_gb": host.disk_quota_gb,
        "rmm_hosts": list(host.rmm_hosts or []),
        "dns_allow": list(host.dns_allow or []),
        "max_age_minutes": ORPHAN_MAX_AGE_MINUTES,
        "run_max_minutes": RUN_MAX_MINUTES,
        "api_url": logic.api_base_url(),
        "tools": logic.TOOLS,
    }
    if run.mode == "sweep":
        return doc
    dest: StorageBackend | None = run.backend
    key = logic.existing_repo_key(dest, run.source_agent_id) if dest else None
    if key is None:
        return None
    doc.update(
        {
            "snapshot_id": run.snapshot_id,
            "paths": list(plan.get("paths", [])),
            "sample_files": plan.get("sample_files", 20),
            "sample_max_mb": plan.get("sample_max_mb", 200),
            "db_checks": json.dumps(plan.get("db_checks", []), separators=(",", ":")),
            "max_restore_gb": plan.get("max_restore_gb", 0),
            "template_name": tpl.get("name", ""),
            "template_vmid": tpl.get("vmid", 0),
            "cores": tpl.get("cores", 2),
            "memory_mb": tpl.get("memory_mb", 4096),
            "features": list(tpl.get("features", [])),
            "limit_upload_kib": 0,
            "dest": logic._dest_doc(dest),
            "repo_path": key.repo_path,
            "repo_password": key.password,
        }
    )
    return doc


def secrets_of(run: ValidationRun) -> list[str]:
    """The secret strings a runner for this run holds (for scrubbing what it reports back)."""
    out = []
    if run.backend_id and run.source_agent_id:
        key = logic.existing_repo_key(run.backend, run.source_agent_id)
        if key:
            out.append(key.password)
        if run.backend.secret:
            out.append(run.backend.secret)
    return [s for s in out if s and len(s) >= 6]


def scrub(text: str, run: ValidationRun) -> str:
    for s in secrets_of(run):
        text = text.replace(s, "***")
    return text


# --------------------------------------------------------------------------- dispatch

def dispatch_validation(run: ValidationRun, agent=None) -> bool:
    """Send the runner to the Proxmox host's agent. False = still pending (offline / busy / no quota)."""
    from agents.models import Agent
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    host = ValidationHost.objects.filter(agent_id=run.pve_agent_id).first()
    if host is None or not host.enabled:
        finish(run, "error", "validation host was deleted or disabled before dispatch")
        return False
    if run.mode == "validate":
        if run.backend is None or not run.backend.enabled:
            finish(run, "error", "backup location was deleted or disabled before dispatch")
            return False
        if run.schedule is not None and not run.schedule.enabled and not (run.evidence or {}).get("forced"):
            finish(run, "error", "schedule is disabled")
            return False
        if logic.existing_repo_key(run.backend, run.source_agent_id) is None:
            finish(run, "error", "no repository for the source host on this location")
            return False
    if not logic.dispatch_allowed(host.agent_id):
        finish(run, "error", "Proxmox agent is not on this server's allowlist (RMM_BACKUP_AGENT_ALLOWLIST)")
        return False
    agent = agent or Agent.objects.filter(agent_id=host.agent_id).first()
    if agent is None:
        finish(run, "error", "the Proxmox host's agent no longer exists")
        return False
    if agent.status != AGENT_STATUS_ONLINE:
        return False
    if active_on_host(host, exclude_run_id=run.id) >= max(1, host.max_concurrent):
        return False
    if run.mode == "validate":
        ok, why = quota_ok(host, int(_plan(run).get("max_restore_gb", 0) or 0), exclude_run_id=run.id)
        if not ok:
            finish(run, "error", f"refused: {why}")
            return False

    script = logic.runner_script("proxmox")
    run.token = secrets.token_hex(32)
    run.token_expires = timezone.now() + timedelta(hours=TOKEN_TTL_HOURS)
    run.status = "dispatched"
    run.dispatched_at = timezone.now()
    run.message = "sent to the Proxmox host"
    run.save(update_fields=["token", "token_expires", "status", "dispatched_at", "message"])
    agent.run_script(
        scriptpk=script.pk,
        timeout=(RUN_MAX_MINUTES + 30) * 60,
        wait=False,
        env_vars=[
            f"RMM_BACKUP_API={logic.api_base_url()}",
            f"RMM_BACKUP_TOKEN={run.token}",
            f"RMM_BACKUP_MODE={'sweep' if run.mode == 'sweep' else 'validate'}",
        ],
    )
    return True


# --------------------------------------------------------------------------- reports from the runner

CHECK_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def _s(value, n=2000) -> str:
    return "" if value is None else str(value)[:n]


def clean_check(raw, run: ValidationRun) -> dict | None:
    """Whitelist one reported check. Unknown ids and bad statuses are refused."""
    if not isinstance(raw, dict):
        return None
    cid = raw.get("id")
    if not isinstance(cid, str) or not CHECK_ID_RE.match(cid) or cid not in KNOWN_CHECKS:
        return None
    status = raw.get("status")
    if status not in CHECK_STATUSES:
        status = "error"
    ev = raw.get("evidence")
    if isinstance(ev, (dict, list)):
        ev = json.dumps(ev, separators=(",", ":"))[:4000]
    return {
        "id": cid,
        "status": status,
        "expected": scrub(_s(raw.get("expected")), run),
        "observed": scrub(_s(raw.get("observed")), run),
        "evidence": scrub(_s(ev, 4000), run),
        "started": _s(raw.get("started"), 40),
        "finished": _s(raw.get("finished"), 40),
    }


def record_check(run: ValidationRun, raw) -> bool:
    chk = clean_check(raw, run)
    if chk is None:
        return False
    checks = [c for c in (run.checks or []) if c.get("id") != chk["id"]]
    checks.append(chk)
    run.checks = checks
    run.save(update_fields=["checks"])
    return True


def record_vm(run: ValidationRun, vmid, vm_name: str, host: ValidationHost):
    """The runner announces the VM id it picked. Out of range or taken by another active run = refused."""
    if not vmid_ok(host, vmid):
        return False, "vmid outside the host's reserved range"
    try:
        with transaction.atomic():
            run.vmid = vmid
            run.vm_name = _s(vm_name, 100)
            run.save(update_fields=["vmid", "vm_name"])
    except IntegrityError:
        run.vmid = None
        return False, "vmid is already used by another active validation"
    return True, ""
