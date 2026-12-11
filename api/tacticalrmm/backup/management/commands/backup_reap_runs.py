"""Mark backup runs that are still dispatched/running but whose agent is gone as `error`.

    python manage.py backup_reap_runs [--grace-minutes 20] [--dry-run]

Also called every tick by backup_scheduler. Idempotent; one log line per reaped run.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from backup import logic


class Command(BaseCommand):
    help = "Close runs stuck in running/dispatched (agent offline or no heartbeat past the grace period)."

    def add_arguments(self, parser):
        parser.add_argument("--grace-minutes", type=int, default=logic.REAP_GRACE_MINUTES)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        def log(msg):
            self.stdout.write(f"{timezone.now():%Y-%m-%d %H:%M:%S} {msg}")

        n = logic.reap_runs(grace_minutes=opts["grace_minutes"], dry=opts["dry_run"], log=log)
        log(f"{n} run(s) {'would be ' if opts['dry_run'] else ''}reaped")
