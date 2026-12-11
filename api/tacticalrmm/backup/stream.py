"""Server-sent events for the live log of a backup run.

GET /backup/runs/<pk>/log/stream/?offset=N  ->  text/event-stream
  event: log       {"offset": <new byte offset>, "chunk": "<new text>"}
  event: progress  the telemetry fields (current_action, progress_*, last_activity, log_age_seconds, stalled, status)
  : keepalive      a comment every 15 s with nothing else to say
  event: done      {"status", "message", "offset"} once the run is terminal and its log is fully sent; then the stream ends

The generator is async and never blocks the event loop: each check is one short query run through
sync_to_async, then asyncio.sleep(1). The log is read incrementally from where it already lives
(BackupRun.log, absolute byte offsets as in livelog.read_from): nothing here changes the storage.
"""

import asyncio
import json
from collections import defaultdict

from asgiref.sync import sync_to_async

from . import livelog
from .models import BackupRun

POLL_SECONDS = 1.0
KEEPALIVE_SECONDS = 15.0
MAX_STREAM_SECONDS = 30 * 60     # then the client reconnects from its last offset: no stream lives for ever
MAX_STREAMS_PER_USER = 4

_OPEN = defaultdict(int)         # user id -> streams open now (only touched from the event loop thread)

_COLS = ["status", "message", "log_bytes", "started_at", "last_activity", "current_action", "progress_pct",
         "progress_bytes_done", "progress_bytes_total", "progress_eta_seconds", "progress_files_done",
         "progress_speed_bps", "progress_avg_bps", "progress_target"]


def open_streams(user_id) -> int:
    return _OPEN[user_id]


def snapshot(pk: int, offset: int) -> dict | None:
    """One cheap look at the run (sync, runs in a thread). The 4 MB log column is only read when there is
    something past `offset`. None = the run no longer exists."""
    row = BackupRun.objects.filter(pk=pk).values(*_COLS).first()
    if row is None:
        return None
    chunk, new = "", offset
    terminal = row["status"] in livelog.TERMINAL
    if row["log_bytes"] > offset or (row["log_bytes"] == 0 and offset == 0 and terminal):
        obj = BackupRun.objects.only("id", "status", "log", "log_bytes").get(pk=pk)
        chunk, new = livelog.read_from(obj, offset)
        eof = terminal and new >= livelog.stream_end(obj)
    else:
        eof = terminal
    return {"chunk": chunk, "offset": new, "status": row["status"], "message": row["message"], "eof": eof,
            "progress": livelog.telemetry(row)}


def _event(name: str, data) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'), default=str)}\n\n".encode()


async def event_stream(pk: int, offset: int, user_id=None, fetch=None, sleep=asyncio.sleep, clock=None,
                       poll=POLL_SECONDS, keepalive=KEEPALIVE_SECONDS, max_seconds=MAX_STREAM_SECONDS):
    """Async generator of SSE frames (bytes). `fetch(pk, offset)` is injectable for tests."""
    fetch = fetch or sync_to_async(snapshot)
    clock = clock or asyncio.get_running_loop().time
    _OPEN[user_id] += 1
    started = last_sent = clock()
    last_progress = None
    offset = max(0, int(offset))
    try:
        while True:
            snap = await fetch(pk, offset)
            if snap is None:
                yield _event("done", {"status": "gone", "message": "this run no longer exists", "offset": offset})
                return
            sent = False
            more = False
            if snap["chunk"]:
                offset = snap["offset"]
                yield _event("log", {"offset": offset, "chunk": snap["chunk"]})
                sent = more = True
            elif snap["offset"] > offset:
                offset = snap["offset"]
            key = {k: v for k, v in snap["progress"].items() if k != "log_age_seconds"}   # that one ticks every second
            if key != last_progress:
                last_progress = key
                yield _event("progress", snap["progress"])
                sent = True
            if snap["eof"]:
                yield _event("done", {"status": snap["status"], "message": snap["message"], "offset": offset})
                return
            now = clock()
            if sent:
                last_sent = now
            elif now - last_sent >= keepalive:
                yield b": keepalive\n\n"
                last_sent = now
            if now - started >= max_seconds:
                yield _event("reconnect", {"offset": offset})
                return
            if not more:
                await sleep(poll)
    finally:   # also runs on GeneratorExit / CancelledError: the client went away
        _OPEN[user_id] = max(0, _OPEN[user_id] - 1)
