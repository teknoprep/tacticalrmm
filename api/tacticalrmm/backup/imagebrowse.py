"""Browse inside a disk image of a snapshot, and restore single files from it.

A Linux image snapshot (tag `image`) stores one file per LV, /<vg>-<lv>.img; the LVM layout is a separate
snapshot tagged `image-meta`. A Windows image snapshot (tag `image`) is a WindowsImageBackup/.../*.vhdx tree.

An ImageSession is one such image, dumped to scratch space and mounted READ-ONLY on a Proxmox validation host by
runners/proxmox-imount.sh. Nothing here (and nothing in Django) ever opens, mounts or reads the image: this module
only validates requests, keeps the session's state and timers, hands the runner its document, and dispatches it
through the host's existing transport (the TRMM agent, or the direct SSH transport of validation.py).

Restoring files from the image: the host copies the chosen paths out of the mounted image into a temporary folder and
puts it into the repository as ONE snapshot (tag `rmm-extract`, host `rmm-extract`). The target agent then runs the
ordinary files restore from that snapshot, and the snapshot is forgotten. Backup retention only ever touches
snapshots tagged `rmm-backup` (runners/linux.sh, windows.ps1), so an extract snapshot is never pruned mid-restore,
and an old one that was never forgotten is removed after EXTRACT_KEEP_WITHIN.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import signal
import subprocess
import threading
import time
from datetime import timedelta

from django.utils import timezone

from . import logic, winimgmounter
from .models import BrowseRequest, ImageSession, RestoreJob, StorageBackend, ValidationHost

logger = logging.getLogger(__name__)

EXTRACT_TAG = "rmm-extract"
EXTRACT_HOST = "rmm-extract"          # restic --host of every extract snapshot (never an agent's host name)
EXTRACT_KEEP_WITHIN = "2d"            # backup runners forget extract snapshots older than this
IMAGE_TAG = "image"
IMAGE_EXTS = (".img", ".vhdx")
MAX_SESSIONS_PER_HOST = 3
NOT_STARTED_MINUTES = 30
GIB = 1024**3
TOKEN_TTL = timedelta(hours=ImageSession.HARD_CAP_HOURS, minutes=45)
NTFS_NOTE = "Files from an NTFS (Windows) image are restored with data and timestamps only: no ACLs, owners or alternate data streams."
EXTRACT_ROOT_REL = "rmm-extract"

FINAL_RESTORE = ("ok", "warn", "error", "cancelled")


class ImageBrowseError(ValueError):
    """A request the API refuses (HTTP 400); the message is shown to the operator."""


# --------------------------------------------------------------------------- request validation

def image_ext(path: str) -> str | None:
    low = (path or "").lower()
    for ext in IMAGE_EXTS:
        if low.endswith(ext) and len(low) > len(ext) and not low.endswith("/" + ext):
            return ext
    return None


def snapshot_tags(snapshots_result: dict | None, snapshot_id: str) -> list[str] | None:
    """Tags of the snapshot in a cached `snapshots` listing, or None when it is not in it."""
    for s in (snapshots_result or {}).get("snapshots", []):
        if isinstance(s, dict) and s.get("id") == snapshot_id:
            return [t for t in s.get("tags", []) if isinstance(t, str)]
    return None


def validate_image_request(snapshots_result, listed_entries, snapshot_id: str, image_path: str) -> str:
    """Raises ImageBrowseError unless this snapshot is tagged `image` and image_path is a .img/.vhdx FILE that the
    operator saw in a cached listing of the snapshot. Returns the extension."""
    tags = snapshot_tags(snapshots_result, snapshot_id)
    if tags is None:
        raise ImageBrowseError("this snapshot is not in the cached snapshot list; open the snapshot list first")
    if IMAGE_TAG not in tags:
        raise ImageBrowseError("this snapshot is not an image snapshot (it has no 'image' tag)")
    ext = image_ext(image_path)
    if ext is None:
        raise ImageBrowseError("only .img and .vhdx files can be browsed")
    for e in listed_entries or []:
        if isinstance(e, dict) and e.get("path") == image_path:
            if e.get("type") != "file":
                raise ImageBrowseError("that entry is not a file")
            return ext
    raise ImageBrowseError("that image is not in a cached listing of this snapshot; browse to it first")


def clean_inner_path(value) -> str:
    """A path INSIDE the image as the server shows it (virtual: /p1/etc, or /etc for a bare filesystem)."""
    if value in (None, ""):
        return "/"
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 4096 or logic._CTRL.search(value):
        raise ImageBrowseError("path must be absolute with no control characters")
    if ".." in value.split("/") or "." in value.split("/"):
        raise ImageBrowseError("path must not contain '..' or '.'")
    value = re.sub(r"/+", "/", value)
    return value.rstrip("/") or "/"


def resolve_under(root: str, vpath: str, link_target=None) -> str | None:
    """Logic-level twin of the runner's vmap (proxmox-imount.sh): map the virtual path below `root`, resolve it
    with realpath and return it only when it is still inside root. `link_target` is for tests (a callable)."""
    try:
        vpath = clean_inner_path(vpath)
    except ImageBrowseError:
        return None
    real_root = os.path.realpath(root)
    real = os.path.realpath(os.path.join(real_root, vpath.lstrip("/")))
    if real == real_root or real.startswith(real_root.rstrip("/") + "/"):
        return real
    return None


# --------------------------------------------------------------------------- session lifecycle and timers

def is_expired(s: ImageSession, now=None) -> str | None:
    """Why the session must end now ('4 h limit' / '30 minutes idle'), or None. While the image is still being
    dumped and mounted only the hard cap counts: a big dump must not be killed by the idle timer."""
    now = now or timezone.now()
    cap = s.created_time + timedelta(hours=ImageSession.HARD_CAP_HOURS)
    if now >= cap:
        return "4 h limit reached"
    if s.status == "ready":
        last = s.last_used_at or s.created_time
        if now >= last + timedelta(minutes=ImageSession.IDLE_MINUTES):
            return "30 minutes idle"
    return None


def touch(s: ImageSession, now=None) -> None:
    now = now or timezone.now()
    cap = s.created_time + timedelta(hours=ImageSession.HARD_CAP_HOURS)
    s.last_used_at = now
    s.expires_at = min(cap, now + timedelta(minutes=ImageSession.IDLE_MINUTES))
    s.save(update_fields=["last_used_at", "expires_at"])


def seconds_left(s: ImageSession, now=None) -> int:
    now = now or timezone.now()
    if s.status not in ImageSession.ACTIVE:
        return 0
    cap = s.created_time + timedelta(hours=ImageSession.HARD_CAP_HOURS)
    end = cap
    if s.status == "ready":
        end = min(cap, (s.last_used_at or s.created_time) + timedelta(minutes=ImageSession.IDLE_MINUTES))
    return max(0, int((end - now).total_seconds()))


def finish_session(s: ImageSession, status: str, message: str = "") -> None:
    """Close the session row. The token stays valid until the runner has reported (it must be able to learn that
    it has to end and clean up); a dangling image request or extract-restore of this session is failed."""
    if s.status in ("expired", "error", "cancelled") and status == s.status:
        return
    s.status = status
    if message:
        s.error = message[:4000]
    s.save(update_fields=["status", "error"])
    if status in ("expired", "error", "cancelled"):
        unmount_winimg(s)
    for br in BrowseRequest.objects.filter(image_session=s, status__in=["pending", "dispatched"]):
        logic.finish_browse(br, "error", f"the image session ended ({status}): {message or status}"[:500])
    for job in RestoreJob.objects.filter(image_session=s, status="extracting"):
        logic.finish_restore(job, "error", f"the image session ended before the files were copied out ({status}): {message}"[:2000])


def unmount_winimg(s: ImageSession) -> None:
    """End the mounter session of a winimg image session (idempotent; a mounter that is down is not fatal: it
    reaps its own idle sessions)."""
    if s.engine != "winimg" or not s.mounter_session_id:
        return
    try:
        winimgmounter.unmount(s.mounter_session_id)
    except winimgmounter.MounterError as e:
        if not e.unknown_session:
            logger.warning("winimg unmount of image session %s failed: %s", s.id, e)
    s.mounter_session_id = ""
    s.save(update_fields=["mounter_session_id"])


def cancel_session(s: ImageSession) -> bool:
    if s.status not in ImageSession.ACTIVE:
        return False
    s.cancel_requested = True
    s.save(update_fields=["cancel_requested"])
    finish_session(s, "cancelled", "cancelled by an operator")
    return True


def end_reason(s: ImageSession, now=None) -> str:
    """What the runner is told when it polls: '' = keep serving."""
    if s.cancel_requested or s.status == "cancelled":
        return "cancelled by an operator"
    if s.status not in ImageSession.ACTIVE:
        return f"session {s.status}"
    why = is_expired(s, now)
    if why:
        finish_session(s, "expired", why)
        return why
    return ""


def find_active_session(backend_id, source_agent_id, snapshot_id, image_path) -> ImageSession | None:
    now = timezone.now()
    for s in ImageSession.objects.filter(
        backend_id=backend_id, source_agent_id=source_agent_id, snapshot_id=snapshot_id, image_path=image_path,
        status__in=ImageSession.ACTIVE,
    ).order_by("-created_time"):
        if is_expired(s, now) is None and not s.cancel_requested:
            return s
    return None


def pick_host(host_id=None) -> ValidationHost | None:
    """The Proxmox host that runs a session: an enabled one with room, agent hosts first when their agent is online."""
    from agents.models import Agent
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    qs = ValidationHost.objects.filter(enabled=True)
    if host_id:
        qs = qs.filter(pk=host_id)
    for h in qs.order_by("name"):
        if ImageSession.objects.filter(exec_host=h, status__in=ImageSession.ACTIVE).count() >= MAX_SESSIONS_PER_HOST:
            continue
        if h.mode == "direct":
            if (h.ssh_fingerprint or "").strip():
                return h
            continue
        ag = Agent.objects.filter(agent_id=h.agent_id).first()
        if ag is not None and ag.status == AGENT_STATUS_ONLINE and logic.dispatch_allowed(h.agent_id):
            return h
    return None


def new_session(*, backend, source_agent_id, snapshot_id, image_path, host, user, engine="proxmox") -> ImageSession:
    s = ImageSession.objects.create(
        backend=backend, source_agent_id=source_agent_id, snapshot_id=snapshot_id, image_path=image_path,
        exec_host=host, requested_by=user, engine=engine,
    )
    s.expires_at = s.created_time + timedelta(hours=ImageSession.HARD_CAP_HOURS)
    s.token = secrets.token_hex(32)
    s.token_expires = s.created_time + TOKEN_TTL
    s.save(update_fields=["expires_at", "token", "token_expires"])
    return s


def scratch_in_use_bytes(host: ValidationHost, exclude_id=None) -> int:
    """Scratch reserved on the host by the other active sessions plus the running validations' planned disk."""
    from . import validation

    qs = ImageSession.objects.filter(exec_host=host, status__in=ImageSession.ACTIVE)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return sum(int(x or 0) for x in qs.values_list("scratch_bytes", flat=True)) + validation.disk_in_use_gb(host) * GIB


def extract_root(host: ValidationHost, restore_id: int) -> str:
    """Where the host stages the extract of a restore (the snapshot's path prefix); also computed by the runner."""
    return f"{host.scratch_dir.rstrip('/')}/{EXTRACT_ROOT_REL}/r{int(restore_id)}"


def extract_snapshot_paths(host: ValidationHost, job: RestoreJob) -> list[str]:
    root = extract_root(host, job.id)
    return [posixpath.normpath(root + p) for p in (job.paths or [])]


# --------------------------------------------------------------------------- the runner's document

def job_doc(s: ImageSession) -> dict | None:
    host = s.exec_host
    dest: StorageBackend | None = s.backend
    key = logic.existing_repo_key(dest, s.source_agent_id) if dest else None
    if host is None or key is None:
        return None
    return {
        "run_id": s.id,
        "mode": "imount",
        "job": "image session",
        "snapshot_id": s.snapshot_id,
        "image_path": s.image_path,
        "scratch_dir": host.scratch_dir,
        "scratch_quota_gb": host.scratch_quota_gb,
        "scratch_in_use_bytes": scratch_in_use_bytes(host, exclude_id=s.id),
        "min_free_pct": host.min_free_pct,
        "idle_minutes": ImageSession.IDLE_MINUTES,
        "api_url": logic.api_base_url(),
        "tools": logic.TOOLS,
        "dest": logic._dest_doc(dest),
        "repo_path": key.repo_path,
        "repo_password": key.password,
    }


def secrets_of(s: ImageSession) -> list[str]:
    out = []
    if s.backend_id:
        key = logic.existing_repo_key(s.backend, s.source_agent_id)
        if key:
            out.append(key.password)
        if s.backend.secret:
            out.append(s.backend.secret)
    return [x for x in out if x and len(x) >= 6]


def scrub(text: str, s: ImageSession) -> str:
    for x in secrets_of(s):
        text = text.replace(x, "***")
    return text


def poll_doc(s: ImageSession) -> dict:
    """What the runner polls for: end, image folder requests, extract requests, extract snapshots to forget."""
    why = end_reason(s)
    if why:
        return {"end": True, "why": why}
    out: dict = {"end": False, "browse": [], "extract": [], "forget": []}
    for br in BrowseRequest.objects.filter(image_session=s, status="pending").order_by("id")[:20]:
        if BrowseRequest.objects.filter(pk=br.pk, status="pending").update(status="dispatched", dispatched_at=timezone.now()):
            out["browse"].append({"id": br.id, "path": br.path or "/"})
    busy = False
    for job in RestoreJob.objects.filter(image_session=s):
        if job.status == "extracting":
            busy = True
            if job.dispatched_at is None and RestoreJob.objects.filter(pk=job.pk, dispatched_at__isnull=True).update(
                dispatched_at=timezone.now()
            ):
                out["extract"].append({"restore_id": job.id, "paths": list(job.paths or [])})
        elif job.extract_snapshot_id and not job.extract_forgotten:
            if job.status in FINAL_RESTORE:
                out["forget"].append({"restore_id": job.id, "snapshot_id": job.extract_snapshot_id})
            else:
                busy = True   # the target agent is still reading it: keep the session until it is forgotten
    if busy or out["browse"]:
        touch(s)
    return out


# --------------------------------------------------------------------------- restores from the image

def validate_imagefiles_restore(*, session: ImageSession, backend, image_path, paths, target_path, overwrite,
                                hostname: str, os_: str, listed_paths: set[str]) -> dict:
    """The rules for a restore of files from inside an image. Raises logic.RestoreValidationError."""
    if session is None or session.status != "ready":
        raise logic.RestoreValidationError("the image session is not ready (it may have expired); open the image again")
    if session.backend_id != backend.id:
        raise logic.RestoreValidationError("the image session belongs to another location")
    if image_path != session.image_path:
        raise logic.RestoreValidationError("image_path does not belong to this session's snapshot")
    if overwrite not in (True, False, None):
        raise logic.RestoreValidationError("overwrite must be true or false")
    for p in paths if isinstance(paths, list) else []:
        # same guard as browsing: the path must stay inside the image
        if not isinstance(p, str) or resolve_under("/img", p) is None:
            raise logic.RestoreValidationError(f"path is not a valid path inside the image: {str(p)[:200]!r}")
    if overwrite is True and not (isinstance(target_path, str) and target_path.strip()):
        raise logic.RestoreValidationError("overwrite needs a destination folder; files are never put over the originals")
    clean = logic.validate_restore(
        snapshot_id="0" * 64 if session.engine == "winimg" else session.snapshot_id, kind="files", paths=paths, target_path=target_path, overwrite=False,
        confirm=None, hostname=hostname, os_=os_, listed_paths=listed_paths,
    )
    clean["kind"] = "imagefiles"
    clean["overwrite"] = overwrite is True   # only inside the chosen destination folder; the agent keeps existing files when false
    return clean


def cached_listed_inner_paths(session_or_none, backend_id, source_agent_id, snapshot_id, image_path) -> set[str]:
    """Every in-image path the operator could have clicked on: entries of the cached image listings."""
    since = timezone.now() - timedelta(days=BrowseRequest.CACHE_DAYS)
    seen: set[str] = set()
    for br in BrowseRequest.objects.filter(
        backend_id=backend_id, agent_id=source_agent_id, op="ils", snapshot_id=snapshot_id,
        image_session__image_path=image_path, status="done", finished_at__gt=since,
    ).only("result"):
        for e in (br.result or {}).get("entries", []):
            if isinstance(e, dict) and isinstance(e.get("path"), str):
                seen.add(e["path"])
    return seen


def find_cached_ils(backend_id, agent_id, snapshot_id, image_path, path):
    since = timezone.now() - timedelta(days=BrowseRequest.CACHE_DAYS)
    return (
        BrowseRequest.objects.filter(
            backend_id=backend_id, agent_id=agent_id, op="ils", snapshot_id=snapshot_id, path=path,
            image_session__image_path=image_path, status="done", finished_at__gt=since,
        )
        .order_by("-finished_at")
        .first()
    )


def clean_parts(raw) -> list[dict]:
    out = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        size = p.get("size")
        out.append(
            {
                "name": str(p.get("name") or "")[:16],
                "fstype": str(p.get("fstype") or "")[:32],
                "size": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0,
                "browsable": p.get("browsable") is True,
                "note": str(p.get("note") or "")[:300],
            }
        )
    return out[:64]


# --------------------------------------------------------------------------- dispatch (agent or direct SSH)

def dispatch_session(s: ImageSession, agent=None) -> bool:
    """Send the runner to the host. False = still pending (offline / direct worker not here yet)."""
    from agents.models import Agent
    from tacticalrmm.constants import AGENT_STATUS_ONLINE

    if s.engine == "winimg":
        return _dispatch_winimg(s)
    host = s.exec_host
    if host is None or not host.enabled:
        finish_session(s, "error", "the Proxmox host was deleted or disabled")
        return False
    if s.backend is None or not s.backend.enabled or logic.existing_repo_key(s.backend, s.source_agent_id) is None:
        finish_session(s, "error", "location or repository no longer exists")
        return False
    if host.mode == "direct":
        return _dispatch_direct(s, host)
    if not logic.dispatch_allowed(host.agent_id):
        finish_session(s, "error", "the Proxmox agent is not on this server's allowlist (RMM_BACKUP_AGENT_ALLOWLIST)")
        return False
    agent = agent or Agent.objects.filter(agent_id=host.agent_id).first()
    if agent is None:
        finish_session(s, "error", "the Proxmox host's agent no longer exists")
        return False
    if agent.status != AGENT_STATUS_ONLINE:
        return False
    script = logic.runner_script("proxmox-image")
    s.status = "dispatched"
    s.save(update_fields=["status"])
    agent.run_script(
        scriptpk=script.pk,
        timeout=(ImageSession.HARD_CAP_HOURS * 60 + 30) * 60,
        wait=False,
        env_vars=[f"RMM_BACKUP_API={logic.api_base_url()}", f"RMM_BACKUP_TOKEN={s.token}"],
    )
    return True


def _dispatch_winimg(s: ImageSession) -> bool:
    """Mount the image through the winimg mounter service: no agent, no SSH, no keys here. image_path is the
    manifest ('latest' or a manifest key). Ready at once, or an error the operator sees (409 = mounter busy)."""
    try:
        out = winimgmounter.mount(s.image_path or "latest")
    except winimgmounter.MounterError as e:
        finish_session(s, "error", "the image mounter is busy with another session; try again shortly" if e.busy else str(e))
        return False
    s.mounter_session_id = out["session_id"][:64]
    size = out.get("size")
    s.scratch_bytes = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0
    s.status = "ready"
    s.last_used_at = timezone.now()
    s.save(update_fields=["mounter_session_id", "scratch_bytes", "status", "last_used_at"])
    touch(s)
    return True


def winimg_repo_url(backend: StorageBackend, key) -> str | None:
    """restic repository of `key` on `backend` as the mounter needs it (S3 only; None = not supported)."""
    if backend.provider != "s3":
        return None
    join = lambda *ps: "/".join(p.strip("/") for p in ps if p and p.strip("/"))  # noqa: E731
    ep = (backend.endpoint or "").strip() or f"https://s3.{backend.region or 'us-east-1'}.amazonaws.com"
    return f"s3:{ep.rstrip('/')}/{join(backend.share, backend.path, key.repo_path)}"


def winimg_extract(job: RestoreJob, target_key) -> str:
    """Copy the chosen paths out of the winimg image into the TARGET agent's repository (one extract snapshot).
    Returns the snapshot id; raises winimgmounter.MounterError (text scrubbed of token and repository password)."""
    s = job.image_session
    repo = winimg_repo_url(job.backend, target_key)
    if repo is None:
        raise winimgmounter.MounterError("restoring from a winimg image needs an S3 backup location")
    paths = [p.lstrip("/") for p in (job.paths or [])]
    return winimgmounter.extract(s.mounter_session_id, paths, repo, target_key.password)


DIRECT_WORKERS = False        # True only in the scheduler process (same rule as validation.DIRECT_WORKERS)
LIVE_SESSIONS: set[int] = set()


def _dispatch_direct(s: ImageSession, host: ValidationHost) -> bool:
    from . import validation

    if not (validation.DIRECT_WORKERS or DIRECT_WORKERS):
        return False
    if not (host.ssh_fingerprint or "").strip():
        finish_session(s, "error", "no pinned host key for this direct host: refusing to connect")
        return False
    s.status = "dispatched"
    s.save(update_fields=["status"])
    LIVE_SESSIONS.add(s.id)
    threading.Thread(target=_worker, args=(s.id,), name=f"image-direct-{s.id}", daemon=True).start()
    return True


def _preamble(script: str, api: str, token: str) -> bytes:
    """Two lines for `bash -s` on stdin; the token and the script never appear in an argv."""
    b64 = lambda t: base64.b64encode(t.encode()).decode()  # noqa: E731
    l1 = f"RMM_BACKUP_API={shlex.quote(api)}; RMM_BACKUP_TOKEN={shlex.quote(token)}; export RMM_BACKUP_API RMM_BACKUP_TOKEN"
    l2 = (
        'S=$(mktemp /tmp/rmmi-runner.XXXXXX) || exit 2; '
        f'printf %s {b64(script)} | base64 -d > "$S"; bash "$S" </dev/null; rc=$?; rm -f "$S"; exit $rc'
    )
    return (l1 + "\n" + l2 + "\n").encode()


def _worker(sid: int) -> None:
    from django.db import connection

    try:
        s = ImageSession.objects.select_related("backend", "exec_host").get(pk=sid)
        run_direct(s)
    except Exception as e:  # noqa: BLE001 - never leave a session hanging
        try:
            s = ImageSession.objects.get(pk=sid)
            if s.status in ImageSession.ACTIVE:
                finish_session(s, "error", f"direct session failed: {e!r}"[:500])
        except Exception:  # noqa: BLE001
            pass
    finally:
        LIVE_SESSIONS.discard(sid)
        connection.close()


def run_direct(s: ImageSession) -> None:
    """Run the runner on the host over SSH. The runner talks to the API over HTTPS like in agent mode (the host
    must reach it); ssh only carries the script and ends when the session ends (hard cap enforced here too)."""
    from . import validation

    host = s.exec_host
    script = (logic.RUNNER_DIR / logic.RUNNERS["proxmox-image"][2]).read_text()
    payload = _preamble(script, logic.api_base_url(), s.token)
    stop = threading.Event()
    try:
        with validation._SshSession(host) as sess:
            proc = subprocess.Popen(
                sess.argv("bash -s"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            s.local_pid = proc.pid
            s.save(update_fields=["local_pid"])
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except OSError:
                pass

            def watch():
                from django.db import connection

                t0 = time.monotonic()
                closed_since = None
                try:
                    while not stop.wait(5):
                        row = ImageSession.objects.filter(pk=s.pk).values_list("status", flat=True).first()
                        if row not in ImageSession.ACTIVE and closed_since is None:
                            closed_since = time.monotonic()   # the runner learns it must end on its next poll
                        over = time.monotonic() - t0 > (ImageSession.HARD_CAP_HOURS * 60 + 10) * 60
                        if over or (closed_since is not None and time.monotonic() - closed_since > 180):
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except OSError:
                                pass
                            return
                finally:
                    connection.close()

            threading.Thread(target=watch, daemon=True).start()
            tail: list[str] = []
            for raw in iter(proc.stdout.readline, b""):
                tail.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
                tail = tail[-20:]
            rc = proc.wait()
    except validation.DirectError as e:
        finish_session(s, "error", validation.clean_output(str(e)))
        return
    finally:
        stop.set()
        s.local_pid = None
        s.save(update_fields=["local_pid"])
    s.refresh_from_db()
    if s.status in ImageSession.ACTIVE:
        finish_session(s, "error", scrub(f"ssh ended (exit {rc}) before the session closed. " + " ".join(tail[-3:])[-300:], s))
