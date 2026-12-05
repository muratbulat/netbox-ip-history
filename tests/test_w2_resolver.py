"""
Wave 2 (Phase 2 + 3): time-aware name resolution, identity population and address transitions.

Every ObjectChange comes from real NetBox 4.7 event tracking (tests.qa_helpers.tracked): interface
``object_repr`` values are bare interface names and parents are only known by id, exactly as NetBox writes
them. "Tracking off" means the plugin does not record events while NetBox still writes its changelog (the
situation the native backfill and the live timeline exist for). Synthetic data only (RFC 5737, RFC 7042).
"""

import io

from core.models import ObjectChange, ObjectType
from dcim.models import Interface, MACAddress
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from extras.models import CustomField
from ipam.models import IPAddress
from users.models import ObjectPermission
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history import signals
from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.choices import ProvenanceChoices as P
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.services.history_state import HistoryResolver
from netbox_ip_history.services.timeline import (
    get_timeline,
    native_events,
    pending_native_changes,
    search_events,
)
from netbox_ip_history.signals import backfill_native_events, record_object_changes

from .helpers import make_device
from .qa_helpers import plugin_config, tracked

VM = "virtualization.virtualmachine"
TRACKING_OFF = override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))
IDENTITY = (
    "ip_address", "event_type", "owner_name", "owner_type", "interface_name", "virtual_machine_name",
    "device_name", "evidence", "identity_provenance", "assigned_object_type", "assigned_object_id",
    "owner_object_type", "owner_object_id", "cluster_name", "cluster_id", "mac_address", "owner_identifiers",
    "counterpart_ip_address", "fingerprint", "source_record_id", "timestamp", "last_updated", "raw_data",
)


def ip_changes():
    return ObjectChange.objects.filter(changed_object_type__model="ipaddress").select_related(
        "changed_object_type"
    ).order_by("pk")


def stored(ip):
    return list(HistoricalIPEvent.objects.filter(ip_address=ip).order_by("timestamp", "pk"))


def make_cluster(name):
    cluster_type, _ = ClusterType.objects.get_or_create(name="Hypervisor", slug="hypervisor")
    return Cluster.objects.create(name=name, type=cluster_type)


def vm_iface(name, cluster=None, iface="eth0", with_changelog=True, **vm_fields):
    """A VM with one interface, created inside (with_changelog) or outside NetBox event tracking."""

    def run():
        vm = VirtualMachine.objects.create(name=name, cluster=cluster, **vm_fields)
        return VMInterface.objects.create(virtual_machine=vm, name=iface)

    return tracked(run) if with_changelog else run()


def new_ip(address, target=None, **fields):
    return tracked(lambda: IPAddress.objects.create(address=address, assigned_object=target, **fields))


def edit(obj, **changes):
    def run():
        obj.snapshot()
        for key, value in changes.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


def give_primary_mac(iface, mac):
    mac = MACAddress.objects.create(mac_address=mac, assigned_object=iface)
    iface.primary_mac_address = mac
    iface.save()
    return mac


class ResolverStateTests(TestCase):
    """HistoryResolver.state_at(): changelog as of T, then the live row, else unknown."""

    def test_state_at_uses_changelog_before_and_after_t(self):
        iface = vm_iface("vm-old")
        vm = iface.virtual_machine
        ip = new_ip("192.0.2.60/24", iface)
        create = ip_changes().get(changed_object_id=ip.pk)
        edit(vm, name="vm-new")
        rename = ObjectChange.objects.filter(changed_object_type__model="virtualmachine").latest("time")

        resolver = HistoryResolver([create])
        self.assertEqual(resolver.state_at(VM, vm.pk, create.time)[0]["name"], "vm-old")
        self.assertEqual(resolver.state_at(VM, vm.pk, create.time)[1], P.CHANGELOG)
        self.assertEqual(resolver.state_at(VM, vm.pk, rename.time)[0]["name"], "vm-new")

    def test_state_at_earliest_later_change_prechange_data(self):
        iface = vm_iface("vm-a", with_changelog=False)
        vm = iface.virtual_machine
        ip = new_ip("192.0.2.61/24", iface)
        edit(vm, name="vm-b")
        create = ip_changes().get(changed_object_id=ip.pk)
        payload, provenance = HistoryResolver([create]).state_at(VM, vm.pk, create.time)
        self.assertEqual((payload["name"], provenance), ("vm-a", P.CHANGELOG))

    def test_state_at_deleted_object_keeps_name_until_deletion(self):
        iface = vm_iface("vm-del", with_changelog=False)
        vm_pk = iface.virtual_machine.pk
        ip = new_ip("192.0.2.62/24", iface)
        create = ip_changes().get(changed_object_id=ip.pk)
        tracked(iface.virtual_machine.delete)
        delete = ObjectChange.objects.get(changed_object_type__model="virtualmachine", action="delete")
        resolver = HistoryResolver([create])
        payload, provenance = resolver.state_at(VM, vm_pk, delete.time)
        self.assertEqual((payload["name"], provenance), ("vm-del", P.CHANGELOG))

    def test_state_at_live_row_without_changelog_is_current(self):
        iface = vm_iface("vm-live", with_changelog=False)
        ip = new_ip("192.0.2.63/24", iface)
        create = ip_changes().get(changed_object_id=ip.pk)
        payload, provenance = HistoryResolver([create]).state_at(VM, iface.virtual_machine.pk, create.time)
        self.assertEqual((payload["name"], provenance), ("vm-live", P.CURRENT))
        self.assertEqual(HistoryResolver([create]).state_at(VM, 987654, create.time), (None, P.UNKNOWN))

    def test_constant_query_count(self):
        def build(prefix, base, count):
            last = ObjectChange.objects.order_by("pk").last()
            with TRACKING_OFF:
                for i in range(count):
                    iface = vm_iface(f"{prefix}-vm{i}", cluster=make_cluster(f"{prefix}-c{i}"))
                    tracked(lambda iface=iface, i=i: give_primary_mac(iface, f"00:00:5E:00:53:{base + i:02X}"))
                    new_ip(f"198.51.100.{base + i}/24", iface)
                    edit(iface.virtual_machine, name=f"{prefix}-vm{i}-renamed")
            return list(ip_changes().filter(pk__gt=last.pk if last else 0))

        def resolve_all(changes):
            resolver = HistoryResolver(changes)
            return [resolver.identity(change.postchange_data, change.time) for change in changes]

        one, twenty = build("a", 10, 1), build("b", 20, 20)
        self.assertEqual((len(one), len(twenty)), (1, 20))
        resolve_all(one)  # warm the content type cache
        with CaptureQueriesContext(connection) as small:
            resolve_all(one)
        with self.assertNumQueries(len(small.captured_queries)):
            identities = resolve_all(twenty)
        self.assertEqual(sorted(i["owner_name"] for i in identities), sorted(f"b-vm{i}" for i in range(20)))
        self.assertTrue(all(i["cluster_name"] and i["mac_address"] for i in identities))
        self.assertEqual({i["provenance"] for i in identities}, {P.CHANGELOG})


class LiveCaptureIdentityTests(TestCase):
    """The signal path records current objects (the state at change time) with provenance `recorded`."""

    def test_vm_identity_is_recorded(self):
        cluster = make_cluster("cl-live")
        iface = vm_iface("vm-id", cluster=cluster, with_changelog=False, serial="VM-SN-1")
        give_primary_mac(iface, "00:00:5E:00:53:01")
        new_ip("192.0.2.70/24", iface)
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.70")
        self.assertEqual(event.evidence, "change")
        self.assertEqual(event.identity_provenance, P.RECORDED)
        self.assertEqual((event.assigned_object_type, event.assigned_object_id),
                         ("virtualization.vminterface", iface.pk))
        self.assertEqual((event.owner_object_type, event.owner_object_id), (VM, iface.virtual_machine.pk))
        self.assertEqual((event.cluster_name, event.cluster_id), ("cl-live", cluster.pk))
        self.assertEqual(event.mac_address.upper(), "00:00:5E:00:53:01")
        self.assertEqual(event.owner_identifiers, {"serial": {"value": "VM-SN-1", "provider": "netbox"}})

    def test_device_identity_and_identifiers(self):
        device = make_device("srv-id")
        device.serial, device.asset_tag = "DEV-SN-1", "AT-1"
        device.save()
        iface = Interface.objects.create(device=device, name="eth0", type="1000base-t")
        new_ip("192.0.2.71/24", iface)
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.71")
        self.assertEqual((event.owner_object_type, event.owner_object_id, event.owner_name),
                         ("dcim.device", device.pk, "srv-id"))
        self.assertEqual((event.assigned_object_type, event.interface_name), ("dcim.interface", "eth0"))
        self.assertEqual(event.owner_identifiers, {
            "serial": {"value": "DEV-SN-1", "provider": "netbox"},
            "asset_tag": {"value": "AT-1", "provider": "netbox"},
        })

    def test_release_carries_previous_owner_identity(self):
        cluster = make_cluster("cl-rel")
        iface = vm_iface("vm-rel", cluster=cluster)
        give_primary_mac(iface, "00:00:5E:00:53:02")
        ip = new_ip("192.0.2.72/24", iface)
        edit(ip, assigned_object=None)
        tracked(IPAddress.objects.get(pk=ip.pk).delete)
        created, unassigned, deleted = stored("192.0.2.72")
        self.assertEqual([e.event_type for e in (created, unassigned, deleted)], [E.CREATED, E.UNASSIGNED, E.DELETED])
        for field in ("owner_name", "owner_object_id", "assigned_object_id", "cluster_name", "mac_address"):
            self.assertEqual(getattr(unassigned, field), getattr(created, field), field)
        self.assertEqual(unassigned.owner_object_id, iface.virtual_machine.pk)
        self.assertEqual((deleted.owner_name, deleted.owner_object_id), ("", None))

    @override_settings(PLUGINS_CONFIG=plugin_config(identity_custom_fields={
        "vm_uuid": {"model": VM, "custom_field": "vm_uuid", "provider": "hypervisor"},
    }))
    def test_identity_custom_fields_copies_only_configured_field(self):
        for name in ("vm_uuid", "secret_note"):
            field = CustomField.objects.create(name=name, type="text")
            field.object_types.set([ObjectType.objects.get_for_model(VirtualMachine)])
        iface = vm_iface("vm-cf", with_changelog=False)
        vm = iface.virtual_machine
        vm.custom_field_data = {"vm_uuid": "4c3d2b1a-0000-4000-8000-000000000001", "secret_note": "do not copy"}
        vm.save()
        new_ip("192.0.2.73/24", iface)
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.73")
        self.assertEqual(event.owner_identifiers, {
            "vm_uuid": {"value": "4c3d2b1a-0000-4000-8000-000000000001", "provider": "hypervisor"},
        })

    def test_identity_fields_are_insert_only(self):
        self.assertEqual(signals._UPSERT_FIELDS, ("related_netbox_ip",))


class BackfillAsOfChangeTimeTests(TestCase):
    """OP-02 / F5: changes recorded later resolve names as of change time, from the changelog."""

    def test_backfill_after_vm_rename_stores_old_name(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-old")
            new_ip("192.0.2.80/24", iface)
            edit(iface.virtual_machine, name="vm-new")
        self.assertFalse(HistoricalIPEvent.objects.exists())

        backfill_native_events()

        (event,) = stored("192.0.2.80")
        self.assertEqual((event.owner_name, event.virtual_machine_name, event.owner_type),
                         ("vm-old", "vm-old", "virtualmachine"))
        self.assertEqual(event.identity_provenance, P.CHANGELOG)
        self.assertEqual((event.owner_object_type, event.owner_object_id), (VM, iface.virtual_machine.pk))
        self.assertEqual((event.assigned_object_type, event.assigned_object_id, event.interface_name),
                         ("virtualization.vminterface", iface.pk, "eth0"))
        self.assertEqual(event.evidence, "change")

    def deleted_vm_scenario(self, address):
        with TRACKING_OFF:
            iface = vm_iface("vm-gone", with_changelog=False)
            vm_pk = iface.virtual_machine.pk
            new_ip(address, iface)
            tracked(iface.virtual_machine.delete)  # cascades to interface and IP; NetBox logs each delete
        return vm_pk

    def test_backfill_after_vm_delete_stores_deleted_name_and_id(self):
        vm_pk = self.deleted_vm_scenario("192.0.2.81/24")
        backfill_native_events()
        created, deleted = stored("192.0.2.81")
        self.assertEqual((created.event_type, deleted.event_type), (E.CREATED, E.DELETED))
        for event in (created, deleted):
            self.assertEqual((event.owner_name, event.owner_object_id, event.interface_name),
                             ("vm-gone", vm_pk, "eth0"))
            self.assertEqual(event.identity_provenance, P.CHANGELOG)

    def test_live_entry_before_backfill_shows_deleted_name(self):
        vm_pk = self.deleted_vm_scenario("192.0.2.82/24")
        entries = sorted(native_events("192.0.2.82"), key=lambda e: e["timestamp"])
        self.assertEqual([e["event_type"] for e in entries], [E.CREATED, E.DELETED])
        for entry in entries:
            self.assertEqual((entry["owner_name"], entry["owner_object_id"], entry["interface_name"]),
                             ("vm-gone", vm_pk, "eth0"))
            self.assertEqual((entry["provenance"], entry["owner_object_type"]), (P.CHANGELOG, VM))

    def test_live_entry_after_vm_rename_shows_old_name(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-was")
            new_ip("192.0.2.83/24", iface)
            edit(iface.virtual_machine, name="vm-is")
        (entry,) = get_timeline("192.0.2.83")
        self.assertEqual((entry["owner_name"], entry["provenance"]), ("vm-was", P.CHANGELOG))

    def test_same_named_vms_in_two_clusters_have_distinct_identity(self):
        with TRACKING_OFF:
            first = vm_iface("dup", cluster=make_cluster("cl-1"))
            second = vm_iface("dup", cluster=make_cluster("cl-2"))
            new_ip("192.0.2.84/24", first)
            new_ip("192.0.2.85/24", second)
        backfill_native_events()
        (a,), (b,) = stored("192.0.2.84"), stored("192.0.2.85")
        self.assertEqual((a.owner_name, b.owner_name), ("dup", "dup"))
        self.assertNotEqual(a.owner_object_id, b.owner_object_id)
        self.assertEqual((a.cluster_name, b.cluster_name), ("cl-1", "cl-2"))
        self.assertEqual((a.cluster_id, b.cluster_id), (first.virtual_machine.cluster_id,
                                                         second.virtual_machine.cluster_id))

    def test_moving_between_same_named_vms_is_reassigned(self):
        with TRACKING_OFF:
            first = vm_iface("twin", cluster=make_cluster("cl-a"), iface="eth0")
            second = vm_iface("twin", cluster=make_cluster("cl-b"), iface="eth1")
            ip = new_ip("192.0.2.86/24", first)
            edit(ip, assigned_object=second)
        backfill_native_events()
        self.assertEqual([e.event_type for e in stored("192.0.2.86")], [E.CREATED, E.REASSIGNED])

    def test_deleted_and_recreated_vm_with_same_name_has_new_identity(self):
        with TRACKING_OFF:
            old = vm_iface("same")
            old_pk = old.virtual_machine.pk
            new_ip("192.0.2.87/24", old)
            tracked(old.virtual_machine.delete)
            new = vm_iface("same")
            new_ip("192.0.2.87/24", new)
        backfill_native_events()
        events = stored("192.0.2.87")
        self.assertEqual([e.event_type for e in events], [E.CREATED, E.DELETED, E.CREATED])
        self.assertEqual([e.owner_name for e in events], ["same"] * 3)
        self.assertEqual([e.owner_object_id for e in events], [old_pk, old_pk, new.virtual_machine.pk])
        self.assertNotEqual(old_pk, new.virtual_machine.pk)

    def test_replaying_backfill_and_native_command_changes_nothing(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-r", cluster=make_cluster("cl-r"))
            give_primary_mac(iface, "00:00:5E:00:53:03")
            ip = new_ip("192.0.2.88/24", iface)
            edit(ip, address="192.0.2.89/24")
            edit(iface.virtual_machine, name="vm-r2")
        backfill_native_events()
        before = list(HistoricalIPEvent.objects.order_by("pk").values("pk", *IDENTITY))
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                backfill_native_events()
                call_command("import_ip_history", "--native", stdout=io.StringIO())
                record_object_changes(list(ip_changes()))
        self.assertEqual(list(HistoricalIPEvent.objects.order_by("pk").values("pk", *IDENTITY)), before)
        self.assertEqual(len(before), 3)  # created, moved_away, moved_here


class AddressTransitionTests(TestCase):
    """OP-03: an address (or VRF) change is a departure from the old address and an arrival at the new one."""

    def move(self):
        source = vm_iface("vm-src")
        target = vm_iface("vm-dst")
        ip = new_ip("192.0.2.90/24", source)
        edit(ip, address="192.0.2.91/24", assigned_object=target)
        change = ip_changes().filter(action="update").get()
        return source, target, change

    def assert_move(self, old_timeline, new_timeline, change, source, target):
        self.assertEqual([e["event_type"] for e in old_timeline], [E.CREATED, E.MOVED_AWAY])
        away = old_timeline[-1]
        self.assertEqual((away["counterpart_ip"], away["owner_name"], away["owner_object_id"]),
                         ("192.0.2.91", "vm-src", source.virtual_machine.pk))
        self.assertEqual([e["event_type"] for e in new_timeline], [E.MOVED_HERE])
        here = new_timeline[0]
        self.assertEqual((here["counterpart_ip"], here["owner_name"], here["owner_object_id"]),
                         ("192.0.2.90", "vm-dst", target.virtual_machine.pk))
        self.assertEqual(away["timestamp"], change.time)

    def test_recorded_move_yields_two_facts(self):
        source, target, change = self.move()
        away = HistoricalIPEvent.objects.get(fingerprint=f"netbox-oc-{change.pk}-from")
        here = HistoricalIPEvent.objects.get(fingerprint=f"netbox-oc-{change.pk}")
        self.assertEqual((away.ip_address, away.event_type, away.counterpart_ip_address),
                         ("192.0.2.90", E.MOVED_AWAY, "192.0.2.91"))
        self.assertEqual((here.ip_address, here.event_type, here.counterpart_ip_address),
                         ("192.0.2.91", E.MOVED_HERE, "192.0.2.90"))
        self.assertEqual((away.source_record_id, here.source_record_id), (str(change.pk), str(change.pk)))
        self.assert_move(get_timeline("192.0.2.90", oldest_first=True), get_timeline("192.0.2.91", oldest_first=True),
                         change, source, target)
        self.assertFalse(pending_native_changes().filter(pk=change.pk).exists())
        # Not duplicated by the live merge for either address.
        self.assertEqual(len(get_timeline("192.0.2.90")), 2)

    def test_unrecorded_move_shows_both_facts_live(self):
        with TRACKING_OFF:
            source, target, change = self.move()
        self.assertTrue(pending_native_changes().filter(pk=change.pk).exists())
        self.assert_move(get_timeline("192.0.2.90", oldest_first=True), get_timeline("192.0.2.91", oldest_first=True),
                         change, source, target)

    def test_search_by_old_address_finds_the_move(self):
        self.move()
        self.assertIn(E.MOVED_AWAY, [e.event_type for e in search_events("192.0.2.90")])

    def test_prefix_length_change_stays_single_update(self):
        ip = new_ip("192.0.2.92/24")
        edit(ip, address="192.0.2.92/25")
        events = stored("192.0.2.92")
        self.assertEqual([e.event_type for e in events], [E.CREATED, E.UPDATED])
        self.assertIsNone(events[1].counterpart_ip_address)

    def test_vrf_change_is_a_transition(self):
        from ipam.models import VRF

        red = VRF.objects.create(name="RED")
        ip = new_ip("192.0.2.93/24")
        edit(ip, vrf=red)
        events = stored("192.0.2.93")
        self.assertEqual([e.event_type for e in events], [E.CREATED, E.MOVED_AWAY, E.MOVED_HERE])
        self.assertEqual([e.vrf_id for e in events], [None, None, red.pk])


@override_settings(EXEMPT_VIEW_PERMISSIONS=[])
class SnapshotPermissionTests(TestCase):
    """OP-17: current-inventory names on live entries follow the device/VM view permission."""

    def setUp(self):
        self.user = get_user_model().objects.create(username="restricted")
        self.grant("core", "objectchange")

    def grant(self, app_label, model):
        permission = ObjectPermission.objects.create(name=f"view-{app_label}-{model}", actions=["view"])
        permission.object_types.add(ObjectType.objects.get(app_label=app_label, model=model))
        permission.users.add(self.user)

    def scenario(self):
        with TRACKING_OFF:
            current = vm_iface("vm-current", with_changelog=False)  # name known only from the live row
            history = vm_iface("vm-history")  # name known from the changelog
            new_ip("192.0.2.100/24", current)
            new_ip("192.0.2.101/24", history)

    def test_current_name_hidden_without_vm_permission(self):
        self.scenario()
        (entry,) = native_events("192.0.2.100", user=self.user)
        self.assertEqual((entry["owner_name"], entry["owner_object_id"], entry["provenance"]), ("", None, P.UNKNOWN))
        self.assertEqual(entry["interface_name"], "")

    def test_current_name_shown_with_vm_permission(self):
        self.scenario()
        self.grant("virtualization", "virtualmachine")
        (entry,) = native_events("192.0.2.100", user=self.user)
        self.assertEqual((entry["owner_name"], entry["provenance"]), ("vm-current", P.CURRENT))

    def test_changelog_name_shown_without_vm_permission(self):
        self.scenario()
        (entry,) = native_events("192.0.2.101", user=self.user)
        self.assertEqual((entry["owner_name"], entry["provenance"]), ("vm-history", P.CHANGELOG))

    def test_current_cluster_and_mac_follow_their_permissions(self):
        cluster = make_cluster("cl-hidden")  # no changelog: its name is a current detail
        with TRACKING_OFF:
            iface = vm_iface("vm-hist2", cluster=cluster)
            mac = MACAddress.objects.create(mac_address="00:00:5E:00:53:10", assigned_object=iface)
            edit(iface, primary_mac_address=mac)  # the interface's changelog names the MAC by id only
            new_ip("192.0.2.102/24", iface)
        (entry,) = native_events("192.0.2.102", user=self.user)
        self.assertEqual((entry["owner_name"], entry["cluster"], entry["mac_address"]), ("vm-hist2", "", ""))
        self.grant("virtualization", "cluster")
        self.grant("dcim", "macaddress")
        user = get_user_model().objects.get(pk=self.user.pk)  # fresh permission cache
        (entry,) = native_events("192.0.2.102", user=user)
        self.assertEqual((entry["cluster"], entry["mac_address"].upper()), ("cl-hidden", "00:00:5E:00:53:10"))

    def test_background_recording_stores_current_name_with_provenance(self):
        self.scenario()
        backfill_native_events()
        (event,) = stored("192.0.2.100")
        self.assertEqual((event.owner_name, event.identity_provenance), ("vm-current", P.CURRENT))


class TimelineEntryKeysTests(TestCase):
    KEYS = ("evidence", "provenance", "owner_object_type", "owner_object_id", "cluster", "counterpart_ip")

    def test_stored_and_live_entries_expose_identity(self):
        cluster = make_cluster("cl-keys")
        iface = vm_iface("vm-keys", cluster=cluster)
        new_ip("192.0.2.110/24", iface)
        with TRACKING_OFF:
            new_ip("192.0.2.111/24", iface)
        (stored_entry,) = get_timeline("192.0.2.110")
        (live_entry,) = get_timeline("192.0.2.111")
        for entry in (stored_entry, live_entry):
            self.assertTrue(set(self.KEYS) <= entry.keys())
            self.assertEqual((entry["evidence"], entry["cluster"], entry["owner_object_type"]),
                             ("change", "cl-keys", VM))
            self.assertEqual(entry["owner_object_id"], iface.virtual_machine.pk)
        self.assertEqual(stored_entry["provenance"], P.RECORDED)
        self.assertEqual(live_entry["provenance"], P.CHANGELOG)
