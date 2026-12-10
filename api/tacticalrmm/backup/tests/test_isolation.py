"""Isolation rules: snapshotting, the job document, the verdict, permissions.

Nothing here talks to a Proxmox host. The runner's isolation code (ensure_isolation, the nftables table, the
dead-man timer) is only syntax- and shape-checked here; it has not been exercised on a real Proxmox host.
"""

from datetime import timedelta
from pathlib import Path

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from backup import logic, validation
from backup.models import (
    IsolationRule,
    StorageBackend,
    ValidationHost,
    ValidationRun,
    ValidationSchedule,
    ValidationTemplate,
)

try:   # the API tests need the full app (rest_framework, roles); the rest run against a bare Django project
    from model_bakery import baker
    from tacticalrmm.test import TacticalTestCase
except ImportError:   # pragma: no cover
    TacticalTestCase = None

AGENT = "PVEAGENT0001"
RUNNER = (Path(logic.RUNNER_DIR) / "proxmox-validate.sh").read_text()


def all_checks(status="pass", **override):
    return [
        {"id": cid, "status": override.get(cid, status), "expected": "x", "observed": "y"}
        for cid in validation.REQUIRED_CHECKS
    ]


class VerdictTests(SimpleTestCase):
    def verdict(self, checks):
        run = ValidationRun(checks=checks, evidence={"plan": {}})
        return validation.evaluate_validation(run)

    def test_both_isolation_checks_are_required(self):
        self.assertIn("isolation_applied", validation.REQUIRED_CHECKS)
        self.assertIn("isolation_selftest", validation.REQUIRED_CHECKS)
        self.assertEqual(self.verdict(all_checks()), "pass")

    def test_either_isolation_check_failing_or_missing_fails_the_run(self):
        for cid in ("isolation_applied", "isolation_selftest"):
            for st in ("fail", "skip", "error"):
                self.assertEqual(self.verdict(all_checks(**{cid: st})), "fail", (cid, st))
            self.assertEqual(self.verdict([c for c in all_checks() if c["id"] != cid]), "fail", cid)

    def test_everything_else_passing_does_not_save_a_run_without_isolation_evidence(self):
        only_old = [c for c in all_checks() if not c["id"].startswith("isolation_")]
        self.assertEqual(self.verdict(only_old), "fail")


class RunnerShapeTests(SimpleTestCase):
    def test_runner_never_does_the_forbidden_things(self):
        code = "\n".join(l for l in RUNNER.splitlines() if not l.lstrip().startswith("#"))   # comments may name them
        self.assertNotIn("ifreload", code)
        self.assertNotIn("/etc/network/interfaces", code)
        self.assertNotIn("flush ruleset", code)
        self.assertNotRegex(code, r"nft\s+flush")

    def test_runner_owns_exactly_one_table_and_replaces_it_atomically(self):
        self.assertIn("table inet %s", RUNNER)
        self.assertIn("delete table inet %s", RUNNER)
        self.assertIn("nft -f", RUNNER)
        self.assertEqual(RUNNER.count("ISO_TABLE=rmm_iso"), 1)

    def test_deadman_is_armed_before_the_first_change_and_cancelled_after_the_post_check(self):
        arm = RUNNER.index("iso_arm_deadman \"$br_exists\"")
        self.assertIn("--on-active=180", RUNNER)
        for change in ("ip link add \"$ISO_BR\" type bridge", "nft -f \"$W/rmm_iso.nft\"", "echo 1 > /proc/sys/net/ipv4/ip_forward"):
            self.assertGreater(RUNNER.index(change), arm, change)
        commit = RUNNER.index("ISO_COMMITTED=1")
        self.assertGreater(commit, RUNNER.index("post-check: the default route changed"))
        self.assertGreater(commit, RUNNER.index("post-check: the RMM API is no longer reachable"))

    def test_isolation_runs_before_the_vm_exists(self):
        self.assertLess(RUNNER.index("\nensure_isolation\n"), RUNNER.index('qm clone "$J_TEMPLATE_VMID"'))

    def test_no_network_mode_creates_no_nic(self):
        a = RUNNER.index('if [ "$ISO_MODE" = no-network ]; then\n  # no NIC at all')
        b = RUNNER.index("else\n  qm set \"$VMID\" --net0", a)
        no_nic, with_nic = RUNNER[a:b], RUNNER[b:b + 600]
        self.assertNotIn("--net0", no_nic)
        self.assertIn('--delete "$n"', no_nic)
        self.assertIn("--net0", with_nic)
        self.assertIn("bridge=$NET_BRIDGE,firewall=1", with_nic)

    def test_the_manual_setup_sentence_is_gone(self):
        base = Path(__file__).resolve().parent.parent
        for f in base.rglob("*"):
            if f.is_file() and f.suffix in (".py", ".sh", ".md", ".txt") and "tests" not in f.parts:
                self.assertNotIn("must be set up on the host", f.read_text(errors="ignore"), str(f))


class IsolationDocTests(TestCase):
    """The document the runner gets, and the snapshot a run keeps."""

    def setUp(self):
        from clients.models import Client

        self.company = Client.objects.create()
        self.host = ValidationHost.objects.create(
            name="pve1", agent_id=AGENT, node="pve1", storage="local-zfs", bridge="vmbr9", cidr="10.99.0.0/24",
            gateway="10.99.0.1", rmm_hosts=["api.blueuc.com", "192.0.2.7"], dns_allow=["8.8.8.8"],
        )
        self.tpl = ValidationTemplate.objects.create(host=self.host, name="d12", template_vmid=9000)
        self.backend = StorageBackend.objects.create(name="b", provider="s3", client=self.company)
        self.rule = IsolationRule.objects.create(
            name="r1", allow_ips=["8.8.8.8", "8.8.4.4"], allow_hosts=["rmm.blueuc.com"],
        )
        self.sched = ValidationSchedule.objects.create(
            name="m", client=self.company, backend=self.backend, source_agent_id="SRC", template=self.tpl,
            paths=["/etc"], isolation_mode="rule", isolation_rule=self.rule,
        )

    def new_run(self):
        return validation.new_run(self.sched, snapshot=("a" * 64, timezone.now()))

    def test_a_run_keeps_the_rule_it_started_with(self):
        run = self.new_run()
        self.assertEqual(run.isolation_mode, "rule")
        self.assertEqual(run.isolation_rule_name, "r1")
        self.rule.name = "renamed"
        self.rule.allow_ips = ["1.2.3.4"]
        self.rule.allow_hosts = []
        self.rule.allow_ports = [{"proto": "tcp", "port": 25}]
        self.rule.save()
        run.refresh_from_db()
        iso = run.evidence["plan"]["isolation"]
        self.assertEqual(iso["rule_name"], "r1")
        self.assertEqual(iso["allow_ips"], ["8.8.8.8", "8.8.4.4"])
        self.assertEqual(iso["allow_hosts"], ["rmm.blueuc.com"])
        self.assertEqual(iso["allow_ports"], [{"proto": "udp", "port": 53}, {"proto": "tcp", "port": 443}, {"proto": "tcp", "port": 53}])
        self.assertEqual(run.isolation_rule_name, "r1")
        # ... while the next run sees the edit
        run2 = self.new_run()
        self.assertEqual(run2.evidence["plan"]["isolation"]["allow_ips"], ["1.2.3.4"])
        self.assertEqual(run2.isolation_rule_name, "renamed")

    def test_the_runner_job_carries_the_snapshot_not_the_live_rule(self):
        doc = validation.isolation_doc(self.host, self.sched)
        self.assertEqual(
            (doc["mode"], doc["bridge"], doc["rule_name"]), ("rule", "rmmiso0", "r1"),
        )
        run = self.new_run()
        self.rule.allow_ips = ["9.9.9.9"]
        self.rule.save()
        run.refresh_from_db()
        run.status = "dispatched"
        job = validation.job_doc(run)
        if job is None:   # no repository key in this bare project: build the iso part through the sweep-style path
            run.mode = "provision"
            job = validation.job_doc(run)
        self.assertEqual(job["iso_mode"], "rule")
        self.assertEqual(job["iso_allow_ips"], ["8.8.8.8", "8.8.4.4"])
        self.assertEqual(job["iso_allow_hosts"], ["rmm.blueuc.com"])
        self.assertEqual(job["iso_allow_ports"], ["udp/53", "tcp/443", "tcp/53"])
        self.assertEqual(job["iso_bridge"], "rmmiso0")

    def test_no_network_has_no_bridge_no_allow_list(self):
        self.sched.isolation_mode = "no-network"
        self.sched.isolation_rule = None
        self.sched.save()
        doc = validation.isolation_doc(self.host, self.sched)
        self.assertEqual((doc["mode"], doc["bridge"], doc["allow_ips"], doc["allow_hosts"], doc["allow_ports"]), ("no-network", "", [], [], []))
        run = self.new_run()
        self.assertEqual(run.isolation_mode, "no-network")
        run.mode = "provision"
        job = validation.job_doc(run)
        self.assertEqual((job["iso_mode"], job["iso_bridge"], job["iso_allow_ips"]), ("no-network", "", []))

    def test_none_mode_keeps_the_host_bridge_and_the_legacy_allow_list(self):
        self.sched.isolation_mode = "none"
        self.sched.isolation_rule = None
        self.sched.save()
        doc = validation.isolation_doc(self.host, self.sched)
        self.assertEqual(doc["bridge"], "vmbr9")
        self.assertEqual(doc["allow_ips"], ["8.8.8.8", "192.0.2.7"])
        self.assertEqual(doc["allow_hosts"], ["api.blueuc.com"])

    def test_a_rule_that_cannot_be_used_refuses_the_run_before_dispatch(self):
        self.rule.enabled = False
        self.rule.save()
        run = self.new_run()
        self.assertEqual(run.status, "error")
        self.assertIn("disabled", run.message)
        self.assertEqual(run.verdict, "")   # never started: no verdict, nothing was proven

    def test_rule_mode_without_a_rule_is_refused(self):
        with self.assertRaises(ValueError):
            validation.isolation_doc(self.host, ValidationSchedule(isolation_mode="rule"))

    def test_a_rule_in_use_cannot_be_deleted_by_accident(self):
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.rule.delete()

    def test_a_host_name_that_resolves_to_nothing_fails_the_run_before_any_vm(self):
        # the runner: iso_resolve fails (and reports isolation_applied=fail) before ensure_isolation returns, and
        # ensure_isolation is called before the clone; the server then has no isolation_applied pass -> fail
        self.assertIn("did not resolve to any address", RUNNER)
        self.assertLess(RUNNER.index("did not resolve to any address"), RUNNER.index('qm clone "$J_TEMPLATE_VMID"'))
        run = self.new_run()
        run.started_at = timezone.now()
        chk = [c for c in all_checks() if c["id"] not in ("isolation_applied", "isolation_selftest")]
        chk.append({"id": "isolation_applied", "status": "fail", "expected": "x", "observed": "host x did not resolve"})
        run.checks = chk
        self.assertEqual(validation.evaluate_validation(run), "fail")

    def test_what_the_runner_reports_lands_on_the_run_and_the_host(self):
        run = self.new_run()
        run.evidence = {**run.evidence, "runner": {"iso": {
            "applied": True, "bridge": "rmmiso0", "subnet": "10.213.0.0/24", "gateway": "10.213.0.1", "table": "rmm_iso",
            "applied_at": "2026-01-01T00:00:00Z", "mode": "rule", "resolved": {"rmm.blueuc.com": ["192.0.2.9"]},
        }}}
        run.status = "running"
        run.started_at = timezone.now()
        validation.finish(run, "error", "x")
        run.refresh_from_db()
        self.host.refresh_from_db()
        self.assertEqual(run.iso_evidence["resolved"], {"rmm.blueuc.com": ["192.0.2.9"]})
        self.assertEqual(self.host.iso_state["subnet"], "10.213.0.0/24")
        self.assertEqual(self.host.iso_last_error, "")
        # a failed provisioning keeps the last good state but records the error
        run2 = ValidationRun.objects.create(pve_agent_id=AGENT, mode="provision", status="running",
                                            evidence={"runner": {"iso": {"applied": False, "error": "no free subnet"}}})
        validation.finish(run2, "error", "no free subnet")
        self.host.refresh_from_db()
        self.assertEqual(self.host.iso_last_error, "no free subnet")
        self.assertEqual(self.host.iso_state["bridge"], "rmmiso0")

    def test_provision_run_uses_the_default_rule_and_has_no_verdict(self):
        default = IsolationRule.objects.filter(name__startswith="Default (DNS + RMM)").first()
        self.assertIsNotNone(default)   # created by migration 0015
        run = validation.new_provision(self.host)
        self.assertEqual((run.mode, run.status, run.isolation_mode), ("provision", "pending", "rule"))
        job = validation.job_doc(run)
        self.assertEqual(job["mode"], "provision")
        self.assertNotIn("repo_password", job)
        self.assertEqual(job["iso_bridge"], "rmmiso0")
        validation.finish(run, "ok", "done")
        self.assertEqual(run.verdict, "")


if TacticalTestCase is not None:

    class IsolationApiTests(TacticalTestCase):
        def setUp(self):
            self.authenticate()
            self.company = baker.make("clients.Client")
            self.other = baker.make("clients.Client")
            self.host = ValidationHost.objects.create(
                name="pve1", agent_id=AGENT, node="pve1", storage="s", bridge="vmbr9", cidr="10.99.0.0/24", gateway="10.99.0.1",
            )

        def user(self, *perms, clients=()):
            user = self.create_user_with_roles(list(perms))
            for c in clients:
                user.role.can_view_clients.add(c)
            self.client.force_authenticate(user=user)
            return user

        BODY = {"name": "mine", "allow_ips": ["8.8.8.8", "8.8.4.4"], "allow_hosts": ["rmm.blueuc.com", "api.blueuc.com", "mesh.blueuc.com"]}

        def test_default_rule_from_the_migration_is_listed(self):
            r = self.client.get("/backup/validation/isolation-rules/")
            self.assertEqual(r.status_code, 200)
            self.assertIn("Default (DNS + RMM)", [x["name"] for x in r.data])

        def test_superuser_creates_global_rules_and_gets_the_preview(self):
            r = self.client.post("/backup/validation/isolation-rules/", self.BODY, format="json")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(r.data["scope"], "global")
            self.assertEqual(r.data["allow_ports"], [{"proto": "udp", "port": 53}, {"proto": "tcp", "port": 443}, {"proto": "tcp", "port": 53}])
            self.assertIn("8.8.8.8 -> udp/53,tcp/443,tcp/53", r.data["preview"])

        def test_input_is_validated(self):
            bad = [
                {"allow_ips": ["0.0.0.0/0"]}, {"allow_ips": ["10.0.0.0/4"]}, {"allow_ips": ["127.0.0.1"]},
                {"allow_ips": ["x"], "allow_hosts": []}, {"allow_ips": [], "allow_hosts": []},
                {"allow_hosts": ["a;b"]}, {"allow_hosts": ["1.2.3.4"]}, {"allow_ports": [{"proto": "icmp", "port": 1}]},
                {"allow_ports": [{"proto": "tcp", "port": 70000}]}, {"allow_ports": []}, {"name": ""},
            ]
            for patch in bad:
                r = self.client.post("/backup/validation/isolation-rules/", {**self.BODY, "name": "b", **patch}, format="json")
                self.assertEqual(r.status_code, 400, patch)

        def test_read_needs_list_write_needs_manage_and_a_global_rule_needs_a_superuser(self):
            self.user()
            self.assertEqual(self.client.get("/backup/validation/isolation-rules/").status_code, 403)
            self.user("can_list_sites", clients=[self.company])
            self.assertEqual(self.client.get("/backup/validation/isolation-rules/").status_code, 200)
            self.assertEqual(self.client.post("/backup/validation/isolation-rules/", {**self.BODY, "client": self.company.id}, format="json").status_code, 403)
            self.user("can_list_sites", "can_manage_sites", clients=[self.company])
            # global: no
            r = self.client.post("/backup/validation/isolation-rules/", self.BODY, format="json")
            self.assertEqual(r.status_code, 400)
            # own client: yes; other client: no
            r = self.client.post("/backup/validation/isolation-rules/", {**self.BODY, "client": self.company.id}, format="json")
            self.assertEqual(r.status_code, 201, r.content)
            mine = r.data["id"]
            r = self.client.post("/backup/validation/isolation-rules/", {**self.BODY, "name": "o", "client": self.other.id}, format="json")
            self.assertEqual(r.status_code, 400)
            self.assertEqual(self.client.patch(f"/backup/validation/isolation-rules/{mine}/", {"enabled": False}, format="json").status_code, 200)
            glob = IsolationRule.objects.filter(client__isnull=True).first()
            self.assertEqual(self.client.get(f"/backup/validation/isolation-rules/{glob.id}/").status_code, 200)
            self.assertEqual(self.client.patch(f"/backup/validation/isolation-rules/{glob.id}/", {"enabled": False}, format="json").status_code, 403)
            self.assertEqual(self.client.delete(f"/backup/validation/isolation-rules/{glob.id}/").status_code, 403)
            self.assertEqual(self.client.delete(f"/backup/validation/isolation-rules/{mine}/").status_code, 200)

        def test_a_user_does_not_see_another_clients_rule(self):
            foreign = IsolationRule.objects.create(name="foreign", client=self.other, allow_ips=["8.8.8.8"])
            self.user("can_list_sites", clients=[self.company])
            ids = {x["id"] for x in self.client.get("/backup/validation/isolation-rules/").data}
            self.assertNotIn(foreign.id, ids)
            self.assertEqual(self.client.get(f"/backup/validation/isolation-rules/{foreign.id}/").status_code, 404)

        def test_a_rule_in_use_is_not_deleted_and_provisioning_is_superuser_only(self):
            tpl = ValidationTemplate.objects.create(host=self.host, name="t", template_vmid=9000)
            backend = StorageBackend.objects.create(name="b", provider="s3")
            rule = IsolationRule.objects.create(name="used", allow_ips=["8.8.8.8"])
            ValidationSchedule.objects.create(
                name="s", backend=backend, source_agent_id="x", template=tpl, isolation_mode="rule", isolation_rule=rule,
            )
            self.assertEqual(self.client.delete(f"/backup/validation/isolation-rules/{rule.id}/").status_code, 409)
            self.user("can_list_sites", "can_manage_sites")
            self.assertEqual(self.client.post(f"/backup/validation/hosts/{self.host.id}/provision/").status_code, 403)
            self.client.force_authenticate(user=self.john)
            r = self.client.post(f"/backup/validation/hosts/{self.host.id}/provision/")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(r.data["mode"], "provision")
            self.assertEqual(self.client.post(f"/backup/validation/hosts/{self.host.id}/provision/").status_code, 409)

        def test_legacy_host_network_fields_are_read_only(self):
            r = self.client.patch(
                f"/backup/validation/hosts/{self.host.id}/", {"bridge": "vmbr1", "cidr": "10.1.0.0/24", "iso_state": {"x": 1}}, format="json",
            )
            self.assertEqual(r.status_code, 200, r.content)
            self.host.refresh_from_db()
            self.assertEqual((self.host.bridge, self.host.cidr, self.host.iso_state), ("vmbr9", "10.99.0.0/24", {}))
