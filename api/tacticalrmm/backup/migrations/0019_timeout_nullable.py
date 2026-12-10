from django.db import migrations, models


class Migration(migrations.Migration):
    """BackupPolicy.timeout_minutes becomes nullable (blank/0 = no limit). AlterField keeps every stored value."""

    dependencies = [
        ("backup", "0018_server_restore"),
    ]

    operations = [
        migrations.AlterField(
            model_name="backuppolicy",
            name="timeout_minutes",
            field=models.PositiveIntegerField(
                blank=True,
                default=360,
                help_text="Per-run wall-clock limit in minutes, including the wait for the host's lock. Blank or 0 means no limit.",
                null=True,
            ),
        ),
    ]
