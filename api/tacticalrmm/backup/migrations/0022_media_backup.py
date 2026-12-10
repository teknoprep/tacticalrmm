# Optional removable / network media (include_media, media_paths) and the MediaScan request model.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('agents', '0065_merge_upstream_v1_6_1'),
        ('backup', '0021_run_wbadmin_available'),
    ]

    operations = [
        migrations.AddField(
            model_name='backuppolicy',
            name='include_media',
            field=models.CharField(choices=[('none', 'No removable or network media'), ('all', 'All connected media (auto-detect)'), ('selected', 'Only the selected media')], default='none', max_length=8),
        ),
        migrations.AddField(
            model_name='backuppolicy',
            name='media_paths',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='backuppolicyhostoverride',
            name='include_media',
            field=models.CharField(blank=True, choices=[('none', 'No removable or network media'), ('all', 'All connected media (auto-detect)'), ('selected', 'Only the selected media')], max_length=8, null=True),
        ),
        migrations.AddField(
            model_name='backuppolicyhostoverride',
            name='media_paths',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.CreateModel(
            name='MediaScan',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('dispatched', 'Dispatched'), ('done', 'Done'), ('error', 'Error'), ('expired', 'Expired')], default='pending', max_length=10)),
                ('requested_by', models.CharField(blank=True, default='', max_length=255)),
                ('token', models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ('token_expires', models.DateTimeField(blank=True, null=True)),
                ('dispatched_at', models.DateTimeField(blank=True, null=True)),
                ('results', models.JSONField(blank=True, default=list)),
                ('error', models.TextField(blank=True, default='')),
                ('created', models.DateTimeField(auto_now_add=True)),
                ('updated', models.DateTimeField(auto_now=True)),
                ('host', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='media_scans', to='agents.agent')),
            ],
            options={
                'ordering': ['-created'],
            },
        ),
    ]
