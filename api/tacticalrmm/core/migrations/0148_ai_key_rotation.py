"""Claude API key rotation: a pool of hand-made keys + a daily expiry watchdog.

The Anthropic Admin API cannot create keys, so this is a rotator and a watchdog, not a
minting job (see core/ai_key_rotation.py).

  * CoreSettings: switch, admin key (secret), lead days, opt-in archiving, last-run status.
  * AIProviderKey: the pool (the key itself is a secret and is never serialized).
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0147_workentry_relay_surface'),
    ]

    operations = [
        migrations.AddField(
            model_name='coresettings',
            name='ai_key_rotation_enabled',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='coresettings',
            name='ai_anthropic_admin_key',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='coresettings',
            name='ai_key_rotation_lead_days',
            field=models.PositiveSmallIntegerField(default=2),
        ),
        migrations.AddField(
            model_name='coresettings',
            name='ai_key_rotation_archive_retired',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='coresettings',
            name='ai_key_rotation_status',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.CreateModel(
            name='AIProviderKey',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_by', models.CharField(blank=True, max_length=255, null=True)),
                ('created_time', models.DateTimeField(auto_now_add=True, null=True)),
                ('modified_by', models.CharField(blank=True, max_length=255, null=True)),
                ('modified_time', models.DateTimeField(auto_now=True, null=True)),
                ('label', models.CharField(max_length=80)),
                ('api_key', models.CharField(max_length=500)),
                ('anthropic_key_id', models.CharField(blank=True, db_index=True, default='', max_length=64)),
                ('key_hint', models.CharField(blank=True, default='', max_length=64)),
                ('status', models.CharField(choices=[('unknown', 'Unknown'), ('active', 'Active'), ('inactive', 'Inactive'), ('archived', 'Archived'), ('expired', 'Expired')], default='unknown', max_length=10)),
                ('expires_at', models.DateTimeField(blank=True, null=True)),
                ('workspace_id', models.CharField(blank=True, default='', max_length=64)),
                ('promoted_at', models.DateTimeField(blank=True, null=True)),
                ('retired_at', models.DateTimeField(blank=True, null=True)),
                ('last_synced', models.DateTimeField(blank=True, null=True)),
                ('last_error', models.CharField(blank=True, default='', max_length=255)),
                ('provider', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='pool_keys', to='core.aiprovider')),
            ],
            options={
                'ordering': ['provider', 'expires_at'],
            },
        ),
        migrations.AddConstraint(
            model_name='aiproviderkey',
            constraint=models.UniqueConstraint(condition=models.Q(('anthropic_key_id', ''), _negated=True), fields=('provider', 'anthropic_key_id'), name='uniq_aiproviderkey_provider_anthropic_id'),
        ),
    ]
