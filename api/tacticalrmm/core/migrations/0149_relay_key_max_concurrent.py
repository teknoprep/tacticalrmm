"""Per-key relay concurrency cap (owner, 2026-12-26).

WHY: the bridge capped every relay key at the same 6 simultaneous requests
(PI_RELAY_MAX_CONCURRENT). A laptop running several parallel subagents hit that at
"Too many simultaneous requests for this key (max 6)" while other users never need
more than the default. The cap is now an AIRelayKey field set in Settings > AI >
pi Relay Keys: blank = the bridge's server default (6); a value overrides it for
that key only.

Purely additive and nullable - every existing key keeps the 6 default.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0148_ai_key_rotation"),
    ]

    operations = [
        migrations.AddField(
            model_name="airelaykey",
            name="max_concurrent",
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                help_text="Max simultaneous relay requests for this key. Blank = server default (6).",
            ),
        ),
    ]
