"""Filterset behaviour for events, jobs and sources (independent of the REST layer)."""

from datetime import UTC, datetime
from urllib.parse import urlencode

from django.http import QueryDict
from django.test import TestCase

from netbox_ip_history.choices import ImportStatusChoices
from netbox_ip_history.filtersets import HistoricalIPEventFilterSet, ImportJobFilterSet, ImportSourceFilterSet
from netbox_ip_history.models import HistoricalIPEvent, ImportJob, ImportSource


def query(**params):
    """Filterset data as a request would give it: every value a list (a QueryDict)."""
    return QueryDict(urlencode(params, doseq=True))


def at(day):
    return datetime(2026, 1, day, 12, 0, tzinfo=UTC)


class EventFilterSetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.csv = ImportSource.objects.create(name="CSV One", slug="csv-one", source_type="generic_csv")
        cls.php = ImportSource.objects.create(name="phpIPAM", slug="phpipam", source_type="phpipam")
        cls.job = ImportJob.objects.create(source=cls.csv, status=ImportStatusChoices.COMPLETED)
        cls.rows = {}
        specs = [
            # key, source, ip, vrf_name, vrf_rd, event_type, day, extra
            ("v4-global", cls.csv, "192.0.2.10", "", "", "created", 1, {"hostname": "web-01", "prefix_length": 24}),
            ("v4-global-label", cls.csv, "192.0.2.10", "Global", "", "updated", 2, {"owner_name": "rack-9"}),
            ("v4-blue", cls.csv, "192.0.2.10", "BLUE", "65000:1", "deleted", 3, {"description": "decommissioned"}),
            ("v6-global", cls.php, "2001:db8::1", "", "", "created", 4, {"dns_name": "v6.example.com"}),
            ("v6-red", cls.php, "2001:db8::1", "RED", "", "assigned", 5, {"mac_address": "00:00:5e:00:53:01"}),
            ("rd-only", cls.php, "198.51.100.5", "", "65000:7", "created", 6, {"source_username": "alice"}),
        ]
        for key, source, ip, vrf, rd, kind, day, extra in specs:
            cls.rows[key] = HistoricalIPEvent.objects.create(
                source=source, ip_address=ip, vrf_name=vrf, vrf_rd=rd, event_type=kind, timestamp=at(day),
                fingerprint=f"fp-{key}", import_job=cls.job if source == cls.csv else None, **extra,
            )

    def keys(self, **params):
        qs = HistoricalIPEventFilterSet(query(**params), HistoricalIPEvent.objects.all()).qs
        by_pk = {e.pk: k for k, e in self.rows.items()}
        return {by_pk[pk] for pk in qs.values_list("pk", flat=True)}

    def test_no_filter_returns_everything(self):
        self.assertEqual(self.keys(), set(self.rows))

    def test_ip_address_matches_canonical_and_noncanonical_spellings(self):
        expected = {"v4-global", "v4-global-label", "v4-blue"}
        self.assertEqual(self.keys(ip_address="192.0.2.10"), expected)
        self.assertEqual(self.keys(ip_address="192.0.2.10/24"), expected)
        self.assertEqual(self.keys(ip_address=" 192.0.2.10 "), expected)

    def test_ip_address_ipv6_matches_expanded_and_uppercase_spellings(self):
        expected = {"v6-global", "v6-red"}
        self.assertEqual(self.keys(ip_address="2001:db8::1"), expected)
        self.assertEqual(self.keys(ip_address="2001:0DB8:0000:0000:0000:0000:0000:0001"), expected)
        self.assertEqual(self.keys(ip_address="2001:db8::1/64"), expected)

    def test_invalid_ip_address_matches_nothing(self):
        for bad in ("not-an-ip", "192.0.2.999", "2001:db8::g", "192.0.2.10%eth0"):
            with self.subTest(bad=bad):
                self.assertEqual(self.keys(ip_address=bad), set())

    def test_vrf_global_matches_unscoped_events_only(self):
        self.assertEqual(self.keys(vrf="Global"), {"v4-global", "v4-global-label", "v6-global"})
        self.assertEqual(self.keys(vrf="global"), {"v4-global", "v4-global-label", "v6-global"})

    def test_vrf_named_and_rd_match(self):
        self.assertEqual(self.keys(vrf="BLUE"), {"v4-blue"})
        self.assertEqual(self.keys(vrf="blue"), {"v4-blue"})
        self.assertEqual(self.keys(vrf="65000:7"), {"rd-only"})

    def test_event_type_is_multi_valued(self):
        self.assertEqual(self.keys(event_type=["deleted"]), {"v4-blue"})
        self.assertEqual(self.keys(event_type=["deleted", "assigned"]), {"v4-blue", "v6-red"})
        bad = HistoricalIPEventFilterSet(query(event_type=["no-such-type"]), HistoricalIPEvent.objects.all())
        self.assertFalse(bad.is_valid())

    def test_source_by_slug_and_id(self):
        self.assertEqual(self.keys(source=["phpipam"]), {"v6-global", "v6-red", "rd-only"})
        self.assertEqual(self.keys(source_id=[self.csv.pk]), {"v4-global", "v4-global-label", "v4-blue"})
        self.assertEqual(self.keys(source=["csv-one", "phpipam"]), set(self.rows))

    def test_import_job_filter(self):
        self.assertEqual(self.keys(import_job_id=[self.job.pk]), {"v4-global", "v4-global-label", "v4-blue"})

    def test_timestamp_range_is_inclusive(self):
        self.assertEqual(
            self.keys(timestamp_after=at(2).isoformat(), timestamp_before=at(4).isoformat()),
            {"v4-global-label", "v4-blue", "v6-global"},
        )
        self.assertEqual(self.keys(timestamp_after=at(6).isoformat()), {"rd-only"})
        self.assertEqual(self.keys(timestamp_before=at(1).isoformat()), {"v4-global"})

    def test_exact_field_filters(self):
        self.assertEqual(self.keys(hostname="web-01"), {"v4-global"})
        self.assertEqual(self.keys(prefix_length=24), {"v4-global"})
        self.assertEqual(self.keys(source_username="alice"), {"rd-only"})
        self.assertEqual(self.keys(vrf_name="RED"), {"v6-red"})

    def test_filters_combine_with_and(self):
        self.assertEqual(self.keys(ip_address="192.0.2.10", event_type=["created", "updated"]),
                         {"v4-global", "v4-global-label"})
        self.assertEqual(self.keys(ip_address="192.0.2.10", source=["phpipam"]), set())

    def test_search_covers_text_fields_and_ip(self):
        self.assertEqual(self.keys(q="web-01"), {"v4-global"})
        self.assertEqual(self.keys(q="RACK-9"), {"v4-global-label"})
        self.assertEqual(self.keys(q="decommissioned"), {"v4-blue"})
        self.assertEqual(self.keys(q="v6.example"), {"v6-global"})
        self.assertEqual(self.keys(q="00:00:5e"), {"v6-red"})
        self.assertEqual(self.keys(q="alice"), {"rd-only"})
        self.assertEqual(self.keys(q="2001:0db8:0::1"), {"v6-global", "v6-red"})
        self.assertEqual(self.keys(q="   "), set(self.rows))
        self.assertEqual(self.keys(q="zzz-nothing"), set())


class JobFilterSetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = ImportSource.objects.create(name="Source A", slug="source-a", source_type="generic_csv")
        cls.b = ImportSource.objects.create(name="Source B", slug="source-b", source_type="generic_json")
        cls.jobs = {
            "done": ImportJob.objects.create(
                source=cls.a, status="completed", filename="alpha.csv", file_hash="abcdef" + "0" * 58
            ),
            "failed": ImportJob.objects.create(source=cls.a, status="failed", filename="beta.csv", file_hash="1" * 64),
            "rolled": ImportJob.objects.create(
                source=cls.b, status="rolled_back", filename="gamma.json", import_mode="inventory_history"
            ),
        }

    def keys(self, **params):
        qs = ImportJobFilterSet(query(**params), ImportJob.objects.all()).qs
        by_pk = {j.pk: k for k, j in self.jobs.items()}
        return {by_pk[pk] for pk in qs.values_list("pk", flat=True)}

    def test_status_is_multi_valued(self):
        self.assertEqual(self.keys(status=["failed"]), {"failed"})
        self.assertEqual(self.keys(status=["failed", "rolled_back"]), {"failed", "rolled"})
        self.assertFalse(ImportJobFilterSet(query(status=["bogus"]), ImportJob.objects.all()).is_valid())

    def test_source_by_slug_and_id(self):
        self.assertEqual(self.keys(source=["source-b"]), {"rolled"})
        self.assertEqual(self.keys(source_id=[self.a.pk]), {"done", "failed"})

    def test_import_mode_and_filename(self):
        self.assertEqual(self.keys(import_mode="inventory_history"), {"rolled"})
        self.assertEqual(self.keys(filename="beta.csv"), {"failed"})

    def test_search_by_filename_hash_prefix_and_source_name(self):
        self.assertEqual(self.keys(q="alpha"), {"done"})
        self.assertEqual(self.keys(q="abcdef"), {"done"})
        self.assertEqual(self.keys(q="cdef"), set())  # hashes match by prefix only
        self.assertEqual(self.keys(q="source b"), {"rolled"})
        self.assertEqual(self.keys(q=" "), set(self.jobs))


class SourceFilterSetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sources = {
            "csv": ImportSource.objects.create(
                name="Lab CSV", slug="lab-csv", source_type="generic_csv", source_priority=10,
                description="Weekly dump", source_timezone="UTC",
            ),
            "php": ImportSource.objects.create(
                name="phpIPAM prod", slug="phpipam-prod", source_type="phpipam", enabled=False, source_priority=50,
            ),
            "exp": ImportSource.objects.create(
                name="Old NetBox", slug="old-netbox", source_type="netbox_export", source_priority=50,
            ),
        }

    def keys(self, **params):
        qs = ImportSourceFilterSet(query(**params), ImportSource.objects.all()).qs
        by_pk = {s.pk: k for k, s in self.sources.items()}
        return {by_pk[pk] for pk in qs.values_list("pk", flat=True)}

    def test_source_type_is_multi_valued(self):
        self.assertEqual(self.keys(source_type=["phpipam"]), {"php"})
        self.assertEqual(self.keys(source_type=["phpipam", "netbox_export"]), {"php", "exp"})
        legacy = ImportSourceFilterSet(query(source_type=["generic_sql"]), ImportSource.objects.all())
        self.assertFalse(legacy.is_valid())  # the legacy value is no longer a choice

    def test_enabled_priority_slug_and_timezone(self):
        self.assertEqual(self.keys(enabled="false"), {"php"})
        self.assertEqual(self.keys(enabled="true"), {"csv", "exp"})
        self.assertEqual(self.keys(source_priority=50), {"php", "exp"})
        self.assertEqual(self.keys(slug="lab-csv"), {"csv"})
        self.assertEqual(self.keys(source_timezone="UTC"), {"csv"})

    def test_search_name_slug_and_description(self):
        self.assertEqual(self.keys(q="lab"), {"csv"})
        self.assertEqual(self.keys(q="PROD"), {"php"})
        self.assertEqual(self.keys(q="weekly"), {"csv"})
        self.assertEqual(self.keys(q="old-net"), {"exp"})
        self.assertEqual(self.keys(q=" "), set(self.sources))
