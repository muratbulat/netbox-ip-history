"""
Wave 4 UI: Investigation card (Timeline IP mode and IP address tab), point-in-time lookup, recovery lookup and
the extra timeline table details. Data comes from real NetBox event tracking (tests.qa_helpers.tracked) and the
CSV importer. Synthetic data only (RFC 5737 addresses, names such as ``vm-a``).
"""

import time
from datetime import UTC, datetime

from core.models import ObjectType
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from extras.models import CustomField
from ipam.models import VRF, IPAddress
from utilities.testing import TestCase
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history.models import HistoricalIPEvent

from .helpers import make_source
from .qa_helpers import GrantMixin, plugin_config, run_csv, tracked

VIEW = "netbox_ip_history.view_historicalipevent"
PERMS = [
    VIEW, "netbox_ip_history.view_historicalasset", "core.view_objectchange", "ipam.view_ipaddress", "ipam.view_vrf",
    "virtualization.view_virtualmachine", "virtualization.view_vminterface",
]
TIMELINE = "plugins:netbox_ip_history:timeline"


def timeline_url():
    return reverse(TIMELINE)


def vm_iface(name, cluster=None, iface="eth0", **fields):
    def run():
        vm = VirtualMachine.objects.create(name=name, cluster=cluster, **fields)
        return VMInterface.objects.create(virtual_machine=vm, name=iface)

    return tracked(run)


def new_ip(address, target=None, **fields):
    return tracked(lambda: IPAddress.objects.create(address=address, assigned_object=target, **fields))


def edit(obj, **changes):
    def run():
        obj.snapshot()
        for key, value in changes.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


def delete(obj):
    def run():
        obj.snapshot()
        obj.delete()

    tracked(run)


class UITestCase(TestCase):
    user_permissions = PERMS

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()

    def investigation(self, response):
        """The investigation panels (Timeline: under the summary card; IP address tab: in the page layout)."""
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="investigation-ownership"')
        return response.context


class ScenarioAUITests(UITestCase):
    """A: 192.0.2.10 was used by vm-a, released, then reused by vm-b; vm-a still exists."""

    def setUp(self):
        super().setUp()
        self.a_iface = vm_iface("vm-a")
        self.b_iface = vm_iface("vm-b")
        self.ip = new_ip("192.0.2.10/24", self.a_iface)
        edit(self.ip, assigned_object=None)
        edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=self.b_iface)

    def test_card_shows_owner_counts_and_hint_not_conflict(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.10"})
        context = self.investigation(response)
        self.assertEqual(context["inv_current"]["owner_name"], "vm-b")
        self.assertEqual(context["inv_reuse_count"], 2)
        self.assertEqual([c["code"] for c in context["inv_hints"]], ["previous_owner_present"])
        self.assertEqual(context["inv_conflicts"], [])
        self.assertContains(response, "2 historical owners")
        self.assertContains(response, 'data-code="previous_owner_present"')
        self.assertContains(response, "Hint</span>")
        self.assertNotContains(response, "Conflict</span>")
        self.assertContains(response, "vm-a")
        self.assertContains(response, "Previous")
        self.assertContains(response, 'id="investigation-periods"')

    def test_ip_tab_shows_the_same_card(self):
        response = self.client.get(reverse("ipam:ipaddress_ip_history", args=[self.ip.pk]))
        context = self.investigation(response)
        self.assertEqual(context["inv_current"]["owner_name"], "vm-b")
        self.assertEqual(context["inv_reuse_count"], 2)
        self.assertContains(response, 'id="investigation-at-form"')

    def test_search_mode_has_no_card(self):
        response = self.client.get(timeline_url(), {"q": "vm-a"})
        self.assertNotContains(response, 'id="investigation')

    def test_no_new_menu_entries(self):
        from netbox_ip_history.navigation import menu

        self.assertEqual(
            sum(len(group.items) for group in menu.groups),
            len({item.link for group in menu.groups for item in group.items}),
        )
        self.assertNotIn("investigation", " ".join(item.link for group in menu.groups for item in group.items))

    def test_completeness_labels_are_translated_text(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.10"})
        self.assertContains(response, "Never observed in inventory")
        self.assertContains(response, "Changes made outside NetBox requests are not recorded")

    def test_card_independent_of_global_search_setting(self):
        for enabled in (True, False):
            with self.subTest(enable_global_search=enabled), override_settings(
                PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)
            ):
                response = self.client.get(timeline_url(), {"ip": "192.0.2.10"})
                self.assertEqual(self.investigation(response)["inv_current"]["owner_name"], "vm-b")

    def test_query_count_does_not_grow_with_history(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(timeline_url(), {"ip": "192.0.2.10"}).status_code, 200)
            return len(queries)

        count()  # warm caches (content types, permissions)
        small = count()
        for i in range(6):
            iface = vm_iface(f"vm-extra-{i}")
            edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=iface)
        large = count()
        self.assertLessEqual(large - small, 6)
        self.assertLess(large, 90)


class ScenarioBUITests(UITestCase):
    """B: the VM was renamed and deleted; the card keeps the original name and the deletion evidence."""

    def setUp(self):
        super().setUp()
        cluster_type = ClusterType.objects.create(name="Hypervisor", slug="hypervisor")
        self.iface = vm_iface("vm-old", cluster=Cluster.objects.create(name="cl-b", type=cluster_type))
        self.vm_pk = self.iface.virtual_machine.pk
        new_ip("192.0.2.20/24", self.iface)
        edit(self.iface.virtual_machine, name="vm-gone")
        delete(VirtualMachine.objects.get(pk=self.vm_pk))

    def test_deleted_vm_shows_original_name_and_deletion(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.20"})
        context = self.investigation(response)
        (owner,) = context["inv_owners"]
        self.assertEqual(owner["original_name"], "vm-old")
        self.assertIn("vm-old", owner["aliases"] + [owner["name"]])
        self.assertTrue(owner["deleted"])
        self.assertContains(response, "vm-old")
        self.assertContains(response, "deleted")
        self.assertContains(response, "No visible IP address object in NetBox")
        self.assertContains(response, "Not assigned in NetBox")
        self.assertContains(response, "Deleted")  # end reason of the period

    def test_ip_in_investigation_after_deletion_has_no_conflict(self):
        context = self.investigation(self.client.get(timeline_url(), {"ip": "192.0.2.20"}))
        self.assertEqual(context["inv_conflicts"], [])


@override_settings(PLUGINS_CONFIG=plugin_config(identity_custom_fields={
    "vm_uuid": {"model": "virtualization.virtualmachine", "custom_field": "vm_uuid", "provider": "hypervisor"},
}))
class ScenarioCUITests(UITestCase):
    """C: recovery lookup by an old name and by an identifier."""

    def setUp(self):
        super().setUp()
        field = CustomField.objects.create(name="vm_uuid", type="text")
        field.object_types.set([ObjectType.objects.get_for_model(VirtualMachine)])

        def run():
            vm = VirtualMachine.objects.create(
                name="vm-backup", custom_field_data={"vm_uuid": "4c3d2b1a-0000-4000-8000-0000000000c1"}
            )
            return VMInterface.objects.create(virtual_machine=vm, name="eth0")

        self.iface = tracked(run)
        self.vm_pk = self.iface.virtual_machine.pk
        new_ip("192.0.2.30/24", self.iface)
        time.sleep(2.2)  # the time input has second resolution: leave room for a time strictly inside the period
        edit(self.iface.virtual_machine, name="vm-renamed")
        delete(VirtualMachine.objects.get(pk=self.vm_pk))

    def lookup(self, text, **extra):
        return self.client.get(timeline_url(), {"asset": text, **extra})

    def test_lookup_by_old_name_with_copy_buttons(self):
        response = self.lookup("vm-backup")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="asset-lookup-results"')
        (asset,) = response.context["lookup"]["assets"]
        (row,) = response.context["lookup"]["rows"]
        self.assertEqual(row["name_rows"][0]["name"], "vm-backup")  # shown as the original name in the row details
        self.assertEqual(asset["name"], "vm-renamed")
        self.assertEqual(row["name"], "vm-renamed")
        self.assertContains(response, "vm-renamed")
        self.assertContains(response, "vm-backup")
        self.assertContains(response, 'data-clipboard-target="#lookup-name-1"')
        self.assertContains(response, 'id="lookup-name-1"')
        self.assertContains(response, "copy-content")
        self.assertContains(response, "192.0.2.30")
        self.assertContains(response, "Deleted")
        self.assertContains(response, "does not know whether a backup")
        self.assertNotContains(response, "Veeam")
        self.assertContains(response, "Confirmed (change log)")

    def test_lookup_by_identifier_shows_identifiers_with_copy(self):
        response = self.lookup("4c3d2b1a-0000-4000-8000-0000000000c1")
        (asset,) = response.context["lookup"]["assets"]
        self.assertEqual(asset["name"], "vm-renamed")
        self.assertContains(response, "4c3d2b1a-0000-4000-8000-0000000000c1")
        self.assertContains(response, 'data-clipboard-target="#lookup-ident-1-1"')
        self.assertContains(response, "hypervisor")

    def test_lookup_with_requested_time_shows_address_held(self):
        response = self.lookup("vm-backup", at="2100-01-01T00:00")
        (row,) = response.context["lookup"]["rows"]
        # After the deletion nothing is held; the row stays listed and says so.
        self.assertFalse(row["held_at"])
        self.assertContains(response, "Did not hold it then")
        period = row["periods"][0]
        mid = datetime.fromtimestamp((period["start"].timestamp() + period["end"].timestamp()) / 2, UTC)
        mid = mid.astimezone(timezone.get_current_timezone())
        response = self.lookup("vm-backup", at=mid.strftime("%Y-%m-%dT%H:%M:%S"))
        (row,) = response.context["lookup"]["rows"]
        self.assertTrue(row["held_at"])
        self.assertEqual(row["ip_address"], "192.0.2.30")
        self.assertContains(response, "Held at that time")

    def test_lookup_without_match_and_invalid_time(self):
        response = self.lookup("no-such-asset")
        self.assertContains(response, "No matching asset found")
        response = self.lookup("vm-backup", at="not-a-date")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid date/time")
        self.assertIsNone(response.context["lookup"])

    def test_lookup_page_has_no_investigation_card(self):
        self.assertNotContains(self.lookup("vm-backup"), 'id="investigation')


class PointInTimeUITests(UITestCase):
    def setUp(self):
        super().setUp()
        first = make_source("qa-csv", source_timezone="UTC")
        run_csv(
            b"ip_address,timestamp,event_type,owner_name\n"
            b"192.0.2.60,2025-01-01T00:00:00Z,assigned,csv-a\n"
            b"192.0.2.60,2025-06-01T00:00:00Z,reassigned,csv-b\n"
            b"192.0.2.61,2025-01-01T00:00:00Z,assigned,csv-a\n",
            source=first,
        )
        other = make_source("qa-csv-2", source_timezone="UTC")
        run_csv(
            b"ip_address,timestamp,event_type,owner_name\n192.0.2.61,2025-01-01T00:00:00Z,assigned,csv-other\n",
            source=other,
        )

    def get(self, ip, at):
        return self.client.get(timeline_url(), {"ip": ip, "at": at})

    def test_single_owner_at_time(self):
        response = self.get("192.0.2.60", "2025-03-01T12:00")
        self.assertEqual(response.context["inv_at"]["status"], "owner")
        self.assertEqual(response.context["inv_at"]["owner"]["name"], "csv-a")
        self.assertContains(response, 'id="investigation-owner-at"')
        self.assertEqual(self.get("192.0.2.60", "2025-07-01T12:00").context["inv_at"]["owner"]["name"], "csv-b")

    def test_unknown_before_any_evidence_has_a_reason(self):
        response = self.get("192.0.2.60", "2000-01-01T00:00")
        self.assertEqual(response.context["inv_at"]["status"], "unknown")
        self.assertContains(response, "No recorded evidence covers that time.")

    def test_ambiguous_time_lists_all_candidates(self):
        response = self.get("192.0.2.61", "2025-02-01T00:00")
        at = response.context["inv_at"]
        self.assertEqual(at["status"], "candidates")
        self.assertEqual({row["name"] for row in at["rows"]}, {"csv-a", "csv-other"})
        self.assertContains(response, "csv-a")
        self.assertContains(response, "csv-other")
        self.assertContains(response, "Several candidates")

    def test_invalid_input_is_a_form_error_not_a_500(self):
        for bad in ("garbage", "2025-13-45T99:99", "'; drop table", "9" * 400):
            with self.subTest(at=bad):
                response = self.get("192.0.2.60", bad)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'id="investigation-at-errors"')
                self.assertIsNone(response.context["inv_at"])

    def test_naive_input_uses_the_active_time_zone(self):
        with override_settings(TIME_ZONE="Europe/Istanbul"):
            # 2025-06-01T02:00 +03:00 is 2025-05-31T23:00Z: still csv-a; 2025-06-01T04:00 +03:00 is csv-b.
            self.assertEqual(self.get("192.0.2.60", "2025-06-01T02:00").context["inv_at"]["owner"]["name"], "csv-a")
            self.assertEqual(self.get("192.0.2.60", "2025-06-01T04:00").context["inv_at"]["owner"]["name"], "csv-b")


class TimelineTableTests(UITestCase):
    def setUp(self):
        super().setUp()
        self.source = make_source("w4-csv", source_timezone="UTC")
        base = {"source": self.source, "timestamp": datetime(2026, 3, 1, 12, 0, tzinfo=UTC)}
        HistoricalIPEvent.objects.create(
            ip_address="192.0.2.40", event_type="moved_away", counterpart_ip_address="192.0.2.41",
            fingerprint="w4-a", source_record_id="a", owner_name="vm-m", **base,
        )
        HistoricalIPEvent.objects.create(
            ip_address="192.0.2.41", event_type="moved_here", counterpart_ip_address="192.0.2.40",
            fingerprint="w4-b", source_record_id="b", owner_name="vm-m", **base,
        )
        HistoricalIPEvent.objects.create(
            ip_address="192.0.2.40", event_type="observed", evidence="observed", identity_provenance="current",
            fingerprint="w4-c", source_record_id="c", owner_name="vm-m",
            source=self.source, timestamp=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
        )

    def test_counterpart_observed_and_provenance_markers(self):
        moved_away = self.client.get(timeline_url(), {"ip": "192.0.2.40"})
        self.assertContains(moved_away, "to 192.0.2.41")
        self.assertContains(moved_away, "Observed")
        self.assertContains(moved_away, "from current inventory")
        moved_here = self.client.get(timeline_url(), {"ip": "192.0.2.41"})
        self.assertContains(moved_here, "from 192.0.2.40")

    def test_recorded_provenance_has_no_marker(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.41"})
        self.assertNotContains(response, "from current inventory")


class VRFScopingTests(UITestCase):
    def setUp(self):
        super().setUp()
        self.vrf_a = VRF.objects.create(name="SHARED")
        self.vrf_b = VRF.objects.create(name="SHARED")
        iface_x, iface_y = vm_iface("vm-x"), vm_iface("vm-y")
        self.ip_a = new_ip("192.0.2.50/24", iface_x, vrf=self.vrf_a)
        self.ip_b = new_ip("192.0.2.50/24", iface_y, vrf=self.vrf_b)

    def test_card_is_scoped_by_vrf_id(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.50", "vrf_id": self.vrf_a.pk})
        context = self.investigation(response)
        self.assertEqual([o["name"] for o in context["inv_owners"]], ["vm-x"])
        self.assertNotContains(response, "vm-y")
        response = self.client.get(timeline_url(), {"ip": "192.0.2.50", "vrf_id": self.vrf_b.pk})
        self.assertEqual([o["name"] for o in response.context["inv_owners"]], ["vm-y"])

    def test_tab_is_scoped_to_its_own_vrf(self):
        response = self.client.get(reverse("ipam:ipaddress_ip_history", args=[self.ip_a.pk]))
        self.assertEqual([o["name"] for o in response.context["inv_owners"]], ["vm-x"])

    def test_unknown_vrf_id_shows_no_card(self):
        response = self.client.get(timeline_url(), {"ip": "192.0.2.50", "vrf_id": 999999})
        self.assertNotContains(response, 'id="investigation')


class RestrictedUserUITests(GrantMixin, TestCase):
    """Nothing in the card or the lookup comes from an unrestricted queryset."""

    user_permissions = []

    def setUp(self):
        super().setUp()
        a_iface, b_iface = vm_iface("vm-a"), vm_iface("vm-b")
        ip = new_ip("192.0.2.70/24", a_iface)
        edit(ip, assigned_object=None)
        edit(IPAddress.objects.get(pk=ip.pk), assigned_object=b_iface)
        run_csv(b"ip_address,timestamp,event_type,owner_name\n192.0.2.70,2025-01-01T00:00:00Z,assigned,csv-host\n")
        self.ip = ip

    def test_hidden_owner_and_hidden_events_are_not_counted_or_named(self):
        self.grant("historicalipevent", ["view"], {"source__slug": "qa-csv"})
        self.grant("ipaddress", ["view"], app_label="ipam")
        response = self.client.get(timeline_url(), {"ip": "192.0.2.70"})
        context = response.context
        self.assertEqual([o["name"] for o in context["inv_owners"]], ["csv-host"])
        self.assertEqual(context["inv_reuse_count"], 1)
        self.assertEqual(context["inv_current"]["owner_name"], "")
        self.assertNotContains(response, "vm-a")
        self.assertNotContains(response, "vm-b")
        self.assertContains(response, "Assigned to an object you cannot view")
        self.assertContains(response, "1 historical owner")

    def test_visible_vm_names_current_owner(self):
        self.grant("historicalipevent", ["view"])
        self.grant("ipaddress", ["view"], app_label="ipam")
        self.grant("virtualmachine", ["view"], app_label="virtualization")
        response = self.client.get(timeline_url(), {"ip": "192.0.2.70"})
        self.assertEqual(response.context["inv_current"]["owner_name"], "vm-b")

    def test_recovery_lookup_is_restricted(self):
        self.grant("historicalipevent", ["view"], {"source__slug": "qa-csv"})
        response = self.client.get(timeline_url(), {"asset": "vm-a"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["lookup"]["assets"], [])
        self.assertNotContains(response, "data-recovery-row=")
        self.grant("historicalasset", ["view"])
        response = self.client.get(timeline_url(), {"asset": "vm-a"})
        (asset,) = response.context["lookup"]["assets"]
        self.assertEqual(response.context["lookup"]["rows"], [])  # the address facts are events this user may not view
        self.assertNotContains(response, "data-recovery-row=")

    def test_without_event_permission_the_page_is_denied(self):
        self.assertEqual(self.client.get(timeline_url(), {"ip": "192.0.2.70"}).status_code, 403)
        self.assertEqual(self.client.get(timeline_url(), {"asset": "vm-a"}).status_code, 403)
