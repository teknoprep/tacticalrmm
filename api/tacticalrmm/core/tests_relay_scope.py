"""Relay-key scope: roles (agents) as well as groups, and the public default (owner, 2026-11-12).

Pins down the four decisions that make a relay key safe to hand out:
  * a key can grant ROLES of a group, not only the whole group - and an empty role list still
    means "every role", so every key issued before this change keeps working;
  * the provider keys the bridge receives are derived from the roles actually granted, never
    from "every enabled provider";
  * a key with no group gets the group explicitly marked public_to_all_keys - and a revoked
    key is never handed one;
  * scope is edited with PATCH, on the same key_id and the same secret.

Pure functions are tested without touching the database; everything else is a TestCase, in its
own module because core/tests.py imports channels.testing, which the API virtualenv cannot load.
"""

from django.test import TestCase


def _group(slug, *, provider="deepseek", model_id="deepseek-flash", roles=(("orchestrator", None),)):
    from core.models import AIAgentGroup, AIAgentGroupMember

    g = AIAgentGroup.objects.create(name=slug.upper(), slug=slug, enabled=True)
    out = {}
    for role, prov in roles:
        prov = prov or provider
        out[role] = AIAgentGroupMember.objects.create(
            group=g, role=role, provider=prov,
            model_id=(model_id if prov == provider else "claude-sonnet-5"),
            display_name=role, enabled=True, thinking_level="medium",
        )
    return g, out


class ScopeHelpers(TestCase):
    PUB = {
        "id": 1, "slug": "it", "roles": [
            {"id": 11, "role": "orchestrator", "provider": "anthropic", "model_id": "x"},
            {"id": 12, "role": "scout", "provider": "anthropic", "model_id": "x"},
            {"id": 13, "role": "coder", "provider": "openai", "model_id": "y"},
        ],
    }

    def test_empty_grants_mean_the_whole_group(self):
        from core.relay_scope import filter_group_roles  # Django-free, so it runs anywhere

        self.assertEqual(filter_group_roles(self.PUB, set()), self.PUB)

    def test_grants_narrow_to_exactly_those_roles(self):
        from core.relay_scope import filter_group_roles  # Django-free, so it runs anywhere

        got = filter_group_roles(self.PUB, {12, 13})
        self.assertEqual([r["role"] for r in got["roles"]], ["scout", "coder"])
        # the input is not mutated - the caller may reuse the roster
        self.assertEqual(len(self.PUB["roles"]), 3)

    def test_a_grant_naming_nothing_in_this_group_leaves_no_roles(self):
        from core.relay_scope import filter_group_roles  # Django-free, so it runs anywhere

        self.assertEqual(filter_group_roles(self.PUB, {99})["roles"], [])


class VerifyScope(TestCase):
    def setUp(self):
        from core.models import AIProvider, CoreSettings
        from accounts.models import User

        self.core = CoreSettings.objects.create(ai_module_enabled=True)
        AIProvider.objects.create(name="anthropic", api_key="sk-ant-secret", enabled=True)
        AIProvider.objects.create(name="openai", api_key="sk-oai-secret", enabled=True)
        self.user = User.objects.create_superuser(username="tech1", email="tech1@example.com", password="x")
        self.it, self.roles = _group(
            "it", provider="anthropic", model_id="claude-sonnet-5",
            roles=(("orchestrator", None), ("scout", None), ("coder", "openai")),
        )

    def _key(self, *, groups=None, members=None, **kw):
        from core.models import AIRelayKey

        row, full = AIRelayKey.issue(user=self.user, created_by="test", **kw)
        row.groups.set(groups if groups is not None else [self.it])
        if members:
            row.members.set(members)
        return row, full

    def _verify(self, full):
        from core.relay import verify

        return verify(self.user.username, full, ip="10.0.0.5", client="test")

    def test_a_key_with_no_roles_reaches_every_role_of_its_group(self):
        row, full = self._key()
        out = self._verify(full)
        self.assertTrue(out["ok"])
        self.assertEqual([r["role"] for r in out["groups"][0]["roles"]],
                         ["orchestrator", "scout", "coder"])
        self.assertEqual(out["scope"]["roles"], "all")
        self.assertEqual(out["scope"]["via"], "assigned")

    def test_a_key_limited_to_two_roles_reaches_only_those(self):
        row, full = self._key(members=[self.roles["scout"], self.roles["coder"]])
        out = self._verify(full)
        self.assertTrue(out["ok"])
        self.assertEqual([r["role"] for r in out["groups"][0]["roles"]], ["scout", "coder"])
        self.assertEqual(out["scope"]["roles"], 2)

    def test_provider_keys_are_only_the_providers_the_granted_roles_need(self):
        # granted coder only -> openai; the key must not also receive the anthropic secret.
        row, full = self._key(members=[self.roles["coder"]])
        out = self._verify(full)
        self.assertEqual(set(out["provider_keys"]), {"openai"})
        self.assertNotIn("sk-ant-secret", str(out["provider_keys"]))

    def test_a_key_granted_nothing_that_still_exists_is_refused(self):
        row, full = self._key(members=[self.roles["scout"]])
        self.roles["scout"].enabled = False
        self.roles["scout"].save(update_fields=["enabled"])
        out = self._verify(full)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 403)
        self.assertIn("no enabled role", out["reason"])

    def test_the_public_default_is_handed_to_a_key_with_no_group(self):
        self.it.public_to_all_keys = True
        self.it.cost_rank = 10
        self.it.save()
        row, full = self._key(groups=[])
        out = self._verify(full)
        self.assertTrue(out["ok"])
        self.assertEqual(out["scope"]["via"], "default")
        self.assertEqual([g["slug"] for g in out["groups"]], ["it"])
        self.assertEqual(out["default_group"], "it")

    def test_a_key_with_no_group_is_refused_when_nothing_is_public(self):
        row, full = self._key(groups=[])
        out = self._verify(full)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], 403)

    def test_a_revoked_key_is_never_resurrected_by_the_public_default(self):
        from django.utils import timezone

        self.it.public_to_all_keys = True
        self.it.save()
        row, full = self._key(groups=[])
        row.revoked_at = timezone.now()
        row.save(update_fields=["revoked_at"])
        out = self._verify(full)
        self.assertFalse(out["ok"])
        self.assertIn("revoked", out["reason"])

    def test_an_opening_hint_pointing_out_of_scope_is_ignored(self):
        other, _ = _group("other")
        row, full = self._key(groups=[self.it], members=[])
        row.default_group = other          # not one of the key's groups -> must be ignored
        row.save(update_fields=["default_group"])
        out = self._verify(full)
        self.assertNotEqual(out["default_group"], "other")
        self.assertEqual(out["default_group"], "it")

    def test_the_only_group_becomes_the_opening_group(self):
        row, full = self._key()
        self.assertEqual(self._verify(full)["default_group"], "it")

    def test_a_disabled_group_is_not_handed_back_but_the_public_default_is(self):
        row, full = self._key()
        other, _ = _group("other")
        other.public_to_all_keys = True
        other.save()
        self.it.enabled = False
        self.it.save(update_fields=["enabled"])
        out = self._verify(full)
        self.assertTrue(out["ok"])
        self.assertEqual(out["scope"]["via"], "default")
        self.assertEqual([g["slug"] for g in out["groups"]], ["other"])
        self.assertNotIn("it", out["scope"]["groups"])


class KeyManagement(TestCase):
    def setUp(self):
        from core.models import AIProvider, CoreSettings
        from accounts.models import User

        self.core = CoreSettings.objects.create(ai_module_enabled=True)
        AIProvider.objects.create(name="anthropic", api_key="sk-ant", enabled=True)
        from accounts.models import Role

        self.admin = User.objects.create_superuser(username="admin1", email="a@example.com", password="x")
        # A technician: may use AI, may NOT edit core settings - so "cannot widen my own key" is
        # a real test and not one that passes because the caller happened to be an admin.
        self.tech_role = Role.objects.create(name="Technician", can_use_ai=True)
        self.user = User.objects.create(username="tech2", email="t@example.com", role=self.tech_role)
        self.it, self.roles = _group(
            "it", provider="anthropic", model_id="claude-sonnet-5",
            roles=(("orchestrator", None), ("scout", None)),
        )
        self.other, self.other_roles = _group("other", provider="anthropic", model_id="claude-sonnet-5")

    def _client(self, who):
        from rest_framework.test import APIClient

        c = APIClient()
        c.force_authenticate(user=who)
        return c

    def test_issue_with_no_group_uses_the_public_default(self):
        self.it.public_to_all_keys = True
        self.it.cost_rank = 10
        self.it.save()
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "test laptop", "send_email": False,
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([g["slug"] for g in r.data["row"]["groups"]], ["it"])

    def test_issue_with_no_group_and_no_public_default_is_still_refused(self):
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "test laptop",
        }, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("at least one agent group", str(r.data))

    def test_a_role_from_a_group_the_key_does_not_have_is_rejected(self):
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "laptop", "group_ids": [self.it.id],
            "member_ids": [self.other_roles["orchestrator"].id],
        }, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("not on this key", str(r.data))

    def test_roles_can_be_granted_at_issue_time(self):
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "laptop", "group_ids": [self.it.id],
            "member_ids": [self.roles["scout"].id],
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([x["role"] for x in r.data["row"]["roles"]], ["scout"])
        self.assertEqual(r.data["row"]["role_scope"], "custom")

    def _issued(self):
        from core.models import AIRelayKey

        row, full = AIRelayKey.issue(user=self.user, created_by="test")
        row.groups.set([self.it])
        return row, full

    def test_editing_scope_never_touches_the_key_material(self):
        row, full = self._issued()
        before = (row.key_id, row.secret_hash)
        r = self._client(self.admin).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "member_ids": [self.roles["scout"].id], "default_group_id": self.it.id,
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        row.refresh_from_db()
        self.assertEqual((row.key_id, row.secret_hash), before)
        self.assertEqual([m.role for m in row.members.all()], ["scout"])
        self.assertEqual(row.default_group_id, self.it.id)
        # the same key still authenticates
        from core.relay import verify

        self.assertTrue(verify(self.user.username, full)["ok"])

    def test_a_user_cannot_widen_their_own_scope(self):
        row, full = self._issued()
        r = self._client(self.user).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "group_ids": [self.it.id, self.other.id],
        }, format="json")
        self.assertEqual(r.status_code, 403)

    def test_a_user_cannot_grant_themselves_roles(self):
        row, full = self._issued()
        r = self._client(self.user).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "member_ids": [self.roles["scout"].id],
        }, format="json")
        self.assertEqual(r.status_code, 403)

    def test_narrowing_the_groups_drops_orphaned_role_grants_and_says_so(self):
        row, full = self._issued()
        row.members.set([self.roles["scout"]])
        r = self._client(self.admin).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "group_ids": [self.other.id],
        }, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        row.refresh_from_db()
        self.assertEqual(list(row.members.all()), [])
        self.assertIn("removed role grants", r.data.get("note", ""))

    def test_an_opening_hint_outside_the_scope_is_rejected(self):
        row, full = self._issued()
        r = self._client(self.admin).patch(f"/core/ai/relay/keys/{row.pk}/", {
            "default_group_id": self.other.id,
        }, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("not one of this key's groups", str(r.data))

    def test_issuing_with_an_opening_hint_outside_the_scope_is_a_400_not_a_500(self):
        r = self._client(self.admin).post("/core/ai/relay/keys/", {
            "username": self.user.username, "unlimited": True, "purpose": "laptop",
            "group_ids": [self.it.id], "default_group_id": self.other.id,
        }, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("not one of this key's groups", str(r.data))
