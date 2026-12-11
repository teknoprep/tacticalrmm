# Liveness of a run: the runner's cancel poll stamps last_heartbeat; backup_reap_runs uses it.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('backup', '0024_run_progress_speed'),
    ]

    operations = [
        migrations.AddField(model_name='backuprun', name='last_heartbeat', field=models.DateTimeField(blank=True, null=True)),
    ]
