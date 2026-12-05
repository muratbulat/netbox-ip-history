"""IP history integrity across imports, rollback, address families, VRFs and native tracking."""

import unittest

from django.test import TestCase
from ipam.models import VRF, IPAddress

from netbox_ip_history.choices import EventTypeChoices, ImportStatusChoices
from netbox_ip_history.models import HistoricalIPEvent, ImportJob
from netbox_ip_history.services.import_service import build_importer, rollback_job, run_import
from netbox_ip_history.services.timeline import get_timeline

from .helpers import ip_change, make_source
from .qa_helpers import run_csv, tracked

MIXED = (
    b"ip,timestamp,event_type,hostname,vrf\n"
    b"192.0.2.10/24,2026-01-01T10:00:00+00:00,created,web-01,\n"
    b"192.0.2.10/24,2026-01-02T10:00:00+00:00,updated,web-01,BLUE\n"
    b"2001:0DB8:0:0:0:0:0:20,2026-01-03T10:00:00+00:00,created,web-v6,\n"
    b"2001:db8::20,2026-01-04T10:00:00+00:00,deleted,web-v6,Global\n"
)
OTHER = b"ip,timestamp,event_type,hostname\n198.51.100.7,2026-02-01T10:00:00+00:00,created,other-01\n"


class ImportIdempotencyTests(TestCase):
    def setUp(self):
        self.source = make_source("integrity", source_timezone="UTC")

    def test_same_file_twice_creates_no_new_events(self):
        first, job1 = run_csv(MIXED, self.source)
        before = set(HistoricalIPEvent.objects.values_list("pk", "fingerprint"))
        second, job2 = run_csv(MIXED, self.source)

        self.assertEqual((first.created, first.duplicates, first.error_count), (4, 0, 0))
        self.assertEqual((second.created, second.duplicates, second.error_count), (0, 4, 0))
        self.assertEqual(set(HistoricalIPEvent.objects.values_list("pk", "fingerprint")), before)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job2).count(), 0)
        self.assertEqual((job2.created_records, job2.duplicate_records), (0, 4))
        self.assertEqual(ImportJob.objects.count(), 2)
        self.assertTrue(any("already" in w.lower() or "previous" in w.lower() for w in second.warnings))

    def test_same_file_in_two_sources_is_not_deduplicated_across_sources(self):
        other = make_source("integrity-two", source_timezone="UTC")
        run_csv(MIXED, self.source)
        result, _ = run_csv(MIXED, other)
        self.assertEqual((result.created, result.duplicates), (4, 0))
        self.assertEqual(HistoricalIPEvent.objects.count(), 8)

    def test_overlapping_file_only_adds_new_rows(self):
        run_csv(MIXED, self.source)
        extra = MIXED + b"192.0.2.10/24,2026-01-05T10:00:00+00:00,updated,web-02,\n"
        result, _ = run_csv(extra, self.source)
        self.assertEqual((result.created, result.duplicates), (1, 4))

    def test_dry_run_after_import_reports_duplicates_and_persists_nothing(self):
        run_csv(MIXED, self.source)
        count = HistoricalIPEvent.objects.count()
        jobs = ImportJob.objects.count()
        result, job = run_import(self.source, build_importer(self.source, MIXED), dry_run=True)
        self.assertIsNone(job)
        self.assertEqual((result.created, result.duplicates), (0, 4))
        self.assertEqual((HistoricalIPEvent.objects.count(), ImportJob.objects.count()), (count, jobs))

    def test_in_file_duplicate_rows_are_counted_once(self):
        data = OTHER + OTHER.split(b"\n", 1)[1]
        result, _ = run_csv(data, self.source)
        self.assertEqual((result.created, result.duplicates), (1, 1))


class RollbackIntegrityTests(TestCase):
    def setUp(self):
        self.source = make_source("rollback", source_timezone="UTC")
        ip_change("203.0.113.5/24")  # a native event that no import rollback may touch

    def test_rollback_removes_exactly_the_jobs_events(self):
        _, job1 = run_csv(MIXED, self.source)
        _, job2 = run_csv(OTHER, self.source)
        native = set(HistoricalIPEvent.objects.filter(import_job=None).values_list("pk", flat=True))

        deleted = rollback_job(job1)

        self.assertEqual(deleted, 4)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job1).count(), 0)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job2).count(), 1)
        self.assertEqual(set(HistoricalIPEvent.objects.filter(import_job=None).values_list("pk", flat=True)), native)
        job1.refresh_from_db()
        self.assertEqual(job1.status, ImportStatusChoices.ROLLED_BACK)
        self.assertEqual(job1.summary["rolled_back_events"], 4)

    def test_rollback_keeps_the_job_record(self):
        _, job = run_csv(MIXED, self.source)
        rollback_job(job)
        self.assertTrue(ImportJob.objects.filter(pk=job.pk).exists())

    def test_reimport_after_rollback_recreates_the_events(self):
        _, job = run_csv(MIXED, self.source)
        rollback_job(job)
        result, _ = run_csv(MIXED, self.source)
        self.assertEqual((result.created, result.duplicates), (4, 0))

    def test_rollback_of_a_job_whose_events_were_all_duplicates_deletes_nothing(self):
        _, job1 = run_csv(MIXED, self.source)
        _, job2 = run_csv(MIXED, self.source)
        self.assertEqual(rollback_job(job2), 0)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job1).count(), 4)

    def test_rollback_twice_is_harmless(self):
        _, job = run_csv(MIXED, self.source)
        rollback_job(job)
        self.assertEqual(rollback_job(job), 0)

    def test_rollback_is_atomic_when_deletion_fails(self):
        from unittest import mock

        _, job = run_csv(MIXED, self.source)
        with (
            mock.patch("django.db.models.query.QuerySet.delete", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            rollback_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportStatusChoices.COMPLETED)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job).count(), 4)


class AddressFamilyAndVrfTests(TestCase):
    def setUp(self):
        self.source = make_source("families", source_timezone="UTC")
        run_csv(MIXED, self.source)

    def test_ipv4_and_ipv6_are_stored_canonically(self):
        self.assertEqual(
            sorted(set(HistoricalIPEvent.objects.values_list("ip_address", flat=True))),
            ["192.0.2.10", "2001:db8::20"],
        )
        self.assertEqual(
            set(HistoricalIPEvent.objects.filter(ip_address="192.0.2.10").values_list("prefix_length", flat=True)),
            {24},
        )
        self.assertEqual(
            set(HistoricalIPEvent.objects.filter(ip_address="2001:db8::20").values_list("prefix_length", flat=True)),
            {None},
        )

    def test_ipv6_spellings_are_one_history(self):
        for spelling in ("2001:db8::20", "2001:0DB8:0000:0000:0000:0000:0000:0020", "2001:db8:0::20"):
            with self.subTest(spelling=spelling):
                self.assertEqual(len(get_timeline(spelling)), 2)

    def test_global_and_named_vrf_are_separate_scopes(self):
        self.assertEqual(len(get_timeline("192.0.2.10")), 2)
        global_only = get_timeline("192.0.2.10", vrf="Global")
        blue_only = get_timeline("192.0.2.10", vrf="BLUE")
        self.assertEqual([e["event_type"] for e in global_only], ["created"])
        self.assertEqual([e["event_type"] for e in blue_only], ["updated"])

    def test_global_label_is_folded_to_the_unscoped_table(self):
        self.assertEqual(HistoricalIPEvent.objects.filter(ip_address="2001:db8::20", vrf_name="").count(), 2)
        self.assertEqual(HistoricalIPEvent.objects.filter(vrf_name="Global").count(), 0)

    def test_same_row_in_two_vrfs_is_two_events(self):
        data = (
            b"ip,timestamp,event_type,vrf\n"
            b"198.51.100.1,2026-03-01T00:00:00+00:00,created,RED\n"
            b"198.51.100.1,2026-03-01T00:00:00+00:00,created,BLUE\n"
            b"198.51.100.1,2026-03-01T00:00:00+00:00,created,\n"
        )
        result, _ = run_csv(data, self.source)
        self.assertEqual((result.created, result.duplicates), (3, 0))


class NativeTrackingIntegrityTests(TestCase):
    def events(self, ip):
        return list(HistoricalIPEvent.objects.filter(ip_address=ip).order_by("timestamp", "pk"))

    def test_ipv4_create_update_delete(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.80/24", dns_name="a.example.com"))

        def update():
            ip.snapshot()
            ip.dns_name = "b.example.com"
            ip.save()

        tracked(update)
        tracked(ip.delete)

        events = self.events("192.0.2.80")
        self.assertEqual(
            [e.event_type for e in events],
            [EventTypeChoices.CREATED, EventTypeChoices.DNS_CHANGED, EventTypeChoices.DELETED],
        )
        self.assertTrue(all(e.related_netbox_ip_id is None for e in events))  # the address no longer exists
        self.assertEqual({e.prefix_length for e in events}, {24})
        self.assertTrue(all(e.source.slug == "netbox" and e.fingerprint.startswith("netbox-oc-") for e in events))
        self.assertEqual(HistoricalIPEvent.objects.filter(source__slug="netbox").count(), 3)

    def test_ipv6_create_and_status_change(self):
        ip = tracked(lambda: IPAddress.objects.create(address="2001:db8::80/64", status="active"))

        def deprecate():
            ip.snapshot()
            ip.status = "deprecated"
            ip.save()

        tracked(deprecate)
        events = self.events("2001:db8::80")
        self.assertEqual([e.event_type for e in events], [EventTypeChoices.CREATED, EventTypeChoices.STATUS_CHANGED])
        self.assertEqual(events[1].status, "deprecated")
        self.assertEqual({e.prefix_length for e in events}, {64})

    def test_global_and_vrf_addresses_with_the_same_text_stay_separate(self):
        vrf = VRF.objects.create(name="BLUE")
        tracked(lambda: IPAddress.objects.create(address="198.51.100.80/24"))
        tracked(lambda: IPAddress.objects.create(address="198.51.100.80/24", vrf=vrf))
        events = self.events("198.51.100.80")
        self.assertEqual(sorted(e.vrf_name for e in events), ["", "BLUE"])
        self.assertEqual(len({e.related_netbox_ip_id for e in events}), 2)
        self.assertEqual([e["vrf"] for e in get_timeline("198.51.100.80", vrf="Global")], ["Global"])

    def test_deleting_one_of_two_same_text_addresses_keeps_the_other_linked(self):
        vrf = VRF.objects.create(name="RED")
        keep = tracked(lambda: IPAddress.objects.create(address="198.51.100.81/24"))
        drop = tracked(lambda: IPAddress.objects.create(address="198.51.100.81/24", vrf=vrf))
        tracked(drop.delete)
        by_scope = {(e.vrf_name, e.event_type): e for e in self.events("198.51.100.81")}
        self.assertEqual(by_scope[("", EventTypeChoices.CREATED)].related_netbox_ip_id, keep.pk)
        self.assertIsNone(by_scope[("RED", EventTypeChoices.DELETED)].related_netbox_ip)

    def test_event_is_attributed_to_the_acting_user(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.81/24"), username="alice")
        self.assertEqual(self.events("192.0.2.81")[0].source_username, "alice")

    def test_untracked_changes_produce_no_history(self):
        IPAddress.objects.create(address="192.0.2.82/24")  # no request context: nothing is change-logged
        self.assertFalse(HistoricalIPEvent.objects.exists())


class KnownDefectTests(TestCase):
    """
    Behaviour the baseline review (docs/development/BASELINE_REPORT.md section 3) lists as defects.
    Each test states the correct contract and is an expected failure on the current code; when
    the defect is fixed the test starts passing and the decorator must be removed.
    """

    def test_D3_renaming_a_source_slug_keeps_reimports_idempotent(self):
        source = make_source("before-rename", source_timezone="UTC")
        run_csv(OTHER, source)
        source.slug = "after-rename"
        source.save()
        result, _ = run_csv(OTHER, source)
        self.assertEqual((result.created, result.duplicates), (0, 1))

    @unittest.expectedFailure  # Defect D10, backlog P1-07 (docs/development/BACKLOG.md)
    def test_D10_rollback_of_a_running_job_is_refused(self):
        source = make_source("running", source_timezone="UTC")
        job = ImportJob.objects.create(source=source, status=ImportStatusChoices.RUNNING)
        with self.assertRaises(Exception):  # noqa: B017 - any refusal satisfies the contract
            rollback_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportStatusChoices.RUNNING)

    @unittest.expectedFailure  # Defect D11, backlog P3-01 (docs/development/BACKLOG.md)
    def test_D11_ipv6_scope_ids_are_rejected_as_invalid_addresses(self):
        from netbox_ip_history.services.normalize import RecordError, normalize_ip

        with self.assertRaises(RecordError):
            normalize_ip("fe80::1%eth0")
