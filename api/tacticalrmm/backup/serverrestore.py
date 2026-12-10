"""Whole-server restore: to the original agent, another agent, a kept Proxmox VM, or an AWS EC2 instance.

    kind            who executes it                                   where the credentials live
    agent-original  the source agent's own runner (linux.sh/.ps1)     repo key in the job document (like any restore)
    agent-other     the TARGET agent's runner, repo key of the SOURCE  repo key in the job document
    proxmox         the Proxmox host's runner (agent or direct SSH),   repo key in the job document; SSH key stays in
                    a ValidationRun of mode 'restore' for events,      the backend (ValidationHost.ssh_key_enc)
                    cancel and log
    aws             a worker THREAD in the backup scheduler (not       AWS keys: CloudAccount, backend only (boto3).
                    celery): boto3 + a helper instance running         The helper gets API URL + one-time token only.
                    runners/aws-helper.sh

IDENTITY SAFETY. A restored copy must never re-register as the real agent. Three layers, all server-enforced:
  1. the disk is mounted offline before first boot and the agent services are masked / disabled and READ BACK
     (runners/restore-engine.sh: rs_neutralise_linux / rs_neutralise_windows); a restore where it did not take FAILS;
  2. a restored copy's isolation allow-list never contains rmm.* / mesh.* hosts (restored_copy_isolation), whatever
     the chosen rule says, and isolation mode 'none' is refused for a restored copy;
  3. the verdict of a restore needs the `identity_neutralised` check to be reported as pass (evaluate_restore).
File restores onto ANOTHER agent exclude the target's own identity and runtime files (agent_excludes + linux.sh/.ps1).
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import logic, validation
from .models import (
    BackupRun,
    CloudAccount,
    IsolationRule,
    RestoreJob,
    RestoreTarget,
    ValidationHost,
    ValidationRun,
)

HARD_CAP_HOURS = 6
RESTORE_CHECKS = ("vm_created", "isolation_applied", "restore_ok", "identity_neutralised")
EXTERNAL_KINDS = ("proxmox", "aws")        # executed by a Proxmox host / a backend thread, never by dispatch_read
VM_PREFIX = "rmmr-"
TAG_KEY = "rmm-restore"
AWS_TOKEN_TTL_HOURS = HARD_CAP_HOURS

# an AWS restore may only launch these (override with settings.BACKUP_AWS_INSTANCE_TYPES); nothing else is ever created
DEFAULT_AWS_INSTANCE_TYPES = [
    "t3.small", "t3.medium", "t3.large", "t3.xlarge",
    "m5.large", "m5.xlarge", "m5.2xlarge", "c5.large", "c5.xlarge", "r5.large", "r5.xlarge",
]

# ---------------------------------------------------------------- the agent's own identity and runtime files
# Never restored onto an agent (agent-other) and never restored over an agent's own runtime (agent-original).
# linux.sh and windows.ps1 carry the same list (AGENT_NEVER_RESTORE / $never) and merge this one in: the server's list
# can only add to theirs.
AGENT_EXCLUDES_LINUX = [
    "/etc/tacticalagent", "/etc/mesh", "/etc/mesh*", "/opt/tacticalmesh", "/opt/tacticalagent", "/usr/local/mesh_services",
    "/usr/local/bin/tacticalagent", "/etc/systemd/system/tacticalagent.service", "/etc/systemd/system/meshagent*",
    "/var/lib/rmm-backup", "/var/lib/rmm-validate", "/var/lib/rmmv-scratch", "/var/tmp/rmm-restore",
]
AGENT_EXCLUDES_WINDOWS = [
    "/C/Program Files/TacticalAgent", "/C/ProgramData/TacticalRMM", "/C/Program Files/Mesh Agent",
    "/C/Program Files (x86)/Mesh Agent", "/C/ProgramData/RMMBackup", "/C/RMMRestore", "/C/RMMBackupStaging",
]


def agent_excludes(os_: str) -> list[str]:
    return list(AGENT_EXCLUDES_WINDOWS if os_ == "windows" else AGENT_EXCLUDES_LINUX)


def aws_instance_allowlist() -> list[str]:
    cfg = getattr(settings, "BACKUP_AWS_INSTANCE_TYPES", None)
    return [str(t) for t in (cfg if cfg else DEFAULT_AWS_INSTANCE_TYPES)]


# ---------------------------------------------------------------- isolation of a restored copy
_RMM_HOST = re.compile(r"(^|[.-])(rmm|mesh)\.", re.I)


def _api_host() -> str:
    return re.sub(r"^https?://", "", logic.api_base_url()).split("/")[0].split(":")[0].lower()


def strip_rmm_hosts(hosts) -> list[str]:
    """The allow-list of a restored copy: no rmm.* / mesh.* host (also dev-rmm., dev-mesh.) and not the API host."""
    api = _api_host()
    out = []
    for h in hosts or []:
        h = str(h).strip()
        if not h or _RMM_HOST.search(h) or h.lower() == api:
            continue
        out.append(h)
    return out


def restored_copy_isolation(host: ValidationHost, mode: str, rule: IsolationRule | None) -> dict:
    """The isolation document of a RESTORED COPY. Raises ValueError for 'none' and for a missing/disabled rule.
    The returned allow_hosts never contain rmm.* / mesh.* even when the rule lists them."""
    if mode == "none" or mode not in ("rule", "no-network"):
        raise ValueError("isolation 'none' is not available for a restored copy: choose a rule or no network")
    if mode == "no-network":
        doc = validation.isolation_doc(host, SimpleNamespace(isolation_mode="no-network", isolation_rule=None))
    else:
        if rule is None:
            raise ValueError("isolation mode 'rule' needs an isolation rule")
        doc = validation.isolation_doc(host, rule=rule)
    doc["allow_hosts"] = strip_rmm_hosts(doc.get("allow_hosts"))
    doc["restored_copy"] = True
    return doc


# ---------------------------------------------------------------- the request
def run_for_snapshot(backend, agent_id: str, snapshot_id: str):
    """The successful BackupRun a snapshot belongs to: by the run's own snapshot id, else by the `run-<id>` tag in the
    cached snapshot listing (a files+image run has several snapshots; any of them identifies the run)."""
    from . import imagebrowse

    ok = ("ok", "warn")
    run = BackupRun.objects.filter(agent_id=agent_id, backend=backend, snapshot_id=snapshot_id, status__in=ok).order_by("-id").first()
    if run is not None:
        return run
    br = logic.find_cached_browse(backend.id, agent_id, "snapshots")
    for tag in imagebrowse.snapshot_tags(br.result if br else None, snapshot_id) or []:
        m = re.fullmatch(r"run-(\d+)", tag)
        if m:
            return BackupRun.objects.filter(pk=int(m.group(1)), agent_id=agent_id, backend=backend, status__in=ok).first()
    return None


VMID_MIN_ABSOLUTE = 100
RE_SUBNET = re.compile(r"^subnet-[0-9a-f]{8,17}$")
RE_SG = re.compile(r"^sg-[0-9a-f]{8,17}$")
RE_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
RE_ITYPE = re.compile(r"^[a-z0-9]+\.[a-z0-9]+$")


def vmid_in_restore_range(host: ValidationHost, vmid) -> bool:
    if isinstance(vmid, bool) or not isinstance(vmid, int):
        return False
    return host.restore_vmid_min <= vmid <= host.restore_vmid_max


def kept_disk_gb(host: ValidationHost, exclude_restore_id=None) -> int:
    qs = RestoreTarget.objects.filter(validation_host=host, kind="proxmox").exclude(status__in=["destroyed", "error", "cancelled"])
    if exclude_restore_id:
        qs = qs.exclude(restore_id=exclude_restore_id)
    return sum(int(t.disk_gb or 0) for t in qs)


def validate_target(
    d: dict, *, source, run: BackupRun, backend, is_superuser: bool, confirm, target_agent=None,
    host: ValidationHost | None = None, rule: IsolationRule | None = None, account: CloudAccount | None = None,
    taken_vmids=None,
) -> dict:
    """The rules for a whole-server restore target. `source` is the backed-up agent (agent_id, hostname, os, client_id).
    Raises logic.RestoreValidationError (HTTP 400); returns the cleaned target block."""
    E = logic.RestoreValidationError
    kind = d.get("kind")
    if kind not in [k for k, _ in RestoreTarget.KINDS]:
        raise E("target.kind must be agent-original, agent-other, proxmox or aws")
    if not isinstance(confirm, str):
        confirm = ""
    out = {"kind": kind, "os": source.os, "target_agent_id": "", "target_path": "", "overwrite": False, "keep": True}
    if run is None or run.agent_id != source.agent_id or run.status not in ("ok", "warn"):
        raise E("the snapshot is not from a successful backup run of this host")
    out["source_run_id"] = run.id

    if kind == "agent-original":
        if not source.hostname or confirm != source.hostname:
            raise E(f"restoring a whole server over the original needs the typed host name ({source.hostname}) as confirm")
        out["overwrite"] = True
        return out

    if kind == "agent-other":
        if target_agent is None:
            raise E("target.agent_id must name an existing agent")
        if target_agent.agent_id == source.agent_id:
            raise E("that is the original agent: use the 'original agent' target")
        if target_agent.os != source.os:
            raise E(f"the target runs {target_agent.os or 'an unsupported OS'}; the source is {source.os}: files only restore between the same OS")
        if target_agent.client_id != source.client_id and not is_superuser:
            raise E("restoring onto an agent of another client needs a superuser")
        if backend.client_id and backend.client_id != target_agent.client_id and not is_superuser:
            raise E("this location belongs to another client than the target agent")
        if confirm != target_agent.hostname:
            raise E(f"restoring onto another agent needs the typed target host name ({target_agent.hostname}) as confirm")
        out["target_agent_id"] = target_agent.agent_id
        overwrite = d.get("overwrite") is True
        path = (d.get("target_path") or "").strip() if isinstance(d.get("target_path"), str) else ""
        if overwrite:
            if path:
                raise E("overwrite=true restores over the originals; leave target_path empty")
            out["overwrite"] = True
        elif path:
            out["target_path"] = logic._clean_target(source.os, path)   # noqa: SLF001
            if source.os != "windows" and out["target_path"] == "/":
                raise E("target '/' is the original location; use overwrite=true")
        return out

    if kind == "proxmox":
        if host is None or not host.enabled:
            raise E("choose an enabled Proxmox host")
        for f, lo, hi in (("cores", 1, 64), ("memory_mb", 512, 1048576)):
            v = d.get(f, 2 if f == "cores" else 4096)
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise E(f"{f} must be a number between {lo} and {hi}")
            out[f] = v
        gb = d.get("disk_gb", 0)
        if isinstance(gb, bool) or not isinstance(gb, int) or gb < 0 or (gb and gb < 8) or gb > 8192:
            raise E("disk_gb must be 0 (sized from the image) or between 8 and 8192")
        out["disk_gb"] = gb
        vmid = d.get("vmid")
        if vmid in ("", None):
            vmid = None
        elif not vmid_in_restore_range(host, vmid):
            raise E(f"vmid must be a number inside this host's restore range {host.restore_vmid_min}-{host.restore_vmid_max}")
        elif vmid in (taken_vmids or ()):
            raise E(f"vmid {vmid} is already used by another restore on this host")
        out["vmid"] = vmid
        out["keep"] = d.get("keep", True) is not False
        mode = d.get("isolation_mode", "rule")
        try:
            doc = restored_copy_isolation(host, mode, rule)
        except ValueError as e:
            raise E(str(e)) from e
        if mode == "rule" and rule is not None and rule.client_id and rule.client_id != source.client_id:
            raise E("that isolation rule belongs to another client")
        out["isolation_mode"] = mode
        out["isolation"] = doc
        ok, why = validation.quota_ok(host, max(gb, 1), None)
        if not ok:
            raise E(why)
        if gb and kept_disk_gb(host) + gb > host.disk_quota_gb:
            raise E(f"disk quota: {kept_disk_gb(host)} GB already held by kept restores + {gb} GB > {host.disk_quota_gb} GB")
        out["validation_host"] = host
        out["isolation_rule"] = rule if mode == "rule" else None
        return out

    # aws
    if not is_superuser:
        raise E("restoring to AWS needs a superuser")
    if account is None or not account.enabled or not account.has_keys:
        raise E("choose an enabled cloud account that has keys")
    region = d.get("region") or account.region
    itype = d.get("instance_type")
    if not isinstance(region, str) or not RE_REGION.match(region):
        raise E("region must look like us-east-1")
    if not isinstance(itype, str) or itype not in aws_instance_allowlist():
        raise E(f"instance_type must be one of: {', '.join(aws_instance_allowlist())}")
    if not isinstance(d.get("subnet_id"), str) or not RE_SUBNET.match(d["subnet_id"]):
        raise E("subnet_id must look like subnet-0123abcd")
    if not isinstance(d.get("security_group_id"), str) or not RE_SG.match(d["security_group_id"]):
        raise E("security_group_id must look like sg-0123abcd")
    gb = d.get("disk_gb")
    if isinstance(gb, bool) or not isinstance(gb, int) or not 8 <= gb <= 2048:
        raise E("disk_gb is required for AWS and must be between 8 and 2048")
    out.update(
        region=region, instance_type=itype, subnet_id=d["subnet_id"], security_group_id=d["security_group_id"],
        disk_gb=gb, cloud_account=account, keep=d.get("keep", True) is not False,
    )
    return out


# ---------------------------------------------------------------- create
def _audit(job: RestoreJob, target: RestoreTarget, username: str, what: str) -> None:
    from logs.models import AuditLog
    from tacticalrmm.constants import AuditActionType, AuditObjType

    AuditLog.objects.create(
        username=username, agent=job.host, agent_id=job.agent_id, object_type=AuditObjType.AGENT,
        action=AuditActionType.ADD,
        message=(f"{username} {what} whole-server restore #{job.id} of {job.host}: kind {target.kind}"
                 f"{' to agent ' + target.target_agent_id if target.target_agent_id else ''}, snapshot {job.snapshot_id[:8]}"),
        after_value={"restore_id": job.id},
        debug_info={
            "feature": "backup_server_restore", "restore_id": job.id, "snapshot_id": job.snapshot_id, "kind": target.kind,
            "target_agent_id": target.target_agent_id, "vmid": target.vmid, "disk_gb": target.disk_gb,
            "region": target.region, "instance_type": target.instance_type, "overwrite": job.overwrite,
            "host_id": target.validation_host_id, "cloud_account": target.cloud_account_id,
        },
    )


def create_server_restore(*, backend, source_agent, snapshot_id, snapshot_time, clean: dict, user: str) -> RestoreJob:
    """RestoreJob(kind server) + RestoreTarget + AuditLog, atomically. The caller dispatches agent kinds."""
    kind = clean["kind"]
    with transaction.atomic():
        job = RestoreJob.objects.create(
            backend=backend, client=source_agent.site.client, site=source_agent.site, agent_id=source_agent.agent_id,
            host=source_agent.hostname, snapshot_id=snapshot_id, snapshot_time=snapshot_time, kind="server",
            target_kind=kind, paths=[], target_path=clean.get("target_path", ""), overwrite=bool(clean.get("overwrite")),
            requested_by=user, status="pending",
        )
        target = RestoreTarget.objects.create(
            restore=job, kind=kind, os=clean["os"], source_run_id=clean["source_run_id"],
            target_agent_id=clean.get("target_agent_id", ""), validation_host=clean.get("validation_host"),
            vmid=clean.get("vmid"), cores=clean.get("cores", 2), memory_mb=clean.get("memory_mb", 4096),
            disk_gb=clean.get("disk_gb", 0), keep=clean.get("keep", True), isolation_mode=clean.get("isolation_mode", ""),
            isolation_rule=clean.get("isolation_rule"), region=clean.get("region", ""),
            instance_type=clean.get("instance_type", ""), subnet_id=clean.get("subnet_id", ""),
            security_group_id=clean.get("security_group_id", ""), cloud_account=clean.get("cloud_account"),
        )
        if kind in ("agent-original", "agent-other") and not job.target_path and not job.overwrite:
            os_ = clean["os"]
            job.target_path = logic.default_target(os_, job.id, "files")
            job.save(update_fields=["target_path"])
        if kind == "proxmox":
            new_proxmox_run(target, clean["isolation"], source_agent)
        if kind == "aws":
            job.status = "pending"
        _audit(job, target, user, "requested")
    return job


# ---------------------------------------------------------------- mirror of the target onto the job
def sync_job(target: RestoreTarget, status: str, message: str = "") -> None:
    """Keep RestoreJob.status/message/finished_at in step with the target (proxmox / aws kinds)."""
    job = target.restore
    job.status = {"pending": "pending", "running": "running", "ok": "ok", "error": "error", "cancelled": "cancelled"}.get(status, job.status)
    if message:
        job.message = message[:2000]
    if status in ("ok", "error", "cancelled"):
        job.finished_at = timezone.now()
        job.token = None
    if status == "running" and not job.started_at:
        job.started_at = timezone.now()
    job.save(update_fields=["status", "message", "finished_at", "started_at", "token"])


def set_target(target: RestoreTarget, status: str, message: str = "") -> None:
    target.status = status
    if message:
        target.error = message[:2000] if status in ("error", "cancelled") else target.error
    if status == "running" and not target.started_at:
        target.started_at = timezone.now()
    if status in ("ok", "error", "cancelled", "destroyed"):
        target.finished_at = target.finished_at or timezone.now()
    target.save(update_fields=["status", "error", "started_at", "finished_at"])
    sync_job(target, status, message)


def on_agent_job_finished(job: RestoreJob) -> None:
    """finish_restore() hook: an agent-kind server restore reached a final state."""
    target = RestoreTarget.objects.filter(restore=job).first()
    if target is None or target.kind not in ("agent-original", "agent-other"):
        return
    target.status = job.status if job.status in ("ok", "error", "cancelled") else ("ok" if job.status == "warn" else target.status)
    target.error = job.message if job.status in ("error", "cancelled") else ""
    target.finished_at = timezone.now()
    target.save(update_fields=["status", "error", "finished_at"])


def exec_agent_id(job) -> str:
    """The agent that RUNS a restore. For whole-server -> another agent it is the target; the repository is always the
    SOURCE agent's (logic.repo_agent_id uses job.agent_id)."""
    if isinstance(job, RestoreJob) and job.kind == "systemstate" and job.target_agent_id:
        return job.target_agent_id
    if isinstance(job, RestoreJob) and job.kind == "server":
        t = RestoreTarget.objects.filter(restore=job, kind="agent-other").first()
        if t is not None:
            return t.target_agent_id
    return job.agent_id


def job_fields_for_agent(job: RestoreJob, os_: str) -> dict:
    """The extra keys of the restore document an AGENT receives for a whole-server restore."""
    return {
        "job": "restore whole server",
        "kind": "server",
        "full": True,
        "paths": [],
        "excludes": agent_excludes(os_),
        "target_path": job.target_path,
        "overwrite": bool(job.overwrite),
    }


# ---------------------------------------------------------------- proxmox
def new_proxmox_run(target: RestoreTarget, iso_doc: dict, source_agent) -> ValidationRun:
    host = target.validation_host
    job = target.restore
    plan = {
        "restore_id": job.id, "source_host": job.host, "os": target.os, "run_tag": target.source_run_id,
        "vmid": target.vmid, "cores": target.cores, "memory_mb": target.memory_mb, "disk_gb": target.disk_gb,
        "keep": target.keep, "isolation": iso_doc, "max_restore_gb": target.disk_gb or 0, "action": "restore",
        "name_prefix": VM_PREFIX,
    }
    run = ValidationRun.objects.create(
        client=job.client, backend=job.backend, mode="restore", source_agent_id=job.agent_id, snapshot_id=job.snapshot_id,
        snapshot_time=job.snapshot_time, template_name="restore", pve_agent_id=host.agent_id, status="pending",
        isolation_mode=iso_doc.get("mode", ""), isolation_rule_name=iso_doc.get("rule_name", ""),
        evidence={"plan": plan},
    )
    target.validation_run = run
    target.save(update_fields=["validation_run"])
    return run


def new_destroy_run(target: RestoreTarget) -> ValidationRun:
    host = target.validation_host
    iso = validation.isolation_doc(host, SimpleNamespace(isolation_mode="no-network", isolation_rule=None))
    plan = {"restore_id": target.restore_id, "vmid": target.vmid, "action": "destroy", "isolation": iso, "max_restore_gb": 0,
            "os": target.os, "source_host": target.restore.host}
    run = ValidationRun.objects.create(
        client=target.restore.client, mode="restore", source_agent_id=target.restore.agent_id, template_name="destroy",
        pve_agent_id=host.agent_id, status="pending", vmid=None, evidence={"plan": plan},
    )
    ids = dict(target.created_ids or {})
    ids["destroy_run"] = run.id
    target.created_ids = ids
    target.status = "destroying"
    target.save(update_fields=["created_ids", "status"])
    return run


def runner_fields(run: ValidationRun) -> dict:
    """Added to the Proxmox runner's job document for a restore run."""
    plan = (run.evidence or {}).get("plan", {})
    t = RestoreTarget.objects.filter(restore_id=plan.get("restore_id")).first()
    out = {
        "restore_id": plan.get("restore_id"), "run_tag": plan.get("run_tag") or "", "action": plan.get("action", "restore"),
        "vmid": plan.get("vmid") or "", "cores": plan.get("cores", 2), "memory_mb": plan.get("memory_mb", 4096),
        "disk_gb": plan.get("disk_gb", 0), "keep": bool(plan.get("keep", True)), "os": plan.get("os", ""),
    }
    if t is not None and t.kind == "aws":
        out.update(aws_fields(t, plan))
    return out


def evaluate_restore(run: ValidationRun) -> str:
    """'pass' only when every RESTORE_CHECKS id was reported as pass (the identity check is one of them)."""
    return validation.evaluate_checks(run.checks, RESTORE_CHECKS)


def conclude(run: ValidationRun, reported: str, message: str) -> None:
    """Final status of a restore run from the runner's report. Observations in, verdict here."""
    if (run.evidence or {}).get("plan", {}).get("action") == "destroy":
        gone = reported == "ok" and any(c.get("id") == "cleanup" and c.get("status") == "pass" for c in run.checks)
        validation.finish(run, "ok" if gone else "error", message or ("destroyed" if gone else "destroy failed"))
        return
    if reported == "cancelled" and run.cancel_requested:
        validation.finish(run, "cancelled", message or "cancelled by an operator")
    elif reported == "ok" and evaluate_restore(run) == "pass":
        validation.finish(run, "ok", message or "restore finished")
    else:
        seen = {c.get("id"): c.get("status") for c in run.checks}
        bad = [c for c in RESTORE_CHECKS if seen.get(c) != "pass"]
        validation.finish(run, "error", f"restore NOT completed; not passed: {', '.join(bad) or 'none'}. {message}"[:2000])


def on_run_finished(run: ValidationRun) -> None:
    """validation.finish() hook for a restore run: mirror the outcome onto the RestoreTarget / RestoreJob."""
    plan = (run.evidence or {}).get("plan", {})
    t = RestoreTarget.objects.filter(restore_id=plan.get("restore_id")).first()
    if t is None:
        return
    if plan.get("action") == "destroy":
        if run.status == "ok":
            t.status, t.destroyed_at = "destroyed", timezone.now()
            t.save(update_fields=["status", "destroyed_at"])
        else:
            t.status = "ok"
            t.error = f"destroy failed: {run.message}"[:2000]
            t.save(update_fields=["status", "error"])
        return
    if t.kind == "aws":
        return   # the worker thread reads the run itself and decides
    t.vmid = run.vmid or t.vmid
    t.log = run.log
    t.save(update_fields=["vmid", "log"])
    set_target(t, {"ok": "ok", "cancelled": "cancelled"}.get(run.status, "error"), run.message)


# ---------------------------------------------------------------- destroy
def can_destroy(target: RestoreTarget) -> tuple[bool, str]:
    if target.kind not in ("proxmox", "aws"):
        return False, "only a kept VM or an AWS instance can be destroyed"
    if target.status in ("destroyed", "destroying"):
        return False, f"already {target.status}"
    if target.status in RestoreTarget.ACTIVE:
        return False, "the restore is still running; stop it instead"
    return True, ""


def start_destroy(target: RestoreTarget, user: str) -> None:
    from logs.models import AuditLog
    from tacticalrmm.constants import AuditActionType, AuditObjType

    job = target.restore
    if target.kind == "proxmox":
        new_destroy_run(target)
    else:
        target.status = "destroying"   # the scheduler's AWS tick starts the destroy worker (the web process never owns a thread)
        target.save(update_fields=["status"])
    AuditLog.objects.create(
        username=user, agent=job.host, agent_id=job.agent_id, object_type=AuditObjType.AGENT, action=AuditActionType.DELETE,
        message=f"{user} destroyed the restored copy of {job.host} (whole-server restore #{job.id}, {target.kind})",
        after_value={"restore_id": job.id},
        debug_info={"feature": "backup_server_restore_destroy", "restore_id": job.id, "kind": target.kind,
                    "vmid": target.vmid, "created_ids": target.created_ids},
    )


# ---------------------------------------------------------------- AWS
def helper_user_data(api_url: str, token: str) -> str:
    """EC2 user-data of the helper: ONLY the API URL and the one-time token. No keys of any kind."""
    return (
        "#!/bin/bash\n"
        "set -u\n"
        f"export RMM_BACKUP_API='{api_url}' RMM_BACKUP_TOKEN='{token}'\n"
        'for i in 1 2 3 4 5 6 7 8 9 10; do\n'
        '  curl -fsSL -H "X-Backup-Token: $RMM_BACKUP_TOKEN" "$RMM_BACKUP_API/backup/agent/restore/runner/" -o /root/rmm-restore.sh && break\n'
        "  sleep 15\n"
        "done\n"
        "exec bash /root/rmm-restore.sh >/var/log/rmm-restore.log 2>&1\n"
    )


def tags_for(restore_id: int, name: str = "") -> list[dict]:
    t = [{"Key": TAG_KEY, "Value": str(restore_id)}]
    if name:
        t.append({"Key": "Name", "Value": name})
    return t


def tag_filter(restore_id: int) -> list[dict]:
    return [{"Name": f"tag:{TAG_KEY}", "Values": [str(restore_id)]}]


def cleanup_actions(inv: dict) -> list[tuple[str, str]]:
    """The ordered destroy plan for an inventory of everything tagged rmm-restore=<id>:
    {"instances": [...], "volumes": [...], "images": [...], "snapshots": [...], "import_tasks": [...], "s3_keys": [...]}.
    Instances first (so volumes detach), then volumes, AMIs before their snapshots, import tasks, S3 objects last.
    Pure: nothing outside the inventory is ever named."""
    plan: list[tuple[str, str]] = []
    plan += [("cancel_import_task", i) for i in inv.get("import_tasks", [])]
    plan += [("terminate_instance", i) for i in inv.get("instances", [])]
    plan += [("deregister_image", i) for i in inv.get("images", [])]
    plan += [("delete_snapshot", i) for i in inv.get("snapshots", [])]
    plan += [("delete_volume", i) for i in inv.get("volumes", [])]
    plan += [("delete_s3_object", i) for i in inv.get("s3_keys", [])]
    return plan


def aws_fields(t: RestoreTarget, plan: dict) -> dict:
    """The keys of the helper's job document that are specific to AWS. No AWS key of any kind is in here: the volumes
    exist already (the backend made them), the upload URLs are pre-signed (single-purpose, expire with the restore)."""
    ids = t.created_ids or {}
    return {
        "volume_id": ids.get("volume", ""), "scratch_volume_id": ids.get("scratch_volume", ""),
        "security_group": t.security_group_id, "upload_urls": list(plan.get("upload_urls", [])), "part_mb": plan.get("part_mb", 64),
    }


def _aws_session(account: CloudAccount, region: str):
    import boto3   # lazy: only the scheduler process needs it

    s = boto3.session.Session(
        aws_access_key_id=account.access_key, aws_secret_access_key=account.secret_key, region_name=region,
    )
    if account.assume_role_arn:
        creds = s.client("sts").assume_role(RoleArn=account.assume_role_arn, RoleSessionName=f"rmm-restore")["Credentials"]
        s = boto3.session.Session(
            aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"], region_name=region,
        )
    return s


class AwsRestoreError(Exception):
    pass


def inventory(ec2, restore_id: int, s3=None, bucket: str = "") -> dict:
    """Everything carrying the tag rmm-restore=<id>, by asking AWS (never by trusting stored ids alone)."""
    flt = tag_filter(restore_id)
    inv = {"instances": [], "volumes": [], "images": [], "snapshots": [], "import_tasks": [], "s3_keys": []}
    for r in ec2.describe_instances(Filters=flt + [{"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]).get("Reservations", []):
        inv["instances"] += [i["InstanceId"] for i in r.get("Instances", [])]
    inv["volumes"] = [v["VolumeId"] for v in ec2.describe_volumes(Filters=flt).get("Volumes", [])]
    inv["images"] = [i["ImageId"] for i in ec2.describe_images(Owners=["self"], Filters=flt).get("Images", [])]
    inv["snapshots"] = [s["SnapshotId"] for s in ec2.describe_snapshots(OwnerIds=["self"], Filters=flt).get("Snapshots", [])]
    try:
        tasks = ec2.describe_import_image_tasks(Filters=[{"Name": "tag:" + TAG_KEY, "Values": [str(restore_id)]}]).get("ImportImageTasks", [])
        inv["import_tasks"] = [t["ImportTaskId"] for t in tasks if t.get("Status") in ("active",)]
    except Exception:  # noqa: BLE001 - older accounts / permissions: the other resources still get cleaned
        pass
    if s3 is not None and bucket:
        pre = f"rmm-restore/{restore_id}/"
        inv["s3_keys"] = [o["Key"] for o in s3.list_objects_v2(Bucket=bucket, Prefix=pre).get("Contents", [])]
    return inv


def destroy_tagged(ec2, restore_id: int, s3=None, bucket: str = "", log=lambda m: None) -> list[tuple[str, str]]:
    """Destroy everything tagged rmm-restore=<id>. Returns the plan that was executed."""
    inv = inventory(ec2, restore_id, s3, bucket)
    plan = cleanup_actions(inv)
    for action, rid in plan:
        try:
            if action == "cancel_import_task":
                ec2.cancel_import_task(ImportTaskId=rid)
            elif action == "terminate_instance":
                ec2.terminate_instances(InstanceIds=[rid])
            elif action == "deregister_image":
                ec2.deregister_image(ImageId=rid)
            elif action == "delete_snapshot":
                ec2.delete_snapshot(SnapshotId=rid)
            elif action == "delete_volume":
                _wait_volume_free(ec2, rid)
                ec2.delete_volume(VolumeId=rid)
            elif action == "delete_s3_object" and s3 is not None:
                s3.delete_object(Bucket=bucket, Key=rid)
            log(f"{action} {rid}")
        except Exception as e:  # noqa: BLE001 - keep going: one stuck resource must not hide the rest
            log(f"{action} {rid} failed: {e!r}")
    return plan


def _wait_volume_free(ec2, vid: str, tries: int = 40) -> None:
    for _ in range(tries):
        vols = ec2.describe_volumes(VolumeIds=[vid]).get("Volumes", [])
        if not vols or vols[0].get("State") == "available":
            return
        time.sleep(6)


def helper_ami(ssm) -> str:
    param = getattr(settings, "BACKUP_AWS_HELPER_AMI_PARAM", "/aws/service/canonical/ubuntu/server/22.04/stable/current/amd64/hvm/ebs-gp2/ami-id")
    return ssm.get_parameter(Name=param)["Parameter"]["Value"]


def start_aws_worker(target_id: int, action: str = "restore") -> bool:
    """Start the worker thread (scheduler process only). False = not started (not the scheduler, or already live)."""
    if not validation.DIRECT_WORKERS or target_id in LIVE_AWS:
        return False
    LIVE_AWS.add(target_id)
    threading.Thread(target=_aws_thread, args=(target_id, action), name=f"aws-restore-{target_id}", daemon=True).start()
    return True


LIVE_AWS: set[int] = set()


def _aws_thread(target_id: int, action: str) -> None:
    from django.db import connection

    try:
        t = RestoreTarget.objects.select_related("restore", "cloud_account", "restore__backend").get(pk=target_id)
        AwsWorker(t).run() if action == "restore" else AwsWorker(t).destroy()
    except Exception as e:  # noqa: BLE001 - never leave a target hanging
        try:
            t = RestoreTarget.objects.get(pk=target_id)
            if t.status in RestoreTarget.ACTIVE:
                set_target(t, "error", f"AWS worker failed: {e!r}"[:1500])
        except Exception:  # noqa: BLE001
            pass
    finally:
        LIVE_AWS.discard(target_id)
        connection.close()


class AwsWorker:
    """The AWS restore, in a thread. Every created resource is tagged rmm-restore=<restore id>; on ANY failure,
    cancel or the 6 h cap, everything carrying that tag is destroyed."""

    def __init__(self, target: RestoreTarget, session=None):
        self.t = target
        self.job = target.restore
        self.rid = self.job.id
        self.session = session
        self.deadline = (target.created_time or timezone.now()) + timedelta(hours=HARD_CAP_HOURS)
        self.lines: list[str] = []

    # -- plumbing
    def log(self, msg: str) -> None:
        self.lines.append(f"{timezone.now():%H:%M:%S} {msg}")
        self.t.log = "\n".join(self.lines)[-60000:]
        self.t.save(update_fields=["log"])

    def clients(self):
        s = self.session or _aws_session(self.t.cloud_account, self.t.region)
        return s.client("ec2"), s.client("s3"), s.client("ssm")

    def check(self, run: ValidationRun | None = None) -> None:
        run = run or self.t.validation_run
        if run is not None:
            run.refresh_from_db(fields=["cancel_requested"])
            if run.cancel_requested:
                raise AwsRestoreError("cancelled by an operator")
        if timezone.now() > self.deadline:
            raise AwsRestoreError(f"hard cap of {HARD_CAP_HOURS} h reached")

    def remember(self, key: str, value) -> None:
        ids = dict(self.t.created_ids or {})
        ids[key] = value
        self.t.created_ids = ids
        self.t.save(update_fields=["created_ids"])

    def wait(self, fn, ok, what: str, every: int = 10, limit_s: int = 3600, run=None):
        t0 = time.monotonic()
        while True:
            self.check(run)
            v = fn()
            if ok(v):
                return v
            if time.monotonic() - t0 > limit_s:
                raise AwsRestoreError(f"timed out waiting for {what}")
            time.sleep(every)

    # -- the restore
    def run(self) -> None:
        t = self.t
        ec2, s3, ssm = self.clients()
        bucket = getattr(settings, "BACKUP_AWS_IMPORT_BUCKET", "")
        set_target(t, "running")
        try:
            self._restore(ec2, s3, ssm, bucket)
        except Exception as e:  # noqa: BLE001
            cancelled = "cancelled" in str(e)
            self.log(f"{'CANCELLED' if cancelled else 'FAILED'}: {e}")
            self.log("destroying everything tagged " + f"{TAG_KEY}={self.rid}")
            try:
                plan = destroy_tagged(ec2, self.rid, s3, bucket, self.log)
                self.log(f"cleanup: {len(plan)} resource(s)")
            except Exception as ce:  # noqa: BLE001
                self.log(f"cleanup failed: {ce!r}; destroy it from the restore page")
            t.refresh_from_db()
            set_target(t, "cancelled" if cancelled else "error", str(e))
            self._close_run(error=True)

    def _close_run(self, error=False) -> None:
        run = ValidationRun.objects.filter(pk=self.t.validation_run_id).first()
        if run is not None and run.status not in validation.FINISHED:
            validation.finish(run, "cancelled" if "cancel" in (self.t.error or "") else "error", self.t.error or "closed")

    def _restore(self, ec2, s3, ssm, bucket: str) -> None:
        t, job = self.t, self.job
        windows = t.os == "windows"
        if windows and not bucket:
            raise AwsRestoreError("Windows import needs settings.BACKUP_AWS_IMPORT_BUCKET (an S3 bucket in the target region)")
        sn = ec2.describe_subnets(SubnetIds=[t.subnet_id])["Subnets"][0]
        az = sn["AvailabilityZone"]
        # run record: the helper reports through it (events, log, cancel), authenticated by its one-time token
        iso = {"mode": "no-network", "rule_name": "security group", "allow_ips": [], "allow_hosts": [], "allow_ports": [], "bridge": "", "subnet": ""}
        plan = {"restore_id": self.rid, "source_host": job.host, "os": t.os, "run_tag": t.source_run_id, "disk_gb": t.disk_gb,
                "keep": t.keep, "isolation": iso, "max_restore_gb": t.disk_gb, "action": "restore", "aws": True}
        run = ValidationRun.objects.create(
            client=job.client, backend=job.backend, mode="restore", source_agent_id=job.agent_id, snapshot_id=job.snapshot_id,
            template_name="aws restore", pve_agent_id=f"aws:{t.id}", status="dispatched", evidence={"plan": plan},
            token=secrets.token_hex(32), token_expires=timezone.now() + timedelta(hours=AWS_TOKEN_TTL_HOURS),
            dispatched_at=timezone.now(),
        )
        t.validation_run = run
        t.save(update_fields=["validation_run"])
        gb = t.disk_gb
        vol = ec2.create_volume(
            AvailabilityZone=az, Size=gb, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": tags_for(self.rid, f"rmmr-{self.rid}-target")}],
        )["VolumeId"]
        self.remember("volume", vol)
        scratch = ""
        if windows:
            scratch = ec2.create_volume(
                AvailabilityZone=az, Size=int(gb * 2.3) + 10, VolumeType="gp3",
                TagSpecifications=[{"ResourceType": "volume", "Tags": tags_for(self.rid, f"rmmr-{self.rid}-scratch")}],
            )["VolumeId"]
            self.remember("scratch_volume", scratch)
        upload = None
        if windows:
            key = f"rmm-restore/{self.rid}/disk.vmdk"
            part_mb = max(64, -(-int(gb * 1024 * 1.2) // 9000))
            nparts = -(-int(gb * 1024 * 1.2) // part_mb) + 2
            mp = s3.create_multipart_upload(Bucket=bucket, Key=key)
            upload = {"key": key, "upload_id": mp["UploadId"], "part_mb": part_mb, "nparts": nparts}
            urls = [s3.generate_presigned_url("upload_part", Params={"Bucket": bucket, "Key": key, "UploadId": mp["UploadId"], "PartNumber": i + 1}, ExpiresIn=HARD_CAP_HOURS * 3600)
                    for i in range(nparts)]
            self.remember("s3_upload", {"bucket": bucket, **{k: upload[k] for k in ("key", "upload_id")}})
            run_plan = dict(run.evidence["plan"], part_mb=part_mb, upload_urls=urls)
            run.evidence = {"plan": run_plan}
            run.save(update_fields=["evidence"])
        self.log(f"volume {vol} created in {az}")
        ami = helper_ami(ssm)
        ud = helper_user_data(logic.api_base_url(), run.token)
        helper = ec2.run_instances(
            ImageId=ami, InstanceType=getattr(settings, "BACKUP_AWS_HELPER_TYPE", "t3.large"), MinCount=1, MaxCount=1,
            SubnetId=t.subnet_id, SecurityGroupIds=[t.security_group_id], UserData=ud,
            BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 16, "VolumeType": "gp3", "DeleteOnTermination": True}}],
            MetadataOptions={"HttpTokens": "required"}, InstanceInitiatedShutdownBehavior="terminate",
            TagSpecifications=[{"ResourceType": rt, "Tags": tags_for(self.rid, f"rmmr-{self.rid}-helper")} for rt in ("instance", "volume")],
        )["Instances"][0]["InstanceId"]
        self.remember("helper", helper)
        self.log(f"helper instance {helper} launched")
        self.wait(lambda: ec2.describe_instances(InstanceIds=[helper])["Reservations"][0]["Instances"][0]["State"]["Name"],
                  lambda s: s == "running", "the helper to run", limit_s=900, run=run)
        ec2.attach_volume(VolumeId=vol, InstanceId=helper, Device="/dev/sdf")
        if scratch:
            ec2.attach_volume(VolumeId=scratch, InstanceId=helper, Device="/dev/sdg")
        self.log("volume(s) attached; the helper is restoring")
        # the helper reports through the run; its status is set by the report endpoint (validation.conclude path)
        run = self.wait(lambda: ValidationRun.objects.get(pk=run.pk), lambda r: r.status in validation.FINISHED,
                        "the helper to finish", every=20, limit_s=HARD_CAP_HOURS * 3600, run=run)
        if run.status != "ok":
            raise AwsRestoreError(f"the helper reported {run.status}: {run.message}")
        etags = ((run.evidence or {}).get("runner") or {}).get("etags") or []
        if windows:
            ec2.terminate_instances(InstanceIds=[helper])   # the VMDK is uploaded; nothing more for the helper to do
            self.remember("helper", "")
            if not etags:
                raise AwsRestoreError("the helper uploaded nothing")
            parts = [{"ETag": e, "PartNumber": i + 1} for i, e in enumerate(etags)]
            s3.complete_multipart_upload(Bucket=bucket, Key=upload["key"], UploadId=upload["upload_id"], MultipartUpload={"Parts": parts})
            task = ec2.import_image(
                Description=f"rmm-restore {self.rid}", Platform="Windows", LicenseType="BYOL",
                DiskContainers=[{"Format": "VMDK", "UserBucket": {"S3Bucket": bucket, "S3Key": upload["key"]}}],
                TagSpecifications=[{"ResourceType": "import-image-task", "Tags": tags_for(self.rid)}],
            )["ImportTaskId"]
            self.remember("import_task", task)
            self.log(f"import task {task}")
            tk = self.wait(lambda: ec2.describe_import_image_tasks(ImportTaskIds=[task])["ImportImageTasks"][0],
                           lambda x: x.get("Status") in ("completed", "deleted") or x.get("StatusMessage", "").startswith("ClientError"),
                           "the image import", every=30, limit_s=HARD_CAP_HOURS * 3600, run=None)
            if tk.get("Status") != "completed":
                raise AwsRestoreError(f"import-image ended {tk.get('Status')}: {tk.get('StatusMessage', '')}")
            image = tk["ImageId"]
            ec2.create_tags(Resources=[image], Tags=tags_for(self.rid, f"rmmr-{self.rid}"))
            s3.delete_object(Bucket=bucket, Key=upload["key"])
        else:
            snap = ec2.create_snapshot(VolumeId=vol, Description=f"rmm-restore {self.rid}",
                                       TagSpecifications=[{"ResourceType": "snapshot", "Tags": tags_for(self.rid)}])["SnapshotId"]
            self.remember("snapshot", snap)
            self.wait(lambda: ec2.describe_snapshots(SnapshotIds=[snap])["Snapshots"][0]["State"], lambda s: s == "completed",
                      "the snapshot", every=15, limit_s=7200)
            boot = ((run.evidence or {}).get("runner") or {}).get("boot") or "bios"
            image = ec2.register_image(
                Name=f"rmm-restore-{self.rid}-{int(time.time())}", Architecture="x86_64", VirtualizationType="hvm", RootDeviceName="/dev/xvda",
                BootMode="uefi" if boot == "uefi" else "legacy-bios", EnaSupport=True,
                BlockDeviceMappings=[{"DeviceName": "/dev/xvda", "Ebs": {"SnapshotId": snap, "VolumeType": "gp3", "DeleteOnTermination": True}}],
                TagSpecifications=[{"ResourceType": "image", "Tags": tags_for(self.rid, f"rmmr-{self.rid}")}],
            )["ImageId"]
            self.wait(lambda: ec2.describe_images(ImageIds=[image])["Images"][0]["State"], lambda s: s == "available", "the AMI", every=15, limit_s=1800)
        self.remember("ami", image)
        self.log(f"image {image} ready; launching the instance")
        inst = ec2.run_instances(
            ImageId=image, InstanceType=t.instance_type, MinCount=1, MaxCount=1, SubnetId=t.subnet_id,
            SecurityGroupIds=[t.security_group_id], MetadataOptions={"HttpTokens": "required"},
            InstanceInitiatedShutdownBehavior="stop",
            TagSpecifications=[{"ResourceType": rt, "Tags": tags_for(self.rid, f"rmmr-{self.rid}-{job.host}"[:60])} for rt in ("instance", "volume")],
        )["Instances"][0]["InstanceId"]
        self.remember("instance", inst)
        if (self.t.created_ids or {}).get("helper"):
            ec2.terminate_instances(InstanceIds=[helper])   # snapshot -> AMI -> final instance -> THEN the helper goes
            self.remember("helper", "")
        # the data volume has served its purpose (the snapshot / import holds the data)
        for k in ("volume", "scratch_volume"):
            v = (self.t.created_ids or {}).get(k)
            if v:
                try:
                    _wait_volume_free(ec2, v)
                    ec2.delete_volume(VolumeId=v)
                    self.remember(k, "")
                except Exception as e:  # noqa: BLE001
                    self.log(f"could not delete {v}: {e!r}")
        self.log(f"instance {inst} launched (the agent in it is disabled)")
        self.t.refresh_from_db()
        if not t.keep:
            self.log("keep is off: destroying everything again")
            destroy_tagged(ec2, self.rid, s3, bucket, self.log)
            set_target(t, "ok", "restore verified and removed again (keep was off)")
            return
        set_target(t, "ok", f"instance {inst} launched from {image}")

    def destroy(self) -> None:
        ec2, s3, _ = self.clients()
        bucket = getattr(settings, "BACKUP_AWS_IMPORT_BUCKET", "")
        plan = destroy_tagged(ec2, self.rid, s3, bucket, self.log)
        self.t.status, self.t.destroyed_at = "destroyed", timezone.now()
        self.t.save(update_fields=["status", "destroyed_at"])
        self.log(f"destroyed {len(plan)} resource(s)")
