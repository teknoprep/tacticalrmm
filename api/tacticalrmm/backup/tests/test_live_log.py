"""Live log: byte-offset arithmetic, the 4 MB cap, token binding and the eof rule.

Run with the rest of the suite:  python manage.py test backup
The pure tests (SimpleTestCase) need no database; the endpoint tests use the test database.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone
from model_bakery import baker

from backup import livelog
from backup.models import BackupRun, ValidationRun
from tacticalrmm.test import TacticalTestCase

TOKEN_A = "a" * 64
TOKEN_B = "b" * 64


def feed(o, total_mb):
    """Post `total_mb` MB the way a runner does: 64 KB chunks of whole lines."""
    line = "x" * 1023 + "\n"
    chunk = line * 64                      # 64 KB
    off = o.log_bytes
    for _i in range(total_mb * 16):
        off = livelog.apply_chunk(o, off, chunk)
    return off


def fake(status="running", log="", log_bytes=0):
    return SimpleNamespace(id=1, status=status, log=log, log_bytes=log_bytes, message="", backend=None)


@mock.patch("backup.livelog.secrets_of", return_value=[])
class LiveLogLogicTests(SimpleTestCase):
    def test_append_in_order(self, _):
        o = fake()
        self.assertEqual(livelog.apply_chunk(o, 0, "one\ntwo\n"), 8)
        self.assertEqual(livelog.apply_chunk(o, 8, "three\n"), 14)
        self.assertEqual((o.log, o.log_bytes), ("one\ntwo\nthree\n", 14))

    def test_retry_is_idempotent_and_overlap_adds_only_new_bytes(self, _):
        o = fake()
        livelog.apply_chunk(o, 0, "abcdef")
        self.assertEqual(livelog.apply_chunk(o, 0, "abcdef"), 6)          # exact retry
        self.assertEqual(livelog.apply_chunk(o, 3, "defghi"), 9)          # overlaps 3 bytes
        self.assertEqual(o.log, "abcdefghi")

    def test_offsets_count_bytes_not_characters(self, _):
        o = fake()
        self.assertEqual(livelog.apply_chunk(o, 0, "héllo\n"), 7)         # é is 2 bytes
        chunk, new = livelog.read_from(o, 3)
        self.assertEqual((chunk, new), ("llo\n", 7))

    def test_closed_run_takes_nothing(self, _):
        for st in ("ok", "warn", "error", "cancelled"):
            o = fake(status=st)
            self.assertIsNone(livelog.apply_chunk(o, 0, "late\n"))
            self.assertEqual(o.log, "")

    def test_cap_trims_the_front_and_marks_once(self, _):
        o = fake()
        off = feed(o, 6)
        self.assertEqual(o.log_bytes, 6 * 1024 * 1024)
        self.assertLessEqual(len(o.log.encode()), livelog.LOG_CAP)
        self.assertTrue(o.log.startswith(livelog.MARKER))
        self.assertEqual(o.log.count(livelog.MARKER), 1)
        livelog.apply_chunk(o, off, "tail\n")
        self.assertEqual(o.log.count(livelog.MARKER), 1)
        self.assertTrue(o.log.endswith("tail\n"))

    def test_reader_behind_the_trim_jumps_forward_with_the_marker(self, _):
        o = fake()
        feed(o, 5)
        chunk, new = livelog.read_from(o, 0)
        self.assertTrue(chunk.startswith(livelog.MARKER))
        self.assertGreater(new, livelog.LOG_CAP // 2)
        base = livelog.stream_end(o) - len(o.log.encode()[len(livelog.MARKER.encode()):])
        chunk2, _n = livelog.read_from(o, base)
        self.assertFalse(chunk2.startswith(livelog.MARKER))
        self.assertEqual(chunk2[:4], "xxxx")

    def test_one_post_is_capped(self, _):
        o = fake()
        self.assertEqual(livelog.apply_chunk(o, 0, "z" * 1_000_000), livelog.POST_MAX * 4)

    def test_legacy_row_without_log_bytes_is_readable(self, _):
        o = fake(status="ok", log="old\nlog\n", log_bytes=0)
        self.assertEqual(livelog.stream_end(o), 8)
        chunk, new = livelog.read_from(o, 4)
        self.assertEqual((chunk, new), ("log\n", 8))

    def test_eof_only_when_terminal_and_caught_up(self, _):
        o = fake(status="running", log="abc\n", log_bytes=4)
        self.assertFalse(livelog.poll_payload(o, 4)["eof"])               # running: never eof
        o.status = "ok"
        with mock.patch.object(livelog, "READ_MAX", 2):
            self.assertFalse(livelog.poll_payload(o, 0)["eof"])           # finished but bytes left
        self.assertTrue(livelog.poll_payload(o, 0)["eof"])                # this poll delivers the last bytes
        self.assertTrue(livelog.poll_payload(o, 4)["eof"])
        self.assertTrue(livelog.poll_payload(o, 99)["eof"])               # ahead of the end: nothing left

    def test_final_report_keeps_the_streamed_log_unless_streaming_failed(self, _):
        o = fake(log="l1\nl2\nresult: ok\n", log_bytes=16)
        livelog.apply_final(o, "l2\nresult: ok\n")
        self.assertEqual(o.log, "l1\nl2\nresult: ok\n")
        n = fake()
        livelog.apply_final(n, "only the tail\n")
        self.assertEqual((n.log, n.log_bytes), ("only the tail\n", 14))

    def test_secret_is_masked_without_changing_the_length(self, _):
        o = fake()
        with mock.patch("backup.livelog.secrets_of", return_value=["hunter2-secret"]):
            livelog.apply_chunk(o, 0, "pw=hunter2-secret ok\n")
        self.assertNotIn("hunter2", o.log)
        self.assertEqual(len(o.log), len("pw=hunter2-secret ok\n"))
        self.assertEqual(o.log_bytes, len(o.log))


class LiveLogEndpointTests(TacticalTestCase):
    def setUp(self):
        self.authenticate()
        self.setup_coresettings()
        exp = timezone.now() + timedelta(hours=2)
        cl = baker.make("clients.Client")   # the log view only shows runs of a client the user may see
        self.run_a = baker.make("backup.BackupRun", client=cl, token=TOKEN_A, token_expires=exp, status="running", log="", log_bytes=0)
        self.run_b = baker.make("backup.BackupRun", token=TOKEN_B, token_expires=exp, status="running", log="", log_bytes=0)

    def post(self, token, offset, chunk, header=True):
        body = {"offset": offset, "chunk": chunk}
        if header:
            return self.client.post("/backup/agent/log/", body, format="json", HTTP_X_BACKUP_TOKEN=token)
        return self.client.post("/backup/agent/log/", {**body, "token": token}, format="json")

    def test_token_binds_the_run(self):
        self.assertEqual(self.post(TOKEN_A, 0, "for A\n").status_code, 200)
        self.assertEqual(self.post(TOKEN_B, 0, "for B\n", header=False).status_code, 200)
        self.run_a.refresh_from_db(); self.run_b.refresh_from_db()
        self.assertEqual(self.run_a.log, "for A\n")
        self.assertEqual(self.run_b.log, "for B\n")

    def test_bad_token_is_refused_and_nothing_written(self):
        self.assertEqual(self.post("c" * 64, 0, "x").status_code, 403)
        self.assertEqual(self.post("short", 0, "x").status_code, 403)
        self.run_a.refresh_from_db()
        self.assertEqual(self.run_a.log, "")

    def test_closed_run_ignores_late_posts(self):
        BackupRun.objects.filter(pk=self.run_a.pk).update(status="ok")
        r = self.post(TOKEN_A, 0, "late\n")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["closed"])
        self.run_a.refresh_from_db()
        self.assertEqual(self.run_a.log, "")

    def test_malformed_body(self):
        self.assertEqual(self.post(TOKEN_A, -1, "x").status_code, 400)
        self.assertEqual(self.post(TOKEN_A, "abc", "x").status_code, 400)
        self.assertEqual(self.post(TOKEN_A, 0, "x" * 200000).status_code, 413)

    def test_view_log_offset_and_old_behaviour(self):
        self.post(TOKEN_A, 0, "hello\nworld\n")
        r = self.client.get(f"/backup/runs/{self.run_a.pk}/log/?offset=6")
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data["offset"], r.data["chunk"], r.data["eof"]), (12, "world\n", False))
        self.assertIn("summary", r.data)
        BackupRun.objects.filter(pk=self.run_a.pk).update(status="ok")
        self.assertTrue(self.client.get(f"/backup/runs/{self.run_a.pk}/log/?offset=12").data["eof"])
        self.assertFalse(self.client.get(f"/backup/runs/{self.run_a.pk}/log/?offset=0").data["eof"])
        old = self.client.get(f"/backup/runs/{self.run_a.pk}/log/")
        self.assertEqual(old.data["log"], "hello\nworld\n")
        self.assertNotIn("eof", old.data)
