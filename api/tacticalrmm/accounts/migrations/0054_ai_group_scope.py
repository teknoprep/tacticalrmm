"""Role-level AI group scope + explicit NONE for groups and models (owner, 2026-11-21).

WHY: a role could name the individual AI MODELS it may use (ai_allowed_models) but not the
agent GROUPS, so any technician with can_use_ai could switch to any enabled group - and a
group's roster may use models the model allowlist never granted. Each list also gets an
explicit NONE, because "nothing picked" already means something else in both cases
(models: the starred default; groups: every enabled group).

Additive and behaviour-preserving: every existing role keeps an empty group allowlist
(= every enabled group, exactly as before) and both NONE flags off.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0145_merge_upstream_v1_6_1"),
        ("accounts", "0053_merge_upstream_v1_6_1"),
    ]

    operations = [
        migrations.AddField(
            model_name="role",
            name="ai_allowed_groups",
            field=models.ManyToManyField(
                blank=True,
                related_name="role_ai_groups",
                to="core.aiagentgroup",
            ),
        ),
        migrations.AddField(
            model_name="role",
            name="ai_no_groups",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "NONE: no agent group at all. The group selection is ignored and chats "
                    "run on the allowed individual models only."
                ),
            ),
        ),
        migrations.AddField(
            model_name="role",
            name="ai_no_models",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "NONE: no individual AI model. The model selection is ignored; a chat "
                    "can then only run on an allowed agent group. Set with ai_no_groups to "
                    "deny AI altogether."
                ),
            ),
        ),
    ]
