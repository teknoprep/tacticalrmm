import django.db.models.deletion
from django.db import migrations, models

import backup.models


STATUSES = [
    ("pending", "Pending"),
    ("dispatched", "Dispatched"),
    ("running", "Running"),
    ("ok", "OK"),
    ("warn", "Warning"),
    ("error", "Error"),
    ("cancelled", "Cancelled"),
]


class Migration(migrations.Migration):
    dependencies = [
        ("clients", "0024_alter_deployment_goarch"),
        ("backup", "0007_restore_browse"),
    ]

    operations = [
        migrations.CreateModel(
            name="ValidationHost",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("agent_id", models.CharField(help_text="TRMM agent of the Proxmox host", max_length=255, unique=True)),
                ("node", models.CharField(max_length=100)),
                ("storage", models.CharField(max_length=100)),
                ("bridge", models.CharField(help_text="isolated bridge, e.g. vmbr9", max_length=32)),
                ("cidr", models.CharField(help_text="network of the bridge, e.g. 10.99.0.0/24", max_length=64)),
                ("gateway", models.CharField(max_length=64)),
                ("vmid_min", models.PositiveIntegerField(default=9900)),
                ("vmid_max", models.PositiveIntegerField(default=9919)),
                ("max_concurrent", models.PositiveIntegerField(default=1)),
                ("disk_quota_gb", models.PositiveIntegerField(default=200)),
                ("min_free_pct", models.PositiveIntegerField(default=25)),
                ("rmm_hosts", models.JSONField(blank=True, default=backup.models._default_rmm_hosts)),
                ("dns_allow", models.JSONField(blank=True, default=backup.models._default_dns_allow)),
                ("enabled", models.BooleanField(default=True)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("modified_time", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="ValidationTemplate",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("os", models.CharField(choices=[("linux", "Linux"), ("windows", "Windows")], default="linux", max_length=10)),
                ("template_vmid", models.PositiveIntegerField()),
                ("cores", models.PositiveIntegerField(default=2)),
                ("memory_mb", models.PositiveIntegerField(default=4096)),
                ("features", models.JSONField(blank=True, default=list)),
                ("enabled", models.BooleanField(default=True)),
                (
                    "host",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="templates",
                        to="backup.validationhost",
                    ),
                ),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="ValidationSchedule",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("source_agent_id", models.CharField(max_length=255)),
                ("source_host", models.CharField(blank=True, default="", max_length=255)),
                ("snapshot", models.CharField(default="latest_ok", max_length=64)),
                ("paths", models.JSONField(blank=True, default=list)),
                ("sample_files", models.PositiveIntegerField(default=20)),
                ("sample_max_mb", models.PositiveIntegerField(default=200)),
                ("db_checks", models.JSONField(blank=True, default=list)),
                ("max_restore_gb", models.PositiveIntegerField(default=200)),
                ("frequency", models.PositiveIntegerField(default=30)),
                ("run_time", models.CharField(default="03:00", max_length=5)),
                ("timezone", models.CharField(default="America/New_York", max_length=64)),
                ("last_dispatch_date", models.DateField(blank=True, null=True)),
                ("enabled", models.BooleanField(default=True)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("modified_time", models.DateTimeField(auto_now=True)),
                (
                    "backend",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="validation_schedules",
                        to="backup.storagebackend",
                    ),
                ),
                (
                    "client",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="backup_validations",
                        to="clients.client",
                    ),
                ),
                (
                    "template",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="schedules",
                        to="backup.validationtemplate",
                    ),
                ),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="ValidationRun",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mode", models.CharField(choices=[("validate", "Validate"), ("sweep", "Sweep")], default="validate", max_length=10)),
                ("source_agent_id", models.CharField(blank=True, default="", max_length=255)),
                ("snapshot_id", models.CharField(blank=True, default="", max_length=64)),
                ("snapshot_time", models.DateTimeField(blank=True, null=True)),
                ("template_name", models.CharField(blank=True, default="", max_length=100)),
                ("pve_agent_id", models.CharField(blank=True, default="", max_length=255)),
                ("vmid", models.PositiveIntegerField(blank=True, null=True)),
                ("vm_name", models.CharField(blank=True, default="", max_length=100)),
                ("status", models.CharField(choices=STATUSES, default="pending", max_length=10)),
                ("verdict", models.CharField(blank=True, choices=[("pass", "Pass"), ("fail", "Fail")], default="", max_length=4)),
                ("checks", models.JSONField(blank=True, default=list)),
                ("evidence", models.JSONField(blank=True, default=dict)),
                ("cancel_requested", models.BooleanField(default=False)),
                ("token", models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ("token_expires", models.DateTimeField(blank=True, null=True)),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("cleaned_at", models.DateTimeField(blank=True, null=True)),
                ("message", models.TextField(blank=True, default="")),
                ("log", models.TextField(blank=True, default="")),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                (
                    "backend",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="validation_runs",
                        to="backup.storagebackend",
                    ),
                ),
                (
                    "client",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="backup_validation_runs",
                        to="clients.client",
                    ),
                ),
                (
                    "schedule",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="runs",
                        to="backup.validationschedule",
                    ),
                ),
            ],
            options={"ordering": ["-created_time"]},
        ),
        migrations.AddIndex(
            model_name="validationrun",
            index=models.Index(fields=["schedule", "-created_time"], name="backup_valrun_sched_idx"),
        ),
        migrations.AddConstraint(
            model_name="validationrun",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["pending", "dispatched", "running"]), ("vmid__isnull", False)),
                fields=("pve_agent_id", "vmid"),
                name="backup_valrun_active_vmid_uniq",
            ),
        ),
    ]
