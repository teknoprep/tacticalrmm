from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0003_backupnotify"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuppolicy",
            name="consistency",
            field=models.CharField(
                choices=[("none", "none"), ("crash", "crash-consistent snapshot"), ("app", "app-consistent (DB hooks)")],
                default="none", max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="image_mode",
            field=models.CharField(
                choices=[("off", "file only"), ("image", "image only"), ("both", "file and image")],
                default="off", max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="db_hooks",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="freeze_max_seconds",
            field=models.PositiveIntegerField(default=10),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="cow_percent",
            field=models.PositiveIntegerField(default=15),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="consistency_achieved",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="snapshot_backend",
            field=models.CharField(blank=True, default="", max_length=10),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="freeze_ms",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="hook_results",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
