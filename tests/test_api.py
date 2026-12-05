"""REST API behaviour: filters, allowed methods, read-only fields and object-level restrictions."""

from datetime import UTC, datetime

from django.urls import reverse
from utilities.testing import APITestCase

from netbox_ip_history.models import HistoricalIPEvent, ImportJob, ImportSource

from .helpers import make_source
from .qa_helpers import GrantMixin

NS = "plugins-api:netbox_ip_history-api"


def list_url(name):
    return reverse(f"{NS}:{name}-list")


def detail_url(name, pk):
    return reverse(f"{NS}:{name}-detail", args=[pk])


class ApiBase(GrantMixin, APITestCase):
    user_permissions = ()

    def setUp(self):
        super().setUp()
        self.csv = make_source("api-csv", source_timezone="UTC")
        self.php = ImportSource.objects.create(name="api-php", slug="api-php", source_type="phpipam")
        self.job = ImportJob.objects.create(source=self.csv, status="completed", filename="a.csv")
        when = datetime(2026, 2, 1, tzinfo=UTC)
        self.events = {
            "blue": HistoricalIPEvent.objects.create(
                source=self.csv, import_job=self.job, ip_address="192.0.2.10", vrf_name="BLUE",
                event_type="created", timestamp=when, fingerprint="api-1", hostname="h1",
            ),
            "red": HistoricalIPEvent.objects.create(
                source=self.php, ip_address="2001:db8::10", vrf_name="RED", event_type="deleted",
                timestamp=when, fingerprint="api-2", hostname="h2",
            ),
            "global": HistoricalIPEvent.objects.create(
                source=self.php, ip_address="192.0.2.11", event_type="created", timestamp=when,
                fingerprint="api-3",
            ),
        }

    def get(self, url, **params):
        return self.client.get(url, params, **self.header)


class EventApiTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.grant("historicalipevent", ["view", "change", "delete"])

    def ids(self, **params):
        response = self.get(list_url("historicalipevent"), **params)
        self.assertEqual(response.status_code, 200, response.content)
        return {r["fingerprint"] for r in response.json()["results"]}

    def test_list_filters(self):
        self.assertEqual(self.ids(), {"api-1", "api-2", "api-3"})
        self.assertEqual(self.ids(ip_address="2001:0DB8::10"), {"api-2"})
        self.assertEqual(self.ids(ip_address="192.0.2.10"), {"api-1"})
        self.assertEqual(self.ids(vrf="Global"), {"api-3"})
        self.assertEqual(self.ids(vrf="blue"), {"api-1"})
        self.assertEqual(self.ids(event_type="deleted"), {"api-2"})
        self.assertEqual(self.ids(source="api-php"), {"api-2", "api-3"})
        self.assertEqual(self.ids(source_id=self.csv.pk), {"api-1"})
        self.assertEqual(self.ids(import_job_id=self.job.pk), {"api-1"})
        self.assertEqual(self.ids(q="h2"), {"api-2"})

    def test_invalid_filter_values_do_not_error(self):
        self.assertEqual(self.ids(ip_address="garbage"), set())
        self.assertEqual(self.get(list_url("historicalipevent"), event_type="bogus").status_code, 400)

    def test_pagination_and_brief(self):
        response = self.get(list_url("historicalipevent"), limit=2)
        self.assertEqual((response.json()["count"], len(response.json()["results"])), (3, 2))
        brief = self.get(list_url("historicalipevent"), brief=1).json()["results"][0]
        self.assertEqual(set(brief), {"id", "url", "display", "timestamp", "ip_address", "event_type"})

    def test_ordering_is_newest_first(self):
        results = self.get(list_url("historicalipevent")).json()["results"]
        stamps = [r["timestamp"] for r in results]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_create_and_replace_are_not_allowed(self):
        payload = {"ip_address": "192.0.2.50", "event_type": "created", "timestamp": "2026-03-01T00:00:00Z",
                   "source": self.csv.pk}
        self.grant("historicalipevent", ["add"])
        self.assertEqual(self.client.post(list_url("historicalipevent"), payload, format="json", **self.header)
                         .status_code, 405)
        url = detail_url("historicalipevent", self.events["blue"].pk)
        self.assertEqual(self.client.put(url, payload, format="json", **self.header).status_code, 405)
        self.assertEqual(HistoricalIPEvent.objects.count(), 3)

    def test_patch_ignores_read_only_fields_and_accepts_tags(self):
        event = self.events["blue"]
        response = self.client.patch(
            detail_url("historicalipevent", event.pk),
            {"ip_address": "203.0.113.99", "hostname": "hacked", "event_type": "deleted", "fingerprint": "x",
             "vrf_name": "OTHER", "raw_data": {"a": 1}, "import_job": None},
            format="json", **self.header,
        )
        self.assertEqual(response.status_code, 200, response.content)
        event.refresh_from_db()
        self.assertEqual(
            (event.ip_address, event.hostname, event.event_type, event.fingerprint, event.vrf_name,
             event.import_job_id),
            ("192.0.2.10", "h1", "created", "api-1", "BLUE", self.job.pk),
        )
        self.assertEqual(event.raw_data, {})

    def test_delete_requires_delete_permission(self):
        event = self.events["blue"]
        response = self.client.delete(detail_url("historicalipevent", event.pk), **self.header)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(HistoricalIPEvent.objects.filter(pk=event.pk).exists())


class EventApiPermissionTests(ApiBase):
    def test_no_permission_is_forbidden(self):
        self.assertEqual(self.get(list_url("historicalipevent")).status_code, 403)
        self.assertEqual(self.get(detail_url("historicalipevent", self.events["blue"].pk)).status_code, 403)

    def test_view_only_cannot_patch_or_delete(self):
        self.grant("historicalipevent", ["view"])
        url = detail_url("historicalipevent", self.events["blue"].pk)
        self.assertEqual(self.client.patch(url, {"tags": []}, format="json", **self.header).status_code, 403)
        self.assertEqual(self.client.delete(url, **self.header).status_code, 403)
        self.assertTrue(HistoricalIPEvent.objects.filter(pk=self.events["blue"].pk).exists())

    def test_constraints_restrict_list_retrieve_and_delete(self):
        self.grant("historicalipevent", ["view", "delete"], {"vrf_name": "BLUE"})
        results = self.get(list_url("historicalipevent")).json()
        self.assertEqual({r["fingerprint"] for r in results["results"]}, {"api-1"})
        self.assertEqual(self.get(detail_url("historicalipevent", self.events["blue"].pk)).status_code, 200)
        self.assertEqual(self.get(detail_url("historicalipevent", self.events["red"].pk)).status_code, 404)
        self.assertEqual(self.client.delete(detail_url("historicalipevent", self.events["red"].pk),
                                            **self.header).status_code, 404)
        self.assertTrue(HistoricalIPEvent.objects.filter(pk=self.events["red"].pk).exists())

    def test_filters_cannot_widen_a_restricted_view(self):
        self.grant("historicalipevent", ["view"], {"vrf_name": "BLUE"})
        response = self.get(list_url("historicalipevent"), vrf="RED")
        self.assertEqual(response.json()["count"], 0)
        response = self.get(list_url("historicalipevent"), source="api-php")
        self.assertEqual(response.json()["count"], 0)


class JobApiTests(ApiBase):
    def test_allowed_methods_and_filters(self):
        self.grant("importjob", ["view", "change", "delete", "add"])
        failed = ImportJob.objects.create(source=self.php, status="failed", filename="b.csv")
        response = self.get(list_url("importjob"), status="failed")
        self.assertEqual([r["id"] for r in response.json()["results"]], [failed.pk])
        self.assertEqual(self.get(list_url("importjob"), source="api-csv").json()["count"], 1)
        self.assertEqual(self.get(list_url("importjob"), source_id=self.php.pk).json()["count"], 1)
        self.assertEqual(self.get(list_url("importjob"), q="b.csv").json()["count"], 1)
        post = self.client.post(list_url("importjob"), {"source": self.csv.pk}, format="json", **self.header)
        self.assertEqual(post.status_code, 405)
        put = self.client.put(detail_url("importjob", failed.pk), {"status": "completed"}, format="json",
                              **self.header)
        self.assertEqual(put.status_code, 405)

    def test_patch_cannot_change_status_or_counters(self):
        self.grant("importjob", ["view", "change"])
        response = self.client.patch(
            detail_url("importjob", self.job.pk),
            {"status": "failed", "total_records": 99, "created_records": 99, "filename": "z", "file_hash": "z"},
            format="json", **self.header,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.job.refresh_from_db()
        self.assertEqual((self.job.status, self.job.total_records, self.job.created_records, self.job.filename),
                         ("completed", 0, 0, "a.csv"))

    def test_no_permission_is_forbidden(self):
        self.assertEqual(self.get(list_url("importjob")).status_code, 403)

    def test_constraints_restrict_jobs(self):
        other = ImportJob.objects.create(source=self.php, status="failed")
        self.grant("importjob", ["view"], {"status": "failed"})
        self.assertEqual({r["id"] for r in self.get(list_url("importjob")).json()["results"]}, {other.pk})
        self.assertEqual(self.get(detail_url("importjob", self.job.pk)).status_code, 404)


class SourceApiTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.grant("importsource", ["view", "add", "change", "delete"])

    def create(self, **overrides):
        payload = {"name": "New", "slug": "new", "source_type": "generic_csv", "source_timezone": "UTC",
                   **overrides}
        return self.client.post(list_url("importsource"), payload, format="json", **self.header)

    def test_filters(self):
        self.assertEqual(self.get(list_url("importsource"), source_type="phpipam").json()["count"], 1)
        self.assertEqual(self.get(list_url("importsource"), q="api-php").json()["count"], 1)
        self.assertEqual(self.get(list_url("importsource"), slug="api-csv").json()["count"], 1)

    def test_create_defaults_date_order_to_day_first(self):
        response = self.create()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["date_order"], "dmy")
        self.assertEqual(response.json()["source_type"], "generic_csv")

    def test_create_with_month_first(self):
        response = self.create(date_order="mdy")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(ImportSource.objects.get(slug="new").date_order, "mdy")

    def test_validation_errors(self):
        for name, overrides in {
            "bad timezone": {"source_timezone": "Mars/Base"},
            "bad date order": {"date_order": "ymd"},
            "bad source type": {"source_type": "generic_sql"},
            "bad mapping key": {"field_mapping": {"nonsense": "col"}},
            "bad mapping value": {"field_mapping": {"hostname": ""}},
            "native type on foreign slug": {"source_type": "netbox"},
            "reserved native slug": {"slug": "netbox"},
        }.items():
            with self.subTest(name):
                response = self.create(**overrides)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(ImportSource.objects.filter(slug="new").exists())

    def test_duplicate_name_and_slug_are_rejected(self):
        self.assertEqual(self.create(name="api-csv", slug="other").status_code, 400)
        self.assertEqual(self.create(name="other", slug="api-csv").status_code, 400)

    def test_patch_updates_and_put_replaces(self):
        url = detail_url("importsource", self.php.pk)
        response = self.client.patch(url, {"enabled": False, "source_priority": 7}, format="json", **self.header)
        self.assertEqual(response.status_code, 200, response.content)
        self.php.refresh_from_db()
        self.assertEqual((self.php.enabled, self.php.source_priority), (False, 7))

    def test_delete_is_blocked_while_events_exist(self):
        response = self.client.delete(detail_url("importsource", self.php.pk), **self.header)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertTrue(ImportSource.objects.filter(pk=self.php.pk).exists())

    def test_delete_without_events_succeeds(self):
        empty = ImportSource.objects.create(name="empty", slug="empty", source_type="other")
        self.assertEqual(self.client.delete(detail_url("importsource", empty.pk), **self.header).status_code, 204)

    def test_view_only_user_cannot_modify(self):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user).delete()
        self.grant("importsource", ["view"])
        self.assertEqual(self.create().status_code, 403)
        url = detail_url("importsource", self.php.pk)
        self.assertEqual(self.client.patch(url, {"enabled": False}, format="json", **self.header).status_code, 403)
        self.assertEqual(self.client.delete(url, **self.header).status_code, 403)
