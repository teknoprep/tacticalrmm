# Throughput telemetry on BackupRun: current speed, average since the target started, and the target itself.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('backup', '0023_run_progress_cancel'),
    ]

    operations = [
        migrations.AddField(model_name='backuprun', name='progress_speed_bps', field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_avg_bps', field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_target', field=models.CharField(blank=True, default='', max_length=200)),
    ]
