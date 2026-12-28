"""Role-level AI scope: agent GROUPS as well as individual MODELS, each with an explicit NONE
(owner, 2026-11-21).

What these tests pin down - the decisions, not the plumbing:

  * an EMPTY group allowlist keeps meaning "every enabled group", exactly as the app behaved
    before the field existed, so an upgrade restricts nobody by itself;
  * a role that names groups can open a chat on those only - the picker, the applied group and
    a relay key all obey it;
  * NONE is a real third state, distinguishable from "empty": no group / no model, even though
    the table next to it is empty;
  * NONE on both makes the role unable to open an AI window at all, and says so in words;
  * superusers are untouched, so a role set wrong can always be fixed.

In its own module for the same reason tests_relay_scope.py is: core/tests.py imports
channels.testing at module level, which the API virtualenv cannot load.
"""

from django.test import TestCase


def _group(slug, *, provider="deepseek", model_id="deepseek-flash", enabled=True):
    from core.models import AIAgentGroup, AIAgentGroupMember

    g = AIAgentGroup.objects.create(name=slug.upper(), slug=slug, enabled=enabled)
    AIAgentGroupMember.objects.create(
        group=g, role="orchestrator", provider=provider, model_id=model_id,
        display_name=f"{slug} orchestrator", enabled=True, thinking_level="medium",
    )
    return g


def _model(provider, model_id, *, display="Model", is_default=False, enabled=True):
    from core.models import AIModel

    return AIModel.objects.create(
        provider=provider, model_id=model_id, display_name=display,
        enabled=enabled, is_default=is_default,
    )


class ScopeHelpers(TestCase):
    """The rule itself, without an HTTP request or a session blob."""

    def setUp(self):
        from accounts.models import Role

        self.it = _group("it")
        self.coding = _group("coding")
        self.disabled = _group("old", enabled=False)
        self.role = Role.objects.create(name="Technician", can_use_ai=True)
        self.empty_role = Role.objects.create(name="Empty", can_use_ai=True)

    def test_empty_allowlist_means_every_enabled_group(self):
        """An upgrade must not lock anybody out: the pre-existing behaviour is 'all groups'."""
        from core.ai_access import allowed_group_ids

        self.assertIsNone(allowed_group_ids(self.role))
        self.assertIsNone(allowed_group_ids(self.empty_role))

    def test_naming_groups_narrows_to_exactly_those(self):
        from core.ai_access import allowed_group_ids

        self.role.ai_allowed_groups.set([self.coding])
        self.assertEqual(allowed_group_ids(_user(self.role)), {self.coding.id})

    def test_none_is_a_third_state_not_an_empty_selection(self):
        from core.ai_access import allowed_group_ids, groups_denied

        self.role.ai_no_groups = True
        self.role.save()
        u = _user(self.role)
        self.assertTrue(groups_denied(u))
        self.assertEqual(allowed_group_ids(u), set())
        # the table beside it is still empty - the flag is what makes the difference
        self.assertFalse(self.role.ai_allowed_groups.exists())

    def test_filter_groups_keeps_order_and_drops_the_rest(self):
        from core.ai_access import filter_groups

        self.role.ai_allowed_groups.set([self.coding])
        u = _user(self.role)
        self.assertEqual(filter_groups(u, [self.it, self.coding, self.disabled]), [self.coding])

    def test_superusers_are_never_restricted(self):
        from accounts.models import Role, User
        from core.ai_access import allowed_group_ids, denied_message, models_denied

        role = Role.objects.create(
            name="Mislabelled", is_superuser=True, ai_no_groups=True, ai_no_models=True
        )
        su = User.objects.create_superuser(
            username="su1", email="s@example.com", password="x", role=role
        )
        self.assertIsNone(allowed_group_ids(su))
        self.assertFalse(models_denied(su))
        self.assertEqual(denied_message(su), "")

    def test_models_empty_means_the_starred_default_only(self):
        from core.models import AIProvider
        from core.ai_access import allowed_models

        prov = AIProvider.objects.create(name="deepseek", api_key="sk-x", enabled=True)
        default = _model(prov, "deepseek-flash", is_default=True)
        _model(prov, "other")
        got = allowed_models(_user(self.role))
        self.assertEqual([m.model_id for m in got], [default.model_id])

    def test_models_named_are_exactly_those(self):
        from core.models import AIProvider
        from core.ai_access import allowed_models

        prov = AIProvider.objects.create(name="deepseek", api_key="sk-x", enabled=True)
        default = _model(prov, "deepseek-flash", is_default=True)
        named = _model(prov, "deepseek-pro")
        self.role.ai_allowed_models.set([named])
        got = allowed_models(_user(self.role))
        self.assertEqual([m.pk for m in got], [named.pk])
        self.assertNotIn(default.pk, [m.pk for m in got])

    def test_models_none_is_zero_models(self):
        from core.models import AIProvider
        from core.ai_access import allowed_models, models_denied

        prov = AIProvider.objects.create(name="deepseek", api_key="sk-x", enabled=True)
        _model(prov, "deepseek-flash", is_default=True)
        self.role.ai_no_models = True
        self.role.save()
        self.assertTrue(models_denied(_user(self.role)))
        self.assertEqual(allowed_models(_user(self.role)), [])

    def test_only_both_nones_deny_a_window_outright(self):
        from core.ai_access import denied_message

        u = _user(self.role)
        self.assertEqual(denied_message(u), "")
        self.role.ai_no_groups = True
        self.role.save()
        self.assertEqual(denied_message(u), "", "groups-only NONE still leaves model chats")
        self.role.ai_no_models = True
        self.role.save()
        msg = denied_message(u)
        self.assertIn("NONE", msg)
        self.assertIn("no individual models", msg)


class PickerScope(TestCase):
    """What the window is actually offered. This is the part a technician sees."""

    def setUp(self):
        from accounts.models import Role, User

        self.it = _group("it")
        self.coding = _group("coding")
        self.it.is_default = True
        self.it.save()
        self.role = Role.objects.create(name="Technician", can_use_ai=True)
        self.user = User.objects.create(username="tech", email="t@example.com", role=self.role)

    def _request(self, **body):
        from rest_framework.test import APIRequestFactory

        req = APIRequestFactory().post("/", body, format="json")
        req.user = self.user
        return req

    def test_unrestricted_role_is_offered_every_enabled_group(self):
        from core.agent_groups import pick_group

        group, public = pick_group(self._request())
        self.assertEqual(group.pk, self.it.pk)
        self.assertEqual(sorted(g["slug"] for g in public), ["coding", "it"])

    def test_restricted_role_is_offered_only_its_groups(self):
        from core.agent_groups import pick_group

        self.role.ai_allowed_groups.set([self.coding])
        group, public = pick_group(self._request())
        self.assertEqual([g["slug"] for g in public], ["coding"])
        # The starred DEFAULT is not allowed, so it is NOT applied - and no other group is
        # invented in its place: the window opens on a plain model until the technician picks
        # Coding. A silent "first allowed group" would be a different chat than they asked for.
        self.assertIsNone(group)

    def test_asking_for_a_forbidden_group_does_not_apply_it(self):
        from core.agent_groups import apply_group, pick_group

        self.role.ai_allowed_groups.set([self.coding])
        req = self._request(group_id=self.it.id)
        group, public = pick_group(req)
        self.assertIsNone(group)
        blob = {}
        apply_group(blob, req, chosen=None)
        self.assertIsNone(blob["agent_group"])
        self.assertEqual([g["slug"] for g in blob["agent_groups"]], ["coding"])

    def test_none_offers_no_group_and_applies_none(self):
        from core.agent_groups import apply_group

        self.role.ai_no_groups = True
        self.role.save()
        req = self._request(group_id=self.it.id)
        blob = {}
        chosen = object()
        self.assertIs(apply_group(blob, req, chosen), chosen)
        self.assertEqual(blob["agent_groups"], [])
        self.assertIsNone(blob["agent_group"])


class RelayKeyScope(TestCase):
    """A key must not be a way AROUND the role setting - not at issue, not at use."""

    def setUp(self):
        from accounts.models import Role, User
        from core.models import AIProvider, CoreSettings

        CoreSettings.objects.create(ai_module_enabled=True)
        AIProvider.objects.create(name="deepseek", api_key="sk-x", enabled=True)
        self.it = _group("it")
        self.coding = _group("coding")
        self.role = Role.objects.create(name="Technician", can_use_ai=True)
        self.user = User.objects.create(username="tech", email="t@example.com", role=self.role)
        self.admin = User.objects.create_superuser(username="admin", email="a@example.com", password="x")

    def _client(self, who):
        from rest_framework.test import APIClient

        c = APIClient()
        c.force_authenticate(user=who)
        return c

    def _issue(self, *groups):
        from core.relay import issue_key

        row, full = issue_key(user=self.user, groups=list(groups or [self.it]),
                              created_by="test", purpose="laptop")
        return row, full

    def test_issuing_a_forbidden_group_is_refused(self):
        self.role.ai_allowed_groups.set([self.coding])
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "laptop",
            "group_ids": [self.it.id], "send_email": False,
        }, format="json")
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn("may not use", str(r.data))

    def test_issuing_an_allowed_group_works(self):
        self.role.ai_allowed_groups.set([self.coding])
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "laptop",
            "group_ids": [self.coding.id], "send_email": False,
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([g["slug"] for g in r.data["row"]["groups"]], ["coding"])

    def test_a_role_narrowed_after_the_key_was_issued_stops_reaching_the_group(self):
        from core.relay import verify

        _row, full = self._issue(self.it)
        self.assertTrue(verify(self.user.username, full)["ok"])
        self.role.ai_allowed_groups.set([self.coding])
        out = verify(self.user.username, full)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 403)
        self.assertIn("not allowed for your role", out["message"])

    def test_a_group_blocked_by_the_role_is_dropped_and_the_rest_still_works(self):
        from core.relay import verify

        _row, full = self._issue(self.it, self.coding)
        self.role.ai_allowed_groups.set([self.coding])
        out = verify(self.user.username, full)
        self.assertTrue(out["ok"], out)
        # The forbidden group is gone; the allowed one is still handed over.
        self.assertEqual([g["slug"] for g in out["groups"]], ["coding"])

    def test_none_on_the_role_blocks_every_group_on_every_key(self):
        from core.relay import verify

        _row, full = self._issue(self.it)
        self.role.ai_no_groups = True
        self.role.save()
        out = verify(self.user.username, full)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 403)

    def test_editing_a_key_onto_a_forbidden_group_is_rejected(self):
        _row, full = self._issue(self.it)
        from core.models import AIRelayKey

        row = AIRelayKey.objects.get(key_id=AIRelayKey.parse(full))
        self.role.ai_allowed_groups.set([self.coding])
        r = self._client(self.admin).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "group_ids": [self.it.id],
        }, format="json")
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn("may not use", str(r.data))


class RoleApi(TestCase):
    """The role editor has to be able to SEND the new fields, or the UI is decoration."""

    def test_role_serializer_round_trips_groups_and_nones(self):
        from accounts.models import Role
        from accounts.serializers import RoleSerializer

        it = _group("it")
        data = {
            "name": "Helpdesk", "can_use_ai": True,
            "ai_allowed_groups": [it.id], "ai_no_groups": False, "ai_no_models": True,
        }
        ser = RoleSerializer(data=data)
        self.assertTrue(ser.is_valid(), ser.errors)
        role = ser.save()
        self.assertEqual(list(role.ai_allowed_groups.values_list("id", flat=True)), [it.id])
        self.assertFalse(role.ai_no_groups)
        self.assertTrue(role.ai_no_models)
        out = RoleSerializer(role).data
        self.assertEqual(list(out["ai_allowed_groups"]), [it.id])
        self.assertTrue(out["ai_no_models"])


def _user(role):
    """A user carrying `role`, without touching the database when one already exists."""
    from accounts.models import User

    existing = User.objects.filter(role=role).first()
    return existing or User.objects.create(username=f"u{role.pk}", role=role)
