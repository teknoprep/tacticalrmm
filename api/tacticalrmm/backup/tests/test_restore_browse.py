"""Browse + restore: validation rules, listing caps, and the one-time token lookup.

Run with the rest of the suite:  python manage.py test backup
"""

from datetime import timedelta

from django.utils import timezone

from backup import logic
from backup.models import BackupRun, BrowseRequest, RestoreJob
from tacticalrmm.test import TacticalTestCase

SNAP = "a" * 64
IMG = "/vg0-root.img"


def _validate(**kw):
    args = dict(
        snapshot_id=SNAP,
        kind="files",
        paths=["/etc/hosts"],
        target_path="",
        overwrite=False,
        confirm=None,
        hostname="srv1",
        os_="linux",
        listed_paths={"/etc/hosts", "/etc", "/home", IMG},
    )
    args.update(kw)
    return logic.validate_restore(**args)


class ValidateRestoreTests(TacticalTestCase):
    def refused(self, **kw):
        with self.assertRaises(logic.RestoreValidationError):
            _validate(**kw)

    def test_defaults_to_a_fresh_folder(self):
        out = _validate()
        self.assertEqual(out["target_path"], "")          # the default is chosen once the id exists
        self.assertFalse(out["overwrite"])
        self.assertEqual(logic.default_target("linux", 7), "/var/tmp/rmm-restore/7")
        self.assertEqual(logic.default_target("windows", 7), "C:\\RMMRestore\\7")

    def test_snapshot_id_must_be_64_hex(self):
        for bad in ("latest", "", "abc123", "A" * 64, "g" * 64, "a" * 63, "a" * 65, None, 12):
            self.refused(snapshot_id=bad)
        _validate(snapshot_id="0123456789abcdef" * 4)

    def test_paths_must_be_absolute_and_listed(self):
        self.refused(paths=[])
        self.refused(paths="/etc/hosts")
        self.refused(paths=["etc/hosts"])
        self.refused(paths=["/etc/../root"])
        self.refused(paths=["/etc/ho\nsts"])
        self.refused(paths=["/"])
        self.refused(paths=["/etc/shadow"])              # not in the cached listing
        self.refused(listed_paths=None)                  # nothing browsed yet
        self.assertEqual(_validate(paths=["/etc/", "/etc"])["paths"], ["/etc"])

    def test_original_location_needs_overwrite_and_hostname(self):
        self.refused(overwrite=True)
        self.refused(overwrite=True, confirm="other")
        self.refused(overwrite=True, confirm="SRV1")
        self.refused(overwrite=True, confirm="srv1", target_path="/tmp/x")
        self.refused(overwrite="true", confirm="srv1", target_path="/")   # a string is not True
        out = _validate(overwrite=True, confirm="srv1")
        self.assertTrue(out["overwrite"])
        self.assertEqual(out["target_path"], "")

    def test_alternate_target_rules(self):
        self.assertEqual(_validate(target_path="/srv/restore//a/")["target_path"], "/srv/restore/a")
        self.refused(target_path="relative/dir")
        self.refused(target_path="/srv/../etc")
        self.refused(target_path="/")
        self.refused(target_path="/proc/x")
        self.refused(target_path="/dev")
        self.refused(target_path="/srv/r", target_exists=True, target_nonempty=True)
        _validate(target_path="/srv/r", target_exists=True, target_nonempty=False)   # an empty folder is fine

    def test_windows_targets(self):
        w = dict(os_="windows", paths=["/C/Users"], listed_paths={"/C/Users"})
        self.assertEqual(_validate(target_path="D:\\Restore\\", **w)["target_path"], "D:\\Restore")
        for bad in ("\\\\srv\\share", "Restore", "D:\\a\\..\\b", "D:\\a&b", "D:\\", "\\\\.\\PhysicalDrive0"):
            self.refused(target_path=bad, **w)

    def test_image_target_rules(self):
        img = dict(kind="image", paths=[IMG])
        self.assertEqual(_validate(target_path="/var/tmp/x.img", **img)["target_path"], "/var/tmp/x.img")
        self.assertEqual(_validate(**img)["target_path"], "")
        for bad in ("/dev/sdb", "/dev/mapper/vg0-root", "/proc/self/mem", "/sys/x", "x.img", "/"):
            self.refused(target_path=bad, **img)
        self.refused(target_path="/var/tmp/x.img", target_exists=True, **img)
        self.refused(target_path="/var/tmp/x.img", overwrite=True, confirm="srv1", **img)
        self.refused(paths=[IMG, "/etc"], target_path="/var/tmp/x.img", kind="image")
        self.assertEqual(logic.default_target("linux", 3, "image"), "/var/tmp/rmm-restore/3.img")

    def test_kind(self):
        self.refused(kind="disk")


class ListingTests(TacticalTestCase):
    def test_ls_is_capped_at_5000(self):
        data = [{"name": f"f{i}", "path": f"/d/f{i}", "type": "file", "size": i, "mtime": "2025-01-01"} for i in range(5100)]
        res, truncated = logic.clean_listing("ls", data)
        self.assertEqual(len(res["entries"]), 5000)
        self.assertTrue(truncated)
        res, truncated = logic.clean_listing("ls", data[:5000])
        self.assertEqual(len(res["entries"]), 5000)
        self.assertFalse(truncated)

    def test_the_folder_itself_is_not_an_entry(self):
        data = [{"path": "/d", "type": "dir"}] + [{"path": f"/d/f{i}", "type": "file"} for i in range(5000)]
        res, truncated = logic.clean_listing("ls", data, skip_path="/d")
        self.assertEqual(len(res["entries"]), 5000)
        self.assertFalse(truncated)
        self.assertNotIn("/d", [e["path"] for e in res["entries"]])

    def test_ls_is_whitelisted(self):
        res, _ = logic.clean_listing(
            "ls", [{"path": "/a/b", "type": "weird", "size": -1, "uid": 0, "secret": "x"}, "junk", {"name": "no path"}]
        )
        self.assertEqual(res["entries"], [{"name": "b", "path": "/a/b", "type": "file", "size": 0, "mtime": ""}])

    def test_snapshot_sizes_from_summary(self):
        old = ["id", "short_id", "time", "hostname", "paths", "tags"]
        snaps = [
            {"id": "a" * 64, "time": "2025-01-02T00:00:00Z", "tags": ["x"], "summary": {
                "total_bytes_processed": 1000, "data_added": 50, "data_added_packed": 20, "total_files_processed": 7}},
            {"id": "b" * 64, "time": "2025-01-01T00:00:00Z"},
            {"id": "c" * 64, "time": "2024-12-01T00:00:00Z", "summary": {"total_bytes_processed": "junk"}},
        ]
        res, _ = logic.clean_listing("snapshots", snaps, sizes={"b" * 64: 5, "c" * 64: -1})
        a, b, c = res["snapshots"]
        self.assertEqual((a["size"], a["added"], a["added_packed"], a["files"]), (1000, 50, 20, 7))
        self.assertEqual((b["size"], b["added"], b["files"]), (5, None, None))   # runner fallback
        self.assertIsNone(c["size"])
        res, _ = logic.clean_listing("snapshots", snaps[1:2])
        self.assertIsNone(res["snapshots"][0]["size"])                            # no summary, no fallback
        for k in old:
            self.assertIn(k, a)

    def test_snapshots_need_a_real_id_and_are_newest_first(self):
        res, _ = logic.clean_listing(
            "snapshots",
            [
                {"id": "b" * 64, "time": "2025-01-02T00:00:00Z", "hostname": "h", "paths": ["/"], "tags": ["t"], "x": 1},
                {"id": "short"},
                {"id": "c" * 64, "time": "2025-01-03T00:00:00Z"},
            ],
        )
        self.assertEqual([s["id"] for s in res["snapshots"]], ["c" * 64, "b" * 64])
        self.assertNotIn("x", res["snapshots"][1])


class TokenLookupTests(TacticalTestCase):
    """The three agent endpoints accept the token of a run, a restore and a browse request."""

    def setUp(self):
        self.setup_client()
        now = timezone.now()
        self.exp = now + timedelta(hours=1)
        self.run = BackupRun.objects.create(host="h", agent_id="A1", status="running", token="1" * 64, token_expires=self.exp)
        self.restore = RestoreJob.objects.create(
            agent_id="A1", host="h", snapshot_id=SNAP, status="running", token="2" * 64, token_expires=self.exp,
            paths=["/etc"],
        )
        self.browse = BrowseRequest.objects.create(
            agent_id="A1", op="snapshots", status="dispatched", token="3" * 64, token_expires=self.exp
        )

    def get(self, url, token):
        return self.client.get(url, HTTP_X_BACKUP_TOKEN=token)

    def test_cancel_endpoint_resolves_all_three(self):
        for token in ("1" * 64, "2" * 64, "3" * 64):
            r = self.get("/backup/agent/cancel/", token)
            self.assertEqual(r.status_code, 200, token[0])
            self.assertFalse(r.data["cancel"])
        RestoreJob.objects.filter(pk=self.restore.pk).update(cancel_requested=True)
        self.assertTrue(self.get("/backup/agent/cancel/", "2" * 64).data["cancel"])

    def test_unknown_short_and_expired_tokens_are_refused(self):
        self.assertEqual(self.get("/backup/agent/cancel/", "9" * 64).status_code, 403)
        self.assertEqual(self.get("/backup/agent/cancel/", "2" * 10).status_code, 403)
        self.assertEqual(self.get("/backup/agent/cancel/", "").status_code, 403)
        RestoreJob.objects.filter(pk=self.restore.pk).update(token_expires=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.get("/backup/agent/cancel/", "2" * 64).status_code, 403)

    def test_a_finished_object_has_no_token(self):
        logic.finish_restore(self.restore, "ok", "done")
        self.restore.refresh_from_db()
        self.assertIsNone(self.restore.token)
        logic.finish_browse(self.browse, "done", result={"entries": []})
        self.browse.refresh_from_db()
        self.assertIsNone(self.browse.token)

    def test_report_stores_restore_counters(self):
        r = self.client.post(
            "/backup/agent/report/",
            {"phase": "done", "status": "ok", "message": "restored", "files_restored": 12, "bytes_restored": 3456, "log": "x"},
            format="json",
            HTTP_X_BACKUP_TOKEN="2" * 64,
        )
        self.assertEqual(r.status_code, 200)
        self.restore.refresh_from_db()
        self.assertEqual((self.restore.status, self.restore.files_restored, self.restore.bytes_restored), ("ok", 12, 3456))

    def test_report_stores_a_capped_listing(self):
        entries = [{"name": f"f{i}", "path": f"/f{i}", "type": "file", "size": 1, "mtime": ""} for i in range(5300)]
        BrowseRequest.objects.filter(pk=self.browse.pk).update(op="ls", snapshot_id=SNAP, path="/")
        r = self.client.post(
            "/backup/agent/report/",
            {"phase": "done", "status": "ok", "op": "ls", "entries": entries},
            format="json",
            HTTP_X_BACKUP_TOKEN="3" * 64,
        )
        self.assertEqual(r.status_code, 200)
        self.browse.refresh_from_db()
        self.assertEqual(self.browse.status, "done")
        self.assertEqual(len(self.browse.result["entries"]), 5000)
        self.assertTrue(self.browse.truncated)

    def test_cancelled_needs_an_operator(self):
        self.client.post(
            "/backup/agent/report/", {"phase": "done", "status": "cancelled", "message": "x"},
            format="json", HTTP_X_BACKUP_TOKEN="2" * 64,
        )
        self.restore.refresh_from_db()
        self.assertEqual(self.restore.status, "error")
