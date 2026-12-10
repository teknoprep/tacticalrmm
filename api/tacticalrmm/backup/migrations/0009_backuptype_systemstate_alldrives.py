from django.db import migrations, models

# image_mode (off|image|both) -> backuptype (files|image|both): no existing job changes behaviour
IMAGE_TO_TYPE = {"off": "files", "image": "image", "both": "both"}


def copy_image_mode(apps, schema_editor):
    Policy = apps.get_model("backup", "BackupPolicy")
    for image_mode, backuptype in IMAGE_TO_TYPE.items():
        Policy.objects.filter(image_mode=image_mode).update(backuptype=backuptype)


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0008_restore_validation"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuppolicy",
            name="backuptype",
            field=models.CharField(
                choices=[
                    ("files", "Files"),
                    ("image", "Image"),
                    ("both", "Files and image"),
                    ("systemstate", "System state (Windows)"),
                ],
                default="files", max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="include_systemstate",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="all_drives",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="volumes_seen",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.RunPython(copy_image_mode, migrations.RunPython.noop),
    ]
