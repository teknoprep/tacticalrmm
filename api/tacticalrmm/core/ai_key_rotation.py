"""Claude API key rotation: a key POOL rotator and an expiry WATCHDOG.

The Anthropic Admin API has no endpoint that creates an API key. Keys are made by hand in the
Console, their expiry is fixed at creation (7 days max, owner policy), and they are added to
the pool (core.models.AIProviderKey). This module reads each pool key's status/expiry through
an admin key and keeps AIProvider("anthropic").api_key on the usable key that lasts longest.

Rules that must not be broken:
  * AIProvider.api_key is NEVER blanked. If nothing is usable the current key stays and the
    run is recorded ok=false.
  * An admin key that is rejected (401/403) or an API that cannot be reached changes NOTHING.
  * Archiving is permanent: opt-in, retired keys only, 24h after retirement, never the key in
    use, never twice, never a row with an open error. A stored key id is never trusted on its
    own: the organization key it points at must carry this key's hint, or the row is "unknown".
  * Only ids and hints are logged or recorded - never a key value.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone as djangotime

from logs.models import AuditLog, DebugLog
from tacticalrmm.constants import CORESETTINGS_CACHE_KEY, AuditObjType

API_BASE = "https://api.anthropic.com"
API_VERSION = "2023-06-01"
HTTP_TIMEOUT = (5, 30)
MAX_PAGES = 50
USABLE_MARGIN = timedelta(hours=1)
ARCHIVE_AFTER = timedelta(hours=24)
FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)
ARCHIVABLE = ("active", "inactive", "expired")
ID_MISMATCH = "stored key id does not match this key"
GONE = "key id not found in the organization - treated as archived"


class AdminKeyRejected(Exception):
    pass


class AnthropicError(Exception):
    pass


class AnthropicNotFound(AnthropicError):
    pass


def local_hint(api_key: str) -> str:
    """Display hint for a key we hold, in the same shape as Anthropic's partial_key_hint."""
    k = (api_key or "").strip()
    if len(k) < 20:
        return ""
    return f"{k[:13]}...{k[-4:]}"


def hint_matches(hint: str, api_key: str) -> bool:
    """Anthropic's partial_key_hint is 'head...tail' (e.g. sk-ant-api03-R2D...igAA). The exact
    lengths are not relied on: the key must start with head and end with tail."""
    head, sep, tail = (hint or "").partition("...")
    if not sep or not head or not tail:
        return False
    return api_key.startswith(head) and api_key.endswith(tail)


def _headers(admin_key: str) -> dict:
    return {"x-api-key": admin_key, "anthropic-version": API_VERSION}


def _check(resp, what: str):
    if resp.status_code in (401, 403):
        raise AdminKeyRejected()
    if resp.status_code != 200:
        raise AnthropicError(f"{what}: HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise AnthropicError(f"{what}: bad JSON")


def list_org_keys(admin_key: str) -> list[dict]:
    """All active keys of the organization, following the cursor."""
    out: list[dict] = []
    after_id: Optional[str] = None
    for _ in range(MAX_PAGES):
        params: dict[str, Any] = {"limit": 1000, "status": "active"}
        if after_id:
            params["after_id"] = after_id
        try:
            resp = requests.get(
                f"{API_BASE}/v1/organizations/api_keys",
                headers=_headers(admin_key),
                params=params,
                timeout=HTTP_TIMEOUT,
            )
        except requests.RequestException as e:
            raise AnthropicError(f"Anthropic API unreachable ({type(e).__name__})")
        body = _check(resp, "list keys")
        out.extend(body.get("data") or [])
        if not body.get("has_more") or not body.get("last_id"):
            break
        after_id = body["last_id"]
    return out


def get_org_key(admin_key: str, key_id: str) -> Optional[dict]:
    """One key by id (status other than active is not in the list). None if it is gone."""
    try:
        resp = requests.get(
            f"{API_BASE}/v1/organizations/api_keys/{key_id}",
            headers=_headers(admin_key),
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        raise AnthropicError(f"Anthropic API unreachable ({type(e).__name__})")
    if resp.status_code == 404:
        return None
    return _check(resp, f"get key {key_id}")


def archive_org_key(admin_key: str, key_id: str) -> None:
    try:
        resp = requests.post(
            f"{API_BASE}/v1/organizations/api_keys/{key_id}",
            headers={**_headers(admin_key), "content-type": "application/json"},
            json={"status": "archived"},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        raise AnthropicError(f"Anthropic API unreachable ({type(e).__name__})")
    if resp.status_code == 404:
        raise AnthropicNotFound(f"archive key {key_id}: HTTP 404")
    _check(resp, f"archive key {key_id}")


def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _expiry_key(row) -> datetime:
    return row.expires_at or FAR_FUTURE


def is_usable(row, now: datetime) -> bool:
    return row.status == "active" and (
        row.expires_at is None or row.expires_at > now + USABLE_MARGIN
    )


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _in_use(rows, provider):
    """The pool row that holds the provider's current key, by VALUE (before any id/hint
    matching). A re-pasted key is therefore the key in use, not an orphan."""
    if provider is None or not provider.api_key:
        return None
    same = [r for r in rows if r.api_key == provider.api_key]
    return next((r for r in same if r.status == "active"), same[0] if same else None)


def _sync_one(row, org_keys: list[dict], by_id: dict, taken: set, admin_key: str, now: datetime) -> dict:
    """The column values for one row. Raises AdminKeyRejected / AnthropicError; touches nothing."""
    fields: dict[str, Any] = {"last_error": "", "last_synced": now}
    org = None
    if row.anthropic_key_id:
        org = by_id.get(row.anthropic_key_id)
        if org is None:
            # not in the active list: ask for it, it may be inactive/expired/archived
            org = get_org_key(admin_key, row.anthropic_key_id)
            if org is None:
                fields.update(status="archived", last_error=GONE)
                return fields
        if not hint_matches(org.get("partial_key_hint", ""), row.api_key):
            # a stored id is never trusted blindly: it must point at THIS key
            fields.update(status="unknown", last_error=ID_MISMATCH)
            return fields
    else:
        matches = [
            k
            for k in org_keys
            if hint_matches(k.get("partial_key_hint", ""), row.api_key) and k.get("id") not in taken
        ]
        if len(matches) == 1:
            org = matches[0]
        elif len(matches) > 1:
            fields.update(
                status="unknown",
                last_error=f"hint matches {len(matches)} organization keys - set the key id by hand",
            )
            return fields
        else:
            fields.update(status="unknown", last_error="no organization key matches this key's hint")
            return fields

    fields.update(
        anthropic_key_id=org["id"],
        key_hint=(org.get("partial_key_hint") or row.key_hint or "")[:64],
        status=org.get("status") if org.get("status") in dict(row.STATUS_CHOICES) else "unknown",
        expires_at=_parse_dt(org.get("expires_at")),
        workspace_id=(org.get("workspace_id") or "")[:64],
    )
    return fields


def _sync_rows(rows, org_keys: list[dict], admin_key: str, now: datetime) -> None:
    """Match each pool row to an org key (by id - verified against the hint - else bind once
    from the hint) and copy status / expiry / workspace.

    A failure on one row (HTTP error, 429, 5xx ...) is written to that row's last_error and the
    run goes on. A rejected admin key aborts before anything is written. Every row is written
    with ONE update(), after all calls have been made, so no row is left half done."""
    from core.models import AIProviderKey

    by_id = {k.get("id"): k for k in org_keys}
    taken = {r.anthropic_key_id for r in rows if r.anthropic_key_id}
    updates: list[tuple[Any, dict]] = []

    for row in rows:
        try:
            fields = _sync_one(row, org_keys, by_id, taken, admin_key, now)
        except AdminKeyRejected:
            raise
        except AnthropicError as e:
            fields = {"last_error": str(e)[:255]}
        if fields.get("anthropic_key_id") and not row.anthropic_key_id:
            taken.add(fields["anthropic_key_id"])
        updates.append((row, fields))

    with transaction.atomic():
        for row, fields in updates:
            AIProviderKey.objects.filter(pk=row.pk).update(**fields)
    for row, fields in updates:
        for k, v in fields.items():
            setattr(row, k, v)


def _promote(provider, rows, now: datetime, lead: timedelta) -> Optional[str]:
    """Switch provider.api_key to the best usable pool key if the current one needs it.
    Returns the label of the key switched to, or None. A row with an open error (a failed sync,
    a key id that does not match) never drives a switch."""
    from core.models import AIProvider, AIProviderKey

    usable = [r for r in rows if is_usable(r, now) and not r.last_error]
    if not usable:
        return None  # never blank the provider key

    current = _in_use(rows, provider)
    best = max(usable, key=_expiry_key)

    reason = "the current key is not a usable pool key"
    if current is not None and is_usable(current, now):
        short = current.expires_at is not None and current.expires_at - now < lead
        if not short:
            return None
        if best.pk == current.pk or _expiry_key(best) <= _expiry_key(current):
            return None  # nothing lasts longer; the watchdog warns instead
        reason = "the current key is close to its expiry"
    elif current is not None:
        reason = f"the current key is {current.status}"

    old_hint = (current.key_hint if current is not None else "") or local_hint(provider.api_key)
    with transaction.atomic():
        AIProvider.objects.filter(pk=provider.pk).update(api_key=best.api_key)
        AIProviderKey.objects.filter(pk=best.pk).update(promoted_at=now, retired_at=None)
        if current is not None and current.pk != best.pk:
            AIProviderKey.objects.filter(pk=current.pk).update(retired_at=now)
    best.promoted_at, best.retired_at = now, None
    if current is not None and current.pk != best.pk:
        current.retired_at = now
    provider.api_key = best.api_key
    _audit_swap(provider.name, old_hint, best.key_hint or local_hint(best.api_key), reason)
    return best.label


def _audit_swap(name: str, old_hint: str, new_hint: str, reason: str) -> None:
    """One audit row per switch: names, hints and the reason - never a key value."""
    old_hint, new_hint = old_hint or "(none)", new_hint or "(none)"
    try:
        AuditLog.audit_object_changed(
            "key rotation job",
            AuditObjType.CORE,
            {"provider": name, "api_key_hint": old_hint},
            {"provider": name, "api_key_hint": new_hint, "reason": reason},
            name=f"AI provider {name} key switched {old_hint} -> {new_hint} ({reason})",
        )
    except Exception as e:  # the audit row must not undo a switch that has happened
        DebugLog.error(message=f"AI key rotation: audit entry failed ({type(e).__name__})")


def _archive(provider, rows, admin_key: str, now: datetime) -> int:
    from core.models import AIProviderKey

    in_use = _in_use(rows, provider)
    n = 0
    for row in rows:
        if (
            row.status not in ARCHIVABLE
            or row.last_error
            or row.retired_at is None
            or now - row.retired_at <= ARCHIVE_AFTER
            or not row.anthropic_key_id
            or row.api_key == provider.api_key
            or row is in_use
        ):
            continue
        try:
            archive_org_key(admin_key, row.anthropic_key_id)
        except AdminKeyRejected:
            raise
        except AnthropicNotFound:
            # already gone: record it and do not ask again
            AIProviderKey.objects.filter(pk=row.pk).update(status="archived", last_error="")
            row.status, row.last_error = "archived", ""
            continue
        except AnthropicError as e:
            AIProviderKey.objects.filter(pk=row.pk).update(last_error=str(e)[:255])
            row.last_error = str(e)[:255]
            continue
        AIProviderKey.objects.filter(pk=row.pk).update(status="archived", last_error="")
        row.status, row.last_error = "archived", ""
        n += 1
        DebugLog.info(message=f"AI key rotation: archived retired key {row.anthropic_key_id}")
    return n


def _status(core, rows, provider, now, ok, error, reason="", prev=None) -> dict:
    prev = prev or {}
    usable = [r for r in rows if is_usable(r, now)]
    if not usable:
        coverage: Optional[float] = 0.0
    elif any(r.expires_at is None for r in usable):
        coverage = None  # a key with no expiry: unbounded
    else:
        coverage = round(max((r.expires_at - now).total_seconds() for r in usable) / 86400, 1)
    in_use = _in_use(rows, provider)
    return {
        "last_run": now.isoformat(),
        "ok": ok,
        "error": error,
        "reason": reason,
        "coverage_days": coverage,
        "live_keys": len(usable),
        "active_hint": (in_use.key_hint or local_hint(in_use.api_key)) if in_use else "",
        "pool": [
            {
                "label": r.label,
                "hint": r.key_hint or local_hint(r.api_key),
                "status": r.status,
                "expires_at": _iso(r.expires_at),
            }
            for r in rows
        ],
        "warned_on": prev.get("warned_on", ""),
    }


def _maybe_warn(core, status: dict, lead_days: int, now: datetime) -> None:
    coverage = status["coverage_days"]
    low = status["live_keys"] == 0 or (coverage is not None and coverage < lead_days + 2)
    today = now.date().isoformat()
    if not low or status.get("warned_on") == today:
        return
    if status["live_keys"] == 0:
        msg = "Claude API key rotation: NO usable key in the pool"
    else:
        msg = (
            f"Claude API key rotation: only {coverage} day(s) of key coverage left "
            f"(warning below {lead_days + 2}) - create a new key in the Anthropic Console "
            "and add it to the pool"
        )
    if status.get("error"):
        msg += f" (last error: {status['error']})"
    DebugLog.warning(message=msg)
    sender = getattr(core, "send_mail", None)
    if not callable(sender):
        return
    try:
        _msg, ok = sender("RMM: Claude API key coverage is low", msg)
    except Exception as e:  # mail trouble must not break the run
        DebugLog.error(message=f"AI key rotation: warning email failed ({type(e).__name__})")
        return
    if ok:
        status["warned_on"] = today  # a failed mail is retried on the next run
    else:
        DebugLog.error(message="AI key rotation: warning email was not sent, will retry")


def _write(core, status: dict) -> dict:
    from core.models import CoreSettings

    CoreSettings.objects.filter(pk=core.pk).update(ai_key_rotation_status=status)
    cache.delete(CORESETTINGS_CACHE_KEY)
    return status


def run_rotation() -> dict:
    """The whole job. Returns the status dict that was stored."""
    from core.models import AIProvider, AIProviderKey, CoreSettings

    now = djangotime.now()
    core = CoreSettings.objects.first()
    if core is None:
        return {"ok": False, "error": "CoreSettings not found", "last_run": now.isoformat()}
    prev = core.ai_key_rotation_status or {}
    lead_days = core.ai_key_rotation_lead_days or 2
    provider = AIProvider.objects.filter(name="anthropic").first()
    rows = list(AIProviderKey.objects.filter(provider=provider)) if provider else []

    def skipped(reason: str) -> dict:
        s = _status(core, rows, provider, now, True, "", reason, prev)
        s["skipped"] = True
        return _write(core, s)

    # (a) nothing to do
    if not core.ai_key_rotation_enabled:
        return skipped("rotation is switched off")
    if not core.ai_anthropic_admin_key:
        return skipped("no admin key set")
    if not rows:
        return skipped("the key pool is empty")

    admin_key = core.ai_anthropic_admin_key
    error = ""
    try:
        # (b) one list call; a rejected key or an unreachable API changes nothing
        org_keys = list_org_keys(admin_key)
        # (c) match + copy
        _sync_rows(rows, org_keys, admin_key, now)
        # (d)-(f) choose
        switched = _promote(provider, rows, now, timedelta(days=lead_days))
        if switched:
            DebugLog.info(message=f"AI key rotation: switched the Anthropic key to '{switched}'")
        # (g) archive
        if core.ai_key_rotation_archive_retired:
            _archive(provider, rows, admin_key, now)
    except AdminKeyRejected:
        error = "admin key rejected"
    except AnthropicError as e:
        error = str(e)[:255]
    except Exception as e:  # never let the watchdog die silently
        error = f"unexpected error ({type(e).__name__})"
        DebugLog.error(message=f"AI key rotation failed: {error}")

    if not error and not any(is_usable(r, now) for r in rows):
        error = "no usable key in the pool - keeping the current key"

    status = _status(core, rows, provider, now, not error, error, "", prev)
    # (i) at most one warning a day
    _maybe_warn(core, status, lead_days, now)
    return _write(core, status)
