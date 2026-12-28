"""Policy engine 'winimg': dispatch picks the winimg runner, the job document is never served, restore/browse refuse it.

Run with:  python manage.py test backup.tests.test_winimg_engine   (needs the test database)
"""

from datetime import timedelta
from unittest import mock

from django.utils import timezone
from model_bakery import baker

from backup import logic
from backup.models import BackupPolicy, BackupRun
from tacticalrmm.constants import AGENT_STATUS_ONLINE
from tacticalrmm.test import TacticalTestCase

TOKEN = "e" * 64
SNAP = "a" * 64


class WinimgEngineTests(TacticalTestCase):
    def setUp(self):
        self.authenticate()
        self.setup_coresettings()
        self.client_obj = baker.make("clients.Client")
        self.site = baker.make("clients.Site", client=self.client_obj)
        self.agent = baker.make_recipe("agents.online_agent", site=self.site, plat="windows")
        self.backend = baker.make("backup.StorageBackend", client=self.client_obj, enabled=True, provider="s3")

    def make_run(self, engine, backend="default", **kw):
        policy = baker.make("backup.BackupPolicy", client=self.client_obj, engine=engine, enabled=True)
        return baker.make(
            "backup.BackupRun", policy=policy, backend=self.backend if backend == "default" else backend,
            host=self.agent.hostname, agent_id=self.agent.agent_id, os=kw.pop("os", "windows"), client=self.client_obj,
            site=self.site, status=kw.pop("status", "pending"), **kw,
        )

    def test_engine_defaults_to_restic(self):
        self.assertEqual(BackupPolicy().engine, "restic")

    @mock.patch("backup.logic.runner_script")
    def _dispatch(self, run, runner_script):
        runner_script.return_value = mock.Mock(pk=7)
        with mock.patch.object(type(self.agent), "run_script") as rs, \
                mock.patch.object(type(self.agent), "status", AGENT_STATUS_ONLINE, create=True):
            ok = logic.dispatch(run, self.agent)
        return ok, runner_script, rs

    def test_dispatch_picks_the_winimg_runner_without_a_destination(self):
        run = self.make_run("winimg", backend=None)
        ok, runner_script, rs = self._dispatch(run)
        self.assertTrue(ok)
        runner_script.assert_called_once_with("winimg")
        run.refresh_from_db()
        self.assertEqual(run.status, "dispatched")
        self.assertTrue(run.token)
        rs.assert_called_once()

    def test_dispatch_restic_is_unchanged(self):
        run = self.make_run("restic")
        ok, runner_script, _ = self._dispatch(run)
        self.assertTrue(ok)
        runner_script.assert_called_once_with("windows")

    def test_restic_without_a_destination_still_errors(self):
        run = self.make_run("restic", backend=None)
        ok, runner_script, _ = self._dispatch(run)
        self.assertFalse(ok)
        runner_script.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "error")

    def test_winimg_on_linux_host_errors(self):
        run = self.make_run("winimg", backend=None, os="linux")
        ok, runner_script, _ = self._dispatch(run)
        self.assertFalse(ok)
        runner_script.assert_not_called()

    def test_runner_file_is_registered(self):
        self.assertEqual(logic.RUNNERS["winimg"][1:], ("powershell", "winimg.ps1"))
        self.assertTrue((logic.RUNNER_DIR / "winimg.ps1").is_file())

    def test_agent_job_is_410_for_winimg(self):
        run = self.make_run("winimg", status="running", token=TOKEN, token_expires=timezone.now() + timedelta(hours=1))
        r = self.client.get("/backup/agent/job/", HTTP_X_BACKUP_TOKEN=TOKEN)
        self.assertEqual(r.status_code, 410)
        self.assertNotIn("repo_password", r.content.decode())
        run.refresh_from_db()
        self.assertEqual(run.status, "running")   # not failed by the refusal

    def test_agent_job_for_restic_still_serves_the_document(self):
        self.make_run("restic", status="running", token=TOKEN, token_expires=timezone.now() + timedelta(hours=1))
        with mock.patch("backup.logic.job_document", return_value={"run_id": 1}):
            r = self.client.get("/backup/agent/job/", HTTP_X_BACKUP_TOKEN=TOKEN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, {"run_id": 1})

    def test_restore_and_browse_refuse_a_winimg_host(self):
        self.make_run("winimg", status="ok")
        body = {"backend": self.backend.pk, "agent_id": self.agent.agent_id, "snapshot_id": SNAP, "kind": "files", "paths": ["/x"]}
        r = self.client.post("/backup/restores/", body, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("winimg", r.data["detail"])
        r = self.client.post(
            f"/backup/storage/{self.backend.pk}/browse/", {"agent_id": self.agent.agent_id, "op": "ls", "snapshot_id": SNAP, "path": "/"}, format="json"
        )   # restic-style listing of a winimg host stays refused (browsing is the winimg mounter path: test_winimg_browse)
        self.assertEqual(r.status_code, 400)
        self.assertIn("winimg", r.data["detail"])

    def test_restore_of_a_restic_host_is_not_refused_as_winimg(self):
        self.make_run("restic", status="ok")
        body = {"backend": self.backend.pk, "agent_id": self.agent.agent_id, "snapshot_id": SNAP, "kind": "files", "paths": ["/x"]}
        r = self.client.post("/backup/restores/", body, format="json")
        self.assertEqual(r.status_code, 404)   # the old answer: no repository yet

    def test_serializers_expose_engine(self):
        run = self.make_run("winimg", status="ok")
        r = self.client.get("/backup/runs/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["engine"] for x in r.data if x["id"] == run.pk], ["winimg"])
        r = self.client.get("/backup/policies/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("winimg", [x["engine"] for x in r.data])
