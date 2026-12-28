from __future__ import absolute_import, unicode_literals

import os
from datetime import timedelta

from celery import Celery
from celery.schedules import crontab
from django.conf import settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tacticalrmm.settings")

redis_host = f"redis://{settings.REDIS_HOST}"
app = Celery("tacticalrmm", backend=redis_host, broker=redis_host)
app.conf.accept_content = ["application/json"]
app.conf.result_serializer = "json"
app.conf.task_serializer = "json"
app.conf.task_track_started = True
app.conf.worker_proc_alive_timeout = 30
app.conf.worker_max_memory_per_child = 250_000  # KB
app.conf.broker_connection_retry_on_startup = True
app.conf.broker_transport_options = {
    "socket_timeout": 30,
    "socket_connect_timeout": 10,
    "socket_keepalive": True,
    "retry_on_timeout": True,
}
app.conf.redis_socket_timeout = 30
app.conf.redis_socket_connect_timeout = 10
app.conf.redis_socket_keepalive = True
app.conf.redis_retry_on_timeout = True
app.conf.redis_backend_health_check_interval = 30
app.conf.result_expires = 3600
app.autodiscover_tasks()

app.conf.beat_schedule = {
    "auto-approve-win-updates": {
        "task": "winupdate.tasks.auto_approve_updates_task",
        "schedule": crontab(minute=2, hour="*/8"),
    },
    "install-scheduled-win-updates": {
        "task": "winupdate.tasks.check_agent_update_schedule_task",
        "schedule": crontab(minute=5, hour="*"),
    },
    "agent-auto-update": {
        "task": "agents.tasks.auto_self_agent_update_task",
        "schedule": crontab(minute=35, hour="*"),
    },
    "remove-orphaned-tasks": {
        "task": "autotasks.tasks.remove_orphaned_win_tasks",
        "schedule": crontab(minute=50, hour="*/2"),
    },
    "agent-outages-task": {
        "task": "agents.tasks.agent_outages_task",
        "schedule": timedelta(seconds=150.0),
    },
    "unsnooze-alerts": {
        "task": "alerts.tasks.unsnooze_alerts",
        "schedule": crontab(minute=10, hour="*"),
    },
    "core-maintenance-tasks": {
        "task": "core.tasks.core_maintenance_tasks",
        "schedule": crontab(minute=15, hour="*"),
    },
    "cleanup-expired-file-transfers": {
        "task": "agents.tasks.cleanup_expired_file_transfers_task",
        "schedule": crontab(minute="*/10"),
    },
    "cache-db-fields-task": {
        "task": "core.tasks.cache_db_fields_task",
        "schedule": crontab(minute="*/3", hour="*"),
    },
    "sync-scheduled-tasks": {
        "task": "core.tasks.sync_scheduled_tasks",
        "schedule": crontab(minute="*/2", hour="*"),
    },
    "sync-mesh-perms-task": {
        "task": "core.tasks.sync_mesh_perms_task",
        "schedule": crontab(minute="*/4", hour="*"),
    },
    "resolve-pending-actions": {
        "task": "core.tasks.resolve_pending_actions",
        "schedule": timedelta(seconds=100.0),
    },
    "resolve-alerts-task": {
        "task": "core.tasks.resolve_alerts_task",
        "schedule": timedelta(seconds=80.0),
    },
    "trmm-scheduler": {
        "task": "core.tasks.scheduled_task_runner",
        "schedule": crontab(),
    },
    "trmm-reports-scheduler": {
        "task": "ee.reporting.tasks.scheduled_reports_runner",
        "schedule": crontab(),
    },
    "dispatch-due-ai-tasks": {
        "task": "core.tasks.dispatch_due_ai_tasks",
        "schedule": crontab(),
    },
    "dispatch-due-bulk-ai-commands": {
        "task": "core.tasks.dispatch_due_bulk_ai_commands",
        "schedule": crontab(),
    },
    # AI ticket automation poller (no-op unless enabled in Global Settings)
    # Every 2 minutes (owner, 2026-09-17). This is the SAFETY NET: the helpdesk's own
    # automation rule webhooks us the moment a ticket enters New, so normal arrivals are
    # triaged in seconds. The poll still exists to catch what a webhook cannot - our own
    # downtime, an Odoo automation someone disables, and the re-engage loop on tickets that
    # get a customer reply.
    # Ticks every minute; the TASK decides whether the poll is due, from
    # CoreSettings.ai_ticket_poll_minutes (default 10). That keeps the interval editable in
    # Global Settings instead of in this file, where changing it needs a deploy and a
    # celerybeat restart - and a restart is exactly what we forget.
    "poll-helpdesk-tickets": {
        "task": "core.tasks.poll_helpdesk_tickets",
        "schedule": timedelta(seconds=60.0),
    },
    # Third line of defence for AI spend: the live POST, then the bridge's retry outbox,
    # then this - a nightly transcript-vs-ledger reconciliation. See
    # core.tasks.reconcile_ai_spend and `manage.py backfill_ai_spend`.
    "reconcile-ai-spend": {
        "task": "core.tasks.reconcile_ai_spend",
        "schedule": crontab(minute=40, hour=3),
    },
    # Claude API key pool: sync expiries from the Anthropic Admin API, keep the provider on
    # the longest-lived usable key, warn when coverage runs low. No-op unless enabled in
    # Global Settings > AI. See core/ai_key_rotation.py.
    "ai-key-rotation": {
        "task": "core.tasks.rotate_ai_provider_keys",
        "schedule": crontab(minute=10, hour=4),
    },
    "refresh-ai-model-catalog": {
        "task": "core.tasks.refresh_ai_model_catalog",
        "schedule": crontab(minute=17, hour="*/6"),
    },
    # Pricing a model is not tied to the (provider-probing) catalog watch: a rate card
    # can arrive between two checks, and until it is applied those turns sit at $0.
    # Reads the bridge's runtime catalogue only (no provider API calls).
    "reprice-ai-spend": {
        "task": "core.tasks.reprice_ai_spend",
        "schedule": crontab(minute="*/15"),
    },
    # ("ai-open-ticket-review" retired 2026-07-26: reports are operator-defined
    #  schedules now - see AIReportSchedule and dispatch_ai_report_schedules.)
    "ai-runtime-update-window": {
        "task": "core.tasks.run_ai_runtime_update",
        "schedule": timedelta(minutes=5),
    },
    # ("ai-caps-enforcement-readiness" removed 2026-08-26: the daily GO/NO-GO email was
    #  not earning its keep. Enforcement mode still lives in PI_CAPS_MODE on the bridge;
    #  unclassified operations are still caught hourly by "ai-capability-health" below.)
    # An operation with no capability class is denied by product code. That is correct but
    # silent, so the system raises an internal notice ticket instead of relying on anyone
    # remembering to look. Hourly is plenty: the ticket is deduped per day.
    "ai-capability-health": {
        "task": "core.tasks.check_ai_capability_health",
        "schedule": crontab(minute=23),
    },
    # Every entry in THIS dict is a string the worker must be able to resolve. Nothing used
    # to check that, so a lost @app.task decorator killed the ticket poller for 3 days with
    # only a log line to show for it (2026-09-17). This task compares beat_schedule against
    # the worker's registry and files an internal notice when a name is missing.
    "beat-task-registry-health": {
        "task": "core.tasks.check_beat_task_registry",
        "schedule": crontab(minute=9),
    },
    # The other half of known-condition suppression: notice when a tracked condition stops
    # recurring and close its tracker with the evidence. Once a day is the right cadence -
    # the thresholds are in days.
    # Operator-defined reports (any cadence). Ticks often and each schedule decides whether it
    # is due, so cadences live in the database instead of in this file.
    "ai-dispatch-report-schedules": {
        "task": "core.tasks.dispatch_ai_report_schedules",
        "schedule": timedelta(minutes=5),
    },
    "ai-stand-down-resolved-conditions": {
        "task": "core.tasks.stand_down_resolved_conditions",
        "schedule": crontab(minute=17, hour=7),
    },
    "dispatch-due-ai-scheduled-actions": {
        "task": "core.tasks.dispatch_due_ai_scheduled_actions",
        "schedule": timedelta(seconds=60.0),
    },
    # AI Procedures miner. Runs often but SELF-GATES on the editable interval +
    # enabled flags in Global Settings, so the real cadence is set by the admin.
    "mine-ticket-procedures": {
        "task": "core.tasks.mine_ticket_procedures",
        "schedule": crontab(minute="*/30"),
    },
    # Quick Support queue -> Teams. Self-gates on Global Settings > Quick Support.
    "quick-support-teams-notify": {
        "task": "core.tasks.quick_support_teams_notify",
        "schedule": timedelta(seconds=15.0),
        "options": {"expires": 14},
    },
    "celery-heartbeat": {
        "task": "core.tasks.celery_heartbeat_task",
        "schedule": timedelta(seconds=60.0),
    },
}


@app.task(bind=True)
def debug_task(self):
    print("Request: {0!r}".format(self.request))
