from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0011_job_email_policy"),
    ]

    operations = [
        migrations.AddField(model_name="backuprun", name="job_id", field=models.PositiveIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="files_changed", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="files_unmodified", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="files_deleted", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="bytes_new_files", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="bytes_removed", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="total_files", field=models.BigIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="backuprun", name="diff_parent", field=models.CharField(blank=True, default="", max_length=64)),
        migrations.AddField(model_name="backuprun", name="warnings", field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name="backuprun", name="skipped", field=models.JSONField(blank=True, default=list)),
    ]
