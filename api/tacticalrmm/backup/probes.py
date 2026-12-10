"""AI validation probes: the read-only commands the runner executes inside the restored test VM.

Probes are READ-ONLY BY CONSTRUCTION, in three layers:
  1. this deny-list screens a probe when a template is saved (serializer) ...
  2. ... and again when the run's plan is built (a template edited in the database cannot bypass it) ...
  3. ... and the runner (runners/proxmox-validate.sh) carries the SAME list between the PROBE-DENY markers and
     refuses a probe that matches, before anything reaches the guest. tests/test_ai_validation.py asserts the
     two copies are identical.
The command text is handed to the guest as ONE argv element of `qm guest exec` (never interpolated into a shell
string on the Proxmox host). The only substitution is the literal token {DATA}, replaced by the runner with the
guest path of the read-only data mount.

A deny-list is a safety net, not a sandbox: the guest is an isolated, throw-away VM that is destroyed afterwards.
"""

from __future__ import annotations

import re

PROBE_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
MAX_PROBES = 30
MAX_CMD = 2000
MAX_TIMEOUT = 300
DEFAULT_TIMEOUT = 30
EVIDENCE_SCOPES = ("checks", "file_counts", "sample_hashes", "df", "boot_log")

# A word counts as a command only when not glued to other word characters, "." or "-" (so Format-Table and
# xargs.txt are fine, /bin/rm and `; rm` are not).
_W = r"(?<![\w.-])(?:%s)(?![\w-])"
_VERBS = (
    "rm|rmdir|unlink|shred|wipefs|dd|mkfs(?:\\.\\w+)?|mkswap|swapon|swapoff|fdisk|sfdisk|parted|mount|umount|"
    "mv|cp|ln|touch|mkdir|tee|truncate|install|chmod|chown|chgrp|setfacl|chattr|kill|killall|pkill|"
    "shutdown|reboot|poweroff|halt|init|telinit|useradd|userdel|usermod|passwd|chpasswd|crontab|"
    "apt|apt-get|dpkg|yum|dnf|rpm|pip|pip3|npm|snap|"
    "nc|ncat|netcat|telnet|eval|exec|sudo|su|"
    "format|diskpart|del|erase|rd|regedit|bcdedit|schtasks|"
    "remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|"
    "set-itemproperty|remove-itemproperty|new-itemproperty|stop-computer|restart-computer|stop-service|"
    "start-service|restart-service|set-service|stop-process|clear-disk|format-volume|remove-partition|"
    "initialize-disk|set-disk|set-partition|invoke-expression|iex|invoke-command|start-process|invoke-webrequest|"
    "invoke-restmethod|set-executionpolicy|new-service|remove-service|enable-\\w+|disable-\\w+|uninstall-\\w+"
)
DENY_PATTERNS = [
    _W % _VERBS,
    # systemctl / service: only the read verbs are allowed
    r"(?<![\w.-])systemctl\b.*?(?<![\w-])(?:disable|enable|stop|start|restart|reload|mask|unmask|kill|isolate|reboot|poweroff|halt|daemon-reload|set-default|edit|link|revert)(?![\w-])",
    r"(?<![\w.-])reg(?:\.exe)?\s+(?:delete|add|import|load|unload|save|restore|copy|flag)\b",
    r"(?<![\w.-])sc(?:\.exe)?\s+(?:\\\\\S+\s+)?(?:stop|start|delete|config|create|failure|control|pause)\b",
    r"(?<![\w.-])net1?(?:\.exe)?\s+(?:stop|start|user|use|localgroup|share|accounts|pause|continue)\b",
    r"(?<![\w.-])service\s+\S+\s+(?:stop|start|restart|reload)\b",
    # in-place edits and destructive find actions
    r"(?<![\w.-])sed\s+(?:\S+\s+)*?(?:-\w*i|--in-place)",
    r"(?<![\w.-])find\b.*?\s-(?:delete|exec|execdir|ok|okdir|fprint\w*|fls)\b",
    # a shell or interpreter fed from a pipe, or started with -c
    r"\|\s*(?:sudo\s+)?(?:env\s+)?(?:/\S*/)?(?:ba|z|da|k|c|a)?sh\b",
    r"\|\s*(?:/\S*/)?(?:python[\d.]*|perl|ruby|node|php|powershell(?:\.exe)?|pwsh|cmd(?:\.exe)?)\b",
    r"(?<![\w.-])(?:ba|z|da|k|c|a)?sh\s+-\w*c\b",
    r"(?<![\w.-])(?:cmd(?:\.exe)?)\s+/[ck]\b",
    # substitution and backticks can hide a command from every rule above
    r"`",
    r"\$\(",
    # redirecting output into a file (2>/dev/null and 2>&1 are fine)
    r">>?\s*(?!/dev/null\b|&\d)\S",
    # control characters, including newlines: a probe is a single line
    r"[\x00-\x1f\x7f]",
]
_COMPILED = [re.compile(p, re.IGNORECASE) for p in DENY_PATTERNS]


def probe_denied(cmd: str) -> str:
    """'' when the command may run, otherwise a short reason."""
    if not isinstance(cmd, str) or not cmd.strip():
        return "the command is empty"
    if len(cmd) > MAX_CMD:
        return f"longer than {MAX_CMD} characters"
    for rx in _COMPILED:
        m = rx.search(cmd)
        if m:
            return f"refused (not read-only): matches {m.group(0).strip()[:40]!r}"
    return ""


def clean_probes(value) -> list[dict]:
    """Validate and normalise a probe list. Raises ValueError with a message the operator can act on."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("probes must be a list")
    if len(value) > MAX_PROBES:
        raise ValueError(f"at most {MAX_PROBES} probes")
    out, seen = [], set()
    for i, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"probe {i}: must be an object with id, label, cmd, timeout")
        pid = str(raw.get("id") or f"probe_{i}").strip()
        if not PROBE_ID_RE.match(pid):
            raise ValueError(f"probe {i}: id must be 1-40 characters of a-z, 0-9 and _")
        if pid in seen:
            raise ValueError(f"probe {i}: duplicate id '{pid}'")
        seen.add(pid)
        label = str(raw.get("label") or pid).strip()[:100]
        cmd = raw.get("cmd")
        why = probe_denied(cmd)
        if why:
            raise ValueError(f"probe '{pid}': {why}")
        try:
            timeout = int(raw.get("timeout") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            raise ValueError(f"probe '{pid}': timeout must be a number of seconds")
        if not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError(f"probe '{pid}': timeout must be 1-{MAX_TIMEOUT} seconds")
        out.append({"id": pid, "label": label, "cmd": cmd.strip(), "timeout": timeout})
    return out


def clean_scope(value) -> list[str]:
    if value is None:
        return list(EVIDENCE_SCOPES)
    if not isinstance(value, list) or any(v not in EVIDENCE_SCOPES for v in value):
        raise ValueError(f"evidence_scope must be a list of: {', '.join(EVIDENCE_SCOPES)}")
    return [s for s in EVIDENCE_SCOPES if s in value]
