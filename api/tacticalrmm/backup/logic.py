"""Coverage, dispatch and the job document an agent runner receives.

Coverage rule (one place, used by the Hosts tab, the scheduler and "run now"):

    a host is covered by a job when
        the job is in scope for the host (job.client empty or == host's client,
                                          job.site empty or == host's site)
    and the host's OS matches job.os_target
    and (job.target_mode == "servers" and the host is a server  OR  agent_id in job.target_agents)
    and agent_id not in job.exclude_agents

"Edit a host" in the UI therefore only ever touches target_agents / exclude_agents of the jobs in
scope — there is no per-host copy of a job that can drift from it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Iterable
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from .crypto import encrypt
from .models import (
    BackupPolicy,
    BackupPolicyHostOverride,
    BackupRepoKey,
    BackupRun,
    BrowseRequest,
    MediaScan,
    RestoreJob,
    StorageBackend,
)

if TYPE_CHECKING:
    from agents.models import Agent

RUNNER_DIR = Path(__file__).resolve().parent / "runners"
RUNNERS = {
    "linux": ("RMM Backup runner (Linux)", "shell", "linux.sh"),
    "windows": ("RMM Backup runner (Windows)", "powershell", "windows.ps1"),
    # engine 'winimg' (Windows image tool on the host): same report protocol, no repository, see runners/winimg.ps1
    "winimg": ("RMM Backup runner (winimg)", "powershell", "winimg.ps1"),
    # restore validation: runs as root on a Proxmox host (a Linux agent), see validation.py
    "proxmox": ("RMM Validation runner (Proxmox)", "shell", "proxmox-validate.sh"),
    # browse inside a disk image of a snapshot: runs as root on a Proxmox host, see imagebrowse.py
    "proxmox-image": ("RMM Image browse runner (Proxmox)", "shell", "proxmox-imount.sh"),
    # whole-server restore onto an EC2 helper instance; fetched by the instance with its one-time token, never a TRMM Script
    "aws-helper": ("RMM AWS restore helper", "shell", "aws-helper.sh"),
}
_INCLUDE = re.compile(r"^#@include (\S+\.sh)\s*$", re.M)


def runner_text(filename: str, _depth: int = 0) -> str:
    """The text of a runner, with `#@include <file>.sh` lines replaced by that file (from the same folder).

    The shared restore engine and the Proxmox restore flow are separate files so they can be read and tested alone;
    the script that goes out to a host is always ONE self-contained text (nothing is fetched at run time)."""
    text = (RUNNER_DIR / filename).read_text()
    if _depth > 3:
        raise ValueError("runner includes nested too deeply")
    return _INCLUDE.sub(lambda m: runner_text(m.group(1), _depth + 1), text)
TOKEN_TTL_HOURS = 30
PENDING_GIVE_UP_HOURS = 20  # an agent offline this long after its slot = the night is missed
# the runners wait up to this long for another backup on the same host (runners/*: 7200 s)
logger = logging.getLogger(__name__)
LOCK_WAIT_MINUTES = 120
# The agent's runscript treats timeout as whole seconds and 0/absent as "expire at once" (the Go agent is not in this
# repo; Agent.run_script always sends the field), so "no limit" is sent as this ceiling instead: 30 days.
NO_LIMIT_AGENT_SECONDS = 30 * 24 * 3600


def run_timeout_minutes(policy) -> int | None:
    """The per-run limit in minutes (without lock wait), or None when the job has no limit (null or 0)."""
    m = getattr(policy, "timeout_minutes", None) if policy is not None else 360
    return int(m) if m else None


def agent_timeout_seconds(policy) -> int:
    m = run_timeout_minutes(policy)
    return NO_LIMIT_AGENT_SECONDS if m is None else (m + LOCK_WAIT_MINUTES) * 60


# --------------------------------------------------------------------------- safety

def agent_allowlist() -> set[str] | None:
    """RMM_BACKUP_AGENT_ALLOWLIST=agent_id,agent_id limits dispatch to those agents.

    Set on dev, whose database is a copy of production: no job there may ever reach an agent that
    is not a lab machine, whatever the job's scope says. Unset in production.
    """
    raw = os.environ.get("RMM_BACKUP_AGENT_ALLOWLIST", "").strip()
    if not raw:
        return None
    return {a.strip() for a in raw.split(",") if a.strip()}


def dispatch_allowed(agent_id: str) -> bool:
    allow = agent_allowlist()
    return allow is None or agent_id in allow


# --------------------------------------------------------------------------- coverage

def agent_os(agent: "Agent") -> str:
    return agent.plat if agent.plat in ("linux", "windows") else ""


def job_in_scope_for(job: BackupPolicy, agent: "Agent") -> bool:
    site = agent.site
    if job.client_id and job.client_id != site.client_id:
        return False
    if job.site_id and job.site_id != site.id:
        return False
    return True


def job_covers(job: BackupPolicy, agent: "Agent") -> bool:
    if not job_in_scope_for(job, agent):
        return False
    os_ = agent_os(agent)
    if not os_ or (job.os_target != "any" and job.os_target != os_):
        return False
    if agent.agent_id in (job.exclude_agents or []):
        return False
    if agent.agent_id in (job.target_agents or []):
        return True
    return job.target_mode == "servers" and agent.monitoring_type == "server"


def jobs_for_agent(agent: "Agent", jobs: Iterable[BackupPolicy]) -> list[BackupPolicy]:
    return [j for j in jobs if job_covers(j, agent)]


def set_host_membership(job: BackupPolicy, agent_id: str, agent: "Agent", include: bool) -> bool:
    """Make `job_covers(job, agent) == include` with the smallest change. Returns True if changed."""
    tgt = list(job.target_agents or [])
    exc = list(job.exclude_agents or [])
    before = (list(tgt), list(exc))
    if include:
        if agent_id in exc:
            exc.remove(agent_id)
        job.target_agents, job.exclude_agents = tgt, exc
        if not job_covers(job, agent) and agent_id not in tgt:
            tgt.append(agent_id)
    else:
        if agent_id in tgt:
            tgt.remove(agent_id)
        job.target_agents, job.exclude_agents = tgt, exc
        if job_covers(job, agent) and agent_id not in exc:
            exc.append(agent_id)
    job.target_agents, job.exclude_agents = tgt, exc
    return (tgt, exc) != before


# --------------------------------------------------------------------------- repo + job doc

def slug(value: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return s or "unnamed"


def repo_key_for(backend: StorageBackend, agent: "Agent") -> BackupRepoKey:
    key = BackupRepoKey.objects.filter(backend=backend, agent_id=agent.agent_id).first()
    if key:
        return key
    client = agent.site.client.name if agent.site_id else "no-client"
    return BackupRepoKey.objects.create(
        backend=backend,
        agent_id=agent.agent_id,
        host=agent.hostname,
        repo_path=f"{slug(client)}/{slug(agent.hostname)}-{agent.agent_id[:6].lower()}",
        password_enc=encrypt(secrets.token_urlsafe(32)),
    )


def api_base_url() -> str:
    """The URL agents use to reach this API: settings, then env, then the docker API_HOST."""
    url = getattr(settings, "BACKUP_API_URL", "") or os.environ.get("RMM_BACKUP_API_URL", "")
    if url:
        return url.rstrip("/")
    host = os.environ.get("API_HOST") or settings.ALLOWED_HOSTS[0]
    return f"https://{host}"


def _dest_doc(dest: StorageBackend) -> dict:
    return {
        "provider": dest.provider,
        "host": dest.host,
        "port": dest.port or 0,
        "share": dest.share,
        "path": dest.path,
        "region": dest.region,
        "endpoint": dest.endpoint,
        "username": dest.username,
        "secret": dest.secret,
        "tls": dest.tls,
    }


# --------------------------------------------------------------------------- effective settings

class EffectiveSettingsError(ValueError):
    """The merged job + host settings are not something a runner may be given; the message is shown to the operator."""


# code defaults: the bottom layer of the merge
SETTING_DEFAULTS = {
    "scheduled": True,
    "backuptype": "files",
    "include_systemstate": False,
    "all_drives": False,
    "paths": [],
    "excludes": [],
    "consistency": "none",
    "db_hooks": [],
    "include_docker_config": False,
    "include_media": "none",
    "media_paths": [],
    "notify_mode": "none",
}
OVERRIDE_FIELDS = tuple(SETTING_DEFAULTS)

MEDIA_MODES = ("none", "all", "selected")
MEDIA_KINDS = ("removable", "network", "fixed")

# The Windows file paths a job gets when it names none (in this order). The runner skips, with one log line each, any
# that does not exist on the host at run time (never an error); with all_drives on, every fixed volume root is added.
WINDOWS_DEFAULT_PATHS = ["C:\\Users", "C:\\ProgramData", "C:\\inetpub", "C:\\Shares", "C:\\srv"]


def policy_settings(job: BackupPolicy, os_: str) -> dict:
    """The job's own values for one agent OS (paths and excludes are per OS)."""
    win = os_ == "windows"
    return {
        "scheduled": True,
        "backuptype": job.backuptype,
        "include_systemstate": bool(job.include_systemstate),
        "all_drives": bool(job.all_drives),
        "paths": list(job.windows_paths if win else job.paths) or [],
        "excludes": list(job.windows_excludes if win else job.excludes) or [],
        "consistency": job.consistency,
        "db_hooks": list(job.db_hooks or []),
        "include_docker_config": bool(job.include_docker_config),
        "include_media": job.include_media or "none",
        "media_paths": list(job.media_paths or []),
        "notify_mode": job.notify_mode,
    }


def validate_effective(eff: dict, job: BackupPolicy, os_: str) -> None:
    """Server-side rules for the merged result (the serializer applies the same ones to the job itself)."""
    bt = eff["backuptype"]
    if bt in ("image", "both") and eff["consistency"] not in ("crash", "app"):
        raise EffectiveSettingsError("Image backups need a snapshot: set consistency to crash or app.")
    # a Windows "system state only" job (type files + the checkbox, no paths; also what migration 0020 makes of an old
    # type-systemstate job) needs no paths
    state_only = os_ == "windows" and eff["include_systemstate"] and bt == "files"
    if not state_only and not eff["all_drives"] and not eff["paths"]:
        raise EffectiveSettingsError("No paths to back up: add a path or choose all drives.")
    if eff["notify_mode"] not in ("none", "fail", "always"):
        raise EffectiveSettingsError("notify_mode must be none, fail or always.")
    if eff["include_media"] not in MEDIA_MODES:
        raise EffectiveSettingsError("include_media must be none, all or selected.")
    if eff["include_media"] == "selected" and not eff["media_paths"]:
        raise EffectiveSettingsError("Removable & network media is set to 'only the media I select' but none is selected.")


def effective_settings(
    job: BackupPolicy,
    agent_id: str,
    *,
    os_: str | None = None,
    override=None,
    validate: bool = True,
) -> dict:
    """The settings one host runs one job with.

    Merge order, lowest to highest:
      1. code defaults (SETTING_DEFAULTS)
      2. the job (paths / excludes taken for the agent's OS)
      3. the host's BackupPolicyHostOverride, every field that is not null. When the override sets
         paths, all_drives becomes False for that host (the picked drives are the list), unless the
         override itself sets all_drives.
      4. server-side validation of the merged result (EffectiveSettingsError)
      5. BREAK-GLASS, applied by the runner on the agent, not here: an RMM_BACKUP_* variable in the
         agent's own environment still wins over everything the document says.
    """
    if os_ is None:
        from agents.models import Agent

        plat = Agent.objects.filter(agent_id=agent_id).values_list("plat", flat=True).first()
        os_ = plat if plat in ("linux", "windows") else ""
    if override is None:
        override = BackupPolicyHostOverride.objects.filter(policy=job, agent_id=agent_id).first()
    eff = dict(SETTING_DEFAULTS)
    eff.update(policy_settings(job, os_))
    if override is not None:
        for f in OVERRIDE_FIELDS:
            if f == "media_paths":
                continue   # follows include_media below: null include_media = inherit both
            v = getattr(override, f)
            if v is not None:
                eff[f] = v
        if override.include_media is not None:
            eff["media_paths"] = list(override.media_paths or [])
        if override.paths is not None and override.all_drives is None:
            eff["all_drives"] = False
    if eff["backuptype"] == "systemstate":
        # legacy value (before migration 0020 / from an old client): the same as files + the checkbox
        eff["backuptype"] = "files"
        eff["include_systemstate"] = True
    if os_ == "windows" and not eff["paths"] and not eff["all_drives"]:
        # a system-state-only job needs no paths; any other Windows job with none gets the default set
        if not (eff["include_systemstate"] and eff["backuptype"] == "files"):
            eff["paths"] = list(WINDOWS_DEFAULT_PATHS)
    if eff["include_media"] != "selected":
        eff["media_paths"] = []   # "all" needs no list and "none" has none: whatever was stored is ignored
    if os_ != "windows":
        eff["include_systemstate"] = False   # a Windows-only feature (the Linux runner logs and skips); never an error for a mixed-OS job
    if validate:
        validate_effective(eff, job, os_)
    return eff


def unscheduled_agent_ids(job: BackupPolicy) -> set[str]:
    """Hosts whose effective `scheduled` is False for this job (the scheduler skips them; run-now still works)."""
    return set(
        BackupPolicyHostOverride.objects.filter(policy=job, scheduled=False).values_list("agent_id", flat=True)
    )


def parent_snapshot(run: BackupRun) -> str | None:
    """Full id of the newest ok/warn run of the same job+agent, or None. Restic's delta is measured against it."""
    prev = (
        BackupRun.objects.filter(policy_id=run.policy_id, agent_id=run.agent_id, status__in=["ok", "warn"])
        .exclude(pk=run.pk).exclude(snapshot_id="")
        .order_by("-created_time").only("snapshot_id").first()
    )
    return prev.snapshot_id if prev and HEX64.match(prev.snapshot_id) else None


def job_document(run: BackupRun, agent: "Agent") -> dict:
    """Everything the runner needs. Only ever served to the holder of this run's token.

    The job-specific settings are the EFFECTIVE ones for this host (job + host override); raises
    EffectiveSettingsError when the merged result is invalid.
    """
    job: BackupPolicy = run.policy
    dest: StorageBackend = run.backend
    key = repo_key_for(dest, agent)
    os_ = agent_os(agent)
    eff = effective_settings(job, agent.agent_id, os_=os_)
    weekday = timezone.now().astimezone(ZoneInfo(job.timezone or "UTC")).weekday()
    return {
        "run_id": run.id,
        "host": agent.hostname,
        "os": os_,
        "job": job.name,
        "paths": eff["paths"],
        "excludes": eff["excludes"],
        "keep_daily": job.keep_daily,
        "keep_weekly": job.keep_weekly,
        "keep_monthly": job.keep_monthly,
        # weekly heavy work on Sundays: prune + read a slice of the data back
        "prune": weekday == 6,
        "check_subset": "1/30" if weekday == 6 else "",
        "limit_upload_kib": dest.bandwidth_kbps,
        # effective settings; the env doc turns these into RMM_BACKUP_* style keys (J_RMM_BACKUP_* in the shell)
        "rmm_backup_consistency": eff["consistency"],
        "rmm_backup_backuptype": eff["backuptype"],
        "rmm_backup_include_systemstate": eff["include_systemstate"],
        "rmm_backup_all_drives": eff["all_drives"],
        "rmm_backup_job_id": job.id,
        "rmm_backup_parent": parent_snapshot(run),
        "rmm_backup_db_hooks": json.dumps(eff["db_hooks"] or [], separators=(",", ":")),
        "rmm_backup_freeze_max": job.freeze_max_seconds,
        "rmm_backup_cow_percent": job.cow_percent,
        "rmm_backup_include_docker": eff["include_docker_config"],
        "rmm_backup_include_media": eff["include_media"],
        "rmm_backup_media_paths": json.dumps(eff["media_paths"] or [], separators=(",", ":")),
        "dest": _dest_doc(dest),
        "repo_path": key.repo_path,
        "repo_password": key.password,
        "tools": TOOLS,
    }


def existing_repo_key(backend: StorageBackend, agent_id: str) -> BackupRepoKey | None:
    """Browse and restore never mint a repository key: no key means no repository to read."""
    return BackupRepoKey.objects.filter(backend=backend, agent_id=agent_id).first()


def repo_agent_id(obj, agent: "Agent") -> str | None:
    """Whose repository a browse/restore runner opens. Normally the agent's own; a restore of files from inside an
    image restores on the TARGET agent from the extract snapshot, which lives in the SOURCE host's repository."""
    if isinstance(obj, RestoreJob) and obj.kind == "imagefiles":
        if obj.image_session_id and obj.image_session.engine == "winimg":
            return obj.agent_id   # the winimg host has no repository: the extract snapshot lives in the TARGET's
        return obj.image_session.source_agent_id if obj.image_session_id else None
    if isinstance(obj, RestoreJob) and obj.kind in ("server", "systemstate"):
        return obj.agent_id   # the SOURCE server's repository, even when another agent runs the restore
    return agent.agent_id


def read_document(obj, agent: "Agent") -> dict | None:
    """The document for a list or restore runner (a BrowseRequest or a RestoreJob).

    Only repository access plus the read-only task. No job paths, no retention, no hooks.
    """
    dest = obj.backend
    owner = repo_agent_id(obj, agent)
    key = existing_repo_key(dest, owner) if dest and owner else None
    if key is None:
        return None
    doc = {
        "run_id": obj.id,
        "host": agent.hostname,
        "os": agent_os(agent),
        "snapshot_id": obj.snapshot_id,
        "dest": _dest_doc(dest),
        "repo_path": key.repo_path,
        "repo_password": key.password,
        "tools": TOOLS,
        "limit_upload_kib": 0,
    }
    if isinstance(obj, BrowseRequest):
        doc.update({"mode": "list", "job": f"browse {obj.op}", "op": obj.op, "path": obj.path})
    elif obj.kind == "server":
        from . import serverrestore

        doc.update(
            {
                "mode": "restore",
                "target_path": obj.target_path,
                "overwrite": bool(obj.overwrite),
                **serverrestore.job_fields_for_agent(obj, agent_os(agent)),
            }
        )
    elif obj.kind == "systemstate":
        doc.update(
            {
                "mode": "restore",
                "job": "restore system state",
                "kind": "systemstate",
                "source_host": obj.host,   # the machine name wbadmin must be given (and the file-based path checks); the runner compares it with its own
                "authoritative_sysvol": bool(obj.authoritative_sysvol),
                "paths": [],
                "target_path": "",
                "overwrite": False,
            }
        )
    elif obj.kind == "imagefiles":
        # the ordinary files restore, from the extract snapshot (paths below the host's staging folder)
        from . import imagebrowse

        host = obj.image_session.exec_host if obj.image_session_id else None
        winimg = bool(obj.image_session_id) and obj.image_session.engine == "winimg"
        if (host is None and not winimg) or not obj.extract_snapshot_id:
            return None
        doc.update(
            {
                "snapshot_id": obj.extract_snapshot_id,
                "mode": "restore",
                "job": "restore files from an image",
                "kind": "files",
                "paths": [] if winimg else imagebrowse.extract_snapshot_paths(host, obj),   # winimg: the whole extract snapshot
                "target_path": obj.target_path,
                "overwrite": bool(obj.overwrite),
            }
        )
    else:
        doc.update(
            {
                "mode": "restore",
                "job": f"restore {obj.kind}",
                "kind": obj.kind,
                "paths": list(obj.paths or []),
                "target_path": obj.target_path,
                "overwrite": bool(obj.overwrite),
            }
        )
    return doc


# Pinned engine versions. The runner refuses a download whose SHA-256 differs.
TOOLS = {
    "restic_version": "0.20.0",
    "rclone_version": "1.76.0",
    "restic": {
        "linux-amd64": "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7",
        "linux-arm64": "1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef",
        "windows-amd64": "bba9061c3dce081701ab353ec8cb73a78be73b71a538aad560f2d1067602b7fe",
    },
    "rclone": {
        "linux-amd64": "b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7",
        "linux-arm64": "ee169016675e23a69d77240565133ff7dbc9b33d16fa8f7053d4af39f1eaeb78",
        "windows-amd64": "8b4fd2737ade4e70c057ef4a49deb7cffe94b0fb9d7587c189d149823f21a1dc",
    },
}


# --------------------------------------------------------------------------- dispatch

def runner_script(os_: str):
    """The hidden TRMM Script that carries the runner. Created/updated from the file on disk."""
    from scripts.models import Script

    name, shell, filename = RUNNERS[os_]
    body = runner_text(filename)
    script = Script.objects.filter(name=name, hidden=True).first()
    if script is None:
        script = Script.objects.create(
            name=name, shell=shell, script_body=body, hidden=True,
            category="Backup", description="Dispatched by the backup module. Do not edit here.",
            supported_platforms=["linux" if os_.startswith("proxmox") else ("windows" if os_ == "winimg" else os_)], default_timeout=21600,
        )
    elif script.script_body != body or script.shell != shell:
        script.script_body, script.shell = body, shell
        script.save(update_fields=["script_body", "shell"])
    return script


REAP_GRACE_MINUTES = 20
IN_FLIGHT = ("dispatched", "running")


def run_last_seen(run: BackupRun):
    return run.last_heartbeat or run.last_activity or run.started_at or run.dispatched_at or run.created_time


def reap_reason(run: BackupRun, agent, now=None, grace_minutes: int = REAP_GRACE_MINUTES):
    """None if the run is alive; else the reason text. Reaped when in flight and (agent offline/gone OR silent
    longer than the grace). An online agent that is heartbeating inside the grace is never touched."""
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    now = now or timezone.now()
    if run.status not in IN_FLIGHT:
        return None
    seen = run_last_seen(run)
    silent = now - seen if seen else None
    stale = silent is not None and silent > timedelta(minutes=grace_minutes)
    offline = agent is None or agent.status != AGENT_STATUS_ONLINE
    if not (stale or offline):
        return None
    # offline alone only counts once the run has been quiet a moment (a reboot blip should not kill a live run)
    if offline and not stale and (silent is None or silent <= timedelta(minutes=2)):
        return None
    minutes = int(silent.total_seconds() // 60) if silent is not None else grace_minutes
    return f"agent stopped reporting (no heartbeat for {minutes} minutes)"


def host_busy_run(agent_id: str, grace_minutes: int = REAP_GRACE_MINUTES):
    """The dispatched/running run that blocks a new one on this host, or None. A run past the grace
    period that the reaper would catch does not block."""
    now = timezone.now()
    for r in BackupRun.objects.filter(agent_id=agent_id, status__in=IN_FLIGHT).order_by("id"):
        seen = run_last_seen(r)
        if seen is not None and now - seen > timedelta(minutes=grace_minutes):
            continue
        return r
    return None


def reap_runs(grace_minutes: int = REAP_GRACE_MINUTES, dry: bool = False, log=None) -> int:
    """Mark zombie runs `error`. Idempotent: only runs still dispatched/running are looked at, and the
    update is conditional on that status so a run that finishes meanwhile is not overwritten."""
    from agents.models import Agent

    log = log or logger.info
    now = timezone.now()
    n = 0
    for run in BackupRun.objects.filter(status__in=IN_FLIGHT):
        agent = Agent.objects.filter(agent_id=run.agent_id).first()
        why = reap_reason(run, agent, now, grace_minutes)
        if why is None:
            continue
        n += 1
        log(f"{'would reap' if dry else 'reaped'} run {run.pk} {run.host} (agent {getattr(agent, 'status', 'gone')}): {why}")
        if dry:
            continue
        cur = BackupRun.objects.filter(pk=run.pk, status__in=IN_FLIGHT).first()
        if cur is not None:
            finish(cur, "error", why)
    return n


def new_run(job: BackupPolicy, agent: "Agent", trigger: str, dispatch_after=None) -> BackupRun:
    return BackupRun.objects.create(
        host=agent.hostname,
        agent_id=agent.agent_id,
        os=agent_os(agent),
        client=agent.site.client,
        site=agent.site,
        policy=job,
        backend=job.backend,
        trigger=trigger,
        status="pending",
        dispatch_after=dispatch_after or timezone.now(),
    )


def is_winimg(policy) -> bool:
    return getattr(policy, "engine", "restic") == "winimg"


def dispatch(run: BackupRun, agent: "Agent") -> bool:
    """Send the runner to the agent. Returns False (run stays pending) if the agent is offline."""
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    winimg = bool(run.policy) and is_winimg(run.policy)
    if not run.policy or (not run.backend and not winimg):   # winimg keeps its data on the host: no destination needed
        finish(run, "error", "job or destination was deleted before dispatch")
        return False
    if (run.backend is not None and not run.backend.enabled) or not run.policy.enabled:
        finish(run, "error", "job or destination is disabled")
        return False
    if winimg and run.os != "windows":
        finish(run, "error", "the winimg engine runs on Windows hosts only")
        return False
    if run.backend is not None and run.backend.provider == "nfs" and run.os == "windows" and not winimg:
        finish(run, "error", "NFS destinations are Linux-only; use SMB for Windows hosts")
        return False
    if not dispatch_allowed(agent.agent_id):
        finish(run, "error", "agent is not on this server's backup allowlist (RMM_BACKUP_AGENT_ALLOWLIST)")
        return False
    if agent.status != AGENT_STATUS_ONLINE:
        return False
    busy = host_busy_run(agent.agent_id)
    if busy is not None and busy.pk != run.pk:
        logger.info("host %s already has run %s in progress, skipped", run.host, busy.pk)
        finish(run, "error", f"host {run.host} already has run {busy.pk} in progress, skipped")
        return False

    script = runner_script("winimg" if winimg else run.os)
    run.token = secrets.token_hex(32)
    run.token_expires = timezone.now() + timedelta(hours=TOKEN_TTL_HOURS)
    run.status = "dispatched"
    run.dispatched_at = timezone.now()
    run.message = "sent to agent"
    run.save(update_fields=["token", "token_expires", "status", "dispatched_at", "message"])
    # no history row and no wait: the runner reports to /backup/agent/report/ on its own
    if run_timeout_minutes(run.policy) is None:
        logger.info("backup run %s: job has no timeout; agent script ceiling is %s days", run.pk, NO_LIMIT_AGENT_SECONDS // 86400)
    agent.run_script(
        scriptpk=script.pk,
        timeout=agent_timeout_seconds(run.policy),  # job time + host-lock wait; no-limit jobs get the 30-day ceiling
        wait=False,
        env_vars=[f"RMM_BACKUP_API={api_base_url()}", f"RMM_BACKUP_TOKEN={run.token}"],
    )
    return True


def finish(run: BackupRun, status: str, message: str) -> None:
    if run.cancel_requested and status in ("ok", "warn"):
        # Stop was pressed: whatever the runner managed to report, this run is cancelled and its snapshot is not counted
        status = "cancelled"
        message = f"cancelled by {run.cancel_reason or 'an operator'}; the snapshot of this run is not counted"
    extra = []
    if status == "cancelled":
        run.snapshot_id = ""
        run.systemstate_snapshot_id = ""
        run.snapshots = 0
        run.bytes_added = 0
        run.total_bytes = 0
        run.files_new = 0
        run.systemstate_bytes = run.systemstate_added = None
        extra = ["snapshot_id", "systemstate_snapshot_id", "snapshots", "bytes_added", "total_bytes", "files_new",
                 "systemstate_bytes", "systemstate_added"]
    run.status = status
    run.message = message[:2000]
    run.finished_at = timezone.now()
    run.token = None
    if run.progress_avg_bps is None and status in ("ok", "warn") and run.total_bytes and run.started_at:
        # no runner sample: the record of the speed is what the whole run moved over its duration
        from . import livelog

        run.progress_avg_bps = livelog.derive_avg(run.total_bytes, run.started_at, run.finished_at)
        if run.progress_avg_bps is not None:
            extra.append("progress_avg_bps")
    run.current_action = {"ok": "finished", "warn": "finished", "error": "failed", "cancelled": "cancelled"}.get(status, run.current_action)
    if status != "cancelled":
        run.progress_pct = 100.0 if status in ("ok", "warn") else run.progress_pct
    run.save(update_fields=["status", "message", "finished_at", "token", "current_action", "progress_pct", *extra])
    # every run ends with a forget (and on Sundays a prune): listings of that repository may be stale
    if run.backend_id and run.started_at and status in ("ok", "warn", "error"):
        invalidate_browse_cache(run.backend_id, run.agent_id)


# --------------------------------------------------------------------------- browse + restore
PENDING_BROWSE_MINUTES = 10        # a browse nobody picked up is dropped, the UI asks again
PENDING_RESTORE_GIVE_UP_HOURS = 24
RESTORE_TIMEOUT_MINUTES = 360
MAX_RESTORE_PATHS = 200
HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_WIN_BAD = re.compile(r'["<>|?*%&^!]')
_WIN_TARGET = re.compile(r"^[A-Za-z]:\\")
_LIN_FORBIDDEN_IMAGE = ("/dev", "/proc", "/sys")
LISTING_TYPES = ("file", "dir", "symlink", "dev", "chardev", "fifo", "socket", "irregular")


class RestoreValidationError(ValueError):
    """A restore request the API refuses (HTTP 400); the message is shown to the operator."""


def default_target(os_: str, restore_id, kind: str = "files") -> str:
    if os_ == "windows":
        return f"C:\\RMMRestore\\{restore_id}" + (".img" if kind == "image" else "")
    return f"/var/tmp/rmm-restore/{restore_id}" + (".img" if kind == "image" else "")


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent + "/")


def _clean_target(os_: str, target: str) -> str:
    """Syntax check of a target path on the agent's OS; returns it normalised."""
    if _CTRL.search(target):
        raise RestoreValidationError("target path contains control characters")
    if os_ == "windows":
        if not _WIN_TARGET.match(target) or target.startswith("\\\\"):
            raise RestoreValidationError("target path must be an absolute drive path like D:\\Restore")
        if _WIN_BAD.search(target[2:]) or ":" in target[2:]:
            raise RestoreValidationError("target path contains characters that are not allowed")
        if ".." in re.split(r"[\\/]+", target):
            raise RestoreValidationError("target path must not contain '..'")
        return target.rstrip("\\/") if len(target) > 3 else target
    if not target.startswith("/"):
        raise RestoreValidationError("target path must be absolute")
    if ".." in target.split("/"):
        raise RestoreValidationError("target path must not contain '..'")
    norm = re.sub(r"/+", "/", target)
    return norm.rstrip("/") or "/"


def validate_restore(
    *,
    snapshot_id,
    kind,
    paths,
    target_path,
    overwrite,
    confirm,
    hostname: str,
    os_: str,
    listed_paths=None,
    target_exists: bool | None = None,
    target_nonempty: bool | None = None,
) -> dict:
    """The rules for a restore. Raises RestoreValidationError; returns the cleaned request.

    listed_paths   the set of snapshot paths seen in cached listings of this snapshot (None = none cached,
                   which refuses every path: the operator must browse first)
    target_exists / target_nonempty   what the agent reported about the target, when known. The API
                   cannot see the agent's disk, so the runner enforces the same two rules again before
                   it writes (and fails the job); passing them here is for tests and future checks.
    Returned target_path is "" when the default (/var/tmp/rmm-restore/<id>) is wanted, or when
    overwrite=True (restore to the original paths).
    """
    if not isinstance(snapshot_id, str) or not HEX64.match(snapshot_id):
        raise RestoreValidationError("snapshot_id must be the full 64-character snapshot id (not 'latest')")
    if kind not in ("files", "image"):
        raise RestoreValidationError("kind must be files or image")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise RestoreValidationError("paths must be a non-empty list of snapshot paths")
    if len(paths) > MAX_RESTORE_PATHS:
        raise RestoreValidationError(f"at most {MAX_RESTORE_PATHS} paths per restore")
    clean_paths = []
    for p in paths:
        if not p.startswith("/") or _CTRL.search(p) or ".." in p.split("/"):
            raise RestoreValidationError(f"path must be absolute with no control characters or '..': {p[:200]!r}")
        p = re.sub(r"/+", "/", p)
        if len(p) > 1:
            p = p.rstrip("/")
        if p == "/":
            raise RestoreValidationError("restoring '/' as a whole is not allowed; pick folders or files")
        if p not in clean_paths:
            clean_paths.append(p)
    listed = listed_paths or set()
    for p in clean_paths:
        if p not in listed:
            raise RestoreValidationError(f"path is not in a cached listing of this snapshot; browse to it first: {p[:200]}")
    overwrite = overwrite is True
    target = (target_path or "").strip() if isinstance(target_path, str) else ""
    if kind == "image":
        if len(clean_paths) != 1:
            raise RestoreValidationError("an image restore takes exactly one image")
        if overwrite:
            raise RestoreValidationError("an image is only restored to a new file, never over anything (overwrite must be false)")
        if not target:
            target = ""   # default <default target>.img, chosen after the id exists
        else:
            target = _clean_target(os_, target)
            if os_ == "windows":
                if re.match(r"^[A-Za-z]:\\?$", target):
                    raise RestoreValidationError("image target must be a file path, not a drive")
            else:
                if any(_under(target, d) for d in _LIN_FORBIDDEN_IMAGE):
                    raise RestoreValidationError("image target must not be under /dev, /proc or /sys")
                if target == "/":
                    raise RestoreValidationError("image target must be a file path")
            if target_exists:
                raise RestoreValidationError("image target already exists; choose a new file name")
        return {"kind": kind, "paths": clean_paths, "target_path": target, "overwrite": False}
    # files
    if overwrite:
        if confirm != hostname or not hostname:
            raise RestoreValidationError(
                "restoring over the original files needs overwrite=true and confirm equal to the host name "
                f"({hostname})"
            )
        if target:
            raise RestoreValidationError("overwrite=true restores to the original paths; leave target_path empty")
        return {"kind": kind, "paths": clean_paths, "target_path": "", "overwrite": True}
    if target:
        target = _clean_target(os_, target)
        if os_ != "windows":
            if target == "/":
                raise RestoreValidationError("target '/' is the original location; use overwrite=true with the host name")
            if any(_under(target, d) for d in _LIN_FORBIDDEN_IMAGE):
                raise RestoreValidationError("target must not be under /dev, /proc or /sys")
        elif re.match(r"^[A-Za-z]:\\?$", target):
            raise RestoreValidationError("target must be a folder, not a drive root")
        if target_exists and target_nonempty:
            raise RestoreValidationError("target folder exists and is not empty; choose an empty or new folder")
        if target_exists and target_nonempty is None:
            raise RestoreValidationError("target exists; choose a new folder")
    return {"kind": kind, "paths": clean_paths, "target_path": target, "overwrite": False}


def newest_systemstate_snapshot(backend_id, agent_id):
    """(id, time) of the newest snapshot tagged `systemstate` in the cached snapshot listing of this host, or (None, None)."""
    br = find_cached_browse(backend_id, agent_id, "snapshots")
    best = None
    for sn in (br.result or {}).get("snapshots", []) if br else []:
        if "systemstate" in (sn.get("tags") or []) and (best is None or str(sn.get("time") or "") > str(best.get("time") or "")):
            best = sn
    return (best["id"], best.get("time")) if best else (None, None)


def snapshot_has_tag(backend_id, agent_id, snapshot_id, tag) -> bool:
    br = find_cached_browse(backend_id, agent_id, "snapshots")
    return any(sn.get("id") == snapshot_id and tag in (sn.get("tags") or []) for sn in (br.result or {}).get("snapshots", []) if br)


def validate_systemstate_restore(*, snapshot_id, confirm, acknowledge, hostname: str, target_os: str, source_os: str = "windows", authoritative=False) -> dict:
    """Rules for a system-state restore. OS-level and disruptive: Windows only, the full snapshot id, the typed host name
    of the machine that is restored AND an explicit acknowledgement. Raises RestoreValidationError."""
    if target_os != "windows" or source_os != "windows":
        raise RestoreValidationError("a system state restore is Windows-only; the target agent is not a Windows host")
    if not isinstance(snapshot_id, str) or not HEX64.match(snapshot_id):
        raise RestoreValidationError("systemstate_snapshot_id must be the full 64-character snapshot id")
    if not hostname or confirm != hostname:
        raise RestoreValidationError(f"a system state restore needs confirm equal to the host name ({hostname})")
    if acknowledge is not True:
        raise RestoreValidationError(
            "acknowledge_systemstate must be true: this restores registry, Active Directory and SYSVOL state and the "
            "server needs a reboot afterwards (it is not rebooted automatically)"
        )
    if authoritative not in (True, False):
        raise RestoreValidationError("authoritative_sysvol must be true or false")
    return {"kind": "systemstate", "paths": [], "target_path": "", "overwrite": False, "authoritative_sysvol": authoritative is True}


def _nonneg_int(v):
    """A non-negative int from a JSON number, else None (bools and junk are not sizes)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0 or v > 2**62:
        return None
    return int(v)


def clean_listing(op: str, data, skip_path: str = "", sizes=None) -> tuple[dict, bool]:
    """Whitelist and cap what a runner posted. Returns ({"entries"|"snapshots": [...]}, truncated).

    `sizes` (snapshots only) is the runner's optional {snapshot_id: bytes} map from
    `restic stats --mode restore-size`, used when a snapshot has no summary."""
    cap = BrowseRequest.MAX_ENTRIES
    if op == "ls":
        out, truncated = [], False
        for e in data if isinstance(data, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("path"), str):
                continue
            if skip_path and e["path"] == skip_path:   # restic lists the folder itself first
                continue
            if len(out) >= cap:
                truncated = True
                break
            size = e.get("size")
            out.append(
                {
                    "name": str(e.get("name") or e["path"].rsplit("/", 1)[-1])[:1024],
                    "path": e["path"][:4096],
                    "type": e.get("type") if e.get("type") in LISTING_TYPES else "file",
                    "size": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0,
                    "mtime": str(e.get("mtime") or "")[:40],
                }
            )
        return {"entries": out}, truncated
    snaps = []
    for e in data if isinstance(data, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get("id"), str) or not HEX64.match(e["id"]):
            continue
        summ = e.get("summary") if isinstance(e.get("summary"), dict) else {}
        # size = summary.total_bytes_processed: the LOGICAL size of everything in the snapshot (what a restore
        # would write), not what it costs in the repository. None (never 0) means "unknown".
        size = _nonneg_int(summ.get("total_bytes_processed"))
        if size is None and isinstance(sizes, dict):
            size = _nonneg_int(sizes.get(e["id"]))
        snaps.append(
            {
                "id": e["id"],
                "short_id": str(e.get("short_id") or e["id"][:8])[:16],
                "time": str(e.get("time") or "")[:40],
                "hostname": str(e.get("hostname") or "")[:255],
                "paths": [str(x)[:1024] for x in (e.get("paths") or []) if isinstance(x, str)][:50],
                "tags": [str(x)[:200] for x in (e.get("tags") or []) if isinstance(x, str)][:50],
                "size": size,
                "added": _nonneg_int(summ.get("data_added")),  # newly written by this snapshot (deduplicated)
                "added_packed": _nonneg_int(summ.get("data_added_packed")),
                "files": _nonneg_int(summ.get("total_files_processed")),
            }
        )
    snaps.sort(key=lambda x: x["time"], reverse=True)
    return {"snapshots": snaps[:cap]}, len(snaps) > cap


def find_cached_browse(backend_id, agent_id, op, snapshot_id="", path=""):
    since = timezone.now() - timedelta(days=BrowseRequest.CACHE_DAYS)
    return (
        BrowseRequest.objects.filter(
            backend_id=backend_id, agent_id=agent_id, op=op, snapshot_id=snapshot_id, path=path,
            status="done", finished_at__gt=since,
        )
        .order_by("-finished_at")
        .first()
    )


def invalidate_browse_cache(backend_id, agent_id) -> int:
    return BrowseRequest.objects.filter(
        backend_id=backend_id, agent_id=agent_id, status__in=["done", "pending", "dispatched"]
    ).update(status="expired")


def cached_listed_paths(backend_id, agent_id, snapshot_id) -> set[str]:
    """Every snapshot path the operator could have clicked on: entries of the cached listings."""
    since = timezone.now() - timedelta(days=BrowseRequest.CACHE_DAYS)
    seen: set[str] = set()
    for br in BrowseRequest.objects.filter(
        backend_id=backend_id, agent_id=agent_id, op="ls", snapshot_id=snapshot_id,
        status="done", finished_at__gt=since,
    ).only("result"):
        for e in (br.result or {}).get("entries", []):
            if isinstance(e, dict) and isinstance(e.get("path"), str):
                seen.add(e["path"])
    return seen


def cached_snapshot_time(backend_id, agent_id, snapshot_id):
    from django.utils.dateparse import parse_datetime

    br = find_cached_browse(backend_id, agent_id, "snapshots")
    for s in (br.result or {}).get("snapshots", []) if br else []:
        if s.get("id") == snapshot_id:
            return parse_datetime(s.get("time") or "")
    return None


def dispatch_read(obj, agent: "Agent") -> bool:
    """Send the runner for a BrowseRequest or RestoreJob. False = still pending (agent offline)."""
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    is_browse = isinstance(obj, BrowseRequest)
    fin = finish_browse if is_browse else finish_restore
    if not obj.backend or not obj.backend.enabled:
        fin(obj, "error", "location was deleted or disabled before dispatch")
        return False
    owner = repo_agent_id(obj, agent)
    if owner is None or existing_repo_key(obj.backend, owner) is None:
        fin(obj, "error", "no repository for this host on this location")
        return False
    os_ = agent_os(agent)
    if obj.backend.provider == "nfs" and os_ == "windows":
        fin(obj, "error", "NFS destinations are Linux-only")
        return False
    if not dispatch_allowed(agent.agent_id):
        fin(obj, "error", "agent is not on this server's backup allowlist (RMM_BACKUP_AGENT_ALLOWLIST)")
        return False
    if agent.status != AGENT_STATUS_ONLINE:
        return False
    script = runner_script(os_)
    obj.token = secrets.token_hex(32)
    obj.token_expires = timezone.now() + timedelta(hours=TOKEN_TTL_HOURS)
    obj.status = "dispatched"
    obj.dispatched_at = timezone.now()
    fields = ["token", "token_expires", "status", "dispatched_at"]
    if not is_browse:
        obj.message = "sent to agent"
        fields.append("message")
    obj.save(update_fields=fields)
    agent.run_script(
        scriptpk=script.pk,
        timeout=(RESTORE_TIMEOUT_MINUTES + LOCK_WAIT_MINUTES) * 60 if not is_browse else 900,
        wait=False,
        env_vars=[
            f"RMM_BACKUP_API={api_base_url()}",
            f"RMM_BACKUP_TOKEN={obj.token}",
            f"RMM_BACKUP_MODE={'list' if is_browse else 'restore'}",
        ],
    )
    return True


def finish_browse(br: BrowseRequest, status: str, message: str = "", result=None, truncated=False) -> None:
    br.status = status
    br.result = result if result is not None else ({"error": message[:2000]} if message else {})
    br.truncated = bool(truncated)
    br.finished_at = timezone.now()
    br.token = None
    br.save(update_fields=["status", "result", "truncated", "finished_at", "token"])


# --------------------------------------------------------------------------- removable / network media scan
MEDIA_SCAN_MAX_AGE_MINUTES = 15     # a dispatched scan the runner never answered is an error after this


def clean_media_results(raw) -> list[dict]:
    """What a runner reported as its connected volumes, reduced to the contract
    [{"kind","path","label","fs","size","free"}]. Anything else is dropped; never raises."""
    out, seen = [], set()
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or len(out) >= MediaScan.MAX_ENTRIES:
            continue
        kind, path = e.get("kind"), e.get("path")
        if kind not in MEDIA_KINDS or not isinstance(path, str) or not path.strip() or len(path) > 500:
            continue
        path = _CTRL.sub("", path)
        if path.lower() in seen:
            continue
        seen.add(path.lower())
        row = {"kind": kind, "path": path}
        for k in ("label", "fs", "device"):
            row[k] = _CTRL.sub("", str(e.get(k) or ""))[:100]
        for k in ("size", "free"):
            v = e.get(k)
            row[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
        out.append(row)
    return out


def latest_media_scan(agent) -> "MediaScan | None":
    return MediaScan.objects.filter(host=agent, status="done").order_by("-created").first()


def expire_media_scans(agent) -> None:
    """A scan whose runner never answered must not stay 'dispatched' for ever."""
    MediaScan.objects.filter(
        host=agent, status="dispatched", dispatched_at__lt=timezone.now() - timedelta(minutes=MEDIA_SCAN_MAX_AGE_MINUTES)
    ).update(status="error", error="the agent did not answer (runner never reported)", token=None)


def finish_media_scan(scan: "MediaScan", status: str, error: str = "", results=None) -> None:
    scan.status = status
    scan.error = (error or "")[:2000] if status != "done" else ""
    scan.results = clean_media_results(results) if status == "done" else []
    scan.token = None
    scan.save(update_fields=["status", "error", "results", "token", "updated"])


def dispatch_media_scan(scan: "MediaScan", agent: "Agent") -> bool:
    """Send the runner in mode `media` (the same plumbing as dispatch_read). False = not sent; scan then holds the reason."""
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    os_ = agent_os(agent)
    if not os_:
        finish_media_scan(scan, "error", "media scan is for Windows and Linux hosts only")
        return False
    if not dispatch_allowed(agent.agent_id):
        finish_media_scan(scan, "error", "agent is not on this server's backup allowlist (RMM_BACKUP_AGENT_ALLOWLIST)")
        return False
    if agent.status != AGENT_STATUS_ONLINE:
        finish_media_scan(scan, "expired", "the agent is offline")
        return False
    script = runner_script(os_)
    scan.token = secrets.token_hex(32)
    scan.token_expires = timezone.now() + timedelta(hours=1)
    scan.status = "dispatched"
    scan.dispatched_at = timezone.now()
    scan.save(update_fields=["token", "token_expires", "status", "dispatched_at", "updated"])
    agent.run_script(
        scriptpk=script.pk,
        timeout=300,
        wait=False,
        env_vars=[
            f"RMM_BACKUP_API={api_base_url()}",
            f"RMM_BACKUP_TOKEN={scan.token}",
            "RMM_BACKUP_MODE=media",
        ],
    )
    return True


def media_scan_document(scan: "MediaScan", agent: "Agent") -> dict:
    """The (tiny) task of a media scan: no repository, no password."""
    return {"run_id": scan.id, "host": agent.hostname, "os": agent_os(agent), "mode": "media", "job": "media scan"}


def finish_restore(job: RestoreJob, status: str, message: str) -> None:
    job.status = status
    job.message = message[:2000]
    job.finished_at = timezone.now()
    job.token = None
    job.save(update_fields=["status", "message", "finished_at", "token"])
    if job.kind == "server":
        from . import serverrestore

        serverrestore.on_agent_job_finished(job)


def new_restore(*, backend, agent, snapshot_id, kind, paths, target_path, overwrite, user, snapshot_time=None, image_session=None, **extra) -> RestoreJob:
    job = RestoreJob.objects.create(
        backend=backend,
        client=agent.site.client,
        site=agent.site,
        agent_id=agent.agent_id,
        host=agent.hostname,
        snapshot_id=snapshot_id,
        snapshot_time=snapshot_time,
        kind=kind,
        paths=paths,
        target_path=target_path,
        overwrite=overwrite,
        requested_by=user,
        image_session=image_session,
        **extra,
        # the files are first copied out of the image by the Proxmox host; the target agent starts afterwards
        status="extracting" if kind == "imagefiles" else "pending",
    )
    if not job.target_path and not job.overwrite and kind != "systemstate":
        job.target_path = default_target(agent_os(agent), job.id, kind)
        job.save(update_fields=["target_path"])
    return job


def audit_restore(job: RestoreJob, username: str) -> None:
    """One AuditLog row per restore created. The message is built from the request alone."""
    from logs.models import AuditLog
    from tacticalrmm.constants import AuditActionType, AuditObjType

    where = job.target_path or "the original location (overwrite confirmed)"
    if job.kind == "systemstate":
        where = (job.target_agent_id or job.agent_id) + (", authoritative SYSVOL" if job.authoritative_sysvol else "")
    AuditLog.objects.create(
        username=username,
        agent=job.host,
        agent_id=job.agent_id,
        object_type=AuditObjType.AGENT,
        action=AuditActionType.ADD,
        message=(
            f"{username} requested backup restore #{job.id} on {job.host}: {job.kind}, "
            f"snapshot {job.snapshot_id[:8]}, {len(job.paths)} path(s), to {where}"
        ),
        after_value={"restore_id": job.id},
        debug_info={
            "feature": "backup_restore",
            "restore_id": job.id,
            "snapshot_id": job.snapshot_id,
            "kind": job.kind,
            "paths": job.paths,
            "target_path": job.target_path,
            "overwrite": job.overwrite,
        },
    )
