import smtplib
import ssl
import traceback
from contextlib import suppress
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
from typing import TYPE_CHECKING, List, Optional, cast

import requests
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client as TwClient

from logs.models import BaseAuditModel, DebugLog
from tacticalrmm.constants import (
    ALL_TIMEZONES,
    CORESETTINGS_CACHE_KEY,
    CustomFieldModel,
    CustomFieldType,
    DarwinTerminalShellChoices,
    DebugLogLevel,
    LinuxTerminalShellChoices,
    MonthlyType,
    ScheduleType,
    FileBrowserModeChoices,
    TerminalModeChoices,
    URLActionRestMethod,
    URLActionType,
    WindowsTerminalShellChoices,
)
from tacticalrmm.logger import logger

if TYPE_CHECKING:
    from alerts.models import AlertTemplate

TZ_CHOICES = [(_, _) for _ in ALL_TIMEZONES]


class CoreSettings(BaseAuditModel):
    email_alert_recipients = ArrayField(
        models.EmailField(null=True, blank=True),
        blank=True,
        default=list,
    )
    sms_alert_recipients = ArrayField(
        models.CharField(max_length=255, null=True, blank=True),
        blank=True,
        default=list,
    )
    twilio_number = models.CharField(max_length=255, null=True, blank=True)
    twilio_account_sid = models.CharField(max_length=255, null=True, blank=True)
    twilio_auth_token = models.CharField(max_length=255, null=True, blank=True)
    smtp_from_email = models.CharField(
        max_length=255, blank=True, default="from@example.com"
    )
    smtp_from_name = models.CharField(max_length=255, null=True, blank=True)
    smtp_host = models.CharField(max_length=255, blank=True, default="smtp.gmail.com")
    smtp_host_user = models.CharField(
        max_length=255, blank=True, default="admin@example.com"
    )
    smtp_host_password = models.CharField(
        max_length=255, blank=True, default="changeme"
    )
    smtp_port = models.PositiveIntegerField(default=587, blank=True)
    smtp_requires_auth = models.BooleanField(default=True)
    default_time_zone = models.CharField(
        max_length=255, choices=TZ_CHOICES, default="America/Los_Angeles"
    )
    # removes check history older than days
    check_history_prune_days = models.PositiveIntegerField(default=30)
    resolved_alerts_prune_days = models.PositiveIntegerField(default=0)
    agent_history_prune_days = models.PositiveIntegerField(default=60)
    debug_log_prune_days = models.PositiveIntegerField(default=30)
    audit_log_prune_days = models.PositiveIntegerField(default=0)
    report_history_prune_days = models.PositiveIntegerField(default=0)
    agent_debug_level = models.CharField(
        max_length=20, choices=DebugLogLevel.choices, default=DebugLogLevel.INFO
    )
    clear_faults_days = models.IntegerField(default=0)
    mesh_token = models.CharField(max_length=255, null=True, blank=True, default="")
    mesh_username = models.CharField(max_length=255, null=True, blank=True, default="")
    mesh_site = models.CharField(max_length=255, null=True, blank=True, default="")
    mesh_device_group = models.CharField(
        max_length=255, null=True, blank=True, default="TacticalRMM"
    )
    mesh_company_name = models.CharField(max_length=255, null=True, blank=True)
    sync_mesh_with_trmm = models.BooleanField(default=True)
    agent_auto_update = models.BooleanField(default=True)
    workstation_policy = models.ForeignKey(
        "automation.Policy",
        related_name="default_workstation_policy",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    server_policy = models.ForeignKey(
        "automation.Policy",
        related_name="default_server_policy",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    alert_template = models.ForeignKey(
        "alerts.AlertTemplate",
        related_name="default_alert_template",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    date_format = models.CharField(
        max_length=30, blank=True, default="MMM-DD-YYYY - HH:mm"
    )
    open_ai_token = models.CharField(max_length=255, null=True, blank=True)
    open_ai_model = models.CharField(
        max_length=255, blank=True, default="gpt-3.5-turbo"
    )
    # BlueCloud Quick Support queue: post each new help request to a Teams channel via a
    # Power Automate "When a Teams webhook request is received" URL (see core/quick_support.py)
    quick_support_teams_enabled = models.BooleanField(default=False)
    quick_support_teams_webhook = models.TextField(blank=True, default="")
    # Pi.dev AI assistant module
    ai_module_enabled = models.BooleanField(default=False)
    ai_persist_history = models.BooleanField(default=True)
    ai_require_approval = models.BooleanField(default=True)
    # Admin-authored policy text injected into every AI session's system prompt
    # (chat + scheduled runs). Documents WHEN to open helpdesk tickets AND HOW
    # (the ticketing API calls themselves) - fully dynamic, no code changes to
    # switch ticketing systems.
    ai_helpdesk_prompt = models.TextField(blank=True, default="")
    # Generic ticketing API access for the helpdesk_api_request tool. The AI
    # writes {{HELPDESK_API_KEY}} in request bodies; the bridge substitutes the
    # real key server-side (the key is never placed in the AI's context).
    ai_helpdesk_api_base_url = models.CharField(max_length=255, blank=True, default="")
    ai_helpdesk_api_key = models.CharField(max_length=255, blank=True, default="")
    # Admin-authored JS integration ("helpdesk.js") defining deterministic
    # operations (create_ticket, reply, note, submit_report, ...) for ANY
    # ticketing system. Runs on the bridge; the AI calls the operations by name.
    # This is the "precise code" companion to the natural-language policy above.
    ai_helpdesk_code = models.TextField(blank=True, default="")
    # When True, scheduled AI tasks & bulk AI commands do NOT raise a TRMM alert
    # on warning/alert verdicts (tickets are the notification channel); a TRMM
    # alert is raised ONLY if the AI could not file its ticket (or the run errored).
    ai_alerts_only_on_ticket_error = models.BooleanField(default=False)
    # ---- Ticket automation (helpdesk-agnostic add-on) ----------------------
    # Master kill switch for the autonomous ticket-triage pipeline. When False
    # the poller does nothing. Phase 1 = SHADOW mode: the AI only classifies
    # tickets and posts a staff-only internal note of what it WOULD do.
    ai_ticket_automation_enabled = models.BooleanField(default=False)
    # JSON scope limiter (editable on the fly). Shape:
    #   {"work_regular_ticket_if_requester_domain_in": ["example.com"],
    #    "always_work_alert_tickets": true,
    #    "alert_ticket_match": {"subject_starts_with": ["[Alert]"],
    #                            "from_email_domains": []}}
    # Regular tickets are only triaged when the requester's email domain is
    # allow-listed; alert tickets are always in scope while the flag is true.
    ai_ticket_scope = models.TextField(blank=True, default="")
    # Admin-authored triage behavior prompt (like ai_helpdesk_prompt): defines
    # how to classify THIS deployment's tickets (what's a clean alert vs
    # actionable, what info to draft, etc). System-specific rules live here,
    # not in shipped code.
    ai_ticket_triage_prompt = models.TextField(blank=True, default="")
    # Admin-editable behavior prompt for the "Johnny 5 Need Input!" decision chat
    # (routing, completion policy, device-fix/email rules, etc.). The dynamic bits
    # (ticket ref, resolved context, per-turn approval status) stay in code; this
    # is the editable policy appended to them. Empty = use the built-in default.
    ai_ticket_decision_prompt = models.TextField(blank=True, default="")
    # Phase 2: when True the AI ACTS on alert tickets (not just shadow notes):
    # non-actionable alerts (e.g. successful backups) are moved to Cancelled via
    # the helpdesk.js cancel_ticket op; actionable alerts are claimed (assigned to
    # the AI bot) and annotated, left open for work. When False = shadow only.
    ai_ticket_act_on_alerts = models.BooleanField(default=False)
    # HOW OFTEN THE SAFETY-NET POLL RUNS, in minutes (owner, 2026-09-17).
    #
    # The helpdesk now webhooks us the moment a ticket enters New, so the poll is no longer
    # how tickets get found - it is the net that catches what a webhook cannot: our own
    # downtime, someone disabling the Odoo rule, and the re-engage loop when a customer
    # replies to an existing ticket. 10 minutes is plenty for that.
    #
    # Beat still ticks every minute and the TASK decides whether it is due, so changing
    # this takes effect immediately - no deploy, no service restart. 0 disables the poll
    # entirely (webhook only), which is a choice an owner is allowed to make.
    ai_ticket_poll_minutes = models.IntegerField(default=10)
    # Optional overrides for Odoo-company -> RMM-client linking when fuzzy name
    # matching isn't confident (acronyms, renames). JSON:
    #   {"by_domain": {"example.com": "RMM Client Name"},
    #    "by_company": {"Odoo Company Name": "RMM Client Name"}}
    ai_ticket_client_map = models.TextField(blank=True, default="")
    # AI Procedures / knowledge-mining. Builds a reusable, helpdesk-agnostic PROCEDURE
    # library (symptom -> root cause -> fix -> verify) by learning how tickets actually
    # get closed: a backfill of the last `backfill_days` on first run, then incremental.
    # Everything editable in Global Settings; the miner is a no-op unless enabled.
    ai_procedures_enabled = models.BooleanField(default=False)
    ai_procedures_mining_enabled = models.BooleanField(default=False)
    ai_procedures_interval_hours = models.PositiveIntegerField(default=24)
    ai_procedures_backfill_days = models.PositiveIntegerField(default=120)
    ai_procedures_mining_prompt = models.TextField(blank=True, default="")
    ai_procedures_last_mined = models.DateTimeField(null=True, blank=True)
    # AUTO-APPROVAL (owner, 2026-09-15): a procedure is approved without a human when BOTH
    # its confidence score AND the number of times it has been seen exceed these. Two
    # gates on purpose - a well-written fix seen once is a guess, and a fix seen fifty
    # times that the reviewer rated 40 is fifty tickets of something we do not understand.
    # Applied by the consolidation command and by the miner as it updates counts, so a
    # procedure crosses the line the day the evidence does, not at the next clean-up.
    ai_procedure_auto_approve_score = models.PositiveSmallIntegerField(default=95)
    ai_procedure_auto_approve_seen = models.PositiveIntegerField(default=5)

    # ALERT VERIFIERS - deterministic "prove it before you act" layer for machine-
    # generated alert tickets. An admin-authored code box (like ai_helpdesk_code)
    # defines rules: match the ticket -> name the host to inspect -> run a READ-ONLY
    # evidence script on it -> return a verdict in CODE (never the LLM). A verdict of
    # "noise" auto-cancels with the evidence attached; "actionable" keeps the ticket
    # open and states exactly what is wrong. dry_run (default ON) posts what it WOULD
    # do without changing anything, so a new rule can be proven safe before it acts.
    ai_verifiers_enabled = models.BooleanField(default=False)
    ai_verifiers_dry_run = models.BooleanField(default=True)
    ai_verifier_code = models.TextField(blank=True, default="")

    # MODEL CATALOG WATCH - providers add and retire models constantly. On a schedule we
    # re-read what each enabled provider actually offers, diff it against the last
    # snapshot, and hand the difference to the deployment's own helpdesk code so it can
    # raise a ticket. What that ticket says is NOT defined here; only the diff is.
    # The important case is a model we have CONFIGURED disappearing upstream, because
    # every task pointed at it will start failing.
    ai_model_catalog_enabled = models.BooleanField(default=False)
    ai_model_catalog_interval_hours = models.PositiveIntegerField(default=24)
    ai_model_catalog = models.TextField(blank=True, default="")  # JSON snapshot
    ai_model_catalog_checked = models.DateTimeField(null=True, blank=True)
    # A model the provider serves but the installed AI runtime does not know about is
    # available-but-not-runnable. When this is on, discovery registers it with the runtime
    # so it can be selected the same day, instead of waiting for a package upgrade.
    ai_model_autoregister = models.BooleanField(default=True)

    # PI AI OPERATOR / DESKTOP ACCESS. This is policy only: the standalone Operator
    # owns browser execution and its runtime. The RMM stores which existing agent(s)
    # may receive Operator tools and which configured AI model should be selected when
    # an Operator-capable Pi Chat / AI Decision session starts.
    ai_operator_enabled = models.BooleanField(default=False)
    # PREFERRED AGENT GROUP (owner, 2026-09-27). Headless surfaces - ticket triage, autowork, and
    # anything else with no group of its own - run on this group: its orchestrator thinks, its
    # roster is available to delegate to, and its provider keys apply. Unset = the old behaviour
    # (the starred default AIModel, no specialists). A per-subject / per-task choice wins over it.
    ai_preferred_agent_group = models.ForeignKey(
        "core.AIAgentGroup",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="preferred_for_settings",
    )

    # AGENT ROUTING PER RULE (owner, 2026-09-29). The preferred group above is the default for
    # EVERY headless surface; this lets one rule differ - the procedure miner on a long-context
    # model while triage stays cheap, say. {"<surface>": <AIAgentGroup id>}. A surface with no
    # entry inherits the preferred group, so setting only that one routes everything; a
    # Ticket Automation Subject's own group still wins over both. The keys are declared in
    # core.agent_groups.AGENT_SURFACES, which the settings API serves to the UI and the
    # serializer validates against - so the interface and the resolver cannot drift apart.
    ai_agent_routing = models.JSONField(default=dict, blank=True)

    # WHO WRITES THE AUTO-SUMMARY FOR A CHAT ON A SINGLE MODEL (no agent group). Chats on a group
    # use that group's own summarizer; a chat with no group used to fall through to the default
    # group's summarizer. When these two are set the bridge tries this model first (it must be a
    # configured model that fits the transcript). Blank = the old behaviour.
    ai_default_summarizer_provider = models.CharField(max_length=50, blank=True, default="")
    ai_default_summarizer_model_id = models.CharField(max_length=255, blank=True, default="")

    ai_operator_default_model = models.ForeignKey(
        "core.AIModel", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="operator_default_for",
    )
    ai_operator_allowed_agent_ids = models.JSONField(default=list, blank=True)

    # ---- REMOTE (MOBILE) ACCESS TO THE AI WINDOWS ---------------------------------------
    # A technician working a ticket is often not at the desk the ticket is being worked
    # from. This lets them pair a phone to ONE open AI window (Pi Chat / AI Decision) and
    # carry on the SAME conversation - read the stream, answer, approve a device action -
    # from the machine room, a customer site, or a car park.
    #
    # The relay is a network boundary and it can see routed plaintext protocol content and
    # metadata (the wire container is not end-to-end encryption). So there is deliberately
    # NO shipped default: `ai_remote_relay_url` is blank on a fresh install and the feature
    # cannot turn itself on. An operator has to type in a relay they trust - normally one
    # they host themselves - before any AI window can be reached from outside this server.
    # SERVER-RESIDENT CHAT SESSIONS (owner, 2026-09-15): the AI runs on the bridge; a browser
    # or the phone app is a view onto it. When the LAST viewer disconnects, the session keeps
    # running for this many minutes, then stops. 0 = never stop on its own.
    ai_chat_detach_grace_minutes = models.PositiveIntegerField(default=5)
    # (ai_remote_* retained as columns for now; the phone-relay feature is retired and the
    #  fields are no longer read - the mobile app attaches to the live session directly.)
    ai_remote_enabled = models.BooleanField(default=False)
    # Canonical form is http(s)://; the bridge converts to ws(s):// when it opens the
    # socket. Blank = feature unavailable, whatever the permission or the switch say.
    ai_remote_relay_url = models.CharField(max_length=255, blank=True, default="")

    # SCHEDULED RUNTIME UPDATE - upgrading the AI runtime restarts the bridge, which drops
    # live chats and in-flight background runs. So it happens (a) only inside a window an
    # operator chose, and (b) only once nothing is running. If the new version is not
    # compatible with this deployment it is rolled back automatically and reported.
    ai_runtime_update_enabled = models.BooleanField(default=False)
    ai_runtime_update_time = models.CharField(max_length=5, blank=True, default="03:30")
    # Blank = every day. Otherwise comma-separated weekdays, Monday=0 ("0,3" = Mon+Thu).
    ai_runtime_update_days = models.CharField(max_length=32, blank=True, default="")
    # How long to keep waiting for the system to go quiet before giving up for today.
    ai_runtime_update_max_wait_minutes = models.PositiveIntegerField(default=180)
    # "latest", or a pinned version such as "0.82.1".
    ai_runtime_update_target = models.CharField(max_length=32, blank=True, default="latest")
    ai_runtime_update_last_run = models.DateTimeField(null=True, blank=True)
    ai_runtime_update_last_result = models.TextField(blank=True, default="")
    ai_runtime_update_last_version = models.CharField(max_length=32, blank=True, default="")
    # A version that already failed the compatibility probe here. It is not retried - a
    # nightly window would otherwise reinstall, fail and roll back every single night.
    # Cleared automatically as soon as a different version becomes available.
    ai_runtime_update_blocked_version = models.CharField(max_length=32, blank=True, default="")

    # DAILY ACTIVITY REPORT - what happened on tickets in the last N hours, by EVERYONE
    # (staff, customers and the AI), emailed on a schedule with a direct link per ticket.
    # Deliberately not AI-only: the point is a single daily picture of the desk.
    ai_daily_report_enabled = models.BooleanField(default=False)
    ai_daily_report_time = models.CharField(max_length=5, blank=True, default="07:00")
    ai_daily_report_hours = models.PositiveIntegerField(default=24)
    # Comma-separated. Blank falls back to the SMTP alert recipients.
    ai_daily_report_recipients = models.TextField(blank=True, default="")
    # True = every helpdesk team, not just the ones the AI works.
    ai_daily_report_all_teams = models.BooleanField(default=True)
    ai_daily_report_last_run = models.DateTimeField(null=True, blank=True)
    ai_daily_report_last_result = models.TextField(blank=True, default="")
    # HANDLING-TIME ESTIMATION. Nothing here is a timesheet: this deployment records no
    # real time against tickets, so time is DERIVED from the activity log - each actor's
    # timestamps are grouped into work sessions and priced. Every knob is exposed so the
    # numbers can be argued with and tuned rather than trusted blindly.
    ai_report_session_gap_minutes = models.PositiveIntegerField(default=30)
    ai_report_minutes_per_message = models.PositiveIntegerField(default=4)
    ai_report_min_session_minutes = models.PositiveIntegerField(default=5)
    ai_report_max_session_minutes = models.PositiveIntegerField(default=90)
    # How far back to look for "how long does a human usually take on this kind of
    # ticket", which is what AI time-saved is measured against.
    ai_report_baseline_days = models.PositiveIntegerField(default=14)
    # Fallback minutes per ticket class when there is no human sample to learn from.
    # EXECUTIVE SUMMARY. The numbers are computed in code; the model only interprets them.
    # This prompt is what an operator changes to steer that interpretation - what to praise,
    # what to flag, which standards matter - without touching code.
    ai_daily_report_ai_summary = models.BooleanField(default=True)
    ai_daily_report_prompt = models.TextField(blank=True, default="")
    ai_report_fallback_minutes = models.TextField(
        blank=True, default='{"alert_clean": 4, "alert_actionable": 15, "regular": 25, "unknown": 10}'
    )

    # ---- DAILY OPEN-TICKET REVIEW (the 09:00 "what can be taken off the board" report) --
    # Separate from the activity brief above: that one reports what HAPPENED, this one
    # reports what COULD BE DONE - every open ticket, bucketed by whether the AI can finish
    # it, needs one human step, is blocked, or is human-only. Each row links to the ticket
    # and to its AI chat, so the report is a work queue rather than reading material.
    ai_ticket_review_enabled = models.BooleanField(default=False)
    ai_ticket_review_time = models.CharField(max_length=5, default="09:00")
    ai_ticket_review_recipients = models.CharField(max_length=500, blank=True, default="")
    # Facts are gathered in code; the model buckets and phrases them. Nothing ACTS on this
    # output - it is a report for a human - so model judgement is appropriate here in a way
    # it would not be for a decision that changes a ticket.
    ai_ticket_review_ai_summary = models.BooleanField(default=True)
    ai_ticket_review_include_assigned = models.BooleanField(default=True)
    ai_ticket_review_prompt = models.TextField(blank=True, default="")
    ai_ticket_review_last_run = models.DateTimeField(null=True, blank=True)
    ai_ticket_review_last_result = models.CharField(max_length=1000, blank=True, default="")

    # ---- WORK LEDGER: how attention time is derived from event timestamps ----------------
    # A gap longer than `idle_cap` means the person walked away; they are credited
    # `away_credit` for picking the thread back up, not the whole gap. Lead-in covers reading
    # before typing; tail covers reading the final answer.
    # Renames and duplicate accounts must not fork a person's history. Old username or
    # helpdesk display name -> canonical RMM username, e.g. {"freddie": "fred"}. Explicit and
    # reviewable, because guessing at name similarity is how two people become three.
    ai_work_actor_aliases = models.JSONField(default=dict, blank=True)

    # WHOSE people. Customers have RMM logins of their own - a client admin looking at their own
    # kit generated audit activity that landed in the work ledger and then appeared in a report
    # under "how the techs are handling tickets". Being a named human is not the test; working
    # here is. Blank means "derive it from our own mail domain", which is almost always right.
    ai_staff_email_domains = models.JSONField(default=list, blank=True)
    # Escape hatch for a colleague whose login is not on the company domain.
    ai_staff_extra_usernames = models.JSONField(default=list, blank=True)

    # AI SMTP "send_email" From policy: when the directing technician's account email is on
    # one of these domains, send AS that address so replies hit the tech (not a random
    # pi-*@ mailbox). Empty list = always randomize/job-ref. Default includes the company
    # domain. Unattended jobs (no actor_email) still use pi-<job_ref|random>@.
    ai_mail_tech_from_domains = models.JSONField(default=list, blank=True)

    # Pi.dev AI Sales Integration (ERP quotations). Off by default. Reuses the helpdesk
    # API base/key (same Odoo). JS + prompt mirror the helpdesk pattern.
    ai_sales_enabled = models.BooleanField(default=False)
    ai_sales_prompt = models.TextField(blank=True, default="")
    # Pre-sales DISCOVERY standard (CRM opportunities). Held in settings, like every other
    # prompt, so the bar for a scope document is edited by the owner and not by a deploy.
    ai_discovery_prompt = models.TextField(blank=True, default="")
    ai_sales_code = models.TextField(blank=True, default="")

    # ---- ERP AI integration (inbound) -------------------------------------
    # Master switch for ERP systems that embed our AI next to a record they are
    # displaying -- currently the Odoo `ai_pi_bridge` addon, but named
    # generically because the contract (mint a session, resolve models, execute
    # nothing) is not Odoo-specific.
    #
    # OFF by default and checked on every /core/ai/odoo/ request, so this switch
    # alone closes the integration without touching nginx or the ERP.
    #
    # Nothing else is required to turn it on: the ERP holds its own URLs and
    # prompts. The two fields below are optional hardening/plumbing that only
    # matter once it is enabled.
    ai_erp_integration_enabled = models.BooleanField(default=False)
    # Origins permitted to embed the chat UI and exchange postMessage with it.
    # Comma-separated, e.g. "https://erp.blueuc.com". Served to the UI at
    # runtime so the ERP hostname is never hardcoded in the page -- ERP URLs
    # change, and a hardcoded origin means editing and redeploying static files.
    ai_erp_allowed_origins = models.TextField(blank=True, default="")
    # Public base the chat UI should open its WebSocket against. Blank = derive
    # from the request, which is correct unless the API is fronted separately.
    ai_erp_ws_base = models.CharField(max_length=255, blank=True, default="")

    # Work that leaves no timestamps still leaves CONTENT. Three considered replies posted in
    # the same minute span zero seconds but represent real composition, so the ledger also
    # values a burst by what was written and read, and keeps whichever estimate is larger.
    # Composition is slower than typing: it includes thinking, checking facts and formatting.
    ai_work_compose_chars_per_min = models.PositiveIntegerField(default=200)
    ai_work_read_chars_per_min = models.PositiveIntegerField(default=900)

    ai_work_idle_cap_minutes = models.PositiveIntegerField(default=15)
    ai_work_away_credit_minutes = models.PositiveIntegerField(default=2)
    ai_work_lead_in_minutes = models.PositiveIntegerField(default=2)
    ai_work_tail_minutes = models.PositiveIntegerField(default=2)
    enable_server_scripts = models.BooleanField(default=True)
    enable_server_webterminal = models.BooleanField(default=False)
    notify_on_info_alerts = models.BooleanField(default=False)
    notify_on_warning_alerts = models.BooleanField(default=True)

    block_local_user_logon = models.BooleanField(default=False)
    sso_enabled = models.BooleanField(default=False)

    default_shell_windows = models.CharField(
        max_length=32,
        choices=WindowsTerminalShellChoices.choices,
        default=WindowsTerminalShellChoices.CMD,
    )
    default_shell_windows_custom = models.CharField(
        max_length=512, blank=True, default=""
    )

    default_shell_linux = models.CharField(
        max_length=32,
        choices=LinuxTerminalShellChoices.choices,
        default=LinuxTerminalShellChoices.BASH,
    )
    default_shell_linux_custom = models.CharField(
        max_length=512, blank=True, default=""
    )

    default_shell_darwin = models.CharField(
        max_length=32,
        choices=DarwinTerminalShellChoices.choices,
        default=DarwinTerminalShellChoices.BASH,
    )
    default_shell_darwin_custom = models.CharField(
        max_length=512, blank=True, default=""
    )
    terminal_mode = models.CharField(
        max_length=20,
        choices=TerminalModeChoices.choices,
        default=TerminalModeChoices.NEW,
    )
    file_browser_mode = models.CharField(
        max_length=20,
        choices=FileBrowserModeChoices.choices,
        default=FileBrowserModeChoices.NEW,
    )
    # ---- Claude API key rotation (key-pool rotator + expiry watchdog) -------------
    # The Anthropic Admin API cannot CREATE a key, so keys are made by hand in the
    # Console (max 7 days) and added to the pool (AIProviderKey). The daily task
    # core.tasks.rotate_ai_provider_keys reads their expiry through the admin key and
    # keeps AIProvider("anthropic").api_key on the usable key that lasts longest.
    # ai_anthropic_admin_key is a secret: write-only in the API, excluded from the audit log.
    ai_key_rotation_enabled = models.BooleanField(default=False)
    ai_anthropic_admin_key = models.CharField(max_length=255, blank=True, default="")
    ai_key_rotation_lead_days = models.PositiveSmallIntegerField(default=2)
    # Archiving is permanent in Anthropic, so it is opt-in.
    ai_key_rotation_archive_retired = models.BooleanField(default=False)
    ai_key_rotation_status = models.JSONField(default=dict, blank=True)

    def save(self, *args, **kwargs) -> None:
        from alerts.tasks import cache_agents_alert_template

        cache.delete(CORESETTINGS_CACHE_KEY)

        if not self.pk and CoreSettings.objects.exists():
            raise ValidationError("There can only be one CoreSettings instance")

        # for install script
        if not self.pk:
            with suppress(Exception):
                self.mesh_site = settings.MESH_SITE
                self.mesh_username = settings.MESH_USERNAME.lower()
                self.mesh_token = settings.MESH_TOKEN_KEY

        old_settings = type(self).objects.get(pk=self.pk) if self.pk else None

        if old_settings:
            # fail safe to not lock out user logons
            if not self.sso_enabled and self.block_local_user_logon:
                self.block_local_user_logon = False

            if old_settings.sso_enabled != self.sso_enabled and self.sso_enabled:
                from core.utils import token_is_valid

                _, valid = token_is_valid()
                if not valid:
                    raise ValidationError("")

        super().save(*args, **kwargs)

        if old_settings:

            if (
                old_settings.alert_template != self.alert_template
                or old_settings.server_policy != self.server_policy
                or old_settings.workstation_policy != self.workstation_policy
            ):
                cache_agents_alert_template.delay()

            if old_settings.workstation_policy != self.workstation_policy:
                cache.delete_many_pattern("site_workstation_*")

            if old_settings.server_policy != self.server_policy:
                cache.delete_many_pattern("site_server_*")

            if (
                old_settings.server_policy != self.server_policy
                or old_settings.workstation_policy != self.workstation_policy
            ):
                cache.delete_many_pattern("agent_*")

    def __str__(self) -> str:
        return "Global Site Settings"

    @property
    def mesh_api_superuser(self) -> str:
        # must be lowercase otherwise mesh api breaks
        return self.mesh_username.lower()

    @property
    def sms_is_configured(self) -> bool:
        return all(
            [
                self.twilio_auth_token,
                self.twilio_account_sid,
                self.twilio_number,
            ]
        )

    @property
    def email_is_configured(self) -> bool:
        # smtp with username/password authentication
        if (
            self.smtp_requires_auth
            and self.smtp_from_email
            and self.smtp_host
            and self.smtp_host_user
            and self.smtp_host_password
            and self.smtp_port
        ):
            return True
        # smtp relay
        elif (
            not self.smtp_requires_auth
            and self.smtp_from_email
            and self.smtp_host
            and self.smtp_port
        ):
            return True

        return False

    @property
    def server_scripts_enabled(self) -> bool:
        if (
            getattr(settings, "HOSTED", False)
            or getattr(settings, "TRMM_DISABLE_SERVER_SCRIPTS", False)
            or getattr(settings, "DEMO", False)
        ):
            return False

        return self.enable_server_scripts

    @property
    def web_terminal_enabled(self) -> bool:
        if (
            getattr(settings, "HOSTED", False)
            or getattr(settings, "TRMM_DISABLE_WEB_TERMINAL", False)
            or getattr(settings, "DEMO", False)
        ):
            return False

        return self.enable_server_webterminal

    def send_mail(
        self,
        subject: str,
        body: str,
        attachment: Optional[bytes] = None,
        attachment_filename: Optional[str] = None,
        attachment_type: Optional[str] = None,
        attachment_extension: Optional[str] = None,
        # Explicit MIME type for an attachment of ANY kind. The attachment_type switch
        # below only understands pdf/html/plaintext, so a CSV, xlsx or zip had no correct
        # path through here at all. When this is given it wins, `attachment_filename` is
        # used verbatim (no extension is appended), and bytes are attached as bytes.
        attachment_mimetype: Optional[str] = None,
        alert_template: "Optional[AlertTemplate]" = None,
        override_recipients: Optional[List[str]] = [],
        override_from: Optional[str] = None,
        override_from_name: Optional[str] = None,
        html_body: Optional[str] = None,
        test: bool = False,
    ) -> tuple[str, bool]:
        if test and not self.email_is_configured:
            return "There needs to be at least one email recipient configured", False
        # return since email must be configured to continue
        elif not self.email_is_configured:
            return "SMTP messaging not configured.", False

        # override email from: explicit override wins, then alert_template, then
        # the configured SMTP from address.
        if override_from:
            from_address = override_from
        elif alert_template and alert_template.email_from:
            from_address = alert_template.email_from
        else:
            from_address = self.smtp_from_email

        # override email recipients if alert_template is passed and is set
        if override_recipients:
            email_recipients = ", ".join(override_recipients)
        elif alert_template and alert_template.email_recipients:
            email_recipients = ", ".join(alert_template.email_recipients)
        elif self.email_alert_recipients:
            email_recipients = ", ".join(self.email_alert_recipients)
        else:
            return "There needs to be at least one email recipient configured", False

        try:
            msg = EmailMessage()

            msg["Subject"] = subject
            msg["Date"] = formatdate(localtime=True)

            display_name = (
                override_from_name
                if override_from_name is not None
                else self.smtp_from_name
            )
            if display_name:
                msg["From"] = Address(
                    display_name=display_name, addr_spec=from_address
                )
            else:
                msg["From"] = from_address

            msg["To"] = email_recipients
            msg.set_content(body)
            # When an HTML body is supplied, send multipart/alternative so HTML-
            # capable clients render the HTML while others fall back to the plain
            # text set above. Callers pass fully-formed HTML (inline styles).
            if html_body:
                msg.add_alternative(html_body, subtype="html")

            if attachment and attachment_mimetype and "/" in attachment_mimetype:
                maintype, _, subtype = attachment_mimetype.partition("/")
                fname = attachment_filename or "attachment"
                if isinstance(attachment, str) and maintype == "text":
                    msg.add_attachment(attachment, subtype=subtype or "plain", filename=fname)
                else:
                    data = (attachment if isinstance(attachment, (bytes, bytearray))
                            else str(attachment).encode())
                    msg.add_attachment(data, maintype=maintype or "application",
                                       subtype=subtype or "octet-stream", filename=fname)
            elif attachment:
                match attachment_type:
                    case "pdf":
                        subtype = "pdf"
                        ext = "pdf"
                    case "html":
                        subtype = "html"
                        ext = "html"
                    case "plaintext":
                        subtype = "plain"
                        ext = attachment_extension or "txt"
                    case _:
                        subtype = "plain"
                        ext = "txt"

                if attachment_type == "pdf":
                    msg.add_attachment(
                        attachment,
                        maintype="application",
                        subtype=subtype,
                        filename=f"{attachment_filename}.{ext}",
                    )
                elif attachment_type in ("html", "plaintext"):
                    msg.add_attachment(
                        attachment,
                        subtype=subtype,
                        filename=f"{attachment_filename}.{ext}",
                    )

            # From upstream 1.5.2: port 465 uses implicit TLS (SMTPS), so the socket
            # is wrapped in SSL the moment it opens and must be created with
            # smtplib.SMTP_SSL. Ports 587/25 open plaintext and are upgraded in-band
            # with STARTTLS. Our own additions to this method -- attachments of any
            # MIME type, override_from/override_from_name, and the HTML alternative
            # part -- are untouched above; only the connection is upstream's.
            use_ssl = self.smtp_port == 465
            if use_ssl:
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.smtp_host,
                    self.smtp_port,
                    timeout=20,
                    context=ssl.create_default_context(),
                )
            else:
                server = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=20)

            with server:
                if self.smtp_requires_auth:
                    server.ehlo()
                    # STARTTLS only applies to a plaintext connection; on an
                    # implicit-TLS (465) socket the channel is already encrypted.
                    if not use_ssl:
                        server.starttls()
                    server.login(
                        self.smtp_host_user,
                        self.smtp_host_password,
                    )
                    server.send_message(msg)
                    server.quit()
                else:
                    # gmail smtp relay specific handling.
                    if self.smtp_host == "smtp-relay.gmail.com":
                        server.ehlo()
                        if not use_ssl:
                            server.starttls()
                        server.send_message(msg)
                        server.quit()
                    else:
                        # smtp relay. no auth required
                        server.send_message(msg)
                        server.quit()

        except Exception as e:
            logger.error(traceback.format_exc())
            DebugLog.error(message=f"Sending email failed with error: {e}")
            # Report the failure to the caller whether or not this is a test. Previously only
            # the test path returned False, so a real send that raised still answered
            # ("ok", True) and callers went on to report success - which is how a report can
            # say "sent to chris@blueuc.com" when nothing ever left the box.
            return str(e), False

        if test:
            return "Email test ok!", True

        return "ok", True

    def send_sms(
        self,
        body: str,
        alert_template: "Optional[AlertTemplate]" = None,
        test: bool = False,
    ) -> tuple[str, bool]:
        if not self.sms_is_configured:
            return "Sms alerting is not setup correctly.", False

        # override email recipients if alert_template is passed and is set
        if alert_template and alert_template.text_recipients:
            text_recipients = alert_template.text_recipients
        elif self.sms_alert_recipients:
            text_recipients = cast(List[str], self.sms_alert_recipients)
        else:
            return "No sms recipients found", False

        tw_client = TwClient(self.twilio_account_sid, self.twilio_auth_token)
        for num in text_recipients:
            try:
                tw_client.messages.create(body=body, to=num, from_=self.twilio_number)
            except TwilioRestException as e:
                DebugLog.error(message=f"SMS failed to send: {e}")
                if test:
                    return str(e), False

        if test:
            return "SMS Test sent successfully!", True

        return "ok", True

    @staticmethod
    def serialize(core):
        # serializes the core and returns json
        from .serializers import CoreSerializer

        return CoreSerializer(core).data


class CustomField(BaseAuditModel):
    order = models.PositiveIntegerField(default=0)
    model = models.CharField(max_length=25, choices=CustomFieldModel.choices)
    type = models.CharField(
        max_length=25, choices=CustomFieldType.choices, default=CustomFieldType.TEXT
    )
    options = ArrayField(
        models.CharField(max_length=255, null=True, blank=True),
        null=True,
        blank=True,
        default=list,
    )
    name = models.CharField(max_length=100)
    required = models.BooleanField(blank=True, default=False)
    default_value_string = models.TextField(null=True, blank=True)
    default_value_bool = models.BooleanField(default=False)
    default_values_multiple = ArrayField(
        models.CharField(max_length=255, null=True, blank=True),
        null=True,
        blank=True,
        default=list,
    )
    hide_in_ui = models.BooleanField(default=False)
    hide_in_summary = models.BooleanField(default=False)

    class Meta:
        unique_together = (("model", "name"),)

    def __str__(self) -> str:
        return self.name

    @staticmethod
    def serialize(field):
        from .serializers import CustomFieldSerializer

        return CustomFieldSerializer(field).data

    @property
    def default_value(self):
        if self.type == CustomFieldType.MULTIPLE:
            return self.default_values_multiple
        elif self.type == CustomFieldType.CHECKBOX:
            return self.default_value_bool

        return self.default_value_string

    def get_or_create_field_value(self, instance):
        from agents.models import Agent, AgentCustomField
        from clients.models import Client, ClientCustomField, Site, SiteCustomField

        if isinstance(instance, Agent):
            if AgentCustomField.objects.filter(field=self, agent=instance).exists():
                return AgentCustomField.objects.get(field=self, agent=instance)
            else:
                return AgentCustomField.objects.create(field=self, agent=instance)
        elif isinstance(instance, Client):
            if ClientCustomField.objects.filter(field=self, client=instance).exists():
                return ClientCustomField.objects.get(field=self, client=instance)
            else:
                return ClientCustomField.objects.create(field=self, client=instance)
        elif isinstance(instance, Site):
            if SiteCustomField.objects.filter(field=self, site=instance).exists():
                return SiteCustomField.objects.get(field=self, site=instance)
            else:
                return SiteCustomField.objects.create(field=self, site=instance)


class CodeSignToken(models.Model):
    token: str = models.CharField(max_length=255, null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.pk and CodeSignToken.objects.exists():
            raise ValidationError("There can only be one CodeSignToken instance")

        super().save(*args, **kwargs)

    @property
    def is_valid(self) -> bool:
        if not self.token:
            return False

        try:
            r = requests.post(
                settings.CHECK_TOKEN_URL,
                json={"token": self.token, "api": settings.ALLOWED_HOSTS[0]},
                headers={"Content-type": "application/json"},
                timeout=15,
            )
        except:
            return False

        return r.status_code == 200

    @property
    def is_expired(self) -> bool:
        if not self.token:
            return False

        try:
            r = requests.post(
                settings.CHECK_TOKEN_URL,
                json={"token": self.token, "api": settings.ALLOWED_HOSTS[0]},
                headers={"Content-type": "application/json"},
                timeout=15,
            )
        except:
            return False

        return r.status_code == 401

    def __str__(self):
        return "Code signing token"


class GlobalKVStore(BaseAuditModel):
    name = models.CharField(max_length=25)
    value = models.TextField()

    def __str__(self):
        return self.name

    @staticmethod
    def serialize(store):
        from .serializers import KeyStoreSerializer

        return KeyStoreSerializer(store).data


class URLAction(BaseAuditModel):
    name = models.CharField(max_length=255)
    desc = models.TextField(null=True, blank=True)
    pattern = models.TextField()
    action_type = models.CharField(
        max_length=10, choices=URLActionType.choices, default=URLActionType.WEB
    )
    rest_method = models.CharField(
        max_length=10,
        choices=URLActionRestMethod.choices,
        default=URLActionRestMethod.POST,
    )
    rest_body = models.TextField(null=True, blank=True, default="")
    rest_headers = models.TextField(null=True, blank=True, default="")

    def __str__(self):
        return self.name

    @staticmethod
    def serialize(action):
        from .serializers import URLActionSerializer

        return URLActionSerializer(action).data


class Schedule(BaseAuditModel):
    name = models.CharField(max_length=255)
    run_time = models.TimeField()
    run_time_weekdays = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        size=7,
        blank=True,
        null=True,
        default=list,
    )

    monthly_months_of_year = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        size=12,
        blank=True,
        null=True,
        default=list,
    )

    # 1-31 days. last day of month is 32
    monthly_days_of_month = ArrayField(
        base_field=models.PositiveIntegerField(),
        size=32,
        blank=True,
        null=True,
        default=list,
    )

    # 1st-4th weeks of month. Last week of month is 5
    monthly_weeks_of_month = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        size=6,
        blank=True,
        null=True,
        default=list,
    )
    schedule_type = models.CharField(
        max_length=15, choices=ScheduleType.choices, default=ScheduleType.WEEKLY
    )
    monthly_type = models.CharField(
        max_length=15, choices=MonthlyType.choices, default=MonthlyType.DAYS
    )

    def __str__(self) -> str:
        return self.name

    @staticmethod
    def serialize(schedule):
        from .serializers import ScheduleAuditSerializer

        return ScheduleAuditSerializer(schedule).data


class AIProvider(BaseAuditModel):
    # NOT a closed list since 2026-09-27 (owner): `name` must be a provider id the INSTALLED
    # pi runtime supports natively - the bridge reports them (GET /pi/providers) and
    # AIProviderSerializer.validate_name checks against that - so a provider added by a pi
    # upgrade (DeepSeek was the first) can be configured without a code change. These labels
    # are only a display fallback for when the bridge cannot be asked.
    PROVIDER_CHOICES = [
        ("anthropic", "Anthropic"),
        ("openai", "OpenAI"),
        ("google", "Google"),
        ("xai", "xAI"),
        ("openrouter", "OpenRouter"),
        ("deepseek", "DeepSeek"),
        ("custom", "Custom (OpenAI-compatible)"),
    ]
    name = models.CharField(max_length=50, unique=True)
    api_key = models.CharField(max_length=500, blank=True, default="")
    base_url = models.CharField(max_length=500, blank=True, default="")
    enabled = models.BooleanField(default=True)

    def __str__(self) -> str:
        return dict(self.PROVIDER_CHOICES).get(self.name, self.name)

    @staticmethod
    def serialize(obj):
        from .serializers import AIProviderSerializer

        # The audit log serializes the object BEFORE the row is inserted (see
        # BaseAuditModel.save), so on create `obj.pk` is still None. The serializer carries
        # a nested reverse relation (`models`), and Django refuses to read a reverse
        # relation on an unsaved instance - it raises
        #   ValueError: 'AIProvider' instance needs to have a primary key value before
        #               this relationship can be used
        # which surfaced as a bare HTTP 500 when adding ANY new provider through Global
        # Settings. It only bit over real HTTP because the audit path is skipped when there
        # is no request user, which is why the same call succeeded from a shell.
        #
        # A brand-new provider has no child models by definition, so describe it directly
        # and keep the audit entry. `api_key` is deliberately absent here, exactly as the
        # serializer marks it write_only - an audit record must never carry the secret.
        if obj.pk is None:
            return {
                "name": obj.name,
                "base_url": obj.base_url,
                "enabled": obj.enabled,
                "api_key_set": bool(obj.api_key),
                "models": [],
            }
        return AIProviderSerializer(obj).data


class AIProviderKey(BaseAuditModel):
    """One hand-made key in the rotation pool of a provider (only `anthropic` for now).

    `api_key` is the secret and never leaves the server: serialize() (the audit log) and
    AIProviderKeySerializer both leave it out.
    """

    STATUS_CHOICES = [
        ("unknown", "Unknown"),
        ("active", "Active"),
        ("inactive", "Inactive"),
        ("archived", "Archived"),
        ("expired", "Expired"),
    ]
    provider = models.ForeignKey(
        "core.AIProvider", related_name="pool_keys", on_delete=models.CASCADE
    )
    label = models.CharField(max_length=80)
    api_key = models.CharField(max_length=500)
    anthropic_key_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    key_hint = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="unknown")
    expires_at = models.DateTimeField(null=True, blank=True)
    workspace_id = models.CharField(max_length=64, blank=True, default="")
    promoted_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    last_synced = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["provider", "expires_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "anthropic_key_id"],
                condition=~models.Q(anthropic_key_id=""),
                name="uniq_aiproviderkey_provider_anthropic_id",
            )
        ]

    def __str__(self) -> str:
        return f"{self.provider.name}: {self.label}"

    @staticmethod
    def serialize(obj):
        # api_key is deliberately absent - an audit record must never carry the secret.
        return {
            "provider": obj.provider_id,
            "label": obj.label,
            "anthropic_key_id": obj.anthropic_key_id,
            "key_hint": obj.key_hint,
            "status": obj.status,
            "expires_at": obj.expires_at.isoformat() if obj.expires_at else None,
            "api_key_set": bool(obj.api_key),
        }


class AIModel(BaseAuditModel):
    provider = models.ForeignKey(
        "core.AIProvider", related_name="models", on_delete=models.CASCADE
    )
    model_id = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255)
    thinking_level = models.CharField(max_length=20, blank=True, default="medium")
    enabled = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    # Auto-summarize threshold (tokens of context) for chats running on this model (when it is not in an agent group). A window's
    # own setting still wins; a group's beats a model's. 100k default (owner, 2026-09-26).
    auto_summarize_tokens = models.PositiveIntegerField(default=100000)

    class Meta:
        unique_together = ("provider", "model_id")

    def __str__(self) -> str:
        return f"{self.display_name} ({self.provider.name}/{self.model_id})"

    def save(self, *args, **kwargs) -> None:
        # only one default model globally
        if self.is_default:
            AIModel.objects.exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    @staticmethod
    def serialize(obj):
        from .serializers import AIModelSerializer

        return AIModelSerializer(obj).data


class AIAgentGroup(BaseAuditModel):
    """A named team of specialist models. The orchestrator is what the technician
    talks to; the other roles are delegated to so a cheap model can grep / summarise
    / scout without stuffing the expensive conversation."""

    KIND_CODING = "coding"
    KIND_IT = "it"
    KIND_CUSTOM = "custom"
    KIND_CHOICES = [
        (KIND_CODING, "Coding"),
        (KIND_IT, "IT / tickets"),
        (KIND_CUSTOM, "Custom"),
    ]

    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80, unique=True)
    description = models.TextField(blank=True, default="")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=KIND_CUSTOM)
    workspace = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Optional server-side path. When set, file/grep/coder subagents run there.",
    )
    enabled = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    # WHICH GROUP A RELAY KEY GETS WHEN NOBODY PICKED ONE (owner, 2026-11-12). Used for a new
    # key issued without a group, and as the fallback for a key whose groups are all disabled.
    # OFF by default and opt-in per group, deliberately: verify() refusing a key with no group
    # is a safety property, and a group an admin removed from a key must never come back by
    # itself. Only a group marked here can be handed out without being named.
    public_to_all_keys = models.BooleanField(
        default=False,
        help_text="Offer this group to any valid relay key that has no group of its own.",
    )
    # "THE CHEAPEST ONE" NEEDS A RANKING WE CANNOT COMPUTE HERE (owner, 2026-11-12): model
    # prices live in the bridge's model catalogue, not in this database. So the admin records
    # the ordering once - lower is cheaper - and set_ai_default_group marks the lowest-ranked
    # public group as the default. No pricing table is guessed in code.
    cost_rank = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Lower = cheaper. Decides which public group becomes the default for new keys.",
    )
    # Auto-summarize threshold (tokens of context) for chats running on this group. A window's
    # own setting still wins; a group's beats a model's. 100k default (owner, 2026-09-26).
    auto_summarize_tokens = models.PositiveIntegerField(default=100000)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def public_default(cls):
        """The group a relay key gets when none is assigned: public, enabled, cheapest first.

        Prefers an explicit is_default, then the lowest cost_rank. Returns None when no group
        is marked public_to_all_keys - in that case a key with no group still gets a 403.
        """
        qs = cls.objects.filter(enabled=True, public_to_all_keys=True)
        return (
            qs.filter(is_default=True).order_by("id").first()
            or qs.order_by(models.F("cost_rank").asc(nulls_last=True), "id").first()
        )

    def save(self, *args, **kwargs) -> None:
        if self.is_default:
            AIAgentGroup.objects.exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    @staticmethod
    def serialize(obj):
        from .serializers import AIAgentGroupSerializer

        return AIAgentGroupSerializer(obj).data


class AIAgentGroupMember(models.Model):
    """One role inside a group. Stores provider+model_id as strings so a role can
    use any model the provider actually serves - not just rows in the Models table."""

    group = models.ForeignKey(
        "core.AIAgentGroup", related_name="members", on_delete=models.CASCADE
    )
    role = models.CharField(max_length=32)
    provider = models.CharField(max_length=50)
    model_id = models.CharField(max_length=255)
    # BACKUP MODEL (owner, 2026-09-27). A provider failing is not a fault the model can work
    # around: xAI refused every request for two days with a 403 ("used all available credits or
    # reached its monthly spending limit") and each affected turn simply died mid-flight. Retrying
    # the same provider is pointless, so the bridge switches to this model instead and carries on.
    # Blank = no fallback: the turn fails as it does today. Only used for provider failures that
    # are permanent by nature (quota, billing, auth, model-not-found) - never for a stall, a
    # timeout or a Stop, which have their own recovery.
    fallback_provider = models.CharField(max_length=50, blank=True, default="")
    fallback_model_id = models.CharField(max_length=255, blank=True, default="")
    fallback_thinking_level = models.CharField(max_length=20, blank=True, default="")
    display_name = models.CharField(max_length=255, blank=True, default="")
    thinking_level = models.CharField(max_length=20, blank=True, default="medium")
    definition = models.TextField(
        blank=True,
        default="",
        help_text="What this role does. Sent to the specialist as its job description.",
    )
    enabled = models.BooleanField(default=True)

    class Meta:
        unique_together = ("group", "role")
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.group.slug}:{self.role} -> {self.provider}/{self.model_id}"


class AIRelayKey(models.Model):
    """An API key for the PI RELAY (2026-09-27): lets a pi running anywhere (a technician's
    laptop, another server) use ONE agent group through the bridge, with the RMM's provider
    keys, spend ledger and group config - see /opt/pi-trmm-bridge/docs/PI-RELAY.md.

    Credential = RMM username (or email) + this key, sent as HTTP Basic over TLS. One key =
    one user + the groups and/or roles it reaches; a user may hold several (one per group, per
    machine). An individual role (a group's specialist) can be granted on its own - that is
    what makes a single "agent" addressable without handing over its whole group.

    The key is shown ONCE at creation. Only an HMAC-SHA256 of it (peppered with
    settings.PI_RELAY_KEY_PEPPER) is stored, so a database leak does not leak usable keys.
    The key is ~290 bits of randomness, so a fast hash is correct here (no password
    stretching needed); comparison is constant-time.

    Access ends the moment any of these is true: key revoked, key expired, user inactive,
    user lost can_use_ai, group disabled, or the key's daily/monthly budget is spent.
    """

    PREFIX = "pirk"

    user = models.ForeignKey("accounts.User", related_name="ai_relay_keys", on_delete=models.CASCADE)
    # ONE key can reach SEVERAL groups (2026-09-27, owner): a technician signs in once and can
    # switch between IT and Coding with /group. Budgets stay per key, not per group.
    groups = models.ManyToManyField("core.AIAgentGroup", related_name="relay_keys")
    # ROLE-LEVEL SCOPE (owner, 2026-11-12): "agents" as well as groups. The bridge already
    # presents one model per role (rmm/<group>/<role>), so a key that lists members here reaches
    # ONLY those specialists, and the bare group model (rmm/<group>) exists only when the
    # orchestrator is among them. EMPTY = the whole group, exactly as before this change, so
    # every existing key keeps working untouched.
    members = models.ManyToManyField(
        "core.AIAgentGroupMember", related_name="relay_keys", blank=True,
        help_text="Optional: restrict the key to these roles. Empty = every role of its groups.",
    )
    # Which group the client should open on for this key. A hint only: it must also be one of
    # `groups` (or the public default) to be usable, so it can never widen access.
    default_group = models.ForeignKey(
        "core.AIAgentGroup", related_name="+", null=True, blank=True,
        on_delete=models.SET_NULL,
        help_text="Group the client opens on for this key (must be one the key can reach).",
    )
    label = models.CharField(max_length=100, blank=True, default="", help_text="e.g. 'Sean laptop'")
    # WHY THIS KEY EXISTS (owner, 2026-09-30): which computer / person / job it is for, and why
    # it was issued. A key with only a label and "created by manage.py" could not be explained.
    purpose = models.TextField(blank=True, default="")
    # Public half of the key (appears in the key string and in logs). Never secret.
    key_id = models.CharField(max_length=16, unique=True, db_index=True)
    secret_hash = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True)
    created_by = models.CharField(max_length=150, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.CharField(max_length=150, blank=True, default="")
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.CharField(max_length=64, blank=True, default="")
    # Spend caps in USD, enforced by the bridge from the spend ledger. Null = no cap.
    daily_budget_usd = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    monthly_budget_usd = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Simultaneous relay requests this key may run (enforced by the bridge). Null = the
    # bridge's server-wide default (PI_RELAY_MAX_CONCURRENT, 6). Per key, not per user: a
    # laptop running several subagents needs a higher cap than a single chat, and the cap
    # belongs to the key that will use it.
    max_concurrent = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Max simultaneous relay requests for this key. Blank = server default (6).",
    )
    # Optional comma-separated IPs/CIDRs the key may be used from. Empty = anywhere.
    allowed_ips = models.TextField(blank=True, default="")
    # "Send Pi RMM install" (2026-09-27): the key cannot be read back (hash only), so the
    # email carries a NEW secret for the same key_id. These record when/where it went.
    rotated_at = models.DateTimeField(null=True, blank=True)
    install_sent_at = models.DateTimeField(null=True, blank=True)
    install_sent_to = models.CharField(max_length=254, blank=True, default="")
    install_sent_by = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-created"]

    def __str__(self) -> str:
        slugs = ", ".join(self.groups.values_list("slug", flat=True)) or "-"
        return f"{self.PREFIX}_{self.key_id} ({self.user.username} / {slugs})"

    # ---- key material -----------------------------------------------------------------
    @classmethod
    def _hash(cls, full_key: str) -> str:
        import hashlib
        import hmac

        from django.conf import settings

        pepper = getattr(settings, "PI_RELAY_KEY_PEPPER", "")
        if not pepper:
            raise RuntimeError("PI_RELAY_KEY_PEPPER is not set in local_settings.py")
        return hmac.new(pepper.encode(), full_key.encode(), hashlib.sha256).hexdigest()

    @classmethod
    def issue(cls, *, user, label="", created_by="", expires_at=None,
              daily_budget_usd=None, monthly_budget_usd=None, allowed_ips="",
              max_concurrent=None):
        """Create a key. Returns (row, full_key). full_key is NEVER retrievable again.
        The caller sets `groups` afterwards (issue_key in core/relay.py does)."""
        import secrets
        import string

        alphabet = string.ascii_letters + string.digits
        while True:
            key_id = "".join(secrets.choice(alphabet) for _ in range(12))
            if not cls.objects.filter(key_id=key_id).exists():
                break
        secret = "".join(secrets.choice(alphabet) for _ in range(48))  # ~285 bits
        full_key = f"{cls.PREFIX}_{key_id}_{secret}"
        row = cls.objects.create(
            user=user, label=label, key_id=key_id, secret_hash=cls._hash(full_key),
            created_by=created_by, expires_at=expires_at, daily_budget_usd=daily_budget_usd,
            monthly_budget_usd=monthly_budget_usd, allowed_ips=allowed_ips or "",
            max_concurrent=max_concurrent,
        )
        return row, full_key

    def new_secret(self):
        """-> (full_key, secret_hash) for a fresh secret on THIS key_id. Not saved: the caller
        stores the hash only once the key has been delivered (so a failed email cannot lock
        the user out). The key_id stays, so budgets and spend history carry over."""
        import secrets
        import string

        alphabet = string.ascii_letters + string.digits
        secret = "".join(secrets.choice(alphabet) for _ in range(48))
        full_key = f"{self.PREFIX}_{self.key_id}_{secret}"
        return full_key, self._hash(full_key)

    @classmethod
    def parse(cls, full_key: str):
        """-> key_id or None. Shape check only; says nothing about validity."""
        import re

        m = re.fullmatch(rf"{cls.PREFIX}_([A-Za-z0-9]{{12}})_([A-Za-z0-9]{{48}})", str(full_key or "").strip())
        return m.group(1) if m else None

    def matches(self, full_key: str) -> bool:
        import hmac

        return hmac.compare_digest(self.secret_hash, self._hash(str(full_key or "").strip()))

    def ip_allowed(self, ip: str) -> bool:
        import ipaddress

        rules = [r.strip() for r in (self.allowed_ips or "").split(",") if r.strip()]
        if not rules:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        for r in rules:
            try:
                if addr in ipaddress.ip_network(r, strict=False):
                    return True
            except ValueError:
                continue
        return False

    @property
    def ledger_prefix(self) -> str:
        """Spend-ledger session ids for this key start with this (see the bridge relay)."""
        return f"relay-{self.key_id}-"



class AIRelayKeyUse(models.Model):
    """WHERE A RELAY KEY IS USED (owner, 2026-09-30): one row per (key, source IP), updated on
    every verification the bridge asks for. `last_used_ip` alone could only ever say
    "127.0.0.1" or one address - never the history, never which client."""

    key = models.ForeignKey("core.AIRelayKey", related_name="uses", on_delete=models.CASCADE)
    ip = models.CharField(max_length=64)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    times = models.PositiveIntegerField(default=1)
    client = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        unique_together = ("key", "ip")
        ordering = ["-last_seen"]


class AIAutomationApproval(models.Model):
    """A TECHNICIAN (or support contact) saying GO, on a plan they were shown first.

    Owner, 2026-09-28:
      "it can be approved by a tech... in the ai-decision area of the notes in the ticket...
       basically it would allow a tech to approve the workflow / take them to a window where it
       can watch the AI work & scripts run / and see the output live... so it doesn't just have to
       be support contact approval... it can be tech approval"
      "when the tech get's take to the area where it works on things... it will be told what its
       about to do first... that way the tech can review before you say go"

    So this is NOT a blanket permission for a subject. It is approval of ONE PLAN for ONE TICKET,
    reviewed on screen first. Both digests are stored for that reason:

      rule_digest - the version of the rule the plan was written under. Edit the rule and every
                    outstanding approval stops matching: approving rule A must never authorise B.
      plan_digest - the exact steps the approver read. Regenerate the plan and it goes back for
                    review rather than running something nobody approved.

    An approval can be given by a support contact for the customer (customer-side authorisation,
    via a signed single-use token) or by one of our own technicians (authenticated, in the AI
    Decision window). Rules that change a customer ACCOUNT can narrow the gate themselves with the
    `approved_by_support_contact` condition. Expiry is enforced in code, so no cleanup job is
    needed - the same approach as a session capability grant.

    This records nothing about whether the work happened: the run's own ledger covers that.
    """

    CAPACITY = (
        ("technician", "One of our technicians"),
        ("support_contact", "A support contact for the customer"),
    )

    ticket_ref = models.CharField(max_length=120, db_index=True)
    subject = models.ForeignKey(
        "core.AITicketAutomationSubject", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="approvals",
    )
    rule_digest = models.CharField(max_length=64)
    plan = models.JSONField(default=dict, blank=True)
    plan_digest = models.CharField(max_length=64)
    proposed_by = models.CharField(max_length=150, blank=True, default="")
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.CharField(max_length=150, blank=True, default="")
    approver_capacity = models.CharField(max_length=20, choices=CAPACITY, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    declined_by = models.CharField(max_length=150, blank=True, default="")
    decline_reason = models.CharField(max_length=200, blank=True, default="")
    revoked_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        # name pinned to what migration 0137 created in the database (avoids a rename migration)
        indexes = [
            models.Index(
                fields=["ticket_ref", "subject"], name="core_aiauto_ticket__7f1a3c_idx"
            )
        ]


class AISessionCapability(models.Model):
    """A PER-SESSION grant of a chat capability an admin makes for a technician (owner, 2026-09-27).

    Why this exists: the switches in a chat window's hamburger - Write mode, Auto-approve,
    Auto-credential, Auto-TOTP, customer email - are gated by the user's ROLE
    (can_use_ai_mutate, can_use_ai_autoapprove, ...). That is the right default, but it has no
    middle ground: a technician whose role lacks a switch cannot have it for one ticket where an
    admin decides it is warranted. The only alternatives were "change their role for everything"
    or "give them nothing".

    A grant is: one user + one scope (this ticket, this device, or everywhere) + a set of caps,
    with an expiry and an audit trail (who granted it, when, and why in `note`). It can only ever
    ADD to what the role already allows - a grant cannot take a capability away - and every
    capability it hands over is still subject to the approval prompts, the judge and the
    credential gate underneath. Expiry is enforced here; nothing needs a background job.
    """

    SCOPE_TICKET = "ticket"
    SCOPE_DEVICE = "device"
    SCOPE_ALL = "all"
    SCOPES = [
        (SCOPE_TICKET, "One ticket"),
        (SCOPE_DEVICE, "One device"),
        (SCOPE_ALL, "Everywhere (standing)"),
    ]

    user = models.ForeignKey("accounts.User", related_name="ai_session_caps", on_delete=models.CASCADE)
    scope_kind = models.CharField(max_length=10, choices=SCOPES, default=SCOPE_TICKET)
    # Ticket ref ("TICKET/61884"), agent id, or "" for SCOPE_ALL. Stored as given so it matches
    # the bridge's live-session keys (decision:TICKET/61884, or the agent id).
    scope_ref = models.CharField(max_length=100, blank=True, default="", db_index=True)
    caps = models.JSONField(default=list, blank=True)
    note = models.CharField(max_length=200, blank=True, default="")
    granted_by = models.CharField(max_length=150, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-created"]
        indexes = [models.Index(fields=["user", "scope_kind", "scope_ref"])]

    def __str__(self) -> str:
        caps = ",".join(self.caps or [])
        return f"{self.user.username} {self.scope_kind}:{self.scope_ref or '*'} [{caps}]"

    @property
    def active(self) -> bool:
        if self.revoked_at:
            return False
        from django.utils import timezone

        return self.expires_at is None or self.expires_at > timezone.now()

class AITask(BaseAuditModel):
    SCHEDULE_INTERVAL = "interval"
    SCHEDULE_DAILY = "daily"
    SCHEDULE_WEEKLY = "weekly"
    SCHEDULE_MONTHLY = "monthly"
    SCHEDULE_ONCE = "once"
    SCHEDULE_CHOICES = [
        (SCHEDULE_INTERVAL, "Interval"),
        (SCHEDULE_DAILY, "Daily"),
        (SCHEDULE_WEEKLY, "Weekly"),
        (SCHEDULE_MONTHLY, "Monthly"),
        (SCHEDULE_ONCE, "One time"),
    ]

    THRESHOLD_CHOICES = [
        ("never", "Never alert"),
        ("warning", "Alert on Warning or Alert"),
        ("alert", "Alert only on Alert"),
    ]

    name = models.CharField(max_length=255)
    # PRIMARY machine: the one this task is created/listed on (AI Tasks tab, dedup,
    # history keying). Unchanged from before multi-machine support existed.
    agent = models.ForeignKey(
        "agents.Agent", related_name="ai_tasks", on_delete=models.CASCADE
    )
    # Optional operator-written note on what the PRIMARY machine's role/job is in this
    # task. Blank is fine (ordinary single-machine tasks never need it).
    primary_role = models.CharField(max_length=400, blank=True, default="")
    # Multi-machine mode (optional). ADDITIONAL machines beyond the primary, each an
    # {agent_id, role} object - mirrors the interactive multi-machine chat's shape
    # (agents/views.py PiMultiSession) so the SAME buildTools({machines}) mechanism in
    # the bridge targets them: every device tool gains a required `machine` parameter
    # and the model must name one of the roster's labels to act on it. Empty list =
    # ordinary single-machine task (the pre-existing behavior, unchanged).
    # See docs/SCHEDULING.md in the pi-ai-helpdesk repo for how to author a
    # multi-machine task's prompt (role-labels, sequencing, failure handling).
    machines = models.JSONField(default=list, blank=True)  # [{agent_id, role}]
    prompt = models.TextField()
    model = models.ForeignKey(
        "core.AIModel", null=True, blank=True, on_delete=models.SET_NULL
    )
    enabled = models.BooleanField(default=True)
    allow_mutating = models.BooleanField(default=False)

    # Whether THIS task may email the customer, and how technical that email should be.
    # Unattended runs hold no `customer` capability by default (see capabilities.js): an
    # AI task cannot contact a customer unless whoever authored it says so here.
    #   none      - no customer email at all (default)
    #   general   - findings and impact in plain language, no engineering internals
    #   technical - full engineering detail; suits project/build engagements
    # How technical to be is the author's judgement, not the model's, and not a global
    # policy - hence per task.
    reply_register = models.CharField(max_length=10, default="none")  # none|general|technical

    # run mode: "now" = one-shot (disables after run), "schedule" = recurring
    run_mode = models.CharField(max_length=20, default="schedule")  # now|schedule
    schedule_type = models.CharField(
        max_length=20, choices=SCHEDULE_CHOICES, default=SCHEDULE_INTERVAL
    )
    interval_minutes = models.PositiveIntegerField(default=60)
    run_time = models.TimeField(null=True, blank=True)  # daily/weekly/monthly/once
    weekly_days = ArrayField(  # 0=Mon .. 6=Sun
        base_field=models.PositiveSmallIntegerField(),
        size=7,
        null=True,
        blank=True,
        default=list,
    )
    monthly_day = models.PositiveSmallIntegerField(null=True, blank=True)  # 1-31
    # WHICH CLOCK `run_time` IS ON.
    #
    # "Daily at 03:00" is meaningless without saying whose 03:00. Until now the scheduler
    # localised with Django's TIME_ZONE (UTC on this install), so a task authored as an
    # overnight maintenance window fired at 03:00 UTC - 04:00 in London in summer, 22:00
    # the previous evening in New York - while the UI showed a bare "03:00" and named no
    # zone at all. That is the kind of quiet mismatch that puts a disruptive check in the
    # middle of a customer's working day.
    #
    # Blank means "the device's own timezone" (agent.timezone, which itself falls back to
    # CoreSettings.default_time_zone) - the right default for an MSP: a maintenance window
    # belongs to the site it runs on, not to the server that dispatches it. An explicit
    # value pins the task to one zone regardless of where the machine is, which is what
    # you want for a task tied to a business process rather than to a device.
    #
    # Existing tasks were migrated to an explicit "UTC" so nothing changed the day this
    # shipped: a task that had been running at 03:00 UTC still runs at 03:00 UTC, now
    # visibly so. Only tasks created afterwards follow the device.
    schedule_timezone = models.CharField(max_length=64, blank=True, default="")
    run_at = models.DateTimeField(null=True, blank=True)  # computed target for one-time
    next_run = models.DateTimeField(null=True, blank=True)  # computed for recurring

    alert_threshold = models.CharField(
        max_length=20, choices=THRESHOLD_CHOICES, default="alert"
    )

    # result of the most recent run
    last_run = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, null=True, blank=True)  # ok/warning/alert/error
    last_summary = models.TextField(null=True, blank=True)
    last_output = models.TextField(null=True, blank=True)

    def __str__(self) -> str:
        extra = f" +{len(self.machines)}" if self.machines else ""
        return f"{self.name} ({self.agent.hostname}{extra})"

    @property
    def is_multi(self) -> bool:
        return bool(self.machines)

    @property
    def effective_timezone(self) -> str:
        """The zone `run_time` is actually interpreted in - never blank.

        One resolver, used by the scheduler AND reported to the UI, so what the operator
        reads is by construction the clock the task really runs on.
        """
        if self.schedule_timezone:
            return self.schedule_timezone
        try:
            return self.agent.timezone
        except Exception:
            from core.utils import get_core_settings

            return get_core_settings().default_time_zone

    def secondary_agent_ids(self):
        """agent_ids of the additional (non-primary) machines, in order, deduped."""
        seen = []
        for m in self.machines or []:
            aid = str((m or {}).get("agent_id") or "").strip()
            if aid and aid != self.agent.agent_id and aid not in seen:
                seen.append(aid)
        return seen

    @staticmethod
    def serialize(obj):
        from .serializers import AITaskSerializer

        return AITaskSerializer(obj).data


class AITaskRun(models.Model):
    # a run belongs to either a scheduled task or a bulk command; agent is always set
    task = models.ForeignKey(
        "core.AITask", related_name="runs", on_delete=models.CASCADE, null=True, blank=True
    )
    bulk = models.ForeignKey(
        "core.BulkAICommand", related_name="runs", on_delete=models.CASCADE, null=True, blank=True
    )
    agent = models.ForeignKey(
        "agents.Agent", related_name="ai_runs", on_delete=models.CASCADE, null=True, blank=True
    )
    run_id = models.CharField(max_length=64, unique=True)  # correlates live progress
    # groups all per-machine runs of a single bulk dispatch, so a finalizer can
    # compile ONE combined report after the whole batch finishes.
    batch_id = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    triggered_by = models.CharField(max_length=32, default="schedule")  # schedule|manual|bulk|scheduled_action
    # Freeform label for one-shot AI-scheduled actions (no parent AITask/Bulk).
    # Shown in AI History as source_name so completed purple jobs remain visible forever.
    action_label = models.CharField(max_length=255, blank=True, default="")
    ticket_ref = models.CharField(max_length=100, blank=True, default="")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, default="running")  # running/ok/warning/alert/error
    summary = models.TextField(null=True, blank=True)
    output = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    @property
    def source(self) -> str:
        if self.bulk_id:
            return "bulk"
        if self.task_id:
            return "task"
        if self.triggered_by == "scheduled_action" or self.action_label:
            return "scheduled"
        return "chat"

    @property
    def source_name(self) -> str:
        if self.bulk_id:
            return self.bulk.name
        if self.task_id:
            return self.task.name
        if self.action_label:
            return self.action_label
        return ""

    def get_agent(self):
        if self.agent_id:
            return self.agent
        if self.task_id:
            return self.task.agent
        return None

    def __str__(self) -> str:
        return f"{self.source_name} @ {self.started_at} [{self.status}]"


class BulkAICommand(BaseAuditModel):
    SCHED_INTERVAL = "interval"
    SCHED_DAILY = "daily"
    SCHED_WEEKLY = "weekly"
    SCHED_MONTHLY = "monthly"
    SCHED_CHOICES = [
        (SCHED_INTERVAL, "Every N hours"),
        (SCHED_DAILY, "Daily"),
        (SCHED_WEEKLY, "Weekly"),
        (SCHED_MONTHLY, "Monthly"),
    ]
    THRESHOLD_CHOICES = [
        ("never", "Never alert"),
        ("warning", "Alert on Warning or Alert"),
        ("alert", "Alert only on Alert"),
    ]

    name = models.CharField(max_length=255)
    prompt = models.TextField()
    # Optional: when set, after the whole batch finishes a single finalizer run
    # compiles ONE combined report (given every machine's result) following this
    # instruction + the HELPDESK POLICY. Empty = no combined report.
    report_prompt = models.TextField(blank=True, default="")
    model = models.ForeignKey(
        "core.AIModel", null=True, blank=True, on_delete=models.SET_NULL
    )
    enabled = models.BooleanField(default=True)
    allow_mutating = models.BooleanField(default=False)
    alert_threshold = models.CharField(
        max_length=20, choices=THRESHOLD_CHOICES, default="alert"
    )

    # run mode: "now" = one-shot (disables itself after running), "schedule" = recurring
    run_mode = models.CharField(max_length=20, default="schedule")  # now|schedule
    # schedule
    schedule_type = models.CharField(
        max_length=20, choices=SCHED_CHOICES, default=SCHED_INTERVAL
    )
    interval_hours = models.PositiveIntegerField(default=24)
    run_time = models.TimeField(null=True, blank=True)  # daily/weekly/monthly
    weekly_days = ArrayField(  # 0=Mon .. 6=Sun
        base_field=models.PositiveSmallIntegerField(),
        size=7,
        null=True,
        blank=True,
        default=list,
    )
    monthly_day = models.PositiveSmallIntegerField(null=True, blank=True)  # 1-31
    next_run = models.DateTimeField(null=True, blank=True)

    # targets (mirrors bulk command); target also supports "filter"
    target = models.CharField(max_length=20, default="all")  # all/client/site/agents/filter
    # dynamic filter rules for target=="filter". New shape: a list of GROUPS,
    # each {match: "all"|"any", conditions: [{field, op, value}, ...]}. Old shape
    # (a flat list of {field, op, value}) is still accepted and treated as one
    # AND group. Groups are combined using filter_match below.
    filters = models.JSONField(default=list, blank=True)
    # how to combine the filter GROUPS: "all" = AND, "any" = OR.
    filter_match = models.CharField(max_length=8, default="any")
    # agent_ids explicitly excluded from the resolved target set, even if they
    # match the filter/client/site/all selection.
    exclude_agent_ids = models.JSONField(default=list, blank=True)
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.SET_NULL
    )
    site = models.ForeignKey(
        "clients.Site", null=True, blank=True, on_delete=models.SET_NULL
    )
    agents = models.ManyToManyField("agents.Agent", blank=True, related_name="bulk_ai_commands")
    mon_type = models.CharField(max_length=20, default="all")  # all/servers/workstations
    os_type = models.CharField(max_length=20, default="all")  # all/windows/linux/darwin

    # results
    last_run = models.DateTimeField(null=True, blank=True)
    last_run_count = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return self.name

    @staticmethod
    def serialize(obj):
        from .serializers import BulkAICommandSerializer

        return BulkAICommandSerializer(obj).data


class AITicketState(models.Model):
    """Per-ticket state for the helpdesk-agnostic AI ticket automation.

    One row per helpdesk ticket the poller has seen. This is the internal
    dedup/audit record ("which tickets have we looked at"); human-visible
    ownership stays in the helpdesk itself. ticket_ref is a string so any
    ticketing system's id/number works.

    Phase 1 (SHADOW): the AI only classifies and posts a staff-only internal
    note draft; statuses beyond that exist for later phases.
    """

    ticket_ref = models.CharField(max_length=100, unique=True)
    subject = models.CharField(max_length=400, blank=True, default="")
    requester = models.CharField(max_length=255, blank=True, default="")
    is_alert = models.BooleanField(default=False)
    # new | baseline | skipped_out_of_scope | triaging | triaged | error
    # (later phases: claimed, awaiting_customer, working, resolved, escalated, handed_off)
    status = models.CharField(max_length=30, default="new")

    # AUTOMATION HAS STOOD DOWN ON THIS TICKET - permanently, until a human clears it.
    #
    # Owner, 2026-09-28: "if the customer reply's back for anything under advise that is anything
    # other than thank you, then we should not continue working on it with automation again and
    # leave it for a tech."
    #
    # A status was not enough for this. The poller re-triages a ticket whenever new activity
    # arrives, triage re-marks it "triaged", and the automation then runs again - so the stand-down
    # has to be a fact about the ticket that survives re-triage, not a status that gets overwritten.
    # Set when: the customer says it is not fixed; the customer replies with anything that is not a
    # thank-you; or a reviewed fix broke while running.
    automation_stood_down = models.BooleanField(default=False)
    stood_down_reason = models.CharField(max_length=200, blank=True, default="")
    stood_down_at = models.DateTimeField(null=True, blank=True)
    # alert_clean | alert_actionable | regular | unknown
    classification = models.CharField(max_length=40, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    proposed_action = models.TextField(blank=True, default="")
    # helpdesk-side last-change marker we processed (write_date or similar)
    last_change_seen = models.CharField(max_length=64, blank=True, default="")
    # Highest helpdesk message id we've processed. Re-triage happens when a NEWER
    # message from a non-AI author (customer/tech) appears - the resume loop.
    last_message_id = models.PositiveBigIntegerField(default=0)
    assignee_seen = models.CharField(max_length=120, blank=True, default="")
    # HELD BEHIND ANOTHER TICKET (owner, 2026-09-17): "if another ticket comes in at the
    # same time for a triage that is already being worked on... it should be put on hold
    # until the other ticket is done... once done they should all be auto ai closed."
    #
    # duplicate_of names the ticket doing the work; held_fingerprint is the THING being
    # worked, so the sweep can find every ticket waiting on it without re-deriving the
    # matching rules.
    duplicate_of = models.CharField(max_length=100, blank=True, default="", db_index=True)
    held_fingerprint = models.CharField(max_length=64, blank=True, default="", db_index=True)
    # Whether we've done the one-time company/contact correction on this ticket.
    # After the first check we leave the partner alone (respect manual edits).
    partner_checked = models.BooleanField(default=False)
    # When the AI last actually TRIAGED/worked this ticket (distinct from `updated`,
    # which auto-bumps on any bookkeeping save). Drives the console's "Last worked".
    last_triaged = models.DateTimeField(null=True, blank=True)
    error_detail = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status"])]

    def __str__(self) -> str:
        return f"{self.ticket_ref} [{self.status}]"


# Canonical procedure categories. The miner + the UI pick from this fixed list so the
# category taxonomy can't fragment into near-duplicates ("Email" vs "Email / Security").
PROCEDURE_CATEGORIES = [
    "Active Directory", "Microsoft 365", "Email", "Security", "Networking", "Phones/VoIP",
    "Printers", "Backups", "Hardware", "Software", "QuickBooks", "Cloud Applications",
    "Desktop Support", "General",
]
_PROC_CAT_ALIASES = {
    "active directory / microsoft 365": "Active Directory",
    "microsoft 365 / email": "Microsoft 365",
    "email / security": "Email", "email/security": "Email",
    "networking / voip": "Networking", "networking/voip": "Networking",
    "backups/performance": "Backups", "backups / performance": "Backups",
    "software/licensing": "Software", "software / licensing": "Software",
    "general it / asset management": "General", "general it": "General", "asset management": "General",
    "phones/voip": "Phones/VoIP", "phones / voip": "Phones/VoIP", "voip": "Phones/VoIP", "phones": "Phones/VoIP",
    "m365": "Microsoft 365", "office 365": "Microsoft 365", "o365": "Microsoft 365",
    "printer": "Printers", "printing": "Printers",
    "backup": "Backups", "ad": "Active Directory",
}


def normalize_procedure_category(cat):
    """Map a free-form category to the canonical taxonomy so the list stays tidy."""
    import re as _re

    c = (cat or "").strip()
    if not c:
        return "General"
    key = c.lower()
    canon_lower = {x.lower(): x for x in PROCEDURE_CATEGORIES}
    if key in canon_lower:
        return canon_lower[key]
    if key in _PROC_CAT_ALIASES:
        return _PROC_CAT_ALIASES[key]
    # try the first segment before a separator ("Email / Security" -> "Email")
    first = _re.split(r"[/,;|]", c)[0].strip().lower()
    if first in canon_lower:
        return canon_lower[first]
    if first in _PROC_CAT_ALIASES:
        return _PROC_CAT_ALIASES[first]
    # last resort: a canonical name contained in the text
    for low, canon in canon_lower.items():
        if low in key:
            return canon
    return c  # unknown - keep trimmed as-is


class AIProcedure(models.Model):
    """A reusable, helpdesk-AGNOSTIC troubleshooting PROCEDURE: symptom -> root cause
    -> fix -> verification, plus the vendor/app keywords it applies to.

    Built by the AI (mining how closed tickets were resolved + capturing its own
    resolutions) and fully editable by humans in the Ticket Console. This is the
    compounding knowledge asset that later gates confident auto-resolution: a match to
    an APPROVED, high-occurrence procedure is what makes unattended handling safe.

    Lives in the RMM DB (not the helpdesk) on purpose - it must outlive any one
    ticketing system and carry structured fields the AI can match + score against.
    """

    ORIGIN = (
        ("ai_mined", "AI mined from closed tickets"),
        ("ai_resolution", "AI captured on resolve"),
        ("human", "Human authored"),
    )
    STATUS = (("draft", "Draft"), ("approved", "Approved"), ("retired", "Retired"))

    title = models.CharField(max_length=300)
    category = models.CharField(max_length=100, blank=True, default="")
    # space/comma-separated vendor/app/os keywords used for matching
    # (e.g. "toshiba mfp printer pcl excel")
    applies_to = models.CharField(max_length=400, blank=True, default="")
    symptom = models.TextField(blank=True, default="")
    root_cause = models.TextField(blank=True, default="")
    fix = models.TextField(blank=True, default="")
    verification = models.TextField(blank=True, default="")
    occurrence_count = models.PositiveIntegerField(default=1)
    source_ticket_refs = models.JSONField(default=list, blank=True)
    first_seen = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    confidence = models.CharField(max_length=10, default="low")  # low | medium | high
    origin = models.CharField(max_length=20, choices=ORIGIN, default="ai_mined")
    status = models.CharField(max_length=10, choices=STATUS, default="draft")
    updated_by = models.CharField(max_length=120, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    # ---- DETERMINISTIC HALF -------------------------------------------------
    # A procedure is not only advice for the model: when it can state, declaratively,
    # how to RECOGNISE its condition, the engine can rule on that condition without a
    # model call at all. This is what keeps vendor knowledge as DATA a technician can
    # read and approve, instead of hand-written rules in a code box that only a developer
    # can extend (the previous shape: 3 bespoke rules, one product each, growing forever).
    #
    # `match` is declarative BY DESIGN - patterns and required phrases, never an
    # expression to evaluate. A procedure that cannot be reviewed on sight by the person
    # approving it is not reviewable at all.
    #   {
    #     "subject_regex": "^\\[Warning\\]\\s*Backup Configuration Job\\b",
    #     "body_all":  ["phrase that must appear", ...],      # every one required
    #     "body_any":  ["fingerprint", ...],                  # at least one required
    #     "body_none": ["phrase that disqualifies", ...],     # none may appear
    #     "sender_regex": "",
    #     "identity": {"host_regex": "Configuration Backup for\\s+([\\w.-]+)"}
    #   }
    match = models.JSONField(default=dict, blank=True)

    # Stable identity for a RECURRING condition, so repeats can be recognised as the same
    # thing rather than as new work. Blank = this procedure is advice only.
    condition_key = models.CharField(max_length=120, blank=True, default="")

    # What proves it. `notification`: the report states the cause of its own warning, so the
    # report is the evidence. `device`: run the read-only probe below and judge that.
    # `none`: advice only, no automatic ruling.
    EVIDENCE = (("none", "Advice only"), ("notification", "The notification proves it"),
                ("device", "Read-only probe on the device"))
    evidence = models.CharField(max_length=20, choices=EVIDENCE, default="none")
    # {"shell": "powershell", "script": "...", "timeout": 60, "expect_regex": "..."}
    probe = models.JSONField(default=dict, blank=True)

    # The deterministic ruling once matched. Mirrors the verdicts the alert path already
    # understands, plus the case this was built for: a real gap the CUSTOMER must close.
    DISPOSITION = (
        ("", "None (advice only)"),
        ("benign", "Proven harmless - may be cancelled"),
        ("customer_action", "Real, and the customer must act"),
        ("our_action", "Real, and we must act"),
        ("needs_human", "Cannot be ruled automatically"),
    )
    disposition = models.CharField(max_length=20, choices=DISPOSITION, blank=True, default="")

    # What to do when the SAME condition arrives again.
    #   {"advise_once": true, "suppress_repeats": true, "resolve_after_days": 7,
    #    "follow_up_after_days": 14}
    repeat_policy = models.JSONField(default=dict, blank=True)

    # "How long does this job take WITHOUT AI?" - the baseline for time-saved. Authored by a
    # human who knows the work: there is no pre-AI timing data to derive it from, so it stays
    # blank until someone fills it in rather than being invented.
    baseline_minutes = models.FloatField(null=True, blank=True)

    # Belt: the engine only ACTS (suppresses, cancels) on a procedure whose author ticked
    # this AND whose status is approved. Default off, so a mined draft can carry a
    # disposition without that disposition being live.
    auto_enabled = models.BooleanField(default=False)

    # ---- CONSOLIDATION (2026-09-15) --------------------------------------------
    # 486 mined procedures had grown into five near-copies of the same fix and prose full
    # of one customer's hostnames. The owner's rule: procedures are GLOBAL (how a kind of
    # problem is fixed anywhere); a customer's specifics belong in their KB. So the library
    # was consolidated - duplicates merged into one canonical procedure, customer-specific
    # detail lifted out - and every procedure scored.
    #
    # `score` (0-100) is how sure we are the procedure is correct, complete and general.
    # It is the model's rating of the merged text, CAPPED by evidence: a fix seen once
    # cannot score above 70 however well it reads; twice 80; 3-4 times 90. >=95 is
    # auto-approved - the owner's threshold - which by construction needs 5+ real tickets
    # behind it AND a text the reviewer rated near-certain.
    score = models.PositiveSmallIntegerField(default=0)
    score_reason = models.CharField(max_length=400, blank=True, default="")
    # A retired duplicate points at the procedure that absorbed it. Nothing is deleted:
    # the original text, tickets and counts stay on the retired row for audit and undo.
    merged_into = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="absorbed",
    )
    # Customer-specific detail lifted OUT of the global text so it is not lost:
    # [{"company": "Omega Design", "detail": "SendPlot host is ENG1-DEV; scripts on Desktop"}]
    # Belongs in that company's KB; kept here until someone moves it.
    company_specifics = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["category"]),
            models.Index(fields=["status"]),
            models.Index(fields=["condition_key"]),
        ]
        ordering = ["-updated"]

    def __str__(self) -> str:
        return f"{self.title} [{self.status}]"

    def maybe_auto_approve(self, core=None) -> bool:
        """Approve if BOTH global gates are cleared. Returns True if the status changed.

        Never touches retired/rejected rows, and never demotes: a human's approval stands
        even if a later re-score would not have earned it.
        """
        if self.status in ("retired", "rejected", "approved"):
            return False
        if core is None:
            from core.utils import get_core_settings

            core = get_core_settings()
        need_score = int(getattr(core, "ai_procedure_auto_approve_score", 95) or 0)
        need_seen = int(getattr(core, "ai_procedure_auto_approve_seen", 5) or 0)
        if int(self.score or 0) >= need_score and int(self.occurrence_count or 0) >= need_seen:
            self.status = "approved"
            self.updated_by = (self.updated_by or "") if self.updated_by == "consolidation" else "auto-approve"
            return True
        return False

    @property
    def is_live_rule(self) -> bool:
        """May the engine rule on this procedure without asking a model?"""
        return bool(
            self.status == "approved"
            and self.auto_enabled
            and self.condition_key
            and self.disposition
            and isinstance(self.match, dict)
            and self.match
        )


class AIReportSchedule(models.Model):
    """A report the operator defined: what it covers, who gets it, and when it runs.

    The two reports that existed were hard-wired - one daily activity brief, one daily open-ticket
    review, each with its own settings block and its own beat entry. Wanting a weekly or a monthly
    view, or the same report for a different team, meant a code change. A schedule is data instead:
    add, edit and delete them, and the dispatcher works out what is due.
    """

    KIND = (
        ("activity", "Activity report - what happened"),
        ("open_tickets", "Open-ticket review - what could be done"),
        ("tech_productivity", "Technician Productivity Analysis - how each tech is doing"),
        ("ai_spend", "AI Spend - what the AI cost, from the spend ledger"),
        # Per-ticket verdict: would the AI have worked this unattended, using which
        # procedure, and what is blocking it. Read-only by design -- it arms nothing and
        # touches no ticket, so it can run daily while trust is still being built.
        ("autowork_readiness", "AI Auto-work Readiness - would it work each ticket alone"),
        # Proposes 2-3 Ticket Automation Subjects a day from the tickets that arrived, each
        # approvable from a link in the email. See AITicketAutomationSubject.
        ("automation_subjects", "Ticket Automation Subjects - what to automate next"),
    )
    CADENCE = (
        ("daily", "Every day"),
        ("weekdays", "Weekdays only (Mon-Fri)"),
        ("weekly", "Once a week"),
        ("monthly", "Once a month"),
    )

    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=32, choices=KIND, default="activity")
    enabled = models.BooleanField(default=True)

    cadence = models.CharField(max_length=12, choices=CADENCE, default="daily")
    run_at = models.CharField(max_length=5, default="07:55")      # HH:MM, in the deployment's zone
    weekday = models.PositiveSmallIntegerField(default=0)          # 0=Mon .. 6=Sun, for weekly
    day_of_month = models.PositiveSmallIntegerField(default=1)     # 1..28, for monthly

    # What period the report covers. Blank follows the cadence (daily 24h, weekly 7d, monthly 30d),
    # which is what people usually mean, while still allowing "a weekly email about the last 24h".
    window_hours = models.PositiveIntegerField(null=True, blank=True)

    recipients = models.CharField(max_length=500, blank=True, default="")
    # Per-report knobs: {"all_teams": true, "include_assigned": true, "ai_summary": true,
    #                    "team_ids": [1,3], "prompt": "..."}
    options = models.JSONField(default=dict, blank=True)

    last_run = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=1000, blank=True, default="")
    created_by = models.CharField(max_length=150, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "run_at", "name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.get_cadence_display()} {self.run_at})"

    @property
    def effective_window_hours(self) -> int:
        if self.window_hours:
            return int(self.window_hours)
        return {"daily": 24, "weekdays": 24, "weekly": 24 * 7, "monthly": 24 * 30}.get(self.cadence, 24)

    def due_at(self, now):
        """The most recent moment this schedule was supposed to fire, at or before `now`.

        Returned rather than a boolean so the caller can also tell whether it has already run for
        that occurrence - which is what stops a five-minute tick sending the same report twelve
        times, and what lets a missed window be picked up late rather than skipped silently.
        """
        from datetime import timedelta

        try:
            hh, mm = [int(x) for x in str(self.run_at).split(":")[:2]]
        except Exception:
            return None
        today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if self.cadence in ("daily", "weekdays"):
            occ = today if now >= today else today - timedelta(days=1)
            if self.cadence == "weekdays":
                while occ.weekday() > 4:
                    occ -= timedelta(days=1)
            return occ
        if self.cadence == "weekly":
            occ = today
            delta = (occ.weekday() - int(self.weekday)) % 7
            occ -= timedelta(days=delta)
            if occ > now:
                occ -= timedelta(days=7)
            return occ
        if self.cadence == "monthly":
            dom = max(1, min(28, int(self.day_of_month or 1)))
            occ = today.replace(day=dom)
            if occ > now:
                occ = (occ.replace(day=1) - timedelta(days=1)).replace(
                    day=dom, hour=hh, minute=mm, second=0, microsecond=0)
            return occ
        return None


class TicketWorkEntry(models.Model):
    """Append-only ledger of WORK DONE - who, on what, for how long, and how we know.

    Why a ledger and not a computed number: the daily brief estimated tech time from a
    per-message heuristic over helpdesk messages, which cannot see the AI chats where most of
    the work now happens. Measured against the transcripts it was out by an order of magnitude
    - one ticket took 35 measured minutes on a day the report claimed 26 minutes in total. A
    number nobody can reconstruct is worse than no number, so every row carries its own method
    and evidence.

    Rules (owner's, 2026-07-26):
      * A human driving an AI session owns that time. The AI was the tool.
      * PARALLEL WORK COUNTS IN FULL. Three windows for fifteen minutes is forty-five minutes
        of work, not fifteen - working several tickets at once is throughput, not double
        counting. Overlap is recorded for visibility, never deducted.
      * Corrections are new rows (`superseded_by`), never edits, so any past report can be
        re-derived exactly.
      * Human minutes and AI minutes are never summed into one figure.
      * Time saved = an authored baseline for that class of work MINUS the time actually
        worked, stored apart from the measured columns because it is an estimate.
    """

    ACTOR_KIND = (
        ("tech", "Technician working directly"),
        ("tech_via_ai", "Technician driving the AI"),
        ("ai_unattended", "AI with nobody driving"),
    )
    SURFACE = (
        ("ticket_chat", "Ticket (AI-decision) chat"),
        ("device_chat", "Device chat / pichat"),
        ("helpdesk_direct", "Worked directly in the helpdesk"),
        ("unattended_task", "Scheduled AI task"),
        ("verifier", "Alert verifier"),
        ("condition_engine", "Known-condition engine"),
        ("rmm_activity", "Working in RMM (remote sessions, device work)"),
        # The Odoo AI panel. Always a technician DRIVING the AI, never unattended,
        # so its entries are actor_kind="tech_via_ai" and the minutes land in
        # human_minutes: the tech really was working, the AI was the tool.
        ("odoo_ai", "Odoo AI panel (CRM / quotations)"),
        # The PI addon: a technician's own pi (laptop, server) running on the RMM's agent groups
        # through the pi relay. Also always a technician driving (tech_via_ai, human_minutes).
        # What the work cost is the same money as the "relay" rows of AISpendEntry; each entry
        # carries its burst's share in evidence["cost_usd"] so the ledger row says both.
        ("relay", "PI addon (pi relay)"),
    )
    CONFIDENCE = (
        ("measured", "Measured from timestamps"),
        ("sessionized", "Derived from event bursts"),
        ("estimated", "Estimated - no duration evidence"),
    )

    # Blank ticket_ref = real work that was not against a ticket (a device chat where the tech
    # actually did something). It still counts as time worked; it just has no ticket to bill to.
    ticket_ref = models.CharField(max_length=100, blank=True, default="", db_index=True)
    agent_id = models.CharField(max_length=200, blank=True, default="")

    actor_kind = models.CharField(max_length=20, choices=ACTOR_KIND)
    # IDENTITY IS THE USER ID. A username is a label people change - one rename forked a
    # technician's history into three fragments and made a full week of his work invisible.
    # The FK is the join; the two strings below are a readable snapshot of who it was at the
    # time, kept so a deleted account still shows a name instead of a blank.
    actor_user = models.ForeignKey("accounts.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="work_entries")
    actor_username = models.CharField(max_length=150, blank=True, default="")
    actor_display = models.CharField(max_length=200, blank=True, default="")
    surface = models.CharField(max_length=20, choices=SURFACE)

    started_at = models.DateTimeField()
    ended_at = models.DateTimeField()
    human_minutes = models.FloatField(null=True, blank=True)
    ai_minutes = models.FloatField(default=0)

    confidence = models.CharField(max_length=12, choices=CONFIDENCE, default="estimated")
    method = models.CharField(max_length=120, blank=True, default="")
    evidence = models.JSONField(default=dict, blank=True)
    source = models.CharField(max_length=40, default="live")

    overlaps_ids = models.JSONField(default=list, blank=True)
    overlap_minutes = models.FloatField(default=0)

    baseline_minutes = models.FloatField(null=True, blank=True)
    baseline_source = models.CharField(max_length=200, blank=True, default="")
    saved_minutes = models.FloatField(null=True, blank=True)

    superseded_by = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="supersedes")
    note = models.CharField(max_length=400, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["ticket_ref", "started_at"]),
            models.Index(fields=["actor_user", "started_at"]),
            models.Index(fields=["actor_username", "started_at"]),
            models.Index(fields=["actor_kind"]),
        ]
        ordering = ["-started_at"]

    def __str__(self) -> str:
        who = self.actor_display or self.actor_kind
        return f"{self.ticket_ref or '(no ticket)'} {who} {self.human_minutes or 0}m [{self.confidence}]"


class AIActionCredit(models.Model):
    """WHO drove an AI action - the human, when there was one.

    Why this exists: the AI performs every helpdesk write as the integration's own API user,
    so the helpdesk records "closed by BlueCloud-API" whether the AI decided by itself at 3am
    or a technician sat in the chat and told it to. The daily activity report read that field
    and credited the bot for work a person did, which is both wrong and demoralising - the
    owner spotted it immediately ("most of those tickets were NOT completed by the API user, I
    just did quite a few of them").

    The rule: **if a human drove an interactive session, the human gets the credit** - the AI
    was the tool, and we already count tool leverage separately as time saved. Unattended runs
    stay credited to the AI, because there nobody drove anything.
    """

    SURFACE = (
        ("decision_chat", "Ticket chat (human driving)"),
        ("device_chat", "Device chat (human driving)"),
        ("unattended", "Unattended run (no human)"),
    )

    ticket_ref = models.CharField(max_length=100, db_index=True)
    actor_user = models.ForeignKey("accounts.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="ai_action_credits")
    actor_username = models.CharField(max_length=150)
    # Display name as the helpdesk knows the person, so the report can match its own actor rows.
    actor_display = models.CharField(max_length=200, blank=True, default="")
    action = models.CharField(max_length=40)          # close | reply | note | other
    surface = models.CharField(max_length=20, choices=SURFACE, default="decision_chat")
    session_id = models.CharField(max_length=64, blank=True, default="")
    at = models.DateTimeField()
    # How we know. "live" = recorded as it happened; "backfill:<source>" = reconstructed.
    source = models.CharField(max_length=40, default="live")
    detail = models.CharField(max_length=400, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["ticket_ref", "at"]), models.Index(fields=["actor_username"])]
        ordering = ["-at"]

    def __str__(self) -> str:
        return f"{self.ticket_ref} {self.action} by {self.actor_username} ({self.source})"


class AIKnownCondition(models.Model):
    """Recurrence ledger: one row per (condition, customer, host) we have already seen.

    Why this exists: a recurring machine notification about an UNCHANGED condition is not
    new work. One Veeam job produced two tickets a day for five days about a setting nobody
    had been asked to change yet - 20 tickets, no customer contact, and the model re-judged
    identical text differently on different days. Advising once and then suppressing repeats
    against a tracker is a decision that must be made in code and be visible afterwards,
    which is what this row is: the tracker, the count, and when it last recurred.

    Keyed on the condition (from the procedure) plus WHO and WHICH BOX, so two customers -
    or two backup servers at one customer - are never conflated.
    """

    STATE = (
        ("advising", "Waiting for someone to tell the customer"),
        ("advised", "Customer has been told; repeats are suppressed"),
        ("resolved", "Stopped recurring"),
        ("muted", "Deliberately ignored by a human"),
    )

    condition_key = models.CharField(max_length=120)
    # Stable-ish customer handle. Deliberately a string: the helpdesk partner may be a
    # junk auto-created contact, and the RMM client may not be resolvable yet (F4).
    customer_key = models.CharField(max_length=200, blank=True, default="")
    host = models.CharField(max_length=200, blank=True, default="")

    # THE AUTHORITY for this condition's rule is a Ticket Automation Subject (rule_kind=
    # "notification"). `procedure` is kept only for rows written before 2026-12-30, when a
    # procedure could still hold a deterministic alert rule; nothing reads it for new rows.
    subject = models.ForeignKey(
        "core.AITicketAutomationSubject", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="conditions",
    )
    procedure = models.ForeignKey(
        "core.AIProcedure", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="conditions",
    )
    tracker_ref = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=20, choices=STATE, default="advising")

    occurrences = models.PositiveIntegerField(default=1)
    suppressed = models.PositiveIntegerField(default=0)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    advised_at = models.DateTimeField(null=True, blank=True)
    last_ticket_ref = models.CharField(max_length=100, blank=True, default="")
    detail = models.TextField(blank=True, default="")

    class Meta:
        unique_together = (("condition_key", "customer_key", "host"),)
        indexes = [models.Index(fields=["condition_key"]), models.Index(fields=["state"])]
        ordering = ["-last_seen"]

    def __str__(self) -> str:
        return f"{self.condition_key} @ {self.customer_key}/{self.host} [{self.state}]"


class AIMinedTicket(models.Model):
    """Dedup ledger for the Procedures miner: which closed tickets we've already learned
    from, and the ticket's change marker (write_date) at that time. A ticket is only
    re-mined when it has CHANGED after the last time we looked at it - so repeat runs
    never re-process unchanged tickets (no token waste, no duplicate procedures)."""

    ticket_ref = models.CharField(max_length=100, unique=True)
    last_change_seen = models.CharField(max_length=64, blank=True, default="")
    mined_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.ticket_ref


class AIDecisionRequest(models.Model):
    """A pending 'Johnny 5 Need Input!' decision. Created when triage flags a ticket
    as needing a human call. The token backs a deep link (the tech is already logged
    into RMM) that opens a chat where they answer and the AI continues on the ticket.
    Stateless chat: the whole thread is replayed to the bridge each turn."""

    token = models.CharField(max_length=64, unique=True, db_index=True)
    ticket_ref = models.CharField(max_length=100)
    # WHAT this thread is about. Defaulted to "helpdesk" so every existing row keeps its
    # current meaning: ticket_ref stays the key for tickets, and nothing about the ticket
    # path changes. "crm" threads are pre-sales DISCOVERY on a crm.lead - an IT tech
    # surveys what the customer has so a sales rep can quote it, and subject_ref holds
    # "LEAD/837". Kept as an explicit field rather than sniffing a prefix out of
    # ticket_ref, because the capability surface and the tool belt differ by kind and that
    # decision must be readable in code, not inferred from a string.
    subject_kind = models.CharField(max_length=20, default="helpdesk")  # helpdesk | crm
    subject_ref = models.CharField(max_length=100, blank=True, default="")
    question = models.TextField(blank=True, default="")
    # {client, affected_device, classification, summary, requester}
    context = models.JSONField(default=dict, blank=True)
    # [{"role": "assistant"|"user", "content": "...", "ts": "..."}]
    messages = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, default="open")  # open | answered | closed
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status"])]

    class SubjectKind:
        HELPDESK = "helpdesk"
        CRM = "crm"

    @property
    def is_crm(self) -> bool:
        return self.subject_kind == self.SubjectKind.CRM

    @property
    def subject_key(self) -> str:
        """The reference that identifies the subject, whichever kind it is.

        Ticket threads have always keyed off ticket_ref and continue to; CRM threads
        carry their lead in subject_ref. One accessor so callers never branch.
        """
        return (self.subject_ref or self.ticket_ref or "").strip()

    def __str__(self) -> str:
        return f"{self.subject_kind} {self.subject_key} [{self.status}]"


class AIScheduledAction(models.Model):
    """A future AI action to run at a specific time (e.g. patch in a maintenance
    window). A cheap celery-beat dispatcher fires it ONCE when due - the LLM never
    polls the clock. On completion an AITaskRun history row is written (kept forever
    under AI History); the live queue row is then removed on success, or kept with
    status=error on failure for review. NOT created automatically by triage."""

    agent = models.ForeignKey(
        "agents.Agent", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ai_scheduled_actions",
    )
    ticket_ref = models.CharField(max_length=100, blank=True, default="")
    action = models.TextField()  # instruction for what to do at run time
    run_at = models.DateTimeField()
    status = models.CharField(max_length=20, default="scheduled")  # scheduled|running|done|error|cancelled
    allow_mutating = models.BooleanField(default=True)
    created_by = models.CharField(max_length=150, blank=True, default="")
    result = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "run_at"])]

    def __str__(self) -> str:
        return f"scheduled {self.action[:30]} @ {self.run_at} [{self.status}]"


class AISpendEntry(models.Model):
    """Append-only LEDGER of AI provider spend - one row per billed turn.

    Why this exists: before it, the only record of spend was `usage.cost` inside the
    bridge's session `.jsonl` files. Measured 2026-08-04 that was 1,413 files holding
    $433.37 across 8,302 billed messages, and it was unusable as a ledger because it was
    (a) not queryable or attributable to a client / ticket / technician, (b) DESTROYED when
    a tech deleted a chat from AI History (`history.deleteSession` unlinks the file), and
    (c) entirely ABSENT for unattended runs, which use in-memory sessions that never touch
    disk - so scheduled fleet work was billing real money with no trace at all.

    ACCOUNTING RULE - every dollar column is the figure the pi runtime REPORTED for that
    call (`message.usage.cost`), stored verbatim. We never recompute from a rate table:

      * Providers apply rules a flat `tokens x rate` multiply gets wrong - tiered pricing
        (gpt-5.6-sol doubles above 272k input tokens) and cache variants (Anthropic's
        `cacheWrite1h`). An earlier version of the live meter did recompute and silently
        understated tiered calls; this table must not repeat that.
      * Recording what was ACTUALLY charged keeps historical reports stable. If a provider
        changes its prices next month, last month's report must not move.

    Corrections are new rows, never edits, so any past report can be re-derived exactly
    (same rule as TicketWorkEntry).
    """

    SURFACE = (
        ("device_chat", "Device chat / pichat"),
        ("decision_chat", "Ticket (AI-decision) chat"),
        ("unattended", "Unattended run (scheduled task / bulk / action)"),
        ("verifier", "Alert verifier"),
        # 2026-09-14: every remaining model-running surface was found to be writing
        # NOTHING to this ledger - 2,307 sessions holding $527 existed only inside the
        # bridge's session files, and the agent-group specialists left no trace at all
        # because they run in a temp directory that is deleted afterwards. Each now has
        # its own label so a bill can say WHICH kind of automation spent the money.
        ("report", "Scheduled report (compile)"),
        ("analyze", "Scheduled report (executive summary)"),
        ("triage", "Ticket triage"),
        ("resolve", "Ticket auto-resolve"),
        ("mining", "Procedure mining"),
        ("assist", "Settings assistant (prompt / code helpers)"),
        ("group", "Agent-group specialist (delegated inside a chat)"),
        ("autowork", "Ticket worked automatically under an automation subject"),
        # The Odoo AI panel. Rows were already being written with this value and the
        # report grouped them correctly, because it groups by DATA rather than by
        # declared choices -- but with no choice declared the label rendered as the
        # raw string "odoo" instead of something a human reads.
        ("odoo", "Odoo AI panel (CRM / quotations)"),
        # 2026-09-27: a pi running elsewhere (laptop, another server) through the PI RELAY.
        ("relay", "pi relay (remote pi client)"),
        ("other", "Other"),
    )

    # --- what produced the spend -------------------------------------------------
    session_id = models.CharField(max_length=64, db_index=True)
    # Monotonic turn counter within the session. Together with session_id this makes the
    # bridge's fire-and-forget POST idempotent, so a retry cannot double-bill a report.
    turn_index = models.PositiveIntegerField(default=0)
    surface = models.CharField(max_length=20, choices=SURFACE, default="device_chat")
    # Which agent-group ROLE this turn was bought for: "chat" (the orchestrator), "judge",
    # "authorizer", "coder", "coder (fallback)", "researcher", "scout", ... Empty on
    # surfaces with no group and on rows recorded before 2026-09-26.
    role = models.CharField(max_length=32, blank=True, default="", db_index=True)
    provider = models.CharField(max_length=50)
    model_id = models.CharField(max_length=255, db_index=True)

    # --- who / what it was for ---------------------------------------------------
    actor_user = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ai_spend_entries",
    )
    actor_username = models.CharField(max_length=150, blank=True, default="", db_index=True)
    agent = models.ForeignKey(
        "agents.Agent", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ai_spend_entries",
    )
    # Denormalised labels: an agent can be renamed, moved or deleted, but a past invoice
    # must keep saying which client it belonged to.
    agent_hostname = models.CharField(max_length=255, blank=True, default="")
    client = models.CharField(max_length=255, blank=True, default="", db_index=True)
    site = models.CharField(max_length=255, blank=True, default="")
    ticket_ref = models.CharField(max_length=100, blank=True, default="", db_index=True)

    # --- tokens, as reported -----------------------------------------------------
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveBigIntegerField(default=0)
    cache_write_tokens = models.PositiveBigIntegerField(default=0)
    reasoning_tokens = models.PositiveIntegerField(default=0)
    total_tokens = models.PositiveBigIntegerField(default=0)

    # --- dollars, exactly as pi reported them ------------------------------------
    # Decimal (not float) so SUM() over many small values stays exact; the smallest
    # observed figure is ~3.8e-05, hence 10 decimal places.
    cost_input = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    cost_output = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    cost_cache_read = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    cost_cache_write = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    cost_total = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    # False when the runtime reported no cost object (model without pricing metadata).
    # Reports must show these turns as "unpriced" rather than as $0.00.
    priced = models.BooleanField(default=True)
    # True when the row was RECOVERED from a bridge session transcript rather than posted
    # live by the surface that spent it. Recovered rows are real money and belong in every
    # total, but they are attributable only as well as the transcript allowed (no actor for
    # unindexed sessions, surface inferred from where the index lived), so a report that
    # cares about attribution quality can tell them apart. See
    # `manage.py backfill_ai_spend`.
    backfilled = models.BooleanField(default=False)

    # --- context / diagnostics ---------------------------------------------------
    context_tokens = models.PositiveBigIntegerField(default=0)
    # True when this turn ran on a different model than the previous one, i.e. the
    # conversation was re-cached into a new provider. That is what made one session spend
    # $2.25 on cache writes alone, so it is worth being able to report on.
    was_model_switch = models.BooleanField(default=False)

    at = models.DateTimeField(db_index=True)

    class Meta:
        unique_together = ("session_id", "turn_index")
        indexes = [
            models.Index(fields=["at", "client"]),
            models.Index(fields=["at", "actor_username"]),
            models.Index(fields=["at", "model_id"]),
            models.Index(fields=["at", "surface"]),
        ]

    def __str__(self) -> str:
        return f"{self.at:%Y-%m-%d %H:%M} {self.model_id} ${self.cost_total} [{self.surface}]"


def session_spend_map(rows) -> dict:
    """{session_id -> {cost, turns, first, last, models, surface, actor}} for a queryset.

    Folds delegated agent-group rows (`<parent>-g<n>`, see `session_scope_q`) back into
    the conversation that paid for them, so a chat's cost is the whole cost.
    """
    import re
    from collections import defaultdict

    suffix = re.compile(r"-g[0-9a-z]+$")
    out: dict = defaultdict(
        lambda: {
            "cost": 0.0,
            "turns": 0,
            "first": None,
            "last": None,
            "models": set(),
            "surface": "",
            "actor": "",
            "ticket_ref": "",
            "backfilled": True,
        }
    )
    for r in rows.values(
        "session_id", "cost_total", "at", "model_id", "provider", "surface",
        "actor_username", "ticket_ref", "backfilled",
    ):
        key = suffix.sub("", r["session_id"])
        e = out[key]
        e["cost"] += float(r["cost_total"] or 0)
        e["turns"] += 1
        if e["first"] is None or (r["at"] and r["at"] < e["first"]):
            e["first"] = r["at"]
        if e["last"] is None or (r["at"] and r["at"] > e["last"]):
            e["last"] = r["at"]
        if r["model_id"]:
            e["models"].add(f"{r['provider']}/{r['model_id']}".strip("/"))
        # The delegated rows say "group"; the conversation's own surface is the one
        # worth showing, so a non-group value always wins.
        if not e["surface"] or (e["surface"] == "group" and r["surface"] != "group"):
            e["surface"] = r["surface"]
        if not e["actor"]:
            e["actor"] = r["actor_username"]
        if not e["ticket_ref"]:
            e["ticket_ref"] = r["ticket_ref"]
        # "Everything we hold for this chat was recovered from a transcript" is only
        # true if EVERY row was.
        if not r["backfilled"]:
            e["backfilled"] = False
    return {
        k: {**v, "models": sorted(v["models"])} for k, v in out.items()
    }


def session_scope_q(session_id: str):
    """Every ledger row belonging to ONE conversation, including work it delegated.

    An agent-group specialist runs its own model session inside a chat (the `delegate`
    tool). Its rows cannot carry the parent's session_id - the ledger is idempotent on
    (session_id, turn_index) and a specialist counts its turns from 1, which would collide
    with the parent's first turns and silently drop the charge as a duplicate. They are
    written as `<parent>-g<n>` instead, and this is the ONE place that knows it: "what did
    this chat cost" must include the specialists it paid for, or the figure understates
    the bill exactly when an expensive model was delegated to.
    """
    from django.db.models import Q

    sid = str(session_id or "").strip()
    if not sid:
        return Q(pk__in=[])
    return Q(session_id=sid) | Q(session_id__startswith=f"{sid}-g")


class AITicketAutomationSubject(models.Model):
    """A KIND of ticket the AI is allowed to work on its own.

    Why this exists (owner, 2026-09-15): procedures say HOW something is fixed; nothing said
    WHICH tickets the AI may pick up unattended. Every human-filed ticket therefore ended in
    a "shadow mode - no action taken" note, however well triage had understood it. A subject
    is that permission: declarative rules that recognise the ticket, the procedures/KB that
    say what to do, and HOW FAR the AI may go - stated by a person, in data, never inferred.

    `mode` is the ceiling, enforced in code on both sides of the bridge:
      advise           - read the ticket, reply to the customer, post notes. NO device
                         toolbelt is built at all: nothing on any machine can be touched.
      device_readonly  - as advise, plus read-only probes on the customer's devices (hard
                         read-only: write tools are not constructed, run_command refuses
                         anything mutating).
      device_fix       - may run an ATTACHED, reviewed remediation script. Not enabled for
                         any subject yet: it needs the script on the procedure first.

    Subjects are proposed by the daily "Ticket Automation Subjects" report and become live
    only when a human approves them (one click in the email, or the Procedures page).
    """

    MODE = (
        ("advise", "Advise - reply to the customer; no device access at all"),
        ("device_readonly", "Investigate - read-only probes on devices, then advise"),
        ("device_fix", "Fix - run the attached remediation script (needs a script)"),
    )
    STATUS = (
        ("proposed", "Proposed by the daily report - awaiting approval"),
        ("approved", "Approved - live"),
        ("rejected", "Rejected"),
        ("retired", "Retired"),
    )

    name = models.CharField(max_length=160)
    # Blank = use Settings' preferred agent group. Set = this subject's own group, whose
    # orchestrator does the thinking for tickets matching this subject.
    agent_group = models.ForeignKey(
        "core.AIAgentGroup", null=True, blank=True, on_delete=models.SET_NULL, related_name="autowork_subjects"
    )
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=12, choices=STATUS, default="proposed")
    enabled = models.BooleanField(default=True)
    mode = models.CharField(max_length=20, choices=MODE, default="advise")

    # Same declarative shape as AIProcedure.match, evaluated by core.ai_conditions.
    match = models.JSONField(default=dict, blank=True)

    # WHICH STAGE THIS SUBJECT RULES (2026-12-30): a human-filed ticket, or a recurring
    # machine NOTIFICATION (alert). A notification subject is the authority for the
    # deterministic alert-clean rule that used to live on an AIProcedure (its condition
    # key / disposition / repeat policy). Procedures are guidance only now - they never
    # authorise a cancel or a ruling on their own.
    RULE_KIND = (
        ("ticket", "Tickets"),
        ("notification", "Recurring notification (alert)"),
    )
    rule_kind = models.CharField(max_length=20, choices=RULE_KIND, default="ticket")
    # rule_kind="notification" only: the stable identity of the recurring condition, what
    # the notification proves, and how repeats are handled.
    condition_key = models.CharField(max_length=120, blank=True, default="")
    disposition = models.CharField(max_length=20, blank=True, default="", choices=(
        ("", "None (advice only)"),
        ("benign", "Proven harmless - may be cancelled"),
        ("customer_action", "Real, and the customer must act"),
        ("our_action", "Real, and we must act"),
        ("needs_human", "Cannot be ruled automatically"),
    ))
    repeat_policy = models.JSONField(default=dict, blank=True)

    # What the AI works from. Procedures (global how-to guidance) and/or helpdesk KB article
    # ids (customer specifics). Both are optional reference - the rule and the reviewed
    # actions are what authorise action; the subject itself is the authority.
    procedures = models.ManyToManyField("core.AIProcedure", blank=True, related_name="subjects")
    kb_article_ids = models.JSONField(default=list, blank=True)
    # Extra instructions for the worker, e.g. the reply template the owner approved.
    instructions = models.TextField(blank=True, default="")

    # Which customers. all_clients=True means everyone (e.g. spam verification is the same
    # answer for every customer); otherwise only the named clients/domains.
    all_clients = models.BooleanField(default=False)
    clients = models.JSONField(default=list, blank=True)   # ["Omega Design", ...]
    domains = models.JSONField(default=list, blank=True)   # ["omegadesign.com", ...]

    # Human-authored baseline so time saved can be reported honestly.
    baseline_minutes = models.FloatField(null=True, blank=True)
    # REMEDIATION THE AI MAY PERFORM - data a human approved, never text the model wrote.
    #
    #   [{"name": "restart-web", "shell": "powershell", "command": "...", "wait": 5,
    #     "safety": "restart"}, ...]
    #
    # `safety` is the reviewed action's DECLARED destructiveness (core.ai_rules.ACTION_SAFETY):
    # read / restart / update / mutating. It defaults to `mutating`. It is what lets code decide
    # whether the approval gate may be skipped for this action (see allow_safe_bypass) - never
    # what the script says about itself, and never something a ticket can change.
    #
    # In device_fix mode the model picks an action BY NAME from this list and can do
    # nothing else: it cannot compose a command, so "restart SendPlot" can never become
    # "delete the SendPlot folder" via a badly-worded ticket or a prompt injection. The
    # ceiling is this list, and the list is reviewed by a person here.
    fix_actions = models.JSONField(default=list, blank=True)
    # WHICH MACHINE the reviewed actions run on: {"agent_id": "...", "hostname": "..."}.
    # Pinned by a human, never chosen by the model - "restart the plot server" must mean
    # one specific server, not whichever host the ticket text happens to name.
    fix_target = models.JSONField(default=dict, blank=True)
    # A service that keeps dying is a HUMAN's problem, not something to restart in a loop.
    fix_cooldown_minutes = models.IntegerField(default=60)
    # MAY THE AUTOMATION FILE THE TICKET TO "AI Closed" WHEN IT ANSWERS? (owner, 2026-10-05)
    # It used to close every ticket it replied to confidently - including INTAKE subjects whose whole
    # job is to acknowledge a request and ask for the missing details. TICKET/62168/62169 (new-hire
    # onboarding) went New -> AI Closed minutes after arriving, while the customer was still waiting
    # for a reply and a technician still had to create the account and do the on-site visit; on
    # TICKET/62169 the technician had to tell the customer "please ignore the last reply, that was by
    # AI". A subject with NO RULE has nothing that says the job is done, so it must not close.
    # Default False; the fix/script subjects and "no action needed" ones switch it on.
    may_close_ticket = models.BooleanField(default=False, help_text=
        "May the automation file this ticket to AI Closed once it has replied? Off for intake/advice "
        "subjects that leave work for a human; on for subjects that actually finish the job.")
    # MAY THE APPROVAL GATE BE SKIPPED FOR DECLARED-SAFE ACTIONS? (owner, 2026-10-15)
    #
    # "this should be something that can be bypassed, but if it is bypassed the only actions that
    # can be done are IMMUTABLE actions which have 0 affect on data... restarts of services when
    # needed / computer updates / things like this... no deletion of files or change of licenses".
    #
    # Off by default, so every existing subject keeps the hard gate. When ON, a `run_script` whose
    # attached action is DECLARED safety `read`, `restart` or `update` (see core.ai_rules
    # ACTION_SAFETY) may run WITHOUT a per-ticket approval; a `mutating` action still cannot run
    # until a person approves the plan. The class is reviewed data on the action - this switch does
    # not widen WHAT may run, only whether the safe subset needs a click. `verify-sendplot` is
    # read, `restart-sendplot` is restart: exactly the SendPlot case.
    allow_safe_bypass = models.BooleanField(default=False, help_text=
        "Allow actions declared read-only / restart / update to run without a per-ticket approval. "
        "Actions declared 'change data, files or accounts' always still require approval. Off by default.")
    last_fix_at = models.DateTimeField(null=True, blank=True)
    fixes_applied = models.IntegerField(default=0)

    # THE RULE (see core/ai_rules.py). English IF / THEN / ELSE IF / ELSE / END IF, stored as
    # blocks:
    #   {"prelude": "approval_gate", "terminator": "stop",
    #    "blocks": [{"if": {"condition": "procedure_cause", "args": {"procedure": 412}},
    #                "then":  [{"action": "investigate", "args": {}}],
    #                "else":  [{"action": "hand_to_human", "args": {}}]}]}
    #
    # Structured, not free text: permission has to be data a person can read and approve, and a
    # model may never compose a command. The prelude (approval) and terminator (stop) are written
    # into every saved rule by ai_rules.with_defaults(), so the gate exists in the DATA and not
    # only in the interface. Empty = the subject works its old way (mode + fix_actions).
    statements = models.JSONField(default=dict, blank=True)

    # Approval by email link. One token each way.
    #
    # The tokens are NOT blanked when used (owner, 2026-09-25). They were, and it made the
    # system lie: a second visit to a spent link could not find the row, so it said "link
    # already used or invalid" instead of "already approved - <name> is live". Single use is
    # enforced by `status != proposed`, which still knows WHICH subject the link belonged to.
    # The token can do nothing else: it flips one proposal, it cannot edit rules or widen a
    # mode, and the decision itself only happens on POST (see AutomationSubjectDecide).
    approve_token = models.CharField(max_length=64, blank=True, default="", db_index=True)
    reject_token = models.CharField(max_length=64, blank=True, default="", db_index=True)

    # AN EXTENSION INSTEAD OF A NEW SUBJECT. The daily report used to only ever propose new
    # subjects, because it was never shown the ones that already exist - so "spam",
    # "phishing/BEC" and "unexpected verification emails" arrived as three separate rows for
    # what is one job. A proposal may now say "widen subject N" instead; approving it merges
    # the extra match phrases into N and retires the proposal row rather than creating a
    # fourth near-duplicate.
    proposal_kind = models.CharField(
        max_length=10,
        choices=(("new", "New subject"), ("extend", "Extend an existing subject")),
        default="new",
    )
    extends_subject = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="extension_proposals",
    )
    proposed_by_report = models.DateTimeField(null=True, blank=True)
    proposal_reason = models.TextField(blank=True, default="")
    proposal_tickets = models.JSONField(default=list, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.CharField(max_length=150, blank=True, default="")

    # Counters, for the report and the Procedures page.
    tickets_matched = models.PositiveIntegerField(default=0)
    tickets_worked = models.PositiveIntegerField(default=0)
    tickets_deduped = models.PositiveIntegerField(default=0)
    last_worked = models.DateTimeField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated"]

    def __str__(self) -> str:
        return f"{self.name} [{self.status}/{self.mode}]"

    @property
    def is_live(self) -> bool:
        return self.status == "approved" and self.enabled and isinstance(self.match, dict) and bool(self.match)

    def allows_client(self, client_name: str = "", requester_email: str = "") -> bool:
        if self.all_clients:
            return True
        c = (client_name or "").strip().lower()
        d = ((requester_email or "").split("@")[-1] or "").strip().lower()
        return bool(
            (c and c in [str(x).strip().lower() for x in (self.clients or [])])
            or (d and d in [str(x).strip().lower() for x in (self.domains or [])])
        )


class AITicketCompletion(models.Model):
    """ONE human-initiated "Complete this ticket" run from the Ticket Console.

    Owner (2026-10-15): a magic button on the console that asks the AI to finish the ticket,
    either "read-only and report" or "fix & report"; streams what it is doing; and, when it
    succeeds, hands back the automation RULE and the PROCEDURES it used so a person can approve
    them (and then review both in their own windows).

    This is not the unattended autowork path. A person pressed the button, so the run is
    authorised by that act: `approval` carries the technician's identity into the bridge. What a
    person still has to approve is the REUSABLE part - the rule and the procedures - because that
    is what will run unattended tomorrow. Hence proposed_* (what the AI produced) and the applied_*
    ids (what was actually saved when a person pressed Approve).
    """

    # 0143 created this table with a bigint id; keep the model in step with the database
    id = models.BigAutoField(
        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
    )

    MODE = (("readonly", "Read-only and report"), ("fix", "Fix and report"))
    STATUS = (
        ("running", "Running"),
        ("awaiting_review", "Awaiting review"),
        ("approved", "Approved"),
        ("declined", "Declined"),
        ("error", "Error"),
    )

    ticket_ref = models.CharField(max_length=100, db_index=True)
    mode = models.CharField(max_length=10, choices=MODE, default="readonly")
    status = models.CharField(max_length=20, choices=STATUS, default="running")
    started_by = models.CharField(max_length=150, blank=True, default="")
    # Correlates the run with the bridge's live-progress blob in redis (`pi_completion:<run_id>`)
    # and with the AI spend ledger. Unique so a retry cannot collide.
    run_id = models.CharField(max_length=64, unique=True)
    # The subject whose rule fired on this ticket, if any. An approved completion EXTENDS it
    # rather than creating a near-duplicate.
    subject = models.ForeignKey(
        "core.AITicketAutomationSubject", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="completions",
    )
    # The findings from a read-only run, handed to a later "Attempt Fix" run as context.
    prior_findings = models.TextField(blank=True, default="")

    summary = models.TextField(blank=True, default="")
    verdict = models.JSONField(default=dict, blank=True)
    # Durable transcript of the run (the live view is redis; this survives a reload).
    events = models.JSONField(default=list, blank=True)
    fix_applied = models.JSONField(default=list, blank=True)
    fix_broken = models.JSONField(default=dict, blank=True)

    # WHAT THE AI PROPOSED and WHAT A PERSON APPROVED. `proposed_rule` is
    # {name, description, mode, match, statements, fix_actions}; `proposed_procedures` is a list of
    # the AIProcedure field shape. Nothing here is live until Approve writes the real rows.
    proposed_procedures = models.JSONField(default=list, blank=True)
    proposed_rule = models.JSONField(default=dict, blank=True)
    applied_procedure_ids = models.JSONField(default=list, blank=True)
    applied_subject_id = models.IntegerField(null=True, blank=True)

    error_detail = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]
        # name pinned to what migration 0143 created in the database (avoids a rename migration)
        indexes = [
            models.Index(
                fields=["ticket_ref", "-created"], name="core_aitick_ticket__7c1a2b_idx"
            )
        ]

    def __str__(self) -> str:
        return f"{self.ticket_ref} [{self.mode}/{self.status}]"


class AITicketWorkClaim(models.Model):
    """"Is anyone already on this?" - one row per thing being worked, keyed on WHAT it is.

    Owner's rule (2026-09-15): if several tickets come in for the same exact thing, the AI
    must not work it more than once, and any agent must check first. A fingerprint names
    the thing (subject or condition + customer + normalised subject line); a claim on it is
    exclusive while active. The database's own uniqueness is the lock, so two pollers or a
    poller and a chat cannot both take it - there is no "check then act" gap.

    Claims are released when the work settles and expire on their own (a crashed worker
    must not hold a condition hostage). A ticket that arrives while a claim is active gets
    a note pointing at the ticket being worked, and is counted as deduplicated.
    """

    fingerprint = models.CharField(max_length=64, db_index=True)
    ticket_ref = models.CharField(max_length=100, db_index=True)
    subject = models.ForeignKey(
        "core.AITicketAutomationSubject", null=True, blank=True, on_delete=models.SET_NULL,
    )
    worker = models.CharField(max_length=120, blank=True, default="")   # "autowork" | "chat:<user>"
    what = models.CharField(max_length=300, blank=True, default="")
    active = models.BooleanField(default=True)
    claimed_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    released_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=40, blank=True, default="")
    # Tickets that arrived for the same thing while this claim was active.
    duplicates = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            # ONE active claim per thing. This is the lock.
            models.UniqueConstraint(
                fields=["fingerprint"], condition=models.Q(active=True),
                name="one_active_claim_per_fingerprint",
            ),
        ]
        ordering = ["-claimed_at"]

    def __str__(self) -> str:
        return f"{self.fingerprint[:10]} {self.ticket_ref} [{'active' if self.active else self.outcome}]"

