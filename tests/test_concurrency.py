"""Overlapping imports into one source must both succeed without duplicating or losing events."""

import threading
import time
from unittest import mock

from django.db import connection, connections
from django.test import TransactionTestCase

from netbox_ip_history.choices import ImportStatusChoices
from netbox_ip_history.models import HistoricalIPEvent, ImportJob
from netbox_ip_history.services import import_service
from netbox_ip_history.services.import_service import build_importer, run_import

from .helpers import make_source

HEADER = b"ip,timestamp,event_type,hostname\n"
FIRST = HEADER + b"".join(
    b"192.0.2.%d,2026-01-01T10:00:00+00:00,created,host-%d\n" % (n, n) for n in range(1, 6)
)
# Overlaps FIRST on .4 and .5, adds .6 to .8.
SECOND = HEADER + b"".join(
    b"192.0.2.%d,2026-01-01T10:00:00+00:00,created,host-%d\n" % (n, n) for n in range(4, 9)
)


class ConcurrentImportTests(TransactionTestCase):
    def setUp(self):
        self.source = make_source("concurrent", source_timezone="UTC")

    def lock_waiters(self):
        """Backends of this test database blocked on a heavyweight lock."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
            return cursor.fetchone()[0]

    def test_overlapping_imports_both_succeed(self):
        first_inserted = threading.Event()
        release_first = threading.Event()
        results, errors = {}, {}
        original_check = import_service._check_add_constraints

        def held_check(job, user):
            # The first import pauses after inserting its events, before committing.
            if threading.current_thread().name == "first":
                first_inserted.set()
                release_first.wait(20)
            return original_check(job, user)

        def run(name, data):
            try:
                source = type(self.source).objects.get(pk=self.source.pk)
                results[name] = run_import(source, build_importer(source, data), data=data)
            except Exception as exc:  # noqa: BLE001 - reported by the assertions below
                errors[name] = exc
            finally:
                connections.close_all()

        with mock.patch.object(import_service, "_check_add_constraints", held_check):
            first = threading.Thread(target=run, args=("first", FIRST), name="first")
            first.start()
            self.assertTrue(first_inserted.wait(20))
            second = threading.Thread(target=run, args=("second", SECOND), name="second")
            second.start()
            deadline = time.monotonic() + 20
            while self.lock_waiters() == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreater(self.lock_waiters(), 0, "the second import should wait for the first")
            release_first.set()
            first.join(30)
            second.join(30)

        self.assertEqual(errors, {})
        (r1, job1), (r2, job2) = results["first"], results["second"]
        self.assertEqual((r1.total, r1.created, r1.duplicates), (5, 5, 0))
        self.assertEqual((r2.total, r2.created, r2.duplicates), (5, 3, 2))
        for job in (job1, job2):
            job.refresh_from_db()
            self.assertEqual(job.status, ImportStatusChoices.COMPLETED)
        self.assertEqual((job2.created_records, job2.duplicate_records), (3, 2))
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job1).count(), 5)
        self.assertEqual(HistoricalIPEvent.objects.filter(import_job=job2).count(), 3)
        self.assertEqual(
            sorted(HistoricalIPEvent.objects.values_list("ip_address", flat=True)),
            sorted(f"192.0.2.{n}" for n in range(1, 9)),
        )

    def test_failed_import_rolls_back_and_releases_the_lock(self):
        with (
            mock.patch.object(import_service, "_check_add_constraints", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            run_import(self.source, build_importer(self.source, FIRST), data=FIRST)
        self.assertFalse(HistoricalIPEvent.objects.exists())
        result, job = run_import(self.source, build_importer(self.source, FIRST), data=FIRST)
        self.assertEqual((result.created, result.duplicates), (5, 0))
        self.assertEqual(ImportJob.objects.filter(status=ImportStatusChoices.FAILED).count(), 1)

    def test_lock_key_is_stable_and_derived_from_the_source_pk(self):
        self.assertEqual(import_service.source_lock_key(self.source), (import_service.IMPORT_LOCK_NAMESPACE,
                                                                       self.source.pk))
        self.assertIsInstance(import_service.IMPORT_LOCK_NAMESPACE, int)
