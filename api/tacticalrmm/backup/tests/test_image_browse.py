"""Browse inside a disk image and restore single files from it (logic level; no Proxmox host, no real image).

The runner (runners/proxmox-imount.sh) is exercised for real where it can be without root: its functions are sourced
with RMMI_LIB_ONLY=1 and run in bash against a temp directory with stub `losetup`/`umount`/`restic` programs.

Run with the rest of the suite:  python manage.py test backup.tests.test_image_browse
"""

import os
import subprocess
import tempfile
import textwrap
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone

from backup import imagebrowse, logic
from backup.crypto import encrypt
from backup.models import (
    BackupRepoKey,
    BrowseRequest,
    ImageSession,
    RestoreJob,
    StorageBackend,
    ValidationHost,
)

RUNNER = Path(logic.RUNNER_DIR) / "proxmox-imount.sh"
SNAP = "a" * 64
EXTRACT = "b" * 64
IMG = "/vg0-root.img"
VHDX = "/WindowsImageBackup/PC/Backup/disk.vhdx"


def bash(script: str, env=None, path_prefix="") -> subprocess.CompletedProcess:
    e = dict(os.environ, RMMI_LIB_ONLY="1", **(env or {}))
    if path_prefix:
        e["PATH"] = path_prefix + ":" + e["PATH"]
    return subprocess.run(
        ["bash", "-c", f'source "{RUNNER}"\n{script}'], capture_output=True, text=True, env=e, timeout=60
    )


def _snaps(tags):
    return {"snapshots": [{"id": SNAP, "tags": tags}]}


class ValidateImageRequestTests(TestCase):
    def check(self, tags=("rmm-backup", "image"), path=IMG, listed=None, snap=SNAP):
        listed = [{"path": IMG, "type": "file"}, {"path": VHDX, "type": "file"}] if listed is None else listed
        return imagebrowse.validate_image_request(_snaps(list(tags)), listed, snap, path)

    def refused(self, **kw):
        with self.assertRaises(imagebrowse.ImageBrowseError):
            self.check(**kw)

    def test_image_and_vhdx_accepted(self):
        self.assertEqual(self.check(), ".img")
        self.assertEqual(self.check(path=VHDX), ".vhdx")
        self.assertEqual(self.check(path=VHDX.upper(), listed=[{"path": VHDX.upper(), "type": "file"}]), ".vhdx")

    def test_snapshot_must_carry_the_image_tag(self):
        self.refused(tags=("rmm-backup",))
        self.refused(tags=("rmm-backup", "image-meta"))   # the LVM layout snapshot is not an image
        self.refused(tags=("rmm-backup", "images"))
        self.refused(snap="c" * 64)                        # not in the cached snapshot list at all

    def test_path_must_be_an_image_file_in_a_cached_listing(self):
        self.refused(path="/etc/passwd", listed=[{"path": "/etc/passwd", "type": "file"}])
        self.refused(path="/vg0-root.img.bak", listed=[{"path": "/vg0-root.img.bak", "type": "file"}])
        self.refused(path="/.img", listed=[{"path": "/.img", "type": "file"}])
        self.refused(path="/other.img")                    # right extension, never listed
        self.refused(listed=[{"path": IMG, "type": "dir"}])
        self.refused(listed=[])

    def test_inner_path_rules(self):
        self.assertEqual(imagebrowse.clean_inner_path(None), "/")
        self.assertEqual(imagebrowse.clean_inner_path("/p1//etc/"), "/p1/etc")
        for bad in ("p1/etc", "/p1/../etc", "/p1/./etc", "/p1/\x00", "/a\nb", 5, "/" + "a" * 5000):
            with self.assertRaises(imagebrowse.ImageBrowseError):
                imagebrowse.clean_inner_path(bad)


class PathEscapeTests(TestCase):
    """Every path must stay under the mount point: '../' and a symlink that leads out are refused (Python twin and the runner)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "m" / "p1"
        (self.root / "etc").mkdir(parents=True)
        (self.root / "etc" / "hosts").write_text("x")
        (self.root / "sub").mkdir()
        os.symlink("/etc", self.root / "out")                    # absolute link out of the image
        os.symlink("../../..", self.root / "sub" / "up")         # relative link out of the image
        os.symlink("../etc", self.root / "sub" / "in")           # link that stays inside
        self.addCleanup(self.tmp.cleanup)

    def test_python_twin(self):
        r = str(self.root)
        self.assertEqual(imagebrowse.resolve_under(r, "/etc/hosts"), os.path.realpath(self.root / "etc/hosts"))
        self.assertEqual(imagebrowse.resolve_under(r, "/sub/in"), os.path.realpath(self.root / "etc"))
        self.assertIsNone(imagebrowse.resolve_under(r, "/etc/../../x"))
        self.assertIsNone(imagebrowse.resolve_under(r, "/out"))
        self.assertIsNone(imagebrowse.resolve_under(r, "/out/passwd"))
        self.assertIsNone(imagebrowse.resolve_under(r, "/sub/up/etc"))
        self.assertIsNone(imagebrowse.resolve_under(r, "etc"))

    def test_runner_vmap(self):
        script = f'WHOLE=0; PART_NAMES=(p1); PART_MNT=("{self.root}"); PART_FS=(ext4)\n' + textwrap.dedent(
            """
            t() { if out=$(vmap "$1"); then echo "OK $out"; else echo "REFUSED"; fi; }
            t /p1/etc/hosts; t /p1/sub/in; t /p1/out; t /p1/out/passwd; t /p1/sub/up/etc
            t /p1/etc/../../x; t /p2/etc; t /; t p1/etc; t "/p1/$(printf 'a\\nb')"
            """
        )
        out = bash(script).stdout.splitlines()
        real = os.path.realpath(self.root)
        self.assertEqual(out[0], f"OK {real}/etc/hosts")
        self.assertEqual(out[1], f"OK {real}/etc")
        self.assertEqual(out[2:], ["REFUSED"] * 8)

    def test_runner_whole_filesystem_image(self):
        script = f'WHOLE=1; PART_NAMES=(fs); PART_MNT=("{self.root}"); PART_FS=(ext4)\n' + textwrap.dedent(
            """
            t() { if out=$(vmap "$1"); then echo "OK $out"; else echo "REFUSED"; fi; }
            t /etc/hosts; t /out; t /../x; t /
            """
        )
        out = bash(script).stdout.splitlines()
        real = os.path.realpath(self.root)
        self.assertEqual(out, [f"OK {real}/etc/hosts", "REFUSED", "REFUSED", f"OK {real}"])

    def test_runner_listing_never_follows_symlinks(self):
        out = bash(f'list_dir "{self.root}" /p1').stdout
        import json

        rows = {e["name"]: e for e in json.loads(out)}
        self.assertEqual(rows["out"]["type"], "symlink")
        self.assertEqual(rows["etc"]["type"], "dir")
        self.assertEqual(rows["etc"]["path"], "/p1/etc")
        cleaned, truncated = logic.clean_listing("ls", list(rows.values()))   # same shape as the restic ls entries
        self.assertEqual(len(cleaned["entries"]), 3)
        self.assertFalse(truncated)


class SessionRuleTests(TestCase):
    def make(self, **kw):
        host = ValidationHost.objects.create(
            name="pve", agent_id="PVE1", node="n", storage="s", bridge="vmbr9", cidr="10.99.0.0/24", gateway="10.99.0.1"
        )
        b = StorageBackend.objects.create(name="b", provider="s3")
        return imagebrowse.new_session(
            backend=b, source_agent_id="SRC", snapshot_id=SNAP, image_path=IMG, host=host, user="t"
        )

    def test_idle_and_hard_cap(self):
        s = self.make()
        now = s.created_time
        self.assertIsNone(imagebrowse.is_expired(s, now + timedelta(hours=3)))        # still dumping: idle timer is off
        s.status = "mounting"
        self.assertIsNone(imagebrowse.is_expired(s, now + timedelta(hours=3, minutes=59)))
        self.assertEqual(imagebrowse.is_expired(s, now + timedelta(hours=4)), "4 h limit reached")
        s.status = "ready"
        s.last_used_at = now + timedelta(minutes=10)
        self.assertIsNone(imagebrowse.is_expired(s, now + timedelta(minutes=39)))
        self.assertEqual(imagebrowse.is_expired(s, now + timedelta(minutes=40)), "30 minutes idle")
        s.last_used_at = now + timedelta(hours=3, minutes=50)                           # used right before the cap
        self.assertEqual(imagebrowse.is_expired(s, now + timedelta(hours=4, seconds=1)), "4 h limit reached")

    def test_touch_never_pushes_past_the_hard_cap(self):
        s = self.make()
        s.status = "ready"
        late = s.created_time + timedelta(hours=3, minutes=50)
        imagebrowse.touch(s, late)
        self.assertEqual(s.expires_at, s.created_time + timedelta(hours=4))
        early = s.created_time + timedelta(minutes=5)
        imagebrowse.touch(s, early)
        self.assertEqual(s.expires_at, early + timedelta(minutes=30))
        self.assertEqual(imagebrowse.seconds_left(s, early), 30 * 60)

    def test_expired_session_tells_the_runner_to_end_and_fails_waiting_requests(self):
        s = self.make()
        s.status = "ready"
        s.last_used_at = timezone.now() - timedelta(minutes=31)
        s.save()
        br = BrowseRequest.objects.create(
            backend=s.backend, agent_id="SRC", op="ils", snapshot_id=SNAP, path="/", image_session=s
        )
        doc = imagebrowse.poll_doc(s)
        self.assertTrue(doc["end"])
        s.refresh_from_db(); br.refresh_from_db()
        self.assertEqual(s.status, "expired")
        self.assertEqual(br.status, "error")

    def test_cancelled_session_ends_the_runner_and_the_dispatch_stops(self):
        s = self.make()
        s.status = "mounting"
        s.save()
        self.assertTrue(imagebrowse.cancel_session(s))
        s.refresh_from_db()
        self.assertEqual((s.status, s.cancel_requested), ("cancelled", True))
        self.assertTrue(imagebrowse.poll_doc(s)["end"])
        self.assertFalse(imagebrowse.cancel_session(s))      # already closed
        self.assertIsNone(imagebrowse.find_active_session(s.backend_id, "SRC", SNAP, IMG))

    def test_active_session_is_reused(self):
        s = self.make()
        self.assertEqual(imagebrowse.find_active_session(s.backend_id, "SRC", SNAP, IMG).id, s.id)
        self.assertIsNone(imagebrowse.find_active_session(s.backend_id, "SRC", SNAP, "/other.img"))


class ExtractSnapshotTests(TestCase):
    def test_runner_tags_and_hosts_the_extract_snapshot(self):
        text = RUNNER.read_text()
        self.assertIn("backup --json --host rmm-extract --tag rmm-extract", text)
        self.assertNotIn("--tag rmm-backup", text.split("do_extract()")[1].split("do_forget()")[0])
        self.assertEqual(imagebrowse.EXTRACT_TAG, "rmm-extract")

    def test_extract_runs_restic_with_the_tag_and_leaves_no_staging_folder(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            mnt, scratch, w = t / "fs", t / "scratch", t / "w"
            (mnt / "docs").mkdir(parents=True)
            (mnt / "docs" / "a.txt").write_text("hello")
            os.symlink("/etc/passwd", mnt / "docs" / "link")
            scratch.mkdir(); w.mkdir()
            calls = t / "calls.log"
            script = textwrap.dedent(
                f"""
                WHOLE=1; PART_NAMES=(fs); PART_MNT=("{mnt}"); PART_FS=(ext4); W="{w}"; SCRATCH="{scratch}"
                LOG=/dev/null; J_MIN_FREE_PCT=1
                post_json() {{ echo "POST $1" >> "{calls}"; }}
                r() {{ echo "R $*" >> "{calls}"; find "{scratch}/rmm-extract" -type f -o -type l | sort >> "{calls}"
                      echo '{{"message_type":"summary","snapshot_id":"{EXTRACT}"}}'; }}
                do_extract 7 "/docs"
                ls "{scratch}/rmm-extract" 2>/dev/null | wc -l >> "{calls}"
                """
            )
            self.assertEqual(bash(script).returncode, 0)
            log = calls.read_text()
            self.assertIn("R backup --json --host rmm-extract --tag rmm-extract --tag restore-7 -- ", log)
            self.assertIn(f"{scratch}/rmm-extract/r7/docs/a.txt", log)
            self.assertIn(f"{scratch}/rmm-extract/r7/docs/link", log)     # copied as a link, never followed
            self.assertIn(f'"snapshot_id":"{EXTRACT}"', log)
            self.assertEqual(log.strip().splitlines()[-1], "0")           # staging folder gone after the backup

    def test_extract_refuses_a_path_outside_the_image(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "fs").mkdir()
            os.symlink("/etc", t / "fs" / "out")
            calls = t / "calls.log"
            (t / "scratch").mkdir(); (t / "w").mkdir()
            script = textwrap.dedent(
                f"""
                WHOLE=1; PART_NAMES=(fs); PART_MNT=("{t}/fs"); PART_FS=(ext4); W="{t}/w"; SCRATCH="{t}/scratch"; LOG=/dev/null
                post_json() {{ echo "POST $1" >> "{calls}"; }}
                r() {{ echo "R $*" >> "{calls}"; }}
                do_extract 8 "/out/passwd"
                """
            )
            bash(script)
            log = calls.read_text()
            self.assertIn('"ok":false', log)
            self.assertNotIn("R backup", log)

    def test_forget_only_touches_extract_snapshots(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            calls = t / "calls.log"
            (t / "w").mkdir()
            script = textwrap.dedent(
                f"""
                W="{t}/w"; LOG=/dev/null
                post_json() {{ :; }}
                r() {{
                  case "$1" in
                    snapshots) if [ "$SNAPKIND" = extract ]; then echo '[{{"hostname":"rmm-extract","tags":["rmm-extract"]}}]';
                               else echo '[{{"hostname":"srv","tags":["rmm-backup","image"]}}]'; fi ;;
                    *) echo "R $*" >> "{calls}" ;;
                  esac
                }}
                SNAPKIND=backup;  do_forget 1 {SNAP}
                SNAPKIND=extract; do_forget 2 {EXTRACT}
                """
            )
            bash(script)
            self.assertEqual(calls.read_text().strip(), f"R forget {EXTRACT}")

    def test_backup_retention_only_matches_rmm_backup_snapshots(self):
        runners = Path(logic.RUNNER_DIR)
        lin = (runners / "linux.sh").read_text()
        self.assertIn('FORGET=(forget --host "$J_HOST" --tag rmm-backup --keep-daily', lin)
        self.assertIn("forget --host rmm-extract --tag rmm-extract --keep-within 2d", lin)
        win = (runners / "windows.ps1").read_text()
        self.assertIn("'forget', '--host', $J.host, '--tag', 'rmm-backup', '--keep-daily'", win)
        self.assertIn("'forget', '--host', 'rmm-extract', '--tag', 'rmm-extract', '--keep-within', '2d'", win)
        for f in runners.iterdir():                      # no other forget anywhere without a tag
            for line in f.read_text().splitlines():
                if " forget " in line + " " and "--tag" not in line and not line.lstrip().startswith("#") and f.name != "proxmox-imount.sh":
                    self.fail(f"untagged forget in {f.name}: {line.strip()}")

    def test_restore_document_reads_the_source_repo_and_the_extract_snapshot(self):
        host = ValidationHost.objects.create(
            name="pve", agent_id="PVE1", node="n", storage="s", bridge="vmbr9", cidr="10.99.0.0/24", gateway="10.99.0.1",
            scratch_dir="/var/lib/rmmv-scratch",
        )
        b = StorageBackend.objects.create(name="b", provider="s3")
        BackupRepoKey.objects.create(backend=b, agent_id="SRC", host="src", repo_path="c/src", password_enc=encrypt("PASSWORD123"))
        s = imagebrowse.new_session(backend=b, source_agent_id="SRC", snapshot_id=SNAP, image_path=IMG, host=host, user="t")
        job = RestoreJob.objects.create(
            backend=b, agent_id="TGT", host="tgt", snapshot_id=SNAP, kind="imagefiles", paths=["/p1/etc", "/p2/Users/x"],
            target_path="/var/tmp/rmm-restore/1", image_session=s, extract_snapshot_id=EXTRACT, status="pending",
        )
        doc = logic.read_document(job, SimpleNamespace(agent_id="TGT", hostname="tgt", plat="linux"))
        self.assertEqual(doc["snapshot_id"], EXTRACT)
        self.assertEqual(doc["kind"], "files")
        self.assertFalse(doc["overwrite"])
        self.assertEqual(doc["repo_path"], "c/src")
        self.assertEqual(
            doc["paths"], [f"/var/lib/rmmv-scratch/rmm-extract/r{job.id}/p1/etc", f"/var/lib/rmmv-scratch/rmm-extract/r{job.id}/p2/Users/x"]
        )
        job.extract_snapshot_id = ""
        self.assertIsNone(logic.read_document(job, SimpleNamespace(agent_id="TGT", hostname="tgt", plat="linux")))

    def test_imagefiles_restore_rules(self):
        host = ValidationHost.objects.create(
            name="pve", agent_id="PVE1", node="n", storage="s", bridge="vmbr9", cidr="10.99.0.0/24", gateway="10.99.0.1"
        )
        b = StorageBackend.objects.create(name="b", provider="s3")
        s = imagebrowse.new_session(backend=b, source_agent_id="SRC", snapshot_id=SNAP, image_path=IMG, host=host, user="t")
        kw = dict(session=s, backend=b, image_path=IMG, paths=["/etc/hosts"], target_path="", overwrite=False,
                  hostname="tgt", os_="linux", listed_paths={"/etc/hosts", "/etc"})

        def refused(**over):
            with self.assertRaises(logic.RestoreValidationError):
                imagebrowse.validate_imagefiles_restore(**{**kw, **over})

        refused()                                                  # session not ready
        s.status = "ready"
        out = imagebrowse.validate_imagefiles_restore(**kw)
        self.assertEqual((out["kind"], out["overwrite"]), ("imagefiles", False))
        refused(image_path="/other.img")                           # image_path of another snapshot's image
        refused(overwrite=True)
        refused(paths=["/etc/shadow"])                             # never listed
        refused(paths=["/"])
        refused(paths=["/etc/../x"])


class SpaceCheckTests(TestCase):
    GIB = 1 << 30

    def verdict(self, size, avail, pct, total, quota, used):
        r = bash(f"space_verdict {size} {avail} {pct} {total} {quota} {used}")
        return r.returncode, r.stdout.strip()

    def test_fits(self):
        rc, out = self.verdict(10 * self.GIB, 100 * self.GIB, 25, 200 * self.GIB, 200, 0)
        self.assertEqual((rc, out), (0, f"ok {-(-10 * self.GIB * 11 // 10)}"))

    def test_refused_by_free_space_reserve(self):
        rc, out = self.verdict(10 * self.GIB, 60 * self.GIB, 25, 200 * self.GIB, 200, 0)   # 60 - 50 reserve = 10 < 11
        self.assertEqual(rc, 1)
        self.assertIn("free after keeping 25%", out)

    def test_refused_by_quota_counting_active_work(self):
        rc, out = self.verdict(10 * self.GIB, 900 * self.GIB, 25, 2000 * self.GIB, 100, 95 * self.GIB)
        self.assertEqual(rc, 1)
        self.assertIn("scratch quota 100 GB", out)


class CleanupTests(TestCase):
    """A cancelled / timed-out / failed session leaves no loop device, nbd device, mount or temp file."""

    def test_cleanup_detaches_unmounts_and_deletes(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            stubs = t / "bin"
            stubs.mkdir()
            calls = t / "calls.log"
            for name in ("losetup", "umount", "qemu-nbd"):
                p = stubs / name
                p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n')
                p.chmod(0o755)
            tmpd = t / "scratch" / "imount-abc"
            (tmpd / "m" / "p1").mkdir(parents=True)
            (tmpd / "image").write_text("x" * 100)
            script = textwrap.dedent(
                f"""
                TMPD="{tmpd}"; IMG="{tmpd}/image"; LOOP=/dev/loop7; NBD=/dev/nbd3; MROOT="{tmpd}/m"
                MOUNTED=("{tmpd}/m/p1" "{tmpd}/m/p2")
                session_cleanup
                session_cleanup   # twice (EXIT after a trapped signal) is harmless
                echo "loop=[$LOOP] nbd=[$NBD] img=[$IMG] tmpd=[$TMPD] mounted=${{#MOUNTED[@]}}"
                """
            )
            r = bash(script, path_prefix=str(stubs))
            self.assertEqual(r.returncode, 0, r.stderr)
            log = calls.read_text().splitlines()
            self.assertEqual(log.count("losetup -d /dev/loop7"), 1)
            self.assertEqual(log.count("qemu-nbd -d /dev/nbd3"), 1)
            self.assertEqual([x for x in log if x.startswith("umount")][:2], [f"umount {tmpd}/m/p2", f"umount {tmpd}/m/p1"])  # reverse order
            self.assertFalse(tmpd.exists())
            self.assertIn("loop=[] nbd=[] img=[] tmpd=[] mounted=0", r.stdout)

    def test_cleanup_is_the_exit_trap_and_runs_on_every_ending(self):
        text = RUNNER.read_text()
        self.assertIn("trap on_exit EXIT", text)
        self.assertIn("trap 'exit 143' TERM INT HUP", text)
        self.assertIn("session_cleanup", text.split("on_exit() {")[1].split("# ----")[0])
        # the cancel poller sends TERM to the main shell: on_exit -> session_cleanup, and the status becomes cancelled
        self.assertIn('kill -TERM "$MAIN_PID"', text)
        self.assertIn("RESULT_STATUS=cancelled", text.split("on_exit() {")[1])

    def test_everything_is_read_only_and_never_executed(self):
        text = RUNNER.read_text()
        self.assertIn("losetup -r -fP --show", text)
        self.assertIn("qemu-nbd -r -f vhdx", text)
        self.assertIn("unshare -m --propagation private", text)
        for needle in ("ro,noload,nodev,nosuid,noexec", "ro,norecovery,nouuid,nodev,nosuid,noexec", "ntfs-3g -o ro,nodev,nosuid,noexec", "ntfs3 -o ro,nodev,nosuid,noexec"):
            self.assertIn(needle, text)
        self.assertIn("conv=sparse", text)
        self.assertNotRegex(text, r"(?m)^\s*(source|\.)\s+[\"$]*\$?(real|MROOT|PART_MNT|mp)\b")
        self.assertNotIn("chroot", text)


class DeviceListingTests(TestCase):
    def test_unsupported_or_encrypted_partitions_are_not_mounted(self):
        script = textwrap.dedent(
            """
            LOG=/dev/null; MROOT=$(mktemp -d); MOUNTED=()
            for fs in crypto_LUKS LVM2_member bitlocker swap ""; do
              NOTE=""; if mount_one /dev/null "$fs" x; then echo "MOUNTED $fs"; else echo "NOT $fs: $NOTE"; fi
            done
            rmdir "$MROOT"/x "$MROOT" 2>/dev/null
            """
        )
        out = bash(script).stdout.splitlines()
        self.assertTrue(all(l.startswith("NOT") for l in out), out)
        self.assertIn("not browsable", out[0])
        self.assertIn("not browsable", out[1])
