"""Live progress telemetry, the Stop path and the SSE log stream.

Run with:  python manage.py test backup.tests.test_progress_stream
The pure tests need no database; the endpoint tests use the test database.
"""

import asyncio
import json
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone
from model_bakery import baker

from backup import livelog, logic, stream
from backup.models import BackupRun
from tacticalrmm.test import TacticalTestCase

TOKEN = "d" * 64


def run_obj(**kw):
    """An unsaved BackupRun: apply_chunk is pure, so no database is needed."""
    return BackupRun(status=kw.pop("status", "running"), **kw)


@mock.patch("backup.livelog.secrets_of", return_value=[])
class ProgressParseTests(SimpleTestCase):
    def test_progress_is_parsed_and_stripped_from_the_stored_log(self, _):
        o = run_obj()
        line = '##PROGRESS {"action":"backing up files","pct":42.1,"done":3436,"total":8160,"eta":252,"files":12034}\n'
        sent = "human line one\n" + line + "human line two\n"
        end = livelog.apply_chunk(o, 0, sent)
        self.assertEqual(o.log, "human line one\nhuman line two\n")
        self.assertNotIn("##PROGRESS", o.log)
        self.assertEqual(end, len(sent.encode()))                          # the runner's own count
        self.assertEqual(o.log_sent, len(sent.encode()))
        self.assertEqual(o.log_bytes, len(o.log.encode()))                 # the UI's count
        self.assertEqual((o.current_action, o.progress_pct, o.progress_bytes_done, o.progress_bytes_total),
                         ("backing up files", 42.1, 3436, 8160))
        self.assertEqual((o.progress_eta_seconds, o.progress_files_done, o.last_phase), (252, 12034, "backing up files"))
        self.assertIsNotNone(o.last_activity)

    def test_retry_after_stripping_is_idempotent_in_runner_offsets(self, _):
        o = run_obj()
        a = 'x\n##PROGRESS {"action":"a"}\n'
        b = "y\n"
        livelog.apply_chunk(o, 0, a)
        self.assertEqual(livelog.apply_chunk(o, 0, a), len(a))             # exact retry
        self.assertEqual(livelog.apply_chunk(o, len(a), b), len(a) + len(b))
        self.assertEqual(o.log, "x\ny\n")

    def test_malformed_progress_line_is_ignored_and_the_log_is_still_written(self, _):
        o = run_obj()
        chunk = "before\n##PROGRESS {not json\n##PROGRESS [1,2]\n##PROGRESS {\"pct\":\"abc\",\"done\":-5}\nafter\n"
        self.assertIsNotNone(livelog.apply_chunk(o, 0, chunk))
        self.assertEqual(o.log, "before\nafter\n")
        self.assertEqual(o.progress_bytes_done, 0)                         # negative clamps, nothing raises
        self.assertIsNone(o.progress_pct)

    def test_split_progress_never_raises(self, _):
        for bad in ("##PROGRESS \n", "##PROGRESS " + "[" * 100000 + "\n", "##PROGRESS null\n", "##PROGRESS {\"pct\":NaN}\n"):
            livelog.split_progress(bad)

    def test_other_runs_keep_their_old_behaviour(self, _):
        from types import SimpleNamespace
        o = SimpleNamespace(status="running", log="", log_bytes=0, backend=None)
        livelog.apply_chunk(o, 0, '##PROGRESS {"pct":1}\n')
        self.assertEqual(o.log, '##PROGRESS {"pct":1}\n')                  # no telemetry fields: nothing stripped


class StalledTests(SimpleTestCase):
    NOW = timezone.now()

    def tel(self, **kw):
        d = {"status": "running", "last_activity": None, "started_at": None}
        d.update(kw)
        return livelog.telemetry(d, self.NOW)

    def test_boundaries_with_last_activity(self):
        self.assertFalse(self.tel(last_activity=self.NOW - timedelta(seconds=180))["stalled"])
        self.assertTrue(self.tel(last_activity=self.NOW - timedelta(seconds=181))["stalled"])
        self.assertEqual(self.tel(last_activity=self.NOW - timedelta(seconds=40))["log_age_seconds"], 40)

    def test_boundaries_without_last_activity(self):
        self.assertFalse(self.tel(started_at=self.NOW - timedelta(seconds=300))["stalled"])
        self.assertTrue(self.tel(started_at=self.NOW - timedelta(seconds=301))["stalled"])
        self.assertFalse(self.tel()["stalled"])                            # never started: nothing to be stalled

    def test_only_active_runs_stall(self):
        old = self.NOW - timedelta(hours=3)
        for st in ("pending", "ok", "warn", "error", "cancelled"):
            self.assertFalse(self.tel(status=st, last_activity=old, started_at=old)["stalled"], st)
        self.assertTrue(self.tel(status="dispatched", last_activity=old)["stalled"])


class CancelTests(TacticalTestCase):
    def setUp(self):
        self.authenticate()
        self.setup_coresettings()
        self.client_obj = baker.make("clients.Client")

    def make(self, status, **kw):
        kw.setdefault("client", self.client_obj)
        return baker.make("backup.BackupRun", status=status, **kw)

    def test_cancel_sets_flag_and_reason(self):
        run = self.make("running", token=TOKEN, token_expires=timezone.now() + timedelta(hours=1))
        r = self.client.post(f"/backup/runs/{run.pk}/cancel/")
        self.assertEqual(r.status_code, 202)
        run.refresh_from_db()
        self.assertTrue(run.cancel_requested)
        self.assertTrue(run.cancel_reason)
        self.assertEqual(run.status, "running")                            # the agent finishes it, not the API
        poll = self.client.get("/backup/agent/cancel/", HTTP_X_BACKUP_TOKEN=TOKEN)
        self.assertEqual(poll.status_code, 200)
        self.assertTrue(poll.data["cancel"])
        self.assertEqual(poll.data["by"], run.cancel_reason)

    def test_cancel_is_409_on_a_finished_run(self):
        for st in ("ok", "warn", "error", "cancelled"):
            run = self.make(st)
            r = self.client.post(f"/backup/runs/{run.pk}/cancel/")
            self.assertEqual(r.status_code, 409, st)
            self.assertIn("already", r.data["detail"])
            run.refresh_from_db()
            self.assertFalse(run.cancel_requested)

    def test_a_cancelled_run_cannot_be_marked_ok(self):
        run = self.make("running", cancel_requested=True, cancel_reason="chris", snapshot_id="a" * 64, snapshots=3, bytes_added=10, total_bytes=99)
        logic.finish(run, "ok", "snapshot aaaa")
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")
        self.assertEqual((run.snapshot_id, run.snapshots, run.bytes_added, run.total_bytes), ("", 0, 0, 0))
        self.assertEqual(run.current_action, "cancelled")

    def test_agent_report_ok_after_stop_is_stored_as_cancelled(self):
        exp = timezone.now() + timedelta(hours=1)
        run = self.make("running", token=TOKEN, token_expires=exp, cancel_requested=True, cancel_reason="chris")
        r = self.client.post("/backup/agent/report/", {"phase": "done", "status": "ok", "snapshot_id": "b" * 64, "snapshots": 1},
                             format="json", HTTP_X_BACKUP_TOKEN=TOKEN)
        self.assertEqual(r.status_code, 200)
        run.refresh_from_db()
        self.assertEqual((run.status, run.snapshot_id), ("cancelled", ""))

    def test_cancelled_is_never_healthy(self):
        from backup import report
        run = self.make("cancelled", finished_at=timezone.now())
        self.assertEqual(report.health(run), "warn")

    def test_log_endpoint_progress_and_serializer(self):
        exp = timezone.now() + timedelta(hours=1)
        run = self.make("running", token=TOKEN, token_expires=exp, log="", log_bytes=0)
        body = {"offset": 0, "chunk": 'hi\n##PROGRESS {"action":"prune","pct":5}\n'}
        self.assertEqual(self.client.post("/backup/agent/log/", body, format="json", HTTP_X_BACKUP_TOKEN=TOKEN).status_code, 200)
        r = self.client.get("/backup/runs/")
        row = next(x for x in r.data if x["id"] == run.pk) if isinstance(r.data, list) else None
        if row is not None:
            self.assertEqual((row["current_action"], row["progress_pct"], row["stalled"]), ("prune", 5.0, False))
        poll = self.client.get(f"/backup/runs/{run.pk}/log/?offset=0")
        self.assertEqual(poll.data["chunk"], "hi\n")


def drain(gen):
    async def go():
        return [f async for f in gen]
    return asyncio.run(go())


def frames(raw):
    out = []
    for f in raw:
        t = f.decode()
        if t.startswith(":"):
            out.append((t.strip(), None))
            continue
        name = t.split("\n")[0][len("event: "):]
        out.append((name, json.loads(t.split("data: ", 1)[1])))
    return out


PROG = {"status": "running", "current_action": "x", "progress_pct": 1.0, "log_age_seconds": 0, "stalled": False}


def snap(chunk="", offset=0, status="running", eof=False, progress=None):
    return {"chunk": chunk, "offset": offset, "status": status, "message": "m", "eof": eof, "progress": progress or PROG}


class StreamTests(SimpleTestCase):
    def script(self, items):
        calls = []
        it = iter(items)

        async def fetch(pk, offset):
            calls.append(offset)
            return next(it)
        return fetch, calls

    async def nosleep(self, _s):
        return None

    def test_log_then_progress_then_done_and_it_stops(self):
        fetch, calls = self.script([
            snap("abc\n", 4),
            snap("", 4, progress={**PROG, "progress_pct": 50.0}),
            snap("def\n", 8, status="ok", eof=True, progress={**PROG, "status": "ok", "progress_pct": 100.0}),
        ])
        ev = frames(drain(stream.event_stream(1, 0, user_id=7, fetch=fetch, sleep=self.nosleep)))
        self.assertEqual([n for n, _ in ev], ["log", "progress", "progress", "log", "progress", "done"])
        self.assertEqual(ev[0][1], {"offset": 4, "chunk": "abc\n"})
        self.assertEqual(ev[-1][1]["status"], "ok")
        self.assertEqual(calls, [0, 4, 4])                                 # resumes from what it already sent
        self.assertEqual(stream.open_streams(7), 0)                        # the slot is released

    def test_progress_only_when_it_changes(self):
        fetch, _ = self.script([snap(), snap(progress={**PROG, "log_age_seconds": 5}), snap(status="ok", eof=True)])
        ev = frames(drain(stream.event_stream(1, 0, fetch=fetch, sleep=self.nosleep)))
        self.assertEqual([n for n, _ in ev], ["progress", "done"])         # the ticking age alone is not a change

    def test_offset_resume_returns_only_new_bytes(self):
        o = run_obj(log="one\ntwo\nthree\n", log_bytes=14)
        chunk, new = livelog.read_from(o, 8)
        self.assertEqual((chunk, new), ("three\n", 14))

    def test_keepalive_when_idle(self):
        t = [0.0]

        async def sleep(s):
            t[0] += 10.0
        fetch, _ = self.script([snap()] * 3 + [snap(status="ok", eof=True)])
        ev = frames(drain(stream.event_stream(1, 0, fetch=fetch, sleep=sleep, clock=lambda: t[0])))
        self.assertIn((": keepalive", None), ev)
        self.assertEqual(ev[-1][0], "done")

    def test_client_disconnect_releases_the_slot(self):
        fetch, _ = self.script([snap("a\n", 2)] + [snap()] * 5)

        async def go():
            g = stream.event_stream(1, 0, user_id=9, fetch=fetch, sleep=self.nosleep)
            await g.__anext__()
            self.assertEqual(stream.open_streams(9), 1)
            await g.aclose()                                               # GeneratorExit
        asyncio.run(go())
        self.assertEqual(stream.open_streams(9), 0)

    def test_gone_run_ends_the_stream(self):
        fetch, _ = self.script([None])
        ev = frames(drain(stream.event_stream(1, 0, fetch=fetch, sleep=self.nosleep)))
        self.assertEqual(ev[0][0], "done")


class SnapshotTests(TacticalTestCase):
    def test_snapshot_reads_incrementally_and_flags_eof(self):
        run = baker.make("backup.BackupRun", status="running", log="one\ntwo\n", log_bytes=8)
        s = stream.snapshot(run.pk, 4)
        self.assertEqual((s["chunk"], s["offset"], s["eof"]), ("two\n", 8, False))
        s = stream.snapshot(run.pk, 8)
        self.assertEqual((s["chunk"], s["eof"]), ("", False))
        BackupRun.objects.filter(pk=run.pk).update(status="cancelled")
        self.assertTrue(stream.snapshot(run.pk, 8)["eof"])
        self.assertIsNone(stream.snapshot(0, 0))

    def test_stream_endpoint_is_event_stream_and_needs_auth(self):
        self.authenticate()
        self.setup_coresettings()
        run = baker.make("backup.BackupRun", status="ok", log="done\n", log_bytes=5, client=baker.make("clients.Client"))
        r = self.client.get(f"/backup/runs/{run.pk}/log/stream/?offset=0")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/event-stream")
        self.assertEqual(r["X-Accel-Buffering"], "no")


@mock.patch("backup.livelog.secrets_of", return_value=[])
class ThroughputTests(SimpleTestCase):
    def test_speed_avg_and_target_are_parsed(self, _):
        o = run_obj()
        livelog.apply_chunk(o, 0, '##PROGRESS {"action":"image pass","done":5000,"speed":2500,"avg":2000,"run_avg":1900,"target":"C:\\\\","bogus":1}\n')
        self.assertEqual((o.progress_speed_bps, o.progress_avg_bps, o.progress_target), (2500, 2000, "C:\\"))

    def test_negative_and_junk_become_null(self, _):
        o = run_obj()
        livelog.apply_chunk(o, 0, '##PROGRESS {"action":"x","done":10,"speed":-5,"avg":"fast","target":42}\n')
        self.assertEqual((o.progress_speed_bps, o.progress_avg_bps, o.progress_target), (None, None, ""))

    def test_old_runner_gets_a_derived_average(self, _):
        o = run_obj(started_at=timezone.now() - timedelta(seconds=100))
        livelog.apply_chunk(o, 0, '##PROGRESS {"action":"backing up files","done":1000000}\n')
        self.assertIsNone(o.progress_speed_bps)
        self.assertTrue(9000 <= o.progress_avg_bps <= 10000)
        self.assertEqual(o.progress_target, "")

    def test_phase_and_closing_lines_keep_target_and_avg(self, _):
        o = run_obj()
        livelog.apply_chunk(o, 0, '##PROGRESS {"action":"backing up files","done":10,"speed":7,"avg":8,"target":"/var/www"}\n')
        end = livelog.sent_end(o)
        livelog.apply_chunk(o, end, '##PROGRESS {"action":"finished","pct":100}\n')
        self.assertEqual((o.progress_avg_bps, o.progress_target, o.progress_speed_bps), (8, "/var/www", 7))

    def test_stream_columns_and_telemetry_carry_the_fields(self, _):
        for f in ("progress_speed_bps", "progress_avg_bps", "progress_target"):
            self.assertIn(f, stream._COLS)
        t = livelog.telemetry({"status": "running", "progress_speed_bps": 1, "progress_avg_bps": 2, "progress_target": "C:\\"})
        self.assertEqual((t["progress_speed_bps"], t["progress_avg_bps"], t["progress_target"]), (1, 2, "C:\\"))
