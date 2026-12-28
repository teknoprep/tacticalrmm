"""PI addon time and cost in the work ledger (owner, 2026-11-16).

"Time spent working through the PI addon needs to be in the work ledger so I can see what my
guys are working on - and the cost of that work too."

The bridge (pibridge/src/relay-work.js) posts one TicketWorkEntry per burst of relay use. These
tests pin what the API and the productivity report do with it:
  * the bridge's row is stored as a technician working (tech_via_ai, human_minutes), surface
    "relay", and a retry of the same burst is not double-counted;
  * the productivity report counts it as time with the AI, says what it was about, and shows
    what it cost - the spend ledger's "relay" total, joined to the same person.
"""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone


def _entry(user, minutes, cost, note, started, ticket=""):
    return {
        "ticket_ref": ticket, "agent_id": "", "surface": "relay", "actor_kind": "tech_via_ai",
        "actor_username": user.username, "started_at": started.isoformat(),
        "ended_at": (started + timedelta(minutes=minutes)).isoformat(),
        "human_minutes": minutes, "ai_minutes": 1.5, "confidence": "measured",
        "method": "relay-burst-split15/lead2/tail2", "source": "live:relay", "note": note,
        "evidence": {"source": "pi_relay", "cost_usd": cost, "human_turns": 2},
    }


class TestRelayWork(TestCase):
    def setUp(self):
        from accounts.models import User
        from core.models import CoreSettings

        # The AI API answers only when the AI module is on (PiPerms).
        core = CoreSettings.objects.first() or CoreSettings.objects.create()
        core.ai_module_enabled = True
        core.save()
        self.sean = User.objects.create_user(username="sean", password="x",
                                             first_name="Sean", last_name="Miller")
        self.now = timezone.now()

    def _post(self, body):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from core.views import AIWorkEntryView

        admin = self.sean
        admin.is_superuser = True
        admin.save()
        req = APIRequestFactory().post("/core/ai/work-entry/", body, format="json")
        force_authenticate(req, user=admin)
        return AIWorkEntryView.as_view()(req)

    def test_the_bridge_row_is_stored_as_a_technician_working(self):
        from core.models import TicketWorkEntry

        r = self._post(_entry(self.sean, 14.0, 0.37, "fix the PBS backup job",
                              self.now - timedelta(hours=1), "TICKET/64133"))
        self.assertEqual(r.status_code, 200, r.data)
        e = TicketWorkEntry.objects.get(id=r.data["id"])
        self.assertEqual(e.surface, "relay")
        self.assertEqual(e.actor_kind, "tech_via_ai")
        self.assertEqual(e.actor_user, self.sean)
        self.assertEqual(e.actor_display, "Sean Miller")
        self.assertEqual(e.human_minutes, 14.0)
        self.assertEqual(e.evidence["cost_usd"], 0.37)
        self.assertIn("relay", dict(TicketWorkEntry.SURFACE))
        # A retry of the same burst does not count the time twice.
        again = self._post(_entry(self.sean, 14.0, 0.37, "fix the PBS backup job",
                                  self.now - timedelta(hours=1), "TICKET/64133"))
        self.assertTrue(again.data.get("deduped"))
        self.assertEqual(TicketWorkEntry.objects.filter(surface="relay").count(), 1)

    def test_the_report_shows_the_time_what_it_was_about_and_what_it_cost(self):
        from core import tech_productivity as tp
        from core.models import AISpendEntry

        self._post(_entry(self.sean, 30.0, 0.5, "migrate the Exchange mailbox",
                          self.now - timedelta(hours=3)))
        self._post(_entry(self.sean, 10.0, 0.25, "why is the NAS slow",
                          self.now - timedelta(hours=1), "TICKET/64200"))
        # The spend ledger is the authoritative money: here it has one call more than the bursts
        # (relay use from before the work ledger knew the addon).
        for i, usd in enumerate(("0.50", "0.25", "0.75")):
            AISpendEntry.objects.create(
                session_id="relay-K-x", turn_index=i, surface="relay", provider="deepseek",
                model_id="deepseek-flash", actor_user=self.sean, actor_username="sean",
                cost_total=Decimal(usd), at=self.now - timedelta(hours=2))

        led = tp.ledger_by_actor(24)
        r = led["Sean Miller"]["relay"]
        self.assertEqual(r["minutes"], 40.0)
        self.assertEqual(r["sessions"], 2)
        self.assertAlmostEqual(r["cost_usd"], 0.75)
        self.assertEqual({w["what"] for w in r["work"]},
                         {"migrate the Exchange mailbox", "why is the NAS slow"})
        self.assertIn("TICKET/64200", {w["ticket"] for w in r["work"]})
        self.assertEqual(led["Sean Miller"]["by_surface"]["relay"], 40.0)

        spend = tp.relay_spend_by_actor(24)
        self.assertAlmostEqual(spend["Sean Miller"]["cost_usd"], 1.5)
        self.assertEqual(spend["Sean Miller"]["calls"], 3)

        self.assertIn("relay", tp.AI_SURFACES, "PI addon time is time with the AI")

    def test_spend_outside_the_window_is_not_counted(self):
        from core import tech_productivity as tp
        from core.models import AISpendEntry

        AISpendEntry.objects.create(
            session_id="relay-K-old", surface="relay", provider="deepseek",
            model_id="deepseek-flash", actor_user=self.sean, actor_username="sean",
            cost_total=Decimal("9.99"), at=self.now - timedelta(days=10))
        AISpendEntry.objects.create(
            session_id="dc-1", surface="device_chat", provider="deepseek",
            model_id="deepseek-flash", actor_user=self.sean, actor_username="sean",
            cost_total=Decimal("4.00"), at=self.now - timedelta(hours=1))
        self.assertEqual(tp.relay_spend_by_actor(24), {})


class TestRelayWorkInTheReport(TestCase):
    """The whole report - figures and HTML - with PI addon work in it."""

    def test_build_and_render(self):
        from accounts.models import User
        from core import tech_productivity as tp
        from core.models import AISpendEntry, TicketWorkEntry

        sean = User.objects.create_user(username="sean", password="x", first_name="Sean",
                                        last_name="Miller")
        now = timezone.now()
        TicketWorkEntry.objects.create(
            ticket_ref="", agent_id="", surface="relay", actor_kind="tech_via_ai",
            actor_username="sean", actor_user=sean, actor_display="Sean Miller",
            started_at=now - timedelta(hours=2), ended_at=now - timedelta(hours=1, minutes=35),
            human_minutes=25, ai_minutes=3, confidence="measured",
            method="relay-burst-split15/lead2/tail2", source="live:relay",
            note="write the <b>VLAN</b> plan", evidence={"cost_usd": 0.42})
        AISpendEntry.objects.create(session_id="relay-K-1", surface="relay", provider="deepseek",
                                    model_id="deepseek-flash", actor_user=sean,
                                    actor_username="sean", cost_total=Decimal("0.42"),
                                    at=now - timedelta(hours=2))
        actors = {"Sean Miller": {"name": "Sean Miller", "kind": "tech", "minutes": 60.0,
                                  "sessions": 1, "tickets": set(), "messages": 3}}
        built = tp.build({"totals": {}}, [], actors, {}, 24, {"ok": False})
        row = next(r for r in built["rows"] if r["name"] == "Sean Miller")
        self.assertEqual(row["pi_addon"]["minutes"], 25.0)
        self.assertEqual(row["pi_addon"]["cost_usd"], 0.42)
        self.assertEqual(row["pi_addon"]["work"][0]["what"], "write the <b>VLAN</b> plan")
        self.assertEqual(built["desk"]["pi_addon_cost_usd"], 0.42)
        html = tp._tech_block(row)
        self.assertIn("PI addon", html)
        self.assertIn("write the &lt;b&gt;VLAN&lt;/b&gt; plan", html, "the tech's words are escaped")
        self.assertIn("$0.42", html)
        self.assertIn("in the PI addon", tp._cards(built["desk"], built))


class TestRelayBackfill(TestCase):
    def test_spend_rows_become_sessions_once_and_never_overlap_live_work(self):
        from io import StringIO

        from django.core.management import call_command

        from accounts.models import User
        from core.models import AISpendEntry, TicketWorkEntry

        sean = User.objects.create_user(username="sean", password="x", first_name="Sean",
                                        last_name="Miller")
        now = timezone.now()
        t0 = now - timedelta(days=2)

        def call(i, at, usd):
            AISpendEntry.objects.create(session_id=f"relay-K-{i}", surface="relay",
                                        provider="deepseek", model_id="deepseek-flash",
                                        actor_user=sean, actor_username="sean",
                                        cost_total=Decimal(usd), at=at)
        # Session 1: three calls over 10 minutes. 40 minutes later, session 2: one call.
        call(1, t0, "0.10"); call(2, t0 + timedelta(minutes=4), "0.10")
        call(3, t0 + timedelta(minutes=10), "0.05"); call(4, t0 + timedelta(minutes=50), "0.20")
        # After live recording started: must be left to the live recorder.
        TicketWorkEntry.objects.create(
            ticket_ref="", agent_id="", surface="relay", actor_kind="tech_via_ai",
            actor_username="sean", actor_user=sean, actor_display="Sean Miller",
            started_at=now - timedelta(hours=1), ended_at=now - timedelta(minutes=50),
            human_minutes=10, ai_minutes=1, confidence="measured", method="m",
            source="live:relay", note="live", evidence={})
        call(5, now - timedelta(minutes=55), "9.00")

        call_command("backfill_relay_work", stdout=StringIO())  # dry run
        self.assertEqual(TicketWorkEntry.objects.filter(source="backfill:relay-spend").count(), 0)
        call_command("backfill_relay_work", "--commit", stdout=StringIO())
        call_command("backfill_relay_work", "--commit", stdout=StringIO())  # idempotent
        rows = list(TicketWorkEntry.objects.filter(source="backfill:relay-spend")
                    .order_by("started_at"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].human_minutes, 14.0)   # 10 span + 2 lead + 2 tail
        self.assertAlmostEqual(rows[0].evidence["cost_usd"], 0.25)
        self.assertAlmostEqual(rows[1].evidence["cost_usd"], 0.20)
        self.assertEqual({r.confidence for r in rows}, {"sessionized"})
        self.assertEqual({r.actor_kind for r in rows}, {"tech_via_ai"})
