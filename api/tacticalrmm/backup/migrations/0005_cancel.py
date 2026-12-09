from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0004_consistency_image"),
    ]

    operations = [
        migrations.AddField(
            model_name="backuprun",
            name="cancel_requested",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="backuprun",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("dispatched", "Dispatched"),
                    ("running", "Running"),
                    ("ok", "OK"),
                    ("warn", "Warning"),
                    ("error", "Error"),
                    ("cancelled", "Cancelled"),
                ],
                default="pending",
                max_length=10,
            ),
        ),
    ]
