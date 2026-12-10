from django.db import migrations, models


class Migration(migrations.Migration):
    """The Windows runner reports whether the host has wbadmin.exe, so the restore form can say, before the operator
    confirms, whether a system-state restore is the supported wbadmin one or the manual file-based one."""

    dependencies = [
        ("backup", "0020_systemstate_checkbox"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuprun",
            name="wbadmin_available",
            field=models.BooleanField(blank=True, default=None, null=True),
        ),
    ]
