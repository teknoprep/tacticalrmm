import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("clients", "0024_alter_deployment_goarch"),
        ("backup", "0006_docker"),
    ]

    operations = [
        migrations.CreateModel(
            name="BrowseRequest",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("agent_id", models.CharField(max_length=255)),
                ("op", models.CharField(choices=[("snapshots", "Snapshots"), ("ls", "List a folder")], max_length=10)),
                ("snapshot_id", models.CharField(blank=True, default="", max_length=64)),
                ("path", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("dispatched", "Dispatched"),
                            ("done", "Done"),
                            ("error", "Error"),
                            ("expired", "Expired"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("token", models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ("token_expires", models.DateTimeField(blank=True, null=True)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("truncated", models.BooleanField(default=False)),
                ("requested_by", models.CharField(blank=True, default="", max_length=255)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "backend",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="browse_requests",
                        to="backup.storagebackend",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_time"],
            },
        ),
        migrations.CreateModel(
            name="RestoreJob",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("agent_id", models.CharField(max_length=255)),
                ("host", models.CharField(max_length=255)),
                ("snapshot_id", models.CharField(max_length=64)),
                ("snapshot_time", models.DateTimeField(blank=True, null=True)),
                (
                    "kind",
                    models.CharField(
                        choices=[("files", "Files and folders"), ("image", "Disk image (as a file)")],
                        default="files",
                        max_length=10,
                    ),
                ),
                ("paths", models.JSONField(blank=True, default=list)),
                ("target_path", models.TextField(blank=True, default="")),
                ("overwrite", models.BooleanField(default=False)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("dispatched", "Dispatched"),
                            ("running", "Running"),
                            ("ok", "OK"),
                            ("warn", "Warning"),
                            ("error", "Error"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("cancel_requested", models.BooleanField(default=False)),
                ("token", models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ("token_expires", models.DateTimeField(blank=True, null=True)),
                ("requested_by", models.CharField(blank=True, default="", max_length=255)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("files_restored", models.PositiveIntegerField(default=0)),
                ("bytes_restored", models.BigIntegerField(default=0)),
                ("message", models.TextField(blank=True, default="")),
                ("log", models.TextField(blank=True, default="")),
                (
                    "backend",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="restores",
                        to="backup.storagebackend",
                    ),
                ),
                (
                    "client",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="backup_restores",
                        to="clients.client",
                    ),
                ),
                (
                    "site",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="backup_restores",
                        to="clients.site",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_time"],
            },
        ),
        migrations.AddIndex(
            model_name="browserequest",
            index=models.Index(fields=["backend", "agent_id", "op", "snapshot_id"], name="backup_brow_lookup_idx"),
        ),
    ]
