from django.db import migrations, models


def forwards(apps, schema_editor):
    Role = apps.get_model("accounts", "Role")
    for role in Role.objects.all():
        role.ai_write_tier = "full" if role.can_use_ai_mutate else "none"
        role.save(update_fields=["ai_write_tier"])


def backwards(apps, schema_editor):
    Role = apps.get_model("accounts", "Role")
    for role in Role.objects.all():
        role.can_use_ai_mutate = role.ai_write_tier != "none"
        role.save(update_fields=["can_use_ai_mutate"])


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0054_ai_group_scope"),
    ]

    operations = [
        migrations.AddField(
            model_name="role",
            name="ai_write_tier",
            field=models.CharField(
                choices=[
                    ("none", "None (read-only)"),
                    ("tmp", "Temp + staging only"),
                    ("config", "Config + software installs"),
                    ("full", "Full"),
                ],
                default="none",
                max_length=10,
            ),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.RemoveField(
            model_name="role",
            name="can_use_ai_mutate",
        ),
    ]
