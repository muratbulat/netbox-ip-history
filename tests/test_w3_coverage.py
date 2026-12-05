"""
Wave 3 (Phase 5, OP-11): coverage indicators for one address and for the whole system.

Every count comes from restricted querysets. Synthetic data only (RFC 5737 addresses).
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from ipam.models import VRF, IPAddress
from virtualization.models import VirtualMachine, VMInterface

from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.services import coverage
from netbox_ip_history.services.coverage import ip_coverage, system_health
from netbox_ip_history.services.observe import observe_inventory
from netbox_ip_history.signals import get_native_source

from .helpers import make_source
from .qa_helpers import GrantMixin, plugin_config, tracked

TRACKING_OFF = override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))


def edit(obj, **changes):
    def run():
        obj.snapshot()
        for key, value in changes.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


def imported_event(ip, source, minutes=0, undated=False, event_type="assigned", **fields):
    return HistoricalIPEvent.objects.create(
        ip_address=ip, event_type=event_type, source=source, timestamp=timezone.now() - timedelta(minutes=minutes),
        undated=undated, fingerprint=f"cov-{source.slug}-{ip}-{minutes}-{undated}", **fields,
    )


class SuperuserMixin:
    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_superuser(username="cov-admin")


@override_settings(CHANGELOG_RETENTION=90)
class IPCoverageTests(SuperuserMixin, TestCase):
    def test_recorded_creation_is_complete(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.10/24"))
        edit(ip, dns_name="host.example.net")
        result = ip_coverage("192.0.2.10", self.admin)
        self.assertTrue(result["native_tracking_enabled"])
        self.assertEqual(result["changelog_retention_days"], 90)
        self.assertIsNotNone(result["oldest_retained_change"])
        self.assertEqual(result["pending_changes"], 0)
        self.assertEqual(result["undated_count"], 0)
        self.assertFalse(result["observed_only"])
        self.assertFalse(result["possibly_incomplete"])
        self.assertLess(result["first_event"], result["last_event"])
        self.assertIsNone(result["last_observation"])
        self.assertNotIn("changelog_retention", result["warnings"])
        self.assertNotIn("pending_changes", result["warnings"])
        self.assertIn("no_observation", result["warnings"])
        self.assertIn("uncaptured_paths_possible", result["warnings"])

    def test_observed_only_history_warns_about_retention(self):
        IPAddress.objects.create(address="192.0.2.11/24")  # predates the retained changelog
        observe_inventory()
        result = ip_coverage("192.0.2.11", self.admin)
        self.assertTrue(result["observed_only"])
        self.assertTrue(result["possibly_incomplete"])
        self.assertIn("changelog_retention", result["warnings"])
        self.assertNotIn("no_observation", result["warnings"])
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.11")
        self.assertEqual(result["last_observation"], event.timestamp)
        self.assertEqual(result["first_event"], event.timestamp)

    @override_settings(CHANGELOG_RETENTION=0)
    def test_no_retention_warning_when_changelog_is_kept(self):
        IPAddress.objects.create(address="192.0.2.12/24")
        observe_inventory()
        result = ip_coverage("192.0.2.12", self.admin)
        self.assertNotIn("changelog_retention", result["warnings"])
        self.assertTrue(result["possibly_incomplete"])  # history still does not start with a creation

    def test_live_address_without_history_is_incomplete(self):
        IPAddress.objects.create(address="192.0.2.13/24")
        result = ip_coverage("192.0.2.13", self.admin)
        self.assertIsNone(result["first_event"])
        self.assertTrue(result["possibly_incomplete"])
        self.assertIn("changelog_retention", result["warnings"])
        self.assertIn("no_observation", result["warnings"])

    def test_unknown_address_is_not_incomplete(self):
        result = ip_coverage("192.0.2.99", self.admin)
        self.assertFalse(result["possibly_incomplete"])
        self.assertEqual(result["warnings"], ["no_observation", "uncaptured_paths_possible"])

    def test_invalid_address_raises_nothing(self):
        result = ip_coverage("not-an-ip", self.admin)
        self.assertIsNone(result["first_event"])

    def test_pending_changes_warning(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.14/24"))
        with TRACKING_OFF:
            edit(ip, dns_name="pending.example.net")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.140/24"))  # another address: not counted
        result = ip_coverage("192.0.2.14", self.admin)
        self.assertEqual(result["pending_changes"], 1)
        self.assertIn("pending_changes", result["warnings"])
        self.assertTrue(result["possibly_incomplete"])

    def test_tracking_disabled_warning(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.15/24"))
        with TRACKING_OFF:
            result = ip_coverage("192.0.2.15", self.admin)
        self.assertFalse(result["native_tracking_enabled"])
        self.assertIn("tracking_disabled", result["warnings"])
        self.assertTrue(result["possibly_incomplete"])

    def test_undated_events_are_counted_and_excluded_from_first_and_last(self):
        source = make_source("cov-csv", source_timezone="UTC")
        dated = imported_event("192.0.2.16", source, minutes=60, event_type="created")
        imported_event("192.0.2.16", source, minutes=0, undated=True)
        imported_event("192.0.2.16", source, minutes=120, undated=True)
        result = ip_coverage("192.0.2.16", self.admin)
        self.assertEqual(result["undated_count"], 2)
        self.assertIn("undated_events", result["warnings"])
        self.assertEqual((result["first_event"], result["last_event"]), (dated.timestamp, dated.timestamp))

    def test_scope_vrf_limits_events(self):
        vrf_a = VRF.objects.create(name="cov-a")
        vrf_b = VRF.objects.create(name="cov-b")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.17/24", vrf=vrf_a))
        IPAddress.objects.create(address="192.0.2.17/24", vrf=vrf_b)
        observe_inventory()
        self.assertFalse(ip_coverage("192.0.2.17", self.admin, scope_vrf=vrf_a)["observed_only"])
        self.assertTrue(ip_coverage("192.0.2.17", self.admin, scope_vrf=vrf_b)["observed_only"])
        self.assertFalse(ip_coverage("192.0.2.17", self.admin)["observed_only"])

    @override_settings(PLUGINS_CONFIG=plugin_config(observation_interval=60))
    def test_recent_scheduled_observation_clears_uncaptured_warning(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.18/24"))
        observe_inventory()  # unchanged: no event for this address, but the run is known (assets/events)
        vm = VirtualMachine.objects.create(name="vm-cov")
        IPAddress.objects.create(address="192.0.2.180/24", assigned_object=VMInterface.objects.create(
            virtual_machine=vm, name="eth0"))
        observe_inventory()
        result = ip_coverage("192.0.2.18", self.admin)
        self.assertNotIn("uncaptured_paths_possible", result["warnings"])
        self.assertNotIn("no_observation", result["warnings"])


class RestrictedCoverageTests(GrantMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username="cov-limited")
        self.visible = make_source("cov-visible", source_timezone="UTC")
        hidden = make_source("cov-hidden", source_timezone="UTC")
        self.event = imported_event("192.0.2.20", self.visible, minutes=30, event_type="created")
        imported_event("192.0.2.20", hidden, minutes=600, event_type="created")
        imported_event("192.0.2.20", hidden, minutes=5, undated=True)
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.20/24"))
        with TRACKING_OFF:
            edit(ip, dns_name="hidden.example.net")
        observe_inventory()

    def test_restricted_user_sees_no_counts_from_hidden_events_or_changes(self):
        self.grant("historicalipevent", ["view"], constraints={"source__slug": "cov-visible"})
        self.grant("historicalasset", ["view"], constraints={"name": "nothing"})
        result = ip_coverage("192.0.2.20", self.user)
        self.assertEqual((result["first_event"], result["last_event"]), (self.event.timestamp, self.event.timestamp))
        self.assertEqual(result["undated_count"], 0)
        self.assertEqual(result["pending_changes"], 0)  # no core.view_objectchange
        self.assertIsNone(result["oldest_retained_change"])
        self.assertIsNone(result["last_observation"])
        self.assertNotIn("pending_changes", result["warnings"])
        self.assertNotIn("undated_events", result["warnings"])

        health = system_health(self.user)
        self.assertEqual(health["pending_native"], 0)
        self.assertEqual(health["asset_count"], 0)
        self.assertIsNone(health["last_observation_run"])

    def test_user_without_any_permission_sees_nothing(self):
        result = ip_coverage("192.0.2.20", self.user)
        self.assertIsNone(result["first_event"])
        self.assertFalse(result["observed_only"])
        self.assertEqual(result["undated_count"], 0)

    def test_changelog_permission_reveals_pending_and_retention(self):
        self.grant("objectchange", ["view"], app_label="core")
        result = ip_coverage("192.0.2.20", self.user)
        self.assertEqual(result["pending_changes"], 1)
        self.assertIsNotNone(result["oldest_retained_change"])


class SystemHealthTests(SuperuserMixin, TestCase):
    @override_settings(CHANGELOG_RETENTION=30, PLUGINS_CONFIG=plugin_config(observation_interval=15))
    def test_system_health(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.30/24"))
        with TRACKING_OFF:
            edit(ip, dns_name="a.example.net")
            edit(ip, dns_name="b.example.net")
        vm = VirtualMachine.objects.create(name="vm-health")
        IPAddress.objects.create(address="192.0.2.31/24", assigned_object=VMInterface.objects.create(
            virtual_machine=vm, name="eth0"))
        observe_inventory()
        health = system_health(self.admin)
        self.assertEqual(health["pending_native"], 2)
        self.assertFalse(health["pending_native_capped"])
        self.assertEqual(health["changelog_retention_days"], 30)
        self.assertTrue(health["native_tracking_enabled"])
        self.assertEqual(health["observation_interval"], 15)
        self.assertEqual(health["asset_count"], HistoricalAsset.objects.count())
        self.assertEqual(health["asset_count"], 1)
        self.assertEqual(health["last_observation_run"],
                         HistoricalAsset.objects.get().last_observed)
        with mock.patch.object(coverage, "PENDING_NATIVE_CAP", 1):
            capped = system_health(self.admin)
        self.assertTrue(capped["pending_native_capped"])
        self.assertEqual(capped["pending_native"], 1)

    def test_defaults_without_observation(self):
        get_native_source()
        health = system_health(self.admin)
        self.assertIsNone(health["last_observation_run"])
        self.assertEqual(health["observation_interval"], 0)
        self.assertIn("uncaptured_paths_possible", health["warnings"])
