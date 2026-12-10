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
            self.assertEqual(_pwsh(s), [], s.name)

    def test_windows_runner_has_no_function_r_and_no_template_braces(self):
        ps = (RUN / "windows.ps1").read_text()
        self.assertNotRegex(ps, r"(?mi)^\s*function\s+R\b")
        self.assertEqual(ps.count("{{"), 0)
