from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("backup", "0012_run_summary"),
    ]

    operations = [
        migrations.AddField(
            model_name="validationhost", name="mode",
            field=models.CharField(choices=[("agent", "Agent"), ("direct", "Direct (SSH)")], default="agent", max_length=10),
        ),
        migrations.AddField(model_name="validationhost", name="ssh_host", field=models.CharField(blank=True, default="", max_length=255)),
        migrations.AddField(model_name="validationhost", name="ssh_port", field=models.PositiveIntegerField(default=22)),
        migrations.AddField(model_name="validationhost", name="ssh_user", field=models.CharField(blank=True, default="root", max_length=64)),
        migrations.AddField(
            model_name="validationhost", name="ssh_key_enc",
            field=models.TextField(blank=True, default="", help_text="Fernet-encrypted private key; never returned"),
        ),
        migrations.AddField(
            model_name="validationhost", name="ssh_fingerprint",
            field=models.CharField(
                blank=True, default="", max_length=255,
                help_text="pinned host key: SHA256:... fingerprint or a public key line",
            ),
        ),
        migrations.AddField(model_name="validationhost", name="last_direct_ok", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="validationhost", name="last_direct_error", field=models.TextField(blank=True, default="")),
        migrations.AddField(model_name="validationrun", name="local_pid", field=models.IntegerField(blank=True, null=True)),
    ]
