# Image sessions served by the winimg mounter service (no Proxmox host): the engine and the mounter's session id.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('backup', '0026_policy_engine'),
    ]

    operations = [
        migrations.AddField(
            model_name='imagesession', name='engine',
            field=models.CharField(choices=[('proxmox', 'Proxmox host'), ('winimg', 'winimg mounter')], default='proxmox', max_length=10),
        ),
        migrations.AddField(
            model_name='imagesession', name='mounter_session_id',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
    ]
