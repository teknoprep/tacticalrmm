from django.db import models

from .crypto import decrypt, encrypt


def _all_days():
    return [0, 1, 2, 3, 4, 5, 6]


def _default_rmm_hosts():
    return ["api.blueuc.com"]


def _default_dns_allow():
    return ["8.8.8.8"]


class StorageBackend(models.Model):
    """A backup destination. Per company (client set) or global (client empty, superadmin).

    The provider decides how the agent reaches it:
      s3    restic's native S3 backend (AWS, Wasabi, B2-S3, MinIO, ...)
      smb   rclone's smb backend — no mount, works the same on Linux and Windows
      ftp   rclone ftp (plain or TLS)
      sftp  rclone sftp
      nfs   mounted by the runner on Linux, then a restic local repo (Windows: not supported)
      local a path on the host itself (a second disk, a USB shelf)

    Secrets (password / S3 secret key) are encrypted at rest and never returned by the API.
    """

    PROVIDERS = [
        ("s3", "S3 / object storage"),
        ("smb", "SMB / CIFS share"),
        ("nfs", "NFS export"),
        ("ftp", "FTP / FTPS"),
        ("sftp", "SFTP"),
        ("local", "Local path"),
    ]

    name = models.CharField(max_length=100)
    provider = models.CharField(max_length=10, choices=PROVIDERS, default="s3")
    location = models.CharField(max_length=255, blank=True, default="")  # legacy display field
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE,
        related_name="backup_backends",
        help_text="Empty means a global backend (superadmin).",
    )
    host = models.CharField(max_length=255, blank=True, default="")
    port = models.PositiveIntegerField(null=True, blank=True)
    share = models.CharField(
        max_length=255, blank=True, default="",
        help_text="SMB share, S3 bucket, NFS export, or FTP/SFTP base directory",
    )
    path = models.CharField(
        max_length=255, blank=True, default="",
        help_text="Sub-path / prefix inside the share or bucket",
    )
    region = models.CharField(max_length=50, blank=True, default="")
    endpoint = models.CharField(
        max_length=255, blank=True, default="",
        help_text="S3 endpoint URL for non-AWS stores, e.g. https://minio.example:9000",
    )
    username = models.CharField(
        max_length=255, blank=True, default="",
        help_text="SMB/FTP/SFTP user, or the S3 access key id",
    )
    secret_enc = models.TextField(blank=True, default="")
    tls = models.BooleanField(default=True, help_text="FTP: use explicit TLS")
    retention = models.CharField(max_length=100, blank=True, default="14d/8w/12m")
    bandwidth_kbps = models.PositiveIntegerField(
        default=0, help_text="Upload limit in KiB/s (1000 ≈ 8 Mbit). 0 = unlimited"
    )
    enabled = models.BooleanField(default=True)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Backup destination"

    def __str__(self) -> str:
        return f"{self.name} ({self.get_provider_display()})"

    @property
    def secret(self) -> str:
        return decrypt(self.secret_enc)

    @secret.setter
    def secret(self, value: str) -> None:
        self.secret_enc = encrypt(value)

    @property
    def has_secret(self) -> bool:
        return bool(self.secret_enc)

    def display_location(self) -> str:
        if self.provider == "s3":
            ep = self.endpoint or f"s3.{self.region or 'us-east-1'}.amazonaws.com"
            return f"{ep}/{self.share}/{self.path}".rstrip("/")
        if self.provider == "local":
            return self.path or self.share
        host = f"{self.host}:{self.port}" if self.port else self.host
        return f"{host}/{self.share}/{self.path}".replace("//", "/").rstrip("/")


class BackupPolicy(models.Model):
    TARGET_MODES = [("servers", "All servers in scope"), ("selected", "Selected agents")]
    CONSISTENCY = [("none", "none"), ("crash", "crash-consistent snapshot"), ("app", "app-consistent (DB hooks)")]
    IMAGE_MODES = [("off", "file only"), ("image", "image only"), ("both", "file and image")]
    BACKUP_TYPES = [
        ("files", "Files"),
        ("image", "Image"),
        ("both", "Files and image"),
    ]
    # 'systemstate' is no longer a type (migration 0020 turns it into files + include_systemstate). The stored value is
    # still understood by logic.effective_settings, so an old row or an old client keeps working.
    LEGACY_BACKUP_TYPES = ("systemstate",)
    NOTIFY_MODES = [("none", "No email"), ("fail", "Failures only"), ("always", "Failures and successes")]
    OS_TARGETS = [("any", "Linux and Windows"), ("linux", "Linux only"), ("windows", "Windows only")]
    MEDIA_MODES = [("none", "No removable or network media"), ("all", "All connected media (auto-detect)"), ("selected", "Only the selected media")]
    ENGINES = [("restic", "restic"), ("winimg", "Windows image (winimg)")]

    name = models.CharField(max_length=100)
    # what moves the data: restic (default, every existing policy) or the host's own winimg tool (see runners/winimg.ps1)
    engine = models.CharField(max_length=16, choices=ENGINES, default="restic")
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE,
        related_name="backup_policies",
        help_text="Empty means a global policy (superadmin).",
    )
    site = models.ForeignKey(
        "clients.Site", null=True, blank=True, on_delete=models.CASCADE,
        related_name="backup_policies",
    )
    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="policies",
    )
    # what to protect
    paths = models.JSONField(default=list, blank=True)            # Linux paths
    excludes = models.JSONField(default=list, blank=True)         # Linux excludes
    windows_paths = models.JSONField(default=list, blank=True)
    windows_excludes = models.JSONField(default=list, blank=True)
    os_target = models.CharField(max_length=10, choices=OS_TARGETS, default="any")
    target_mode = models.CharField(max_length=10, choices=TARGET_MODES, default="servers")
    target_agents = models.JSONField(default=list, blank=True)    # agent_id strings, always included
    exclude_agents = models.JSONField(default=list, blank=True)   # agent_id strings, never included
    timeout_minutes = models.PositiveIntegerField(
        null=True, blank=True, default=360,
        help_text="Per-run wall-clock limit in minutes, including the wait for the host's lock. Blank or 0 means no limit.",
    )
    # consistency / image
    consistency = models.CharField(max_length=10, choices=CONSISTENCY, default="none")
    # image_mode is superseded by backuptype (migration 0009 copies it over); nothing reads it any more
    image_mode = models.CharField(max_length=10, choices=IMAGE_MODES, default="off")
    backuptype = models.CharField(max_length=12, choices=BACKUP_TYPES, default="files")
    # Windows: an independent, additive wbadmin system-state snapshot (on top of files / image / both)
    include_systemstate = models.BooleanField(default=False)
    all_drives = models.BooleanField(default=False)              # every local drive instead of the path list
    db_hooks = models.JSONField(default=list, blank=True)         # [{"type": "postgres", "database": "x"}, ...]
    freeze_max_seconds = models.PositiveIntegerField(default=10)
    cow_percent = models.PositiveIntegerField(default=15)
    include_docker_config = models.BooleanField(default=False)   # also back up /docker, /etc/docker, compose dirs + an export
    # removable / network media: off by default. all = whatever is connected at run time; selected = media_paths
    include_media = models.CharField(max_length=8, choices=MEDIA_MODES, default="none")
    media_paths = models.JSONField(default=list, blank=True)     # [{"kind","path","label","fs","size"}], see logic.clean_media_paths
    # when
    schedule = models.CharField(max_length=100, blank=True, default="")  # legacy cron text
    schedule_time = models.CharField(max_length=5, default="02:00")      # HH:MM, policy tz
    schedule_days = models.JSONField(default=_all_days, blank=True)      # 0=Mon .. 6=Sun
    timezone = models.CharField(max_length=64, default="America/New_York")
    jitter_seconds = models.PositiveIntegerField(default=1800)
    last_dispatch_date = models.DateField(null=True, blank=True)
    # how long
    keep_daily = models.PositiveIntegerField(default=14)
    keep_weekly = models.PositiveIntegerField(default=8)
    keep_monthly = models.PositiveIntegerField(default=12)
    # email results of this job (separate from the company-wide BackupNotify rules)
    notify_mode = models.CharField(max_length=10, choices=NOTIFY_MODES, default="none")
    notify_recipients = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "Backup policies"

    def __str__(self) -> str:
        return self.name


class BackupPolicyHostOverride(models.Model):
    """Per-host changes to one job. A null field inherits the job's value (see logic.effective_settings)."""

    policy = models.ForeignKey(BackupPolicy, on_delete=models.CASCADE, related_name="host_overrides")
    agent_id = models.CharField(max_length=255)
    scheduled = models.BooleanField(null=True, blank=True)
    backuptype = models.CharField(max_length=12, choices=BackupPolicy.BACKUP_TYPES, null=True, blank=True)
    include_systemstate = models.BooleanField(null=True, blank=True)
    all_drives = models.BooleanField(null=True, blank=True)
    paths = models.JSONField(null=True, blank=True)      # drives / paths for this host (its own OS)
    excludes = models.JSONField(null=True, blank=True)
    consistency = models.CharField(max_length=10, choices=BackupPolicy.CONSISTENCY, null=True, blank=True)
    db_hooks = models.JSONField(null=True, blank=True)
    include_docker_config = models.BooleanField(null=True, blank=True)
    include_media = models.CharField(max_length=8, choices=BackupPolicy.MEDIA_MODES, null=True, blank=True)   # null = inherit
    media_paths = models.JSONField(default=list, blank=True)   # used only when include_media is "selected"
    notify_mode = models.CharField(max_length=10, choices=BackupPolicy.NOTIFY_MODES, null=True, blank=True)
    modified_by = models.CharField(max_length=255, blank=True, default="")
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("policy", "agent_id")]

    def __str__(self) -> str:
        return f"{self.policy_id}/{self.agent_id}"


class BackupRun(models.Model):
    """One attempt to back up one host.

    `host` is a hostname, not an Agent FK: a run can exist for a host with no agent yet, and
    removing an agent must not erase the evidence of its backups. `agent_id` is kept alongside.
    """

    STATUSES = [
        ("pending", "Pending"),        # agent offline at dispatch time; retried
        ("dispatched", "Dispatched"),  # launcher sent, runner not yet reporting
        ("running", "Running"),
        ("ok", "OK"),
        ("warn", "Warning"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),    # stopped by an operator
    ]
    TRIGGERS = [
        ("schedule", "Schedule"),
        ("manual", "Manual"),
        ("bulk", "Bulk"),
        ("seed", "Initial seed"),
    ]

    host = models.CharField(max_length=255)
    agent_id = models.CharField(max_length=255, blank=True, default="")
    os = models.CharField(max_length=10, blank=True, default="")
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="backup_runs",
    )
    site = models.ForeignKey(
        "clients.Site", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="backup_runs",
    )
    policy = models.ForeignKey(
        BackupPolicy, null=True, blank=True, on_delete=models.SET_NULL, related_name="runs",
    )
    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL, related_name="runs",
    )
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    trigger = models.CharField(max_length=10, choices=TRIGGERS, default="schedule")
    cancel_requested = models.BooleanField(default=False)   # operator pressed Stop; the runner polls for it
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    dispatch_after = models.DateTimeField(null=True, blank=True)  # schedule time + jitter
    dispatched_at = models.DateTimeField(null=True, blank=True)
    bytes_added = models.BigIntegerField(default=0)
    total_bytes = models.BigIntegerField(default=0)
    files_new = models.PositiveIntegerField(default=0)
    snapshots = models.PositiveIntegerField(default=0)
    snapshot_id = models.CharField(max_length=64, blank=True, default="")
    # the separate system-state snapshot of a run that also took files / image (tags rmm-backup, run-<id>, job-<id>, systemstate)
    systemstate_snapshot_id = models.CharField(max_length=64, blank=True, default="")
    systemstate_bytes = models.BigIntegerField(null=True, blank=True)    # logical size of that snapshot
    systemstate_added = models.BigIntegerField(null=True, blank=True)    # what it added to the repository
    consistency_achieved = models.CharField(max_length=16, blank=True, default="")
    snapshot_backend = models.CharField(max_length=10, blank=True, default="")
    freeze_ms = models.PositiveIntegerField(null=True, blank=True)
    hook_results = models.JSONField(default=dict, blank=True)     # hook name -> ok | failed
    docker_detected = models.BooleanField(default=False)          # reported by the runner on every run
    docker_seen_at = models.DateTimeField(null=True, blank=True)  # set when the runner saw Docker
    docker_projects = models.JSONField(default=list, blank=True)  # compose working dirs, max 50, no secrets
    docker_containers = models.PositiveIntegerField(default=0)
    volumes_seen = models.JSONField(default=list, blank=True)     # [{"path","fstype","size"}] local drives the runner found
    # Windows runner: does the host have wbadmin.exe (decides supported vs manual system-state restore). null = not reported
    wbadmin_available = models.BooleanField(null=True, blank=True, default=None)
    duration_seconds = models.PositiveIntegerField(default=0)
    # run summary. null = the runner did not report it (old rows, failed diff): shown as "unknown", never guessed
    job_id = models.PositiveIntegerField(null=True, blank=True)
    files_changed = models.BigIntegerField(null=True, blank=True)
    files_unmodified = models.BigIntegerField(null=True, blank=True)
    files_deleted = models.BigIntegerField(null=True, blank=True)
    bytes_new_files = models.BigIntegerField(null=True, blank=True)
    bytes_removed = models.BigIntegerField(null=True, blank=True)
    total_files = models.BigIntegerField(null=True, blank=True)
    diff_parent = models.CharField(max_length=64, blank=True, default="")   # full snapshot id the delta was measured against
    warnings = models.JSONField(default=list, blank=True)                   # max 50 strings
    skipped = models.JSONField(default=list, blank=True)                    # max 200 {path, reason}
    message = models.TextField(blank=True, default="")
    log = models.TextField(blank=True, default="")
    log_bytes = models.BigIntegerField(default=0)   # absolute stream position of the end of `log` (live log)
    # bytes the runner has sent: log_bytes minus the ##PROGRESS machine lines that are not stored
    log_sent = models.BigIntegerField(default=0)
    # live telemetry (parsed from the runner's ##PROGRESS lines)
    current_action = models.CharField(max_length=200, blank=True, default="")
    progress_pct = models.FloatField(null=True, blank=True)
    progress_bytes_done = models.BigIntegerField(null=True, blank=True)
    progress_bytes_total = models.BigIntegerField(null=True, blank=True)
    progress_eta_seconds = models.IntegerField(null=True, blank=True)
    progress_files_done = models.IntegerField(null=True, blank=True)
    progress_speed_bps = models.BigIntegerField(null=True, blank=True)   # bytes/s over the runner's last sample window
    progress_avg_bps = models.BigIntegerField(null=True, blank=True)     # bytes/s since the current target started
    progress_target = models.CharField(max_length=200, blank=True, default="")   # the volume / path being backed up
    last_activity = models.DateTimeField(null=True, blank=True)   # last time the runner sent anything
    last_heartbeat = models.DateTimeField(null=True, blank=True)  # last GET /backup/agent/cancel/ poll (written by the endpoint only)
    cancel_reason = models.CharField(max_length=200, blank=True, default="")   # who pressed Stop
    last_phase = models.CharField(max_length=200, blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    notified_at = models.DateTimeField(null=True, blank=True)     # per-job result email handled (set before sending)
    created_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_time"]
        indexes = [models.Index(fields=["host", "-created_time"])]

    def __str__(self) -> str:
        return f"{self.host} {self.status} {self.created_time:%Y-%m-%d %H:%M}"


class BackupRepoKey(models.Model):
    """The restic repository password for one host on one destination.

    Minted on the first job for that pair and never changed casually: lose it and the repo is
    ciphertext. Encrypted at rest; escrow it (IT Notebook) — see docs/04 §4.8.
    """

    backend = models.ForeignKey(StorageBackend, on_delete=models.CASCADE, related_name="repo_keys")
    agent_id = models.CharField(max_length=255)
    host = models.CharField(max_length=255)
    # fixed at creation so a hostname or client rename does not orphan the repository
    repo_path = models.CharField(max_length=255, default="")
    password_enc = models.TextField()
    created_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("backend", "agent_id")]

    @property
    def password(self) -> str:
        return decrypt(self.password_enc)


class BackupNotify(models.Model):
    """Who hears about backups, and when. Per company (client set) or global (client empty).

    - digest: a scheduled report (health + problems + CSV) for the client, or every client if global
    - failures: an email as soon as a run in scope ends in error (batched per scheduler tick)
    Recipients are plain addresses; mail goes through TRMM's own SMTP settings (Core settings).
    """

    name = models.CharField(max_length=255)
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE, related_name="backup_notify"
    )
    recipients = models.JSONField(default=list)
    digest = models.BooleanField(default=True)
    digest_time = models.CharField(max_length=5, default="07:00")  # HH:MM in `timezone`
    digest_days = models.JSONField(default=_all_days)  # 0 = Monday
    timezone = models.CharField(max_length=64, default="UTC")
    only_problems = models.BooleanField(default=False, help_text="skip the digest when everything is ok")
    failures = models.BooleanField(default=True)
    enabled = models.BooleanField(default=True)
    last_digest_date = models.DateField(null=True, blank=True)
    last_failure_check = models.DateTimeField(null=True, blank=True)
    last_sent = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=500, blank=True, default="")
    modified_time = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class BrowseRequest(models.Model):
    """One read-only question put to an agent about a repository, and its answer (the cache).

    The agent runs `restic snapshots --json` or `restic ls --json <snapshot> <dir>` (non-recursive)
    and posts the result back; the web app never opens the repository, so it never decrypts a
    storage key or repository password for this. A finished row is the cache for
    (backend, agent_id, op, snapshot_id, path) for CACHE_DAYS days, until a backup/forget run on the
    same repository expires it.
    """

    OPS = [("snapshots", "Snapshots"), ("ls", "List a folder"), ("ils", "List a folder inside an image")]
    STATUSES = [
        ("pending", "Pending"),
        ("dispatched", "Dispatched"),
        ("done", "Done"),
        ("error", "Error"),
        ("expired", "Expired"),
    ]
    CACHE_DAYS = 7
    MAX_ENTRIES = 5000

    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL, related_name="browse_requests",
    )
    agent_id = models.CharField(max_length=255)
    op = models.CharField(max_length=10, choices=OPS)
    snapshot_id = models.CharField(max_length=64, blank=True, default="")
    path = models.TextField(blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)   # {"entries": [...]} | {"snapshots": [...]} | {"error": "..."}
    truncated = models.BooleanField(default=False)
    # op 'ils': answered by the long-lived image session on the Proxmox host, not by the source agent
    image_session = models.ForeignKey(
        "ImageSession", null=True, blank=True, on_delete=models.SET_NULL, related_name="browse_requests",
    )
    requested_by = models.CharField(max_length=255, blank=True, default="")
    created_time = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_time"]
        indexes = [models.Index(fields=["backend", "agent_id", "op", "snapshot_id"], name="backup_brow_lookup_idx")]

    def __str__(self) -> str:
        return f"browse {self.op} {self.agent_id} {self.status}"


class MediaScan(models.Model):
    """One question put to an agent: which removable / network volumes are connected right now?

    Same plumbing as BrowseRequest: queued here, dispatched to the agent as a runner in mode `media` with a one-time
    token, the agent fetches its task and posts the answer back. No repository is involved (nothing to decrypt). The
    newest finished scan of a host is the cache the web form shows, with its time.
    results: [{"kind": "removable|network|fixed", "path", "label", "fs", "size", "free"}]
    """

    STATUSES = [
        ("pending", "Pending"),
        ("dispatched", "Dispatched"),
        ("done", "Done"),
        ("error", "Error"),
        ("expired", "Expired"),
    ]
    MAX_ENTRIES = 200

    host = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="media_scans")
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    requested_by = models.CharField(max_length=255, blank=True, default="")
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    results = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]

    def __str__(self) -> str:
        return f"media scan {self.host_id} {self.status}"


class RestoreJob(models.Model):
    """One restore of files (or one image, as a file) from a snapshot back to the same host.

    Never `--delete`, never an overwrite unless the operator typed the hostname; the default target
    is a fresh directory (see logic.validate_restore). Written to the AuditLog when created.
    """

    KINDS = [
        ("files", "Files and folders"),
        ("image", "Disk image (as a file)"),
        ("imagefiles", "Files and folders from inside an image"),
        ("server", "Whole server"),
        ("systemstate", "System state (Windows)"),
    ]
    STATUSES = [
        ("extracting", "Copying files out of the image"),
        ("pending", "Pending"),
        ("dispatched", "Dispatched"),
        ("running", "Running"),
        ("ok", "OK"),
        ("warn", "Warning"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
    ]

    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL, related_name="restores",
    )
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.SET_NULL, related_name="backup_restores",
    )
    site = models.ForeignKey(
        "clients.Site", null=True, blank=True, on_delete=models.SET_NULL, related_name="backup_restores",
    )
    agent_id = models.CharField(max_length=255)
    host = models.CharField(max_length=255)
    snapshot_id = models.CharField(max_length=64)           # the full 64-hex id, never "latest"
    snapshot_time = models.DateTimeField(null=True, blank=True)
    kind = models.CharField(max_length=12, choices=KINDS, default="files")
    # kind 'server': copied from RestoreTarget.kind so the list can be filtered without a join
    target_kind = models.CharField(max_length=14, blank=True, default="", db_index=True)
    paths = models.JSONField(default=list, blank=True)
    # kind 'imagefiles': the files are copied out of the mounted image by the Proxmox host into an extract
    # snapshot (tag rmm-extract); the target agent restores from that, then it is forgotten
    image_session = models.ForeignKey(
        "ImageSession", null=True, blank=True, on_delete=models.SET_NULL, related_name="restores",
    )
    extract_snapshot_id = models.CharField(max_length=64, blank=True, default="")
    extract_forgotten = models.BooleanField(default=False)
    target_path = models.TextField(blank=True, default="")  # empty + overwrite = the original location
    overwrite = models.BooleanField(default=False)
    # kind 'systemstate': agent_id/host are the SOURCE host (whose repository holds the snapshot); the restore runs on
    # target_agent_id (empty = the same agent). authoritative_sysvol adds -authsysvol (Active Directory).
    target_agent_id = models.CharField(max_length=255, blank=True, default="")
    authoritative_sysvol = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    cancel_requested = models.BooleanField(default=False)
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    requested_by = models.CharField(max_length=255, blank=True, default="")
    created_time = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    files_restored = models.PositiveIntegerField(default=0)
    bytes_restored = models.BigIntegerField(default=0)
    message = models.TextField(blank=True, default="")
    log = models.TextField(blank=True, default="")
    log_bytes = models.BigIntegerField(default=0)   # absolute stream position of the end of `log` (live log)

    class Meta:
        ordering = ["-created_time"]

    def __str__(self) -> str:
        return f"restore {self.host} {self.status} {self.created_time:%Y-%m-%d %H:%M}"


class ImageSession(models.Model):
    """A disk image of a snapshot, dumped to scratch space and mounted READ-ONLY on a Proxmox validation host
    so single files can be browsed and restored. The runner (runners/proxmox-imount.sh) runs on the host
    (agent or direct SSH transport), never in Django; this row is its state and its token holder.
    It ends after IDLE_MINUTES without use or HARD_CAP_HOURS in total, whichever is first."""

    STATUSES = [
        ("pending", "Pending"),
        ("dispatched", "Dispatched"),
        ("mounting", "Dumping and mounting"),
        ("ready", "Ready"),
        ("expired", "Expired"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
    ]
    ACTIVE = ("pending", "dispatched", "mounting", "ready")
    IDLE_MINUTES = 30
    HARD_CAP_HOURS = 4

    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL, related_name="image_sessions",
    )
    source_agent_id = models.CharField(max_length=255)
    snapshot_id = models.CharField(max_length=64)
    image_path = models.TextField()
    exec_host = models.ForeignKey(
        "ValidationHost", null=True, blank=True, on_delete=models.SET_NULL, related_name="image_sessions",
    )
    status = models.CharField(max_length=12, choices=STATUSES, default="pending")
    # 'winimg': served by the winimg mounter service (no exec_host; image_path holds the manifest, see winimgmounter.py)
    engine = models.CharField(max_length=10, choices=[("proxmox", "Proxmox host"), ("winimg", "winimg mounter")], default="proxmox")
    mounter_session_id = models.CharField(max_length=64, blank=True, default="")
    scratch_bytes = models.BigIntegerField(default=0)
    mount_point = models.CharField(max_length=255, blank=True, default="")
    parts = models.JSONField(default=list, blank=True)   # [{"name": "p1", "fstype": "ntfs", "size": n, "browsable": bool, "note": ""}]
    error = models.TextField(blank=True, default="")
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    local_pid = models.IntegerField(null=True, blank=True)   # direct transport: the local ssh child
    requested_by = models.CharField(max_length=255, blank=True, default="")
    created_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_time"]

    def __str__(self) -> str:
        return f"image session {self.snapshot_id[:8]} {self.image_path} {self.status}"


# --------------------------------------------------------------------------- restore validation
# A restore is only proven when it was restored somewhere and looked at. These models drive a
# throw-away VM on a Proxmox host: restic runs on the Proxmox host, the VM only sees the restored
# files, behind a deny-by-default firewall that the runner self-tests before any data is attached.
# The verdict is computed on the server from the reported checks (validation.evaluate_validation).


def _default_allow_ports():
    return [{"proto": "udp", "port": 53}, {"proto": "tcp", "port": 443}, {"proto": "tcp", "port": 53}]


class IsolationRule(models.Model):
    """A reusable, named list of what a validation VM may reach. Applied automatically on the Proxmox host
    (bridge + nftables table, see runners/proxmox-validate.sh ensure_isolation); a run copies the rule
    into its plan when it is created, so editing a rule never changes a run that already started."""

    name = models.CharField(max_length=100, unique=True)
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE, related_name="backup_isolation_rules",
        help_text="empty = global, usable by every client",
    )
    description = models.CharField(max_length=255, blank=True, default="")
    allow_ips = models.JSONField(default=list, blank=True)       # IPv4 addresses and CIDRs
    allow_hosts = models.JSONField(default=list, blank=True)     # host names, resolved on the Proxmox host at run time
    allow_ports = models.JSONField(default=_default_allow_ports, blank=True)   # [{"proto": "tcp"|"udp", "port": n}]
    note = models.TextField(blank=True, default="")
    enabled = models.BooleanField(default=True)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class ValidationHost(models.Model):
    """A Proxmox host that may run validation VMs. Infrastructure config: superuser only."""

    name = models.CharField(max_length=100)
    agent_id = models.CharField(max_length=255, unique=True, help_text="TRMM agent of the Proxmox host")
    node = models.CharField(max_length=100)
    storage = models.CharField(max_length=100)
    bridge = models.CharField(max_length=32, help_text="isolated bridge, e.g. vmbr9")
    cidr = models.CharField(max_length=64, help_text="network of the bridge, e.g. 10.99.0.0/24")
    gateway = models.CharField(max_length=64)
    vmid_min = models.PositiveIntegerField(default=9900)
    vmid_max = models.PositiveIntegerField(default=9919)
    max_concurrent = models.PositiveIntegerField(default=1)
    disk_quota_gb = models.PositiveIntegerField(default=200)
    min_free_pct = models.PositiveIntegerField(default=25)
    rmm_hosts = models.JSONField(default=_default_rmm_hosts, blank=True)
    dns_allow = models.JSONField(default=_default_dns_allow, blank=True)
    enabled = models.BooleanField(default=True)
    # transport: 'agent' = the TRMM agent on the Proxmox host runs the runner; 'direct' = the backend runs
    # the same runner over SSH (no agent). A direct host has a synthetic agent_id ("direct-<id>").
    MODES = [("agent", "Agent"), ("direct", "Direct (SSH)")]
    mode = models.CharField(max_length=10, choices=MODES, default="agent")
    ssh_host = models.CharField(max_length=255, blank=True, default="")
    ssh_port = models.PositiveIntegerField(default=22)
    ssh_user = models.CharField(max_length=64, blank=True, default="root")
    ssh_key_enc = models.TextField(blank=True, default="", help_text="Fernet-encrypted private key; never returned")
    ssh_fingerprint = models.CharField(
        max_length=255, blank=True, default="", help_text="pinned host key: SHA256:... fingerprint or a public key line",
    )
    last_direct_ok = models.DateTimeField(null=True, blank=True)
    last_direct_error = models.TextField(blank=True, default="")
    # VMs that are kept for a look (not destroyed at the end of a run) live in their own id range so the
    # orphan sweep, which only touches vmid_min..vmid_max, can never destroy one
    restore_vmid_min = models.PositiveIntegerField(default=9920)
    restore_vmid_max = models.PositiveIntegerField(default=9939)
    scratch_dir = models.CharField(max_length=255, default="/var/lib/rmmv-scratch")
    scratch_quota_gb = models.PositiveIntegerField(default=200)
    # what the runner last provisioned on the host: {bridge, subnet, gateway, table, applied_at}
    iso_state = models.JSONField(default=dict, blank=True)
    iso_last_error = models.TextField(blank=True, default="")
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


def _all_evidence_scope():
    return ["checks", "file_counts", "sample_hashes", "df", "boot_log"]


class AiValidationTemplate(models.Model):
    """A reusable AI instruction for judging a restored test VM ("go check the server is online ...").

    ADVISORY ONLY. The verdict of a run comes from validation.evaluate_validation() and nothing else; the AI
    result is stored next to it (ValidationRun.ai_*) and can at most downgrade a run to 'warn' when the
    schedule says ai_required. `probes` are read-only commands the runner executes inside the test VM and
    returns as evidence; they are screened by validation.probe_denied() when saved and again by the runner."""

    name = models.CharField(max_length=100, unique=True)
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE, related_name="backup_ai_templates",
        help_text="empty = global, usable by every client (only a superuser edits those)",
    )
    description = models.CharField(max_length=255, blank=True, default="")
    prompt = models.TextField()
    probes = models.JSONField(default=list, blank=True)   # [{id, label, cmd, timeout}]
    evidence_scope = models.JSONField(default=_all_evidence_scope, blank=True)
    model_hint = models.CharField(max_length=255, blank=True, default="", help_text="blank = the configured default model")
    max_output_bytes = models.PositiveIntegerField(default=60000)
    enabled = models.BooleanField(default=True)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class ValidationTemplate(models.Model):
    """A prepared Proxmox VM template (cloud-init, qemu-guest-agent) the clone is made from."""

    OS = [("linux", "Linux"), ("windows", "Windows")]

    host = models.ForeignKey(ValidationHost, on_delete=models.CASCADE, related_name="templates")
    name = models.CharField(max_length=100)
    os = models.CharField(max_length=10, choices=OS, default="linux")
    template_vmid = models.PositiveIntegerField()
    cores = models.PositiveIntegerField(default=2)
    memory_mb = models.PositiveIntegerField(default=4096)
    features = models.JSONField(default=list, blank=True)  # e.g. ["pg", "mariadb", "guest_agent"]
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class ValidationSchedule(models.Model):
    """Restore one host's latest good snapshot into a temporary VM every `frequency` days."""

    name = models.CharField(max_length=100)
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.CASCADE, related_name="backup_validations",
    )
    backend = models.ForeignKey(StorageBackend, on_delete=models.CASCADE, related_name="validation_schedules")
    source_agent_id = models.CharField(max_length=255)
    source_host = models.CharField(max_length=255, blank=True, default="")
    snapshot = models.CharField(max_length=64, default="latest_ok")   # latest_ok | a 64-hex snapshot id
    template = models.ForeignKey(ValidationTemplate, on_delete=models.CASCADE, related_name="schedules")
    paths = models.JSONField(default=list, blank=True)
    sample_files = models.PositiveIntegerField(default=20)
    sample_max_mb = models.PositiveIntegerField(default=200)
    db_checks = models.JSONField(default=list, blank=True)
    max_restore_gb = models.PositiveIntegerField(default=200)
    frequency = models.PositiveIntegerField(default=30)   # days
    run_time = models.CharField(max_length=5, default="03:00")
    timezone = models.CharField(max_length=64, default="America/New_York")
    last_dispatch_date = models.DateField(null=True, blank=True)
    enabled = models.BooleanField(default=True)
    ISOLATION_MODES = [("none", "None"), ("no-network", "No network"), ("rule", "Rule")]
    isolation_mode = models.CharField(max_length=12, choices=ISOLATION_MODES, default="rule")
    isolation_rule = models.ForeignKey(
        IsolationRule, null=True, blank=True, on_delete=models.PROTECT, related_name="schedules",
    )
    # optional AI judgement of the restored VM. Advisory: see AiValidationTemplate and validation.apply_ai_result
    ai_template = models.ForeignKey(
        AiValidationTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name="schedules",
    )
    ai_required = models.BooleanField(default=False)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class ValidationRun(models.Model):
    """One validation (or one orphan sweep) on a Proxmox host. `verdict` is set by the server only."""

    STATUSES = [
        ("pending", "Pending"),
        ("dispatched", "Dispatched"),
        ("running", "Running"),
        ("ok", "OK"),
        ("warn", "Warning"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
    ]
    VERDICTS = [("pass", "Pass"), ("fail", "Fail")]
    MODES = [
        ("validate", "Validate"), ("sweep", "Sweep"), ("provision", "Provision isolation network"),
        ("restore", "Whole-server restore"),   # driven by a RestoreTarget (backup/serverrestore.py)
    ]

    schedule = models.ForeignKey(
        ValidationSchedule, null=True, blank=True, on_delete=models.SET_NULL, related_name="runs",
    )
    client = models.ForeignKey(
        "clients.Client", null=True, blank=True, on_delete=models.SET_NULL, related_name="backup_validation_runs",
    )
    backend = models.ForeignKey(
        StorageBackend, null=True, blank=True, on_delete=models.SET_NULL, related_name="validation_runs",
    )
    mode = models.CharField(max_length=10, choices=MODES, default="validate")
    source_agent_id = models.CharField(max_length=255, blank=True, default="")
    snapshot_id = models.CharField(max_length=64, blank=True, default="")
    snapshot_time = models.DateTimeField(null=True, blank=True)
    template_name = models.CharField(max_length=100, blank=True, default="")
    pve_agent_id = models.CharField(max_length=255, blank=True, default="")
    vmid = models.PositiveIntegerField(null=True, blank=True)
    vm_name = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    verdict = models.CharField(max_length=4, choices=VERDICTS, blank=True, default="")
    checks = models.JSONField(default=list, blank=True)     # [{id,status,expected,observed,evidence,started,finished}]
    evidence = models.JSONField(default=dict, blank=True)   # {"plan": server-side, "runner": reported}
    isolation_mode = models.CharField(max_length=12, blank=True, default="")
    isolation_rule_name = models.CharField(max_length=100, blank=True, default="")   # snapshot, never a live FK
    iso_evidence = models.JSONField(default=dict, blank=True)    # what the runner applied and resolved
    # AI judgement (advisory, never part of `verdict`). ai_template_name is a snapshot, never a live FK
    AI_STATUSES = [
        ("skipped", "Skipped"), ("pending", "Pending"), ("running", "Running"), ("pass", "Pass"),
        ("warn", "Warn"), ("fail", "Fail"), ("error", "Error"),
    ]
    ai_template_name = models.CharField(max_length=100, blank=True, default="")
    ai_status = models.CharField(max_length=8, choices=AI_STATUSES, blank=True, default="")
    ai_findings = models.TextField(blank=True, default="")
    ai_raw = models.JSONField(default=dict, blank=True)
    ai_started = models.DateTimeField(null=True, blank=True)
    ai_finished = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)
    token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_expires = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    cleaned_at = models.DateTimeField(null=True, blank=True)
    local_pid = models.IntegerField(null=True, blank=True)   # direct runs: pid of the local ssh child
    message = models.TextField(blank=True, default="")
    log = models.TextField(blank=True, default="")
    log_bytes = models.BigIntegerField(default=0)   # absolute stream position of the end of `log` (live log)
    created_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_time"]
        indexes = [models.Index(fields=["schedule", "-created_time"], name="backup_valrun_sched_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["pve_agent_id", "vmid"],
                condition=models.Q(status__in=["pending", "dispatched", "running"], vmid__isnull=False),
                name="backup_valrun_active_vmid_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"validation {self.id} {self.status} {self.verdict}"


# --------------------------------------------------------------------------- whole-server restore
# A restore of a whole server to (a) the original agent, (b) another agent, (c) a kept Proxmox VM or (d) an AWS
# EC2 instance. RestoreJob is the request; RestoreTarget is where it goes. A restored COPY must never register as the
# real agent: backup/serverrestore.py documents and enforces how (offline neutralisation + read-back, no rmm.* / mesh.*
# in the copy's allow-list, no 'none' isolation).


class CloudAccount(models.Model):
    """Credentials for a cloud a restore may create machines in. Superuser only.

    The keys are Fernet-encrypted with the same helper as StorageBackend.secret_enc, are write-only in the API
    (the serializer returns has_keys) and are used ONLY by the backend (boto3). They are never put in a job document,
    an environment variable, EC2 user-data or an agent script."""

    PROVIDERS = [("aws", "Amazon Web Services")]

    name = models.CharField(max_length=100, unique=True)
    provider = models.CharField(max_length=10, choices=PROVIDERS, default="aws")
    access_key_enc = models.TextField(blank=True, default="")
    secret_key_enc = models.TextField(blank=True, default="")
    region = models.CharField(max_length=30, default="us-east-1")
    assume_role_arn = models.CharField(max_length=255, blank=True, default="")
    enabled = models.BooleanField(default=True)
    created_time = models.DateTimeField(auto_now_add=True)
    modified_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.provider})"

    @property
    def access_key(self) -> str:
        return decrypt(self.access_key_enc)

    @access_key.setter
    def access_key(self, value: str) -> None:
        self.access_key_enc = encrypt(value)

    @property
    def secret_key(self) -> str:
        return decrypt(self.secret_key_enc)

    @secret_key.setter
    def secret_key(self, value: str) -> None:
        self.secret_key_enc = encrypt(value)

    @property
    def has_keys(self) -> bool:
        return bool(self.access_key_enc and self.secret_key_enc)


class RestoreTarget(models.Model):
    """Where one whole-server RestoreJob goes, and what became of it."""

    KINDS = [
        ("agent-original", "The original agent, in place"),
        ("agent-other", "Another existing agent"),
        ("proxmox", "A Proxmox VM (kept)"),
        ("aws", "An AWS EC2 instance"),
    ]
    STATUSES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("ok", "OK"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
        ("destroying", "Destroying"),
        ("destroyed", "Destroyed"),
    ]
    ISOLATION_MODES = [("no-network", "No network"), ("rule", "Rule")]   # never 'none' for a restored copy
    ACTIVE = ("pending", "running")

    restore = models.OneToOneField(RestoreJob, on_delete=models.CASCADE, related_name="target")
    kind = models.CharField(max_length=16, choices=KINDS)
    os = models.CharField(max_length=10, blank=True, default="")
    source_run_id = models.PositiveIntegerField(null=True, blank=True)   # the BackupRun whose snapshots are restored
    target_agent_id = models.CharField(max_length=255, blank=True, default="")
    # proxmox
    validation_host = models.ForeignKey(
        ValidationHost, null=True, blank=True, on_delete=models.SET_NULL, related_name="restore_targets",
    )
    vmid = models.PositiveIntegerField(null=True, blank=True)
    cores = models.PositiveIntegerField(default=2)
    memory_mb = models.PositiveIntegerField(default=4096)
    disk_gb = models.PositiveIntegerField(default=0, help_text="0 = sized from the image")
    keep = models.BooleanField(default=True)
    isolation_mode = models.CharField(max_length=12, choices=ISOLATION_MODES, blank=True, default="")
    isolation_rule = models.ForeignKey(
        IsolationRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="restore_targets",
    )
    # aws
    region = models.CharField(max_length=30, blank=True, default="")
    instance_type = models.CharField(max_length=30, blank=True, default="")
    subnet_id = models.CharField(max_length=40, blank=True, default="")
    security_group_id = models.CharField(max_length=40, blank=True, default="")
    cloud_account = models.ForeignKey(
        CloudAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="restore_targets",
    )
    created_ids = models.JSONField(default=dict, blank=True)   # {"instance": "i-..", "ami": "ami-..", ...}: all tagged rmm-restore=<id>
    # the Proxmox runner / the AWS helper report through this run (events, cancel, log)
    validation_run = models.ForeignKey(
        ValidationRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="restore_targets",
    )
    status = models.CharField(max_length=12, choices=STATUSES, default="pending")
    error = models.TextField(blank=True, default="")
    log = models.TextField(blank=True, default="")
    created_time = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    destroyed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_time"]

    def __str__(self) -> str:
        return f"restore target {self.restore_id} {self.kind} {self.status}"
