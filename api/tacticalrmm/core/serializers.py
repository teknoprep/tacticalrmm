from django.conf import settings
from rest_framework import serializers

from tacticalrmm.constants import (
    ALL_TIMEZONES,
    TerminalShellChoices,
)

from .models import (
    AIAgentGroup,
    AIAgentGroupMember,
    AIModel,
    AIProvider,
    AIProviderKey,
    AITask,
    AITicketAutomationSubject,
    AITicketCompletion,
    AITaskRun,
    BulkAICommand,
    CodeSignToken,
    CoreSettings,
    CustomField,
    GlobalKVStore,
    MonthlyType,
    Schedule,
    ScheduleType,
    URLAction,
)


class HostedCoreMixin:
    def to_representation(self, instance):
        ret = super().to_representation(instance)  # type: ignore
        if getattr(settings, "HOSTED", False):
            for field in ("mesh_site", "mesh_token", "mesh_username"):
                ret[field] = "n/a"

            ret["sync_mesh_with_trmm"] = True
            ret["enable_server_scripts"] = False
            ret["enable_server_webterminal"] = False

        return ret


class CoreSettingsSerializer(HostedCoreMixin, serializers.ModelSerializer):
    all_timezones = serializers.SerializerMethodField("all_time_zones")
    ai_anthropic_admin_key_set = serializers.SerializerMethodField()

    def all_time_zones(self, obj):
        return ALL_TIMEZONES

    def get_ai_anthropic_admin_key_set(self, obj) -> bool:
        return bool(obj.ai_anthropic_admin_key)

    def validate_ai_key_rotation_lead_days(self, value):
        if value < 1 or value > 30:
            raise serializers.ValidationError("Must be between 1 and 30 days.")
        return value

    def validate_ai_anthropic_admin_key(self, value):
        v = (value or "").strip()
        if v and not v.startswith("sk-ant-admin"):
            raise serializers.ValidationError(
                "That is not an Anthropic admin key (it must start with sk-ant-admin)."
            )
        return v

    def validate(self, attrs):
        instance = getattr(self, "instance", None)

        def get_value(key):
            if key in attrs:
                return attrs[key]
            if instance:
                return getattr(instance, key)
            return None

        def require_custom(selection_key, custom_key):
            selection = get_value(selection_key)
            custom_path = (get_value(custom_key) or "").strip()

            if selection == TerminalShellChoices.CUSTOM and not custom_path:
                raise serializers.ValidationError(
                    {custom_key: "Custom shell path is required."}
                )

        require_custom("default_shell_windows", "default_shell_windows_custom")
        require_custom("default_shell_linux", "default_shell_linux_custom")
        require_custom("default_shell_darwin", "default_shell_darwin_custom")

        operator_ids = get_value("ai_operator_allowed_agent_ids") or []
        if not isinstance(operator_ids, list):
            raise serializers.ValidationError(
                {"ai_operator_allowed_agent_ids": "Operator workstations must be a list."}
            )
        operator_ids = [str(value or "").strip() for value in operator_ids]
        if any(not value for value in operator_ids) or len(operator_ids) > 8 or len(set(operator_ids)) != len(operator_ids):
            raise serializers.ValidationError(
                {"ai_operator_allowed_agent_ids": "Choose 1-8 unique existing workstations."}
            )
        if operator_ids:
            from agents.models import Agent

            found = Agent.objects.filter(agent_id__in=operator_ids).count()
            if found != len(operator_ids):
                raise serializers.ValidationError(
                    {"ai_operator_allowed_agent_ids": "One of the Operator workstations no longer exists."}
                )
        attrs["ai_operator_allowed_agent_ids"] = operator_ids

        # ---- AGENT ROUTING PER RULE ------------------------------------------------
        # {"<surface>": <agent group id>}. The surface keys come from AGENT_SURFACES, so a
        # typo is rejected here rather than silently ignored forever, and a cleared row
        # (null / "") is dropped so "inherit the preferred group" has one representation.
        routing = get_value("ai_agent_routing")
        if routing in (None, ""):
            routing = {}
        if not isinstance(routing, dict):
            raise serializers.ValidationError(
                {"ai_agent_routing": "Agent routing must be an object of surface -> group."}
            )
        if routing:
            from core.agent_groups import AGENT_SURFACE_KEYS
            from core.models import AIAgentGroup

            unknown = sorted(k for k in routing if k not in AGENT_SURFACE_KEYS)
            if unknown:
                raise serializers.ValidationError(
                    {"ai_agent_routing": f"Unknown routing target(s): {', '.join(unknown)}."}
                )
            cleaned = {}
            for key, value in routing.items():
                if value in (None, ""):
                    continue
                try:
                    cleaned[key] = int(value)
                except (TypeError, ValueError):
                    raise serializers.ValidationError(
                        {"ai_agent_routing": f"'{key}' must name an agent group id, or be cleared."}
                    )
            if cleaned:
                found = set(
                    AIAgentGroup.objects.filter(pk__in=set(cleaned.values()))
                    .values_list("pk", flat=True)
                )
                missing = sorted(v for v in set(cleaned.values()) if v not in found)
                if missing:
                    raise serializers.ValidationError(
                        {"ai_agent_routing": f"No agent group with id {', '.join(map(str, missing))}."}
                    )
            routing = cleaned
        attrs["ai_agent_routing"] = routing

        operator_enabled = bool(get_value("ai_operator_enabled"))
        operator_model = get_value("ai_operator_default_model")
        if operator_enabled and not operator_model:
            # Desktop Control must always have an explicit model when enabled.
            from core.models import AIModel

            operator_model = (
                AIModel.objects.filter(enabled=True, provider__enabled=True, is_default=True)
                .select_related("provider")
                .first()
                or AIModel.objects.filter(enabled=True, provider__enabled=True)
                .select_related("provider")
                .order_by("id")
                .first()
            )
            if not operator_model:
                raise serializers.ValidationError(
                    {"ai_operator_default_model": "Enable at least one AI model before turning on Desktop Access."}
                )
            attrs["ai_operator_default_model"] = operator_model
        if operator_model and (not operator_model.enabled or not operator_model.provider.enabled):
            raise serializers.ValidationError(
                {"ai_operator_default_model": "Desktop default model and provider must both be enabled."}
            )

        # ---- Remote (mobile) relay ------------------------------------------------
        # Canonical storage is http(s)://; the bridge converts to ws(s):// when it opens
        # the socket. Rejecting ws(s):// at the user boundary (rather than quietly
        # coercing it) keeps one single form in the database - two forms drift, and the
        # person who pasted the wrong one never finds out why pairing fails.
        relay = (get_value("ai_remote_relay_url") or "").strip()
        if relay:
            lower = relay.lower()
            if lower.startswith("ws://") or lower.startswith("wss://"):
                raise serializers.ValidationError(
                    {
                        "ai_remote_relay_url": (
                            "Enter the relay as http:// or https:// - the same URL your "
                            "reverse proxy serves. The WebSocket form is derived from it."
                        )
                    }
                )
            if not (lower.startswith("http://") or lower.startswith("https://")):
                raise serializers.ValidationError(
                    {"ai_remote_relay_url": "Relay URL must start with http:// or https://."}
                )
            from urllib.parse import urlparse

            if not urlparse(relay).netloc:
                raise serializers.ValidationError(
                    {"ai_remote_relay_url": "That is not a usable relay URL."}
                )
        attrs["ai_remote_relay_url"] = relay
        if bool(get_value("ai_remote_enabled")) and not relay:
            raise serializers.ValidationError(
                {
                    "ai_remote_relay_url": (
                        "Set the relay URL before enabling mobile access. There is no "
                        "default relay on purpose - a relay can see the conversation "
                        "passing through it, so it has to be one you chose."
                    )
                }
            )

        return attrs

    class Meta:
        model = CoreSettings
        fields = "__all__"
        extra_kwargs = {"ai_anthropic_admin_key": {"write_only": True, "required": False}}
        read_only_fields = ("ai_key_rotation_status",)


# for audting
class CoreSerializer(HostedCoreMixin, serializers.ModelSerializer):
    class Meta:
        model = CoreSettings
        # the Anthropic admin key is a secret and must never enter the audit log
        exclude = ("ai_anthropic_admin_key",)


class CustomFieldSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomField
        fields = "__all__"


class CodeSignTokenSerializer(serializers.ModelSerializer):
    class Meta:
        model = CodeSignToken
        fields = "__all__"


class KeyStoreSerializer(serializers.ModelSerializer):
    class Meta:
        model = GlobalKVStore
        fields = "__all__"


class URLActionSerializer(serializers.ModelSerializer):
    class Meta:
        model = URLAction
        fields = "__all__"


class ScheduleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Schedule
        fields = "__all__"

    def to_representation(self, instance):
        # we only need to show data for the schedule type, so this function strips out irrelevant fields
        # could have also done this on the frontend instead of here, but this is a bit cleaner
        ret = super().to_representation(instance)

        # need empty states so frontend doesn't break
        empty_states = {
            "run_time_weekdays": [],
            "monthly_months_of_year": [],
            "monthly_days_of_month": [],
            "monthly_weeks_of_month": [],
        }

        if instance.schedule_type == ScheduleType.DAILY:
            fields_to_clear = [
                "run_time_weekdays",
                "monthly_months_of_year",
                "monthly_days_of_month",
                "monthly_weeks_of_month",
            ]
            for field in fields_to_clear:
                ret[field] = empty_states[field]

        elif instance.schedule_type == ScheduleType.WEEKLY:
            fields_to_clear = [
                "monthly_months_of_year",
                "monthly_days_of_month",
                "monthly_weeks_of_month",
            ]
            for field in fields_to_clear:
                ret[field] = empty_states[field]

        elif instance.schedule_type == ScheduleType.MONTHLY:
            if instance.monthly_type == MonthlyType.DAYS:
                fields_to_clear = [
                    "monthly_weeks_of_month",
                    "run_time_weekdays",
                ]
                for field in fields_to_clear:
                    ret[field] = empty_states[field]

            elif instance.monthly_type == MonthlyType.WEEKS:
                fields_to_clear = [
                    "monthly_days_of_month",
                ]
                for field in fields_to_clear:
                    ret[field] = empty_states[field]

        return ret


class ScheduleAuditSerializer(serializers.ModelSerializer):
    class Meta:
        model = Schedule
        fields = "__all__"


_NATIVE_PROVIDERS_CACHE = {"at": 0.0, "rows": None}


def native_pi_providers(max_age: float = 300.0):
    """Providers the installed pi runtime supports natively, as reported by the bridge
    (GET /pi/providers): [{id, name, auth, api_key, base_url, base_url_required, model_count}].
    Returns None when the bridge cannot be asked. Cached briefly - it only changes on a pi
    upgrade, which restarts the bridge anyway."""
    import time

    import requests as _requests
    from django.conf import settings as _settings

    now = time.time()
    if _NATIVE_PROVIDERS_CACHE["rows"] is not None and now - _NATIVE_PROVIDERS_CACHE["at"] < max_age:
        return _NATIVE_PROVIDERS_CACHE["rows"]
    bridge = getattr(_settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
    try:
        rows = _requests.get(f"{bridge}/pi/providers", timeout=(3, 10)).json().get("providers") or None
    except Exception:
        rows = None
    if rows:
        _NATIVE_PROVIDERS_CACHE.update(at=now, rows=rows)
    return rows


class AIModelSerializer(serializers.ModelSerializer):
    provider_name = serializers.CharField(source="provider.name", read_only=True)

    class Meta:
        model = AIModel
        fields = "__all__"

    def validate_auto_summarize_tokens(self, value):
        v = int(value or 0)
        if v < 20000 or v > 1000000:
            raise serializers.ValidationError("Auto-summarize threshold must be between 20,000 and 1,000,000 tokens.")
        return v


class AIAgentGroupMemberSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIAgentGroupMember
        fields = (
            "id",
            "role",
            "provider",
            "model_id",
            "display_name",
            "thinking_level",
            "definition",
            "enabled",
        )

    def validate_role(self, value):
        from django.utils.text import slugify

        slug = slugify(str(value or "").strip())
        if not slug:
            raise serializers.ValidationError("Role needs a name (letters or numbers).")
        if len(slug) > 32:
            raise serializers.ValidationError("Role name is too long.")
        return slug


class AIAgentGroupSerializer(serializers.ModelSerializer):
    members = AIAgentGroupMemberSerializer(many=True, required=False)

    class Meta:
        model = AIAgentGroup
        fields = (
            "id",
            "name",
            "slug",
            "description",
            "kind",
            "workspace",
            "enabled",
            "is_default",
            "auto_summarize_tokens",
            "members",
            "created_time",
            "modified_time",
        )
        read_only_fields = ("slug", "created_time", "modified_time")

    def validate_auto_summarize_tokens(self, value):
        v = int(value or 0)
        if v < 20000 or v > 1000000:
            raise serializers.ValidationError("Auto-summarize threshold must be between 20,000 and 1,000,000 tokens.")
        return v

    def validate(self, attrs):
        if self.instance is None and not attrs.get("members"):
            raise serializers.ValidationError(
                {"members": "A group needs at least an orchestrator."}
            )
        return attrs

    def validate_members(self, value):
        from django.utils.text import slugify

        seen = set()
        has_orch = False
        for m in value or []:
            r = slugify(str(m.get("role") or "").strip())
            if not r:
                raise serializers.ValidationError("Every specialist needs a role name.")
            if r in seen:
                raise serializers.ValidationError(f"Duplicate role '{r}'.")
            seen.add(r)
            if r == "orchestrator":
                has_orch = True
            if not m.get("provider") or not m.get("model_id"):
                raise serializers.ValidationError(
                    f"Role '{r}' needs a provider and a model."
                )
            from core.agent_groups import ROLE_DEFINITIONS

            definition = str(m.get("definition") or "").strip()
            if not definition and r in ROLE_DEFINITIONS:
                m["definition"] = ROLE_DEFINITIONS[r]
            elif r != "orchestrator" and len(definition) < 20:
                raise serializers.ValidationError(
                    f"Role '{r}' needs a definition (what this specialist does). "
                    f"Open the definition icon next to the row."
                )
        if not has_orch:
            raise serializers.ValidationError("A group needs an orchestrator.")
        return value

    def _write_members(self, group, members):
        from core.models import AIAgentGroupMember

        keep_roles = set()
        for m in members or []:
            role = m["role"]
            keep_roles.add(role)
            AIAgentGroupMember.objects.update_or_create(
                group=group,
                role=role,
                defaults={
                    "provider": m.get("provider") or "",
                    "model_id": m.get("model_id") or "",
                    "display_name": m.get("display_name") or m.get("model_id") or "",
                    "thinking_level": m.get("thinking_level") or "medium",
                    # The backup model this role falls back to when its provider refuses outright.
                    "fallback_provider": m.get("fallback_provider") or "",
                    "fallback_model_id": m.get("fallback_model_id") or "",
                    "fallback_thinking_level": m.get("fallback_thinking_level") or "",
                    "definition": m.get("definition") or "",
                    "enabled": m.get("enabled", True),
                },
            )
        group.members.exclude(role__in=keep_roles).delete()

    def create(self, validated_data):
        from core.agent_groups import unique_slug

        members = validated_data.pop("members", [])
        validated_data["slug"] = unique_slug(validated_data.get("name") or "group")
        group = super().create(validated_data)
        self._write_members(group, members)
        return group

    def update(self, instance, validated_data):
        from core.agent_groups import unique_slug

        members = validated_data.pop("members", None)
        if "name" in validated_data and validated_data["name"] != instance.name:
            validated_data["slug"] = unique_slug(validated_data["name"], exclude_pk=instance.pk)
        group = super().update(instance, validated_data)
        if members is not None:
            self._write_members(group, members)
        return group


class AIProcedureSerializer(serializers.ModelSerializer):
    # Human-friendly 7-digit reference (0000001, 0000002, ...) = the row id zero-padded,
    # so a procedure can be named in a sentence without ambiguity.
    code = serializers.SerializerMethodField()

    class Meta:
        from core.models import AIProcedure

        model = AIProcedure
        fields = "__all__"
        read_only_fields = ("created", "updated")

    def get_code(self, obj) -> str:
        return f"{obj.id:07d}" if obj.id else ""


class AIProviderSerializer(serializers.ModelSerializer):
    models = AIModelSerializer(many=True, read_only=True)
    api_key_set = serializers.SerializerMethodField()

    class Meta:
        model = AIProvider
        fields = "__all__"
        extra_kwargs = {"api_key": {"write_only": True, "required": False}}

    def get_api_key_set(self, obj) -> bool:
        return bool(obj.api_key)

    def validate_name(self, value):
        """The provider id must be one the installed pi runtime supports NATIVELY.

        Why (2026-09-27): a DeepSeek key saved as provider "custom" failed every chat with
        "Model not found: custom/deepseek-flash" - pi files DeepSeek under "deepseek", and
        "custom" is not a provider the bridge can run at all. Asking the bridge (which asks
        pi) makes the list follow pi upgrades instead of a hardcoded one. If the bridge
        cannot be reached the id is accepted on shape alone - a wrong id only fails later,
        and refusing every save during a bridge restart would be worse.
        """
        import re

        v = str(value or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", v):
            raise serializers.ValidationError("Provider id must be lowercase letters, digits and dashes (e.g. deepseek).")
        if self.instance is not None and self.instance.name == v:
            return v  # unchanged - never block an edit of an existing row
        native = native_pi_providers()
        if native is None:
            return v
        row = next((p for p in native if p.get("id") == v), None)
        if row is None:
            sample = ", ".join(sorted(p["id"] for p in native)[:60])
            raise serializers.ValidationError(
                f"'{v}' is not a provider the installed pi runtime supports natively. Pick one of: {sample}"
            )
        if not row.get("api_key"):
            raise serializers.ValidationError(
                f"'{v}' only supports OAuth sign-in in pi, which this page cannot do - it needs an API key provider."
            )
        return v

    def validate_api_key(self, value):
        """Refuse anything that plainly is not an API key.

        A whole HTML error page was once saved here and dutifully sent to OpenAI, which
        answered `Incorrect API key provided: <!doctyp****tml>`. The field accepted it
        because nothing ever looked: it is a CharField, and any 139 characters fit. The
        cost of that is paid much later and somewhere else - the chat fails with a
        provider error that says nothing about the settings page it came from.

        Deliberately shape-based, not format-based: keys differ per provider and new ones
        appear, so this rejects what cannot be a key rather than allow-listing prefixes.
        Surrounding whitespace is stripped rather than rejected - a trailing newline from a
        copy/paste is the single most common way a valid key silently fails to work.
        """
        if value is None:
            return value
        v = str(value).strip()
        if not v:
            return v
        if "<" in v or ">" in v:
            raise serializers.ValidationError(
                "That does not look like an API key - it contains HTML. If you copied an "
                "error message by mistake, copy the key from the provider's dashboard instead."
            )
        if any(c.isspace() for c in v):
            raise serializers.ValidationError(
                "An API key cannot contain spaces or line breaks. Paste only the key itself."
            )
        if len(v) < 16:
            raise serializers.ValidationError(
                f"That key is only {len(v)} characters, which is too short to be valid."
            )
        if not all(32 < ord(c) < 127 for c in v):
            raise serializers.ValidationError(
                "That key contains non-printable or non-ASCII characters - it looks like it "
                "was mangled in copying. Copy it again from the provider's dashboard."
            )
        return v


class AITaskSerializer(serializers.ModelSerializer):
    hostname = serializers.CharField(source="agent.hostname", read_only=True)
    agent_id = serializers.CharField(source="agent.agent_id", read_only=True)
    model_display = serializers.SerializerMethodField()
    # Read-only, hostname-resolved view of `machines` (raw field stays [{agent_id,
    # role}] for editing) so the UI can render "<hostname> - <role>" without a
    # second round-trip. Missing/renamed agents degrade to hostname="" rather than
    # erroring - a task must keep working even if a secondary machine was deleted.
    machines_detail = serializers.SerializerMethodField()
    # The clock this task's wall-clock schedule is actually read on, resolved server-side
    # (explicit schedule_timezone, else the device's own). The UI must never work this out
    # for itself: a displayed zone that disagrees with the scheduler is worse than none.
    effective_timezone = serializers.CharField(read_only=True)
    # The device's timezone on its own, so the UI can default its viewer to "the client's
    # timezone" and can say when a task has been pinned somewhere else.
    agent_timezone = serializers.SerializerMethodField()
    # Where the device's timezone came from: the machine itself, or the global default
    # nobody set per-device. "The client's timezone" that is really "whatever Global
    # Settings says" is worth saying out loud - it is usually wrong for at least one site.
    agent_timezone_source = serializers.SerializerMethodField()

    class Meta:
        model = AITask
        fields = "__all__"

    def get_model_display(self, obj) -> str:
        return obj.model.display_name if obj.model else "(default)"

    def get_agent_timezone(self, obj) -> str:
        try:
            return obj.agent.timezone
        except Exception:
            return ""

    def get_agent_timezone_source(self, obj) -> str:
        try:
            return "agent" if obj.agent.time_zone else "global"
        except Exception:
            return ""

    def get_machines_detail(self, obj) -> list:
        from agents.models import Agent

        ids = [str((m or {}).get("agent_id") or "") for m in (obj.machines or [])]
        by_id = {
            a.agent_id: a
            for a in Agent.objects.select_related("site__client").filter(
                agent_id__in=ids
            )
        }
        out = []
        for m in obj.machines or []:
            aid = str((m or {}).get("agent_id") or "")
            a = by_id.get(aid)
            out.append(
                {
                    "agent_id": aid,
                    "role": (m or {}).get("role") or "",
                    "hostname": a.hostname if a else "",
                    "client": a.site.client.name if a else "",
                    "site": a.site.name if a else "",
                }
            )
        return out


class AITaskRunSerializer(serializers.ModelSerializer):
    source = serializers.CharField(read_only=True)
    source_name = serializers.CharField(read_only=True)
    hostname = serializers.SerializerMethodField()
    client = serializers.SerializerMethodField()
    site = serializers.SerializerMethodField()
    device_id = serializers.SerializerMethodField()

    class Meta:
        model = AITaskRun
        fields = "__all__"

    def get_hostname(self, obj) -> str:
        a = obj.get_agent()
        return a.hostname if a else ""

    def get_client(self, obj) -> str:
        a = obj.get_agent()
        return a.client.name if a else ""

    def get_site(self, obj) -> str:
        a = obj.get_agent()
        return a.site.name if a else ""

    def get_device_id(self, obj) -> str:
        a = obj.get_agent()
        return a.agent_id if a else ""


class BulkAICommandSerializer(serializers.ModelSerializer):
    model_display = serializers.SerializerMethodField()
    agent_ids = serializers.SerializerMethodField()
    target_summary = serializers.SerializerMethodField()

    class Meta:
        model = BulkAICommand
        fields = "__all__"

    def get_model_display(self, obj) -> str:
        return obj.model.display_name if obj.model else "(default)"

    def get_agent_ids(self, obj):
        if not obj.pk:
            return []
        return list(obj.agents.values_list("agent_id", flat=True))

    def get_target_summary(self, obj) -> str:
        agent_count = obj.agents.count() if obj.pk else 0
        if obj.target == "client" and obj.client:
            base = f"Client: {obj.client.name}"
        elif obj.target == "site" and obj.site:
            base = f"Site: {obj.site.name}"
        elif obj.target == "agents":
            base = f"{agent_count} selected agents"
        elif obj.target == "filter":
            groups = obj.filters or []
            n = len(groups)
            base = f"Filter ({n} group{'s' if n != 1 else ''})"
        else:
            base = "All agents"
        extra = []
        if obj.mon_type != "all":
            extra.append(obj.mon_type)
        if obj.os_type != "all":
            extra.append(obj.os_type)
        return base + (f" ({', '.join(extra)})" if extra else "")

class AITicketCompletionSerializer(serializers.ModelSerializer):
    """One "Complete this ticket" run, for the console. Read-only; every mutation goes through the
    start / approve / decline endpoints."""

    subject_name = serializers.CharField(source="subject.name", read_only=True, default="")
    rule_english = serializers.SerializerMethodField()

    class Meta:
        model = AITicketCompletion
        fields = (
            "id", "ticket_ref", "mode", "status", "started_by", "run_id", "subject", "subject_name",
            "summary", "verdict", "events", "fix_applied", "fix_broken", "proposed_procedures", "proposed_rule",
            "applied_procedure_ids", "applied_subject_id", "error_detail", "created", "updated",
            "rule_english",
        )

    def get_rule_english(self, obj) -> list:
        try:
            from core.ai_rules import english

            statements = (obj.proposed_rule or {}).get("statements") or {}
            return english(statements) if statements.get("blocks") else []
        except Exception:
            return []


class AIReportScheduleSerializer(serializers.ModelSerializer):
    cadence_display = serializers.SerializerMethodField()
    kind_display = serializers.SerializerMethodField()
    window_hours_effective = serializers.SerializerMethodField()

    class Meta:
        from core.models import AIReportSchedule

        model = AIReportSchedule
        fields = "__all__"

    def get_cadence_display(self, obj):
        return obj.get_cadence_display()

    def get_kind_display(self, obj):
        return obj.get_kind_display()

    def get_window_hours_effective(self, obj):
        return obj.effective_window_hours


class AITicketAutomationSubjectSerializer(serializers.ModelSerializer):
    procedure_titles = serializers.SerializerMethodField()
    mode_display = serializers.CharField(source="get_mode_display", read_only=True)

    class Meta:
        model = AITicketAutomationSubject
        exclude = ("approve_token", "reject_token")

    def get_procedure_titles(self, obj) -> list:
        return [f"{p.pk} {p.title}" for p in obj.procedures.all()]

    def validate_statements(self, value):
        """A rule is only saved if every condition, action and parameter in it is one the
        interpreter knows. Same principle as the bridge's tool gating: an unknown verb is not a
        mistake to paper over at run time, it is a rule that must not exist.

        The prelude (approval) and the terminator (stop) are written in HERE rather than trusted
        from the request, so no client - not the editor, not a direct API call - can save a rule
        without its gate."""
        from core.ai_rules import validate, with_defaults

        if value in (None, {}, []):
            return {}
        clean, errors = validate(value)
        if errors:
            raise serializers.ValidationError(errors[:8])
        return with_defaults(clean) if clean else {}

    def validate(self, attrs):
        """RUN_SCRIPT NAMES AN ATTACHED ACTION (owner, 2026-10-06).

        A saved rule never carries the command body: `bind_run_scripts` folds any inline `script`
        into the subject's Reviewed actions and leaves the rule naming it, so the rule stays short
        and the command has one home. A run_script that names neither an attached action nor an
        inline body cannot run, so it is rejected here rather than saved and ignored at run time.
        """
        from core.ai_rules import bind_run_scripts, unbound_run_scripts

        statements = attrs.get("statements", getattr(self.instance, "statements", None))
        actions = attrs.get("fix_actions", getattr(self.instance, "fix_actions", None))
        if isinstance(statements, dict) and statements.get("blocks"):
            bound, actions, _added, changed = bind_run_scripts(statements, actions)
            missing = unbound_run_scripts(
                bound, [a.get("name") for a in (actions or []) if isinstance(a, dict)])
            if missing:
                raise serializers.ValidationError({"statements": missing[:8]})
            if changed:
                attrs["statements"] = bound
                attrs["fix_actions"] = actions
        return attrs

    def validate_fix_actions(self, value):
        """Every reviewed action declares HOW DESTRUCTIVE IT IS (owner, 2026-10-15).

        A class is what lets code decide whether the approval gate may be skipped for this
        action, so it is not optional and it is not free text: an unknown value is rejected
        rather than quietly treated as safe, and an action that says nothing is stored as
        `mutating` (the fail-closed default). The command body and its class are reviewed
        together by the person who saves the action, which is the whole safety argument.
        """
        from core.ai_rules import ACTION_SAFETY_IDS, DEFAULT_ACTION_SAFETY

        if value in (None, []):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("fix_actions must be a list")
        out = []
        for i, a in enumerate(value):
            if not isinstance(a, dict):
                raise serializers.ValidationError(f"fix_actions[{i}] is not an object")
            a = dict(a)
            cls = str(a.get("safety") or "").strip().lower()
            if cls and cls not in ACTION_SAFETY_IDS:
                raise serializers.ValidationError(
                    f"fix_actions[{i}] '{a.get('name') or ''}': safety must be one of "
                    f"{', '.join(sorted(ACTION_SAFETY_IDS))} (it changes what may run without approval)")
            a["safety"] = cls or DEFAULT_ACTION_SAFETY
            out.append(a)
        return out


class AIProviderKeySerializer(serializers.ModelSerializer):
    """A pool key. `api_key` is write-only: only `api_key_set` and the hint ever go out."""

    api_key_set = serializers.SerializerMethodField()
    in_use = serializers.SerializerMethodField()

    class Meta:
        model = AIProviderKey
        fields = (
            "id",
            "provider",
            "label",
            "api_key",
            "api_key_set",
            "anthropic_key_id",
            "key_hint",
            "status",
            "expires_at",
            "workspace_id",
            "promoted_at",
            "retired_at",
            "last_synced",
            "last_error",
            "in_use",
        )
        read_only_fields = (
            "provider",
            "anthropic_key_id",  # set only by the rotation job, never trusted from a client
            "key_hint",
            "status",
            "workspace_id",
            "promoted_at",
            "retired_at",
            "last_synced",
            "last_error",
        )
        extra_kwargs = {"api_key": {"write_only": True, "required": False}}

    def get_api_key_set(self, obj) -> bool:
        return bool(obj.api_key)

    def get_in_use(self, obj) -> bool:
        return bool(obj.api_key) and obj.api_key == obj.provider.api_key

    def validate_label(self, value):
        v = (value or "").strip()
        if not v:
            raise serializers.ValidationError("Give the key a label.")
        return v

    def validate_api_key(self, value):
        v = (value or "").strip()
        if not v:
            raise serializers.ValidationError("A key is required.")
        return v

    def validate(self, attrs):
        if self.instance is None and not attrs.get("api_key"):
            raise serializers.ValidationError({"api_key": "A key is required."})
        return attrs
