"""
Wave 3 (Phase 4): ownership periods, owner at a point in time, conflicts and the recovery lookup.

ObjectChanges come from real NetBox 4.7 event tracking (tests.qa_helpers.tracked); imported history comes
from the CSV importer. Synthetic data only (RFC 5737 addresses, names such as ``vm-a``).
"""

from datetime import UTC, datetime, timedelta

from core.models import ObjectType
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from extras.models import CustomField
from ipam.models import IPAddress
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.services.ownership import find_by_asset, owner_at, ownership
from netbox_ip_history.signals import get_native_source

from .helpers import make_source
from .qa_helpers import GrantMixin, plugin_config, run_csv, tracked

VM = "virtualization.virtualmachine"


def make_cluster(name):
    cluster_type, _ = ClusterType.objects.get_or_create(name="Hypervisor", slug="hypervisor")
    return Cluster.objects.create(name=name, type=cluster_type)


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


def owners(periods):
    return [p["owner_name"] for p in periods]


def codes(result, kind=None):
    return sorted(c["code"] for c in result["conflicts"] if kind is None or c["kind"] == kind)


class ScenarioAReuseTests(TestCase):
    """A: an address used by vm-a, released, then reused by vm-b."""

    def setUp(self):
        self.before = timezone.now()
        self.a_iface = vm_iface("vm-a")
        self.b_iface = vm_iface("vm-b")
        self.ip = new_ip("192.0.2.10/24", self.a_iface)
        self.during_a = timezone.now()
        edit(self.ip, assigned_object=None)
        self.gap = timezone.now()
        edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=self.b_iface)
        self.during_b = timezone.now()

    def test_periods_reuse_and_current_owner(self):
        result = ownership("192.0.2.10", None)
        periods = result["periods"]
        self.assertEqual(owners(periods), ["vm-a", "vm-b"])
        first, second = periods
        self.assertEqual((first["start_event"]["event_type"], first["end_reason"]), ("created", "unassigned"))
        self.assertTrue(first["start_exact"])
        self.assertIsNotNone(first["end"])
        self.assertEqual((second["start_event"]["event_type"], second["end"]), ("assigned", None))
        self.assertEqual(first["owner_object_id"], self.a_iface.virtual_machine.pk)
        self.assertEqual((first["confidence"], second["confidence"]), ("strong", "strong"))
        self.assertEqual((first["interface"], first["owner_type"]), ("eth0", "virtualmachine"))
        self.assertEqual(result["reuse_count"], 2)
        self.assertEqual(result["current_owner"]["owner_name"], "vm-b")
        self.assertEqual([o["name"] for o in result["previous_owners"]], ["vm-a"])

    def test_owner_at_before_during_gap_and_after(self):
        self.assertEqual(owner_at("192.0.2.10", self.during_a, None)["owner"]["name"], "vm-a")
        self.assertEqual(owner_at("192.0.2.10", self.during_a, None)["status"], "owner")
        self.assertEqual(owner_at("192.0.2.10", self.gap, None)["status"], "unassigned")
        self.assertEqual(owner_at("192.0.2.10", self.during_b, None)["owner"]["name"], "vm-b")
        self.assertEqual(owner_at("192.0.2.10", self.before - timedelta(days=1), None)["status"], "unknown")

    def test_owner_at_boundaries_inclusive_start_exclusive_end(self):
        first, second = ownership("192.0.2.10", None)["periods"]
        self.assertEqual(owner_at("192.0.2.10", first["start"], None)["owner"]["name"], "vm-a")
        self.assertEqual(owner_at("192.0.2.10", first["end"], None)["status"], "unassigned")
        self.assertEqual(owner_at("192.0.2.10", second["start"], None)["owner"]["name"], "vm-b")

    def test_previous_owner_present_is_a_hint(self):
        result = ownership("192.0.2.10", None)
        self.assertEqual(codes(result, kind="hint"), ["previous_owner_present"])
        self.assertEqual(codes(result, kind="conflict"), [])
        delete(self.a_iface.virtual_machine)
        self.assertNotIn("previous_owner_present", codes(ownership("192.0.2.10", None)))

    def test_ownership_with_at_includes_owner_at(self):
        result = ownership("192.0.2.10", None, at=self.during_a)
        self.assertEqual(result["owner_at"]["owner"]["name"], "vm-a")


class ScenarioBDeletedAssetTests(TestCase):
    """B: the VM was renamed and deleted; the address shows who held it and until when."""

    def setUp(self):
        self.iface = vm_iface("vm-old", cluster=make_cluster("cl-b"))
        self.vm_pk = self.iface.virtual_machine.pk
        new_ip("192.0.2.20/24", self.iface)
        edit(self.iface.virtual_machine, name="vm-gone")
        delete(VirtualMachine.objects.get(pk=self.vm_pk))

    def test_period_closed_by_delete_keeps_name_and_id(self):
        self.assertFalse(IPAddress.objects.filter(address__net_host="192.0.2.20").exists())
        result = ownership("192.0.2.20", None)
        (period,) = result["periods"]
        self.assertEqual(period["end_reason"], "deleted")
        self.assertEqual(period["owner_object_id"], self.vm_pk)
        self.assertEqual(period["owner_object_type"], VM)
        self.assertEqual(period["cluster"], "cl-b")
        self.assertEqual(period["owner_name"], "vm-gone")  # the release names the owner as of the deletion
        self.assertEqual(period["names"], ["vm-old", "vm-gone"])
        self.assertIsNone(result["current_owner"])
        self.assertEqual(codes(result), [])

    def test_aliases_from_asset_names(self):
        result = ownership("192.0.2.20", None)
        (owner,) = result["previous_owners"]
        self.assertEqual(set(owner["aliases"]) | {owner["name"]}, {"vm-old", "vm-gone"})
        self.assertEqual(owner["deleted"]["time"] is not None, True)
        key = result["periods"][0]["owner_key"]
        self.assertEqual(set(result["aliases"][key]) | {owner["name"]}, {"vm-old", "vm-gone"})


@override_settings(PLUGINS_CONFIG=plugin_config(identity_custom_fields={
    "vm_uuid": {"model": VM, "custom_field": "vm_uuid", "provider": "hypervisor"},
}))
class ScenarioCRecoveryLookupTests(TestCase):
    """C: the backup system knows the VM by its old name; find the address and when it held it."""

    def setUp(self):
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
        self.held = timezone.now()
        edit(self.iface.virtual_machine, name="vm-renamed")
        delete(VirtualMachine.objects.get(pk=self.vm_pk))
        self.after = timezone.now()
        vm_iface("other-host")

    def assert_found(self, result):
        (asset,) = result["assets"]
        self.assertEqual((asset["object_type"], asset["object_id"]), (VM, self.vm_pk))
        (address,) = asset["addresses"]
        self.assertEqual(address["ip_address"], "192.0.2.30")
        self.assertEqual(address["periods"][0]["end_reason"], "deleted")
        return asset

    def test_lookup_by_old_name_after_rename_and_delete(self):
        asset = self.assert_found(find_by_asset("VM-BACKUP", None))
        self.assertIn("vm-backup", [n["name"] for n in asset["names"]])
        self.assertIsNotNone(asset["deleted"]["time"])
        self.assertNotIn("backup", " ".join(str(k) for k in asset))  # no claim that a backup exists

    def test_lookup_by_prefix(self):
        self.assert_found(find_by_asset("vm-back", None))

    def test_lookup_by_configured_identifier(self):
        asset = self.assert_found(find_by_asset("4c3d2b1a-0000-4000-8000-0000000000c1", None))
        self.assertEqual(asset["identifiers"]["vm_uuid"]["value"], "4c3d2b1a-0000-4000-8000-0000000000c1")

    def test_lookup_at_reports_the_address_held(self):
        asset = self.assert_found(find_by_asset("vm-backup", None, at=self.held))
        self.assertEqual([a["ip_address"] for a in asset["at"]], ["192.0.2.30"])
        asset = self.assert_found(find_by_asset("vm-backup", None, at=self.after))
        self.assertEqual(asset["at"], [])

    def test_empty_or_unknown_query(self):
        self.assertEqual(find_by_asset("", None)["assets"], [])
        self.assertEqual(find_by_asset("no-such-host", None)["assets"], [])


class TransitionTests(TestCase):
    def test_address_move_closes_old_period_as_moved_away(self):
        iface = vm_iface("vm-move")
        ip = new_ip("192.0.2.40/24", iface)
        edit(ip, address="192.0.2.41/24")
        (old,) = ownership("192.0.2.40", None)["periods"]
        self.assertEqual((old["end_reason"], old["end_counterpart_ip"]), ("moved_away", "192.0.2.41"))
        (new,) = ownership("192.0.2.41", None)["periods"]
        self.assertEqual((new["start_event"]["event_type"], new["start_counterpart_ip"]),
                         ("moved_here", "192.0.2.40"))
        self.assertIsNone(new["end"])
        self.assertEqual(ownership("192.0.2.41", None)["current_owner"]["owner_name"], "vm-move")

    def test_same_named_vms_are_two_owners(self):
        first = vm_iface("app", cluster=make_cluster("cl-1"))
        second = vm_iface("app", cluster=make_cluster("cl-2"))
        ip = new_ip("192.0.2.42/24", first)
        edit(ip, assigned_object=second)
        result = ownership("192.0.2.42", None)
        a, b = result["periods"]
        self.assertEqual((a["owner_name"], b["owner_name"]), ("app", "app"))
        self.assertNotEqual(a["owner_key"], b["owner_key"])
        self.assertEqual((a["cluster"], b["cluster"]), ("cl-1", "cl-2"))
        self.assertEqual(a["end_reason"], "reassigned")
        self.assertEqual(result["reuse_count"], 2)
        self.assertEqual({a["confidence"], b["confidence"]}, {"strong"})

    def test_unrelated_update_does_not_split_a_period(self):
        iface = vm_iface("vm-dns")
        ip = new_ip("192.0.2.43/24", iface)
        edit(ip, dns_name="host.example.com")
        edit(IPAddress.objects.get(pk=ip.pk), description="changed")
        (period,) = ownership("192.0.2.43", None)["periods"]
        self.assertEqual((period["owner_name"], period["end"]), ("vm-dns", None))


CSV = (
    b"ip_address,timestamp,event_type,owner_name,owner_type\n"
    b"198.51.100.5,2025-01-01T00:00:00Z,assigned,Host-X,device\n"
    b"198.51.100.5,2025-02-01T00:00:00Z,unassigned,host-x,device\n"
    b"198.51.100.5,2025-03-01T00:00:00Z,assigned,host-y,device\n"
)


class ImportedHistoryTests(TestCase):
    def test_imported_events_give_weak_name_keys(self):
        run_csv(CSV)
        result = ownership("198.51.100.5", None)
        a, b = result["periods"]
        self.assertEqual((a["owner_name"].lower(), b["owner_name"]), ("host-x", "host-y"))
        self.assertEqual((a["confidence"], b["confidence"]), ("weak", "weak"))
        self.assertIsNone(a["owner_object_id"])
        self.assertEqual(a["end_reason"], "unassigned")
        self.assertEqual(result["reuse_count"], 2)
        self.assertIsNone(result["current_owner"])
        march = datetime(2025, 3, 15, tzinfo=UTC)
        self.assertEqual(owner_at("198.51.100.5", march, None)["owner"]["name"], "host-y")

    def test_sources_disagreeing_at_the_same_time_conflict(self):
        source = make_source("qa-other", source_timezone="UTC")
        when = (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        run_csv(f"ip_address,timestamp,event_type,owner_name\n198.51.100.6,{when},assigned,host-z\n".encode(), source)
        new_ip("198.51.100.6/24", vm_iface("vm-n"))
        result = ownership("198.51.100.6", None)
        self.assertEqual(sorted(owners(result["periods"])), ["host-z", "vm-n"])
        self.assertIn("historical_overlap", codes(result, kind="conflict"))
        self.assertEqual(owner_at("198.51.100.6", timezone.now(), None)["status"], "candidates")

    def test_same_owner_in_two_sources_is_no_conflict_and_one_owner(self):
        source = make_source("qa-same", source_timezone="UTC")
        when = (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        run_csv(f"ip_address,timestamp,event_type,owner_name\n198.51.100.7,{when},assigned,VM-S\n".encode(), source)
        new_ip("198.51.100.7/24", vm_iface("vm-s"))
        result = ownership("198.51.100.7", None)
        self.assertNotIn("historical_overlap", codes(result))
        self.assertEqual(result["reuse_count"], 1)


class EvidenceBoundaryTests(TestCase):
    def setUp(self):
        self.native = get_native_source()

    def stored(self, ip, event_type, when, fingerprint, **fields):
        return HistoricalIPEvent.objects.create(
            source=self.native, ip_address=ip, event_type=event_type, timestamp=when, fingerprint=fingerprint,
            **fields,
        )

    def test_observed_and_undated_events_set_no_boundaries(self):
        iface = vm_iface("vm-obs")
        vm_pk = iface.virtual_machine.pk
        ip = new_ip("192.0.2.50/24", iface)
        observed_at = timezone.now()
        self.stored("192.0.2.50", "observed", observed_at, "qa-obs-1", evidence="observed", owner_name="vm-obs",
                    owner_type="virtualmachine", owner_object_type=VM, owner_object_id=vm_pk)
        edit(ip, assigned_object=None)
        csv = make_source("qa-undated", source_timezone="UTC")
        HistoricalIPEvent.objects.create(
            source=csv, ip_address="192.0.2.50", event_type="assigned", timestamp=timezone.now(), undated=True,
            owner_name="vm-z", fingerprint="qa-undated-1", evidence="imported",
        )
        result = ownership("192.0.2.50", None)
        (period,) = result["periods"]
        self.assertEqual(period["owner_name"], "vm-obs")
        self.assertEqual(period["start_event"]["event_type"], "created")
        self.assertEqual(period["end_reason"], "unassigned")
        self.assertEqual(period["last_confirmed"], observed_at)
        self.assertEqual([u["owner_name"] for u in result["undated"]], ["vm-z"])
        self.assertEqual(result["reuse_count"], 1)

    def test_observation_only_gives_inexact_low_confidence_start(self):
        observed_at = timezone.now()
        self.stored("192.0.2.51", "observed", observed_at, "qa-obs-2", evidence="observed", owner_name="vm-seen",
                    owner_type="virtualmachine", owner_object_type=VM, owner_object_id=999001)
        (period,) = ownership("192.0.2.51", None)["periods"]
        self.assertFalse(period["start_exact"])
        self.assertEqual((period["start"], period["confidence"]), (observed_at, "low"))
        earlier = owner_at("192.0.2.51", observed_at - timedelta(days=30), None)
        self.assertEqual(earlier["status"], "candidates")
        self.assertEqual([c["name"] for c in earlier["candidates"]], ["vm-seen"])
        self.assertEqual(owner_at("192.0.2.51", observed_at, None)["status"], "owner")

    def test_release_without_earlier_events_opens_at_or_before(self):
        when = timezone.now()
        self.stored("192.0.2.52", "deleted", when, "qa-del-1", owner_name="vm-old-ret",
                    owner_type="virtualmachine", owner_object_type=VM, owner_object_id=999002)
        (period,) = ownership("192.0.2.52", None)["periods"]
        self.assertFalse(period["start_exact"])
        self.assertEqual((period["start"], period["end"], period["end_reason"]), (when, when, "deleted"))

    def test_current_provenance_boundary_is_low_confidence(self):
        self.stored("192.0.2.53", "assigned", timezone.now(), "qa-cur-1", owner_name="vm-cur",
                    owner_type="virtualmachine", owner_object_type=VM, owner_object_id=999003,
                    identity_provenance="current")
        (period,) = ownership("192.0.2.53", None)["periods"]
        self.assertEqual(period["confidence"], "low")

    def test_unknown_state_open_period_owner_gone(self):
        self.stored("192.0.2.54", "assigned", timezone.now(), "qa-unk-1", owner_name="vm-vanished",
                    owner_type="virtualmachine", owner_object_type=VM, owner_object_id=999004)
        result = ownership("192.0.2.54", None)
        self.assertIn("unknown_state", codes(result))
        self.assertIn("stale_assignment", codes(result))

    def test_current_assignment_conflict(self):
        new_ip("192.0.2.55/24", vm_iface("vm-c1"))
        new_ip("192.0.2.55/25", vm_iface("vm-c2"))
        result = ownership("192.0.2.55", None)
        self.assertIn("current_assignment", codes(result, kind="conflict"))
        self.assertEqual(len(result["current"]), 2)

    def test_query_count_is_bounded(self):
        def seed(ip, count):
            for i in range(count):
                self.stored(
                    ip, "assigned" if i % 2 == 0 else "unassigned", timezone.now() - timedelta(hours=count - i),
                    f"qa-q-{ip}-{i}", owner_name=f"vm-{i // 2}", owner_type="virtualmachine",
                    owner_object_type=VM, owner_object_id=990000 + i // 2,
                )

        seed("192.0.2.60", 6)
        seed("192.0.2.61", 50)
        ownership("192.0.2.62", None)  # warm caches (content types, native source)
        counts = []
        for ip in ("192.0.2.60", "192.0.2.61"):
            with CaptureQueriesContext(connection) as ctx:
                result = ownership(ip, None, at=timezone.now())
            counts.append(len(ctx.captured_queries))
        self.assertEqual(result["reuse_count"], 25)
        self.assertLessEqual(counts[1], counts[0] + 1, counts)
        self.assertLessEqual(counts[1], 12, counts)


class RestrictedUserTests(GrantMixin, TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username="limited")
        self.a_iface = vm_iface("vm-a")
        self.b_iface = vm_iface("vm-b")
        ip = new_ip("192.0.2.70/24", self.a_iface)
        edit(ip, assigned_object=None)
        edit(IPAddress.objects.get(pk=ip.pk), assigned_object=self.b_iface)
        run_csv(b"ip_address,timestamp,event_type,owner_name\n192.0.2.70,2025-01-01T00:00:00Z,assigned,csv-host\n")

    def test_hidden_vm_gives_no_current_owner_name_or_hint(self):
        self.grant("historicalipevent", ["view"])
        self.grant("ipaddress", ["view"], app_label="ipam")
        result = ownership("192.0.2.70", self.user)
        (current,) = result["current"]
        self.assertTrue(current["assigned"])
        self.assertEqual((current["owner_name"], current["owner_object_id"]), ("", None))
        self.assertNotIn("previous_owner_present", codes(result))
        self.grant("virtualmachine", ["view"], app_label="virtualization")
        result = ownership("192.0.2.70", get_user_model().objects.get(pk=self.user.pk))
        self.assertEqual(result["current_owner"]["owner_name"], "vm-b")
        self.assertIn("previous_owner_present", codes(result))

    def test_hidden_ip_gives_no_current_entry(self):
        self.grant("historicalipevent", ["view"])
        result = ownership("192.0.2.70", self.user)
        self.assertEqual(result["current"], [])
        self.assertIsNone(result["current_owner"])

    def test_counts_only_from_visible_events(self):
        self.grant("historicalipevent", ["view"], {"source__slug": "qa-csv"})
        result = ownership("192.0.2.70", self.user)
        self.assertEqual(owners(result["periods"]), ["csv-host"])
        self.assertEqual(result["reuse_count"], 1)
        self.assertEqual(result["previous_owners"], [])

    def test_asset_lookup_is_restricted(self):
        self.assertEqual(find_by_asset("vm-a", self.user)["assets"], [])
        self.grant("historicalipevent", ["view"], {"source__slug": "qa-csv"})
        self.assertEqual(find_by_asset("vm-a", get_user_model().objects.get(pk=self.user.pk))["assets"], [])
        self.grant("historicalasset", ["view"])
        (asset,) = find_by_asset("vm-a", get_user_model().objects.get(pk=self.user.pk))["assets"]
        self.assertEqual(asset["addresses"], [])  # the address facts are events the user may not view
        self.assertTrue(HistoricalAsset.objects.filter(name="vm-a").exists())
