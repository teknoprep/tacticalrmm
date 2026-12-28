import re
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone
from rest_framework import serializers

from tacticalrmm.permissions import _has_perm_on_client

from . import probes as probelib
from .models import (
    AiValidationTemplate,
    BackupNotify,
    BackupPolicy,
    BackupPolicyHostOverride,
    BackupRun,
    CloudAccount,
    IsolationRule,
    RestoreJob,
    RestoreTarget,
    StorageBackend,
    ValidationHost,
    ValidationRun,
    ValidationSchedule,
    ValidationTemplate,
)


def _is_superuser(user) -> bool:
    role = getattr(user, "role", None)
    return bool(user.is_superuser or (role and getattr(role, "is_superuser", False)))


def _check_client(serializer, client):
    request = serializer.context["request"]
    if client is None:
        if not _is_superuser(request.user):
            raise serializers.ValidationError({"client": "Only a superuser can create a global item."})
        return
    if not _has_perm_on_client(request.user, client.pk):
        raise serializers.ValidationError({"client": "You do not have access to this client."})


def _str_list(value, field):
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise serializers.ValidationError({field: "Must be a list of strings."})
    return [v.strip() for v in value if v.strip()]


EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


def _clean_recipients(value) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise serializers.ValidationError({"notify_recipients": "Must be a list of email addresses."})
    out = []
    for v in value:
        v = v.strip().lower()
        if not v:
            continue
        if len(v) > 254 or not EMAIL_RE.match(v):
            raise serializers.ValidationError({"notify_recipients": f"Not an email address: {v[:80]}"})
        if v not in out:
            out.append(v)
    if len(out) > 20:
        raise serializers.ValidationError({"notify_recipients": "At most 20 recipients."})
    return out


DB_HOOK_TYPES = ("postgres", "mariadb", "sqlite", "sqlserver")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\.]{1,64}$")
# the runner splits its env on "=" and builds shell commands: keep every hook value inert
BAD_PATH_CHARS = re.compile(r"""[\s'"`;$\\|&<>(){}*?!]""")


def _clean_db_hooks(value):
    if not isinstance(value, list) or len(value) > 20:
        raise serializers.ValidationError({"db_hooks": "Must be a list of at most 20 hooks."})
    out = []
    for hook in value:
        if not isinstance(hook, dict):
            raise serializers.ValidationError({"db_hooks": "Each hook must be an object."})
        for k, v in hook.items():
            if not isinstance(k, str) or not isinstance(v, (str, int, bool)):
                raise serializers.ValidationError({"db_hooks": "Hook values must be text, number or true/false."})
            for s in (k, v):
                if isinstance(s, str) and ("{{" in s or "=" in s):
                    raise serializers.ValidationError({"db_hooks": "Hook values cannot contain '=' or '{{'."})
        kind = hook.get("type")
        if kind not in DB_HOOK_TYPES:
            raise serializers.ValidationError({"db_hooks": f"Hook type must be one of {', '.join(DB_HOOK_TYPES)}."})
        if kind == "sqlite":
            path = hook.get("path")
            if not isinstance(path, str) or not path.startswith("/") or BAD_PATH_CHARS.search(path):
                raise serializers.ValidationError(
                    {"db_hooks": "SQLite hooks need an absolute path (starting with /) without spaces, quotes or semicolons."}
                )
        else:
            db = hook.get("database")
            if not isinstance(db, str) or not DB_NAME_RE.match(db):
                raise serializers.ValidationError(
                    {"db_hooks": f"{kind} hooks need a database name (letters, digits, _ - . up to 64)."}
                )
        out.append(hook)
    return out


MEDIA_MODES = ("none", "all", "selected")
MEDIA_KINDS = ("removable", "network", "fixed")
_MEDIA_BAD = re.compile(r"[\x00-\x1f\x7f]|\{\{")


def _clean_media(mode, paths):
    """(include_media, media_paths) as they are stored. 'selected' needs at least one entry with a path;
    'all' and 'none' never keep a list (nothing to select). Raises a ValidationError keyed by field."""
    if mode is not None and mode not in MEDIA_MODES:
        raise serializers.ValidationError({"include_media": "Use none, all or selected."})
    if mode != "selected":
        return mode, []
    if not isinstance(paths, list) or not paths:
        raise serializers.ValidationError({"media_paths": "Select at least one volume, or choose all connected media."})
    if len(paths) > 50:
        raise serializers.ValidationError({"media_paths": "At most 50 volumes."})
    out, seen = [], set()
    for e in paths:
        if not isinstance(e, dict):
            raise serializers.ValidationError({"media_paths": "Each volume must be an object with a path."})
        path = e.get("path")
        if not isinstance(path, str) or not path.strip():
            raise serializers.ValidationError({"media_paths": "A selected volume has an empty path."})
        path = path.strip()
        if len(path) > 500 or _MEDIA_BAD.search(path):
            raise serializers.ValidationError({"media_paths": "A volume path is too long or holds control characters."})
        kind = e.get("kind", "removable")
        if kind not in MEDIA_KINDS:
            raise serializers.ValidationError({"media_paths": "Volume kind must be removable, network or fixed."})
        if path.lower() in seen:
            continue
        seen.add(path.lower())
        row = {"kind": kind, "path": path}
        for k in ("label", "fs"):
            v = e.get(k)
            row[k] = _MEDIA_BAD.sub("", v)[:100] if isinstance(v, str) else ""
        size = e.get("size")
        row["size"] = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None
        out.append(row)
    return mode, out


class StorageBackendSerializer(serializers.ModelSerializer):
    provider_display = serializers.CharField(source="get_provider_display", read_only=True)
    client_name = serializers.SerializerMethodField()
    display = serializers.SerializerMethodField()
    has_secret = serializers.BooleanField(read_only=True)
    jobs = serializers.SerializerMethodField()
    # write-only: blank on update = keep what is stored
    secret = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=False)
    clear_secret = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = StorageBackend
        fields = [
            "id", "name", "provider", "provider_display", "client", "client_name",
            "host", "port", "share", "path", "region", "endpoint", "username", "tls",
            "bandwidth_kbps", "enabled", "display", "has_secret", "jobs",
            "secret", "clear_secret", "modified_time",
        ]
        read_only_fields = ["modified_time"]

    def get_timeout_minutes(self, obj):
        """The per-run limit in force (the job's current value; 360 when the job is gone); None = no limit."""
        from .logic import run_timeout_minutes

        return run_timeout_minutes(obj.policy)

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_display(self, obj):
        return obj.display_location()

    def get_jobs(self, obj):
        return obj.policies.count()

    def validate(self, data):
        if self.instance is None or "client" in data:
            _check_client(self, data.get("client", getattr(self.instance, "client", None)))
        provider = data.get("provider", getattr(self.instance, "provider", "s3"))
        get = lambda k: data.get(k, getattr(self.instance, k, "") if self.instance else "")  # noqa: E731
        need = {
            "s3": ["share"],
            "smb": ["host", "share"],
            "nfs": ["host", "share"],
            "ftp": ["host"],
            "sftp": ["host"],
            "local": ["path"],
        }[provider]
        labels = {"share": "bucket / share / export", "host": "host", "path": "path"}
        missing = [labels[k] for k in need if not get(k)]
        if missing:
            raise serializers.ValidationError(f"{provider.upper()} needs: {', '.join(missing)}")
        if provider == "s3" and get("endpoint") and not re.match(r"^https?://", get("endpoint")):
            raise serializers.ValidationError({"endpoint": "Must start with https:// or http://"})
        return data

    def _apply_secret(self, instance, secret, clear):
        if clear:
            instance.secret_enc = ""
        elif secret:
            instance.secret = secret

    def create(self, validated):
        secret = validated.pop("secret", "")
        clear = validated.pop("clear_secret", False)
        instance = StorageBackend(**validated)
        self._apply_secret(instance, secret, clear)
        instance.save()
        return instance

    def update(self, instance, validated):
        secret = validated.pop("secret", "")
        clear = validated.pop("clear_secret", False)
        for k, v in validated.items():
            setattr(instance, k, v)
        self._apply_secret(instance, secret, clear)
        instance.save()
        return instance


class BackupPolicySerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    site_name = serializers.SerializerMethodField()
    backend_name = serializers.SerializerMethodField()
    backend_provider = serializers.SerializerMethodField()

    class Meta:
        model = BackupPolicy
        fields = [
            "id", "name", "engine", "client", "client_name", "site", "site_name",
            "backend", "backend_name", "backend_provider",
            "paths", "excludes", "windows_paths", "windows_excludes",
            "os_target", "target_mode", "target_agents", "exclude_agents",
            "schedule_time", "schedule_days", "timezone", "jitter_seconds", "timeout_minutes",
            "consistency", "backuptype", "include_systemstate", "all_drives",
            "db_hooks", "freeze_max_seconds", "cow_percent",
            "include_docker_config", "include_media", "media_paths", "notify_mode", "notify_recipients",
            "keep_daily", "keep_weekly", "keep_monthly", "enabled", "modified_time",
        ]
        read_only_fields = ["modified_time"]

    def get_client_name(self, obj):
        return obj.client.name if obj.client else "All clients"

    def get_site_name(self, obj):
        return obj.site.name if obj.site else None

    def get_backend_name(self, obj):
        return obj.backend.name if obj.backend else None

    def get_backend_provider(self, obj):
        return obj.backend.provider if obj.backend else None

    def validate(self, data):
        inst = self.instance
        client = data.get("client", getattr(inst, "client", None))
        site = data.get("site", getattr(inst, "site", None))
        backend = data.get("backend", getattr(inst, "backend", None))
        if inst is None or "client" in data:
            _check_client(self, client)
        if site and (client is None or site.client_id != client.pk):
            raise serializers.ValidationError({"site": "Site must belong to the job's client."})
        if backend is None:
            raise serializers.ValidationError({"backend": "Pick a backup location."})
        if backend.client_id and (client is None or backend.client_id != client.pk):
            raise serializers.ValidationError(
                {"backend": "That location belongs to another client. Use one of this client's or a global one."}
            )
        for f in ("paths", "excludes", "windows_paths", "windows_excludes", "target_agents", "exclude_agents"):
            if f in data:
                data[f] = _str_list(data[f], f)
        if "schedule_time" in data and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", data["schedule_time"]):
            raise serializers.ValidationError({"schedule_time": "Use HH:MM (24h)."})
        if "schedule_days" in data:
            days = data["schedule_days"]
            if not isinstance(days, list) or not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
                raise serializers.ValidationError({"schedule_days": "Days are 0 (Mon) .. 6 (Sun)."})
            data["schedule_days"] = sorted(set(days))
        if "timezone" in data:
            try:
                ZoneInfo(data["timezone"])
            except (ZoneInfoNotFoundError, ValueError):
                raise serializers.ValidationError({"timezone": "Unknown time zone."})
        if "consistency" in data and data["consistency"] not in ("none", "crash", "app"):
            raise serializers.ValidationError({"consistency": "Use none, crash or app."})
        if "backuptype" in data and data["backuptype"] not in ("files", "image", "both"):
            raise serializers.ValidationError(
                {"backuptype": "Use files, image or both. System state is the separate Include system state option."}
            )
        if "notify_mode" in data and data["notify_mode"] not in ("none", "fail", "always"):
            raise serializers.ValidationError({"notify_mode": "Use none, fail or always."})
        if "notify_recipients" in data:
            data["notify_recipients"] = _clean_recipients(data["notify_recipients"])
        if "db_hooks" in data:
            data["db_hooks"] = _clean_db_hooks(data["db_hooks"])
        if "include_media" in data or "media_paths" in data:
            data["include_media"], data["media_paths"] = _clean_media(
                data.get("include_media", getattr(inst, "include_media", "none")) or "none",
                data.get("media_paths", getattr(inst, "media_paths", [])),
            )
        if "freeze_max_seconds" in data and not 1 <= data["freeze_max_seconds"] <= 60:
            raise serializers.ValidationError({"freeze_max_seconds": "Between 1 and 60 seconds."})
        if "cow_percent" in data and not 5 <= data["cow_percent"] <= 50:
            raise serializers.ValidationError({"cow_percent": "Between 5 and 50 percent."})
        consistency = data.get("consistency", getattr(inst, "consistency", "none"))
        backuptype = data.get("backuptype", getattr(inst, "backuptype", "files"))
        systemstate = data.get("include_systemstate", getattr(inst, "include_systemstate", False))
        all_drives = data.get("all_drives", getattr(inst, "all_drives", False))
        if backuptype in ("image", "both") and consistency not in ("crash", "app"):
            raise serializers.ValidationError(
                {"backuptype": "Image backups need a snapshot: set consistency to crash or app."}
            )
        os_target = data.get("os_target", getattr(inst, "os_target", "any"))
        if systemstate and os_target == "linux":
            raise serializers.ValidationError(
                {"include_systemstate": "System state is Windows-only: it cannot be included in a job that targets Linux only."}
            )
        # for a job on both OS the option is accepted; only Windows hosts act on it (Linux hosts log and skip it)
        lp = data.get("paths", getattr(inst, "paths", []))
        wp = data.get("windows_paths", getattr(inst, "windows_paths", []))
        # a Windows job with the system-state option and no paths is a "system state only" job
        needs_paths = not all_drives and not (systemstate and backuptype == "files")
        if not all_drives and os_target in ("any", "linux") and not lp:
            raise serializers.ValidationError({"paths": "Add at least one Linux path (or choose all drives, or set the job to Windows only)."})
        if needs_paths and os_target in ("any", "windows") and not wp:
            # no Windows path named: the job gets the default set (C:\Users, C:\ProgramData, C:\inetpub, C:\Shares, C:\srv;
            # the runner skips the ones that do not exist on a host)
            from .logic import WINDOWS_DEFAULT_PATHS

            data["windows_paths"] = list(WINDOWS_DEFAULT_PATHS)
        notify_mode = data.get("notify_mode", getattr(inst, "notify_mode", "none"))
        recipients = data.get("notify_recipients", getattr(inst, "notify_recipients", []))
        if notify_mode != "none" and not recipients:
            raise serializers.ValidationError({"notify_recipients": "Add at least one recipient, or set Email results to No email."})
        if backend.provider == "nfs" and os_target != "linux":
            raise serializers.ValidationError({"backend": "NFS locations are Linux-only. Set the job to Linux only, or use SMB."})
        return data


class BackupPolicyHostOverrideSerializer(serializers.ModelSerializer):
    """Per-host override of a job. null = inherit. `policy` and `agent_id` come from the URL."""

    class Meta:
        model = BackupPolicyHostOverride
        fields = [
            "scheduled", "backuptype", "include_systemstate", "all_drives", "paths", "excludes",
            "consistency", "db_hooks", "include_docker_config", "include_media", "media_paths", "notify_mode",
            "modified_by", "modified_time",
        ]
        read_only_fields = ["modified_by", "modified_time"]

    def validate(self, data):
        for f in ("paths", "excludes"):
            if data.get(f) is not None:
                data[f] = _str_list(data[f], f)
        if data.get("db_hooks") is not None:
            data["db_hooks"] = _clean_db_hooks(data["db_hooks"])
        if "include_media" in data or "media_paths" in data:
            # null include_media = inherit the job's media settings (and its list): nothing of our own to keep
            data["include_media"], data["media_paths"] = _clean_media(data.get("include_media"), data.get("media_paths"))
        if data.get("backuptype") is not None and data["backuptype"] not in ("files", "image", "both"):
            raise serializers.ValidationError(
                {"backuptype": "Use files, image or both. System state is the separate Include system state option."}
            )
        if data.get("include_systemstate") and self.context.get("os_target") == "linux":
            raise serializers.ValidationError(
                {"include_systemstate": "System state is Windows-only: this job targets Linux only."}
            )
        if data.get("consistency") is not None and data["consistency"] not in ("none", "crash", "app"):
            raise serializers.ValidationError({"consistency": "Use none, crash or app."})
        if data.get("notify_mode") is not None and data["notify_mode"] not in ("none", "fail", "always"):
            raise serializers.ValidationError({"notify_mode": "Use none, fail or always."})
        return data


class BackupRunSerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    site_name = serializers.SerializerMethodField()
    backend_name = serializers.SerializerMethodField()
    policy_name = serializers.SerializerMethodField()
    engine = serializers.SerializerMethodField()
    age_hours = serializers.SerializerMethodField()
    snapshot_short = serializers.SerializerMethodField()
    summary = serializers.SerializerMethodField()
    timeout_minutes = serializers.SerializerMethodField()
    log_age_seconds = serializers.SerializerMethodField()
    stalled = serializers.SerializerMethodField()

    class Meta:
        model = BackupRun
        fields = [
            "id", "host", "agent_id", "os", "client", "client_name", "site", "site_name",
            "policy", "policy_name", "backend", "backend_name", "status",
            "trigger", "bytes_added", "total_bytes", "files_new", "snapshots", "snapshot_id",
            "systemstate_snapshot_id", "systemstate_bytes", "systemstate_added", "hook_results",
            "duration_seconds", "message", "dispatch_after", "dispatched_at", "volumes_seen",
            "started_at", "finished_at", "created_time", "age_hours",
            "snapshot_short", "job_id", "files_changed", "files_unmodified", "files_deleted",
            "bytes_new_files", "bytes_removed", "total_files", "diff_parent", "warnings", "skipped", "summary", "timeout_minutes",
            "cancel_requested", "cancel_reason", "last_phase", "current_action", "progress_pct", "progress_bytes_done",
            "progress_bytes_total", "progress_eta_seconds", "progress_files_done", "last_activity",
            "progress_speed_bps", "progress_avg_bps", "progress_target",
            "log_age_seconds", "stalled", "engine",
        ]

    def get_engine(self, obj):
        return obj.policy.engine if obj.policy else "restic"

    def _tel(self, obj):
        from . import livelog

        return livelog.telemetry({f: getattr(obj, f, None) for f in (
            "status", "started_at", "last_activity", "current_action", "progress_pct", "progress_bytes_done",
            "progress_bytes_total", "progress_eta_seconds", "progress_files_done",
            "progress_speed_bps", "progress_avg_bps", "progress_target")})

    def get_log_age_seconds(self, obj):
        return self._tel(obj)["log_age_seconds"]

    def get_stalled(self, obj):
        return self._tel(obj)["stalled"]

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_site_name(self, obj):
        return obj.site.name if obj.site else None

    def get_backend_name(self, obj):
        return obj.backend.name if obj.backend else None

    def get_policy_name(self, obj):
        return obj.policy.name if obj.policy else None

    def get_snapshot_short(self, obj):
        return (obj.snapshot_id or "")[:8]

    def get_timeout_minutes(self, obj):
        from .logic import run_timeout_minutes

        if obj.policy_id is None:
            return None
        return run_timeout_minutes(obj.policy)

    def get_summary(self, obj):
        from . import report

        return report.run_summary(obj)

    def get_age_hours(self, obj):
        ref = obj.finished_at or obj.started_at or obj.created_time
        if not ref:
            return None
        return round((timezone.now() - ref).total_seconds() / 3600, 1)


class RestoreJobSerializer(serializers.ModelSerializer):
    """The list/detail row of a restore. No token, and the log has its own endpoint."""

    client_name = serializers.SerializerMethodField()
    site_name = serializers.SerializerMethodField()
    backend_name = serializers.SerializerMethodField()
    image_path = serializers.SerializerMethodField()

    class Meta:
        model = RestoreJob
        fields = [
            "id", "host", "agent_id", "client", "client_name", "site", "site_name", "backend", "backend_name",
            "snapshot_id", "snapshot_time", "kind", "paths", "target_path", "overwrite", "status",
            "cancel_requested", "requested_by", "created_time", "dispatched_at", "started_at", "finished_at",
            "files_restored", "bytes_restored", "message", "image_session", "image_path", "extract_snapshot_id",
            "extract_forgotten", "target_kind", "target", "target_agent_id", "authoritative_sysvol",
        ]

    target = serializers.SerializerMethodField()

    def get_target(self, obj):
        if obj.kind != "server":
            return None
        t = RestoreTarget.objects.select_related("validation_host", "cloud_account", "isolation_rule", "validation_run").filter(restore=obj).first()
        return RestoreTargetSerializer(t).data if t else None

    def get_image_path(self, obj):
        return obj.image_session.image_path if obj.image_session_id else ""

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_site_name(self, obj):
        return obj.site.name if obj.site else None

    def get_backend_name(self, obj):
        return obj.backend.name if obj.backend else None


class RestoreTargetSerializer(serializers.ModelSerializer):
    """Where a whole-server restore went and how it is doing. No keys, no tokens, no pre-signed URLs; the log is the
    runner's (already scrubbed of the repository secrets)."""

    host_name = serializers.SerializerMethodField()
    account_name = serializers.SerializerMethodField()
    rule_name = serializers.SerializerMethodField()
    checks = serializers.SerializerMethodField()
    can_destroy = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()

    class Meta:
        model = RestoreTarget
        fields = [
            "id", "kind", "os", "source_run_id", "target_agent_id", "validation_host", "host_name", "vmid", "cores",
            "memory_mb", "disk_gb", "keep", "isolation_mode", "isolation_rule", "rule_name", "region", "instance_type",
            "subnet_id", "security_group_id", "cloud_account", "account_name", "created_ids", "status", "error",
            "created_time", "started_at", "finished_at", "destroyed_at", "checks", "can_destroy", "link",
        ]

    def to_representation(self, obj):
        out = super().to_representation(obj)
        out["created_ids"] = {k: v for k, v in (out.get("created_ids") or {}).items() if k not in ("s3_upload",)}
        return out

    def get_host_name(self, obj):
        return obj.validation_host.name if obj.validation_host_id else None

    def get_account_name(self, obj):
        return obj.cloud_account.name if obj.cloud_account_id else None

    def get_rule_name(self, obj):
        return obj.isolation_rule.name if obj.isolation_rule_id else None

    def get_checks(self, obj):
        return [
            {"id": c.get("id"), "status": c.get("status"), "observed": c.get("observed", "")}
            for c in (obj.validation_run.checks if obj.validation_run_id else [])
        ]

    def get_can_destroy(self, obj):
        from . import serverrestore

        return serverrestore.can_destroy(obj)[0]

    def get_link(self, obj):
        """Where to look at the kept machine: the AWS console page of the instance, or the Proxmox VM id."""
        ids = obj.created_ids or {}
        if obj.kind == "aws" and ids.get("instance") and obj.region and obj.status == "ok":
            return f"https://{obj.region}.console.aws.amazon.com/ec2/home?region={obj.region}#InstanceDetails:instanceId={ids['instance']}"
        return ""


class CloudAccountSerializer(serializers.ModelSerializer):
    """Superuser only (the view enforces it). The keys are write-only: has_keys says whether both are stored.
    They are used by the backend alone and never reach an agent, a job document or EC2 user-data."""

    has_keys = serializers.BooleanField(read_only=True)
    instance_types = serializers.SerializerMethodField()   # the allow-list the restore form offers (settings, with a default)
    access_key = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=True)
    secret_key = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=False)

    class Meta:
        model = CloudAccount
        fields = [
            "id", "name", "provider", "region", "assume_role_arn", "enabled", "has_keys", "access_key", "secret_key",
            "instance_types", "created_time", "modified_time",
        ]
        read_only_fields = ["id", "created_time", "modified_time"]

    def get_instance_types(self, obj):
        from .serverrestore import aws_instance_allowlist

        return aws_instance_allowlist()

    def validate_region(self, v):
        from .serverrestore import RE_REGION

        if not RE_REGION.match(v):
            raise serializers.ValidationError("Must look like us-east-1.")
        return v

    def validate_assume_role_arn(self, v):
        if v and not re.match(r"^arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]+$", v):
            raise serializers.ValidationError("Must be an IAM role ARN.")
        return v

    def create(self, validated):
        ak, sk = validated.pop("access_key", ""), validated.pop("secret_key", "")
        obj = CloudAccount(**validated)
        if ak:
            obj.access_key = ak
        if sk:
            obj.secret_key = sk
        obj.save()
        return obj

    def update(self, obj, validated):
        ak, sk = validated.pop("access_key", ""), validated.pop("secret_key", "")
        for k, v in validated.items():
            setattr(obj, k, v)
        if ak:   # blank = keep what is stored
            obj.access_key = ak
        if sk:
            obj.secret_key = sk
        obj.save()
        return obj


EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


class BackupNotifySerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()

    class Meta:
        model = BackupNotify
        fields = [
            "id", "name", "client", "client_name", "recipients", "digest", "digest_time", "digest_days",
            "timezone", "only_problems", "failures", "enabled", "last_digest_date", "last_sent",
            "last_result", "modified_time",
        ]
        read_only_fields = ["last_digest_date", "last_sent", "last_result", "modified_time"]

    def get_client_name(self, obj):
        return obj.client.name if obj.client else "All clients"

    def validate(self, data):
        inst = self.instance
        if inst is None or "client" in data:
            _check_client(self, data.get("client", getattr(inst, "client", None)))
        if "recipients" in data:
            rec = data["recipients"]
            if isinstance(rec, str):
                rec = re.split(r"[\s,;]+", rec)
            rec = _str_list(rec, "recipients")
            bad = [r for r in rec if not EMAIL_RE.match(r)]
            if bad:
                raise serializers.ValidationError({"recipients": f"Not an email address: {', '.join(bad[:3])}"})
            data["recipients"] = sorted(set(rec), key=rec.index)
        if not data.get("recipients", getattr(inst, "recipients", [])):
            raise serializers.ValidationError({"recipients": "Add at least one recipient."})
        if "digest_time" in data and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", data["digest_time"]):
            raise serializers.ValidationError({"digest_time": "Use HH:MM (24h)."})
        if "digest_days" in data:
            days = data["digest_days"]
            if not isinstance(days, list) or not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
                raise serializers.ValidationError({"digest_days": "Days are 0 (Mon) .. 6 (Sun)."})
            data["digest_days"] = sorted(set(days))
        if "timezone" in data:
            try:
                ZoneInfo(data["timezone"])
            except (ZoneInfoNotFoundError, ValueError):
                raise serializers.ValidationError({"timezone": "Unknown time zone."})
        return data


# --------------------------------------------------------------------------- restore validation
# Everything below ends up in shell commands on a Proxmox host (names, bridge, storage, hosts), so
# each value is checked against a strict whitelist here, and the runner quotes it again.

import ipaddress  # noqa: E402

_FPR = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}=?$")
_PUBKEY_LINE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]{20,}( \S+)?$")
_PVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}$")
_BRIDGE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,14}$")
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_FEATURE = re.compile(r"^[a-z0-9_]{1,32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
DB_CHECK_TYPES = ("postgres", "mariadb")
MAX_DB_CHECKS = 10


def _ipv4(value, field):
    try:
        return ipaddress.IPv4Address(str(value))
    except ValueError:
        raise serializers.ValidationError({field: f"{value!r} is not an IPv4 address."})


def clean_db_checks(value) -> list:
    """[{type, name, dump_path, database, query, min}] — a dump to load into a throw-away database, and
    one query whose single numeric result must be at least `min`. The runner passes every value as an
    argument, never through a shell string."""
    if not isinstance(value, list) or len(value) > MAX_DB_CHECKS:
        raise serializers.ValidationError({"db_checks": f"Must be a list of at most {MAX_DB_CHECKS} checks."})
    out = []
    for c in value:
        if not isinstance(c, dict):
            raise serializers.ValidationError({"db_checks": "Each check must be an object."})
        typ = c.get("type")
        dump = c.get("dump_path")
        db = c.get("database", "")
        query = c.get("query")
        minimum = c.get("min", 1)
        if typ not in DB_CHECK_TYPES:
            raise serializers.ValidationError({"db_checks": f"type must be one of {', '.join(DB_CHECK_TYPES)}."})
        if not isinstance(dump, str) or not dump.startswith("/") or ".." in dump.split("/") or _BAD_CTRL.search(dump):
            raise serializers.ValidationError({"db_checks": "dump_path must be an absolute path inside the restored paths."})
        if not isinstance(db, str) or (db and not DB_NAME_RE.match(db)):
            raise serializers.ValidationError({"db_checks": "database has characters that are not allowed."})
        if not isinstance(query, str) or not query.strip() or len(query) > 1000 or _BAD_CTRL.search(query):
            raise serializers.ValidationError({"db_checks": "query is required (max 1000 characters, one line)."})
        if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
            raise serializers.ValidationError({"db_checks": "min must be a whole number, 0 or more."})
        out.append({"type": typ, "dump_path": dump, "database": db, "query": query.strip(), "min": minimum})
    return out


_BAD_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _eff(serializer, attrs, name):
    """The value a field will have after this save: the new value, else the stored one, else the model default."""
    if name in attrs:
        return attrs[name]
    if serializer.instance is not None:
        return getattr(serializer.instance, name)
    return serializer.Meta.model._meta.get_field(name).get_default()


class ValidationHostSerializer(serializers.ModelSerializer):
    class Meta:
        model = ValidationHost
        fields = [
            "id", "name", "agent_id", "node", "storage", "bridge", "cidr", "gateway", "vmid_min", "vmid_max",
            "max_concurrent", "disk_quota_gb", "min_free_pct", "rmm_hosts", "dns_allow", "enabled",
            "mode", "ssh_host", "ssh_port", "ssh_user", "ssh_key_enc", "has_ssh_key", "ssh_fingerprint",
            "last_direct_ok", "last_direct_error", "created_time", "modified_time",
            "restore_vmid_min", "restore_vmid_max", "scratch_dir", "scratch_quota_gb", "iso_state", "iso_last_error",
        ]
        # bridge / cidr / gateway are legacy (isolation mode 'none' of hosts set up by hand): kept, shown, never
        # written through the API any more. iso_state / iso_last_error are what the runner reports.
        read_only_fields = [
            "id", "created_time", "modified_time", "last_direct_ok", "last_direct_error",
            "bridge", "cidr", "gateway", "iso_state", "iso_last_error",
        ]
        extra_kwargs = {
            "ssh_key_enc": {"write_only": True, "required": False, "allow_blank": True},
            "agent_id": {"required": False, "allow_blank": True},
        }

    has_ssh_key = serializers.SerializerMethodField()

    def get_has_ssh_key(self, obj):
        return bool(obj.ssh_key_enc)

    def validate_ssh_host(self, v):
        v = (v or "").strip()
        if v and not _HOSTNAME.match(v):
            raise serializers.ValidationError("A host name or IPv4 address.")
        return v

    def validate_ssh_user(self, v):
        v = (v or "").strip() or "root"
        if not re.match(r"^[a-z_][a-z0-9_.\-]{0,31}$", v):
            raise serializers.ValidationError("A plain user name.")
        return v

    def validate_ssh_port(self, v):
        if not 1 <= v <= 65535:
            raise serializers.ValidationError("1-65535.")
        return v

    def validate_ssh_fingerprint(self, v):
        v = (v or "").strip()
        if v and not (_FPR.match(v) or _PUBKEY_LINE.match(v)):
            raise serializers.ValidationError("A SHA256:... fingerprint or a public key line (ssh-ed25519 AAAA...).")
        return v

    def validate_ssh_key_enc(self, v):
        """The plaintext private key comes in on this write-only field and is stored encrypted."""
        v = (v or "").strip()
        if not v:
            return ""   # blank on update = keep the key on file
        if len(v) > 16384 or "PRIVATE KEY" not in v.split("\n", 1)[0]:
            raise serializers.ValidationError("Not an SSH private key (expected a -----BEGIN ... PRIVATE KEY----- block).")
        from .crypto import encrypt

        return encrypt(v + "\n")

    def validate_node(self, v):
        if not _PVE_NAME.match(v):
            raise serializers.ValidationError("Letters, digits, dot, dash and underscore only.")
        return v

    validate_storage = validate_node

    def validate_scratch_dir(self, v):
        v = (v or "").strip()
        if not re.match(r"^/[A-Za-z0-9_./-]{1,200}$", v) or ".." in v.split("/") or v.rstrip("/") in ("", "/etc", "/var", "/root", "/usr"):
            raise serializers.ValidationError("An absolute directory of its own, e.g. /var/lib/rmmv-scratch.")
        return v

    def validate_agent_id(self, v):
        if not v:
            return ""   # direct hosts have none; validate() decides whether it is required
        if not re.match(r"^[A-Za-z0-9]{10,64}$", v):
            raise serializers.ValidationError("Not a valid agent id.")
        return v

    def validate_rmm_hosts(self, v):
        v = _str_list(v, "rmm_hosts")
        if not v or len(v) > 10:
            raise serializers.ValidationError("One to ten host names or IPv4 addresses.")
        for h in v:
            if not _HOSTNAME.match(h):
                raise serializers.ValidationError(f"{h!r} is not a host name or IPv4 address.")
        return v

    def validate_dns_allow(self, v):
        v = _str_list(v, "dns_allow")
        if len(v) > 4:
            raise serializers.ValidationError("At most four DNS servers.")
        for ip in v:
            _ipv4(ip, "dns_allow")
        return v

    def validate(self, attrs):
        g = lambda k: _eff(self, attrs, k)  # noqa: E731
        lo, hi = g("vmid_min"), g("vmid_max")
        if not (100 <= lo <= hi <= 999999999) or hi - lo > 99:
            raise serializers.ValidationError({"vmid_max": "Range must be inside 100.. and at most 100 ids wide."})
        rlo, rhi = g("restore_vmid_min"), g("restore_vmid_max")
        if not (100 <= rlo <= rhi <= 999999999) or rhi - rlo > 99:
            raise serializers.ValidationError({"restore_vmid_max": "Range must be inside 100.. and at most 100 ids wide."})
        if rlo <= hi and lo <= rhi:
            raise serializers.ValidationError(
                {"restore_vmid_min": "The kept-VM range must not overlap the validation range (the sweep would destroy kept VMs)."}
            )
        if not 1 <= g("scratch_quota_gb") <= 100000:
            raise serializers.ValidationError({"scratch_quota_gb": "Between 1 and 100000."})
        if not 1 <= g("max_concurrent") <= 4:
            raise serializers.ValidationError({"max_concurrent": "Between 1 and 4."})
        if not 10 <= g("min_free_pct") <= 90:
            raise serializers.ValidationError({"min_free_pct": "Between 10 and 90."})
        if not 1 <= g("disk_quota_gb") <= 100000:
            raise serializers.ValidationError({"disk_quota_gb": "Between 1 and 100000."})
        mode = g("mode")
        if mode == "agent":
            if not g("agent_id"):
                raise serializers.ValidationError({"agent_id": "A host in agent mode needs the agent installed on the Proxmox host."})
        elif mode == "direct":
            if not g("ssh_host"):
                raise serializers.ValidationError({"ssh_host": "A direct host needs the SSH host name or address."})
            has_key = bool(attrs["ssh_key_enc"]) if attrs.get("ssh_key_enc") else bool(getattr(self.instance, "ssh_key_enc", ""))
            if not has_key:
                raise serializers.ValidationError({"ssh_key_enc": "A direct host needs an SSH private key."})
            if not g("agent_id"):
                # runs and guards key off agent_id: a direct host gets a stable synthetic one
                attrs["agent_id"] = "direct" + secrets.token_hex(8)
        # a blank key on update means 'keep'; never overwrite the stored key with ''
        if self.instance is not None and not attrs.get("ssh_key_enc"):
            attrs.pop("ssh_key_enc", None)
        return attrs


ISO_PORT_PROTOS = ("tcp", "udp")
MAX_ISO_ENTRIES = 100
_FORBIDDEN_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "0.0.0.0/8")]


def clean_iso_ips(value) -> list:
    out = []
    for v in _str_list(value, "allow_ips"):
        try:
            net = ipaddress.IPv4Network(v, strict=False)
        except ValueError:
            raise serializers.ValidationError(f"{v!r} is not an IPv4 address or CIDR.")
        if net.prefixlen < 8:
            raise serializers.ValidationError(f"{v!r} is too wide: a CIDR must be /8 or narrower.")
        if any(net.overlaps(f) for f in _FORBIDDEN_NETS):
            raise serializers.ValidationError(f"{v!r} is loopback, link-local, multicast or 'this network'.")
        text = str(net.network_address) if net.prefixlen == 32 else str(net)
        if text not in out:
            out.append(text)
    return out


def clean_iso_hosts(value) -> list:
    out = []
    for v in _str_list(value, "allow_hosts"):
        v = v.lower().rstrip(".")
        if not _HOSTNAME.match(v):
            raise serializers.ValidationError(f"{v!r} is not a host name.")
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", v):
            raise serializers.ValidationError(f"{v!r} is an address: put it under allowed IPs.")
        if v not in out:
            out.append(v)
    return out


def clean_iso_ports(value) -> list:
    if not isinstance(value, list) or len(value) > 20:
        raise serializers.ValidationError("A list of at most 20 {proto, port} entries.")
    out = []
    for p in value:
        if not isinstance(p, dict) or p.get("proto") not in ISO_PORT_PROTOS:
            raise serializers.ValidationError("Each port entry needs proto tcp or udp.")
        port = p.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise serializers.ValidationError("port must be a whole number 1-65535.")
        e = {"proto": p["proto"], "port": port}
        if e not in out:
            out.append(e)
    return out


def iso_preview(allow_ips, allow_hosts, allow_ports) -> list[str]:
    """What the rule lets a VM reach, one line per destination (host names are resolved on the Proxmox host at run time)."""
    ports = ",".join(f"{p['proto']}/{p['port']}" for p in allow_ports or []) or "no ports"
    return [f"{d} -> {ports}" for d in list(allow_ips or []) + list(allow_hosts or [])]


class IsolationRuleSerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    scope = serializers.SerializerMethodField()
    preview = serializers.SerializerMethodField()
    in_use = serializers.SerializerMethodField()

    class Meta:
        model = IsolationRule
        fields = [
            "id", "name", "client", "client_name", "scope", "description", "allow_ips", "allow_hosts", "allow_ports",
            "note", "enabled", "preview", "in_use", "created_time", "modified_time",
        ]
        read_only_fields = ["id", "created_time", "modified_time"]

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_scope(self, obj):
        return "client" if obj.client_id else "global"

    def get_preview(self, obj):
        return iso_preview(obj.allow_ips, obj.allow_hosts, obj.allow_ports)

    def get_in_use(self, obj):
        return obj.schedules.count()

    def validate_name(self, v):
        v = (v or "").strip()
        if not v or len(v) > 100 or _BAD_CTRL.search(v):
            raise serializers.ValidationError("A name of up to 100 characters.")
        return v

    def validate_allow_ips(self, v):
        return clean_iso_ips(v)

    def validate_allow_hosts(self, v):
        return clean_iso_hosts(v)

    def validate_allow_ports(self, v):
        return clean_iso_ports(v)

    def validate(self, attrs):
        g = lambda k: _eff(self, attrs, k)  # noqa: E731
        _check_client(self, g("client"))
        ips, hosts = g("allow_ips") or [], g("allow_hosts") or []
        if not ips and not hosts:
            raise serializers.ValidationError({"allow_ips": "Allow at least one IP, CIDR or host name."})
        if len(ips) + len(hosts) > MAX_ISO_ENTRIES:
            raise serializers.ValidationError({"allow_ips": f"At most {MAX_ISO_ENTRIES} entries in all."})
        if not g("allow_ports"):
            raise serializers.ValidationError({"allow_ports": "Allow at least one port."})
        if self.instance is not None and "client" in attrs and attrs["client"] != self.instance.client:
            if self.instance.schedules.exclude(client=attrs["client"]).exists():
                raise serializers.ValidationError({"client": "Schedules of other clients use this rule."})
        return attrs


class ValidationTemplateSerializer(serializers.ModelSerializer):
    host_name = serializers.SerializerMethodField()

    class Meta:
        model = ValidationTemplate
        fields = ["id", "host", "host_name", "name", "os", "template_vmid", "cores", "memory_mb", "features", "enabled"]
        read_only_fields = ["id"]

    def get_host_name(self, obj):
        return obj.host.name

    def validate_features(self, v):
        v = _str_list(v, "features")
        for f in v:
            if not _FEATURE.match(f):
                raise serializers.ValidationError(f"{f!r}: lowercase letters, digits and underscore only.")
        return v

    def validate(self, attrs):
        host = _eff(self, attrs, "host")
        vmid = _eff(self, attrs, "template_vmid")
        if host and host.vmid_min <= vmid <= host.vmid_max:
            raise serializers.ValidationError({"template_vmid": "A template must not live in the validation VM id range."})
        if not 1 <= _eff(self, attrs, "cores") <= 16:
            raise serializers.ValidationError({"cores": "Between 1 and 16."})
        if not 512 <= _eff(self, attrs, "memory_mb") <= 65536:
            raise serializers.ValidationError({"memory_mb": "Between 512 and 65536."})
        return attrs


class ValidationScheduleSerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    template_name = serializers.SerializerMethodField()
    backend_name = serializers.SerializerMethodField()

    class Meta:
        model = ValidationSchedule
        fields = [
            "id", "name", "client", "client_name", "backend", "backend_name", "source_agent_id", "source_host",
            "snapshot", "template", "template_name", "paths", "sample_files", "sample_max_mb", "db_checks",
            "max_restore_gb", "frequency", "run_time", "timezone", "last_dispatch_date", "enabled",
            "isolation_mode", "isolation_rule", "isolation_rule_name", "ai_template", "ai_template_name",
            "ai_required", "created_time", "modified_time",
        ]
        read_only_fields = ["id", "source_host", "last_dispatch_date", "created_time", "modified_time"]

    isolation_rule_name = serializers.SerializerMethodField()
    ai_template_name = serializers.SerializerMethodField()

    def get_ai_template_name(self, obj):
        return obj.ai_template.name if obj.ai_template else None

    def validate_ai_template(self, v):
        if v is not None and not v.enabled:
            raise serializers.ValidationError("This AI template is disabled.")
        return v

    def get_isolation_rule_name(self, obj):
        return obj.isolation_rule.name if obj.isolation_rule else None

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_template_name(self, obj):
        return obj.template.name

    def get_backend_name(self, obj):
        return obj.backend.name

    def validate_snapshot(self, v):
        if v != "latest_ok" and not _HEX64.match(v):
            raise serializers.ValidationError("latest_ok, or the full 64-character snapshot id.")
        return v

    def validate_paths(self, v):
        v = _str_list(v, "paths")
        if not v or len(v) > 50:
            raise serializers.ValidationError("One to 50 absolute snapshot paths.")
        for p in v:
            if not p.startswith("/") or ".." in p.split("/") or _BAD_CTRL.search(p) or p.strip("/") == "":
                raise serializers.ValidationError(f"Not an acceptable path: {p[:100]!r}")
        return v

    def validate_db_checks(self, v):
        return clean_db_checks(v)

    def validate_run_time(self, v):
        if not _HHMM.match(v):
            raise serializers.ValidationError("HH:MM.")
        return v

    def validate_timezone(self, v):
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise serializers.ValidationError("Unknown time zone.")
        return v

    def validate(self, attrs):
        g = lambda k: _eff(self, attrs, k)  # noqa: E731
        _check_client(self, g("client"))
        if not 1 <= g("frequency") <= 365:
            raise serializers.ValidationError({"frequency": "Between 1 and 365 days."})
        if not 1 <= g("sample_files") <= 500:
            raise serializers.ValidationError({"sample_files": "Between 1 and 500."})
        if not 1 <= g("sample_max_mb") <= 4096:
            raise serializers.ValidationError({"sample_max_mb": "Between 1 and 4096."})
        tpl = g("template")
        if tpl and not tpl.enabled:
            raise serializers.ValidationError({"template": "This template is disabled."})
        if tpl and not 1 <= g("max_restore_gb") <= tpl.host.disk_quota_gb:
            raise serializers.ValidationError({"max_restore_gb": f"Between 1 and the host quota ({tpl.host.disk_quota_gb} GB)."})
        backend = g("backend")
        client = g("client")
        if backend and backend.client_id and client and backend.client_id != client.pk:
            raise serializers.ValidationError({"backend": "This location belongs to another client."})
        ai_tpl = g("ai_template")
        if ai_tpl is not None and ai_tpl.client_id is not None and (client is None or ai_tpl.client_id != client.pk):
            raise serializers.ValidationError({"ai_template": "This AI template belongs to another client."})
        if g("ai_required") and ai_tpl is None:
            raise serializers.ValidationError({"ai_required": "Pick an AI template first."})
        mode = g("isolation_mode")
        if self.instance is None and "isolation_mode" not in attrs and not attrs.get("isolation_rule"):
            from .validation import default_rule

            attrs["isolation_rule"] = default_rule()   # a schedule made without isolation settings gets the default rule
        rule = attrs.get("isolation_rule") if "isolation_rule" in attrs else getattr(self.instance, "isolation_rule", None)
        if mode == "rule":
            if rule is None:
                raise serializers.ValidationError({"isolation_rule": "Pick an isolation rule for mode 'rule'."})
            if not rule.enabled:
                raise serializers.ValidationError({"isolation_rule": "This rule is disabled."})
            if rule.client_id is not None:
                if client is None or rule.client_id != client.pk:
                    raise serializers.ValidationError({"isolation_rule": "This rule belongs to another client."})
        else:
            attrs["isolation_rule"] = None   # none / no-network use no rule
        for c in g("db_checks") or []:
            feat = "pg" if c["type"] == "postgres" else "mariadb"
            if tpl and feat not in (tpl.features or []):
                raise serializers.ValidationError({"db_checks": f"The template has no '{feat}' feature."})
        return attrs


class ValidationRunSerializer(serializers.ModelSerializer):
    """Never the token, never the log (own endpoint). `evidence.plan` is server-side config, no secrets."""

    client_name = serializers.SerializerMethodField()
    schedule_name = serializers.SerializerMethodField()
    source_host = serializers.SerializerMethodField()

    class Meta:
        model = ValidationRun
        fields = [
            "id", "schedule", "schedule_name", "client", "client_name", "backend", "mode", "source_agent_id",
            "source_host", "snapshot_id", "snapshot_time", "template_name", "pve_agent_id", "vmid", "vm_name",
            "status", "verdict", "checks", "evidence", "isolation_mode", "isolation_rule_name", "iso_evidence", "cancel_requested", "dispatched_at", "started_at",
            "finished_at", "cleaned_at", "message", "created_time",
            "ai_template_name", "ai_status", "ai_findings", "ai_raw", "ai_started", "ai_finished", "ai_required",
        ]

    # ai_* is ADVISORY and shown next to the verdict, never merged into it. ai_required says whether the schedule
    # would have downgraded the run to 'warn' on a non-pass AI result (a snapshot taken when the run was planned).
    ai_required = serializers.SerializerMethodField()

    def get_ai_required(self, obj):
        return bool(((obj.evidence or {}).get("plan") or {}).get("ai", {}).get("required"))

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_schedule_name(self, obj):
        return obj.schedule.name if obj.schedule else None

    def get_source_host(self, obj):
        return (obj.evidence or {}).get("plan", {}).get("source_host", "")

    def to_representation(self, obj):
        out = super().to_representation(obj)
        plan = (out.get("evidence") or {}).get("plan")
        if isinstance(plan, dict) and "upload_urls" in plan:   # pre-signed S3 part URLs of an AWS Windows restore
            out["evidence"] = {**out["evidence"], "plan": {k: v for k, v in plan.items() if k != "upload_urls"}}
        return out


class AiValidationTemplateSerializer(serializers.ModelSerializer):
    """The probes are screened here with the SAME deny-list the runner applies (probes.DENY_PATTERNS)."""

    client_name = serializers.SerializerMethodField()
    scope = serializers.SerializerMethodField()
    in_use = serializers.SerializerMethodField()

    class Meta:
        model = AiValidationTemplate
        fields = [
            "id", "name", "client", "client_name", "scope", "description", "prompt", "probes", "evidence_scope",
            "model_hint", "max_output_bytes", "enabled", "in_use", "created_time", "modified_time",
        ]
        read_only_fields = ["id", "created_time", "modified_time"]

    def get_client_name(self, obj):
        return obj.client.name if obj.client else None

    def get_scope(self, obj):
        return "client" if obj.client_id else "global"

    def get_in_use(self, obj):
        return obj.schedules.count()

    def validate_name(self, v):
        v = (v or "").strip()
        if not v or len(v) > 100 or _BAD_CTRL.search(v):
            raise serializers.ValidationError("A name of up to 100 characters.")
        return v

    def validate_prompt(self, v):
        v = (v or "").strip()
        if len(v) < 10 or len(v) > 20000:
            raise serializers.ValidationError("The instruction must be 10 to 20000 characters.")
        return v

    def validate_probes(self, v):
        try:
            return probelib.clean_probes(v)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def validate_evidence_scope(self, v):
        try:
            return probelib.clean_scope(v)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def validate_max_output_bytes(self, v):
        if not 1000 <= v <= 200000:
            raise serializers.ValidationError("1000 to 200000 bytes.")
        return v

    def validate(self, attrs):
        g = lambda k: _eff(self, attrs, k)  # noqa: E731
        _check_client(self, g("client"))
        return attrs
