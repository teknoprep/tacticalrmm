import django.db.models.deletion
from django.db import migrations, models

BACKUP_TYPES = [
    ("files", "Files"),
    ("image", "Image"),
    ("both", "Files and image"),
    ("systemstate", "System state (Windows)"),
]
CONSISTENCY = [("none", "none"), ("crash", "crash-consistent snapshot"), ("app", "app-consistent (DB hooks)")]
NOTIFY_MODES = [("none", "No email"), ("fail", "Failures only"), ("always", "Failures and successes")]


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0009_backuptype_systemstate_alldrives"),
    ]

    operations = [
        migrations.CreateModel(
            name="BackupPolicyHostOverride",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("agent_id", models.CharField(max_length=255)),
                ("scheduled", models.BooleanField(blank=True, null=True)),
                ("backuptype", models.CharField(blank=True, choices=BACKUP_TYPES, max_length=12, null=True)),
                ("include_systemstate", models.BooleanField(blank=True, null=True)),
                ("all_drives", models.BooleanField(blank=True, null=True)),
                ("paths", models.JSONField(blank=True, null=True)),
                ("excludes", models.JSONField(blank=True, null=True)),
                ("consistency", models.CharField(blank=True, choices=CONSISTENCY, max_length=10, null=True)),
                ("db_hooks", models.JSONField(blank=True, null=True)),
                ("include_docker_config", models.BooleanField(blank=True, null=True)),
                ("notify_mode", models.CharField(blank=True, choices=NOTIFY_MODES, max_length=10, null=True)),
                ("modified_by", models.CharField(blank=True, default="", max_length=255)),
                ("modified_time", models.DateTimeField(auto_now=True)),
                (
                    "policy",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="host_overrides",
                        to="backup.backuppolicy",
                    ),
                ),
            ],
            options={"unique_together": {("policy", "agent_id")}},
        ),
    ]
