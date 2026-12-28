"""Browse and restore files of a winimg (block image) backup through the winimg mounter service (client mocked).

Run with:  python manage.py test backup.tests.test_winimg_browse   (needs the test database)
"""

import os
from unittest import mock

from model_bakery import baker

from backup import imagebrowse, winimgmounter
from backup.crypto import encrypt
from backup.models import BackupRepoKey, BrowseRequest, ImageSession, RestoreJob
from tacticalrmm.test import TacticalTestCase

TOKEN = "mounter-secret-token-123"
REPO_PW = "target-repo-password-xyz"
SRC_PW = "source-repo-password-abc"
MSID = "sess-1"


class WinimgBrowseTests(TacticalTestCase):
    def setUp(self):
        self.authenticate()
        self.setup_coresettings()
        self.client_obj = baker.make("clients.Client")
        self.site = baker.make("clients.Site", client=self.client_obj)
        self.source = baker.make_recipe("agents.online_agent", site=self.site, plat="windows")
        self.target = baker.make_recipe("agents.online_agent", site=self.site, plat="windows")
        self.backend = baker.make(
            "backup.StorageBackend", client=self.client_obj, enabled=True, provider="s3",
            endpoint="https://s3.example.test", share="bucket", path="rmm",
        )
        policy = baker.make("backup.BackupPolicy", client=self.client_obj, engine="winimg", enabled=True)
        baker.make(
            "backup.BackupRun", policy=policy, backend=self.backend, host=self.source.hostname,
            agent_id=self.source.agent_id, os="windows", client=self.client_obj, site=self.site, status="ok",
        )
        self.env = mock.patch.dict(os.environ, {"RMM_WINIMG_MOUNTER_URL": "http://127.0.0.1:1", "RMM_WINIMG_MOUNTER_TOKEN": TOKEN})
        self.env.start()
        self.addCleanup(self.env.stop)

    def browse(self, **kw):
        body = {"agent_id": self.source.agent_id, "op": "ils", "snapshot_id": "latest", "path": "/", **kw}
        return self.client.post(f"/backup/storage/{self.backend.pk}/browse/", body, format="json")

    def open_session(self):
        with mock.patch("backup.winimgmounter.mount", return_value={"session_id": MSID, "size": 10}) as m, \
                mock.patch("backup.winimgmounter.list_dir", return_value=[{"name": "Users", "type": "dir", "size": 0, "mtime": 1}]):
            r = self.browse()
        return r, m

    def target_key(self):
        return BackupRepoKey.objects.create(
            backend=self.backend, agent_id=self.target.agent_id, repo_path="t/repo", password_enc=encrypt(REPO_PW),
        )

    def test_browse_is_allowed_and_creates_a_session(self):
        r, mount = self.open_session()
        self.assertEqual(r.status_code, 200, r.data)
        mount.assert_called_once_with("latest")
        s = ImageSession.objects.get()
        self.assertEqual((s.engine, s.status, s.mounter_session_id, s.exec_host_id), ("winimg", "ready", MSID, None))
        br = BrowseRequest.objects.get(op="ils")
        self.assertEqual(br.status, "done")
        self.assertEqual(br.result["entries"][0]["path"], "/Users")

    def test_snapshots_lists_the_latest_manifest(self):
        r = self.client.post(
            f"/backup/storage/{self.backend.pk}/browse/", {"agent_id": self.source.agent_id, "op": "snapshots"}, format="json")
        self.assertEqual(r.status_code, 200)

    def test_busy_mounter_is_a_409(self):
        with mock.patch("backup.winimgmounter.mount", side_effect=winimgmounter.MounterError("busy", 409)):
            r = self.browse()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(ImageSession.objects.get().status, "error")

    def test_cancel_unmounts(self):
        self.open_session()
        s = ImageSession.objects.get()
        with mock.patch("backup.winimgmounter.unmount", return_value=True) as um:
            r = self.client.post(f"/backup/image-sessions/{s.pk}/cancel/")
        self.assertEqual(r.status_code, 202)
        um.assert_called_once_with(MSID)
        s.refresh_from_db()
        self.assertEqual((s.status, s.mounter_session_id), ("cancelled", ""))

    def test_idle_expiry_unmounts(self):
        self.open_session()
        s = ImageSession.objects.get()
        with mock.patch("backup.winimgmounter.unmount", return_value=True) as um:
            imagebrowse.finish_session(s, "expired", "30 minutes idle")
        um.assert_called_once_with(MSID)

    def test_unmount_failure_does_not_break_cancel(self):
        self.open_session()
        s = ImageSession.objects.get()
        with mock.patch("backup.winimgmounter.unmount", side_effect=winimgmounter.MounterError("down")):
            self.assertTrue(imagebrowse.cancel_session(s))

    def restore(self):
        paths_seen = BrowseRequest.objects.get(op="ils").result["entries"][0]["path"]
        s = ImageSession.objects.get()
        body = {"backend": self.backend.pk, "agent_id": self.target.agent_id, "kind": "imagefiles",
                "image_session": s.pk, "image_path": s.image_path, "paths": [paths_seen]}
        return self.client.post("/backup/restores/", body, format="json")

    def test_extract_uses_the_target_repo_not_the_source(self):
        self.target_key()
        self.open_session()
        BackupRepoKey.objects.create(
            backend=self.backend, agent_id=self.source.agent_id, repo_path="s/repo", password_enc=encrypt(SRC_PW))
        with mock.patch("backup.winimgmounter.extract", return_value="c" * 64) as ex, \
                mock.patch("backup.logic.dispatch_read"):
            r = self.restore()
        self.assertEqual(r.status_code, 201, r.data)
        sid, paths, repo, pw = ex.call_args.args
        self.assertEqual((sid, paths, pw), (MSID, ["Users"], REPO_PW))
        self.assertIn("t/repo", repo)
        self.assertNotIn("s/repo", repo)
        self.assertNotEqual(pw, SRC_PW)
        job = RestoreJob.objects.get()
        self.assertEqual((job.status, job.extract_snapshot_id), ("pending", "c" * 64))
        self.assertNotIn(REPO_PW, repr(list(RestoreJob.objects.values())))
        self.assertNotIn(REPO_PW, repr(r.data))

    def test_restore_refused_without_target_repository_key(self):
        self.open_session()
        with mock.patch("backup.winimgmounter.extract") as ex:
            r = self.restore()
        self.assertIn(r.status_code, (400, 404))
        ex.assert_not_called()
        self.assertFalse(RestoreJob.objects.exists())

    def test_token_and_password_never_in_error_text(self):
        import urllib.error

        def boom(*a, **k):
            raise urllib.error.URLError(f"cannot connect with {TOKEN} and {REPO_PW}")

        with mock.patch("urllib.request.urlopen", side_effect=boom):
            with self.assertRaises(winimgmounter.MounterError) as cm:
                winimgmounter.extract("s", ["a"], "s3:x", REPO_PW)
        self.assertNotIn(TOKEN, str(cm.exception))
        self.assertNotIn(REPO_PW, str(cm.exception))
        self.assertEqual(winimgmounter.scrub(f"x {TOKEN} y"), "x *** y")

    def test_failed_extract_error_is_scrubbed_on_the_job(self):
        self.target_key()
        self.open_session()
        err = winimgmounter.MounterError(winimgmounter.scrub(f"bad {TOKEN} {REPO_PW}", (REPO_PW,)), 500)
        with mock.patch("backup.winimgmounter.extract", side_effect=err):
            self.restore()
        job = RestoreJob.objects.get()
        self.assertEqual(job.status, "error")
        self.assertNotIn(TOKEN, job.message)
        self.assertNotIn(REPO_PW, job.message)


class WinimgRestoreToAgentTests(WinimgBrowseTests):
    """Restore chosen files of an image to a chosen agent and folder (agent layer mocked)."""

    def body(self, **kw):
        s = ImageSession.objects.get()
        b = {"backend": self.backend.pk, "agent_id": self.target.agent_id, "kind": "imagefiles",
             "image_session": s.pk, "image_path": s.image_path, "paths": ["/Users"], "target_path": "C:\\Restored"}
        b.update(kw)
        return b

    def post(self, **kw):
        return self.client.post("/backup/restores/", self.body(**kw), format="json")

    def test_valid_restore_reaches_the_chosen_agent(self):
        self.target_key()
        self.open_session()
        with mock.patch("backup.winimgmounter.extract", return_value="c" * 64) as ex, \
                mock.patch("backup.logic.dispatch_read") as dr:
            r = self.post()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(ex.call_args.args[1], ["Users"])
        job = RestoreJob.objects.get()
        dr.assert_called_once()
        self.assertEqual(dr.call_args.args[1].agent_id, self.target.agent_id)
        self.assertEqual((job.agent_id, job.paths, job.target_path), (self.target.agent_id, ["/Users"], "C:\\Restored"))
        self.assertTrue(job.requested_by)

    def test_dotdot_path_is_rejected(self):
        self.target_key()
        self.open_session()
        with mock.patch("backup.winimgmounter.extract") as ex, mock.patch("backup.logic.dispatch_read") as dr:
            r = self.post(paths=["/Users/../../Windows"])
        self.assertEqual(r.status_code, 400)
        ex.assert_not_called()
        dr.assert_not_called()
        self.assertFalse(RestoreJob.objects.exists())

    def test_missing_agent_is_rejected_and_no_job(self):
        self.target_key()
        self.open_session()
        with mock.patch("backup.winimgmounter.extract") as ex, mock.patch("backup.logic.dispatch_read") as dr:
            r = self.post(agent_id="does-not-exist")
        self.assertEqual(r.status_code, 400)
        ex.assert_not_called()
        dr.assert_not_called()
        self.assertFalse(RestoreJob.objects.exists())

    def test_overwrite_off_is_passed_to_the_agent_as_false(self):
        self.target_key()
        self.open_session()
        with mock.patch("backup.winimgmounter.extract", return_value="c" * 64), mock.patch("backup.logic.dispatch_read"):
            r = self.post()
        self.assertEqual(r.status_code, 201, r.data)
        job = RestoreJob.objects.get()
        self.assertFalse(job.overwrite)
        from backup import logic
        job.extract_snapshot_id = "c" * 64
        doc = logic.read_document(job, self.target)
        self.assertIs(doc["overwrite"], False)
        self.assertEqual(doc["target_path"], "C:\\Restored")

    def test_overwrite_on_needs_a_destination_and_is_passed_true(self):
        self.target_key()
        self.open_session()
        with mock.patch("backup.winimgmounter.extract", return_value="c" * 64), mock.patch("backup.logic.dispatch_read"):
            self.assertEqual(self.post(overwrite=True, target_path="").status_code, 400)
            self.assertEqual(self.post(overwrite=True).status_code, 201)
        self.assertTrue(RestoreJob.objects.get().overwrite)
