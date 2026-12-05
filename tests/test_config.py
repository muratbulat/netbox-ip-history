"""Plugin configuration and background-job behaviour (job runner exercised without RQ)."""

from unittest import mock

from core.models import ObjectChange
from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from ipam.models import IPAddress

from netbox_ip_history import signals
from netbox_ip_history.choices import ImportStatusChoices
from netbox_ip_history.jobs import ImportHistoryJobRunner
from netbox_ip_history.models import HistoricalIPEvent, ImportJob, ImportSource

from .helpers import make_source
from .qa_helpers import plugin_config, tracked

CSV = (
    b"timestamp,ip,event_type,vrf\n"
    b"2026-01-01T00:00:00+00:00,192.0.2.130,created,\n"
    b"2026-01-02T00:00:00+00:00,2001:db8::130,created,BLUE\n"
)
SEMICOLON = b"timestamp;ip;event_type\n2026-01-01T00:00:00+00:00;192.0.2.131;created\n"
JSON = (
    b'[{"timestamp": "2026-01-01T00:00:00+00:00", "ip": "192.0.2.132", "event_type": "created"}]'
)


class DefaultSettingsTests(TestCase):
    def test_documented_defaults(self):
        config = apps.get_app_config("netbox_ip_history")
        self.assertEqual(
            set(config.default_settings),
            {
                "enable_global_search", "enable_native_event_tracking", "backfill_on_migrate",
                "background_import_threshold", "max_upload_size", "identity_custom_fields",
                "observation_interval",
            },
        )
        self.assertIs(config.default_settings["enable_native_event_tracking"], True)
        self.assertIs(config.default_settings["backfill_on_migrate"], True)
        self.assertEqual(config.default_settings["identity_custom_fields"], {})
        self.assertEqual(config.default_settings["observation_interval"], 0)
        defaults = config.default_settings
        self.assertLess(defaults["background_import_threshold"], defaults["max_upload_size"])


class NativeTrackingSettingTests(TestCase):
    @override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))
    def test_off_records_no_events_but_core_changelog_is_untouched(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.133/24"))
        tracked(ip.delete)
        self.assertEqual(ObjectChange.objects.filter(changed_object_type__model="ipaddress").count(), 2)
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.assertFalse(ImportSource.objects.filter(slug="netbox").exists())

    def test_changes_made_while_off_are_recovered_by_backfill_once_on(self):
        with override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False)):
            tracked(lambda: IPAddress.objects.create(address="192.0.2.134/24"))
            tracked(lambda: IPAddress.objects.create(address="2001:db8::134/64"))
        self.assertFalse(HistoricalIPEvent.objects.exists())

        tracked(lambda: IPAddress.objects.create(address="192.0.2.135/24"))  # tracking back on
        self.assertEqual(HistoricalIPEvent.objects.count(), 1)
        self.assertEqual(signals.backfill_native_events(), 2)
        self.assertEqual(
            set(HistoricalIPEvent.objects.values_list("ip_address", flat=True)),
            {"192.0.2.134", "2001:db8::134", "192.0.2.135"},
        )

    def test_recording_failure_never_breaks_the_change_being_logged(self):
        with (
            mock.patch.object(signals, "record_object_changes", side_effect=RuntimeError("boom")),
            self.assertLogs("netbox.plugins.netbox_ip_history", level="WARNING") as logs,
        ):
            ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.136/24"))
        self.assertTrue(IPAddress.objects.filter(pk=ip.pk).exists())
        self.assertEqual(ObjectChange.objects.filter(changed_object_id=ip.pk).count(), 1)
        self.assertIn("Failed to record ObjectChange", logs.output[0])
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.assertEqual(signals.backfill_native_events(), 1)  # and the next backfill repairs it


class JobRunnerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="job-operator")
        self.source = make_source("job-src", source_timezone="UTC")

    def pending(self, source=None):
        return ImportJob.objects.create(source=source or self.source, status=ImportStatusChoices.PENDING)

    def enqueue(self, job, **kwargs):
        return ImportHistoryJobRunner.enqueue(instance=job, user=self.user, immediate=True, **kwargs)

    def test_csv_with_vrf_and_both_address_families(self):
        job = self.pending()
        core_job = self.enqueue(job, data=CSV, format="csv")
        job.refresh_from_db()
        self.assertEqual(job.status, ImportStatusChoices.COMPLETED)
        self.assertEqual((job.total_records, job.created_records, job.error_records), (2, 2, 0))
        self.assertEqual(
            dict(HistoricalIPEvent.objects.filter(import_job=job).values_list("ip_address", "vrf_name")),
            {"192.0.2.130": "", "2001:db8::130": "BLUE"},
        )
        self.assertIsNotNone(job.completed)
        core_job.refresh_from_db()
        self.assertEqual(core_job.status, "completed")
        self.assertEqual(core_job.data["created"], 2)

    def test_custom_delimiter_and_json_format(self):
        job = self.pending()
        self.enqueue(job, data=SEMICOLON, format="csv", delimiter=";")
        job.refresh_from_db()
        self.assertEqual(job.created_records, 1)
        json_source = make_source("json-src", source_type="generic_json", source_timezone="UTC")
        json_job = self.pending(json_source)
        self.enqueue(json_job, data=JSON, format="json")
        json_job.refresh_from_db()
        self.assertEqual((json_job.status, json_job.created_records), (ImportStatusChoices.COMPLETED, 1))

    def test_running_the_same_data_again_creates_nothing_and_warns(self):
        self.enqueue(self.pending(), data=CSV, format="csv")
        second = self.pending()
        self.enqueue(second, data=CSV, format="csv")
        second.refresh_from_db()
        self.assertEqual((second.created_records, second.duplicate_records), (0, 2))
        self.assertEqual(HistoricalIPEvent.objects.count(), 2)

    def test_non_pending_jobs_are_skipped(self):
        for status in (
            ImportStatusChoices.COMPLETED, ImportStatusChoices.RUNNING, ImportStatusChoices.FAILED,
            ImportStatusChoices.ROLLED_BACK,
        ):
            with self.subTest(status=status):
                job = ImportJob.objects.create(source=self.source, status=status)
                self.enqueue(job, data=CSV, format="csv")
                job.refresh_from_db()
                self.assertEqual(job.status, status)
                self.assertEqual(job.created_records, 0)
        self.assertFalse(HistoricalIPEvent.objects.exists())

    def test_a_runtime_failure_is_recorded_on_the_import_job(self):
        job = self.pending()
        with mock.patch.object(HistoricalIPEvent.objects, "bulk_create", side_effect=RuntimeError("disk full")):
            core_job = self.enqueue(job, data=CSV, format="csv")
        job.refresh_from_db()
        self.assertEqual(job.status, ImportStatusChoices.FAILED)
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.assertTrue(any("disk full" in str(e.get("error")) for e in job.error_details))
        core_job.refresh_from_db()
        self.assertEqual(core_job.status, "errored")

    def test_row_errors_do_not_fail_the_job(self):
        data = CSV + b"2026-01-03T00:00:00+00:00,not-an-ip,created,\n"
        job = self.pending()
        self.enqueue(job, data=data, format="csv")
        job.refresh_from_db()
        self.assertEqual((job.status, job.created_records, job.error_records), (ImportStatusChoices.COMPLETED, 2, 1))
