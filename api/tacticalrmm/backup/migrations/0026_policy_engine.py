# Backup engine per policy: restic (default, unchanged) or winimg (a Windows image tool reported through the same runner protocol).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('backup', '0025_run_heartbeat'),
    ]

    operations = [
        migrations.AddField(
            model_name='backuppolicy', name='engine',
            field=models.CharField(choices=[('restic', 'restic'), ('winimg', 'Windows image (winimg)')], default='restic', max_length=16),
        ),
    ]
