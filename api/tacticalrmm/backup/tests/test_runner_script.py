"""Regression guard for the PowerShell runners (no Windows needed; uses pwsh or the powershell image).

Incident 2026-12-10: windows.ps1 defined `function R`, but `r` is the built-in alias of
Invoke-History and aliases win over functions, so `R @('cat','config')` died with
"Cannot convert 'System.Object[]' to the type 'System.String' required by parameter 'Id'".
The checks: no function named like an alias, and no positional argument to the job cmdlets
(a bare value binds to -Id).
"""

import shutil
import subprocess
from pathlib import Path
from unittest import SkipTest

from django.test import SimpleTestCase

RUN = Path(__file__).resolve().parent.parent / "runners"
CHECK = Path(__file__).resolve().parent / "runner_ast_check.ps1"
IMAGE = "mcr.microsoft.com/powershell"


def _pwsh(script: Path):
    root = RUN.parent
    if shutil.which("pwsh"):
        cmd = ["pwsh", "-NoProfile", "-File", str(CHECK), str(script)]
    else:
        eng = shutil.which("podman") or shutil.which("docker")
        if not eng:
            raise SkipTest("neither pwsh nor podman/docker available")
        cmd = [eng, "run", "--rm", "-v", f"{root}:/b:ro,Z", IMAGE, "pwsh", "-NoProfile", "-File",
               "/b/tests/runner_ast_check.ps1", "/b/runners/" + script.name]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0 and not r.stdout.strip():
        raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
    return [x for x in r.stdout.splitlines() if x.strip()]


class RunnerScriptAstTests(SimpleTestCase):
    def test_runners_parse_and_have_no_positional_job_args_or_shadowed_functions(self):
        scripts = sorted(RUN.glob("*.ps1"))
        self.assertTrue(scripts)
        for s in scripts:
            out = _pwsh(s)
            warns = [x for x in out if x.startswith("WARN ")]
            self.assertEqual([x for x in out if x not in warns], [], s.name)
            self.assertEqual(warns, [], s.name)   # a returning function must not leave a bare emitter statement behind

    def test_guard_flags_a_function_that_logs_and_returns(self):
        """The guard itself: the 2026 bug shape must be reported, the Note / Out-Null shapes must not."""
        import tempfile
        bad = (
            "function Log([string]$m) { Write-Output $m }\n"
            "function Note([string]$m) { Write-Host $m }\n"
            "function Bad { Log 'x'; return $false }\n"
            "function Good { Note 'x'; return [bool]$false }\n"
            "function Good2 { Log 'x' | Out-Null; return $false }\n"
            "if (Bad) { 'inconsistent' }\n"
        )
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "t.ps1").write_text(bad)
            eng = shutil.which("pwsh")
            if eng:
                cmd = [eng, "-NoProfile", "-File", str(CHECK), str(Path(d) / "t.ps1")]
            else:
                eng = shutil.which("podman") or shutil.which("docker")
                if not eng:
                    raise SkipTest("neither pwsh nor podman/docker available")
                cmd = [eng, "run", "--rm", "-v", f"{CHECK.parent}:/b:ro,Z", "-v", f"{d}:/t:ro,Z", IMAGE, "pwsh", "-NoProfile", "-File", "/b/runner_ast_check.ps1", "/t/t.ps1"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if r.returncode != 0 and not r.stdout.strip():
                raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
        lines = r.stdout.splitlines()
        self.assertTrue(any(x.startswith("LOGRETURN function Bad") for x in lines), r.stdout)
        self.assertTrue(any(x.startswith("LOGCONSUMED Bad") for x in lines), r.stdout)
        self.assertFalse(any("Good" in x for x in lines), r.stdout)

    def test_windows_runner_has_no_function_r_and_no_template_braces(self):
        ps = (RUN / "windows.ps1").read_text()
        self.assertNotRegex(ps, r"(?mi)^\s*function\s+R\b")
        self.assertEqual(ps.count("{{"), 0)


class RunnerLogResetTests(SimpleTestCase):
    """The live-log scriptblock must read the `offset` of a 409 body so the runner resumes there."""

    SCRIPT = (
        "$errs=$null;$tok=$null;"
        "$ast=[System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$tok,[ref]$errs);"
        "$f=$ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-RejectOffset'},$true)|Select-Object -First 1;"
        "if(-not $f){'NOFUNC';exit}; . ([scriptblock]::Create($f.Extent.Text));"
        "$e1=[pscustomobject]@{ErrorDetails=[pscustomobject]@{Message='{\"detail\":\"x\",\"offset\":1234}'};Exception=$null};"
        "$e2=[pscustomobject]@{ErrorDetails=$null;Exception=$null};"
        "$e3=[pscustomobject]@{ErrorDetails=[pscustomobject]@{Message='<html>502</html>'};Exception=$null};"
        "'R1=' + (Get-RejectOffset $e1); 'R2=' + (Get-RejectOffset $e2); 'R3=' + (Get-RejectOffset $e3)"
    )

    def test_409_body_offset_is_read(self):
        ps = RUN / "windows.ps1"
        eng = shutil.which("pwsh")
        if eng:
            cmd = [eng, "-NoProfile", "-Command", self.SCRIPT % ps]
        else:
            eng = shutil.which("podman") or shutil.which("docker")
            if not eng:
                raise SkipTest("neither pwsh nor podman/docker available")
            cmd = [eng, "run", "--rm", "-v", f"{RUN}:/r:ro,Z", IMAGE, "pwsh", "-NoProfile", "-Command", self.SCRIPT % "/r/windows.ps1"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0 and not r.stdout.strip():
            raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
        self.assertEqual(r.stdout.split(), ["R1=1234", "R2=-1", "R3=-1"], r.stderr)

    def test_runner_resets_and_gives_up_and_counts_bytes(self):
        ps = (RUN / "windows.ps1").read_text()
        self.assertIn("$off = [Math]::Min($want2, $len)", ps)          # reset to the server's offset
        self.assertIn("$fails -ge 3", ps)                               # bounded retry
        self.assertIn("-undelivered.log", ps)                           # local file for the rest
        self.assertNotIn("4194304", ps.split("function Start-LiveFlusher")[0].split("# ---- live log")[-1])  # no silent skipping
        self.assertIn("[IO.File]::Open($logfile", ps)                   # offsets come from bytes of the file
        sh = (RUN / "linux.sh").read_text()
        self.assertIn("live_giveup", sh)
        self.assertIn('stat -c %s "$LOG"', sh)


class ReturnValuePollutionTests(SimpleTestCase):
    """Headless reproduction of the run-9 defect: Write-Output inside a function that `return $false`s makes
    `if (f)` true (an object[] is truthy); the fixed shape (Note + [bool]) is false."""

    SCRIPT = (
        "function Log([string]$m) { Write-Output $m }\n"
        "function Note([string]$m) { Write-Host $m }\n"
        "function Broken { $failed = $false; Log 'writer a: Stable'; Log 'check vss_writers: pass'; return $failed }\n"
        "function Fixed { $failed = $false; Note 'writer a: Stable'; Note 'check vss_writers: pass'; return [bool]$failed }\n"
        "$b = if (Broken) { 'True' } else { 'False' }; 'BROKEN_IF=' + $b;\n"
        "'BROKEN_TYPE=' + (Broken).GetType().Name;\n"
        "$f = if (Fixed) { 'True' } else { 'False' }; 'FIXED_IF=' + $f;\n"
        "'FIXED_TYPE=' + (Fixed).GetType().Name\n"
    )

    def test_if_on_a_logging_function_is_true_and_fixed_shape_is_false(self):
        eng = shutil.which("pwsh")
        if eng:
            cmd = [eng, "-NoProfile", "-Command", self.SCRIPT]
        else:
            eng = shutil.which("podman") or shutil.which("docker")
            if not eng:
                raise SkipTest("neither pwsh nor podman/docker available")
            cmd = [eng, "run", "--rm", IMAGE, "pwsh", "-NoProfile", "-Command", self.SCRIPT]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0 and not r.stdout.strip():
            raise SkipTest(f"powershell not runnable: {r.stderr[-200:]}")
        out = [x for x in r.stdout.splitlines() if "=" in x and x.split("=")[0].startswith(("BROKEN", "FIXED"))]
        self.assertEqual(out, ["BROKEN_IF=True", "BROKEN_TYPE=Object[]", "FIXED_IF=False", "FIXED_TYPE=Boolean"], r.stdout + r.stderr)

    def test_runner_defines_note_and_test_vss_writers_returns_bool(self):
        ps = (RUN / "windows.ps1").read_text()
        self.assertIn("function Note([string]$msg)", ps)
        body = ps.split("function Test-VssWriters")[1].split("\nfunction ")[0]
        self.assertNotRegex(body, r"\bLog[ (]")
        self.assertIn("return [bool]$failed", body)
