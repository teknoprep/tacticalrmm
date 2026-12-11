"""Live log: the runner posts the log tail while the job runs; the UI polls it by byte offset.

The stream position ("offset") is absolute: the number of bytes the runner has sent since its
log started. The model keeps only the last LOG_CAP bytes (`log`) plus the absolute position of its
end (`log_bytes`), so the position of the first stored byte is log_bytes - len(stored tail).
When the front is trimmed, MARKER is stored as the first line (once) and is not part of the stream.
"""

import json
import logging
import math

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger("trmm")
LOG_CAP = 4 * 1024 * 1024     # hard cap per run
GAP_MAX = 1024 * 1024         # a chunk may start at most this far beyond what is stored; more = 409
POST_MAX = 65536              # what a runner may send in one post
READ_MAX = 1024 * 1024        # what one poll returns at most
MARKER = "…log truncated…\n"
_MARKER_B = MARKER.encode()
TERMINAL = ("ok", "warn", "error", "cancelled")
ACTIVE = ("dispatched", "running")
PROGRESS_PREFIX = "##PROGRESS "
STALL_AFTER = 180            # s without any log chunk from a run that has been reporting
STALL_NEVER_REPORTED = 300   # s after start without a single chunk
FINAL_ACTIONS = ("finished", "failed", "cancelled")
# what a BackupRun keeps next to its log (every other model with a live log has none of these)
TRACK_FIELDS = ["log_sent", "last_activity", "current_action", "progress_pct", "progress_bytes_done",
                "progress_bytes_total", "progress_eta_seconds", "progress_files_done", "last_phase",
                "progress_speed_bps", "progress_avg_bps", "progress_target"]


def _int(v, top=2**62):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        return None
    return min(max(0, int(v)), top)


def derive_avg(done, since, now=None):
    """bytes/s from `done` bytes since `since`, or None (no start time, nothing done, or under 2 s: too noisy)."""
    if not done or since is None:
        return None
    secs = ((now or timezone.now()) - since).total_seconds()
    return int(done / secs) if secs >= 2 else None


def _rate(v):
    """bytes/s: a negative or non-numeric value is None (not 0: 'unknown' is not 'idle')."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0:
        return None
    return _int(v)


def split_progress(text: str) -> tuple[str, list[dict]]:
    """(text without its ##PROGRESS lines, the valid JSON objects of those lines). Never raises:
    a malformed machine line is dropped, it is not worth a failed log write."""
    if PROGRESS_PREFIX not in text:
        return text, []
    keep, items = [], []
    for line in text.splitlines(keepends=True):
        if not line.startswith(PROGRESS_PREFIX):
            keep.append(line)
            continue
        try:
            d = json.loads(line[len(PROGRESS_PREFIX):])
        except (ValueError, RecursionError):
            continue
        if isinstance(d, dict):
            items.append(d)
    return "".join(keep), items


def apply_progress(obj, items: list[dict]) -> None:
    """The newest valid ##PROGRESS object sets the telemetry fields; keys it omits are cleared (a new phase)."""
    for d in items[-1:]:
        action = d.get("action")
        if isinstance(action, str) and action.strip():
            obj.current_action = action.strip()[:200]
            if obj.current_action not in FINAL_ACTIONS:
                obj.last_phase = obj.current_action
        pct = d.get("pct")
        ok = isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(pct)
        obj.progress_pct = round(min(max(float(pct), 0.0), 100.0), 2) if ok else None
        obj.progress_bytes_done = _int(d.get("done"))
        obj.progress_bytes_total = _int(d.get("total"))
        obj.progress_eta_seconds = _int(d.get("eta"), 10**9)
        obj.progress_files_done = _int(d.get("files"), 2_000_000_000)
        # throughput. Unknown keys are ignored, negatives / junk become None. A line without them (a phase change, the
        # closing line) keeps the target and the average: they are the record of how fast the run went; only the
        # instantaneous speed is dropped when nothing is moving.
        has_speed, has_avg = "speed" in d, "avg" in d
        speed, avg = _rate(d.get("speed")), _rate(d.get("avg"))
        target = d.get("target")
        if isinstance(target, str) and target.strip():
            target = "".join(ch for ch in target if ch.isprintable()).strip()[:200]
            if target:
                obj.progress_target = target
        if has_speed:
            obj.progress_speed_bps = speed
        elif obj.current_action not in FINAL_ACTIONS and obj.progress_bytes_done is None:
            obj.progress_speed_bps = None
        if has_avg:
            obj.progress_avg_bps = avg
        elif not has_speed and obj.progress_bytes_done is not None:
            # an old runner: derive the average from (done, time since the run started) so the field is rarely empty
            obj.progress_avg_bps = derive_avg(obj.progress_bytes_done, getattr(obj, "started_at", None))


def sent_end(obj) -> int:
    """Absolute position, in the RUNNER's byte count, of what has been received (the runner resumes from it)."""
    return max(int(getattr(obj, "log_sent", 0) or 0), stream_end(obj))


def telemetry(d: dict, now=None) -> dict:
    """The progress fields of a run (a dict with the model's field names) plus log_age_seconds and stalled."""
    now = now or timezone.now()
    la, st = d.get("last_activity"), d.get("started_at")
    age = max(0, int((now - la).total_seconds())) if la else None
    active = d.get("status") in ACTIVE
    stalled = bool(active and ((la is not None and (now - la).total_seconds() > STALL_AFTER)
                               or (la is None and st is not None and (now - st).total_seconds() > STALL_NEVER_REPORTED)))
    return {
        "status": d.get("status"),
        "current_action": d.get("current_action") or "",
        "progress_pct": d.get("progress_pct"),
        "progress_bytes_done": d.get("progress_bytes_done"),
        "progress_bytes_total": d.get("progress_bytes_total"),
        "progress_eta_seconds": d.get("progress_eta_seconds"),
        "progress_files_done": d.get("progress_files_done"),
        "progress_speed_bps": d.get("progress_speed_bps"),
        "progress_avg_bps": d.get("progress_avg_bps"),
        "progress_target": d.get("progress_target") or "",
        "last_activity": la.isoformat() if la else None,
        "log_age_seconds": age,
        "stalled": stalled,
    }


def _split(log: str) -> tuple[bytes, bool]:
    b = (log or "").encode()
    if b.startswith(_MARKER_B):
        return b[len(_MARKER_B):], True
    return b, False


def stream_end(obj) -> int:
    """Absolute position of the end of the stored log (rows from before live logging have log_bytes 0)."""
    tail, _ = _split(obj.log)
    return max(int(obj.log_bytes or 0), len(tail))


def secrets_of(obj) -> list[str]:
    from . import logic

    backend = getattr(obj, "backend", None)
    agent_id = getattr(obj, "agent_id", "") or getattr(obj, "source_agent_id", "")
    out = []
    if backend is not None:
        if backend.secret:
            out.append(backend.secret)
        if agent_id:
            key = logic.existing_repo_key(backend, agent_id)
            if key and key.password:
                out.append(key.password)
    return [s for s in out if s and len(s) >= 6]


def mask(text: str, obj) -> str:
    """Length-preserving (in bytes), so the byte offsets of the stream stay exact."""
    for s in secrets_of(obj):
        text = text.replace(s, "*" * len(s.encode()))
    return text


def apply_chunk(obj, offset: int, chunk: str) -> int | None:
    """Pure part of append(): mutate `obj` in memory. Returns the runner-side stream end, None = the run is closed.

    A BackupRun (it has `log_sent`) also gets its telemetry from the chunk: last_activity is bumped, the
    ##PROGRESS lines are parsed into the progress fields and are NOT stored in the human log. Because
    they are not stored, `log_bytes` (what the UI reads by offset) counts stored bytes and `log_sent`
    counts what the runner sent; the runner resumes from the latter."""
    if obj.status in TERMINAL:
        return None
    tracked = hasattr(obj, "log_sent")
    if tracked:
        obj.last_activity = timezone.now()
    raw = chunk.encode()[: POST_MAX * 4]
    have = sent_end(obj)
    end = offset + len(raw)
    if end <= have:
        return have                                  # a retry of something already stored
    gap = max(0, offset - have)
    gap_line = (f"[log gap: {gap} bytes were not received from the agent; resumed at offset {offset}]\n"
                if gap else "")
    if offset < have:                                # partial overlap: only the new bytes
        raw = raw[have - offset:]
    text = mask(raw.decode("utf-8", "ignore"), obj)
    stored_before = stream_end(obj)
    if tracked:
        try:
            text, items = split_progress(text)
            apply_progress(obj, items)
        except Exception:   # a machine line must never cost a log write
            pass
    tail, marked = _split(obj.log)
    tail += gap_line.encode() + text.encode()
    if len(tail) > LOG_CAP - len(_MARKER_B):
        tail = tail[-(LOG_CAP - len(_MARKER_B)):]
        marked = True
    obj.log = (MARKER if marked else "") + tail.decode("utf-8", "ignore")
    if gap:
        # the missing bytes are not stored (no padding text in the log): the stream position just jumps to the
        # chunk's offset, so every later poll/resume is consistent. Never below the stored tail (base stays >= 0).
        stored_before = max(offset, stored_before)
        end_bytes = max(stored_before + len(text.encode()), len(tail))
        obj.log_bytes = end_bytes
        if tracked:
            obj.log_sent = end
        return end
    if tracked:
        obj.log_bytes = stored_before + len(text.encode())
        obj.log_sent = end
    else:
        obj.log_bytes = end
    return end


class OffsetGap(Exception):
    """A chunk starts beyond what is stored: bytes in between were never received. `have` is where to resume."""

    def __init__(self, have: int):
        super().__init__(f"chunk offset is ahead of the stored log (have {have})")
        self.have = have


def append(model, pk: int, offset: int, chunk: str) -> int | None:
    """Append one chunk at `offset` to row `pk` of `model`. Returns the new stream end, or None when closed.

    The row lock is what serialises concurrent chunks: the second one waits, then sees the first one's
    `log_sent` and is treated as a retry/overlap (no duplicate bytes). A chunk ahead of the stored end
    by up to GAP_MAX is accepted with a "[log gap: ...]" marker line; further ahead it raises OffsetGap
    (the view answers 409 with the offset to resume at).

    The locking query must never join: Postgres refuses FOR UPDATE on the nullable side of an outer join
    (NotSupportedError; SQLite does not care, which is how that shipped). `of=("self",)` plus no
    select_related; relations (backend, for masking) load lazily after the lock."""
    with transaction.atomic():
        obj = model.objects.select_for_update(of=("self",)).get(pk=pk)
        if obj.status not in TERMINAL and offset - sent_end(obj) > GAP_MAX:
            raise OffsetGap(sent_end(obj))
        if obj.status not in TERMINAL and offset > sent_end(obj):
            logger.warning("backup log gap of %s bytes accepted (resumed at offset %s): %s id=%s",
                           offset - sent_end(obj), offset, model.__name__, obj.pk)
        end = apply_chunk(obj, offset, chunk)
        if end is not None:
            obj.save(update_fields=["log", "log_bytes"] + (TRACK_FIELDS if hasattr(obj, "log_sent") else []))
        return end


def read_from(obj, offset: int) -> tuple[str, int]:
    """(chunk, new_offset) for a poll at `offset`. Jumps over a trimmed front, with the marker."""
    tail, marked = _split(obj.log)
    end = stream_end(obj)
    base = end - len(tail)
    offset = max(0, offset)
    prefix = ""
    if offset < base:
        offset = base
        prefix = MARKER if marked else ""
    if offset >= end:
        return prefix, end
    piece = tail[offset - base: offset - base + READ_MAX].decode("utf-8", "ignore")
    return prefix + piece, offset + len(piece.encode())


def poll_payload(obj, offset: int) -> dict:
    chunk, new = read_from(obj, offset)
    return {
        "id": obj.id, "offset": new, "chunk": chunk, "status": obj.status, "message": obj.message,
        "eof": obj.status in TERMINAL and new >= stream_end(obj),
    }


def apply_final(obj, final_text: str) -> None:
    """The runner's closing report carries the last lines. Keep the streamed log when it already
    holds them (it is the longer one); otherwise (streaming failed) the report's tail replaces it.
    The caller saves "log" and "log_bytes"."""
    final_text = split_progress(final_text or "")[0]   # the closing tail may still hold machine lines
    probe = final_text.strip()[-300:]
    if int(obj.log_bytes or 0) > 0 and (not probe or probe in (obj.log or "")):
        return
    obj.log = final_text
    obj.log_bytes = len(final_text.encode())


def touch(model, pk: int) -> None:
    """Mark the run as alive even when its chunk was rejected (UI: 'agent alive but not logging'). Never raises."""
    if not hasattr(model, "log_sent"):
        return
    try:
        model.objects.filter(pk=pk, status__in=ACTIVE).update(last_activity=timezone.now())
    except Exception:   # noqa: BLE001
        logger.exception("backup log touch failed: %s id=%s", model.__name__, pk)
