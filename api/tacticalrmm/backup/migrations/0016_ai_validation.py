from django.db import migrations, models
import django.db.models.deletion

import backup.models

LINUX_PROMPT = """You are checking a Linux server that was just restored from a backup into an isolated test VM.
Decide whether the server is online and healthy and whether the restored files are intact.

Look at: (1) the deterministic checks (they decide the official verdict; you only comment on them), (2) the probe
outputs from inside the VM (uptime, failed services, disk usage, a listing of restored files), (3) the file counts
and sample hashes. Flag anything that suggests corruption: missing or empty directories, a file count far below what
is expected, hash mismatches, failed units, a full disk, read errors in the boot log.
Be specific: quote the evidence you rely on. If the evidence is too thin to judge, say so and answer "warn"."""

WINDOWS_PROMPT = """You are checking a Windows server that was just restored from a backup into an isolated test VM.
Decide whether the server is online and healthy and whether the restored files are intact.

Look at: (1) the deterministic checks (they decide the official verdict; you only comment on them), (2) the probe
outputs from inside the VM (OS and uptime, stopped automatic services, volumes, a listing of restored files), (3) the
file counts and sample hashes. Flag anything that suggests corruption: missing or empty folders, a file count far
below what is expected, hash mismatches, automatic services that are not running, a full volume.
Be specific: quote the evidence you rely on. If the evidence is too thin to judge, say so and answer "warn"."""

# {DATA} is replaced by the runner with the guest path where the restored data is mounted (read-only).
LINUX_PROBES = [
    {"id": "uname", "label": "Kernel and OS", "cmd": "uname -a", "timeout": 20},
    {"id": "uptime", "label": "Uptime", "cmd": "uptime", "timeout": 20},
    {"id": "failed_units", "label": "Failed systemd units", "cmd": "systemctl --failed --no-pager --plain", "timeout": 30},
    {"id": "df", "label": "Disk usage", "cmd": "df -h", "timeout": 20},
    {"id": "data_sample", "label": "Restored files (first 50, 2 levels)", "cmd": "find {DATA} -maxdepth 2 | head -n 50", "timeout": 60},
    {"id": "data_size", "label": "Restored data size", "cmd": "du -sh {DATA}", "timeout": 120},
]
WINDOWS_PROBES = [
    {"id": "os", "label": "OS and uptime", "cmd": "(Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,LastBootUpTime | Format-List | Out-String)", "timeout": 60},
    {"id": "stopped_auto", "label": "Automatic services that are not running", "cmd": "Get-CimInstance Win32_Service | Where-Object { $_.StartMode -eq 'Auto' -and $_.State -ne 'Running' } | Select-Object Name,State | Format-Table -AutoSize | Out-String", "timeout": 60},
    {"id": "df", "label": "Volumes", "cmd": "Get-Volume | Select-Object DriveLetter,FileSystemLabel,Size,SizeRemaining | Format-Table -AutoSize | Out-String", "timeout": 60},
    {"id": "data_sample", "label": "Restored files (first 50)", "cmd": "Get-ChildItem -Path '{DATA}\\' -Recurse -Depth 1 -ErrorAction SilentlyContinue | Select-Object -First 50 FullName,Length | Format-Table -AutoSize | Out-String", "timeout": 120},
]


def starters(apps, schema_editor):
    T = apps.get_model("backup", "AiValidationTemplate")
    scope = ["checks", "file_counts", "sample_hashes", "df", "boot_log"]
    for name, desc, prompt, probes in (
        ("Server online + files intact", "Linux: is it up, are services healthy, are the restored files there",
         LINUX_PROMPT, LINUX_PROBES),
        ("Windows: online + files intact", "Windows: separate probes (PowerShell through the guest agent), same questions",
         WINDOWS_PROMPT, WINDOWS_PROBES),
    ):
        T.objects.get_or_create(name=name, defaults={
            "description": desc, "prompt": prompt, "probes": probes, "evidence_scope": scope,
        })


def remove_starters(apps, schema_editor):
    apps.get_model("backup", "AiValidationTemplate").objects.filter(
        name__in=["Server online + files intact", "Windows: online + files intact"]
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0015_isolation_rules"),
        ("clients", "0024_alter_deployment_goarch"),
    ]

    operations = [
        migrations.CreateModel(
            name="AiValidationTemplate",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100, unique=True)),
                ("description", models.CharField(blank=True, default="", max_length=255)),
                ("prompt", models.TextField()),
                ("probes", models.JSONField(blank=True, default=list)),
                ("evidence_scope", models.JSONField(blank=True, default=backup.models._all_evidence_scope)),
                ("model_hint", models.CharField(blank=True, default="", help_text="blank = the configured default model", max_length=255)),
                ("max_output_bytes", models.PositiveIntegerField(default=60000)),
                ("enabled", models.BooleanField(default=True)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("modified_time", models.DateTimeField(auto_now=True)),
                ("client", models.ForeignKey(blank=True, help_text="empty = global, usable by every client (only a superuser edits those)", null=True, on_delete=django.db.models.deletion.CASCADE, related_name="backup_ai_templates", to="clients.client")),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.AddField(
            model_name="validationschedule",
            name="ai_template",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="schedules", to="backup.aivalidationtemplate"),
        ),
        migrations.AddField(model_name="validationschedule", name="ai_required", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="validationrun", name="ai_template_name", field=models.CharField(blank=True, default="", max_length=100)),
        migrations.AddField(model_name="validationrun", name="ai_status", field=models.CharField(blank=True, choices=[("skipped", "Skipped"), ("pending", "Pending"), ("running", "Running"), ("pass", "Pass"), ("warn", "Warn"), ("fail", "Fail"), ("error", "Error")], default="", max_length=8)),
        migrations.AddField(model_name="validationrun", name="ai_findings", field=models.TextField(blank=True, default="")),
        migrations.AddField(model_name="validationrun", name="ai_raw", field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name="validationrun", name="ai_started", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="validationrun", name="ai_finished", field=models.DateTimeField(blank=True, null=True)),
        migrations.RunPython(starters, remove_starters),
    ]
