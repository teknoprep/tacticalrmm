"""Live log: the runner posts the log tail while the job runs; the UI polls it by byte offset.

The stream position ("offset") is absolute: the number of bytes the runner has sent since its
log started. The model keeps only the last LOG_CAP bytes (`log`) plus the absolute position of its
end (`log_bytes`), so the position of the first stored byte is log_bytes - len(stored tail).
When the front is trimmed, MARKER is stored as the first line (once) and is not part of the stream.
"""

from django.db import transaction

LOG_CAP = 4 * 1024 * 1024     # hard cap per run
POST_MAX = 65536              # what a runner may send in one post
READ_MAX = 1024 * 1024        # what one poll returns at most
MARKER = "…log truncated…\n"
_MARKER_B = MARKER.encode()
TERMINAL = ("ok", "warn", "error", "cancelled")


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
    """Pure part of append(): mutate `obj` (log, log_bytes) in memory. None = the run is closed."""
    if obj.status in TERMINAL:
        return None
    raw = chunk.encode()[: POST_MAX * 4]
    have = stream_end(obj)
    end = offset + len(raw)
    if end <= have:
        return have                                  # a retry of something already stored
    if offset < have:                                # partial overlap: only the new bytes
        raw = raw[have - offset:]
    text = mask(raw.decode("utf-8", "ignore"), obj)
    tail, marked = _split(obj.log)
    tail += text.encode()
    if len(tail) > LOG_CAP - len(_MARKER_B):
        tail = tail[-(LOG_CAP - len(_MARKER_B)):]
        marked = True
    obj.log = (MARKER if marked else "") + tail.decode("utf-8", "ignore")
    obj.log_bytes = end
    return end


def append(model, pk: int, offset: int, chunk: str) -> int | None:
    """Append one chunk at `offset` to row `pk` of `model`. Returns the new stream end, or None when closed."""
    with transaction.atomic():
        obj = model.objects.select_for_update().select_related("backend").get(pk=pk)
        end = apply_chunk(obj, offset, chunk)
        if end is not None:
            obj.save(update_fields=["log", "log_bytes"])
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
    final_text = final_text or ""
    probe = final_text.strip()[-300:]
    if int(obj.log_bytes or 0) > 0 and (not probe or probe in (obj.log or "")):
        return
    obj.log = final_text
    obj.log_bytes = len(final_text.encode())
