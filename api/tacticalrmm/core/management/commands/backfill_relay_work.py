"""Backfill PI addon (pi relay) time into the work ledger from the spend ledger.

The bridge records relay work live from 2026-11-16 (pibridge/src/relay-work.js, source
"live:relay"). Relay use before that left one AISpendEntry per model call - who, when, and what
it cost - but no prompts, so this rebuilds the time the way the RMM-audit backfill does:

  * per technician, every relay call is a moment of work; a gap longer than the idle cap ends a
    work session (the same split, lead-in and tail as every other surface);
  * each session becomes one TicketWorkEntry, surface "relay", tech_via_ai, confidence
    "sessionized" (not "measured": the spend ledger cannot tell a typed prompt from a tool
    continuation, so a long unattended tool loop counts as attended time);
  * its cost is the sum of those calls, in evidence["cost_usd"], exactly as reported.

Never overlaps the live recorder: only calls BEFORE the first live:relay entry are used (or
before --until). Idempotent: a session already in the ledger (same person, surface, start) is
skipped. Dry run unless --commit. Nothing is ever edited or deleted.
"""

from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Backfill PI addon (pi relay) work sessions into the work ledger from AISpendEntry"

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--until", default="", help="ISO time; default: first live:relay entry")
        parser.add_argument("--commit", action="store_true")

    def handle(self, *args, **o):
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime

        from accounts.models import User
        from core.models import AISpendEntry, CoreSettings, TicketWorkEntry
        from core.work_ledger import (actor_index, burst_minutes, canonical_actor,
                                      caps_from_settings, split_bursts)

        caps = caps_from_settings(CoreSettings.objects.first())
        by_name, aliases = actor_index()
        since = timezone.now() - timedelta(days=max(1, o["days"]))
        if o["until"]:
            until = parse_datetime(o["until"])
            if until is None:
                self.stderr.write(f"--until: not an ISO time: {o['until']}")
                return
            if timezone.is_naive(until):
                until = timezone.make_aware(until)
        else:
            first_live = (TicketWorkEntry.objects.filter(surface="relay", source="live:relay")
                          .order_by("started_at").values_list("started_at", flat=True).first())
            until = first_live or timezone.now()
        self.stdout.write(f"relay calls from {since:%Y-%m-%d %H:%M} to {until:%Y-%m-%d %H:%M}"
                          f" (idle cap {caps['idle_cap']}m, lead {caps['lead_in']}, tail {caps['tail']})")

        per_user = {}
        for e in (AISpendEntry.objects.filter(surface="relay", at__gte=since, at__lt=until)
                  .only("actor_user", "actor_username", "at", "cost_total", "role", "model_id")
                  .order_by("at")):
            who = (e.actor_user.username if e.actor_user_id else e.actor_username) or ""
            if who:
                per_user.setdefault(who, []).append(e)

        made = skipped = 0
        total_min, total_cost = 0.0, Decimal(0)
        for raw, calls in sorted(per_user.items()):
            uname, disp = canonical_actor(raw, by_name, aliases)
            uname, disp = uname or raw, disp or raw
            user = User.objects.filter(username=uname).first()
            for burst in split_bursts([c.at for c in calls], caps["idle_cap"]):
                start, end = burst[0], burst[-1]
                inb = [c for c in calls if start <= c.at <= end]
                mins, det = burst_minutes(burst, caps)
                cost = sum((c.cost_total or Decimal(0)) for c in inb)
                if TicketWorkEntry.objects.filter(actor_username=uname, surface="relay",
                                                  started_at=start).exists():
                    skipped += 1
                    continue
                roles, models = {}, {}
                for c in inb:
                    roles[c.role or "chat"] = roles.get(c.role or "chat", 0) + 1
                    models[c.model_id] = models.get(c.model_id, 0) + 1
                made += 1
                total_min += mins
                total_cost += cost
                self.stdout.write(f"  {disp:<20} {start:%Y-%m-%d %H:%M} {mins:6.1f}m "
                                  f"${float(cost):8.4f}  {len(inb)} calls")
                if o["commit"]:
                    TicketWorkEntry.objects.create(
                        ticket_ref="", agent_id="", surface="relay", actor_kind="tech_via_ai",
                        actor_username=uname, actor_user=user, actor_display=disp,
                        started_at=start, ended_at=end, human_minutes=mins, ai_minutes=0,
                        confidence="sessionized",
                        method=(f"relayspend-split{caps['idle_cap']}"
                                f"/lead{caps['lead_in']}/tail{caps['tail']}"),
                        source="backfill:relay-spend",
                        note=f"PI addon - {len(inb)} model calls (before prompts were recorded)",
                        evidence={"source": "pi_relay", "model_calls": len(inb),
                                  "cost_usd": round(float(cost), 6), "roles": roles,
                                  "models": models, **det},
                    )
        verb = "added" if o["commit"] else "would add"
        self.stdout.write(f"{verb} {made} session(s), {total_min:.0f} min, ${float(total_cost):.2f};"
                          f" {skipped} already in the ledger")
