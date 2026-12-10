"""System state as an independent checkbox, and its restore (no Windows host here).

Exercised for real: migration 0020's data step, the override merge, the serializer rules, the restore API rules, the
runner's DoState/DoFiles block (extracted and run in PowerShell with stubs, when podman/pwsh is available).
NOT exercised: wbadmin backup / systemstaterecovery, restic against a repository, a reboot - there is no Windows host.

    python manage.py test backup.tests.test_systemstate
"""

import importlib
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import SkipTest, mock

from django.apps import apps
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from backup import logic, report, views
from backup.models import BackupPolicy, BackupPolicyHostOverride, BackupRun, BrowseRequest, StorageBackend, BackupRepoKey
from backup.serializers import BackupPolicySerializer, BackupPolicyHostOverrideSerializer

RUN = Path(logic.RUNNER_DIR)
SNAP = "a" * 64
SNAP2 = "b" * 64
E = logic.RestoreValidationError


def policy(**kw):
    kw.setdefault("name", "j")
    kw.setdefault("windows_paths", ["C:\\Data"])
    kw.setdefault("paths", ["/etc"])
    return BackupPolicy.objects.create(**kw)


class MigrationTests(TestCase):
    def test_legacy_systemstate_type_becomes_files_plus_checkbox(self):
        mig = importlib.import_module("backup.migrations.0020_systemstate_checkbox")
        old = policy(name="old")
        keep = policy(name="keep", backuptype="image")
        BackupPolicy.objects.filter(pk=old.pk).update(backuptype="systemstate")
        ov = BackupPolicyHostOverride.objects.create(policy=keep, agent_id="A1")
        BackupPolicyHostOverride.objects.filter(pk=ov.pk).update(backuptype="systemstate")
        for _ in range(2):   # idempotent
            mig.systemstate_type_to_checkbox(apps, None)
            old.refresh_from_db(); keep.refresh_from_db(); ov.refresh_from_db()
            self.assertEqual((old.backuptype, old.include_systemstate), ("files", True))
            self.assertEqual((ov.backuptype, ov.include_systemstate), ("files", True))
            self.assertEqual((keep.backuptype, keep.include_systemstate), ("image", False))

    def test_ui_choices_have_no_systemstate(self):
        self.assertNotIn("systemstate", [k for k, _ in BackupPolicy.BACKUP_TYPES])


class OverrideTests(TestCase):
    def eff(self, job_on, ov_val, os_="windows", **ov):
        job = policy(include_systemstate=job_on)
        probe = BackupPolicyHostOverride(policy=job, agent_id="A1", include_systemstate=ov_val, **ov)
        return logic.effective_settings(job, "A1", os_=os_, override=probe)

    def test_null_override_inherits_the_job(self):
        self.assertTrue(self.eff(True, None)["include_systemstate"])
        self.assertFalse(self.eff(False, None)["include_systemstate"])

    def test_non_null_override_wins_both_ways(self):
        self.assertFalse(self.eff(True, False)["include_systemstate"])
        self.assertTrue(self.eff(False, True)["include_systemstate"])

    def test_linux_host_never_gets_it(self):
        self.assertFalse(self.eff(True, True, os_="linux")["include_systemstate"])

    def test_legacy_type_value_is_files_plus_state(self):
        e = self.eff(False, None, backuptype="systemstate")
        self.assertEqual((e["backuptype"], e["include_systemstate"]), ("files", True))

    def test_document_key(self):
        job = policy(include_systemstate=True, os_target="windows")
        backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        job.backend = backend
        job.save()
        run = BackupRun.objects.create(host="h", agent_id="A1", backend=backend, policy=job)
        agent = SimpleNamespace(agent_id="A1", hostname="h", plat="windows")
        with mock.patch.object(logic, "repo_key_for", return_value=SimpleNamespace(repo_path="x", password="p")):
            doc = logic.job_document(run, agent)
        self.assertIs(doc["rmm_backup_include_systemstate"], True)
        self.assertNotIn("rmm_backup_systemstate", doc)


class SerializerTests(TestCase):
    def validate(self, **data):
        backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        base = {"backend": backend, "paths": ["/etc"], "windows_paths": ["C:\\Data"], "consistency": "none"}
        base.update(data)
        s = BackupPolicySerializer(context={"request": None})
        with mock.patch("backup.serializers._check_client"):
            return s.validate(base)

    def test_linux_only_job_rejects_it(self):
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError) as cm:
            self.validate(os_target="linux", include_systemstate=True)
        self.assertIn("include_systemstate", cm.exception.detail)
        self.assertIn("Windows-only", str(cm.exception.detail["include_systemstate"]))

    def test_windows_and_both_accept_it(self):
        for t in ("windows", "any"):
            self.assertTrue(self.validate(os_target=t, include_systemstate=True)["include_systemstate"])

    def test_systemstate_is_not_a_backup_type_any_more(self):
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            self.validate(os_target="windows", backuptype="systemstate")

    def test_override_serializer_rejects_it_for_a_linux_job(self):
        s = BackupPolicyHostOverrideSerializer(data={"include_systemstate": True}, partial=True, context={"os_target": "linux"})
        self.assertFalse(s.is_valid())
        self.assertIn("include_systemstate", s.errors)
        ok = BackupPolicyHostOverrideSerializer(data={"include_systemstate": True}, partial=True, context={"os_target": "any"})
        self.assertTrue(ok.is_valid(), ok.errors)


class RestoreRulesTests(SimpleTestCase):
    def v(self, **kw):
        base = dict(snapshot_id=SNAP, confirm="srv1", acknowledge=True, hostname="srv1", target_os="windows")
        base.update(kw)
        return logic.validate_systemstate_restore(**base)

    def test_ok_needs_both(self):
        c = self.v()
        self.assertEqual(c["kind"], "systemstate")
        self.assertFalse(c["authoritative_sysvol"])
        self.assertTrue(self.v(authoritative=True)["authoritative_sysvol"])

    def test_typed_confirm_required(self):
        for bad in (None, "", "SRV1", "srv2"):
            with self.assertRaisesRegex(E, "confirm"):
                self.v(confirm=bad)

    def test_acknowledge_required(self):
        for bad in (None, False, "true", 1):
            with self.assertRaisesRegex(E, "acknowledge_systemstate"):
                self.v(acknowledge=bad)

    def test_non_windows_target_rejected(self):
        with self.assertRaisesRegex(E, "Windows-only"):
            self.v(target_os="linux")

    def test_full_snapshot_id(self):
        with self.assertRaises(E):
            self.v(snapshot_id="latest")


class RestoreApiTests(TestCase):
    """POST restores/ kind systemstate through the view (agents and permission lookups stubbed)."""

    def setUp(self):
        self.backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        BackupRepoKey.objects.create(backend=self.backend, agent_id="A1", host="srv1", repo_path="c/a", password_enc="x")
        BrowseRequest.objects.create(
            backend=self.backend, agent_id="A1", op="snapshots", status="done", finished_at=timezone.now(),
            result={"snapshots": [
                {"id": SNAP2, "time": "2024-02-02T00:00:00Z", "tags": ["rmm-backup", "systemstate"]},
                {"id": SNAP, "time": "2024-01-01T00:00:00Z", "tags": ["rmm-backup", "systemstate"]},
                {"id": "c" * 64, "time": "2024-03-03T00:00:00Z", "tags": ["rmm-backup"]},
            ]},
        )

    def post(self, plat="windows", **body):
        from rest_framework.parsers import JSONParser
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        agent = SimpleNamespace(agent_id="A1", hostname="srv1", plat=plat, site=SimpleNamespace(client_id=1, client=None), status="online")
        data = {"backend": self.backend.id, "agent_id": "A1", "kind": "systemstate"}
        data.update(body)
        req = Request(APIRequestFactory().post("/x", data, format="json"), parsers=[JSONParser()])
        req.user = SimpleNamespace(username="u")
        view = views.GetAddRestores()
        with mock.patch.object(views, "get_object_or_404", side_effect=[self.backend, agent]), \
             mock.patch.object(views, "_scoped_backends"), mock.patch.object(views, "_scoped_agents"), \
             mock.patch.object(views, "_has_perm_on_agent", return_value=True), \
             mock.patch.object(logic, "dispatch_allowed", return_value=True), \
             mock.patch.object(logic, "dispatch_read", return_value=True), \
             mock.patch.object(logic, "audit_restore"), \
             mock.patch.object(logic, "new_restore") as nr:
            nr.side_effect = lambda **kw: SimpleNamespace(refresh_from_db=lambda: None, **kw)
            with mock.patch.object(views, "RestoreJobSerializer") as ser:
                ser.return_value.data = {"ok": True}
                resp = view.post(req)
        return resp, nr

    def test_needs_typed_confirm_and_acknowledge(self):
        r, nr = self.post(acknowledge_systemstate=True)
        self.assertEqual(r.status_code, 400); self.assertIn("confirm", r.data["detail"]); nr.assert_not_called()
        r, nr = self.post(confirm="srv1")
        self.assertEqual(r.status_code, 400); self.assertIn("acknowledge_systemstate", r.data["detail"]); nr.assert_not_called()
        r, nr = self.post(confirm="srv1", acknowledge_systemstate=False)
        self.assertEqual(r.status_code, 400); nr.assert_not_called()

    def test_defaults_to_the_newest_systemstate_snapshot(self):
        r, nr = self.post(confirm="srv1", acknowledge_systemstate=True)
        self.assertEqual(r.status_code, 201, getattr(r, "data", None))
        kw = nr.call_args.kwargs
        self.assertEqual(kw["snapshot_id"], SNAP2)       # not the newer untagged one
        self.assertEqual(kw["kind"], "systemstate")
        self.assertFalse(kw["authoritative_sysvol"])

    def test_authoritative_is_opt_in(self):
        r, nr = self.post(confirm="srv1", acknowledge_systemstate=True, authoritative_sysvol=True, systemstate_snapshot_id=SNAP)
        self.assertEqual(r.status_code, 201)
        self.assertTrue(nr.call_args.kwargs["authoritative_sysvol"])
        self.assertEqual(nr.call_args.kwargs["snapshot_id"], SNAP)

    def test_untagged_snapshot_refused(self):
        r, nr = self.post(confirm="srv1", acknowledge_systemstate=True, systemstate_snapshot_id="c" * 64)
        self.assertEqual(r.status_code, 400); nr.assert_not_called()

    def test_non_windows_target_rejected(self):
        r, nr = self.post(plat="linux", confirm="srv1", acknowledge_systemstate=True)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Windows-only", r.data["detail"]); nr.assert_not_called()


class RunnerTests(SimpleTestCase):
    ps = (RUN / "windows.ps1").read_text()

    def test_document_key_and_additive_flags(self):
        self.assertIn("Get-Setting 'include_systemstate'", self.ps)
        self.assertRegex(self.ps, r"\$DoState = \(\$IncludeState -or \$DoImage\)")
        self.assertNotIn("$DoFiles = ($BackupType -cne 'systemstate')", self.ps)

    def test_restore_runs_wbadmin_systemstaterecovery(self):
        self.assertIn("'systemstaterecovery'", self.ps)
        self.assertIn("'-authsysvol'", self.ps)
        self.assertIn("-machine:", self.ps)
        self.assertIn("systemstate_applied", self.ps)
        self.assertIn("NOT rebooted", self.ps)
        self.assertEqual(self.ps.count("{{"), 0)

    def test_failed_state_step_makes_the_run_warn_not_ok(self):
        m = re.search(r"(    if \(\$DoState\) \{.*?\n    if \(\$script:StepErrors.Count -gt 0\) \{ \$status = 'error'.*?\n)", self.ps, re.S)
        self.assertTrue(m)
        block = m.group(1)
        eng = shutil.which("pwsh") or shutil.which("podman") or shutil.which("docker")
        if not eng:
            raise SkipTest("no PowerShell")
        script = f"""
$script:StepErrors=@(); $script:Warns=@(); $script:HookResults=@{{}}; $script:StateFailed=$false; $script:FilesSnap='{SNAP}'
$script:Stats=@{{snapshot_id='{SNAP}'; systemstate_snapshot_id=''}}
function Log($m){{}}; function Add-Warn($m){{ $script:Warns += $m }}; function Set-HookResult($n,$v){{ $script:HookResults[$n]=$v }}
function Invoke-Wbadmin($k,$d){{ if ($env:FAILSTATE -eq '1') {{ $script:StepErrors += 'wbadmin systemstate failed (exit 5) - see log' }} else {{ $script:Stats.systemstate_snapshot_id='{SNAP2}' }} }}
$DoState=$true; $DoFiles=$true; $DoImage=$false; $srcDrives=@('C:'); $status='ok'; $msg='snapshot aaaa'
{block}
"$status|$msg|" + ($script:HookResults['wbadmin:systemstate'])
"""
        def run(fail):
            if Path(eng).name == "pwsh":
                cmd = [eng, "-NoProfile", "-Command", script]
                env = {"FAILSTATE": fail, "PATH": "/usr/bin:/bin"}
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
            else:
                r = subprocess.run([eng, "run", "--rm", "-e", f"FAILSTATE={fail}", "mcr.microsoft.com/powershell", "pwsh", "-NoProfile", "-Command", script],
                                   capture_output=True, text=True, timeout=300)
            if r.returncode != 0 and not r.stdout.strip():
                raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
            return r.stdout.strip().splitlines()[-1]

        bad = run("1")
        self.assertTrue(bad.startswith("warn|"), bad)
        self.assertIn("system state failed: wbadmin systemstate failed (exit 5)", bad)
        self.assertIn("file snapshot aaaaaaaa was taken", bad)
        self.assertTrue(bad.endswith("|failed"))
        good = run("0")
        self.assertTrue(good.startswith("ok|"), good)
        self.assertIn("system state snapshot bbbbbbbb", good)

    def test_report_marks_failed_state_hook(self):
        run = SimpleNamespace(consistency_achieved="", freeze_ms=None, policy=None, hook_results={"wbadmin:systemstate": "failed"})
        self.assertTrue(report.run_warnings(run)[0].startswith("system state failed"))
