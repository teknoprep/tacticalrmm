import ipaddress

from django.db import migrations, models
import django.db.models.deletion

import backup.models

DEFAULT_NAME = "Default (DNS + RMM)"
DEFAULT_PORTS = [{"proto": "udp", "port": 53}, {"proto": "tcp", "port": 443}, {"proto": "tcp", "port": 53}]


def _split(rmm_hosts, dns_allow):
    ips, hosts = [], []
    for v in list(dns_allow or []) + list(rmm_hosts or []):
        v = str(v).strip()
        if not v:
            continue
        try:
            ipaddress.ip_network(v, strict=False)
            if v not in ips:
                ips.append(v)
        except ValueError:
            if v not in hosts:
                hosts.append(v)
    return ips, hosts


def make_default_rules(apps, schema_editor):
    """One rule per distinct (rmm_hosts, dns_allow) pair found on the hosts; every schedule gets the rule of its
    host and isolation_mode='rule'. With no host at all, the default rule is still created."""
    Rule = apps.get_model("backup", "IsolationRule")
    Host = apps.get_model("backup", "ValidationHost")
    Schedule = apps.get_model("backup", "ValidationSchedule")
    made = {}
    for host in Host.objects.order_by("id"):
        ips, hosts = _split(host.rmm_hosts, host.dns_allow)
        key = (tuple(ips), tuple(hosts))
        if key not in made:
            name = DEFAULT_NAME if not made else f"{DEFAULT_NAME} - {host.name}"[:100]
            made[key] = Rule.objects.create(
                name=name, client=None, allow_ips=ips, allow_hosts=hosts, allow_ports=list(DEFAULT_PORTS),
                description="Created from the host's former RMM hosts and DNS servers.",
                note="Created by migration 0015 from the host's former rmm_hosts / dns_allow.",
            )
        Schedule.objects.filter(template__host=host).update(isolation_rule=made[key], isolation_mode="rule")
    if not made:
        Rule.objects.get_or_create(
            name=DEFAULT_NAME,
            defaults={
                "allow_ips": ["8.8.8.8"], "allow_hosts": ["api.blueuc.com"], "allow_ports": list(DEFAULT_PORTS),
                "description": "DNS server and the RMM host.",
            },
        )


class Migration(migrations.Migration):
    dependencies = [
        ("clients", "0024_alter_deployment_goarch"),
        ("backup", "0014_live_log"),
    ]

    operations = [
        migrations.CreateModel(
            name="IsolationRule",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100, unique=True)),
                ("description", models.CharField(blank=True, default="", max_length=255)),
                ("allow_ips", models.JSONField(blank=True, default=list)),
                ("allow_hosts", models.JSONField(blank=True, default=list)),
                ("allow_ports", models.JSONField(blank=True, default=backup.models._default_allow_ports)),
                ("note", models.TextField(blank=True, default="")),
                ("enabled", models.BooleanField(default=True)),
                ("created_time", models.DateTimeField(auto_now_add=True)),
                ("modified_time", models.DateTimeField(auto_now=True)),
                (
                    "client",
                    models.ForeignKey(
                        blank=True, help_text="empty = global, usable by every client", null=True,
                        on_delete=django.db.models.deletion.CASCADE, related_name="backup_isolation_rules",
                        to="clients.client",
                    ),
                ),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.AddField(model_name="validationhost", name="restore_vmid_min", field=models.PositiveIntegerField(default=9920)),
        migrations.AddField(model_name="validationhost", name="restore_vmid_max", field=models.PositiveIntegerField(default=9939)),
        migrations.AddField(
            model_name="validationhost", name="scratch_dir",
            field=models.CharField(default="/var/lib/rmmv-scratch", max_length=255),
        ),
        migrations.AddField(model_name="validationhost", name="scratch_quota_gb", field=models.PositiveIntegerField(default=200)),
        migrations.AddField(model_name="validationhost", name="iso_state", field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name="validationhost", name="iso_last_error", field=models.TextField(blank=True, default="")),
        migrations.AddField(
            model_name="validationschedule", name="isolation_mode",
            field=models.CharField(
                choices=[("none", "None"), ("no-network", "No network"), ("rule", "Rule")], default="rule", max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="validationschedule", name="isolation_rule",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="schedules",
                to="backup.isolationrule",
            ),
        ),
        migrations.AddField(model_name="validationrun", name="isolation_mode", field=models.CharField(blank=True, default="", max_length=12)),
        migrations.AddField(
            model_name="validationrun", name="isolation_rule_name",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(model_name="validationrun", name="iso_evidence", field=models.JSONField(blank=True, default=dict)),
        migrations.AlterField(
            model_name="validationrun", name="mode",
            field=models.CharField(
                choices=[("validate", "Validate"), ("sweep", "Sweep"), ("provision", "Provision isolation network")],
                default="validate", max_length=10,
            ),
        ),
        migrations.RunPython(make_default_rules, migrations.RunPython.noop),
    ]
