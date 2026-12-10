from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0010_host_override"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuppolicy",
            name="notify_mode",
            field=models.CharField(
                choices=[("none", "No email"), ("fail", "Failures only"), ("always", "Failures and successes")],
                default="none", max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="backuppolicy",
            name="notify_recipients",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="notified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
