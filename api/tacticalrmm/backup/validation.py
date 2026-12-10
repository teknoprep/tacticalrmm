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

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import logic
from . import probes as probelib
from .models import BackupRun, IsolationRule, StorageBackend, ValidationHost, ValidationRun, ValidationSchedule

ACTIVE = ("pending", "dispatched", "running")
RUNNING = ("dispatched", "running")
FINISHED = ("ok", "warn", "error", "cancelled")

# a check must be reported with status "pass" for the run to pass. Missing = fail.
REQUIRED_CHECKS = (
    "vm_created",
    "firewall",
    "firewall_selftest",
    "isolation_applied",
    "isolation_selftest",
    "boot_guest_agent",
    "restore_ok",
    "file_count",
    "sha256_sample",
    "cleanup",
)
DB_CHECK = "db_restore"             # additionally required when the run was planned with db_checks
RESTORE_ONLY_CHECKS = ("identity_neutralised",)   # whole-server restore: the copy cannot register as the real agent
KNOWN_CHECKS = REQUIRED_CHECKS + (DB_CHECK,) + RESTORE_ONLY_CHECKS
CHECK_STATUSES = ("pass", "fail", "skip", "error")

RUN_MAX_MINUTES = 120               # hard cap, enforced by the runner (timeout + trap) and here
PENDING_EXPIRE_HOURS = 24
NOT_STARTED_MINUTES = 30            # dispatched, but the runner never said "start"
RESTORE_MAX_MINUTES = 360           # a whole-server restore (mode 'restore'): hard cap of 6 h
ORPHAN_MAX_AGE_MINUTES = RUN_MAX_MINUTES + 10
SWEEP_EVERY_HOURS = 23
TOKEN_TTL_HOURS = 4
VM_PREFIX = "rmmv-"


# --------------------------------------------------------------------------- verdict

def run_cap_minutes(run: ValidationRun) -> int:
    return RESTORE_MAX_MINUTES if run.mode == "restore" else RUN_MAX_MINUTES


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

ISO_BRIDGE = "rmmiso0"
ISO_TABLE = "rmm_iso"
ISO_MODES = ("none", "no-network", "rule")
DEFAULT_PORTS = [{"proto": "udp", "port": 53}, {"proto": "tcp", "port": 443}, {"proto": "tcp", "port": 53}]
IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}(/\d{1,2})?$")


def _legacy_allow(host: ValidationHost) -> tuple[list, list]:
    """(ips, hosts) of the host's old rmm_hosts + dns_allow fields: the allow list of isolation mode 'none'."""
    ips, hosts = [], []
    for v in list(host.dns_allow or []) + list(host.rmm_hosts or []):
        v = str(v).strip()
        if not v:
            continue
        if v in ips or v in hosts:
            continue
        (ips if IPV4_RE.match(v) else hosts).append(v)
    return ips, hosts


def isolation_doc(host: ValidationHost, schedule: ValidationSchedule | None = None, rule: IsolationRule | None = None) -> dict:
    """The isolation settings of one run, resolved NOW into a plain document (a snapshot).

    mode 'none'       today's behaviour: the host's own bridge, per-VM firewall with the host's RMM hosts and DNS
                      servers allowed, everything else dropped.
    mode 'no-network' the VM gets no NIC at all.
    mode 'rule'       the VM sits on the runner-provisioned bridge rmmiso0; only what the rule allows is forwarded.
    Host names stay names here: the runner resolves them on the Proxmox host at run time and reports the result.
    `rule` forces rule mode with that rule (provision-only runs). Raises ValueError when a rule is required but unusable.
    """
    mode = "rule" if rule is not None else (schedule.isolation_mode if schedule is not None else "none")
    if mode not in ISO_MODES:
        raise ValueError(f"unknown isolation mode {mode!r}")
    doc = {
        "mode": mode, "rule_id": None, "rule_name": "", "allow_ips": [], "allow_hosts": [],
        "allow_ports": [], "bridge": "", "subnet": "", "table": ISO_TABLE,
    }
    if mode == "no-network":
        return doc
    if mode == "none":
        if not host.bridge:
            raise ValueError("this host has no legacy bridge; use isolation mode 'rule' or 'no-network'")
        ips, hosts = _legacy_allow(host)
        doc.update(allow_ips=ips, allow_hosts=hosts, allow_ports=[dict(p) for p in DEFAULT_PORTS], bridge=host.bridge)
        return doc
    rule = rule or (schedule.isolation_rule if schedule is not None else None)
    if rule is None:
        raise ValueError("isolation mode 'rule' needs an isolation rule")
    if not rule.enabled:
        raise ValueError(f"isolation rule '{rule.name}' is disabled")
    doc.update(
        rule_id=rule.pk, rule_name=rule.name, allow_ips=list(rule.allow_ips or []), allow_hosts=list(rule.allow_hosts or []),
        allow_ports=[{"proto": p["proto"], "port": int(p["port"])} for p in (rule.allow_ports or [])],
        bridge=ISO_BRIDGE, subnet=(host.iso_state or {}).get("subnet", ""),
    )
    return doc


def default_rule() -> IsolationRule | None:
    """The rule a provision-only run applies: the migration's default, else the first enabled global rule."""
    return (
        IsolationRule.objects.filter(enabled=True, client__isnull=True, name__startswith="Default (DNS + RMM)").order_by("id").first()
        or IsolationRule.objects.filter(enabled=True, client__isnull=True).order_by("id").first()
    )


def absorb_isolation(run: ValidationRun) -> None:
    """Copy what the runner reported about the isolation network onto the run and the host. Observation only."""
    iso = (run.evidence or {}).get("runner", {}).get("iso")
    if not isinstance(iso, dict):
        return
    run.iso_evidence = iso
    host = ValidationHost.objects.filter(agent_id=run.pve_agent_id).first()
    if host is not None:
        applied = bool(iso.get("applied"))
        err = str(iso.get("error") or "")[:2000]
        state = dict(host.iso_state or {})
        if applied and iso.get("bridge"):
            state = {k: iso.get(k, "") for k in ("bridge", "subnet", "gateway", "table", "applied_at")}
            state["mode"] = iso.get("mode", "")
        host.iso_state = state
        host.iso_last_error = "" if applied else err
        if applied or err:
            host.save(update_fields=["iso_state", "iso_last_error"])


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


def ai_snapshot(schedule: ValidationSchedule) -> dict | None:
    """Copy the schedule's AI template into the plan, so editing or renaming the template never changes a run
    that was already planned. Probes are screened again here (defence in depth, see probes.py)."""
    tpl = schedule.ai_template
    if tpl is None or not tpl.enabled:
        return None
    snap = {
        "template_id": tpl.pk,
        "name": tpl.name,
        "prompt": tpl.prompt,
        "evidence_scope": list(tpl.evidence_scope or []),
        "model_hint": tpl.model_hint or "",
        "max_output_bytes": int(tpl.max_output_bytes or 60000),
        "required": bool(schedule.ai_required),
        "probes": [],
    }
    try:
        snap["probes"] = probelib.clean_probes(tpl.probes)
    except ValueError as e:
        snap["probe_error"] = str(e)[:300]   # no probe runs; the AI is told so and judges what it has
    return snap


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
    ai_snap = ai_snapshot(schedule)
    if ai_snap:
        plan["ai"] = ai_snap
    iso_error = ""
    try:
        plan["isolation"] = isolation_doc(host, schedule)   # snapshot: later edits of the rule never reach this run
    except ValueError as e:
        iso_error = str(e)
        plan["isolation"] = {"mode": schedule.isolation_mode, "rule_name": ""}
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
        isolation_mode=schedule.isolation_mode,
        isolation_rule_name=plan["isolation"].get("rule_name", ""),
        ai_template_name=(ai_snap or {}).get("name", ""),   # a snapshot: renaming the template later never rewrites history
        evidence={"plan": plan},
    )
    if iso_error:
        finish(run, "error", f"refused: {iso_error}")
    elif snap is None:
        finish(run, "error", "no successful backup with a snapshot id was found for this host on this location")
    return run


def new_sweep(host: ValidationHost) -> ValidationRun:
    return ValidationRun.objects.create(
        mode="sweep", pve_agent_id=host.agent_id, template_name="sweep", status="pending",
        evidence={"plan": {"max_restore_gb": 0}},
    )


def new_provision(host: ValidationHost, rule: IsolationRule | None = None) -> ValidationRun:
    """A provision-only run: the runner builds the isolation bridge + firewall table on the host and proves it
    (no VM, no restore). Lets an admin set the network up without waiting for a backup."""
    rule = rule or default_rule()
    plan = {"max_restore_gb": 0}
    run = ValidationRun.objects.create(
        mode="provision", pve_agent_id=host.agent_id, template_name="provision", status="pending",
        isolation_mode="rule", isolation_rule_name=rule.name if rule else "",
        evidence={"plan": plan},
    )
    try:
        if rule is None:
            raise ValueError("there is no enabled global isolation rule to provision")
        plan["isolation"] = isolation_doc(host, rule=rule)
        run.evidence = {"plan": plan}
        run.save(update_fields=["evidence"])
    except ValueError as e:
        finish(run, "error", f"refused: {e}")
    return run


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
    if run.mode == "restore":
        run.verdict = "pass" if status == "ok" else ("fail" if status == "error" else "")
        fields.append("verdict")
    try:
        absorb_isolation(run)
        fields.append("iso_evidence")
    except Exception:  # noqa: BLE001 - never let bookkeeping lose the verdict
        pass
    try:
        if _queue_ai(run):
            fields += ["ai_status", "ai_findings", "ai_raw", "ai_started", "ai_finished"]
    except Exception:  # noqa: BLE001 - the advisory AI must never cost a run its verdict
        pass
    run.save(update_fields=fields)
    if run.mode == "restore":
        from . import serverrestore

        try:
            serverrestore.on_run_finished(run)
        except Exception:  # noqa: BLE001 - the run is already closed; the scheduler's cap handling covers the rest
            pass


def _queue_ai(run: ValidationRun) -> bool:
    """A finished validate run whose plan carries an AI template is queued for the scheduler tick (ai_status
    'pending'); anything else is marked 'skipped' with the reason. Never touches status or verdict."""
    ai = _plan(run).get("ai")
    if run.mode != "validate" or not ai:
        return False
    run.ai_template_name = ai.get("name", "")
    run.ai_findings = ""
    run.ai_raw = {}
    run.ai_started = run.ai_finished = None
    if run.status == "cancelled" or not run.started_at:
        run.ai_status = "skipped"
        run.ai_findings = "The run never started or was cancelled, so there was nothing to judge."
    else:
        run.ai_status = "pending"
    return True


AI_RAW_CAP = 20000


def apply_ai_result(run: ValidationRun, status: str, findings: str, raw: dict | None = None) -> None:
    """Store the AI's judgement. THE HARD RULE lives here:

      * the AI is ADVISORY. This function never writes run.verdict and never turns a run into 'error'; the verdict
        comes only from evaluate_validation() over the deterministic required checks (incl. isolation_applied
        and isolation_selftest).
      * if the schedule requires the AI ('required' in the plan snapshot) and it did not answer 'pass', a run that
        the deterministic checks marked 'ok' becomes 'warn' - not healthy, but not failed - and the message says
        why. A later AI pass (re-run) that clears the problem puts it back to 'ok'.
    """
    run.ai_status = status if status in ("skipped", "pass", "warn", "fail", "error") else "error"
    run.ai_findings = (findings or "")[:20000]
    raw = raw or {}
    text = json.dumps(raw, default=str)
    run.ai_raw = raw if len(text) <= AI_RAW_CAP else {"truncated": text[:AI_RAW_CAP]}
    run.ai_finished = timezone.now()
    fields = ["ai_status", "ai_findings", "ai_raw", "ai_finished"]
    required = bool(_plan(run).get("ai", {}).get("required"))
    evidence = dict(run.evidence or {})
    note = "AI validation did not pass (required by this schedule): "
    if required and run.ai_status != "pass" and run.status == "ok":
        run.status = "warn"   # verdict untouched: still whatever evaluate_validation() said
        run.message = (note + f"{run.ai_status}. " + (run.message or ""))[:2000]
        evidence["ai_downgraded"] = True
        run.evidence = evidence
        fields += ["status", "message", "evidence"]
    elif evidence.get("ai_downgraded") and run.ai_status == "pass" and run.status == "warn" and run.verdict == "pass":
        run.status = "ok"
        run.message = (run.message or "").replace(note + "fail. ", "").replace(note + "error. ", "").replace(note + "warn. ", "")
        evidence.pop("ai_downgraded", None)
        run.evidence = evidence
        fields += ["status", "message", "evidence"]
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
    if host is None and not (run.mode == "restore" and run.pve_agent_id.startswith("aws:")):
        return None
    if host is None:   # AWS helper: no Proxmox host; only the repository and the restore fields below
        host = ValidationHost(name="aws", agent_id=run.pve_agent_id, node="", storage="", bridge="", cidr="", gateway="")
    plan = _plan(run)
    tpl = plan.get("template", {})
    doc = {
        "run_id": run.id,
        "mode": run.mode,
        "job": f"validate {plan.get('schedule', '')}".strip() if run.mode == "validate" else run.mode,
        "host": plan.get("source_host", ""),
        "os": tpl.get("os", "") or plan.get("os", ""),
        "node": host.node,
        "storage": host.storage,
        "bridge": host.bridge,
        "cidr": host.cidr,
        "gateway": host.gateway,
        "vmid_min": host.vmid_min,
        "vmid_max": host.vmid_max,
        "min_free_pct": host.min_free_pct,
        "disk_quota_gb": host.disk_quota_gb,
        "restore_vmid_min": host.restore_vmid_min,
        "restore_vmid_max": host.restore_vmid_max,
        "scratch_dir": host.scratch_dir,
        "scratch_quota_gb": host.scratch_quota_gb,
        "rmm_hosts": list(host.rmm_hosts or []),
        "dns_allow": list(host.dns_allow or []),
        "max_age_minutes": ORPHAN_MAX_AGE_MINUTES,
        "run_max_minutes": RUN_MAX_MINUTES,
        "api_url": logic.api_base_url(),
        "tools": logic.TOOLS,
    }
    if run.mode in ("validate", "provision", "restore"):
        iso = plan.get("isolation")
        if not isinstance(iso, dict) or "allow_ips" not in iso:   # a run planned before isolation existed
            try:
                iso = isolation_doc(host, run.schedule)
            except ValueError:
                return None
        if iso.get("mode") == "rule":
            iso = {**iso, "subnet": iso.get("subnet") or (host.iso_state or {}).get("subnet", "")}
        doc.update(
            {
                "iso_mode": iso.get("mode", "none"),
                "iso_rule_name": iso.get("rule_name", ""),
                "iso_allow_ips": list(iso.get("allow_ips", [])),
                "iso_allow_hosts": list(iso.get("allow_hosts", [])),
                "iso_allow_ports": [f"{p['proto']}/{p['port']}" for p in iso.get("allow_ports", [])],
                "iso_bridge": iso.get("bridge", ""),
                "iso_subnet": iso.get("subnet", ""),
            }
        )
    if run.mode in ("sweep", "provision"):
        return doc
    if run.mode == "restore" and plan.get("action") == "destroy":
        from . import serverrestore

        doc.update(serverrestore.runner_fields(run))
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
            "probes": json.dumps((plan.get("ai") or {}).get("probes", []), separators=(",", ":")),
            "probe_max_bytes": (plan.get("ai") or {}).get("max_output_bytes", 60000),
            "dest": logic._dest_doc(dest),
            "repo_path": key.repo_path,
            "repo_password": key.password,
        }
    )
    if run.mode == "restore":
        from . import serverrestore

        doc.update(serverrestore.runner_fields(run))
        doc["paths"] = []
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
    destroy = run.mode == "restore" and _plan(run).get("action") == "destroy"
    if run.mode in ("validate", "restore") and not destroy:
        if run.backend is None or not run.backend.enabled:
            finish(run, "error", "backup location was deleted or disabled before dispatch")
            return False
        if run.schedule is not None and not run.schedule.enabled and not (run.evidence or {}).get("forced"):
            finish(run, "error", "schedule is disabled")
            return False
        if logic.existing_repo_key(run.backend, run.source_agent_id) is None:
            finish(run, "error", "no repository for the source host on this location")
            return False
    if host.mode == "direct":
        return _dispatch_direct(run, host)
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
    run.token_expires = timezone.now() + timedelta(hours=TOKEN_TTL_HOURS if run.mode != "restore" else 8)
    run.status = "dispatched"
    run.dispatched_at = timezone.now()
    run.message = "sent to the Proxmox host"
    run.save(update_fields=["token", "token_expires", "status", "dispatched_at", "message"])
    agent.run_script(
        scriptpk=script.pk,
        timeout=(run_cap_minutes(run) + 30) * 60,
        wait=False,
        env_vars=[
            f"RMM_BACKUP_API={logic.api_base_url()}",
            f"RMM_BACKUP_TOKEN={run.token}",
            f"RMM_BACKUP_MODE={run.mode if run.mode in ('sweep', 'provision', 'restore') else 'validate'}",
        ],
    )
    return True


# --------------------------------------------------------------------------- direct (SSH) transport
#
# mode='direct': the backend runs the SAME runner script on the Proxmox host over SSH. restic still runs
# on the Proxmox host. Nothing secret is ever in an argv (local or remote): the key is a chmod-600 temp
# file, the job document and the script travel on ssh's stdin. The script prints its reports on stdout as
# "RMMV_EVT {json}" lines (same phases as the HTTP report: start | vm | check | done); everything else on
# stdout/stderr is the run log. Verdicts still come only from evaluate_validation().

DIRECT_WORKERS = False          # True only in the scheduler process, which owns the worker threads
LIVE_RUNS: set[int] = set()     # ids of runs a worker thread of THIS process is driving
EVT_PREFIX = "RMMV_EVT "
CANCEL_LINE = b"RMMV_CANCEL\n"
CANCEL_GRACE_SECONDS = 180      # after the cancel line, the script destroys the VM; then ssh is killed
LOG_KEEP = 65536
SSH_CONNECT_TIMEOUT = 15
SECRET_LINE_RE = re.compile(r"(?i:pass(?:word)?\s*[=:]|obscure)|SECRET|TOKEN|KEY|ADMINURL")
_FPR_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}=?$")


def redact(text: str) -> str:
    """Mask everything from a secret-looking marker to the end of its line (pass(word)=, obscure, SECRET, TOKEN, KEY)."""
    return "\n".join(
        (line[: m.start()] + "***") if (m := SECRET_LINE_RE.search(line)) else line for line in (text or "").split("\n")
    )


def clean_output(text: str, run: ValidationRun | None = None) -> str:
    text = scrub(text, run) if run is not None else text
    return redact(text)


class DirectError(Exception):
    pass


def _fingerprint_of(keytype_b64: str) -> str:
    raw = base64.b64decode(keytype_b64.split()[-1] if " " in keytype_b64 else keytype_b64)
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def _kh_pattern(host: ValidationHost) -> str:
    return host.ssh_host if host.ssh_port == 22 else f"[{host.ssh_host}]:{host.ssh_port}"


def _scan_host_keys(host: ValidationHost) -> list[tuple[str, str]]:
    """[(keytype, base64key)] the host offers right now (ssh-keyscan)."""
    if not shutil.which("ssh-keyscan"):
        raise DirectError("ssh-keyscan is not installed in the backend image (openssh-client)")
    r = subprocess.run(
        ["ssh-keyscan", "-T", str(SSH_CONNECT_TIMEOUT), "-p", str(host.ssh_port), "-t", "ed25519,ecdsa,rsa", host.ssh_host],
        capture_output=True, text=True, timeout=SSH_CONNECT_TIMEOUT * 4,
    )
    keys = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            keys.append((parts[1], parts[2]))
    if not keys:
        raise DirectError(f"cannot read the host key of {host.ssh_host}:{host.ssh_port} (host down, wrong port or ssh blocked)")
    return keys


def build_known_hosts(host: ValidationHost) -> tuple[str, list[str]]:
    """(known_hosts text, offered fingerprints). Fails closed: no pin, or no match, raises DirectError.

    ssh_fingerprint is either a public key line (used as is) or a SHA256:... fingerprint; for the latter
    the host's offered keys are scanned and only the one whose fingerprint equals the pin is written, so
    StrictHostKeyChecking then enforces exactly that key.
    """
    pin = (host.ssh_fingerprint or "").strip()
    if not pin:
        raise DirectError(
            "no pinned host key: refusing to connect. Fetch the fingerprint on the Proxmox host "
            "(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub) and set it as the host's pinned fingerprint."
        )
    pat = _kh_pattern(host)
    if not _FPR_RE.match(pin):
        parts = pin.split()
        if len(parts) < 2:
            raise DirectError("the pinned host key is neither a SHA256: fingerprint nor a public key line")
        return f"{pat} {parts[0]} {parts[1]}\n", [_fingerprint_of(parts[1])]
    keys = _scan_host_keys(host)
    offered = sorted({_fingerprint_of(b) for _, b in keys})
    want = pin.rstrip("=")
    lines = [f"{pat} {t} {b}\n" for t, b in keys if _fingerprint_of(b).rstrip("=") == want]
    if not lines:
        raise DirectError(
            f"host key mismatch: pinned {pin}, the host offers {', '.join(offered)}. Refusing to connect "
            "(changed host key or wrong host)."
        )
    return "".join(lines), offered


def _ssh_argv(host: ValidationHost, keyfile: str, khfile: str, remote: str) -> list[str]:
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={khfile}",
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
        "-o", "IdentitiesOnly=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6",
        "-o", "LogLevel=ERROR", "-i", keyfile, "-p", str(host.ssh_port), f"{host.ssh_user or 'root'}@{host.ssh_host}", remote,
    ]


class _SshSession:
    """Temp dir with a chmod-600 key and a known_hosts built from the pin; removed on exit, always."""

    def __init__(self, host: ValidationHost):
        self.host = host
        self.dir = ""
        self.key = ""
        self.known = ""
        self.offered: list[str] = []

    def __enter__(self):
        from .crypto import decrypt

        host = self.host
        if not shutil.which("ssh"):
            raise DirectError("the ssh client is not installed in the backend image (needs openssh-client; image rebuild)")
        if not host.ssh_host or host.ssh_host.startswith("-"):
            raise DirectError("the host has no valid SSH host name")
        key = decrypt(host.ssh_key_enc)
        if not key:
            raise DirectError("no SSH key on file (or it cannot be decrypted)")
        kh, self.offered = build_known_hosts(host)
        self.dir = tempfile.mkdtemp(prefix="rmmv-ssh-")
        os.chmod(self.dir, 0o700)
        self.key = os.path.join(self.dir, "id")
        fd = os.open(self.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key if key.endswith("\n") else key + "\n")
        os.chmod(self.key, 0o600)
        self.known = os.path.join(self.dir, "known_hosts")
        with open(self.known, "w") as f:
            f.write(kh)
        return self

    def __exit__(self, *exc):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
        return False

    def argv(self, remote: str) -> list[str]:
        return _ssh_argv(self.host, self.key, self.known, remote)


def _note_direct(host: ValidationHost, ok: bool, error: str = "") -> None:
    host.last_direct_ok = timezone.now() if ok else host.last_direct_ok
    host.last_direct_error = "" if ok else clean_output(error)[:2000]
    host.save(update_fields=["last_direct_ok", "last_direct_error"])


def check_direct(host: ValidationHost) -> dict:
    """Run `pveversion` over the same ssh path a run uses. {ok, output, error, offered}; records the outcome."""
    offered: list[str] = []
    try:
        with _SshSession(host) as sess:
            offered = sess.offered
            r = subprocess.run(
                sess.argv("pveversion"), capture_output=True, text=True, timeout=SSH_CONNECT_TIMEOUT + 30,
                stdin=subprocess.DEVNULL,
            )
        out, err = clean_output(r.stdout)[:2000], clean_output(r.stderr)[:2000]
        if r.returncode == 0 and out.strip():
            _note_direct(host, True)
            return {"ok": True, "output": out, "error": "", "offered": offered}
        err = err or f"ssh exited {r.returncode}"
    except DirectError as e:
        err = str(e)
        if not (host.ssh_fingerprint or "").strip() and host.ssh_host and shutil.which("ssh-keyscan"):
            try:
                offered = sorted({_fingerprint_of(b) for _, b in _scan_host_keys(host)})
                err += " The host offers: " + ", ".join(offered)
            except Exception:  # noqa: BLE001 - informational only
                pass
    except subprocess.TimeoutExpired:
        err = "ssh timed out"
    err = clean_output(err)
    _note_direct(host, False, err)
    return {"ok": False, "output": "", "error": err, "offered": offered}


def _preamble(doc_env: str, mode: str, script: str) -> bytes:
    """What goes to `bash -s` on stdin: two lines, then (later) possibly one cancel line. Nothing is in argv."""
    b64 = lambda t: base64.b64encode(t.encode()).decode()  # noqa: E731
    l1 = f"RMMV_DIRECT=1; RMMV_DOC_B64={b64(doc_env)}; RMM_BACKUP_MODE={mode}; export RMMV_DIRECT RMMV_DOC_B64 RMM_BACKUP_MODE"
    l2 = (
        'S=$(mktemp /tmp/rmmv-runner.XXXXXX) || exit 2; '
        f'printf %s {b64(script)} | base64 -d > "$S"; bash "$S"; rc=$?; rm -f "$S"; exit $rc'
    )
    return (l1 + "\n" + l2 + "\n").encode()


def _runner_text() -> str:
    from .logic import RUNNERS, runner_text

    return runner_text(RUNNERS["proxmox"][2])


def _pid_is_ssh(pid) -> bool:
    try:
        return b"ssh" in open(f"/proc/{int(pid)}/cmdline", "rb").read().split(b"\0")[0]
    except (OSError, ValueError, TypeError):
        return False


def kill_local(run: ValidationRun) -> bool:
    """Kill the local ssh child of a direct run (by stored pid, only if it still is an ssh process)."""
    if run.local_pid and _pid_is_ssh(run.local_pid):
        try:
            os.killpg(int(run.local_pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(int(run.local_pid), signal.SIGKILL)
            except OSError:
                return False
        return True
    return False


def _dispatch_direct(run: ValidationRun, host: ValidationHost) -> bool:
    """Start a direct run in a worker thread (scheduler process only). False = still pending."""
    if not DIRECT_WORKERS:
        return False   # a web process never owns a long ssh session; the scheduler picks it up on its next tick
    if active_on_host(host, exclude_run_id=run.id) >= max(1, host.max_concurrent):
        return False
    if run.mode == "validate":
        ok, why = quota_ok(host, int(_plan(run).get("max_restore_gb", 0) or 0), exclude_run_id=run.id)
        if not ok:
            finish(run, "error", f"refused: {why}")
            return False
    if not (host.ssh_fingerprint or "").strip():
        msg = ("no pinned host key for this direct host: refusing to connect. Fetch the host key fingerprint "
               "and set it on the validation host.")
        _note_direct(host, False, msg)
        finish(run, "error", msg)
        return False
    run.status = "dispatched"
    run.dispatched_at = timezone.now()
    run.message = "starting over SSH"
    run.save(update_fields=["status", "dispatched_at", "message"])
    LIVE_RUNS.add(run.id)
    threading.Thread(target=_worker, args=(run.id,), name=f"validate-direct-{run.id}", daemon=True).start()
    return True


def _worker(run_id: int) -> None:
    from django.db import connection

    try:
        run = ValidationRun.objects.select_related("backend", "schedule").get(pk=run_id)
        host = ValidationHost.objects.filter(agent_id=run.pve_agent_id).first()
        run_direct(run, host)
    except Exception as e:  # noqa: BLE001 - never leave a run hanging
        try:
            run = ValidationRun.objects.get(pk=run_id)
            if run.status not in FINISHED:
                finish(run, "error", clean_output(f"direct run failed: {e!r}", run))
        except Exception:  # noqa: BLE001
            pass
    finally:
        LIVE_RUNS.discard(run_id)
        connection.close()


def apply_event(run: ValidationRun, host: ValidationHost, d: dict) -> None:
    """One report from the script (same phases as the HTTP report). Mirrors AgentValidateReport."""
    phase = d.get("phase")
    if phase == "start":
        run.status = "running"
        run.started_at = run.started_at or timezone.now()
        run.message = clean_output(str(d.get("message", "running"))[:2000], run)
        run.save(update_fields=["status", "started_at", "message"])
    elif phase == "vm":
        ok, why = record_vm(run, d.get("vmid"), str(d.get("vm_name", "")), host)
        if not ok:
            run.message = f"VM id refused: {why}"
            run.save(update_fields=["message"])
    elif phase == "check":
        chk = d.get("check")
        if record_check(run, chk) and isinstance(chk, dict) and chk.get("id") == "cleanup" and chk.get("status") == "pass":
            run.cleaned_at = timezone.now()
            run.save(update_fields=["cleaned_at"])
    elif phase == "probes":
        record_probes(run, d.get("probes"))
    elif phase == "done":
        ev = d.get("evidence")
        if isinstance(ev, dict):
            evidence = dict(run.evidence or {})
            text = clean_output(json.dumps(ev, separators=(",", ":"))[:20000], run)
            try:
                evidence["runner"] = json.loads(text)
            except ValueError:
                evidence["runner"] = {"truncated": text[:2000]}
            run.evidence = evidence
            run.save(update_fields=["evidence"])
        run._done_report = d  # noqa: SLF001 - consumed by run_direct once ssh has exited


def _conclude(run: ValidationRun, done: dict | None, rc, tail: str) -> None:
    """Final status from the script's own 'done' report; the verdict only from the checks."""
    if run.status in FINISHED:
        return
    if done is None:
        if run.cancel_requested:
            finish(run, "cancelled", "cancelled by an operator")
        else:
            finish(run, "error", clean_output(f"ssh ended (exit {rc}) before the runner reported a result. {tail}", run)[:1500])
        return
    reported = done.get("status")
    message = clean_output(str(done.get("message", "")), run)
    if reported == "cancelled" and run.cancel_requested:
        finish(run, "cancelled", message or "cancelled by an operator")
    elif run.mode in ("sweep", "provision"):
        finish(run, "ok" if reported == "ok" else "error", message)
    elif run.mode == "restore":
        from . import serverrestore

        serverrestore.conclude(run, reported, message)
    elif evaluate_validation(run) == "pass":
        finish(run, "ok", message or "all required checks passed")
    else:
        seen = {c.get("id"): c.get("status") for c in run.checks}
        bad = [c for c in required_checks(run) if seen.get(c) != "pass"]
        finish(run, "error", f"restore NOT proven; not passed: {', '.join(bad)}. {message}")


def run_direct(run: ValidationRun, host: ValidationHost | None) -> None:
    """Run the runner on the Proxmox host over SSH and stream its output into run.log. Blocks until it ends."""
    from .views import _env_doc

    if host is None:
        finish(run, "error", "validation host no longer exists")
        return
    doc = job_doc(run)
    if doc is None:
        finish(run, "error", "validation host, location or repository no longer exists")
        return
    script = _runner_text()
    payload = _preamble(_env_doc(doc), run.mode if run.mode in ("sweep", "provision", "restore") else "validate", script)
    del doc
    log_buf: list[str] = []
    done: dict | None = None
    rc = None
    stop = threading.Event()
    try:
        with _SshSession(host) as sess:
            proc = subprocess.Popen(
                sess.argv("bash -s"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            run.local_pid = proc.pid
            run.save(update_fields=["local_pid"])

            def feed():
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except OSError:
                    pass

            def watch():   # cancel + hard cap; own DB connection use is safe: one query per few seconds
                from django.db import connection
                t0 = time.monotonic()
                cancel_at = None
                try:
                    while not stop.wait(3):
                        try:
                            cr = ValidationRun.objects.filter(pk=run.pk).values_list("cancel_requested", flat=True).first()
                        except Exception:  # noqa: BLE001
                            cr = False
                        if cr and cancel_at is None:
                            cancel_at = time.monotonic()
                            try:
                                proc.stdin.write(CANCEL_LINE)   # the script's trap destroys the VM
                                proc.stdin.flush()
                            except OSError:
                                pass
                        over_cap = time.monotonic() - t0 > (run_cap_minutes(run) + 5) * 60
                        if over_cap or (cancel_at and time.monotonic() - cancel_at > CANCEL_GRACE_SECONDS):
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except OSError:
                                pass
                            return
                finally:
                    connection.close()

            threading.Thread(target=feed, daemon=True).start()
            threading.Thread(target=watch, daemon=True).start()
            last_save = time.monotonic()
            connected = False
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith(EVT_PREFIX):
                    try:
                        d = json.loads(line[len(EVT_PREFIX):])
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        if not connected:
                            connected = True
                            _note_direct(host, True)
                        apply_event(run, host, d)
                        done = getattr(run, "_done_report", done)
                    continue
                log_buf.append(clean_output(line, run))
                if time.monotonic() - last_save > 5:
                    run.log = "\n".join(log_buf)[-LOG_KEEP:]
                    run.save(update_fields=["log"])
                    last_save = time.monotonic()
            rc = proc.wait()
            stop.set()
    except DirectError as e:
        _note_direct(host, False, str(e))
        finish(run, "error", clean_output(str(e), run))
        return
    finally:
        stop.set()
        run.local_pid = None
        run.log = "\n".join(log_buf)[-LOG_KEEP:]
        run.save(update_fields=["log", "local_pid"])
    tail = " ".join(log_buf[-3:])[-400:]
    if rc == 255 and done is None:
        _note_direct(host, False, tail or "ssh could not connect")
    run.refresh_from_db()
    _conclude(run, done, rc, tail)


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


def record_probes(run: ValidationRun, raw) -> bool:
    """Store the probe outputs the runner reported. Evidence only: scrubbed, capped, and never read by the verdict."""
    if not isinstance(raw, list):
        return False
    cap = int((_plan(run).get("ai") or {}).get("max_output_bytes") or 60000)
    out, total = [], 0
    for item in raw[: probelib.MAX_PROBES]:
        if not isinstance(item, dict):
            continue
        pid = _s(item.get("id"), 40)
        if not CHECK_ID_RE.match(pid):
            continue
        text = clean_output(_s(item.get("output"), cap), run)
        total += len(text)
        if total > 300000:
            text = "(omitted: evidence size cap)"
        try:
            code = int(item.get("exit_code"))
        except (TypeError, ValueError):
            code = -1
        out.append({"id": pid, "label": _s(item.get("label"), 100), "exit_code": code,
                    "truncated": bool(item.get("truncated")), "output": text})
    evidence = dict(run.evidence or {})
    evidence["probes"] = out
    run.evidence = evidence
    run.save(update_fields=["evidence"])
    return True


def record_vm(run: ValidationRun, vmid, vm_name: str, host: ValidationHost):
    """The runner announces the VM id it picked. Out of range or taken by another active run = refused."""
    if run.mode == "restore":
        from . import serverrestore

        if not serverrestore.vmid_in_restore_range(host, vmid):
            return False, "vmid outside the host's restore range"
    elif not vmid_ok(host, vmid):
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
