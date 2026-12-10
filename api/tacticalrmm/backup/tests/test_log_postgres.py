"""Postgres regression tests: the live-log endpoint and the Protected / Unprotected split.

WHY THIS FILE EXISTS: POST /backup/agent/log/ shipped returning 500 for every chunk in production because
the locking query combined select_for_update() with select_related() on a nullable FK. PostgreSQL refuses that
("FOR UPDATE cannot be applied to the nullable side of an outer join", NotSupportedError); SQLite has no row
locks and silently ignores select_for_update(), so a suite that only ran on SQLite stayed green. These tests
therefore REFUSE to run on any other database than PostgreSQL.

Run:  GHACTIONS=1 python manage.py test backup.tests.test_log_postgres   (CI settings = local Postgres)
"""

import threading
from datetime import timedelta

from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from model_bakery import baker

from backup import livelog, report
from backup.models import BackupPolicy, BackupPolicyHostOverride, BackupRun
from tacticalrmm.test import TacticalTestCase

TOKEN = "t" * 64


def need_postgres():
    assert connection.vendor == "postgresql", "these tests are meaningless on " + connection.vendor


class PostgresLogEndpointTests(TacticalTestCase):
    def setUp(self):
        need_postgres()
        self.authenticate()
        self.setup_coresettings()
        # backend=None on purpose: the nullable FK is exactly what made FOR UPDATE + select_related fail
        self.run_ = baker.make(
            "backup.BackupRun", client=baker.make("clients.Client"), backend=None, token=TOKEN,
            token_expires=timezone.now() + timedelta(hours=2), status="running", log="", log_bytes=0, log_sent=0,
        )

    def post(self, offset, chunk, token=TOKEN):
        return self.client.post("/backup/agent/log/", {"offset": offset, "chunk": chunk}, format="json",
                                HTTP_X_BACKUP_TOKEN=token)

    def test_two_chunks_are_both_stored(self):
        self.assertEqual(self.post(0, "first\n").status_code, 200)      # was 500 on Postgres
        r = self.post(6, "second\n")
        self.assertEqual((r.status_code, r.data["offset"]), (200, 13))
        self.run_.refresh_from_db()
        self.assertEqual(self.run_.log, "first\nsecond\n")

    def test_duplicate_offset_does_not_duplicate_data(self):
        self.post(0, "first\n")
        r = self.post(0, "first\n")
        self.assertEqual((r.status_code, r.data["offset"]), (200, 6))
        self.run_.refresh_from_db()
        self.assertEqual(self.run_.log, "first\n")

    def test_out_of_order_chunk_is_409_and_nothing_is_stored(self):
        self.post(0, "first\n")
        with self.assertLogs("trmm", level="WARNING") as cm:
            r = self.post(100, "late\n")
        self.assertEqual((r.status_code, r.data["offset"]), (409, 6))
        self.assertIn(f"id={self.run_.pk}", cm.output[0])
        self.assertNotIn(TOKEN, cm.output[0])
        self.run_.refresh_from_db()
        self.assertEqual(self.run_.log, "first\n")
        self.assertEqual(self.post(6, "second\n").status_code, 200)     # resuming where told works

    def test_malformed_and_foreign_chunks_are_4xx_never_500(self):
        with self.assertLogs("trmm", level="WARNING"):
            self.assertEqual(self.post(0, 12345).status_code, 400)
            self.assertEqual(self.post("x", "a").status_code, 400)
        self.assertEqual(self.post(0, "a", token="z" * 64).status_code, 403)
        self.assertEqual(self.client.post("/backup/agent/log/", ["junk"], format="json",
                                          HTTP_X_BACKUP_TOKEN=TOKEN).status_code, 200)   # list body = offset 0, empty chunk
        self.assertEqual(self.client.post("/backup/agent/log/", {"token": ["a"]}, format="json").status_code, 403)

    def test_validation_log_chunk(self):
        v = baker.make("backup.ValidationRun", backend=None, token="v" * 64, status="running", log="", log_bytes=0,
                       token_expires=timezone.now() + timedelta(hours=1))
        r = self.client.post("/backup/agent/log/", {"offset": 0, "chunk": "vm up\n"}, format="json",
                             HTTP_X_BACKUP_TOKEN="v" * 64)
        self.assertEqual(r.status_code, 200)
        v.refresh_from_db()
        self.assertEqual(v.log, "vm up\n")


class PostgresConcurrentChunksTests(TransactionTestCase):
    """Real threads, real row locks: two workers posting the SAME offset must store it once."""

    def test_same_offset_from_two_connections_is_stored_once(self):
        need_postgres()
        run = baker.make("backup.BackupRun", backend=None, token=TOKEN, status="running", log="", log_bytes=0, log_sent=0)
        barrier, out = threading.Barrier(2), []

        def worker():
            try:
                barrier.wait()
                out.append(livelog.append(BackupRun, run.pk, 0, "same chunk\n"))
            except Exception as e:   # noqa: BLE001
                out.append(e)
            finally:
                connections.close_all()

        ts = [threading.Thread(target=worker) for _ in range(2)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(out, [11, 11])
        run.refresh_from_db()
        self.assertEqual(run.log, "same chunk\n")
        self.assertEqual(run.log_sent, 11)


class ProtectedFilterTests(TacticalTestCase):
    """protected + unprotected == all, from the one helper the hosts endpoint also uses."""

    def setUp(self):
        need_postgres()
        self.authenticate()
        self.setup_coresettings()
        self.client_ = baker.make("clients.Client")
        self.site = baker.make("clients.Site", client=self.client_)
        self.store = baker.make("backup.StorageBackend", client=self.client_, enabled=True)
        mk = lambda **kw: baker.make_recipe("agents.agent", site=self.site, plat="linux", monitoring_type="server", **kw)  # noqa: E731
        self.a = {n: mk(hostname=n) for n in ("none", "disabled", "nostorage", "override", "neverran", "ok")}
        job = lambda **kw: baker.make("backup.BackupPolicy", client=self.client_, **kw)  # noqa: E731
        sel = dict(target_mode="selected")
        job(name="off", enabled=False, backend=self.store, target_agents=[self.a["disabled"].agent_id], **sel)
        job(name="nostore", enabled=True, backend=None, target_agents=[self.a["nostorage"].agent_id], **sel)
        self.ovjob = job(name="ov", enabled=True, backend=self.store, **sel)
        BackupPolicyHostOverride.objects.create(policy=self.ovjob, agent_id=self.a["override"].agent_id, notify_mode="never")
        job(name="live", enabled=True, backend=self.store,
            target_agents=[self.a["neverran"].agent_id, self.a["ok"].agent_id], **sel)
        baker.make("backup.BackupRun", agent_id=self.a["ok"].agent_id, status="ok", backend=self.store,
                   finished_at=timezone.now())   # "neverran" has no run at all

    def test_partition(self):
        agents = list(self.a.values())
        jobs = list(BackupPolicy.objects.select_related("backend"))
        ov = report.override_policies([a.agent_id for a in agents])
        prot, unprot = report.split_protection(agents, jobs, ov)
        self.assertEqual(len(prot) + len(unprot), len(agents))
        self.assertEqual({a.hostname for a in prot}, {"override", "neverran", "ok"})
        self.assertEqual({a.hostname for a in unprot}, {"none", "disabled", "nostorage"})

    def test_endpoint_rows_add_up(self):
        r = self.client.get("/backup/hosts/?all=1")
        self.assertEqual(r.status_code, 200)
        rows = {x["host"]: x["protected"] for x in r.data}
        self.assertEqual(set(rows), set(self.a))
        self.assertEqual({h for h, p in rows.items() if p}, {"override", "neverran", "ok"})
        self.assertEqual(sum(rows.values()) + sum(not p for p in rows.values()), len(r.data))
