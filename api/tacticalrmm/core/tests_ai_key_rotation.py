"""Claude API key rotation (core/ai_key_rotation.py): pool rotator + expiry watchdog.

Every HTTP call to the Anthropic Admin API is mocked (`requests.get` / `requests.post` as seen
from core.ai_key_rotation). Own module because core/tests.py imports channels.testing, which
the API virtualenv cannot load.
"""

import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone as djangotime

ADMIN = "sk-ant-admin01-ADMINSECRETVALUE0000"
BASE = "https://api.anthropic.com/v1/organizations/api_keys"


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}

    def json(self):
        return self._body


def secret(n: int) -> str:
    """A fake full key: head 'sk-ant-api03-K<n>' ... tail 'Z<n>ZZ'."""
    return f"sk-ant-api03-K{n}-{'x' * 40}-Z{n}ZZ"


def hint(n: int) -> str:
    return f"sk-ant-api03-K{n}...Z{n}ZZ"


def org_key(n, days, status="active", name=None):
    exp = None if days is None else (djangotime.now() + timedelta(days=days)).isoformat()
    return {
        "id": f"apikey_{n}",
        "name": name or f"key{n}",
        "partial_key_hint": hint(n),
        "expires_at": exp,
        "status": status,
        "workspace_id": "wrkspc_1",
    }


class Anthropic:
    """A tiny fake of the Admin API: a list of org keys, paging, and a call log."""

    def __init__(self, keys, page_size=1000, list_status=200):
        self.keys = {k["id"]: k for k in keys}
        self.page_size = page_size
        self.list_status = list_status
        self.gets = []
        self.posts = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append((url, dict(params or {}), headers, timeout))
        if url == BASE:
            if self.list_status != 200:
                return FakeResp(self.list_status, {"error": "nope"})
            active = [k for k in self.keys.values() if k["status"] == "active"]
            ids = [k["id"] for k in active]
            start = ids.index(params["after_id"]) + 1 if params.get("after_id") else 0
            page = active[start : start + self.page_size]
            more = start + self.page_size < len(active)
            return FakeResp(
                200,
                {"data": page, "has_more": more, "last_id": page[-1]["id"] if page else None},
            )
        key_id = url.rsplit("/", 1)[1]
        if key_id in self.keys:
            return FakeResp(200, self.keys[key_id])
        return FakeResp(404, {})

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json, headers, timeout))
        key_id = url.rsplit("/", 1)[1]
        if key_id in self.keys and json.get("status"):
            self.keys[key_id]["status"] = json["status"]
            return FakeResp(200, self.keys[key_id])
        return FakeResp(404, {})

    def patched(self):
        return mock.patch.multiple(
            "core.ai_key_rotation.requests", get=self.get, post=self.post
        )


class RotationBase(TestCase):
    def setUp(self):
        from core.models import AIProvider, CoreSettings

        self.core = CoreSettings.objects.create(
            ai_key_rotation_enabled=True,
            ai_anthropic_admin_key=ADMIN,
            ai_key_rotation_lead_days=2,
        )
        self.provider = AIProvider.objects.create(
            name="anthropic", api_key=secret(1), enabled=True
        )

    def add(self, n, **kw):
        from core.models import AIProviderKey

        kw.setdefault("label", f"k{n}")
        return AIProviderKey.objects.create(provider=self.provider, api_key=secret(n), **kw)

    def run_job(self, fake):
        from core.tasks import rotate_ai_provider_keys

        with fake.patched():
            return rotate_ai_provider_keys()

    def current(self):
        self.provider.refresh_from_db()
        return self.provider.api_key

    def status(self):
        self.core.refresh_from_db()
        return self.core.ai_key_rotation_status


class NoOps(RotationBase):
    def test_disabled_makes_no_call_and_records_why(self):
        self.core.ai_key_rotation_enabled = False
        self.core.save()
        self.add(1)
        fake = Anthropic([org_key(1, 5)])
        out = self.run_job(fake)
        self.assertEqual(fake.gets, [])
        self.assertTrue(out["skipped"])
        self.assertIn("off", out["reason"])
        self.assertEqual(self.current(), secret(1))

    def test_no_admin_key_makes_no_call(self):
        self.core.ai_anthropic_admin_key = ""
        self.core.save()
        self.add(1)
        fake = Anthropic([org_key(1, 5)])
        out = self.run_job(fake)
        self.assertEqual(fake.gets, [])
        self.assertIn("admin key", out["reason"])

    def test_empty_pool_never_blanks_the_provider_key(self):
        fake = Anthropic([org_key(1, 5)])
        out = self.run_job(fake)
        self.assertEqual(fake.gets, [])
        self.assertIn("pool is empty", out["reason"])
        self.assertEqual(self.current(), secret(1))


class AdminKeyRejected(RotationBase):
    def test_401_changes_nothing(self):
        a = self.add(1)
        b = self.add(2)
        fake = Anthropic([org_key(2, 6)], list_status=401)
        out = self.run_job(fake)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "admin key rejected")
        self.assertEqual(self.current(), secret(1))
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.anthropic_key_id, a.status, a.last_synced), ("", "unknown", None))
        self.assertEqual((b.anthropic_key_id, b.status, b.promoted_at), ("", "unknown", None))
        self.assertEqual(fake.posts, [])

    def test_403_is_treated_the_same(self):
        self.add(1)
        out = self.run_job(Anthropic([], list_status=403))
        self.assertEqual(out["error"], "admin key rejected")

    def test_a_network_error_changes_nothing_and_is_recorded(self):
        import requests

        self.add(1)
        self.add(2)
        with mock.patch("core.ai_key_rotation.requests.get", side_effect=requests.ConnectionError("boom")):
            from core.tasks import rotate_ai_provider_keys

            out = rotate_ai_provider_keys()
        self.assertFalse(out["ok"])
        self.assertIn("unreachable", out["error"])
        self.assertEqual(self.current(), secret(1))

    def test_calls_use_headers_and_timeout(self):
        self.add(1)
        fake = Anthropic([org_key(1, 5)])
        self.run_job(fake)
        url, params, headers, timeout = fake.gets[0]
        self.assertEqual(headers["x-api-key"], ADMIN)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(timeout, (5, 30))
        self.assertEqual(params["limit"], 1000)
        self.assertEqual(params["status"], "active")


class Matching(RotationBase):
    def test_match_by_stored_id(self):
        row = self.add(1, anthropic_key_id="apikey_1")
        self.run_job(Anthropic([org_key(1, 5)]))
        row.refresh_from_db()
        self.assertEqual(row.status, "active")
        self.assertEqual(row.workspace_id, "wrkspc_1")
        self.assertIsNotNone(row.expires_at)
        self.assertIsNotNone(row.last_synced)
        self.assertEqual(row.last_error, "")

    def test_bind_once_by_hint(self):
        row = self.add(1)
        self.run_job(Anthropic([org_key(1, 5), org_key(2, 6)]))
        row.refresh_from_db()
        self.assertEqual(row.anthropic_key_id, "apikey_1")
        self.assertEqual(row.key_hint, hint(1))
        self.assertEqual(row.status, "active")

    def test_ambiguous_hint_is_reported_and_not_bound(self):
        row = self.add(1)
        dup = org_key(1, 6)
        dup["id"] = "apikey_dup"
        out = self.run_job(Anthropic([org_key(1, 5), dup]))
        row.refresh_from_db()
        self.assertEqual(row.anthropic_key_id, "")
        self.assertIn("matches 2", row.last_error)
        self.assertEqual(row.status, "unknown")
        self.assertEqual(out["live_keys"], 0)

    def test_no_match_is_reported(self):
        row = self.add(1)
        self.run_job(Anthropic([org_key(9, 5)]))
        row.refresh_from_db()
        self.assertIn("no organization key", row.last_error)

    def test_bound_key_missing_from_active_list_is_fetched_by_id(self):
        row = self.add(1, anthropic_key_id="apikey_1")
        self.run_job(Anthropic([org_key(1, 5, status="expired")]))
        row.refresh_from_db()
        self.assertEqual(row.status, "expired")

    def test_cursor_paging_reads_every_page(self):
        rows = [self.add(n) for n in range(1, 6)]
        fake = Anthropic([org_key(n, n) for n in range(1, 6)], page_size=2)
        self.run_job(fake)
        list_calls = [g for g in fake.gets if g[0] == BASE]
        self.assertEqual(len(list_calls), 3)
        self.assertNotIn("after_id", list_calls[0][1])
        self.assertEqual(list_calls[1][1]["after_id"], "apikey_2")
        for r in rows:
            r.refresh_from_db()
            self.assertEqual(r.anthropic_key_id, f"apikey_{r.label[1:]}")


class Switching(RotationBase):
    def test_keeps_a_healthy_key(self):
        self.add(1)
        self.add(2)
        self.run_job(Anthropic([org_key(1, 5), org_key(2, 6)]))
        self.assertEqual(self.current(), secret(1))

    def test_switches_when_below_lead_days(self):
        a, b = self.add(1), self.add(2)
        out = self.run_job(Anthropic([org_key(1, 1), org_key(2, 6)]))
        self.assertEqual(self.current(), secret(2))
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertIsNotNone(a.retired_at)
        self.assertIsNotNone(b.promoted_at)
        self.assertIsNone(b.retired_at)
        self.assertTrue(out["ok"])

    def test_switches_when_the_current_key_is_not_a_usable_pool_key(self):
        from core.models import AIProvider

        AIProvider.objects.filter(pk=self.provider.pk).update(api_key="sk-ant-api03-hand-typed")
        self.add(2)
        self.run_job(Anthropic([org_key(2, 6)]))
        self.assertEqual(self.current(), secret(2))

    def test_switches_when_the_current_key_expired(self):
        a, b = self.add(1), self.add(2)
        self.run_job(Anthropic([org_key(1, 5, status="expired"), org_key(2, 6)]))
        self.assertEqual(self.current(), secret(2))

    def test_a_key_expiring_within_the_hour_is_not_usable(self):
        a, b = self.add(1), self.add(2)
        k = org_key(2, 0)
        k["expires_at"] = (djangotime.now() + timedelta(minutes=30)).isoformat()
        out = self.run_job(Anthropic([org_key(1, 1), k]))
        # key 2 is not usable, so key 1 (short but usable) stays and the run says so
        self.assertEqual(self.current(), secret(1))
        self.assertEqual(out["live_keys"], 1)

    def test_picks_the_latest_expiring_usable_key(self):
        for n in (1, 2, 3, 4):
            self.add(n)
        self.run_job(
            Anthropic([org_key(1, 1), org_key(2, 4), org_key(3, 7), org_key(4, 5)])
        )
        self.assertEqual(self.current(), secret(3))

    def test_a_key_with_no_expiry_counts_as_latest(self):
        self.add(1)
        self.add(2)
        self.run_job(Anthropic([org_key(1, 1), org_key(2, None)]))
        self.assertEqual(self.current(), secret(2))

    def test_never_blanks_the_provider_key_when_nothing_is_usable(self):
        self.add(1)
        self.add(2)
        out = self.run_job(
            Anthropic([org_key(1, 5, status="expired"), org_key(2, 5, status="expired")])
        )
        self.assertEqual(self.current(), secret(1))
        self.assertFalse(out["ok"])
        self.assertEqual(out["live_keys"], 0)
        self.assertEqual(out["coverage_days"], 0)
        self.assertIn("no usable key", out["error"])


class Archiving(RotationBase):
    def _setup_retired(self, hours_ago):
        a, b = self.add(1), self.add(2)
        fake = Anthropic([org_key(1, 1), org_key(2, 6)])
        self.run_job(fake)  # switches 1 -> 2 and retires 1
        self.assertEqual(self.current(), secret(2))
        from core.models import AIProviderKey

        AIProviderKey.objects.filter(pk=a.pk).update(
            retired_at=djangotime.now() - timedelta(hours=hours_ago)
        )
        return a, b, fake

    def test_opt_out_never_archives(self):
        a, b, fake = self._setup_retired(48)
        self.assertEqual(fake.posts, [])
        self.run_job(fake)
        self.assertEqual(fake.posts, [])

    def test_waits_24_hours_after_retirement(self):
        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        a, b, fake = self._setup_retired(23)
        self.run_job(fake)
        self.assertEqual(fake.posts, [])

    def test_archives_once_after_24_hours(self):
        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        a, b, fake = self._setup_retired(25)
        self.run_job(fake)
        self.assertEqual(len(fake.posts), 1)
        url, body, headers, timeout = fake.posts[0]
        self.assertEqual(url, f"{BASE}/apikey_1")
        self.assertEqual(body, {"status": "archived"})
        self.assertEqual(timeout, (5, 30))
        a.refresh_from_db()
        self.assertEqual(a.status, "archived")
        self.run_job(fake)
        self.assertEqual(len(fake.posts), 1)  # never twice

    def test_never_archives_the_key_in_use(self):
        from core.models import AIProviderKey

        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        a, b, fake = self._setup_retired(25)
        # b is in use; even a stale retired_at on it must not get it archived
        AIProviderKey.objects.filter(pk=b.pk).update(
            retired_at=djangotime.now() - timedelta(days=3)
        )
        self.run_job(fake)
        self.assertNotIn(f"{BASE}/apikey_2", [p[0] for p in fake.posts])


class FlakyAnthropic(Anthropic):
    """Per-key-id failures: get_fail / post_fail map an id to an HTTP status."""

    def __init__(self, keys, get_fail=None, post_fail=None, **kw):
        super().__init__(keys, **kw)
        self.get_fail = get_fail or {}
        self.post_fail = post_fail or {}

    def get(self, url, headers=None, params=None, timeout=None):
        key_id = url.rsplit("/", 1)[1]
        if url != BASE and key_id in self.get_fail:
            self.gets.append((url, dict(params or {}), headers, timeout))
            return FakeResp(self.get_fail[key_id], {})
        return super().get(url, headers, params, timeout)

    def post(self, url, headers=None, json=None, timeout=None):
        key_id = url.rsplit("/", 1)[1]
        if key_id in self.post_fail:
            self.posts.append((url, json, headers, timeout))
            return FakeResp(self.post_fail[key_id], {})
        return super().post(url, headers, json, timeout)


class StoredIdIsNotTrusted(RotationBase):
    def test_id_whose_org_hint_does_not_match_is_unknown_and_never_promoted_or_archived(self):
        from core.models import AIProviderKey

        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        from core.models import AIProvider

        AIProvider.objects.filter(pk=self.provider.pk).update(api_key=secret(2))
        self.add(2)
        liar = self.add(1, anthropic_key_id="apikey_1")
        AIProviderKey.objects.filter(pk=liar.pk).update(
            retired_at=djangotime.now() - timedelta(hours=48), status="active"
        )
        k = org_key(1, 7)
        k["partial_key_hint"] = "sk-ant-api03-OTHER...XXXX"  # the id belongs to another key
        fake = Anthropic([k, org_key(2, 6)])
        out = self.run_job(fake)
        liar.refresh_from_db()
        self.assertEqual(liar.status, "unknown")
        self.assertIn("does not match", liar.last_error)
        self.assertEqual(self.current(), secret(2))  # the liar (7 days) did not win
        self.assertEqual(fake.posts, [])
        self.assertEqual(out["live_keys"], 1)


class RowErrorIsolation(RotationBase):
    def test_one_rows_http_error_is_recorded_and_the_run_goes_on(self):
        for code in (500, 503, 429, 400):
            with self.subTest(code=code):
                from core.models import AIProvider, AIProviderKey

                AIProviderKey.objects.all().delete()
                AIProvider.objects.filter(pk=self.provider.pk).update(api_key=secret(1))
                a = self.add(1, anthropic_key_id="apikey_1")
                b = self.add(2, anthropic_key_id="apikey_2")
                c = self.add(3, anthropic_key_id="apikey_3")
                fake = FlakyAnthropic(
                    [org_key(1, 1), org_key(2, 6), org_key(3, 5, status="expired")],
                    get_fail={"apikey_3": code},
                )
                out = self.run_job(fake)
                for r in (a, b, c):
                    r.refresh_from_db()
                self.assertIn(f"HTTP {code}", c.last_error)
                self.assertEqual(c.status, "unknown")  # untouched
                self.assertEqual((a.status, a.last_error), ("active", ""))
                self.assertEqual((b.status, b.last_error), ("active", ""))
                self.assertEqual(self.current(), secret(2))  # promotion still happened
                self.assertTrue(out["ok"])

    def test_a_404_on_get_marks_the_row_archived_and_nothing_is_posted(self):
        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        a = self.add(1, anthropic_key_id="apikey_1")
        self.add(2)
        fake = FlakyAnthropic([org_key(1, 5, status="expired"), org_key(2, 6)], get_fail={"apikey_1": 404})
        self.run_job(fake)
        a.refresh_from_db()
        self.assertEqual(a.status, "archived")
        self.assertEqual(fake.posts, [])

    def test_admin_key_rejected_on_a_single_get_aborts_with_nothing_written(self):
        a = self.add(1, anthropic_key_id="apikey_1")
        b = self.add(2, anthropic_key_id="apikey_2")
        fake = FlakyAnthropic(
            [org_key(1, 1), org_key(2, 6, status="expired")], get_fail={"apikey_2": 401}
        )
        out = self.run_job(fake)
        a.refresh_from_db()
        self.assertEqual(out["error"], "admin key rejected")
        self.assertEqual((a.status, a.last_synced), ("unknown", None))
        self.assertEqual(self.current(), secret(1))


class ArchivePhase(RotationBase):
    def _retired(self, fake_factory):
        """key 1 in use -> switched to 2 and retired >24h ago; archiving on."""
        from core.models import AIProviderKey

        self.core.ai_key_rotation_archive_retired = True
        self.core.save()
        a, b = self.add(1), self.add(2)
        self.run_job(Anthropic([org_key(1, 1), org_key(2, 6)]))
        AIProviderKey.objects.filter(pk=a.pk).update(
            retired_at=djangotime.now() - timedelta(hours=48)
        )
        return a, b, fake_factory([org_key(1, 1), org_key(2, 6)])

    def test_admin_key_rejected_during_archiving_archives_nothing(self):
        a, b, fake = self._retired(lambda k: FlakyAnthropic(k, post_fail={"apikey_1": 401}))
        out = self.run_job(fake)
        a.refresh_from_db()
        self.assertEqual(out["error"], "admin key rejected")
        self.assertEqual(a.status, "active")
        self.assertEqual(len(fake.posts), 1)

    def test_404_on_archive_marks_archived_and_is_never_posted_again(self):
        a, b, fake = self._retired(lambda k: FlakyAnthropic(k, post_fail={"apikey_1": 404}))
        self.run_job(fake)
        a.refresh_from_db()
        self.assertEqual(a.status, "archived")
        self.assertEqual(len(fake.posts), 1)
        self.run_job(fake)
        self.assertEqual(len(fake.posts), 1)

    def test_a_5xx_on_archive_is_recorded_and_the_row_is_not_retried_while_it_has_an_error(self):
        a, b, fake = self._retired(lambda k: FlakyAnthropic(k, post_fail={"apikey_1": 500}))
        self.run_job(fake)
        a.refresh_from_db()
        self.assertIn("HTTP 500", a.last_error)
        self.assertEqual(a.status, "active")

    def test_rows_with_an_error_or_a_non_archivable_status_are_skipped(self):
        from core.models import AIProviderKey

        a, b, fake = self._retired(lambda k: Anthropic(k))
        for status in ("unknown", "archived"):
            AIProviderKey.objects.filter(pk=a.pk).update(status=status)
            from core.ai_key_rotation import _archive

            a.refresh_from_db()
            b.refresh_from_db()
            self.provider.refresh_from_db()
            with fake.patched():
                _archive(self.provider, [a, b], ADMIN, djangotime.now())
            self.assertEqual(fake.posts, [], status)
        AIProviderKey.objects.filter(pk=a.pk).update(status="active", last_error="boom")
        a.refresh_from_db()
        with fake.patched():
            _archive(self.provider, [a, b], ADMIN, djangotime.now())
        self.assertEqual(fake.posts, [])


class SwapAuditAndValueMatch(RotationBase):
    def test_a_switch_writes_an_audit_row_without_a_key_value(self):
        from logs.models import AuditLog

        self.add(1)
        self.add(2)
        self.run_job(Anthropic([org_key(1, 1), org_key(2, 6)]))
        row = AuditLog.objects.get()
        blob = json.dumps([row.message, row.before_value, row.after_value], default=str)
        self.assertIn("anthropic", blob)
        self.assertIn(hint(1), blob)
        self.assertIn(hint(2), blob)
        self.assertIn("close to its expiry", blob)
        for s in (secret(1), secret(2), ADMIN):
            self.assertNotIn(s, blob)

    def test_no_switch_no_audit_row(self):
        from logs.models import AuditLog

        self.add(1)
        self.run_job(Anthropic([org_key(1, 6)]))
        self.assertFalse(AuditLog.objects.exists())

    def test_a_pool_row_equal_to_the_current_key_is_the_key_in_use(self):
        a, b = self.add(1, label="re-pasted"), self.add(2)
        out = self.run_job(Anthropic([org_key(1, 5), org_key(2, 7)]))
        self.assertEqual(self.current(), secret(1))  # not swapped for the longer key 2
        self.assertEqual(out["active_hint"], hint(1))
        a.refresh_from_db()
        self.assertIsNone(a.retired_at)


class StatusAndWarnings(RotationBase):
    def test_status_json_and_coverage_maths(self):
        self.add(1)
        self.add(2)
        self.add(3)
        out = self.run_job(
            Anthropic([org_key(1, 1.5), org_key(2, 5.2), org_key(3, 4, status="inactive")])
        )
        stored = self.status()
        self.assertEqual(stored, json.loads(json.dumps(out)))
        self.assertTrue(out["ok"])
        self.assertEqual(out["error"], "")
        self.assertEqual(out["live_keys"], 2)
        self.assertAlmostEqual(out["coverage_days"], 5.2, delta=0.1)
        self.assertTrue(out["active_hint"].endswith("Z2ZZ"))  # switched: key 2 lasts longest
        self.assertEqual(
            {p["label"] for p in out["pool"]}, {"k1", "k2", "k3"}
        )
        self.assertEqual(
            set(out["pool"][0]), {"label", "hint", "status", "expires_at"}
        )
        self.assertIn("last_run", out)

    def _mail(self):
        return mock.patch("core.models.CoreSettings.send_mail", return_value=("ok", True))

    def test_warns_when_coverage_is_below_lead_plus_two(self):
        self.add(1)
        fake = Anthropic([org_key(1, 3)])  # < 2 + 2
        with self._mail() as send:
            out = self.run_job(fake)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(out["warned_on"], djangotime.now().date().isoformat())

    def test_no_warning_when_coverage_is_comfortable(self):
        self.add(1)
        with self._mail() as send:
            out = self.run_job(Anthropic([org_key(1, 6)]))
        self.assertEqual(send.call_count, 0)
        self.assertEqual(out["warned_on"], "")

    def test_one_warning_per_day(self):
        self.add(1)
        fake = Anthropic([org_key(1, 3)])
        with self._mail() as send:
            self.run_job(fake)
            self.run_job(fake)
            self.assertEqual(send.call_count, 1)
            # a later day warns again
            self.core.refresh_from_db()
            st = dict(self.core.ai_key_rotation_status)
            st["warned_on"] = (djangotime.now() - timedelta(days=1)).date().isoformat()
            type(self.core).objects.filter(pk=self.core.pk).update(ai_key_rotation_status=st)
            self.run_job(fake)
            self.assertEqual(send.call_count, 2)

    def test_warns_when_nothing_is_usable(self):
        self.add(1)
        with self._mail() as send:
            self.run_job(Anthropic([org_key(1, 5, status="expired")]))
        self.assertEqual(send.call_count, 1)

    def test_a_failed_email_does_not_set_warned_on_and_is_retried(self):
        self.add(1)
        fake = Anthropic([org_key(1, 3)])
        with mock.patch(
            "core.models.CoreSettings.send_mail", return_value=("smtp refused", False)
        ) as send:
            out = self.run_job(fake)
            self.assertEqual(out["warned_on"], "")
            self.assertEqual(send.call_count, 1)
        with self._mail() as send:
            out = self.run_job(fake)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(out["warned_on"], djangotime.now().date().isoformat())

    def test_a_mail_failure_does_not_break_the_run(self):
        self.add(1)
        with mock.patch("core.models.CoreSettings.send_mail", side_effect=RuntimeError("smtp down")):
            out = self.run_job(Anthropic([org_key(1, 3)]))
        self.assertTrue(out["ok"])

    def test_warnings_and_status_never_contain_a_key_value(self):
        from logs.models import DebugLog

        self.add(1)
        with self._mail() as send:
            out = self.run_job(Anthropic([org_key(1, 3)]))
        blob = json.dumps(out) + "".join(str(c) for c in send.call_args_list)
        blob += "".join(DebugLog.objects.values_list("message", flat=True))
        self.assertNotIn(secret(1), blob)
        self.assertNotIn(ADMIN, blob)


class ApiSecrecy(RotationBase):
    def setUp(self):
        super().setUp()
        from accounts.models import User
        from rest_framework.test import APIClient

        # PUT /core/settings/ queues a mesh sync; no broker here
        patcher = mock.patch("core.views.sync_mesh_perms_task")
        patcher.start()
        self.addCleanup(patcher.stop)
        user = User.objects.create_superuser(username="admin1", email="a@example.com", password="x")
        self.client = APIClient()
        self.client.force_authenticate(user=user)
        self.row = self.add(1, label="first")

    def test_settings_get_has_no_admin_key_but_a_flag(self):
        r = self.client.get("/core/settings/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(ADMIN, r.content.decode())
        self.assertNotIn("ai_anthropic_admin_key", r.json())
        self.assertTrue(r.json()["ai_anthropic_admin_key_set"])

    def test_pool_responses_never_carry_a_key(self):
        r = self.client.get(f"/core/ai/providers/{self.provider.pk}/keys/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(secret(1), r.content.decode())
        self.assertNotIn("x" * 40, r.content.decode())
        row = r.json()[0]
        self.assertNotIn("api_key", row)
        self.assertTrue(row["api_key_set"])
        self.assertTrue(row["in_use"])
        r = self.client.post(
            f"/core/ai/providers/{self.provider.pk}/keys/",
            {"label": "second", "api_key": secret(2)},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(secret(2), r.content.decode())

    def test_provider_list_does_not_leak_pool_keys(self):
        r = self.client.get("/core/ai/providers/")
        self.assertNotIn(secret(1), r.content.decode())

    def test_audit_serializers_leave_secrets_out(self):
        from core.models import AIProviderKey
        from core.serializers import CoreSerializer

        self.assertNotIn("ai_anthropic_admin_key", CoreSerializer(self.core).data)
        self.assertNotIn(ADMIN, json.dumps(CoreSerializer(self.core).data, default=str))
        ser = AIProviderKey.serialize(self.row)
        self.assertNotIn("api_key", ser)
        self.assertNotIn(secret(1), json.dumps(ser, default=str))

    def test_audit_log_rows_carry_no_secret(self):
        from logs.models import AuditLog
        from tacticalrmm.middleware import request_local

        request_local.username = "tester"
        try:
            self.core.ai_key_rotation_lead_days = 3
            self.core.save()
            self.add(5)
            self.row.label = "renamed"
            self.row.save()
        finally:
            del request_local.username
        self.assertTrue(AuditLog.objects.filter(username="tester").exists())
        blob = json.dumps(
            list(AuditLog.objects.values_list("before_value", "after_value")), default=str
        )
        for s in (ADMIN, secret(1), secret(5)):
            self.assertNotIn(s, blob)

    def test_blank_put_keeps_the_stored_admin_key(self):
        r = self.client.put("/core/settings/", {"ai_anthropic_admin_key": ""}, format="json")
        self.assertEqual(r.status_code, 200)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, ADMIN)
        r = self.client.put(
            "/core/settings/", {"ai_anthropic_admin_key": "sk-ant-admin01-NEW"}, format="json"
        )
        self.assertEqual(r.status_code, 200)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, "sk-ant-admin01-NEW")

    def test_blank_put_keeps_the_stored_pool_key(self):
        r = self.client.put(
            f"/core/ai/provider-keys/{self.row.pk}/",
            {"label": "renamed", "api_key": ""},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.label, "renamed")
        self.assertEqual(self.row.api_key, secret(1))

    def test_replacing_a_pool_key_resets_what_was_learned_about_the_old_one(self):
        from core.models import AIProviderKey

        AIProviderKey.objects.filter(pk=self.row.pk).update(
            anthropic_key_id="apikey_1", status="active"
        )
        r = self.client.put(
            f"/core/ai/provider-keys/{self.row.pk}/", {"api_key": secret(2)}, format="json"
        )
        self.assertEqual(r.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.api_key, secret(2))
        self.assertEqual((self.row.anthropic_key_id, self.row.status), ("", "unknown"))


class Validation(RotationBase):
    def setUp(self):
        super().setUp()
        from accounts.models import User
        from rest_framework.test import APIClient

        # PUT /core/settings/ queues a mesh sync; no broker here
        patcher = mock.patch("core.views.sync_mesh_perms_task")
        patcher.start()
        self.addCleanup(patcher.stop)
        user = User.objects.create_superuser(username="admin1", email="a@example.com", password="x")
        self.client = APIClient()
        self.client.force_authenticate(user=user)

    def test_lead_days_between_1_and_30(self):
        for bad in (0, 31, -1):
            r = self.client.put("/core/settings/", {"ai_key_rotation_lead_days": bad}, format="json")
            self.assertEqual(r.status_code, 400, bad)
        for good in (1, 30):
            r = self.client.put("/core/settings/", {"ai_key_rotation_lead_days": good}, format="json")
            self.assertEqual(r.status_code, 200, good)

    def test_admin_key_must_look_like_an_admin_key(self):
        r = self.client.put(
            "/core/settings/", {"ai_anthropic_admin_key": "sk-ant-api03-regular"}, format="json"
        )
        self.assertEqual(r.status_code, 400)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, ADMIN)

    def test_clear_flag_blanks_the_admin_key_and_a_blank_value_does_not(self):
        r = self.client.put("/core/settings/", {"ai_anthropic_admin_key": ""}, format="json")
        self.assertEqual(r.status_code, 200)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, ADMIN)
        for flag in (False, "false", None):
            r = self.client.put(
                "/core/settings/", {"clear_ai_anthropic_admin_key": flag}, format="json"
            )
            self.assertEqual(r.status_code, 200)
            self.core.refresh_from_db()
            self.assertEqual(self.core.ai_anthropic_admin_key, ADMIN)
        r = self.client.put(
            "/core/settings/",
            {"clear_ai_anthropic_admin_key": True, "ai_anthropic_admin_key": "sk-ant-admin01-N"},
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, ADMIN)
        r = self.client.put(
            "/core/settings/", {"clear_ai_anthropic_admin_key": True}, format="json"
        )
        self.assertEqual(r.status_code, 200)
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_anthropic_admin_key, "")
        r = self.client.get("/core/settings/")
        self.assertFalse(r.json()["ai_anthropic_admin_key_set"])

    def test_status_is_read_only(self):
        self.client.put(
            "/core/settings/", {"ai_key_rotation_status": {"ok": True}}, format="json"
        )
        self.core.refresh_from_db()
        self.assertEqual(self.core.ai_key_rotation_status, {})

    def test_pool_keys_only_for_the_anthropic_provider(self):
        from core.models import AIProvider, AIProviderKey

        other = AIProvider.objects.create(name="openai", api_key="sk-oai", enabled=True)
        r = self.client.post(
            f"/core/ai/providers/{other.pk}/keys/",
            {"label": "x", "api_key": "sk-oai-2"},
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        self.assertFalse(AIProviderKey.objects.filter(provider=other).exists())

    def test_anthropic_key_id_cannot_be_set_through_the_api(self):
        r = self.client.post(
            f"/core/ai/providers/{self.provider.pk}/keys/",
            {"label": "x", "api_key": secret(2), "anthropic_key_id": "apikey_9"},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["anthropic_key_id"], "")
        row = self.add(3, anthropic_key_id="apikey_3")
        r = self.client.put(
            f"/core/ai/provider-keys/{row.pk}/",
            {"label": "y", "anthropic_key_id": "apikey_7"},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.anthropic_key_id, "apikey_3")

    def test_run_endpoint_queues_the_job_behind_a_lock(self):
        from django.core.cache import cache

        cache.delete("ai_key_rotation_run")
        self.addCleanup(cache.delete, "ai_key_rotation_run")
        self.core.ai_key_rotation_status = {"ok": True, "last_run": "x"}
        self.core.save()
        with mock.patch("core.tasks.rotate_ai_provider_keys.delay") as delay:
            r = self.client.post("/core/ai/key-rotation/run/")
            self.assertEqual(r.status_code, 202)
            self.assertTrue(r.json()["queued"])
            self.assertEqual(r.json()["ai_key_rotation_status"]["last_run"], "x")
            r = self.client.post("/core/ai/key-rotation/run/")
            self.assertEqual(r.status_code, 202)
            self.assertFalse(r.json()["queued"])
            self.assertEqual(delay.call_count, 1)

    def test_delete_endpoint(self):
        row = self.add(1)
        r = self.client.delete(f"/core/ai/provider-keys/{row.pk}/")
        self.assertEqual(r.status_code, 200)

    def test_endpoints_need_authentication(self):
        from rest_framework.test import APIClient

        anon = APIClient()
        for method, url in (
            ("get", f"/core/ai/providers/{self.provider.pk}/keys/"),
            ("post", "/core/ai/key-rotation/run/"),
        ):
            self.assertIn(getattr(anon, method)(url).status_code, (401, 403))
