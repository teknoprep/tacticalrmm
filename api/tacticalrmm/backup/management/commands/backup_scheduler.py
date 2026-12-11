"""Backup scheduler: one long-running process, its own container.

Not a celery beat entry on purpose — dev keeps celery off, and a single loop is easy to reason
about: every TICK seconds it
  1. expands due jobs into pending runs (one per covered host, spread over the job's jitter),
  2. dispatches pending runs whose time has come to agents that are online,
  3. gives up on runs that never started or never reported,
  3b. restore validation: dispatches due ValidationSchedules (Proxmox VMs), expires stale validation runs
      and queues a daily orphan sweep per validation host,
  4. sends failure alerts and the scheduled digest email (backup/notify.py), and the per-job result
     emails (notify.send_run_results).

    python manage.py backup_scheduler            # loop
    python manage.py backup_scheduler --once     # one pass (tests)
    python manage.py backup_scheduler --dry-run  # print what it would do, change nothing
"""

import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from agents.models import Agent
from tacticalrmm.constants import AGENT_STATUS_ONLINE
from backup import ai_validation, imagebrowse, logic, notify, serverrestore, validation
from backup.models import (
    BackupPolicy,
    BackupRun,
    BrowseRequest,
    ImageSession,
    RestoreJob,
    RestoreTarget,
    ValidationHost,
    ValidationRun,
    ValidationSchedule,
)

TICK = 60
NO_REPORT_GRACE = timedelta(minutes=30)
NOT_STARTED = timedelta(minutes=20)  # dispatched but the runner never said "start"


class Command(BaseCommand):
    help = "Dispatch scheduled backups and expire runs that never finish."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        self.dry = opts["dry_run"]
        # this process owns the worker threads of direct (SSH) validation runs; --once/--dry-run never start any
        validation.DIRECT_WORKERS = not (opts["once"] or self.dry)
        imagebrowse.DIRECT_WORKERS = validation.DIRECT_WORKERS   # same owner for direct image sessions
        self.log(
            f"backup scheduler started (tick {TICK}s, dry-run={self.dry}, "
            f"allowlist={'on' if logic.agent_allowlist() else 'off'}, mail-dry-run={notify.dry_run()})"
        )
        while True:
            close_old_connections()
            try:
                self.tick()
            except Exception as e:  # keep the loop alive; the next tick retries
                self.stderr.write(f"tick failed: {e!r}")
            if opts["once"] or self.dry:
                return
            time.sleep(TICK)

    def log(self, msg):
        self.stdout.write(f"{timezone.now():%Y-%m-%d %H:%M:%S} {msg}")
        self.stdout.flush()

    def tick(self):
        now = timezone.now()
        self.expand_due_jobs(now)
        self.dispatch_pending(now)
        self.dispatch_reads(now)
        self.expire(now)
        self.expire_reads(now)
        try:
            logic.reap_runs(dry=self.dry, log=self.log)
        except Exception as e:  # the reaper must never stop the scheduler
            self.stderr.write(f"reaper failed: {e!r}")
        try:
            self.validation_tick(now)
        except Exception as e:  # validation must never stop backups
            self.stderr.write(f"validation failed: {e!r}")
        try:
            self.server_restore_tick(now)
        except Exception as e:  # whole-server restores must never stop backups
            self.stderr.write(f"server restores failed: {e!r}")
        try:
            self.image_tick(now)
        except Exception as e:  # image browsing must never stop backups
            self.stderr.write(f"image sessions failed: {e!r}")
        try:
            notify.tick(now, log=self.log, dry=self.dry)
        except Exception as e:  # mail trouble must never stop backups
            self.stderr.write(f"notify failed: {e!r}")
        try:
            notify.send_run_results(now, log=self.log, dry=self.dry)
        except Exception as e:
            self.stderr.write(f"job result mail failed: {e!r}")

    # 1 ------------------------------------------------------------------
    def expand_due_jobs(self, now):
        agents = None
        for job in BackupPolicy.objects.select_related("backend").filter(enabled=True, backend__isnull=False):
            tz = ZoneInfo(job.timezone or "UTC")
            local = now.astimezone(tz)
            if local.weekday() not in (job.schedule_days or []):
                continue
            hh, mm = (int(x) for x in job.schedule_time.split(":"))
            slot = datetime(local.year, local.month, local.day, hh, mm, tzinfo=tz)
            # due once per local day, and only within 6 h of the slot (a scheduler down all day
            # does not fire a 02:00 job at 23:00)
            if local < slot or local - slot > timedelta(hours=6) or job.last_dispatch_date == local.date():
                continue
            if agents is None:
                agents = list(Agent.objects.select_related("site", "site__client").defer("wmi_detail", "services"))
            covered = [a for a in agents if logic.job_covers(job, a)]
            allowed = [a for a in covered if logic.dispatch_allowed(a.agent_id)]
            if len(allowed) != len(covered):
                self.log(f"job {job.id}: {len(covered) - len(allowed)} host(s) skipped by RMM_BACKUP_AGENT_ALLOWLIST")
            covered = allowed
            # a host whose effective `scheduled` is False (host override) is skipped here; run-now still works
            off = logic.unscheduled_agent_ids(job)
            if off:
                self.log(f"job {job.id}: {len([a for a in covered if a.agent_id in off])} host(s) skipped (not scheduled for this host)")
                covered = [a for a in covered if a.agent_id not in off]
            self.log(f"job {job.id} '{job.name}': due, {len(covered)} host(s)")
            if self.dry:
                for a in covered:
                    self.log(f"  would queue {a.hostname}")
                continue
            with transaction.atomic():
                locked = BackupPolicy.objects.select_for_update().get(pk=job.pk)
                if locked.last_dispatch_date == local.date():
                    continue
                locked.last_dispatch_date = local.date()
                locked.save(update_fields=["last_dispatch_date"])
                for a in covered:
                    # one open run per host+job: if last night's is still pending/running, skip
                    if BackupRun.objects.filter(
                        policy=job, agent_id=a.agent_id, status__in=["pending", "dispatched", "running"]
                    ).exists():
                        continue
                    busy = logic.host_busy_run(a.agent_id)
                    if busy is not None:
                        self.log(f"host {a.hostname} already has run {busy.pk} in progress, skipped")
                        continue
                    after = slot + timedelta(seconds=random.randint(0, max(0, job.jitter_seconds)))
                    logic.new_run(job, a, "schedule", dispatch_after=max(after, now))

    # 2 ------------------------------------------------------------------
    def dispatch_pending(self, now):
        pending = BackupRun.objects.select_related("policy", "backend").filter(
            status="pending", dispatch_after__lte=now
        )
        for run in pending:
            agent = Agent.objects.select_related("site", "site__client").filter(agent_id=run.agent_id).first()
            if agent is None:
                logic.finish(run, "error", "agent no longer exists")
                continue
            if self.dry:
                self.log(f"would dispatch run {run.id} {run.host} (agent {agent.status})")
                continue
            if logic.dispatch(run, agent):
                self.log(f"dispatched run {run.id} {run.host}")
            elif run.status == "pending" and now - (run.dispatch_after or run.created_time) > timedelta(
                hours=logic.PENDING_GIVE_UP_HOURS
            ):
                logic.finish(run, "error", f"agent offline for {logic.PENDING_GIVE_UP_HOURS} h after its slot")

    # 2b -----------------------------------------------------------------
    def dispatch_reads(self, now):
        """Pending browse requests and restores go out the way runs do, as soon as the agent is online."""
        for model, fin in ((BrowseRequest, logic.finish_browse), (RestoreJob, logic.finish_restore)):
            # op 'ils' is answered by an image session on a Proxmox host, never by the source agent
            qs = model.objects.select_related("backend").filter(status="pending")
            if model is BrowseRequest:
                qs = qs.exclude(op="ils")
            else:   # whole-server restores to Proxmox / AWS are run by the validation transport / the AWS worker
                qs = qs.exclude(kind="server", target_kind__in=serverrestore.EXTERNAL_KINDS)
            for obj in qs:
                exec_id = serverrestore.exec_agent_id(obj) if model is RestoreJob else obj.agent_id
                agent = Agent.objects.select_related("site", "site__client").filter(agent_id=exec_id).first()
                if agent is None:
                    fin(obj, "error", "agent no longer exists")
                    continue
                if self.dry:
                    self.log(f"would dispatch {model.__name__} {obj.id} (agent {agent.status})")
                    continue
                if logic.dispatch_read(obj, agent):
                    self.log(f"dispatched {model.__name__} {obj.id} {obj.agent_id}")

    # 3 ------------------------------------------------------------------
    def expire_reads(self, now):
        if self.dry:
            return
        # browse: an unanswered request is dropped after 10 minutes (the UI asks again)
        for br in BrowseRequest.objects.exclude(op="ils").filter(
            status="pending", created_time__lt=now - timedelta(minutes=logic.PENDING_BROWSE_MINUTES)
        ):
            logic.finish_browse(br, "expired", "agent did not come online in time")
        for br in BrowseRequest.objects.exclude(op="ils").filter(status="dispatched", dispatched_at__lt=now - timedelta(minutes=15)):
            logic.finish_browse(br, "error", "the agent did not answer (runner never reported)")
        # restore: a pending restore waits up to 24 h for its agent, then errors
        ext = Q(kind="server", target_kind__in=serverrestore.EXTERNAL_KINDS)   # their own expiry: expire_server_restores
        for job in RestoreJob.objects.exclude(ext).filter(
            status="pending", created_time__lt=now - timedelta(hours=logic.PENDING_RESTORE_GIVE_UP_HOURS)
        ):
            logic.finish_restore(
                job, "error", f"agent offline for {logic.PENDING_RESTORE_GIVE_UP_HOURS} h; restore not started"
            )
        for job in RestoreJob.objects.exclude(ext).filter(status__in=["dispatched", "running"], cancel_requested=True):
            agent = Agent.objects.filter(agent_id=serverrestore.exec_agent_id(job)).first()
            if agent is None or agent.status != AGENT_STATUS_ONLINE:
                logic.finish_restore(job, "cancelled", "cancelled by an operator; the agent is offline")
        for job in RestoreJob.objects.exclude(ext).filter(status="dispatched", dispatched_at__lt=now - NOT_STARTED):
            logic.finish_restore(job, "error", "runner never started (agent did not run the script, or cannot reach the API)")
        limit = timedelta(minutes=logic.RESTORE_TIMEOUT_MINUTES + logic.LOCK_WAIT_MINUTES) + NO_REPORT_GRACE
        for job in RestoreJob.objects.exclude(ext).filter(status="running"):
            if job.started_at and now - job.started_at > limit:
                logic.finish_restore(job, "error", "no result reported before the restore timeout")

    def expire(self, now):
        if self.dry:
            return
        # Stop pressed but the agent never picked it up (offline): end it as cancelled, not error
        for run in BackupRun.objects.filter(status__in=["dispatched", "running"], cancel_requested=True):
            agent = Agent.objects.filter(agent_id=run.agent_id).first()
            if agent is None or agent.status != AGENT_STATUS_ONLINE:
                logic.finish(run, "cancelled", "cancelled by an operator; the agent is offline")
        for run in BackupRun.objects.select_related("policy").filter(status="dispatched", dispatched_at__lt=now - NOT_STARTED):
            logic.finish(run, "error", "runner never started (agent did not run the script, or cannot reach the API)")
        for run in BackupRun.objects.select_related("policy").filter(status="running"):
            base = logic.run_timeout_minutes(run.policy)
            if base is None:
                # no limit: only reaped when its agent has gone offline
                agent = Agent.objects.filter(agent_id=run.agent_id).first()
                if run.started_at and now - run.started_at > NO_REPORT_GRACE and (agent is None or agent.status != AGENT_STATUS_ONLINE):
                    logic.finish(run, "error", "no timeout is set for this job, but the agent went offline and reported no result")
                continue
            minutes = base + logic.LOCK_WAIT_MINUTES
            limit = timedelta(minutes=minutes) + NO_REPORT_GRACE
            if run.started_at and now - run.started_at > limit:
                logic.finish(run, "error", "no result reported before the job timeout")

    # 3a' ----------------------------------------------------------------
    def server_restore_tick(self, now):
        """Whole-server restores. The 6 h cap applies to every kind. AWS restores and destroys run as worker threads of
        THIS process (never celery); a worker that died with the scheduler is replaced by a cleanup of its tagged resources."""
        if self.dry:
            return
        cap = timedelta(hours=serverrestore.HARD_CAP_HOURS)
        for t in RestoreTarget.objects.select_related("restore", "validation_run").filter(status__in=RestoreTarget.ACTIVE, created_time__lt=now - cap):
            job = t.restore
            if t.kind in ("agent-original", "agent-other"):
                logic.finish_restore(job, "error", f"hard cap of {serverrestore.HARD_CAP_HOURS} h reached")
            elif t.kind == "proxmox" and t.validation_run is not None and t.validation_run.status not in validation.FINISHED:
                run = t.validation_run
                if run.status == "pending":
                    validation.finish(run, "error", f"hard cap of {serverrestore.HARD_CAP_HOURS} h reached before it started")
                elif not run.cancel_requested:
                    run.cancel_requested = True
                    run.message = f"hard cap of {serverrestore.HARD_CAP_HOURS} h reached; stopping and cleaning up"
                    run.save(update_fields=["cancel_requested", "message"])
            elif t.kind == "aws" and t.id not in serverrestore.LIVE_AWS:
                serverrestore.set_target(t, "error", f"hard cap of {serverrestore.HARD_CAP_HOURS} h reached")
        if not validation.DIRECT_WORKERS:
            return
        for t in RestoreTarget.objects.select_related("restore", "cloud_account").filter(kind="aws"):
            if t.id in serverrestore.LIVE_AWS:
                continue
            if t.status == "pending":
                if serverrestore.start_aws_worker(t.id, "restore"):
                    self.log(f"AWS restore {t.restore_id}: worker started")
            elif t.status == "destroying":
                if serverrestore.start_aws_worker(t.id, "destroy"):
                    self.log(f"AWS restore {t.restore_id}: destroy worker started")
            elif t.status == "running":
                # its worker thread is gone (the scheduler restarted): remove what it had created, tagged rmm-restore=<id>
                serverrestore.set_target(t, "error", "the scheduler restarted during this restore; its AWS resources are being destroyed")
                t.status = "destroying"
                t.save(update_fields=["status"])

    # 3a -----------------------------------------------------------------
    def image_tick(self, now):
        """Image browse sessions: start pending ones, end idle / over-cap / never-started ones. The runner on the
        Proxmox host cleans up (unmount, detach, delete the temp image) when it learns the session is closed."""
        if self.dry:
            return
        for s in ImageSession.objects.select_related("backend", "exec_host").filter(status="pending"):
            if imagebrowse.dispatch_session(s):
                self.log(f"dispatched image session {s.id}")
        for s in ImageSession.objects.filter(status__in=ImageSession.ACTIVE):
            why = imagebrowse.is_expired(s, now)
            if why:
                imagebrowse.finish_session(s, "expired", why)
            elif s.status in ("pending", "dispatched") and now - s.created_time > timedelta(minutes=imagebrowse.NOT_STARTED_MINUTES):
                imagebrowse.finish_session(s, "error", "the runner never started (host offline, or it cannot reach the API)")
        # a request that waited on a session that is gone
        for br in BrowseRequest.objects.filter(op="ils", status__in=["pending", "dispatched"]).select_related("image_session"):
            if br.image_session is None or br.image_session.status not in ImageSession.ACTIVE:
                logic.finish_browse(br, "error", "the image session ended")
        if imagebrowse.DIRECT_WORKERS:
            for s in ImageSession.objects.filter(status__in=ImageSession.ACTIVE, exec_host__mode="direct").exclude(status="pending"):
                if s.id not in imagebrowse.LIVE_SESSIONS:
                    imagebrowse.finish_session(s, "error", "the backend restarted while this SSH session was active; "
                                                         "the script on the Proxmox host ends itself and cleans up")

    # 3b -----------------------------------------------------------------
    def validation_tick(self, now):
        self.expand_validations(now)
        self.queue_sweeps(now)
        self.dispatch_validations(now)
        self.expire_validations(now)
        self.run_ai_validations(now)

    def expand_validations(self, now):
        """A schedule is due once every `frequency` days, within 6 h after its run_time."""
        for sch in ValidationSchedule.objects.select_related("template", "template__host", "backend").filter(
            enabled=True, template__enabled=True, template__host__enabled=True, backend__enabled=True
        ):
            local = now.astimezone(ZoneInfo(sch.timezone or "UTC"))
            if sch.last_dispatch_date and (local.date() - sch.last_dispatch_date).days < max(1, sch.frequency):
                continue
            hh, mm = (int(x) for x in sch.run_time.split(":"))
            slot = datetime(local.year, local.month, local.day, hh, mm, tzinfo=local.tzinfo)
            if local < slot or local - slot > timedelta(hours=6):
                continue
            if sch.template.host.mode != "direct" and not logic.dispatch_allowed(sch.template.host.agent_id):
                continue
            self.log(f"validation schedule {sch.id} '{sch.name}': due")
            if self.dry:
                continue
            with transaction.atomic():
                locked = ValidationSchedule.objects.select_for_update().get(pk=sch.pk)
                if locked.last_dispatch_date and (local.date() - locked.last_dispatch_date).days < max(1, locked.frequency):
                    continue
                locked.last_dispatch_date = local.date()
                locked.save(update_fields=["last_dispatch_date"])
                if ValidationRun.objects.filter(schedule=locked, status__in=validation.ACTIVE).exists():
                    continue
                validation.new_run(locked)

    def queue_sweeps(self, now):
        """One orphan sweep per validation host per day (VMs named rmmv-* that outlived their run)."""
        since = now - timedelta(hours=validation.SWEEP_EVERY_HOURS)
        for host in ValidationHost.objects.filter(enabled=True):
            if host.mode != "direct" and not logic.dispatch_allowed(host.agent_id):
                continue
            if ValidationRun.objects.filter(mode="sweep", pve_agent_id=host.agent_id, created_time__gt=since).exists():
                continue
            self.log(f"validation host {host.name}: daily sweep queued")
            if not self.dry:
                validation.new_sweep(host)

    def dispatch_validations(self, now):
        """Oldest first, so the per-host limit (max_concurrent, disk quota) is first come first served."""
        for run in ValidationRun.objects.select_related("backend", "schedule").filter(status="pending").order_by("created_time"):
            if self.dry:
                self.log(f"would dispatch validation run {run.id} ({run.mode})")
                continue
            if validation.dispatch_validation(run):
                self.log(f"dispatched validation run {run.id} ({run.mode})")

    def run_ai_validations(self, now):
        """Advisory AI judgement of finished validation runs. Starts worker threads and returns at once, so a slow
        model never delays the tick; it cannot change a verdict (validation.apply_ai_result)."""
        if self.dry:
            return
        try:
            n = ai_validation.kick(now, wait=not validation.DIRECT_WORKERS)   # --once: let the process outlive the threads
            if n:
                self.log(f"AI validation: started {n} evaluation(s)")
        except Exception as e:  # noqa: BLE001 - never break the tick for an advisory feature
            self.stderr.write(f"AI validation kick failed: {e!r}")

    def expire_validations(self, now):
        if self.dry:
            return
        for run in ValidationRun.objects.filter(
            status="pending", created_time__lt=now - timedelta(hours=validation.PENDING_EXPIRE_HOURS)
        ):
            validation.finish(run, "error", f"not started within {validation.PENDING_EXPIRE_HOURS} h (host offline or busy)")
        direct_ids = set(ValidationHost.objects.filter(mode="direct").values_list("agent_id", flat=True))
        # direct (SSH) runs: a worker thread of this process drives them (cancel + 120 min cap live there).
        # One with no live worker (scheduler restarted mid-run) is closed here; the script on the Proxmox
        # host may still be running, its own trap/cap ends it and the daily sweep removes any orphan VM.
        if validation.DIRECT_WORKERS:
            for run in ValidationRun.objects.filter(status__in=validation.RUNNING, pve_agent_id__in=direct_ids):
                if run.id not in validation.LIVE_RUNS:
                    validation.kill_local(run)
                    validation.finish(
                        run, "cancelled" if run.cancel_requested else "error",
                        "the backend restarted while this SSH run was active; the script on the Proxmox host ends "
                        "itself and the next sweep removes any leftover VM",
                    )
        for run in ValidationRun.objects.filter(status__in=validation.RUNNING, cancel_requested=True).exclude(
            pve_agent_id__in=direct_ids
        ).exclude(pve_agent_id__startswith="aws:"):
            agent = Agent.objects.filter(agent_id=run.pve_agent_id).first()
            if agent is None or agent.status != AGENT_STATUS_ONLINE:
                validation.finish(run, "cancelled", "cancelled by an operator; the Proxmox host is offline")
        for run in ValidationRun.objects.filter(
            status="dispatched", dispatched_at__lt=now - timedelta(minutes=validation.NOT_STARTED_MINUTES)
        ).exclude(pve_agent_id__in=direct_ids).exclude(pve_agent_id__startswith="aws:"):
            validation.finish(run, "error", "runner never started (agent did not run the script, or cannot reach the API)")
        for run in ValidationRun.objects.filter(status="running").exclude(pve_agent_id__in=direct_ids).exclude(pve_agent_id__startswith="aws:"):
            cap = validation.run_cap_minutes(run)
            if run.started_at and now - run.started_at > timedelta(minutes=cap):
                validation.finish(
                    run, "error",
                    f"no result within {cap} min; the VM, if any, is removed by the next sweep",
                )
