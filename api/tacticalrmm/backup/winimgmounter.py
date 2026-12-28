"""Client for the winimg mounter service (a separate process that mounts a Windows image backup read-only).

Django never holds S3 or data keys for winimg images: it only calls this service. Settings come from the
environment: RMM_WINIMG_MOUNTER_URL (e.g. http://172.x.x.x:8771) and RMM_WINIMG_MOUNTER_TOKEN (Bearer token).
The token is sent only in the Authorization header and is scrubbed from every error text raised here.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

CONNECT_TIMEOUT = 10        # seconds; the mount itself can take a while, the rest is quick
MOUNT_TIMEOUT = 120
READ_TIMEOUT = 300
EXTRACT_TIMEOUT = 3600
MAX_ERR = 300


class MounterError(Exception):
    """A failed mounter call. `status` is the HTTP status (0 = not reachable / not configured). Text is scrubbed."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status

    @property
    def busy(self) -> bool:
        return self.status == 409

    @property
    def unknown_session(self) -> bool:
        return self.status == 404


def _cfg() -> tuple[str, str]:
    url = (os.environ.get("RMM_WINIMG_MOUNTER_URL") or "").strip().rstrip("/")
    token = os.environ.get("RMM_WINIMG_MOUNTER_TOKEN") or ""
    if not url or not token:
        raise MounterError("the winimg mounter is not configured on this server")
    return url, token


def configured() -> bool:
    try:
        _cfg()
        return True
    except MounterError:
        return False


def scrub(text, extra=()) -> str:
    """Remove the mounter token and any extra secret from a text."""
    out = str(text)
    secrets_ = [os.environ.get("RMM_WINIMG_MOUNTER_TOKEN") or "", *extra]
    for x in secrets_:
        if x and len(x) >= 4:
            out = out.replace(x, "***")
    return out


def _call(method: str, path: str, body=None, timeout=CONNECT_TIMEOUT, raw=False, extra=()):
    url, token = _cfg()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    secrets_ = tuple(extra)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 - operator-configured URL
            payload = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read(2000).decode("utf-8", "replace")).get("error", "")
        except Exception:  # noqa: BLE001
            pass
        msg = f"mounter answered HTTP {e.code}" + (f": {detail}" if isinstance(detail, str) and detail else "")
        raise MounterError(scrub(msg, secrets_)[:MAX_ERR], e.code) from None
    except Exception as e:  # noqa: BLE001 - never let a repr that might carry the request through
        raise MounterError(scrub(f"mounter not reachable ({type(e).__name__})", secrets_)[:MAX_ERR]) from None
    if raw:
        return payload
    try:
        out = json.loads(payload.decode("utf-8"))
    except ValueError:
        raise MounterError("mounter returned an invalid answer") from None
    if not isinstance(out, dict):
        raise MounterError("mounter returned an invalid answer")
    return out


def health() -> dict:
    return _call("GET", "/health")


def mount(manifest: str = "latest") -> dict:
    """-> {"session_id", "size"}; MounterError(status 409) when the mounter is busy."""
    out = _call("POST", "/mount", {"manifest": manifest}, timeout=MOUNT_TIMEOUT)
    if not isinstance(out.get("session_id"), str) or not out["session_id"]:
        raise MounterError("mounter returned no session id")
    return out


def list_dir(session_id: str, path: str = "") -> list[dict]:
    out = _call("POST", "/list", {"session_id": session_id, "path": path})
    entries = out.get("entries")
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def read_file(session_id: str, path: str) -> bytes:
    return _call("POST", "/read", {"session_id": session_id, "path": path}, timeout=READ_TIMEOUT, raw=True)


def extract(session_id: str, paths: list[str], repo: str, password: str) -> str:
    """Copy paths out of the mounted image into ONE restic snapshot in `repo`; returns the snapshot id.
    The password goes into the request body only and is scrubbed from any error."""
    out = _call(
        "POST", "/extract",
        {"session_id": session_id, "paths": list(paths), "restic": {"repo": repo, "password": password}},
        timeout=EXTRACT_TIMEOUT, extra=(password,),
    )
    sid = out.get("snapshot_id")
    if not isinstance(sid, str) or not sid:
        raise MounterError("mounter returned no snapshot id")
    return sid


def unmount(session_id: str) -> bool:
    """Idempotent; True when the session was open. Raises MounterError when the mounter cannot be reached."""
    out = _call("POST", "/unmount", {"session_id": session_id})
    return bool(out.get("closed"))
