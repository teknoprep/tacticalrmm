"""Relay keys can grant ROLES, not just whole agent groups (owner, 2026-11-12).

WHY: a key could only ever reach a whole agent group. "Let this laptop run the IT group's
scout and coder, nothing else" had no answer except "make another group", or "use your own
Anthropic key" - which leaves the spend ledger and the per-user attribution entirely. The
bridge already presents one model per role (rmm/<group>/<role>), so the grant is the only
missing piece.

WHAT:
  * AIRelayKey.members      - optional role grant. EMPTY = every role of its groups, which is
                              what every key issued before today has, so nothing moves under
                              an existing key.
  * AIRelayKey.default_group - which group the client should open on (a hint; verify() only
                              honours it for a group the key can already reach).
  * AIAgentGroup.public_to_all_keys - opt-in: this group may be handed to a key that has no
                              group of its own. OFF everywhere by default, because "key with
                              no group is refused" is a safety property, and a group an admin
                              removed from a key must never come back by itself.
  * AIAgentGroup.cost_rank - "lower is cheaper". Prices live in the bridge's model catalogue,
                              not in this database, so the ordering is recorded once by an
                              admin and `manage.py set_ai_default_group` marks the cheapest
                              public group as the default for new keys.

Purely additive. Editing a key's scope still never touches its secret or key_id.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0145_merge_upstream_v1_6_1"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiagentgroup",
            name="public_to_all_keys",
            field=models.BooleanField(
                default=False,
                help_text="Offer this group to any valid relay key that has no group of its own.",
            ),
        ),
        migrations.AddField(
            model_name="aiagentgroup",
            name="cost_rank",
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                help_text="Lower = cheaper. Decides which public group becomes the default for new keys.",
            ),
        ),
        migrations.AddField(
            model_name="airelaykey",
            name="members",
            field=models.ManyToManyField(
                blank=True,
                related_name="relay_keys",
                help_text="Optional: restrict the key to these roles. Empty = every role of its groups.",
                to="core.aiagentgroupmember",
            ),
        ),
        migrations.AddField(
            model_name="airelaykey",
            name="default_group",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                help_text="Group the client opens on for this key (must be one the key can reach).",
                to="core.aiagentgroup",
            ),
        ),
    ]
