# Live progress telemetry and the Stop reason on BackupRun.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('backup', '0022_media_backup'),
    ]

    operations = [
        migrations.AddField(model_name='backuprun', name='log_sent', field=models.BigIntegerField(default=0)),
        migrations.AddField(model_name='backuprun', name='current_action', field=models.CharField(blank=True, default='', max_length=200)),
        migrations.AddField(model_name='backuprun', name='progress_pct', field=models.FloatField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_bytes_done', field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_bytes_total', field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_eta_seconds', field=models.IntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='progress_files_done', field=models.IntegerField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='last_activity', field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='backuprun', name='cancel_reason', field=models.CharField(blank=True, default='', max_length=200)),
        migrations.AddField(model_name='backuprun', name='last_phase', field=models.CharField(blank=True, default='', max_length=200)),
    ]
