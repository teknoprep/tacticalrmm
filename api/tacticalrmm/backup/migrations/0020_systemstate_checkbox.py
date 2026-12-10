from django.db import migrations, models

BACKUP_TYPES = [("files", "Files"), ("image", "Image"), ("both", "Files and image")]


def systemstate_type_to_checkbox(apps, schema_editor):
    """backuptype 'systemstate' -> 'files' + include_systemstate=True, on jobs and host overrides.
    Idempotent: after the first run no row has the old value, so a second run changes nothing."""
    for name in ("BackupPolicy", "BackupPolicyHostOverride"):
        Model = apps.get_model("backup", name)
        Model.objects.filter(backuptype="systemstate").update(backuptype="files", include_systemstate=True)


class Migration(migrations.Migration):
    """System state becomes an independent checkbox (include_systemstate, which already exists on the job and, nullable,
    on the host override) instead of a backup type; a system-state restore kind; the run records its own system-state
    snapshot."""

    dependencies = [
        ("backup", "0019_timeout_nullable"),
    ]

    operations = [
        migrations.AlterField(
            model_name="backuppolicy",
            name="backuptype",
            field=models.CharField(choices=BACKUP_TYPES, default="files", max_length=12),
        ),
        migrations.AlterField(
            model_name="backuppolicyhostoverride",
            name="backuptype",
            field=models.CharField(blank=True, choices=BACKUP_TYPES, max_length=12, null=True),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="systemstate_snapshot_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="systemstate_bytes",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="systemstate_added",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="restorejob",
            name="target_agent_id",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="restorejob",
            name="authoritative_sysvol",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="restorejob",
            name="kind",
            field=models.CharField(
                choices=[
                    ("files", "Files and folders"),
                    ("image", "Disk image (as a file)"),
                    ("imagefiles", "Files and folders from inside an image"),
                    ("server", "Whole server"),
                    ("systemstate", "System state (Windows)"),
                ],
                default="files",
                max_length=12,
            ),
        ),
        migrations.RunPython(systemstate_type_to_checkbox, migrations.RunPython.noop),
    ]
