"""
Associated IP addresses of a historical asset (services.recovery.asset_addresses): by the asset's persistent
identity (source, object type, object id), never by name.

Native history comes from real NetBox event tracking; imported history is stored directly. Synthetic data only
(RFC 5737 / RFC 3849, names such as ``app``).
"""

from datetime import UTC, datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from ipam.models import VRF, IPAddress
from virtualization.models import VirtualMachine

from netbox_ip_history.models import HistoricalAsset
from netbox_ip_history.services import recovery
from netbox_ip_history.services.recovery import asset_addresses
from netbox_ip_history.signals import get_native_source

from .helpers import make_source
from .qa_helpers import GrantMixin, tracked
from .test_recovery_lookup import delete, stored
from .test_w2_resolver import edit, make_cluster, new_ip, vm_iface

VM = "virtualization.virtualmachine"
T0 = datetime(2024, 1, 1, tzinfo=UTC)


def asset_of(vm_or_pk):
    pk = getattr(vm_or_pk, "pk", vm_or_pk)
    assets = HistoricalAsset.objects.select_related("source")
    return assets.get(source=get_native_source(), object_type=VM, object_id=pk)


def addresses(result):
    return sorted((row["ip_address"], row["vrf"]) for row in result["rows"])


class IdentityTests(TestCase):
    def test_renamed_asset_keeps_its_addresses(self):
        iface = vm_iface("app-old")
        new_ip("192.0.2.10/24", iface)
        vm = VirtualMachine.objects.get(pk=iface.virtual_machine_id)
        edit(vm, name="app-new")
        result = asset_addresses(asset_of(vm), None)
        self.assertEqual(addresses(result), [("192.0.2.10", "Global")])
        (row,) = result["rows"]
        self.assertEqual((row["object_type"], row["object_id"]), (VM, vm.pk))
        self.assertEqual((row["ownership"], row["confidence"]), ("confirmed", "strong"))
        self.assertTrue(row["present"])
        self.assertFalse(result["truncated"])

    def test_deleted_asset_keeps_its_addresses(self):
        iface = vm_iface("gone-01")
        ip = new_ip("192.0.2.11/24", iface)
        vm = VirtualMachine.objects.get(pk=iface.virtual_machine_id)
        vm_pk = vm.pk
        delete(IPAddress.objects.get(pk=ip.pk))
        delete(vm)  # clears vm.pk
        asset = asset_of(vm_pk)
        self.assertIsNotNone(asset.deleted_time)
        (row,) = asset_addresses(asset, None)["rows"]
        self.assertEqual(row["ip_address"], "192.0.2.11")
        self.assertFalse(row["present"])
        self.assertIsNotNone(row["deleted"])

    def test_assets_sharing_a_host_name_never_borrow_each_others_addresses(self):
        first = vm_iface("app", cluster=make_cluster("cl-x"))
        second = vm_iface("app", cluster=make_cluster("cl-y"))
        new_ip("192.0.2.42/24", first)
        new_ip("192.0.2.43/24", second)
        a = asset_addresses(asset_of(first.virtual_machine), None)
        b = asset_addresses(asset_of(second.virtual_machine), None)
        self.assertEqual(addresses(a), [("192.0.2.42", "Global")])
        self.assertEqual(addresses(b), [("192.0.2.43", "Global")])

    def test_host_name_reused_over_time(self):
        old = vm_iface("web")
        old_ip = new_ip("192.0.2.50/24", old)
        old_vm = VirtualMachine.objects.get(pk=old.virtual_machine_id)
        old_pk = old_vm.pk
        delete(IPAddress.objects.get(pk=old_ip.pk))
        delete(old_vm)
        new = vm_iface("web")
        new_ip("192.0.2.51/24", new)
        self.assertEqual(addresses(asset_addresses(asset_of(old_pk), None)), [("192.0.2.50", "Global")])
        self.assertEqual(addresses(asset_addresses(asset_of(new.virtual_machine), None)), [("192.0.2.51", "Global")])

    def test_same_address_in_different_vrfs(self):
        vrf_a = VRF.objects.create(name="vrf-a", rd="65000:1")
        vrf_b = VRF.objects.create(name="vrf-b", rd="65000:2")
        first = vm_iface("tenant-a")
        second = vm_iface("tenant-b")
        new_ip("192.0.2.60/24", first, vrf=vrf_a)
        new_ip("192.0.2.60/24", second, vrf=vrf_b)
        (row,) = asset_addresses(asset_of(first.virtual_machine), None)["rows"]
        self.assertEqual((row["ip_address"], row["vrf_id"], row["rd"]), ("192.0.2.60", vrf_a.pk, "65000:1"))
        (row,) = asset_addresses(asset_of(second.virtual_machine), None)["rows"]
        self.assertEqual((row["vrf_id"], row["rd"]), (vrf_b.pk, "65000:2"))

    def test_one_asset_with_several_addresses_and_vrfs(self):
        vrf = VRF.objects.create(name="vrf-c")
        iface = vm_iface("multi")
        new_ip("192.0.2.70/24", iface)
        new_ip("2001:db8::70/64", iface)
        new_ip("192.0.2.70/24", iface, vrf=vrf)
        result = asset_addresses(asset_of(iface.virtual_machine), None)
        self.assertEqual(addresses(result), [("192.0.2.70", "Global"), ("192.0.2.70", "vrf-c"),
                                             ("2001:db8::70", "Global")])

    def test_imported_records_with_the_same_name_are_never_attributed(self):
        iface = vm_iface("app-imp")
        new_ip("192.0.2.80/24", iface)
        legacy = make_source("legacy-ipam", source_type="generic_csv")
        # Same host name, other address: no NetBox identity, so not this asset's address.
        stored(legacy, "192.0.2.81", "assigned", T0, "imp-1", owner_name="app-imp", hostname="app-imp")
        # Same address, earlier legacy owner: still another owner (kept for the row's overlap/period logic).
        stored(legacy, "192.0.2.80", "assigned", T0, "imp-2", owner_name="old-host")
        result = asset_addresses(asset_of(iface.virtual_machine), None)
        self.assertEqual(addresses(result), [("192.0.2.80", "Global")])
        (row,) = result["rows"]
        self.assertEqual(row["object_id"], iface.virtual_machine_id)

    def test_never_runs_the_name_lookup(self):
        iface = vm_iface("app-q")
        new_ip("192.0.2.90/24", iface)
        with mock.patch.object(recovery, "lookup_assets", side_effect=AssertionError("name lookup used")):
            self.assertEqual(len(asset_addresses(asset_of(iface.virtual_machine), None)["rows"]), 1)

    def test_more_addresses_than_the_bound_are_flagged(self):
        iface = vm_iface("big")
        for host in (1, 2, 3):
            new_ip(f"198.51.100.{host}/24", iface)
        with mock.patch.object(recovery, "MAX_LOOKUP_ADDRESSES", 2):
            result = asset_addresses(asset_of(iface.virtual_machine), None)
        self.assertTrue(result["truncated"])
        self.assertEqual(addresses(result), [("198.51.100.1", "Global"), ("198.51.100.2", "Global")])

    def test_ipv4_mapped_ipv6_address(self):
        # PostgreSQL returns "::ffff:192.0.2.130"; Python < 3.13 canonicalizes it as "::ffff:c000:282".
        iface = vm_iface("mapped")
        new_ip("::ffff:192.0.2.130/128", iface)
        (row,) = asset_addresses(asset_of(iface.virtual_machine), None)["rows"]
        self.assertEqual(row["object_id"], iface.virtual_machine_id)

    def test_asset_without_history_has_no_rows(self):
        vm = tracked(lambda: VirtualMachine.objects.create(name="lonely"))
        self.assertEqual(asset_addresses(asset_of(vm), None), {"rows": [], "truncated": False})

    def test_queries_are_bounded_per_address(self):
        iface = vm_iface("counted")
        new_ip("192.0.2.100/24", iface)
        asset = asset_of(iface.virtual_machine)
        with CaptureQueriesContext(connection) as one:
            asset_addresses(asset, None)
        new_ip("192.0.2.101/24", iface)
        new_ip("192.0.2.102/24", iface)
        with CaptureQueriesContext(connection) as three:
            asset_addresses(asset, None)
        self.assertEqual(len(three), len(one))  # one batched read for all addresses: no per-address queries


class PermissionTests(GrantMixin, TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="restricted")
        iface = vm_iface("perm-vm")
        new_ip("192.0.2.110/24", iface)
        new_ip("192.0.2.111/24", iface)
        self.asset = asset_of(iface.virtual_machine)

    def test_without_event_permission_nothing_is_listed(self):
        self.grant("historicalasset", ["view"])
        self.assertEqual(asset_addresses(self.asset, self.user)["rows"], [])

    def test_constrained_event_permission_limits_the_addresses(self):
        self.grant("historicalasset", ["view"])
        self.grant("historicalipevent", ["view"], constraints={"ip_address": "192.0.2.110"})
        result = asset_addresses(self.asset, self.user)
        self.assertEqual([row["ip_address"] for row in result["rows"]], ["192.0.2.110"])

    def test_presence_is_unknown_when_the_vm_is_hidden(self):
        self.grant("historicalasset", ["view"])
        self.grant("historicalipevent", ["view"])
        rows = asset_addresses(self.asset, self.user)["rows"]
        self.assertEqual(len(rows), 2)
        # The VM exists but the user may not view it: indistinguishable from "no deletion recorded".
        self.assertEqual({row["present"] for row in rows}, {None})


class BatchedTimelineTests(GrantMixin, TestCase):
    """get_timelines() returns exactly what get_timeline() returns per address."""

    def setUp(self):
        from .test_w3_coverage import TRACKING_OFF

        vrf = VRF.objects.create(name="vrf-t", rd="65000:9")
        a = vm_iface("tl-a")
        b = vm_iface("tl-b")
        self.ip = new_ip("192.0.2.120/24", a)
        new_ip("2001:db8::120/64", a)
        new_ip("192.0.2.120/24", b, vrf=vrf)
        edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=b)
        # Changes not recorded as events (tracking off): read live from the change log.
        with TRACKING_OFF:
            moved = new_ip("192.0.2.121/24", a)
            edit(IPAddress.objects.get(pk=moved.pk), address="192.0.2.122/24")  # names both addresses
        legacy = make_source("legacy-tl", source_type="generic_csv")
        stored(legacy, "192.0.2.120", "assigned", T0, "tl-imp-1", owner_name="old-host", vrf_name="vrf-t")
        self.ips = ["192.0.2.120", "2001:db8::120", "192.0.2.121", "192.0.2.122", "192.0.2.199", "not-an-ip"]

    def assert_same(self, user):
        from netbox_ip_history.services.timeline import get_timeline, get_timelines

        batched = get_timelines(self.ips, user)
        self.assertEqual(list(batched), ["192.0.2.120", "2001:db8::120", "192.0.2.121", "192.0.2.122", "192.0.2.199"])
        for ip, entries in batched.items():
            with self.subTest(ip=ip):
                self.assertEqual(entries, get_timeline(ip, user=user, oldest_first=True))
        return batched

    def test_unrestricted(self):
        batched = self.assert_same(None)
        self.assertTrue(any(e["kind"] == "objectchange" for e in batched["192.0.2.121"]))
        self.assertTrue(any(e["kind"] == "objectchange" for e in batched["192.0.2.122"]))
        self.assertEqual(batched["192.0.2.199"], [])

    def test_restricted_without_change_log_permission(self):
        self.user = get_user_model().objects.create_user(username="tl-user")
        self.grant("historicalipevent", ["view"], constraints={"ip_address__in": ["192.0.2.120", "192.0.2.121"]})
        self.assert_same(self.user)

    def test_restricted_with_change_log_permission(self):
        self.user = get_user_model().objects.create_user(username="tl-user2")
        self.grant("historicalipevent", ["view"])
        self.grant("objectchange", ["view"], app_label="core")
        self.assert_same(self.user)

    def test_one_query_set_for_all_addresses(self):
        from netbox_ip_history.services.timeline import get_timelines

        get_timelines(["192.0.2.120"], None)  # warm caches (content types)
        with CaptureQueriesContext(connection) as one:
            get_timelines(["192.0.2.120"], None)
        with CaptureQueriesContext(connection) as many:
            get_timelines(self.ips, None)
        # More addresses add change-log rows to resolve, not a query set per address.
        self.assertLessEqual(len(many), len(one) + 12)
