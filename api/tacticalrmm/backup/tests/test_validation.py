"""Restore validation on temporary Proxmox VMs: verdict, guards, secrets, permissions, scheduler.

Run with the rest of the suite:  python manage.py test backup

Nothing here talks to a Proxmox host: the runner (runners/proxmox-validate.sh) is only syntax
checked; these tests cover the server side that decides what counts as proven.
"""

import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.utils import timezone
from django.test import SimpleTestCase
from model_bakery import baker

from backup import logic, validation
from backup.crypto import encrypt
from backup.models import (
    BackupRepoKey,
    IsolationRule,
    BackupRun,
    StorageBackend,
    ValidationHost,
    ValidationRun,
    ValidationSchedule,
    ValidationTemplate,
)
from tacticalrmm.test import TacticalTestCase

PW = "Sup3r-Secret-Repo-Passw0rd"
SECRET = "S3-storage-secret-key-value"
SNAP = "d" * 64
AGENT = "PVEAGENT0001"
SRC = "SRCAGENT0001"
TOKEN = "e" * 64


def checks(status="pass", **override):
    out = []
    for cid in validation.REQUIRED_CHECKS:
        out.append({"id": cid, "status": override.get(cid, status), "expected": "x", "observed": "y"})
    return out


class EvaluateValidationTests(SimpleTestCase):
    def run_with(self, chk, plan=None, verdict=""):
        return ValidationRun(checks=chk, verdict=verdict, evidence={"plan": plan or {}})

    def test_all_required_checks_pass_means_pass(self):
        run = self.run_with(checks())
        self.assertEqual(validation.evaluate_validation(run), "pass")
        self.assertEqual(run.verdict, "pass")

    def test_one_failed_check_fails(self):
        for cid in validation.REQUIRED_CHECKS:
            run = self.run_with(checks(**{cid: "fail"}))
            self.assertEqual(validation.evaluate_validation(run), "fail", cid)

    def test_any_status_but_pass_fails(self):
        for st in ("fail", "skip", "error", "", None, "PASS", "ok"):
            run = self.run_with(checks(sha256_sample=st))
            self.assertEqual(validation.evaluate_validation(run), "fail", st)

    def test_a_missing_check_fails(self):
        for cid in validation.REQUIRED_CHECKS:
            run = self.run_with([c for c in checks() if c["id"] != cid])
            self.assertEqual(validation.evaluate_validation(run), "fail", cid)
        self.assertEqual(validation.evaluate_validation(self.run_with([])), "fail")
        self.assertEqual(validation.evaluate_validation(self.run_with(None)), "fail")

    def test_the_runner_cannot_supply_a_verdict(self):
        run = self.run_with(checks(cleanup="fail"), verdict="pass")
        self.assertEqual(validation.evaluate_validation(run), "fail")
        self.assertEqual(run.verdict, "fail")
        # extra keys on a check change nothing
        chk = checks(restore_ok="fail")
        chk[4]["verdict"] = "pass"
        chk[4]["ok"] = True
        self.assertEqual(validation.evaluate_validation(self.run_with(chk)), "fail")

    def test_db_restore_is_required_only_when_planned(self):
        self.assertEqual(validation.evaluate_validation(self.run_with(checks(), plan={"db_checks": [{"type": "postgres"}]})), "fail")
        with_db = checks() + [{"id": "db_restore", "status": "pass"}]
        self.assertEqual(validation.evaluate_validation(self.run_with(with_db, plan={"db_checks": [{"type": "postgres"}]})), "pass")
        self.assertEqual(validation.evaluate_validation(self.run_with(checks(), plan={"db_checks": []})), "pass")
        bad_db = checks() + [{"id": "db_restore", "status": "fail"}]
        self.assertEqual(validation.evaluate_validation(self.run_with(bad_db, plan={"db_checks": [{"type": "postgres"}]})), "fail")

    def test_the_last_report_of_a_check_counts(self):
        chk = checks(firewall_selftest="fail") + [{"id": "firewall_selftest", "status": "pass"}]
        self.assertEqual(validation.evaluate_validation(self.run_with(chk)), "pass")
        chk = checks() + [{"id": "cleanup", "status": "fail"}]
        self.assertEqual(validation.evaluate_validation(self.run_with(chk)), "fail")

    def test_garbage_entries_are_ignored(self):
        chk = checks()
        chk.insert(0, "nope")
        chk.insert(0, {"status": "pass"})
        self.assertEqual(validation.evaluate_validation(self.run_with(chk)), "pass")


class GuardTests(SimpleTestCase):
    host = ValidationHost(vmid_min=9900, vmid_max=9919)

    def test_vmid_range(self):
        for ok in (9900, 9901, 9919):
            self.assertTrue(validation.vmid_ok(self.host, ok), ok)
        for bad in (9899, 9920, 100, 0, -1, "9900", None, True, 9900.0):
            self.assertFalse(validation.vmid_ok(self.host, bad), bad)


class RunnerFileTests(SimpleTestCase):
    def test_runner_is_static_and_registered(self):
        path = Path(logic.RUNNER_DIR) / "proxmox-validate.sh"
        self.assertEqual(logic.RUNNERS["proxmox"][2], "proxmox-validate.sh")
        text = path.read_text()
        self.assertNotIn("{{", text)
        self.assertNotIn("set -x", text)
        # the runner is the only thing allowed to hold the repository password, and never echoes it
        self.assertNotRegex(text, r"(echo|printf|log)[^\n]*RESTIC_PASSWORD")
        self.assertIn("flock", text)
        self.assertIn("--destroy-unreferenced-disks 1", text)


class ValidationBase(TacticalTestCase):
    def setUp(self):
        self.authenticate()
        self.company = baker.make("clients.Client")
        self.other_company = baker.make("clients.Client")
        self.site = baker.make("clients.Site", client=self.company)
        self.agent = baker.make_recipe("agents.agent", site=self.site, agent_id=SRC, plat="linux", hostname="web1")
        self.host = ValidationHost.objects.create(
            name="pve1", agent_id=AGENT, node="pve1", storage="local-zfs", bridge="vmbr9",
            cidr="10.99.0.0/24", gateway="10.99.0.1",
        )
        self.tpl = ValidationTemplate.objects.create(
            host=self.host, name="debian12", os="linux", template_vmid=9000, features=["pg", "guest_agent"],
        )
        self.backend = StorageBackend.objects.create(name="b", provider="s3", client=self.company, username="AK")
        self.backend.secret = SECRET
        self.backend.save()
        BackupRepoKey.objects.create(
            backend=self.backend, agent_id=SRC, host="web1", repo_path="c/web1", password_enc=encrypt(PW)
        )
        self.rule, _ = IsolationRule.objects.get_or_create(
            name="Default (DNS + RMM)", defaults={"allow_ips": ["8.8.8.8"], "allow_hosts": ["api.blueuc.com"]},
        )
        self.sched = ValidationSchedule.objects.create(
            name="monthly", client=self.company, backend=self.backend, source_agent_id=SRC, source_host="web1",
            template=self.tpl, paths=["/etc", "/srv/data"], max_restore_gb=50,
            isolation_mode="rule", isolation_rule=self.rule,
        )
        self.good = BackupRun.objects.create(
            host="web1", agent_id=SRC, backend=self.backend, status="ok", snapshot_id=SNAP, finished_at=timezone.now()
        )

    def new_run(self, **kw):
        run = validation.new_run(self.sched)
        for k, v in kw.items():
            setattr(run, k, v)
        if kw:
            run.save()
        return run


class QuotaTests(ValidationBase):
    def active(self, gb, status="running"):
        return ValidationRun.objects.create(
            pve_agent_id=AGENT, status=status, mode="validate", evidence={"plan": {"max_restore_gb": gb}}
        )

    def test_quota_refusal(self):
        ok, why = validation.quota_ok(self.host, 100)
        self.assertTrue(ok, why)
        self.active(150)
        ok, why = validation.quota_ok(self.host, 100)
        self.assertFalse(ok)
        self.assertIn("quota", why)
        self.assertTrue(validation.quota_ok(self.host, 50)[0])
        self.assertFalse(validation.quota_ok(self.host, 201)[0])
        self.assertFalse(validation.quota_ok(self.host, 0)[0])

    def test_pending_runs_reserve_nothing_and_the_run_itself_is_excluded(self):
        self.active(190, status="pending")
        self.assertTrue(validation.quota_ok(self.host, 190)[0])
        mine = self.active(190)
        self.assertTrue(validation.quota_ok(self.host, 190, exclude_run_id=mine.id)[0])

    def test_dispatch_refuses_over_quota(self):
        self.active(190)
        # a second host slot so only the quota stops it
        self.host.max_concurrent = 4
        self.host.save()
        run = self.new_run()
        agent = mock.Mock(status="online")
        with mock.patch("backup.logic.runner_script"):
            self.assertFalse(validation.dispatch_validation(run, agent))
        run.refresh_from_db()
        self.assertEqual(run.status, "error")
        self.assertIn("quota", run.message)
        agent.run_script.assert_not_called()


class NewRunTests(ValidationBase):
    def test_latest_ok_resolves_to_the_newest_good_backup_snapshot(self):
        BackupRun.objects.create(host="web1", agent_id=SRC, backend=self.backend, status="error", snapshot_id="f" * 64,
                                 finished_at=timezone.now() + timedelta(hours=1))
        run = self.new_run()
        self.assertEqual(run.snapshot_id, SNAP)
        self.assertEqual(run.status, "pending")
        self.assertEqual(run.pve_agent_id, AGENT)
        self.assertEqual(run.evidence["plan"]["max_restore_gb"], 50)

    def test_no_good_backup_ends_the_run_without_a_verdict(self):
        BackupRun.objects.all().delete()
        run = self.new_run()
        self.assertEqual(run.status, "error")
        self.assertEqual(run.verdict, "")

    def test_the_plan_is_a_copy(self):
        run = self.new_run()
        self.sched.paths = ["/other"]
        self.sched.save()
        run.refresh_from_db()
        self.assertEqual(run.evidence["plan"]["paths"], ["/etc", "/srv/data"])


class SecretsTests(ValidationBase):
    def dispatched(self):
        run = self.new_run(status="dispatched", token=TOKEN, token_expires=timezone.now() + timedelta(hours=1))
        return run

    def test_job_doc_goes_only_to_the_token_holder_and_is_not_in_any_web_response(self):
        run = self.dispatched()
        # the runner needs it: restic runs on the Proxmox host
        r = self.client.get("/backup/agent/validate/job/", HTTP_X_BACKUP_TOKEN=TOKEN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["repo_password"], PW)
        self.assertEqual(r.data["mode"], "validate")
        self.assertEqual(r.data["vmid_min"], 9900)
        self.assertEqual(self.client.get("/backup/agent/validate/job/").status_code, 403)
        self.assertEqual(self.client.get("/backup/agent/validate/job/", HTTP_X_BACKUP_TOKEN="0" * 64).status_code, 403)
        # the authenticated web API never carries it
        self.client.force_authenticate(user=self.john)
        for url in (
            "/backup/validation/runs/",
            f"/backup/validation/runs/{run.id}/",
            f"/backup/validation/runs/{run.id}/log/",
            "/backup/validation/schedules/",
            "/backup/validation/hosts/",
            "/backup/validation/templates/",
        ):
            body = self.client.get(url).content.decode()
            self.assertNotIn(PW, body, url)
            self.assertNotIn(SECRET, body, url)
            self.assertNotIn(TOKEN, body, url)

    def test_secrets_reported_back_are_scrubbed_before_they_are_stored(self):
        run = self.dispatched()
        leak = f"oops {PW} and {SECRET}"
        r = self.client.post(
            "/backup/agent/validate/report/",
            {"phase": "check", "check": {"id": "restore_ok", "status": "fail", "expected": "x", "observed": leak, "evidence": leak}},
            format="json", HTTP_X_BACKUP_TOKEN=TOKEN,
        )
        self.assertEqual(r.status_code, 200)
        r = self.client.post(
            "/backup/agent/validate/report/",
            {"phase": "done", "status": "error", "message": leak, "log": leak, "evidence": {"a": leak}},
            format="json", HTTP_X_BACKUP_TOKEN=TOKEN,
        )
        self.assertEqual(r.status_code, 200)
        run.refresh_from_db()
        dumped = json.dumps([run.checks, run.evidence, run.log, run.message])
        self.assertNotIn(PW, dumped)
        self.assertNotIn(SECRET, dumped)
        self.assertIn("***", run.log)
        self.assertIsNone(run.token)

    def test_the_job_doc_for_a_sweep_has_no_repository_at_all(self):
        run = validation.new_sweep(self.host)
        doc = validation.job_doc(run)
        self.assertNotIn("repo_password", doc)
        self.assertNotIn("dest", doc)
        self.assertEqual(doc["mode"], "sweep")


class ReportEndpointTests(ValidationBase):
    def setUp(self):
        super().setUp()
        self.run = self.new_run(status="dispatched", token=TOKEN, token_expires=timezone.now() + timedelta(hours=1))

    def post(self, body):
        return self.client.post("/backup/agent/validate/report/", body, format="json", HTTP_X_BACKUP_TOKEN=TOKEN)

    def test_full_good_run_passes_and_the_server_sets_the_verdict(self):
        self.assertEqual(self.post({"phase": "start"}).status_code, 200)
        self.assertEqual(self.post({"phase": "vm", "vmid": 9900, "vm_name": "rmmv-1-web1"}).status_code, 200)
        for cid in validation.REQUIRED_CHECKS:
            r = self.post({"phase": "check", "check": {"id": cid, "status": "pass", "expected": "e", "observed": "o"}})
            self.assertEqual(r.status_code, 200, cid)
        r = self.post({"phase": "done", "status": "ok", "message": "m", "verdict": "fail"})  # a runner verdict is ignored
        self.assertEqual(r.status_code, 200)
        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.verdict, self.run.vmid), ("ok", "pass", 9900))
        self.assertIsNotNone(self.run.cleaned_at)

    def test_a_missing_check_fails_the_run(self):
        self.post({"phase": "start"})
        for cid in validation.REQUIRED_CHECKS:
            if cid != "sha256_sample":
                self.post({"phase": "check", "check": {"id": cid, "status": "pass"}})
        self.post({"phase": "done", "status": "ok", "message": "runner says fine"})
        self.run.refresh_from_db()
        self.assertEqual((self.run.status, self.run.verdict), ("error", "fail"))
        self.assertIn("sha256_sample", self.run.message)

    def test_vmid_outside_the_range_or_taken_is_refused(self):
        self.assertEqual(self.post({"phase": "vm", "vmid": 9920, "vm_name": "x"}).status_code, 409)
        self.assertEqual(self.post({"phase": "vm", "vmid": "9900", "vm_name": "x"}).status_code, 409)
        other = ValidationRun.objects.create(pve_agent_id=AGENT, vmid=9901, status="running")
        self.assertEqual(self.post({"phase": "vm", "vmid": 9901, "vm_name": "x"}).status_code, 409)
        other.status = "ok"
        other.save()
        self.assertEqual(self.post({"phase": "vm", "vmid": 9901, "vm_name": "x"}).status_code, 200)

    def test_unknown_checks_and_phases_are_refused(self):
        self.assertEqual(self.post({"phase": "check", "check": {"id": "made_up", "status": "pass"}}).status_code, 400)
        self.assertEqual(self.post({"phase": "check", "check": "x"}).status_code, 400)
        self.assertEqual(self.post({"phase": "bogus"}).status_code, 400)

    def test_cancel_only_ends_as_cancelled_when_an_operator_asked(self):
        self.post({"phase": "done", "status": "cancelled"})
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "error")


class PermissionTests(ValidationBase):
    def user(self, *perms, clients=()):
        user = self.create_user_with_roles(list(perms))
        for c in clients:
            user.role.can_view_clients.add(c)
        self.client.force_authenticate(user=user)
        return user

    HOST = {
        "name": "pve2", "agent_id": "PVEAGENT0002", "node": "pve2", "storage": "local-zfs", "bridge": "vmbr9",
        "cidr": "10.98.0.0/24", "gateway": "10.98.0.1",
    }

    def test_nobody_without_the_read_permission_gets_in(self):
        self.user()
        for url in ("/backup/validation/hosts/", "/backup/validation/runs/", "/backup/validation/schedules/"):
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_host_and_template_changes_are_superuser_only(self):
        self.user("can_list_sites", "can_manage_sites", clients=[self.company])
        self.assertEqual(self.client.get("/backup/validation/hosts/").status_code, 200)
        self.assertEqual(self.client.post("/backup/validation/hosts/", self.HOST, format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/backup/validation/hosts/{self.host.id}/", {"enabled": False}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"/backup/validation/hosts/{self.host.id}/").status_code, 403)
        self.assertEqual(
            self.client.post("/backup/validation/templates/", {"host": self.host.id, "name": "t", "template_vmid": 9001}, format="json").status_code, 403
        )
        self.host.refresh_from_db()
        self.assertTrue(self.host.enabled)
        self.client.force_authenticate(user=self.john)
        r = self.client.post("/backup/validation/hosts/", self.HOST, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["rmm_hosts"], ["api.blueuc.com"])
        self.assertEqual(r.data["dns_allow"], ["8.8.8.8"])

    def test_host_values_that_reach_shell_commands_are_validated(self):
        bad = [
            {"node": "pve; rm -rf /"}, {"storage": "a b"}, {"scratch_dir": "/var/../etc"}, {"scratch_dir": "rel"},
            {"restore_vmid_min": 9910, "restore_vmid_max": 9930}, {"rmm_hosts": ["a;b"]}, {"rmm_hosts": []}, {"dns_allow": ["dns.example"]},
            {"vmid_min": 50}, {"vmid_max": 9500}, {"max_concurrent": 0},
        ]
        for patch in bad:
            r = self.client.post("/backup/validation/hosts/", {**self.HOST, **patch}, format="json")
            self.assertEqual(r.status_code, 400, patch)

    def test_read_users_cannot_create_or_run_schedules(self):
        self.user("can_list_sites", clients=[self.company])
        self.assertEqual(self.client.get("/backup/validation/schedules/").status_code, 200)
        self.assertEqual(self.client.post("/backup/validation/schedules/", {"name": "x"}, format="json").status_code, 403)
        self.assertEqual(self.client.post(f"/backup/validation/schedules/{self.sched.id}/run/").status_code, 403)
        run = self.new_run()
        self.assertEqual(self.client.post(f"/backup/validation/runs/{run.id}/cancel/").status_code, 403)

    def test_runs_are_scoped_to_the_users_clients_and_sweeps_are_superuser_only(self):
        mine = self.new_run()
        sweep = validation.new_sweep(self.host)
        foreign = ValidationRun.objects.create(client=self.other_company, pve_agent_id=AGENT, status="ok")
        self.user("can_list_sites", clients=[self.company])
        ids = {r["id"] for r in self.client.get("/backup/validation/runs/").data}
        self.assertEqual(ids, {mine.id})
        self.assertEqual(self.client.get(f"/backup/validation/runs/{foreign.id}/").status_code, 404)
        self.assertEqual(self.client.get(f"/backup/validation/runs/{sweep.id}/").status_code, 404)
        self.client.force_authenticate(user=self.john)
        ids = {r["id"] for r in self.client.get("/backup/validation/runs/").data}
        self.assertEqual(ids, {mine.id, sweep.id, foreign.id})

    def test_run_now_audits_and_a_manager_of_another_client_cannot(self):
        from logs.models import AuditLog

        self.user("can_list_sites", "can_manage_sites", clients=[self.company])
        with mock.patch("backup.validation.dispatch_validation") as d:
            before = AuditLog.objects.count()
            r = self.client.post(f"/backup/validation/schedules/{self.sched.id}/run/")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(AuditLog.objects.count(), before + 1)
            self.assertEqual(AuditLog.objects.latest("id").debug_info["feature"], "backup_validation")
            d.assert_called_once()
            # one at a time per schedule
            self.assertEqual(self.client.post(f"/backup/validation/schedules/{self.sched.id}/run/").status_code, 409)
        foreign = ValidationSchedule.objects.create(
            name="f", client=self.other_company, backend=self.backend, source_agent_id=SRC, template=self.tpl, paths=["/etc"]
        )
        self.assertEqual(self.client.post(f"/backup/validation/schedules/{foreign.id}/run/").status_code, 404)
        glob = ValidationSchedule.objects.create(
            name="g", client=None, backend=self.backend, source_agent_id=SRC, template=self.tpl, paths=["/etc"]
        )
        self.assertEqual(self.client.post(f"/backup/validation/schedules/{glob.id}/run/").status_code, 403)

    def test_creating_a_schedule_writes_an_audit_row(self):
        from logs.models import AuditLog

        self.client.force_authenticate(user=self.john)
        before = AuditLog.objects.count()
        r = self.client.post(
            "/backup/validation/schedules/",
            {
                "name": "new", "client": self.company.id, "backend": self.backend.id, "source_agent_id": SRC,
                "template": self.tpl.id, "paths": ["/etc"], "max_restore_gb": 20,
                "db_checks": [{"type": "postgres", "dump_path": "/etc/x.sql", "query": "select count(*) from t", "min": 1}],
            },
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["source_host"], "web1")
        self.assertEqual(AuditLog.objects.count(), before + 1)

    def test_schedule_input_is_validated(self):
        self.client.force_authenticate(user=self.john)
        base = {"name": "n", "client": self.company.id, "backend": self.backend.id, "source_agent_id": SRC,
                "template": self.tpl.id, "paths": ["/etc"]}
        for patch in (
            {"paths": ["etc"]}, {"paths": ["/etc/../root"]}, {"paths": []}, {"snapshot": "latest"}, {"frequency": 0},
            {"max_restore_gb": 500}, {"run_time": "25:00"}, {"timezone": "Mars/Base"},
            {"db_checks": [{"type": "oracle", "dump_path": "/x", "query": "q"}]},
            {"db_checks": [{"type": "mariadb", "dump_path": "/x", "query": "q"}]},   # template has no mariadb
            {"source_agent_id": "NOSUCHAGENT"}, {"backend": 999999},
        ):
            r = self.client.post("/backup/validation/schedules/", {**base, **patch}, format="json")
            self.assertIn(r.status_code, (400, 404), patch)


class SchedulerTests(ValidationBase):
    def command(self):
        from backup.management.commands.backup_scheduler import Command

        cmd = Command()
        cmd.dry = False
        cmd.stdout = StringIO()
        cmd.stderr = StringIO()
        return cmd

    def at(self, hour, minute=5):
        from zoneinfo import ZoneInfo

        # run_time is read in the schedule's own time zone

        now = timezone.now().astimezone(ZoneInfo(self.sched.timezone))
        return now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def test_due_schedule_creates_one_run_and_waits_for_its_frequency(self):
        now = self.at(3)
        cmd = self.command()
        cmd.expand_validations(now)
        self.assertEqual(ValidationRun.objects.filter(schedule=self.sched).count(), 1)
        cmd.expand_validations(now + timedelta(minutes=1))
        self.assertEqual(ValidationRun.objects.filter(schedule=self.sched).count(), 1)
        # 29 days later: not yet; 30 days later: due
        cmd.expand_validations(now + timedelta(days=29))
        self.assertEqual(ValidationRun.objects.filter(schedule=self.sched).count(), 1)
        ValidationRun.objects.filter(schedule=self.sched).update(status="ok")
        cmd.expand_validations(now + timedelta(days=30))
        self.assertEqual(ValidationRun.objects.filter(schedule=self.sched).count(), 2)

    def test_not_due_before_run_time_or_long_after_it(self):
        cmd = self.command()
        cmd.expand_validations(self.at(2, 0))
        cmd.expand_validations(self.at(10, 0))
        self.assertEqual(ValidationRun.objects.filter(schedule=self.sched).count(), 0)

    def test_disabled_schedule_or_host_is_not_dispatched(self):
        self.sched.enabled = False
        self.sched.save()
        self.command().expand_validations(self.at(3))
        self.assertEqual(ValidationRun.objects.count(), 0)

    def test_max_concurrent_is_respected(self):
        busy = ValidationRun.objects.create(pve_agent_id=AGENT, status="running", started_at=timezone.now(),
                                            evidence={"plan": {"max_restore_gb": 10}})
        run = self.new_run()
        agent = mock.Mock(status="online")
        with mock.patch("backup.logic.runner_script"):
            self.assertFalse(validation.dispatch_validation(run, agent))
            run.refresh_from_db()
            self.assertEqual(run.status, "pending")          # waits, not an error
            agent.run_script.assert_not_called()
            busy.status = "ok"
            busy.save()
            self.assertTrue(validation.dispatch_validation(run, agent))
        run.refresh_from_db()
        self.assertEqual(run.status, "dispatched")
        self.assertEqual(len(run.token), 64)
        env = agent.run_script.call_args.kwargs["env_vars"]
        self.assertIn("RMM_BACKUP_MODE=validate", env)
        self.assertTrue(any(e == f"RMM_BACKUP_TOKEN={run.token}" for e in env))
        self.assertFalse(any(PW in e or SECRET in e for e in env))

    def test_offline_agent_keeps_the_run_pending(self):
        run = self.new_run()
        with mock.patch("backup.logic.runner_script"):
            self.assertFalse(validation.dispatch_validation(run, mock.Mock(status="offline")))
        run.refresh_from_db()
        self.assertEqual(run.status, "pending")

    def test_allowlist_blocks_dispatch(self):
        run = self.new_run()
        with mock.patch.dict("os.environ", {"RMM_BACKUP_AGENT_ALLOWLIST": "SOMEOTHER"}):
            with mock.patch("backup.logic.runner_script"):
                self.assertFalse(validation.dispatch_validation(run, mock.Mock(status="online")))
        run.refresh_from_db()
        self.assertEqual(run.status, "error")
        self.assertIn("allowlist", run.message)

    def test_one_dispatch_at_a_time_when_two_are_pending(self):
        a, b = self.new_run(), validation.new_run(self.sched)
        agent = mock.Mock(status="online")
        with mock.patch("backup.logic.runner_script"), mock.patch("agents.models.Agent.objects") as objs:
            objs.filter.return_value.first.return_value = agent
            self.command().dispatch_validations(timezone.now())
        statuses = sorted(ValidationRun.objects.filter(pk__in=[a.pk, b.pk]).values_list("status", flat=True))
        self.assertEqual(statuses, ["dispatched", "pending"])

    def test_stale_runs_expire(self):
        now = timezone.now()
        old_pending = ValidationRun.objects.create(pve_agent_id=AGENT, status="pending")
        ValidationRun.objects.filter(pk=old_pending.pk).update(created_time=now - timedelta(hours=25))
        fresh_pending = ValidationRun.objects.create(pve_agent_id=AGENT, status="pending")
        slow = ValidationRun.objects.create(pve_agent_id=AGENT, status="running", started_at=now - timedelta(minutes=121),
                                            evidence={"plan": {}})
        fine = ValidationRun.objects.create(pve_agent_id=AGENT, status="running", started_at=now - timedelta(minutes=60))
        lost = ValidationRun.objects.create(pve_agent_id=AGENT, status="dispatched", dispatched_at=now - timedelta(minutes=45))
        self.command().expire_validations(now)
        for run in (old_pending, slow, lost, fresh_pending, fine):
            run.refresh_from_db()
        self.assertEqual(old_pending.status, "error")
        self.assertEqual(slow.status, "error")
        self.assertEqual(slow.verdict, "fail")           # it started and proved nothing
        self.assertEqual(lost.status, "error")
        self.assertEqual(lost.verdict, "")               # it never started: no verdict
        self.assertEqual(fresh_pending.status, "pending")
        self.assertEqual(fine.status, "running")

    def test_daily_sweep_is_queued_once_per_day_per_host(self):
        cmd = self.command()
        now = timezone.now()
        cmd.queue_sweeps(now)
        cmd.queue_sweeps(now + timedelta(hours=1))
        self.assertEqual(ValidationRun.objects.filter(mode="sweep").count(), 1)
        cmd.queue_sweeps(now + timedelta(hours=24))
        self.assertEqual(ValidationRun.objects.filter(mode="sweep").count(), 2)
        self.host.enabled = False
        self.host.save()
        cmd.queue_sweeps(now + timedelta(days=5))
        self.assertEqual(ValidationRun.objects.filter(mode="sweep").count(), 2)


class ReportTests(ValidationBase):
    def test_pass_rate_and_last_pass_come_from_the_checks_not_the_stored_verdict(self):
        from backup import report

        t = timezone.now()
        mk = lambda chk, days, verdict: ValidationRun.objects.create(  # noqa: E731
            client=self.company, source_agent_id=SRC, pve_agent_id=AGENT, status="ok", checks=chk, verdict=verdict,
            started_at=t - timedelta(days=days), finished_at=t - timedelta(days=days),
            evidence={"plan": {"source_host": "web1"}},
        )
        mk(checks(), 40, "pass")
        mk(checks(restore_ok="fail"), 20, "pass")        # stored verdict lies: counted as a failure
        mk(checks(), 1, "fail")                          # stored verdict lies the other way: counted as a pass
        ValidationRun.objects.create(mode="sweep", pve_agent_id=AGENT, status="ok", started_at=t, finished_at=t)
        rows = report.validation_rows([SRC])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["runs"], row["passes"], row["pass_rate"]), (3, 2, 66.7))
        self.assertEqual(row["last_verdict"], "pass")
        self.assertAlmostEqual((t - row["last_pass"]).total_seconds(), 86400, delta=5)


FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAfakefakefake\n-----END OPENSSH PRIVATE KEY-----"
PIN = "SHA256:" + "A" * 43


class DirectTransportTests(ValidationBase):
    """Direct (SSH) transport: serializer rules, write-only key, fail-closed pin, nothing secret in the log."""

    DIRECT = {
        "name": "pve-direct", "node": "pve3", "storage": "local-zfs", "bridge": "vmbr9",
        "cidr": "10.97.0.0/24", "gateway": "10.97.0.1", "mode": "direct", "ssh_host": "pve3.example.com",
    }

    def post(self, **kw):
        self.client.force_authenticate(user=self.john)
        return self.client.post("/backup/validation/hosts/", {**self.DIRECT, **kw}, format="json")

    def test_agent_mode_needs_an_agent_id(self):
        r = self.post(mode="agent")
        self.assertEqual(r.status_code, 400)
        self.assertIn("agent_id", r.data)

    def test_direct_mode_needs_host_and_key(self):
        r = self.post(ssh_host="", ssh_key_enc=FAKE_KEY)
        self.assertEqual(r.status_code, 400)
        self.assertIn("ssh_host", r.data)
        r = self.post()
        self.assertEqual(r.status_code, 400)
        self.assertIn("ssh_key_enc", r.data)
        self.assertEqual(self.post(ssh_key_enc="not a key").status_code, 400)

    def test_direct_host_needs_no_agent_and_the_key_is_write_only_and_encrypted(self):
        r = self.post(ssh_key_enc=FAKE_KEY, ssh_fingerprint=PIN)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.data["has_ssh_key"])
        self.assertNotIn("ssh_key_enc", r.data)
        self.assertNotIn("AAAAfake", r.content.decode())
        host = ValidationHost.objects.get(pk=r.data["id"])
        self.assertEqual(host.mode, "direct")
        self.assertTrue(host.agent_id.startswith("direct"))
        self.assertNotIn("PRIVATE KEY", host.ssh_key_enc)
        from backup.crypto import decrypt
        self.assertIn("AAAAfakefakefake", decrypt(host.ssh_key_enc))
        for url in ("/backup/validation/hosts/", f"/backup/validation/hosts/{host.id}/"):
            self.assertNotIn("AAAAfake", self.client.get(url).content.decode())
        # PATCH without a key keeps the one on file
        r = self.client.patch(f"/backup/validation/hosts/{host.id}/", {"ssh_port": 2222}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        host.refresh_from_db()
        self.assertTrue(host.ssh_key_enc)
        self.assertEqual(host.ssh_port, 2222)

    def make_direct(self, pin=PIN):
        from backup.crypto import encrypt as enc
        return ValidationHost.objects.create(
            name="pve-d", agent_id="direct" + "1" * 16, node="pve3", storage="local-zfs", bridge="vmbr9",
            cidr="10.97.0.0/24", gateway="10.97.0.1", mode="direct", ssh_host="pve3.example.com",
            ssh_key_enc=enc(FAKE_KEY + "\n"), ssh_fingerprint=pin,
        )

    def test_blank_fingerprint_refuses_to_connect(self):
        host = self.make_direct(pin="")
        with self.assertRaises(validation.DirectError) as cm:
            validation.build_known_hosts(host)
        self.assertIn("fingerprint", str(cm.exception))
        with mock.patch("backup.validation.subprocess.Popen") as popen, mock.patch("backup.validation.subprocess.run") as run_:
            res = validation.check_direct(host)
            self.assertFalse(res["ok"])
            self.assertIn("refusing", res["error"])
            popen.assert_not_called()
            run_.assert_not_called()

    def test_public_key_pin_makes_a_known_hosts_line_and_a_mismatch_fails_closed(self):
        host = self.make_direct(pin="ssh-ed25519 " + "QUJD" * 8)
        text, _ = validation.build_known_hosts(host)
        self.assertEqual(text.split()[:2], ["pve3.example.com", "ssh-ed25519"])
        host = self.make_direct(pin=PIN)
        host.name = "pve-e"
        with mock.patch("backup.validation._scan_host_keys", return_value=[("ssh-ed25519", "QUJD" * 8)]):
            with self.assertRaises(validation.DirectError) as cm:
                validation.build_known_hosts(host)
            self.assertIn("mismatch", str(cm.exception))

    def test_ssh_command_is_strict_and_carries_no_secret(self):
        host = self.make_direct()
        argv = validation._ssh_argv(host, "/k", "/kh", "bash -s")
        joined = " ".join(argv)
        for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "UserKnownHostsFile=/kh", "ConnectTimeout=15", "-i /k"):
            self.assertIn(opt, joined)
        self.assertEqual(argv[-1], "bash -s")
        run = self.new_run()
        from backup.views import _env_doc
        payload = validation._preamble(_env_doc(validation.job_doc(run)), "validate", "echo hi").decode()
        self.assertNotIn("{{", payload)
        self.assertNotIn(PW, payload)   # only base64 on stdin
        self.assertNotIn(PW, joined)

    def test_run_direct_log_has_no_repo_password_after_scrubbing_and_checks_come_from_events(self):
        host = self.make_direct()
        self.tpl.host = host
        self.tpl.save()
        run = self.new_run(pve_agent_id=host.agent_id, status="dispatched")
        out = "\n".join([
            f"2024 starting restic with RESTIC_PASSWORD={PW}",
            f"leaked {PW} and {SECRET}",
            "harmless line",
            validation.EVT_PREFIX + json.dumps({"phase": "start", "message": "running"}),
            validation.EVT_PREFIX + json.dumps({"phase": "check", "check": {
                "id": "restore_ok", "status": "pass", "expected": "e", "observed": f"o {PW}"}}),
            validation.EVT_PREFIX + json.dumps({"phase": "done", "status": "ok", "message": "m", "log": PW}),
        ]) + "\n"

        class FakeProc:
            pid = 999999
            stdin = mock.Mock()
            stdout = __import__("io").BytesIO(out.encode())

            def wait(self):
                return 0

        with mock.patch("backup.validation.shutil.which", return_value="/usr/bin/ssh"), \
                mock.patch("backup.validation.subprocess.Popen", return_value=FakeProc()) as popen:
            validation.run_direct(run, host)
        argv = popen.call_args[0][0]
        self.assertNotIn(PW, " ".join(argv))
        run.refresh_from_db()
        self.assertNotIn(PW, run.log)
        self.assertNotIn(SECRET, run.log)
        self.assertIn("harmless line", run.log)
        self.assertNotIn(PW, json.dumps(run.checks))
        self.assertEqual([c["id"] for c in run.checks], ["restore_ok"])
        self.assertEqual(run.verdict, "fail")        # the other required checks are missing: server decides
        self.assertEqual(run.status, "error")
        self.assertIsNone(run.local_pid)
        host.refresh_from_db()
        self.assertIsNotNone(host.last_direct_ok)

    def test_web_process_never_starts_a_direct_run(self):
        host = self.make_direct()
        self.tpl.host = host
        self.tpl.save()
        run = self.new_run(pve_agent_id=host.agent_id)
        self.assertFalse(validation.dispatch_validation(run))
        run.refresh_from_db()
        self.assertEqual(run.status, "pending")

    def test_test_endpoint_is_superuser_only_and_direct_only(self):
        host = self.make_direct()
        self.client.force_authenticate(user=self.john)
        with mock.patch("backup.validation.check_direct", return_value={"ok": True, "output": "pve-manager/8", "error": "", "offered": []}):
            r = self.client.post(f"/backup/validation/hosts/{host.id}/test/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["ok"])
        self.assertEqual(self.client.post(f"/backup/validation/hosts/{self.host.id}/test/").status_code, 400)
