from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0013_validation_transport"),
    ]

    operations = [
        migrations.AddField(model_name=m, name="log_bytes", field=models.BigIntegerField(default=0))
        for m in ("backuprun", "restorejob", "validationrun")
    ]
