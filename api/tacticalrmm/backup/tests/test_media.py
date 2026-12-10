"""Optional backup of removable media and network shares (off by default).

Exercised for real: the three modes' validation, the override merge, the job document keys, the scan plumbing (token, document,
report) at logic/view level, and BOTH runners' enumeration + selection + exclusion + result code, extracted from linux.sh (bash,
fixture /proc/mounts) and windows.ps1 (PowerShell via pwsh or the powershell image, fixture Win32_LogicalDisk / Get-SmbMapping objects).
NOT exercised: a real USB stick, a real SMB / NFS share, a Windows host (Win32_LogicalDisk, Get-SmbMapping, VSS), restic reading or
writing media, the TRMM dispatch itself. The "media pass is not VSS" rule is checked on the runner text, not run.

    python manage.py test backup.tests.test_media
"""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import SkipTest, mock

from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError

from backup import logic, serializers, views
from backup.models import BackupPolicy, BackupPolicyHostOverride, BackupRun, MediaScan, StorageBackend
from backup.serializers import BackupPolicyHostOverrideSerializer, BackupPolicySerializer

RUN = Path(logic.RUNNER_DIR)
SH = (RUN / "linux.sh").read_text()
PS = (RUN / "windows.ps1").read_text()
USB = {"kind": "removable", "path": "E:\\", "label": "USB STICK", "fs": "FAT32", "size": 8_000_000_000}
SHARE = {"kind": "network", "path": "\\\\srv\\share", "label": "", "fs": "SMB", "size": None}


def block(text):
    return text[text.index("# >>> media-enum"):text.index("# <<< media-enum")]


def policy(**kw):
    kw.setdefault("name", "j")
    kw.setdefault("windows_paths", ["C:\\Data"])
    kw.setdefault("paths", ["/etc"])
    return BackupPolicy.objects.create(**kw)


# ---------------------------------------------------------------- validation
class ValidationTests(TestCase):
    def validate(self, **data):
        backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        base = {"backend": backend, "paths": ["/etc"], "windows_paths": ["C:\\Data"], "consistency": "none"}
        base.update(data)
        with mock.patch("backup.serializers._check_client"):
            return BackupPolicySerializer(context={"request": None}).validate(base)

    def test_default_is_off(self):
        j = policy()
        self.assertEqual((j.include_media, j.media_paths), ("none", []))

    def test_none_ignores_and_blanks_the_list(self):
        d = self.validate(include_media="none", media_paths=[USB])
        self.assertEqual((d["include_media"], d["media_paths"]), ("none", []))

    def test_all_needs_no_selection_and_blanks_the_list(self):
        d = self.validate(include_media="all", media_paths=[USB])
        self.assertEqual((d["include_media"], d["media_paths"]), ("all", []))
        d = self.validate(include_media="all")
        self.assertEqual(d["media_paths"], [])

    def test_selected_requires_a_non_empty_list(self):
        for bad in ([], None):
            with self.assertRaises(ValidationError) as cm:
                self.validate(include_media="selected", media_paths=bad)
            self.assertIn("media_paths", cm.exception.detail)
        d = self.validate(include_media="selected", media_paths=[USB, SHARE])
        self.assertEqual([e["path"] for e in d["media_paths"]], ["E:\\", "\\\\srv\\share"])

    def test_empty_path_is_rejected(self):
        for bad in ({"kind": "removable", "path": ""}, {"kind": "removable", "path": "   "}, {"kind": "removable"}, "E:\\"):
            with self.assertRaises(ValidationError):
                self.validate(include_media="selected", media_paths=[USB, bad])

    def test_unknown_mode_and_kind_are_rejected_but_kinds_are_not_tied_to_the_os(self):
        with self.assertRaises(ValidationError):
            self.validate(include_media="everything")
        with self.assertRaises(ValidationError):
            self.validate(include_media="selected", media_paths=[{"kind": "cdrom", "path": "/x"}])
        # Linux and Windows hosts share one job: a Windows path in a Linux-only job is not this layer's business
        d = self.validate(os_target="linux", include_media="selected", media_paths=[{"kind": "fixed", "path": "D:\\"}])
        self.assertEqual(d["media_paths"][0]["kind"], "fixed")

    def test_duplicates_collapse(self):
        d = self.validate(include_media="selected", media_paths=[USB, dict(USB, path="e:\\")])
        self.assertEqual(len(d["media_paths"]), 1)

    def test_override_serializer_rules(self):
        def v(**data):
            s = BackupPolicyHostOverrideSerializer(data=data, partial=True)
            s.is_valid(raise_exception=True)
            return s.validated_data

        self.assertEqual(v(include_media=None, media_paths=[USB])["media_paths"], [])     # inherit: no list of its own
        self.assertEqual(v(include_media="all", media_paths=[USB])["media_paths"], [])
        self.assertEqual(v(include_media="selected", media_paths=[USB])["media_paths"][0]["path"], "E:\\")
        with self.assertRaises(ValidationError):
            v(include_media="selected", media_paths=[])
        with self.assertRaises(ValidationError):
            v(include_media="selected", media_paths=[{"kind": "network", "path": ""}])


# ---------------------------------------------------------------- effective settings
class EffectiveTests(TestCase):
    def eff(self, job_kw, os_="windows", **ov):
        job = policy(**job_kw)
        probe = BackupPolicyHostOverride(policy=job, agent_id="A1", **ov) if ov else None
        return logic.effective_settings(job, "A1", os_=os_, override=probe)

    def test_default_and_job_value(self):
        self.assertEqual(self.eff({})["include_media"], "none")
        e = self.eff({"include_media": "selected", "media_paths": [USB]})
        self.assertEqual((e["include_media"], e["media_paths"]), ("selected", [USB]))

    def test_null_override_inherits_mode_and_list(self):
        e = self.eff({"include_media": "selected", "media_paths": [USB]}, include_media=None, media_paths=[SHARE])
        self.assertEqual((e["include_media"], e["media_paths"]), ("selected", [USB]))

    def test_non_null_override_wins_and_brings_its_own_list(self):
        job = {"include_media": "selected", "media_paths": [USB]}
        e = self.eff(job, include_media="all")
        self.assertEqual((e["include_media"], e["media_paths"]), ("all", []))
        e = self.eff(job, include_media="selected", media_paths=[SHARE])
        self.assertEqual(e["media_paths"], [SHARE])
        e = self.eff({"include_media": "all"}, include_media="none")
        self.assertEqual(e["include_media"], "none")

    def test_all_ignores_a_stored_list(self):
        e = self.eff({"include_media": "all", "media_paths": [USB]})
        self.assertEqual(e["media_paths"], [])

    def test_selected_without_a_list_is_refused(self):
        with self.assertRaises(logic.EffectiveSettingsError):
            self.eff({"include_media": "selected", "media_paths": []})

    def test_linux_hosts_get_it_too(self):
        e = self.eff({"include_media": "all"}, os_="linux")
        self.assertEqual(e["include_media"], "all")

    def test_job_document_keys(self):
        job = policy(include_media="selected", media_paths=[USB])
        backend = StorageBackend.objects.create(name="b", provider="s3", share="bkt")
        job.backend = backend
        job.save()
        run = BackupRun.objects.create(host="h", agent_id="A1", backend=backend, policy=job)
        agent = SimpleNamespace(agent_id="A1", hostname="h", plat="windows")
        with mock.patch.object(logic, "repo_key_for", return_value=SimpleNamespace(repo_path="x", password="p")):
            doc = logic.job_document(run, agent)
        self.assertEqual(doc["rmm_backup_include_media"], "selected")
        self.assertEqual(json.loads(doc["rmm_backup_media_paths"]), [USB])
        env = views._env_doc(doc)
        import base64
        keys = {l.split("=", 1)[0]: base64.b64decode(l.split("=", 1)[1]).decode() for l in env.splitlines()}
        self.assertEqual(keys["RMM_BACKUP_INCLUDE_MEDIA"], "selected")       # the shell reads it as J_RMM_BACKUP_INCLUDE_MEDIA
        self.assertEqual(json.loads(keys["RMM_BACKUP_MEDIA_PATHS"]), [USB])


# ---------------------------------------------------------------- scan plumbing (same shape as BrowseRequest)
class ScanTests(SimpleTestCase):
    def test_results_are_reduced_to_the_contract(self):
        raw = [
            {"kind": "removable", "path": "E:\\", "label": "USB", "fs": "FAT32", "size": 5, "free": 2, "evil": "x"},
            {"kind": "removable", "path": "e:\\"},                 # duplicate
            {"kind": "cdrom", "path": "F:\\"},                     # unknown kind
            {"kind": "network", "path": ""},                       # empty path
            {"kind": "network", "path": "\\\\srv\\share", "size": "big", "free": -1},
            "junk",
        ]
        out = logic.clean_media_results(raw)
        self.assertEqual([e["path"] for e in out], ["E:\\", "\\\\srv\\share"])
        self.assertNotIn("evil", out[0])
        self.assertEqual((out[1]["size"], out[1]["free"]), (None, None))
        self.assertEqual(logic.clean_media_results("nope"), [])

    def test_document_has_no_repository_or_password(self):
        scan = SimpleNamespace(id=7)
        doc = logic.media_scan_document(scan, SimpleNamespace(hostname="h", plat="linux"))
        self.assertEqual(doc, {"run_id": 7, "host": "h", "os": "linux", "mode": "media", "job": "media scan"})

    def test_report_sets_results_and_closes_the_token(self):
        scan = mock.Mock(status="dispatched", spec=MediaScan)
        with mock.patch.object(logic, "finish_media_scan") as fin:
            r = views.AgentReport()._post_media(scan, {"phase": "done", "status": "ok", "media": [USB]})
            fin.assert_called_once_with(scan, "done", results=[USB])
            self.assertEqual(r.status_code, 200)
        with mock.patch.object(logic, "finish_media_scan") as fin:
            views.AgentReport()._post_media(scan, {"phase": "done", "status": "error", "message": "boom"})
            fin.assert_called_once_with(scan, "error", "boom")
        done = mock.Mock(status="done", spec=MediaScan)
        self.assertEqual(views.AgentReport()._post_media(done, {"phase": "done", "status": "ok", "media": []}).status_code, 409)

    def test_dispatch_uses_the_media_mode_and_offline_is_not_queued(self):
        scan = mock.Mock(spec=MediaScan)
        agent = mock.Mock(agent_id="A1", plat="windows", status="online")
        with mock.patch.object(logic, "runner_script", return_value=SimpleNamespace(pk=3)), \
                mock.patch.object(logic, "api_base_url", return_value="https://api"), \
                mock.patch.object(logic, "dispatch_allowed", return_value=True):
            self.assertTrue(logic.dispatch_media_scan(scan, agent))
            env = agent.run_script.call_args.kwargs["env_vars"]
            self.assertIn("RMM_BACKUP_MODE=media", env)
            self.assertTrue(any(e.startswith("RMM_BACKUP_TOKEN=") for e in env))
            agent.status = "offline"
            with mock.patch.object(logic, "finish_media_scan") as fin:
                self.assertFalse(logic.dispatch_media_scan(scan, agent))
                self.assertEqual(fin.call_args.args[1], "expired")


# ---------------------------------------------------------------- Linux runner (bash)
MOUNTS = """sysfs /sys sysfs rw 0 0
proc /proc proc rw 0 0
/dev/nvme0n1p2 / ext4 rw 0 0
/dev/nvme0n1p1 /boot/efi vfat rw 0 0
tmpfs /run tmpfs rw 0 0
tmpfs /run/user/1000 tmpfs rw 0 0
devtmpfs /dev devtmpfs rw 0 0
/dev/sdb1 /run/media/chris/USB\\040STICK vfat rw 0 0
/dev/loop3 /snap/core/1 squashfs ro 0 0
/dev/loop4 /mnt/loopy ext4 rw 0 0
//srv/share /mnt/nas cifs rw,vers=3 0 0
srv:/export /mnt/nfs nfs4 rw 0 0
/dev/sdc1 /media/ext ext4 rw 0 0
"""


def bash(script):
    if not shutil.which("bash"):
        raise SkipTest("no bash")
    with tempfile.TemporaryDirectory() as d:
        mounts = Path(d, "mounts"); mounts.write_text(MOUNTS)
        labels = Path(d, "labels"); labels.mkdir()
        Path(d, "sdb1").write_text("")
        (labels / "USB\\x20STICK").symlink_to(Path(d, "sdb1"))
        # fixture devices: /dev/sdb1 in the mounts file stands for <d>/sdb1 for the label lookup
        Path(mounts).write_text(MOUNTS.replace("/dev/sdb1", str(Path(d, "sdb1"))))
        pre = f"""
BASE=/var/lib/rmm-backup; LOGLINES=(); WARNS=(); SKIPS=()
log() {{ LOGLINES+=("$*"); echo "LOG $*"; }}
num() {{ case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }}
json_str() {{ local s=${{1//\\\\/\\\\\\\\}}; s=${{s//\\"/\\\\\\"}}; printf '"%s"' "$s"; }}
warn_add() {{ WARNS+=("$1"); }}
skip_add() {{ SKIPS+=("$1"); echo "SKIP $1"; }}
export RMM_BACKUP_TEST_MOUNTS={mounts} RMM_BACKUP_TEST_LABELS={labels} RMM_BACKUP_TEST_NOBLOCKCHECK=1
{block(SH)}
"""
        r = subprocess.run(["bash", "-c", pre + script], capture_output=True, text=True, timeout=60)
        if r.returncode != 0 and not r.stdout:
            raise AssertionError(r.stderr)
        return r.stdout, d


class LinuxEnumerationTests(SimpleTestCase):
    def enum(self):
        out, d = bash("media_json")
        return json.loads(out), d

    def test_usb_and_shares_are_found_and_system_mounts_never(self):
        vols, d = self.enum()
        by = {v["path"]: v for v in vols}
        usb = by["/run/media/chris/USB STICK"]
        self.assertEqual((usb["kind"], usb["fs"], usb["label"]), ("removable", "vfat", "USB STICK"))
        self.assertEqual(by["/mnt/nas"]["kind"], "network")
        self.assertEqual((by["/mnt/nas"]["fs"], by["/mnt/nas"]["device"]), ("cifs", "//srv/share"))
        self.assertEqual(by["/mnt/nfs"]["fs"], "nfs4")
        self.assertEqual(by["/media/ext"]["kind"], "removable")
        for bad in ("/", "/boot/efi", "/proc", "/sys", "/dev", "/run", "/run/user/1000", "/snap/core/1", "/mnt/loopy"):
            self.assertNotIn(bad, by, bad)
        for v in vols:
            self.assertFalse(re.match(r"^/(proc|sys|dev)(/|$)", v["path"]), v["path"])
            self.assertTrue(set(v) >= {"kind", "path", "device", "fs", "size", "free", "label"})

    def test_all_mode_picks_up_everything_enumerated_and_needs_no_list(self):
        out, _ = bash('media_select all "[]"; printf "%s\\n" "${MEDIA_INCL[@]}" | tr "\\001" "|"')
        got = [l.split("|")[1] for l in out.splitlines() if "|" in l]
        self.assertEqual(sorted(got), sorted(["/run/media/chris/USB STICK", "/mnt/nas", "/mnt/nfs", "/media/ext"]))
        self.assertIn("media to read:", out)
        self.assertIn("in 4 volume(s)", out)

    def test_all_mode_skips_the_runner_folders_and_the_repository(self):
        out, _ = bash('RESTIC_REPOSITORY=/mnt/nas; media_select all "[]"; printf "%s\\n" "${MEDIA_INCL[@]}" | tr "\\001" "|"')
        self.assertNotIn("|/mnt/nas|", out)
        self.assertIn("it is the backup repository", out)

    def test_selected_skips_an_absent_medium_with_one_line_and_does_not_fail(self):
        sel = json.dumps([{"kind": "removable", "path": "/run/media/chris/USB STICK"}, {"kind": "removable", "path": "/media/gone", "label": "OLD"},
                          {"kind": "network", "path": "//srv/share"}])
        out, _ = bash(f"media_select selected '{sel}'; echo rc=$?; printf '%s\\n' \"${{MEDIA_INCL[@]}}\" | tr '\\001' '|'")
        self.assertIn("rc=0", out)
        self.assertEqual(out.count("/media/gone"), 2)                       # one LOG line + the skip_add record
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("LOG") and "/media/gone" in l]), 1)
        self.assertIn("LOG media: /media/gone [OLD] is not connected right now: skipped", out)
        got = [l.split("|")[1] for l in out.splitlines() if "|" in l]
        self.assertEqual(sorted(got), ["/mnt/nas", "/run/media/chris/USB STICK"])    # network matched by its device

    def test_selected_fixed_goes_to_the_ordinary_pass(self):
        sel = json.dumps([{"kind": "fixed", "path": "/data"}])
        out, _ = bash(f"media_select selected '{sel}'; echo FIXED=${{MEDIA_FIXED[*]}} INCL=${{#MEDIA_INCL[@]}}")
        self.assertIn("FIXED=/data INCL=0", out)

    def test_bad_selection_json_is_reported_not_crashed(self):
        out, _ = bash("media_select selected 'not json'; echo rc=$?")
        self.assertIn("rc=1", out)

    def test_selected_media_never_match_an_exclusion(self):
        script = "J_EXCLUDES=$'/mnt\\n/run\\n/run/media\\n*\\n*.tmp\\n/mnt/nas/junk\\n/home'; RESTIC_REPOSITORY=/mnt/nas/restic; media_excludes /run/media/chris/USB /mnt/nas"
        out, _ = bash(script)
        lines = out.splitlines()
        for must_go in ("/mnt", "/run", "/run/media", "*"):
            self.assertNotIn(must_go, lines, must_go)
        for stays in ("/proc", "/sys", "/dev", "*.tmp", "/mnt/nas/junk", "/home", "/mnt/nas/restic"):
            self.assertIn(stays, lines, stays)

    def test_media_pass_failure_makes_the_run_warn_not_ok(self):
        out, _ = bash('STATUS=ok; MSG="snapshot abcd1234"; media_result 1 "restic exit 1, see log"; echo "$STATUS|$MSG|${WARNS[*]}"')
        self.assertIn("warn|snapshot abcd1234; media backup failed: restic exit 1, see log|media backup failed: restic exit 1, see log", out)
        out, _ = bash('STATUS=ok; MSG=m; media_result 0; echo "$STATUS|$MSG"; media_result 3; echo "$STATUS"')
        self.assertIn("ok|m\nwarn", out)
        out, _ = bash('STATUS=error; MSG=m; media_result 2 "x"; echo "$STATUS"')   # never softens or hardens an existing error
        self.assertIn("error", out)

    def test_media_pass_is_live_not_snapshotted_and_tagged(self):
        m = re.search(r"media pass \(a second, live restic run\).*?\nfi\n", SH, re.S)
        self.assertTrue(m)
        body = m.group(0)
        self.assertIn("--tag media", body)
        self.assertIn('--tag "run-$J_RUN_ID"', body)
        self.assertNotIn("snapshot_backend", body)
        self.assertNotIn("unshare", body)
        self.assertNotIn("--files-from \"$BASE/work/paths\"", body)    # never the ordinary path list
        self.assertIn("media_result", body)

    def test_none_mode_adds_nothing_and_ordinary_discovery_skips_media(self):
        self.assertIn('none) ;;', SH)
        self.assertIn("media_seen", SH)
        self.assertEqual(subprocess.run(["bash", "-n", str(RUN / "linux.sh")]).returncode, 0)


# ---------------------------------------------------------------- Windows runner (PowerShell)
def run_ps(script):
    eng = shutil.which("pwsh") or shutil.which("podman") or shutil.which("docker")
    if not eng:
        raise SkipTest("no PowerShell")
    if Path(eng).name == "pwsh":
        r = subprocess.run([eng, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=180)
    else:
        r = subprocess.run([eng, "run", "--rm", "mcr.microsoft.com/powershell", "pwsh", "-NoProfile", "-Command", script],
                           capture_output=True, text=True, timeout=300)
    if r.returncode != 0 and not r.stdout.strip():
        raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
    return r.stdout


PS_PRE = r"""
$ErrorActionPreference = 'Stop'
function Log($m) { }
function Json-Str([string]$v) { return (ConvertTo-Json -InputObject ([string]$v) -Compress) }
function D($id, $type, $name, $fs, $size, $free, $prov) { [pscustomobject]@{ DeviceID = $id; DriveType = $type; VolumeName = $name; FileSystem = $fs; Size = $size; FreeSpace = $free; ProviderName = $prov } }
function S($local, $remote, $status) { [pscustomobject]@{ LocalPath = $local; RemotePath = $remote; Status = $status } }
$disks = @(
  (D 'A:' 2 '' $null $null $null $null),
  (D 'C:' 3 'OS' 'NTFS' 500000000000 100000000000 $null),
  (D 'D:' 5 'DVD' 'CDFS' 1 0 $null),
  (D 'E:' 2 'USB STICK' 'FAT32' 8000000000 3000000000 $null),
  (D 'G:' 3 'DATA' 'NTFS' 900000000000 1 $null),
  (D 'Z:' 4 'share' 'NTFS' 2000000000000 1000000000000 '\\srv\share')
)
$smb = @( (S 'Z:' '\\srv\share' 'OK'), (S '' '\\nas\backup' 'OK'), (S '' '\\nas\old' 'Unavailable') )
"""


class WindowsMediaTests(SimpleTestCase):
    def run_block(self, tail):
        out = run_ps(PS_PRE + block(PS) + tail)
        return out.strip().splitlines()

    def test_enumeration_fixture_fat32_usb_and_smb_share(self):
        lines = self.run_block("$v = @(ConvertTo-MediaVolumes $disks $smb); ConvertTo-MediaJson $v")
        vols = json.loads(lines[-1])
        by = {v["path"]: v for v in vols}
        self.assertEqual(set(by), {"C:\\", "E:\\", "G:\\", "Z:\\", "\\\\nas\\backup"})   # empty A:, the DVD and the dead \\nas\old are not volumes
        usb = by["E:\\"]
        self.assertEqual((usb["kind"], usb["fs"], usb["label"], usb["size"], usb["free"]), ("removable", "FAT32", "USB STICK", 8000000000, 3000000000))
        self.assertEqual((by["Z:\\"]["kind"], by["Z:\\"]["device"]), ("network", "\\\\srv\\share"))
        self.assertEqual((by["\\\\nas\\backup"]["kind"], by["\\\\nas\\backup"]["fs"]), ("network", "SMB"))
        self.assertEqual(by["C:\\"]["kind"], "fixed")

    def test_all_mode_takes_every_removable_and_network_volume_and_no_fixed_one(self):
        lines = self.run_block("$v = @(ConvertTo-MediaVolumes $disks $smb); $r = Select-Media 'all' @() $v ''; ($r.Incl | ForEach-Object { $_.path }) -join ';'")
        self.assertEqual(sorted(lines[-1].split(";")), sorted(["E:\\", "Z:\\", "\\\\nas\\backup"]))

    def test_selected_matches_case_insensitively_by_label_and_skips_the_absent(self):
        sel = [{"kind": "removable", "path": "e:\\"}, {"kind": "removable", "path": "H:\\", "label": "usb stick"},
               {"kind": "network", "path": "\\\\NAS\\Backup"}, {"kind": "removable", "path": "X:\\", "label": "GONE"},
               {"kind": "fixed", "path": "G:\\"}]
        ps = ("$e = @('" + json.dumps(sel).replace("'", "''") + "' | ConvertFrom-Json); "
              "$v = @(ConvertTo-MediaVolumes $disks $smb); $r = Select-Media 'selected' $e $v ''; "
              "'INCL=' + (($r.Incl | ForEach-Object { $_.path }) -join ';'); 'FIXED=' + ($r.Fixed -join ';'); 'MISSING=' + ($r.Missing -join ';'); $r.Notes")
        out = self.run_block(ps)
        d = {l.split("=", 1)[0]: l.split("=", 1)[1] for l in out if l.startswith(("INCL=", "FIXED=", "MISSING="))}
        self.assertEqual(d["INCL"], "E:\\;\\\\nas\\backup")                # E: once (path and label both hit it), the share by UNC
        self.assertEqual(d["FIXED"], "G:\\")
        self.assertEqual(d["MISSING"], "X:\\")
        notes = [l for l in out if l.startswith("media:")]
        self.assertEqual(len([n for n in notes if "X:\\" in n and "not connected" in n]), 1)

    def test_ambiguous_label_is_not_guessed(self):
        ps = ("$v = @(@{ kind='removable'; path='E:\\'; device=''; label='BK'; fs='FAT32'; size=1; free=1 }, @{ kind='removable'; path='F:\\'; device=''; label='BK'; fs='FAT32'; size=1; free=1 }); "
              "$r = Select-Media 'selected' @(@{ kind='removable'; path='H:\\'; label='BK' }) $v ''; 'N=' + @($r.Incl).Count + ' M=' + @($r.Missing).Count")
        self.assertEqual(self.run_block(ps)[-1], "N=0 M=1")

    def test_repository_volume_is_never_read_as_media(self):
        out = self.run_block("$v = @(ConvertTo-MediaVolumes $disks $smb); $r = Select-Media 'all' @() $v 'E:\\'; ($r.Incl | ForEach-Object { $_.path }) -join ';'")
        self.assertNotIn("E:\\", out[-1].split(";"))

    def test_selected_media_never_match_an_exclusion(self):
        ps = ("$x = Get-MediaExcludes @('E:\\', '\\\\srv\\share') @('C:\\RMMBackup\\work', 'E:\\', 'E:\\restic') @('E:\\', 'E:', '*', 'E:\\junk', '*.tmp', 'C:\\Windows'); $x -join '|'")
        got = self.run_block(ps)[-1].split("|")
        for gone in ("E:\\", "*"):
            self.assertNotIn(gone, got)
        for stays in ("pagefile.sys", "System Volume Information", "C:\\RMMBackup\\work", "E:\\restic", "E:\\junk", "*.tmp", "C:\\Windows"):
            self.assertIn(stays, got, stays)

    def test_media_pass_failure_makes_the_run_warn_not_ok(self):
        ps = ("$a = Get-MediaOutcome 'ok' 'snapshot abcd1234' 1 'boom'; $a.status + '|' + $a.msg; "
              "$b = Get-MediaOutcome 'ok' 'm' 0 ''; $b.status; $c = Get-MediaOutcome 'ok' 'm' 3 ''; $c.status; $d = Get-MediaOutcome 'error' 'm' 1 'x'; $d.status")
        out = self.run_block(ps)
        self.assertEqual(out[-4], "warn|snapshot abcd1234; media backup failed: boom")
        self.assertEqual(out[-3:], ["ok", "warn", "error"])

    def test_media_pass_has_no_vss_and_the_main_pass_still_has_it(self):
        m = re.search(r"if \(\$mediaFailed\) \{.*?# -{10,} system state", PS, re.S)
        self.assertTrue(m)
        body = re.sub(r"(?m)^\s*#.*$", "", m.group(0))   # the comments may name the flag
        self.assertNotIn("--use-fs-snapshot", body)
        self.assertIn("'--tag', 'media'", body)
        self.assertIn("'--tag', \"run-$($J.run_id)\"", body)
        self.assertIn("Get-JobTag", body)
        self.assertEqual(PS.count("'--use-fs-snapshot'"), 1)     # only the ordinary pass
        self.assertNotIn("$paths +=", body)                       # media are never added to the snapshotted path list
        self.assertEqual(PS.count("{{"), 0)

    def test_scan_mode_needs_no_repository(self):
        i = PS.index("if ($Mode -ceq 'media')")
        self.assertLess(i, PS.index("$env:RESTIC_PASSWORD = $J.repo_password"))
