"""Move the deterministic alert-condition rule from procedures to Ticket Automation Subjects.

2026-12-30: Ticket Automation Subjects are the authority for automation; a procedure is
guidance. The one thing a procedure could still AUTHORISE on its own was a recurring-alert
ruling (AIProcedure.auto_enabled/condition_key/disposition/match, read by
core/ai_conditions.find_condition). That rule now lives on a subject with
rule_kind="notification", and the recurrence ledger (AIKnownCondition) points at the subject.

Data step: every armed procedure is copied to an approved notification subject (same name,
match rules, condition key, disposition, repeat policy), the procedure is attached as
guidance, existing AIKnownCondition rows are re-pointed, and the procedure is disarmed
(auto_enabled=False) so it can never rule again.
"""

from django.db import migrations, models
import django.db.models.deletion


def move_rules_to_subjects(apps, schema_editor):
    AIProcedure = apps.get_model("core", "AIProcedure")
    Subject = apps.get_model("core", "AITicketAutomationSubject")
    Condition = apps.get_model("core", "AIKnownCondition")

    armed = AIProcedure.objects.filter(auto_enabled=True).exclude(condition_key="").exclude(disposition="")
    for p in armed:
        subject = Subject.objects.create(
            name=(p.title or "Recurring notification")[:160],
            description=(p.symptom or p.root_cause or "")[:4000],
            status="approved",
            enabled=True,
            mode="advise",
            rule_kind="notification",
            match=p.match if isinstance(p.match, dict) else {},
            condition_key=p.condition_key[:120],
            disposition=(p.disposition or "")[:20],
            repeat_policy=p.repeat_policy if isinstance(p.repeat_policy, dict) else {},
            all_clients=True,
            approved_by="migration-2026-12-30",
        )
        subject.procedures.add(p)
        Condition.objects.filter(condition_key=p.condition_key, subject__isnull=True).update(subject=subject)
        p.auto_enabled = False
        p.save(update_fields=["auto_enabled"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0149_relay_key_max_concurrent"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiticketautomationsubject",
            name="rule_kind",
            field=models.CharField(
                choices=[("ticket", "Tickets"), ("notification", "Recurring notification (alert)")],
                default="ticket", max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="aiticketautomationsubject",
            name="condition_key",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="aiticketautomationsubject",
            name="disposition",
            field=models.CharField(
                blank=True, default="", max_length=20,
                choices=[
                    ("", "None (advice only)"),
                    ("benign", "Proven harmless - may be cancelled"),
                    ("customer_action", "Real, and the customer must act"),
                    ("our_action", "Real, and we must act"),
                    ("needs_human", "Cannot be ruled automatically"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="aiticketautomationsubject",
            name="repeat_policy",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="aiknowncondition",
            name="subject",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="conditions", to="core.aiticketautomationsubject",
            ),
        ),
        migrations.RunPython(move_rules_to_subjects, migrations.RunPython.noop),
    ]
