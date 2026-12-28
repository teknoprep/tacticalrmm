# The PI addon (pi relay) records technician time in the work ledger (owner, 2026-11-16).
# Choices only - no schema change.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0146_relay_key_scope'),
    ]

    operations = [
        migrations.AlterField(
            model_name='ticketworkentry',
            name='surface',
            field=models.CharField(choices=[('ticket_chat', 'Ticket (AI-decision) chat'), ('device_chat', 'Device chat / pichat'), ('helpdesk_direct', 'Worked directly in the helpdesk'), ('unattended_task', 'Scheduled AI task'), ('verifier', 'Alert verifier'), ('condition_engine', 'Known-condition engine'), ('rmm_activity', 'Working in RMM (remote sessions, device work)'), ('odoo_ai', 'Odoo AI panel (CRM / quotations)'), ('relay', 'PI addon (pi relay)')], max_length=20),
        ),
    ]
