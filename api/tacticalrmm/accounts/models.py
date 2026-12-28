from typing import Optional

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.models import AbstractUser
from django.core.cache import cache
from django.db import models
from django.db.models.fields import CharField, DateTimeField

from logs.models import BaseAuditModel
from tacticalrmm.constants import (
    ROLE_CACHE_PREFIX,
    AgentDblClick,
    AgentTableTabs,
    ClientTreeSort,
)


class User(AbstractUser, BaseAuditModel):
    is_active = models.BooleanField(default=True)
    block_dashboard_login = models.BooleanField(default=False)
    totp_key = models.CharField(max_length=50, null=True, blank=True)
    dark_mode = models.BooleanField(default=True)
    # AI chat: remember the operator's Auto-approve choice across windows and refreshes.
    # It used to live only in the WebSocket connection, so every refresh, every second window
    # and every reconnect silently reverted it to OFF - which reads as "auto-approve randomly
    # stops working". The permission to use it is still the role's (can_use_ai_autoapprove);
    # this is only the remembered preference.
    ai_autoapprove_default = models.BooleanField(default=False)
    # AI chat: remember the operator's Auto-credential choice the same way. The
    # permission to use it at all is the role's (can_use_ai_autocredential); this is
    # only the remembered preference so it survives a refresh or a second window.
    ai_autocredential_default = models.BooleanField(default=False)
    show_community_scripts = models.BooleanField(default=True)
    agent_dblclick_action: "AgentDblClick" = models.CharField(
        max_length=50, choices=AgentDblClick.choices, default=AgentDblClick.EDIT_AGENT
    )
    url_action = models.ForeignKey(
        "core.URLAction",
        related_name="user",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    default_agent_tbl_tab = models.CharField(
        max_length=50, choices=AgentTableTabs.choices, default=AgentTableTabs.MIXED
    )
    agents_per_page = models.PositiveIntegerField(default=50)  # not currently used
    client_tree_sort = models.CharField(
        max_length=50, choices=ClientTreeSort.choices, default=ClientTreeSort.ALPHA_FAIL
    )
    client_tree_splitter = models.PositiveIntegerField(default=11)
    loading_bar_color = models.CharField(max_length=255, default="red")
    dash_info_color = models.CharField(max_length=255, default="info")
    dash_positive_color = models.CharField(max_length=255, default="positive")
    dash_negative_color = models.CharField(max_length=255, default="negative")
    dash_warning_color = models.CharField(max_length=255, default="warning")
    clear_search_when_switching = models.BooleanField(default=True)
    date_format = models.CharField(max_length=30, blank=True, null=True)
    is_installer_user = models.BooleanField(default=False)
    last_login_ip = models.GenericIPAddressField(default=None, blank=True, null=True)

    agent = models.OneToOneField(
        "agents.Agent",
        related_name="user",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )

    role = models.ForeignKey(
        "accounts.Role",
        null=True,
        blank=True,
        related_name="users",
        on_delete=models.SET_NULL,
    )

    @property
    def mesh_user_id(self):
        return f"user//{self.mesh_username}"

    @property
    def mesh_username(self):
        # lower() needed for mesh api
        return f"{self.username.replace(' ', '').lower()}___{self.pk}"

    @property
    def is_sso_user(self):
        return SocialAccount.objects.filter(user_id=self.pk).exists()

    @staticmethod
    def serialize(user):
        # serializes the task and returns json
        from .serializers import UserSerializer

        return UserSerializer(user).data

    def get_and_set_role_cache(self) -> "Optional[Role]":
        role = cache.get(f"{ROLE_CACHE_PREFIX}{self.role}")

        if role and isinstance(role, Role):
            return role
        elif not role and not self.role:
            return None
        else:
            models.prefetch_related_objects(
                [self.role],
                "can_view_clients",
                "can_view_sites",
            )

            cache.set(f"{ROLE_CACHE_PREFIX}{self.role}", self.role, 600)
            return self.role


# AI write mode ceiling for Pi.dev AI. The window offers Off plus the tiers up to this
# one: tmp (scripts + staging under temp locations), config (configuration changes and
# installing new software, data untouched), full (anything a human can undo; deletes
# remain forbidden everywhere). Superusers always get full.
AI_WRITE_TIER_CHOICES = [
    ("none", "None (read-only)"),
    ("tmp", "Temp + staging only"),
    ("config", "Config + software installs"),
    ("full", "Full"),
]
AI_WRITE_TIER_ORDER = {"none": 0, "tmp": 1, "config": 2, "full": 3}


def ai_write_tier_for(user) -> str:
    """The highest write tier this user may switch on. One place so every view agrees."""
    if not user:
        return "none"
    if getattr(user, "is_superuser", False):
        return "full"
    role = getattr(user, "role", None)
    if role is None:
        return "none"
    if getattr(role, "is_superuser", False):
        return "full"
    tier = getattr(role, "ai_write_tier", "none") or "none"
    return tier if tier in AI_WRITE_TIER_ORDER else "none"


class Role(BaseAuditModel):
    name = models.CharField(max_length=255, unique=True)
    is_superuser = models.BooleanField(default=False)

    # agents
    can_list_agents = models.BooleanField(default=False)
    can_use_mesh = models.BooleanField(default=False)
    can_uninstall_agents = models.BooleanField(default=False)
    can_update_agents = models.BooleanField(default=False)
    can_edit_agent = models.BooleanField(default=False)
    can_manage_procs = models.BooleanField(default=False)
    can_view_eventlogs = models.BooleanField(default=False)
    can_send_cmd = models.BooleanField(default=False)
    can_reboot_agents = models.BooleanField(default=False)
    can_install_agents = models.BooleanField(default=False)
    can_run_scripts = models.BooleanField(default=False)
    can_run_bulk = models.BooleanField(default=False)
    can_recover_agents = models.BooleanField(default=False)
    can_list_agent_history = models.BooleanField(default=False)
    can_send_wol = models.BooleanField(default=False)
    can_use_registry = models.BooleanField(default=False)
    can_use_terminal = models.BooleanField(default=False)
    # Pi.dev AI assistant
    can_use_ai = models.BooleanField(default=False)
    can_use_ai_autoapprove = models.BooleanField(default=False)
    # Highest write tier the AI window may switch on (see AI_WRITE_TIER_CHOICES).
    # "none" = read-only: write-only tools are removed and device commands that
    # modify anything are refused. Superusers always have "full".
    ai_write_tier = models.CharField(
        max_length=10, choices=AI_WRITE_TIER_CHOICES, default="none"
    )
    # Manage/delete AI tasks & bulk AI commands created by OTHER users, and on
    # agents outside this role's normal scope. Superusers always have this.
    can_manage_all_ai_tasks = models.BooleanField(default=False)
    # See the live token/cost meter in Pi Chat and the AI Decision window (what the
    # current conversation is spending). Off by default: technicians do not need to
    # see provider spend, and the meter also reveals model/context sizing. Superusers
    # always have it. Purely a VISIBILITY permission - it grants no AI capability.
    can_view_ai_cost = models.BooleanField(default=False)
    # Seize the driving seat in a Pi Chat or AI Decision window that someone else is
    # already driving. Everyone with can_use_ai may WATCH a live session read-only;
    # this is the permission to take control of one.
    #
    # Taking over from a NON-superuser happens immediately -- they are told, and drop
    # to read-only rather than being thrown out, because watching what happened next
    # in a session you were driving is usually the point.
    #
    # Taking over from a SUPERUSER requires that person's consent, unless the
    # requester is also a superuser (superusers bypass each other). No answer means
    # DENIED: a consent prompt that grants itself on a timeout is not consent.
    #
    # Superusers always have this, like can_view_ai_cost.
    can_take_over_ai_session = models.BooleanField(default=False)
    # Let Pi USE a stored IT Notebook credential without stopping to ask for each
    # retrieval. Off by default and deliberately separate from can_use_ai_autoapprove:
    # approving a device change and handing over a live password are different grants.
    #
    # Scope, enforced in the bridge (server.js gate("secret")):
    #   - covers ordinary IT Notebook rows only. A request for the PRIVILEGED rows
    #     (include_privileged=true) still asks a human EVERY time, whatever this says.
    #   - every auto-permitted read is still written to the audit log naming the
    #     company, the label and the ticket. Silent is not the same as unrecorded.
    #   - the brokered path (operator_desktop_fill_secret, run_script_with_credential)
    #     never shows the value to the model and does not need this permission; this
    #     permission is what makes the plain read unattended.
    # Superusers always have it, like can_view_ai_cost.
    can_use_ai_autocredential = models.BooleanField(default=False)
    # Pair a phone to an OPEN AI window and work that same conversation from it.
    # Grants no new capability: the phone inherits the window's session state (read-only
    # vs Write mode, auto-approve, allowed models) and cannot raise any of it. What it
    # does grant is REACH - the conversation leaves the building - which is why it is its
    # own permission and why the relay URL is a separate, deliberately blank, global
    # setting. Superusers have it implicitly, like the other AI permissions - the switch
    # that actually decides whether ANY of this is reachable is the blank relay URL.
    can_use_ai_remote = models.BooleanField(default=False)
    # Touch the Sales/ERP side at all: create, read or amend an Odoo quotation from an
    # AI window (the sales_call tool). This is the ONLY thing standing between a role and
    # the quotation book, which is why it is a permission and not a per-call prompt.
    #
    # Rationale (replaces the old "sales always prompts, Auto-approve cannot skip" rule):
    # a quotation is a DRAFT commercial document, not an irreversible act like emailing a
    # customer or closing a ticket - it can be edited or deleted, and nobody outside the
    # company sees it until a human sends it. Asking a technician to click Approve for
    # every dry-run and every re-word taught them to click Approve without reading, which
    # is worse than the risk it was guarding. So the decision moves UP: the role either
    # may work in the ERP or it may not, and inside a window the ordinary Write mode +
    # Auto-approve switches govern the prompting, exactly as they do for device changes.
    #
    # Without this permission the sales tool is not merely gated - it is never built, so
    # the model cannot see it or mention it. Superusers always have it.
    can_use_ai_sales = models.BooleanField(default=False)
    # Switch AI DESKTOP CONTROL (the Pi AI Operator: real screen, mouse and keyboard) ON or OFF
    # for a computer, from that computer's AI chat hamburger. Until 2026-10-19 the only way to
    # add a machine was the allowlist in Global Settings, so in practice exactly one computer
    # could ever be driven. The list is still the single source of truth
    # (CoreSettings.ai_operator_allowed_agent_ids) - this permission is who may edit it from the
    # chat, one computer at a time, for agents the role can already reach.
    #
    # An admin can also hand the switch to one technician for one device without changing their
    # role (core/session_caps.py, capability "desktop"). Superusers always have it.
    can_use_ai_desktop = models.BooleanField(default=False)
    ai_allowed_models = models.ManyToManyField(
        "core.AIModel", related_name="role_ai_models", blank=True
    )
    # WHICH AGENT GROUPS THIS ROLE MAY USE (owner, 2026-11-21). A group is the TEAM of models
    # a chat runs on (Settings > Pi.dev AI > Agent groups); the individual models above are
    # the single-model side. Until this existed any role with can_use_ai could switch to ANY
    # enabled group, and a group's roster may use models the model allowlist never granted.
    #
    # EMPTY = every enabled group, which is exactly how the app behaved before this field -
    # so an upgrade changes nothing until an admin picks something. That is the opposite of
    # ai_allowed_models, whose empty value already means "the starred default only".
    ai_allowed_groups = models.ManyToManyField(
        "core.AIAgentGroup", related_name="role_ai_groups", blank=True
    )
    # THE EXPLICIT NONE for each list - because "nothing picked" already means something
    # else in both cases. Set here, the group selection / model selection above is IGNORED.
    # Both NONE = the role cannot open an AI window at all. See core/ai_access.py.
    ai_no_groups = models.BooleanField(default=False)
    ai_no_models = models.BooleanField(default=False)
    can_use_file_browser = models.BooleanField(default=False)

    # core
    can_list_notes = models.BooleanField(default=False)
    can_manage_notes = models.BooleanField(default=False)
    can_view_core_settings = models.BooleanField(default=False)
    can_edit_core_settings = models.BooleanField(default=False)
    can_do_server_maint = models.BooleanField(default=False)
    can_code_sign = models.BooleanField(default=False)
    can_run_urlactions = models.BooleanField(default=False)
    can_view_customfields = models.BooleanField(default=False)
    can_manage_customfields = models.BooleanField(default=False)
    can_run_server_scripts = models.BooleanField(default=False)
    can_use_webterm = models.BooleanField(default=False)
    can_view_global_keystore = models.BooleanField(default=False)
    can_edit_global_keystore = models.BooleanField(default=False)
    can_view_schedules = models.BooleanField(default=False)
    can_manage_schedules = models.BooleanField(default=False)

    # checks
    can_list_checks = models.BooleanField(default=False)
    can_manage_checks = models.BooleanField(default=False)
    can_run_checks = models.BooleanField(default=False)

    # clients
    can_list_clients = models.BooleanField(default=False)
    can_manage_clients = models.BooleanField(default=False)
    can_list_sites = models.BooleanField(default=False)
    can_manage_sites = models.BooleanField(default=False)
    can_list_deployments = models.BooleanField(default=False)
    can_manage_deployments = models.BooleanField(default=False)
    can_view_clients = models.ManyToManyField(
        "clients.Client", related_name="role_clients", blank=True
    )
    can_view_sites = models.ManyToManyField(
        "clients.Site", related_name="role_sites", blank=True
    )

    # automation
    can_list_automation_policies = models.BooleanField(default=False)
    can_manage_automation_policies = models.BooleanField(default=False)

    # automated tasks
    can_list_autotasks = models.BooleanField(default=False)
    can_manage_autotasks = models.BooleanField(default=False)
    can_run_autotasks = models.BooleanField(default=False)

    # logs
    can_view_auditlogs = models.BooleanField(default=False)
    can_list_pendingactions = models.BooleanField(default=False)
    can_manage_pendingactions = models.BooleanField(default=False)
    can_view_debuglogs = models.BooleanField(default=False)

    # scripts
    can_list_scripts = models.BooleanField(default=False)
    can_manage_scripts = models.BooleanField(default=False)

    # alerts
    can_list_alerts = models.BooleanField(default=False)
    can_manage_alerts = models.BooleanField(default=False)
    can_list_alerttemplates = models.BooleanField(default=False)
    can_manage_alerttemplates = models.BooleanField(default=False)

    # win services
    can_manage_winsvcs = models.BooleanField(default=False)

    # software
    can_list_software = models.BooleanField(default=False)
    can_manage_software = models.BooleanField(default=False)

    # windows updates
    can_manage_winupdates = models.BooleanField(default=False)

    # accounts
    can_list_accounts = models.BooleanField(default=False)
    can_manage_accounts = models.BooleanField(default=False)
    can_list_roles = models.BooleanField(default=False)
    can_manage_roles = models.BooleanField(default=False)

    # authentication
    can_list_api_keys = models.BooleanField(default=False)
    can_manage_api_keys = models.BooleanField(default=False)

    # reporting
    can_view_reports = models.BooleanField(default=False)
    can_manage_reports = models.BooleanField(default=False)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs) -> None:
        # delete cache on save
        cache.delete(f"{ROLE_CACHE_PREFIX}{self.name}")
        super().save(*args, **kwargs)

    @staticmethod
    def serialize(role):
        # serializes the agent and returns json
        from .serializers import RoleAuditSerializer

        return RoleAuditSerializer(role).data


class APIKey(BaseAuditModel):
    name = CharField(unique=True, max_length=25)
    key = CharField(unique=True, blank=True, max_length=48)
    expiration = DateTimeField(blank=True, null=True, default=None)
    user = models.ForeignKey(
        "accounts.User",
        related_name="api_key",
        on_delete=models.CASCADE,
    )

    @staticmethod
    def serialize(apikey):
        from .serializers import APIKeyAuditSerializer

        return APIKeyAuditSerializer(apikey).data
