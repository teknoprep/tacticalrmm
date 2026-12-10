"""Whole-server restore targets (logic level; no Proxmox host, no AWS account, no Windows machine).

What IS exercised for real: the request rules (validate_target), the isolation hardening of a restored copy, the job
documents, the destroy/cleanup plan against a fake EC2 client, and the shell functions of the runners (sourced / extracted
and run in bash against stub `qm`, `pvesm`, a temp directory standing in for the restored root). What is NOT: anything
that needs qm, LVM, restic, hivex, ntfs-3g, a boot, or boto3 talking to AWS.

    python manage.py test backup.tests.test_server_restore
"""

import os
import re
import subprocess
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from backup import logic, serverrestore, validation
from backup.crypto import encrypt
from backup.models import (
    BackupRepoKey,
    BackupRun,
    CloudAccount,
    IsolationRule,
    RestoreJob,
    RestoreTarget,
    StorageBackend,
    ValidationHost,
    ValidationRun,
)

RUN = Path(logic.RUNNER_DIR)
SNAP = "c" * 64
E = logic.RestoreValidationError


def src(client_id=1):
    return SimpleNamespace(agent_id="SRCAGENT0001", hostname="srv-src", os="linux", client_id=client_id)


def tgt(client_id=1, os_="linux", agent_id="TGTAGENT0001", hostname="srv-tgt"):
    return SimpleNamespace(agent_id=agent_id, hostname=hostname, os=os_, client_id=client_id)


def shell(script: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=dict(os.environ, **(env or {})), timeout=60)


def extract_fn(text: str, name: str) -> str:
    """The text of a shell function (top-level or indented), whole."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = re.match(rf"^( *){name}\(\) \{{", line)
        if not m:
            continue
        if line.rstrip().endswith("}") and line.count("{") <= line.count("}"):
            return line
        for j in range(i + 1, len(lines)):
            if lines[j] == m.group(1) + "}":
                return "\n".join(lines[i:j + 1])
    raise AssertionError(name)


class Base(TestCase):
    def setUp(self):
        self.host = ValidationHost.objects.create(
            name="pve", agent_id="PVEAGENT0001", node="n", storage="s", bridge="vmbr9", cidr="10.99.0.0/24", gateway="10.99.0.1",
            vmid_min=9900, vmid_max=9919, restore_vmid_min=9920, restore_vmid_max=9939, disk_quota_gb=500,
        )
        self.backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        BackupRepoKey.objects.create(backend=self.backend, agent_id="SRCAGENT0001", host="srv-src", repo_path="c/src",
                                     password_enc=encrypt("REPOPASSWORD1"))
        self.run_ = BackupRun.objects.create(host="srv-src", agent_id="SRCAGENT0001", backend=self.backend, status="ok",
                                             snapshot_id=SNAP, finished_at=timezone.now())
        self.rule = IsolationRule.objects.create(
            name="r", allow_ips=["8.8.8.8"], allow_hosts=["rmm.blueuc.com", "mesh.blueuc.com", "dev-rmm.blueuc.com", "api.test", "updates.example.com"],
        )

    def px(self, **over):
        d = {"kind": "proxmox", "validation_host": self.host.id, "isolation_mode": "rule", "disk_gb": 40}
        d.update(over)
        return d

    def check(self, d, **kw):
        base = dict(source=src(), run=self.run_, backend=self.backend, is_superuser=False, confirm="", host=self.host, rule=self.rule)
        base.update(kw)
        return serverrestore.validate_target(d, **base)


class IsolationTests(Base):
    def test_none_isolation_rejected_for_a_restored_copy(self):
        with self.assertRaises(ValueError):
            serverrestore.restored_copy_isolation(self.host, "none", None)
        with self.assertRaisesRegex(E, "none"):
            self.check(self.px(isolation_mode="none"))
        with self.assertRaises(E):
            self.check(self.px(isolation_mode="bogus"))
        self.assertFalse([m for m, _ in RestoreTarget.ISOLATION_MODES if m == "none"])

    def test_allow_list_strips_rmm_and_mesh_even_when_the_rule_lists_them(self):
        doc = serverrestore.restored_copy_isolation(self.host, "rule", self.rule)
        self.assertEqual(doc["allow_hosts"], ["updates.example.com"])      # rmm., mesh., dev-rmm. and the API host are gone
        self.assertEqual(doc["allow_ips"], ["8.8.8.8"])
        self.assertTrue(doc["restored_copy"])
        # the rule itself is untouched (validation runs still use it as it is)
        self.rule.refresh_from_db()
        self.assertIn("rmm.blueuc.com", self.rule.allow_hosts)

    def test_the_runner_job_document_carries_the_stripped_list(self):
        clean = self.check(self.px())
        # built by hand: create_server_restore needs a real Site/Client (covered below with the harness stubs)
        job = RestoreJob.objects.create(backend=self.backend, agent_id="SRCAGENT0001", host="srv-src", snapshot_id=SNAP, kind="server", target_kind="proxmox")
        t = RestoreTarget.objects.create(restore=job, kind="proxmox", os="linux", source_run_id=self.run_.id, validation_host=self.host, disk_gb=40,
                                         isolation_mode="rule", isolation_rule=self.rule)
        run = serverrestore.new_proxmox_run(t, clean["isolation"], None)
        doc = validation.job_doc(run)
        self.assertEqual(doc["iso_allow_hosts"], ["updates.example.com"])
        self.assertEqual(doc["mode"], "restore")
        self.assertEqual(doc["restore_id"], job.id)
        self.assertEqual(doc["run_tag"], self.run_.id)
        self.assertEqual(doc["repo_path"], "c/src")                      # the SOURCE's repository
        self.assertEqual(doc["restore_vmid_min"], 9920)
        self.assertIn(doc["iso_mode"], ("rule",))
        for k in ("access_key", "secret_key", "aws"):
            self.assertNotIn(k, " ".join(doc))


class RequestRuleTests(Base):
    def test_cross_client_agent_other_needs_a_superuser(self):
        other = tgt(client_id=2)
        with self.assertRaisesRegex(E, "another client"):
            self.check({"kind": "agent-other"}, target_agent=other, confirm=other.hostname)
        ok = self.check({"kind": "agent-other"}, target_agent=other, confirm=other.hostname, is_superuser=True)
        self.assertEqual(ok["target_agent_id"], other.agent_id)
        # same client: no superuser needed
        same = tgt(client_id=1)
        self.assertEqual(self.check({"kind": "agent-other"}, target_agent=same, confirm=same.hostname)["target_agent_id"], same.agent_id)

    def test_typed_hostname_for_original_and_other(self):
        with self.assertRaisesRegex(E, "typed host name"):
            self.check({"kind": "agent-original"}, confirm="wrong")
        self.assertTrue(self.check({"kind": "agent-original"}, confirm="srv-src")["overwrite"])
        t = tgt()
        with self.assertRaisesRegex(E, "typed target host name"):
            self.check({"kind": "agent-other"}, target_agent=t, confirm="srv-src")   # the SOURCE name is not the target's
        with self.assertRaises(E):
            self.check({"kind": "agent-other"}, target_agent=tgt(os_="windows"), confirm="srv-tgt")   # OS must match
        with self.assertRaises(E):
            self.check({"kind": "agent-other"}, target_agent=SimpleNamespace(**{**tgt().__dict__, "agent_id": "SRCAGENT0001"}), confirm="srv-tgt")

    def test_vmid_must_be_in_the_restore_range_and_not_taken(self):
        for bad in (9900, 9919, 9919 + 0, 9940, 100, "9925", True, 99999):
            with self.assertRaises(E, msg=bad):
                self.check(self.px(vmid=bad))
        with self.assertRaisesRegex(E, "already used"):
            self.check(self.px(vmid=9925), taken_vmids={9925})
        self.assertEqual(self.check(self.px(vmid=9925))["vmid"], 9925)
        self.assertIsNone(self.check(self.px())["vmid"])                    # blank = the runner picks a free one
        self.assertTrue(serverrestore.vmid_in_restore_range(self.host, 9920))
        self.assertFalse(serverrestore.vmid_in_restore_range(self.host, 9919))

    def test_quota_is_checked_before_anything_is_written(self):
        with self.assertRaisesRegex(E, "quota"):
            self.check(self.px(disk_gb=600))
        t = RestoreJob.objects.create(backend=self.backend, agent_id="X", host="x", snapshot_id=SNAP, kind="server", target_kind="proxmox")
        RestoreTarget.objects.create(restore=t, kind="proxmox", validation_host=self.host, disk_gb=300, status="ok")
        with self.assertRaisesRegex(E, "kept restores"):
            self.check(self.px(disk_gb=250))
        self.assertTrue(self.check(self.px(disk_gb=150)))

    def test_snapshot_must_belong_to_a_good_run_of_the_source(self):
        with self.assertRaises(E):
            self.check(self.px(), run=None)
        bad = BackupRun.objects.create(host="h", agent_id="OTHER", backend=self.backend, status="ok", snapshot_id="d" * 64)
        with self.assertRaises(E):
            self.check(self.px(), run=bad)
        failed = BackupRun.objects.create(host="srv-src", agent_id="SRCAGENT0001", backend=self.backend, status="error", snapshot_id="e" * 64)
        with self.assertRaises(E):
            self.check(self.px(), run=failed)

    def test_ec2_needs_the_allowlist_a_superuser_and_never_an_existing_instance(self):
        acct = CloudAccount(name="a", region="us-east-1")
        acct.access_key, acct.secret_key = "AKIAEXAMPLE", "s3cr3tvalue"
        acct.save()
        aws = {"kind": "aws", "region": "us-east-1", "instance_type": "t3.large", "subnet_id": "subnet-0123abcd", "security_group_id": "sg-0123abcd", "disk_gb": 30}
        with self.assertRaisesRegex(E, "superuser"):
            self.check(aws, account=acct)
        ok = self.check(aws, account=acct, is_superuser=True)
        self.assertEqual(ok["instance_type"], "t3.large")
        self.assertNotIn("instance_id", ok)
        # an instance id in the request is ignored; there is nothing in the model that could hold an existing one
        self.assertNotIn("instance_id", self.check({**aws, "instance_id": "i-0123abcd"}, account=acct, is_superuser=True))
        self.assertNotIn("instance_id", [f.name for f in RestoreTarget._meta.get_fields()])
        for bad in ("p4d.24xlarge", "t3.large; rm", ""):
            with self.assertRaisesRegex(E, "instance_type"):
                self.check({**aws, "instance_type": bad}, account=acct, is_superuser=True)
        with self.assertRaises(E):
            self.check({**aws, "disk_gb": 0}, account=acct, is_superuser=True)
        with self.assertRaises(E):
            self.check({**aws, "subnet_id": "x"}, account=acct, is_superuser=True)
        acct.enabled = False
        with self.assertRaises(E):
            self.check(aws, account=acct, is_superuser=True)
        self.assertIn("t3.large", serverrestore.aws_instance_allowlist())

    def test_an_audit_row_is_written_for_every_server_restore(self):
        clean = self.check(self.px())
        from clients.models import Client, Site

        client = Client.objects.create(name="c")
        site = Site.objects.create(client=client)
        agent = SimpleNamespace(agent_id="SRCAGENT0001", hostname="srv-src", site=site)
        with mock.patch.object(serverrestore, "_audit") as audit:
            job = serverrestore.create_server_restore(backend=self.backend, source_agent=agent, snapshot_id=SNAP, snapshot_time=None, clean=clean, user="chris")
        audit.assert_called_once()
        self.assertEqual(job.kind, "server")
        self.assertEqual(job.target_kind, "proxmox")
        self.assertEqual(job.target.status, "pending")
        self.assertIsNotNone(job.target.validation_run_id)


class RunLookupTests(Base):
    def test_any_snapshot_of_a_run_finds_the_run_through_its_run_tag(self):
        from backup.models import BrowseRequest

        self.assertEqual(serverrestore.run_for_snapshot(self.backend, "SRCAGENT0001", SNAP), self.run_)
        img = "f" * 64
        self.assertIsNone(serverrestore.run_for_snapshot(self.backend, "SRCAGENT0001", img))
        BrowseRequest.objects.create(
            backend=self.backend, agent_id="SRCAGENT0001", op="snapshots", status="done", finished_at=timezone.now(),
            result={"snapshots": [{"id": img, "tags": ["rmm-backup", "image", f"run-{self.run_.id}"]}]},
        )
        self.assertEqual(serverrestore.run_for_snapshot(self.backend, "SRCAGENT0001", img), self.run_)
        self.assertIsNone(serverrestore.run_for_snapshot(self.backend, "OTHERAGENT", img))


class CloudAccountTests(TestCase):
    def test_keys_are_encrypted_write_only_and_never_in_a_job_document(self):
        a = CloudAccount(name="x")
        a.access_key, a.secret_key = "AKIAEXAMPLE", "wJalrXUtnFEMI"
        a.save()
        a.refresh_from_db()
        self.assertNotIn("AKIAEXAMPLE", a.access_key_enc)
        self.assertNotIn("wJalrXUtnFEMI", a.secret_key_enc)
        self.assertEqual(a.secret_key, "wJalrXUtnFEMI")
        self.assertTrue(a.has_keys)
        ud = serverrestore.helper_user_data("https://api.test", "t" * 64)
        self.assertIn("https://api.test", ud)
        self.assertIn("t" * 64, ud)
        self.assertNotIn("AKIA", ud)
        self.assertNotIn("wJalr", ud)
        self.assertNotIn("secret", ud.lower().replace("rmm_backup_token", ""))
        # the serializer-facing fields hold no key material
        self.assertFalse(any("key" in f.name for f in RestoreTarget._meta.get_fields() if not f.is_relation))


class Ec2CleanupTests(SimpleTestCase):
    def test_cleanup_plan_is_ordered_and_names_only_the_inventory(self):
        inv = {"instances": ["i-1"], "volumes": ["vol-1"], "images": ["ami-1"], "snapshots": ["snap-1"], "import_tasks": ["import-ami-1"], "s3_keys": ["rmm-restore/5/disk.vmdk"]}
        plan = serverrestore.cleanup_actions(inv)
        self.assertEqual([a for a, _ in plan], ["cancel_import_task", "terminate_instance", "deregister_image", "delete_snapshot", "delete_volume", "delete_s3_object"])
        self.assertEqual({i for _, i in plan}, {"i-1", "vol-1", "ami-1", "snap-1", "import-ami-1", "rmm-restore/5/disk.vmdk"})
        self.assertEqual(serverrestore.cleanup_actions({}), [])

    def test_destroy_only_touches_what_carries_the_tag(self):
        calls = []

        class Ec2:
            def describe_instances(self, Filters):
                calls.append(("describe_instances", Filters))
                return {"Reservations": [{"Instances": [{"InstanceId": "i-tagged"}]}]}

            def describe_volumes(self, Filters=None, VolumeIds=None):
                calls.append(("describe_volumes", Filters))
                if VolumeIds:
                    return {"Volumes": [{"VolumeId": VolumeIds[0], "State": "available"}]}
                return {"Volumes": [{"VolumeId": "vol-tagged"}]}

            def describe_images(self, Owners, Filters):
                calls.append(("describe_images", Owners, Filters))
                return {"Images": [{"ImageId": "ami-tagged"}]}

            def describe_snapshots(self, OwnerIds, Filters):
                calls.append(("describe_snapshots", OwnerIds, Filters))
                return {"Snapshots": [{"SnapshotId": "snap-tagged"}]}

            def describe_import_image_tasks(self, Filters):
                return {"ImportImageTasks": [{"ImportTaskId": "import-ami-t", "Status": "active"}]}

            def terminate_instances(self, InstanceIds): calls.append(("terminate", InstanceIds))
            def delete_volume(self, VolumeId): calls.append(("delete_volume", VolumeId))
            def deregister_image(self, ImageId): calls.append(("deregister", ImageId))
            def delete_snapshot(self, SnapshotId): calls.append(("delete_snapshot", SnapshotId))
            def cancel_import_task(self, ImportTaskId): calls.append(("cancel_import", ImportTaskId))

        plan = serverrestore.destroy_tagged(Ec2(), 42)
        self.assertEqual(len(plan), 5)
        flt = [{"Name": "tag:rmm-restore", "Values": ["42"]}]
        for c in calls:
            if c[0].startswith("describe_") and c[-1]:
                self.assertIn(flt[0], [f for f in c[-1]])    # every lookup is by the tag rmm-restore=42
        acted = [c[1] for c in calls if not c[0].startswith("describe_")]
        flat = {x if isinstance(x, str) else x[0] for x in acted}
        self.assertEqual(flat, {"i-tagged", "vol-tagged", "ami-tagged", "snap-tagged", "import-ami-t"})
        self.assertEqual(serverrestore.tags_for(42), [{"Key": "rmm-restore", "Value": "42"}])

    def test_a_resource_that_fails_to_delete_does_not_hide_the_rest(self):
        class Ec2:
            def describe_instances(self, Filters): return {"Reservations": [{"Instances": [{"InstanceId": "i-1"}]}]}
            def describe_volumes(self, Filters=None, VolumeIds=None): return {"Volumes": [{"VolumeId": "vol-1", "State": "available"}]}
            def describe_images(self, **k): return {"Images": []}
            def describe_snapshots(self, **k): return {"Snapshots": []}
            def describe_import_image_tasks(self, **k): return {"ImportImageTasks": []}
            def terminate_instances(self, InstanceIds): raise RuntimeError("denied")
            def delete_volume(self, VolumeId): self.deleted = VolumeId

        e = Ec2()
        logs = []
        serverrestore.destroy_tagged(e, 7, log=logs.append)
        self.assertEqual(e.deleted, "vol-1")
        self.assertTrue(any("failed" in m for m in logs))


class AgentFilesTests(Base):
    def test_agent_identity_and_runtime_files_are_excluded_for_agent_other(self):
        job = RestoreJob.objects.create(backend=self.backend, agent_id="SRCAGENT0001", host="srv-src", snapshot_id=SNAP, kind="server",
                                        target_kind="agent-other", target_path="", overwrite=True)
        RestoreTarget.objects.create(restore=job, kind="agent-other", os="linux", target_agent_id="TGTAGENT0001")
        self.assertEqual(serverrestore.exec_agent_id(job), "TGTAGENT0001")
        target_agent = SimpleNamespace(hostname="srv-tgt", plat="linux", agent_id="TGTAGENT0001")
        doc = logic.read_document(job, target_agent)
        self.assertIsNotNone(doc)
        self.assertEqual(doc["repo_path"], "c/src")                  # the repo key is looked up by the SOURCE agent
        self.assertEqual(doc["kind"], "server")
        self.assertTrue(doc["full"])
        self.assertEqual(doc["paths"], [])
        for must in ("/etc/tacticalagent", "/etc/mesh*", "/usr/local/mesh_services", "/var/lib/rmm-backup"):
            self.assertIn(must, doc["excludes"])
        win = serverrestore.agent_excludes("windows")
        for must in ("/C/Program Files/TacticalAgent", "/C/ProgramData/TacticalRMM", "/C/ProgramData/RMMBackup"):
            self.assertIn(must, win)
        # and the RUNNERS carry the same list themselves (the document's list can only add to it)
        lin = (RUN / "linux.sh").read_text()
        for must in ("/etc/tacticalagent", "'/etc/mesh*'", "/var/lib/rmm-backup", "/var/lib/rmm-validate"):
            self.assertIn(must, lin)
        ps = (RUN / "windows.ps1").read_text()
        for must in ("/C/Program Files/TacticalAgent", "/C/ProgramData/TacticalRMM", "/C/ProgramData/RMMBackup"):
            self.assertIn(must, ps)
        self.assertEqual(ps.count("{{"), 0)

    def test_agent_original_runs_on_the_source(self):
        job = RestoreJob.objects.create(backend=self.backend, agent_id="SRCAGENT0001", host="srv-src", snapshot_id=SNAP, kind="server", target_kind="agent-original")
        RestoreTarget.objects.create(restore=job, kind="agent-original", os="linux")
        self.assertEqual(serverrestore.exec_agent_id(job), "SRCAGENT0001")
        self.assertEqual(logic.repo_agent_id(job, SimpleNamespace(agent_id="SRCAGENT0001")), "SRCAGENT0001")

    def test_an_agent_job_finishing_updates_its_target(self):
        job = RestoreJob.objects.create(backend=self.backend, agent_id="SRCAGENT0001", host="srv-src", snapshot_id=SNAP, kind="server", target_kind="agent-original", status="running")
        t = RestoreTarget.objects.create(restore=job, kind="agent-original", os="linux", status="running")
        logic.finish_restore(job, "error", "boom")
        t.refresh_from_db()
        self.assertEqual((t.status, t.error), ("error", "boom"))


class VerdictTests(SimpleTestCase):
    def checks(self, **o):
        return [{"id": c, "status": o.get(c, "pass")} for c in serverrestore.RESTORE_CHECKS]

    def test_a_restore_needs_the_identity_check(self):
        self.assertEqual(serverrestore.evaluate_restore(ValidationRun(checks=self.checks())), "pass")
        self.assertEqual(serverrestore.evaluate_restore(ValidationRun(checks=self.checks(identity_neutralised="fail"))), "fail")
        self.assertEqual(serverrestore.evaluate_restore(ValidationRun(checks=[c for c in self.checks() if c["id"] != "identity_neutralised"])), "fail")
        self.assertIn("identity_neutralised", validation.KNOWN_CHECKS)

    def test_six_hour_cap(self):
        self.assertEqual(serverrestore.HARD_CAP_HOURS, 6)
        self.assertEqual(validation.run_cap_minutes(ValidationRun(mode="restore")), 360)
        self.assertEqual(validation.run_cap_minutes(ValidationRun(mode="validate")), validation.RUN_MAX_MINUTES)
        self.assertIn("21600", (RUN / "proxmox-validate.sh").read_text())


class RunnerShellTests(SimpleTestCase):
    """The shell side, run for real against stubs."""

    validate = (RUN / "proxmox-validate.sh").read_text()
    flow = (RUN / "proxmox-restore-flow.sh").read_text()

    def test_includes_expand_and_every_runner_parses(self):
        for name in ("proxmox-validate.sh", "aws-helper.sh"):
            text = logic.runner_text(name)
            self.assertNotIn("#@include", text)
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
                f.write(text)
            r = subprocess.run(["bash", "-n", f.name], capture_output=True, text=True)
            os.unlink(f.name)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rs_neutralise_linux", logic.runner_text("proxmox-validate.sh"))
        self.assertIn("proxmox-restore-flow", self.validate)
        for f in ("linux.sh", "restore-engine.sh", "proxmox-restore-flow.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", str(RUN / f)]).returncode, 0, f)

    def test_the_orphan_sweep_never_matches_an_rmmr_vm(self):
        """Ranges are overlapped ON PURPOSE (validation 9900-9939, restore 9920-9939): the name prefix, the description tag
        and the restore-range guard must each keep the sweep away from a restore VM; a stale rmmv- VM IS destroyed."""
        funcs = "\n".join(extract_fn(self.validate, n) for n in ("in_range", "in_restore_range", "epoch_of_tag", "safe_destroy", "vm_gone", "sweep_orphans"))
        with tempfile.TemporaryDirectory() as d:
            script = textwrap.dedent(f"""
                set -u
                BASE={d}; LOG={d}/log; : > $LOG; W={d}
                J_VMID_MIN=9900; J_VMID_MAX=9939; J_RESTORE_VMID_MIN=9920; J_RESTORE_VMID_MAX=9939
                J_MAX_AGE_MINUTES=10; J_STORAGE=s; J_NODE=n; J_RUN_ID=77
                log() {{ echo "$*" >> {d}/events; }}
                ev_add() {{ :; }}
                qgrep() {{ local x; x=$(cat); grep -q "$@" <<<"$x"; }}
                mountpoint() {{ return 1; }}
                pvesm() {{ return 0; }}
                qm() {{
                  case "$1" in
                    list) printf 'VMID NAME\\n9925 rmmr-5-host\\n9926 rmmv-9-old\\n9905 rmmv-8-old\\n9927 rmmr-6-x\\n' ;;
                    config)
                      case "$2" in
                        9925) printf 'name: rmmr-5-host\\ndescription: rmm-restore=5\\n' ;;
                        9927) printf 'name: rmmr-6-x\\ndescription: rmmv-run=6%%3Bt%%3D1\\n' ;;   # even a forged validation tag
                        9926) printf 'name: rmmv-9-old\\ndescription: rmmv-run=9%%3Bt%%3D1\\n' ;;    # old, but inside the restore range
                        9905) printf 'name: rmmv-8-old\\ndescription: rmmv-run=8%%3Bt%%3D1\\n' ;;
                      esac ;;
                    stop) : ;;
                    destroy) echo "DESTROY $2" >> {d}/destroyed ;;
                  esac
                }}
                {funcs}
                sweep_orphans
            """)
            r = shell(script)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            destroyed = Path(d, "destroyed").read_text() if Path(d, "destroyed").exists() else ""
            for rid in ("9925", "9926", "9927"):
                self.assertNotIn(rid, destroyed)               # nothing in the restore range, and no rmmr- VM anywhere
            self.assertIn("DESTROY 9905", destroyed)           # a stale validation VM outside it is still swept

    def test_restore_destroy_guard_and_vmid_exists_check(self):
        funcs = "\n".join(extract_fn(self.validate, n) for n in ("in_restore_range", "safe_destroy_restore", "vm_gone"))
        taken = extract_fn(self.flow, "rvm_taken")
        with tempfile.TemporaryDirectory() as d:
            script = textwrap.dedent(f"""
                set -u
                LOG={d}/log; : > $LOG; J_RESTORE_VMID_MIN=9920; J_RESTORE_VMID_MAX=9939; J_RESTORE_ID=5; J_STORAGE=s; J_NODE=n
                log() {{ echo "$*" >> {d}/events; }}
                qgrep() {{ local x; x=$(cat); grep -q "$@" <<<"$x"; }}
                pvesm() {{ return 0; }}
                pvesh() {{ echo '[{{"vmid": 9930}}]'; }}
                qm() {{
                  case "$1" in
                    config) case "$2" in
                      9921) printf 'name: rmmr-5-host\\ndescription: rmm-restore=5\\n' ;;
                      9922) printf 'name: rmmr-6-host\\ndescription: rmm-restore=6\\n' ;;
                      9923) printf 'name: rmmv-5-host\\ndescription: rmm-restore=5\\n' ;;
                      9925) printf 'name: other\\n' ;;
                      *) return 1 ;; esac ;;
                    stop) : ;;
                    destroy) echo "DESTROY $2" >> {d}/destroyed ;;
                  esac
                }}
                {funcs}
                {taken}
                for v in 9921 9922 9923 9900 9940; do safe_destroy_restore $v && echo "ok $v" || echo "refused $v"; done
                for v in 9925 9930 9931; do rvm_taken $v && echo "taken $v" || echo "free $v"; done
            """)
            r = shell(script)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = r.stdout
            self.assertIn("ok 9921", out)                      # own tag + prefix + range
            for v in ("9922", "9923", "9900", "9940"):
                self.assertIn(f"refused {v}", out)             # another restore's tag / wrong prefix / outside the range
            self.assertIn("taken 9925", out)                   # qm config says it exists
            self.assertIn("taken 9930", out)                   # cluster resources say it exists
            self.assertIn("free 9931", out)
            self.assertEqual(Path(d, "destroyed").read_text().split(), ["DESTROY", "9921"])

    def _engine(self, body: str, d: str) -> subprocess.CompletedProcess:
        script = f'set -u; LOG={d}/log; : > $LOG; W={d}; BASE={d}; J_RUN_ID=9; log() {{ echo "$*" >> {d}/events; }}\nsource "{RUN / "restore-engine.sh"}"\n{body}'
        return shell(script)

    def test_linux_identity_is_masked_renamed_and_read_back(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d, "root")
            sysd = root / "etc/systemd/system"
            (sysd / "multi-user.target.wants").mkdir(parents=True)
            (sysd / "tacticalagent.service").write_text("[Service]\nExecStart=/usr/local/bin/tacticalagent\n")
            (sysd / "meshagent.service").write_text("[Service]\n")
            (sysd / "multi-user.target.wants/tacticalagent.service").symlink_to("../tacticalagent.service")
            (root / "etc/tacticalagent").write_text("agent_id=REAL\n")
            (root / "opt/tacticalmesh").mkdir(parents=True)
            r = self._engine(f'rs_neutralise_linux "{root}"; echo rc=$?', d)
            self.assertIn("rc=0", r.stdout, r.stderr)
            self.assertEqual(os.readlink(sysd / "tacticalagent.service"), "/dev/null")
            self.assertEqual(os.readlink(sysd / "meshagent.service"), "/dev/null")
            self.assertFalse((sysd / "multi-user.target.wants/tacticalagent.service").is_symlink())
            self.assertFalse((root / "etc/tacticalagent").exists())
            self.assertTrue((root / "etc/tacticalagent.rmm-disabled-9").exists())
            self.assertFalse((root / "opt/tacticalmesh").exists())

    def test_linux_neutralisation_that_did_not_take_fails_the_restore(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d, "root")
            sysd = root / "etc/systemd/system"
            sysd.mkdir(parents=True)
            (root / "etc/tacticalagent").mkdir()
            sysd.chmod(0o500)          # masking is impossible
            try:
                r = self._engine(f'rs_neutralise_linux "{root}"; echo rc=$?', d)
            finally:
                sysd.chmod(0o700)
            self.assertNotIn("rc=0", r.stdout)
            self.assertIn("rc=", r.stdout)

    def test_flow_dies_if_the_neutralisation_returns_non_zero(self):
        # the engine's callers die on a failure: nothing may follow a failed identity step
        eng = (RUN / "restore-engine.sh").read_text()
        self.assertRegex(eng, r'rs_neutralise_linux "\$RS_MNT" \|\| die')
        self.assertRegex(eng, r'rs_neutralise_windows "\$dev" \|\| die')
        self.assertLess(eng.index('rs_neutralise_linux "$RS_MNT" || die'), eng.index("rs_umount_root\n}"))
        # Windows: Start=4 for both services, then a read-back from the remounted disk
        self.assertIn("dword:4", eng)
        self.assertIn('"Mesh Agent"', eng)
        self.assertIn("tacticalrmm", eng)
        self.assertIn("ro,nodev,nosuid", eng)

    def test_pv_map_reads_the_vg_config(self):
        cfg = textwrap.dedent('''\
            contents = "Text Format Volume Group"
            version = 1
            rootvg {
            \tid = "abc-123"
            \tseqno = 4
            \tphysical_volumes {
            \t\tpv0 {
            \t\t\tid = "PVUUID-1"
            \t\t\tdevice = "/dev/nvme0n1p3"
            \t\t}
            \t}
            }
        ''')
        with tempfile.TemporaryDirectory() as d:
            Path(d, "vg.conf").write_text(cfg)
            r = self._engine(f'rs_pvmap "{d}/vg.conf"', d)
            self.assertEqual(r.stdout.strip(), "rootvg|PVUUID-1|3", r.stderr)

    def test_a_restore_without_a_file_snapshot_is_refused_with_a_clear_message(self):
        eng = (RUN / "restore-engine.sh").read_text()
        self.assertIn("has no file snapshot: /boot cannot be restored", eng)
        self.assertIn("image-meta snapshot", eng)
