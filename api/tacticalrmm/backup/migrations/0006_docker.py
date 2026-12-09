from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0005_cancel"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuppolicy",
            name="include_docker_config",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="docker_detected",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="docker_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="docker_projects",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="backuprun",
            name="docker_containers",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
