"""Cross-component tests of the post_migrate backfill (signals.backfill_after_migrate / backfill_native_events)."""

import io
from unittest import mock

from core.models import ObjectChange
from django.apps import apps
from django.db.models.signals import post_migrate
from django.test import TestCase, override_settings
from ipam.models import VRF, IPAddress

from netbox_ip_history import signals
from netbox_ip_history.choices import EventTypeChoices, SourceTypeChoices
from netbox_ip_history.models import HistoricalIPEvent, ImportSource

from .helpers import ip_change
from .qa_helpers import plugin_config, tracked


class BackfillBase(TestCase):
    def send_migrate(self, stdout=None, verbosity=0, sender=None, **kwargs):
        sender = sender or apps.get_app_config("netbox_ip_history")
        with self.captureOnCommitCallbacks(execute=True):
            post_migrate.send(
                sender=sender, app_config=sender, using="default", apps=apps, verbosity=verbosity,
                interactive=False, plan=[], stdout=stdout, **kwargs,
            )

    def forget_history(self):
        """Simulate IP changes logged before the plugin was installed (or while tracking was off)."""
        HistoricalIPEvent.objects.all().delete()


class BackfillSettingsTests(BackfillBase):
    def setUp(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.110/24"))
        tracked(lambda: IPAddress.objects.create(address="2001:db8::110/64"))
        self.forget_history()

    def test_enabled_records_both_address_families(self):
        self.send_migrate()
        self.assertEqual(
            set(HistoricalIPEvent.objects.values_list("ip_address", flat=True)), {"192.0.2.110", "2001:db8::110"}
        )

    @override_settings(PLUGINS_CONFIG=plugin_config(backfill_on_migrate=False))
    def test_backfill_setting_off_records_nothing(self):
        self.send_migrate()
        self.assertFalse(HistoricalIPEvent.objects.exists())

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))
    def test_tracking_off_wins_over_backfill_on(self):
        self.send_migrate()
        self.assertFalse(HistoricalIPEvent.objects.exists())

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False, backfill_on_migrate=False))
    def test_both_off_records_nothing(self):
        self.send_migrate()
        self.assertFalse(HistoricalIPEvent.objects.exists())

    def test_setting_can_be_flipped_back_on_and_catches_up(self):
        with override_settings(PLUGINS_CONFIG=plugin_config(backfill_on_migrate=False)):
            self.send_migrate()
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.send_migrate()
        self.assertEqual(HistoricalIPEvent.objects.count(), 2)


class BackfillIdempotencyTests(BackfillBase):
    def test_repeated_migrate_signals_do_not_duplicate_or_rewrite(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.111/24"))
        self.forget_history()
        self.send_migrate()
        first = {e.pk: e.last_updated for e in HistoricalIPEvent.objects.all()}
        self.assertEqual(len(first), 1)

        self.send_migrate()
        self.send_migrate()

        self.assertEqual({e.pk: e.last_updated for e in HistoricalIPEvent.objects.all()}, first)

    def test_already_recorded_changes_are_skipped_but_new_ones_are_added(self):
        keep = ip_change("192.0.2.112/24", object_id=501)
        kept_pk = HistoricalIPEvent.objects.get(source_record_id=str(keep.pk)).pk
        late = ObjectChange.objects.create(
            changed_object_type=keep.changed_object_type, changed_object_id=502, action="create",
            object_repr="192.0.2.113/24", postchange_data={"address": "192.0.2.113/24"}, user_name="admin",
            request_id=keep.request_id,
        )
        # Simulate a change logged while the receiver was off.
        HistoricalIPEvent.objects.filter(source_record_id=str(late.pk)).delete()

        self.assertEqual(signals.backfill_native_events(), 1)

        self.assertEqual(HistoricalIPEvent.objects.get(source_record_id=str(keep.pk)).pk, kept_pk)
        self.assertEqual(HistoricalIPEvent.objects.filter(source_record_id=str(late.pk)).count(), 1)
        self.assertEqual(signals.backfill_native_events(), 0)

    def test_non_ip_object_changes_are_ignored(self):
        from tenancy.models import Tenant

        tracked(lambda: Tenant.objects.create(name="Tenant 1", slug="tenant-1"))
        self.assertTrue(ObjectChange.objects.exists())
        self.send_migrate()
        self.assertFalse(HistoricalIPEvent.objects.exists())

    def test_native_source_is_created_lazily_only_when_needed(self):
        ImportSource.objects.filter(slug="netbox").delete()
        self.send_migrate()
        self.assertFalse(ImportSource.objects.filter(slug="netbox").exists())
        ip_change("192.0.2.114/24")
        HistoricalIPEvent.objects.all().delete()
        ImportSource.objects.filter(slug="netbox").delete()
        self.send_migrate()
        self.assertEqual(ImportSource.objects.get(slug="netbox").source_type, SourceTypeChoices.NETBOX)

    def test_imported_events_with_numeric_record_ids_are_not_mistaken_for_native(self):
        change = ip_change("192.0.2.115/24", object_id=515)
        self.forget_history()
        other = ImportSource.objects.create(name="csv", slug="csv", source_type="generic_csv")
        HistoricalIPEvent.objects.create(
            source=other, ip_address="192.0.2.115", timestamp=change.time, event_type="created",
            source_record_id=str(change.pk), fingerprint="imported-collision",
        )
        self.send_migrate()
        self.assertTrue(
            HistoricalIPEvent.objects.filter(source__slug="netbox", source_record_id=str(change.pk)).exists()
        )


class BackfillContentTests(BackfillBase):
    def test_vrf_deleted_and_live_addresses_are_described(self):
        vrf = VRF.objects.create(name="BLUE", rd="65000:1")
        live = tracked(lambda: IPAddress.objects.create(address="198.51.100.20/24", vrf=vrf))
        gone = tracked(lambda: IPAddress.objects.create(address="198.51.100.21/24"))
        tracked(gone.delete)
        self.forget_history()

        self.send_migrate()

        events = HistoricalIPEvent.objects.filter(ip_address__startswith="198.51.100.")
        self.assertEqual(events.count(), 3)
        created = events.get(ip_address="198.51.100.20")
        self.assertEqual((created.vrf_name, created.event_type), ("BLUE", EventTypeChoices.CREATED))
        self.assertEqual(created.related_netbox_ip_id, live.pk)
        deleted = events.get(event_type=EventTypeChoices.DELETED)
        self.assertIsNone(deleted.related_netbox_ip)
        self.assertEqual(deleted.ip_address, "198.51.100.21")
        self.assertEqual(deleted.fingerprint, f"netbox-oc-{deleted.source_record_id}")

    def test_summary_is_written_when_verbose(self):
        ip_change("192.0.2.116/24")
        self.forget_history()
        out = io.StringIO()
        self.send_migrate(stdout=out, verbosity=1)
        self.assertIn("recorded 1 existing NetBox IP change", out.getvalue())

    def test_no_summary_when_quiet_or_nothing_to_record(self):
        out = io.StringIO()
        self.send_migrate(stdout=out, verbosity=1)
        ip_change("192.0.2.117/24")
        self.forget_history()
        self.send_migrate(stdout=out, verbosity=0)
        self.assertEqual(out.getvalue(), "")

    def test_failure_is_logged_and_never_raised(self):
        with (
            mock.patch.object(signals, "backfill_native_events", side_effect=RuntimeError("boom")),
            self.assertLogs("netbox.plugins.netbox_ip_history", level="WARNING") as logs,
        ):
            self.send_migrate()
        self.assertIn("Backfilling native IP history after migrate failed", logs.output[0])

    def test_backfill_does_not_write_changelog_entries(self):
        ip_change("192.0.2.118/24")
        self.forget_history()
        before = ObjectChange.objects.count()
        self.send_migrate()
        self.assertEqual(ObjectChange.objects.count(), before)
