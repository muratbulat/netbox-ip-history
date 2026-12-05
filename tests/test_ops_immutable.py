"""
Regression tests for the operational audit (OP-01, OP-04, OP-05, OP-06): recorded native facts are
immutable, names are kept separately, the DNS name never replaces a resolved owner, and moves between
distinct assets with equal names are classified as such.

All ObjectChanges come from real NetBox 4.7 event tracking (tests.qa_helpers.tracked): interface
``object_repr`` values are bare interface names, exactly as NetBox writes them. Synthetic data only.
"""

import io

from core.models import ObjectChange
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from ipam.models import IPAddress
from tenancy.models import Tenant
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.services.query import search
from netbox_ip_history.services.timeline import (
    VMINTERFACE,
    ObjectLookup,
    change_details,
    classify_event_type,
    get_timeline,
    pending_native_changes,
)
from netbox_ip_history.signals import backfill_native_events, record_object_changes

from .helpers import make_device, make_interface, make_vm_interface
from .qa_helpers import tracked

# Every descriptive column a native event records; none may change once stored.
FACTS = (
    "ip_address", "prefix_length", "timestamp", "event_type", "source_event_type", "source_username",
    "hostname", "dns_name", "description", "owner_name", "owner_type", "interface_name", "status",
    "tenant_name", "device_name", "virtual_machine_name", "vrf_name", "vrf_rd", "vrf_id", "raw_data",
    "last_updated",
)


def ip_changes():
    return ObjectChange.objects.filter(changed_object_type__model="ipaddress").select_related(
        "changed_object_type"
    ).order_by("pk")


def rerecord_everything():
    """Every way native history can be recorded again: signal path, backfill and the command."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        record_object_changes(list(ip_changes()))
        backfill_native_events()
        call_command("import_ip_history", "--native", stdout=io.StringIO())


def facts(**filters):
    return list(HistoricalIPEvent.objects.filter(**filters).order_by("pk").values("pk", *FACTS))


def assign(ip, target):
    def run():
        ip.snapshot()
        ip.assigned_object = target
        ip.save()

    tracked(run)


class ImmutableRecordingTests(TestCase):
    """OP-01 / P2-16: re-recording never replaces stored descriptive facts."""

    def test_rerecord_after_vm_rename_keeps_old_owner_name(self):
        iface = make_vm_interface("vm-old", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.10/24", assigned_object=iface))
        vm = iface.virtual_machine
        vm.name = "vm-new"
        tracked(vm.save)

        rerecord_everything()

        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.10")
        self.assertEqual((event.owner_name, event.owner_type), ("vm-old", "virtualmachine"))

    def test_rerecord_after_vm_delete_keeps_owner_name(self):
        iface = make_vm_interface("vm-a", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.11/24", assigned_object=iface,
                                                 dns_name="vm-a.example.net"))
        tracked(iface.virtual_machine.delete)  # cascades to the IP; NetBox logs its delete
        before = facts(ip_address="192.0.2.11")
        self.assertEqual([e["owner_name"] for e in before], ["vm-a", "vm-a"])

        rerecord_everything()

        self.assertEqual(facts(ip_address="192.0.2.11"), before)

    def test_repeated_backfill_keeps_all_fields_and_record_count(self):
        tenant = Tenant.objects.create(name="ACME", slug="acme")
        iface = make_vm_interface("vm-b", "eth0")
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.12/24", tenant=tenant,
                                                      dns_name="vm-b.example.net", description="first"))
        assign(ip, iface)
        before, count = facts(), HistoricalIPEvent.objects.count()
        tenant.name = "ACME Renamed"
        tenant.save()
        iface.virtual_machine.name = "vm-b2"
        iface.virtual_machine.save()

        rerecord_everything()
        rerecord_everything()

        self.assertEqual(HistoricalIPEvent.objects.count(), count)
        self.assertEqual(facts(), before)

    def test_renamed_interface_keeps_old_interface_name_on_old_events(self):
        iface = make_vm_interface("vm-c", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.13/24", assigned_object=iface))
        iface.name = "eth9"
        tracked(iface.save)

        rerecord_everything()

        self.assertEqual(HistoricalIPEvent.objects.get(ip_address="192.0.2.13").interface_name, "eth0")

    def test_search_cache_indexes_the_stored_owner_not_the_current_one(self):
        from unittest import mock

        from extras.models import CachedValue
        from netbox.registry import registry

        from netbox_ip_history.search import HistoricalIPEventIndex

        patcher = mock.patch.dict(registry["search"], {"netbox_ip_history.historicalipevent": HistoricalIPEventIndex})
        patcher.start()
        self.addCleanup(patcher.stop)
        iface = make_vm_interface("vm-s-old", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.15/24", assigned_object=iface))
        iface.virtual_machine.name = "vm-s-new"
        iface.virtual_machine.save()

        rerecord_everything()

        owners = set(
            CachedValue.objects.filter(object_type__model="historicalipevent", field="owner_name")
            .values_list("value", flat=True)
        )
        self.assertEqual(owners, {"vm-s-old"})

    def test_live_link_is_still_refreshed(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.14/24"))
        HistoricalIPEvent.objects.filter(ip_address="192.0.2.14").update(related_netbox_ip=None)
        record_object_changes(list(ip_changes()))
        self.assertEqual(HistoricalIPEvent.objects.get(ip_address="192.0.2.14").related_netbox_ip_id, ip.pk)


class NativeCommandTests(TestCase):
    """`import_ip_history --native` records only pending changes."""

    def setUp(self):
        for i in range(3):
            tracked(lambda i=i: IPAddress.objects.create(address=f"198.51.100.{20 + i}/24"))
        HistoricalIPEvent.objects.filter(ip_address="198.51.100.20").delete()  # logged while tracking was off

    def test_dry_run_count_equals_pending(self):
        pending = pending_native_changes().count()
        self.assertEqual(pending, 1)
        out = io.StringIO()
        call_command("import_ip_history", "--native", "--dry-run", stdout=out)
        self.assertIn(f"{pending} pending ipaddress changes would be recorded", out.getvalue())
        self.assertEqual(pending_native_changes().count(), pending)

    def test_native_records_only_pending_changes(self):
        recorded = {e.pk: e.last_updated for e in HistoricalIPEvent.objects.all()}
        out = io.StringIO()
        call_command("import_ip_history", "--native", stdout=out)
        self.assertIn("Recorded 1 pending", out.getvalue())
        self.assertEqual(pending_native_changes().count(), 0)
        for pk, last_updated in recorded.items():
            self.assertEqual(HistoricalIPEvent.objects.get(pk=pk).last_updated, last_updated)


class OwnerResolutionTests(TestCase):
    """OP-04 / OP-05: the resolved owner wins; names are kept separately."""

    def test_dns_name_of_another_vm_does_not_replace_the_device_owner(self):
        iface = make_interface(make_device("srv-a"), "eth0")
        make_vm_interface("vm-x", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.30/24", assigned_object=iface, dns_name="vm-x"))

        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.30")
        self.assertEqual((event.owner_type, event.owner_name, event.device_name), ("device", "srv-a", "srv-a"))
        HistoricalIPEvent.objects.all().delete()  # the live (unrecorded) timeline path
        self.assertEqual(get_timeline("192.0.2.30")[0]["owner_name"], "srv-a")

    def test_dns_heuristic_still_applies_to_foreign_payloads(self):
        make_device("srv-z")
        payload = {"dns_name": "srv-z", "virtual_machine": {"name": "vm-z"}}
        self.assertEqual(change_details(payload, ObjectLookup([payload]))["host_name"], "srv-z")

    def test_native_hostname_is_not_derived_from_dns(self):
        iface = make_vm_interface("vm-d", "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.31/24", assigned_object=iface,
                                                 dns_name="www.example.net"))
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.31")
        self.assertEqual(event.hostname, "")
        self.assertEqual(event.dns_name, "www.example.net")
        self.assertEqual((event.virtual_machine_name, event.device_name), ("vm-d", ""))

    def test_unassigned_keeps_previous_owner(self):
        iface = make_vm_interface("vm-e", "eth0")
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.32/24", assigned_object=iface,
                                                      dns_name="www.example.net"))
        assign(ip, None)

        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.32", event_type=E.UNASSIGNED)
        self.assertEqual(
            (event.owner_name, event.owner_type, event.interface_name, event.virtual_machine_name),
            ("vm-e", "virtualmachine", "eth0", "vm-e"),
        )
        self.assertEqual(event.dns_name, "www.example.net")
        entry = next(e for e in get_timeline("192.0.2.32") if e["event_type"] == E.UNASSIGNED)
        self.assertEqual(entry["owner_name"], "vm-e")

    def test_timeline_owner_never_falls_back_to_hostname_or_dns(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.33/24", dns_name="www.example.net"))
        HistoricalIPEvent.objects.filter(ip_address="192.0.2.33").update(hostname="www.example.net")  # legacy row
        self.assertEqual(get_timeline("192.0.2.33")[0]["owner_name"], "")

    def test_host_search_matches_native_owner_names(self):
        iface = make_interface(make_device("srv-f"), "eth0")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.34/24", assigned_object=iface,
                                                 dns_name="www.example.net"))
        found = search(HistoricalIPEvent.objects.all(), "host:srv-f")
        self.assertEqual(list(found.values_list("ip_address", flat=True)), ["192.0.2.34"])
        self.assertFalse(search(HistoricalIPEvent.objects.all(), "host:www.example").exists())
        self.assertTrue(search(HistoricalIPEvent.objects.all(), "dns:www.example").exists())


class SameNameClassificationTests(TestCase):
    """OP-06: moves between distinct assets with equal names are not plain updates."""

    def moved_event(self, address, source, target):
        ip = tracked(lambda: IPAddress.objects.create(address=address, assigned_object=source))
        assign(ip, target)
        return HistoricalIPEvent.objects.filter(ip_address=address.split("/")[0]).latest("timestamp", "pk")

    def test_device_to_vm_with_same_name_is_owner_changed(self):
        device_iface = make_interface(make_device("srv1"), "eth0")
        vm_iface = make_vm_interface("srv1", "eth0")
        event = self.moved_event("192.0.2.40/24", device_iface, vm_iface)
        self.assertEqual((event.event_type, event.owner_type), (E.OWNER_CHANGED, "virtualmachine"))

    def test_same_named_vms_in_two_clusters_is_reassigned(self):
        cluster_type = ClusterType.objects.create(name="KVM", slug="kvm")
        interfaces = [
            VMInterface.objects.create(
                virtual_machine=VirtualMachine.objects.create(
                    name="dup", cluster=Cluster.objects.create(name=name, type=cluster_type)
                ),
                name="eth0",
            )
            for name in ("cl-a", "cl-b")
        ]
        event = self.moved_event("192.0.2.41/24", *interfaces)
        self.assertEqual(event.event_type, E.REASSIGNED)

    def test_interface_move_on_the_same_host_stays_interface_changed(self):
        device = make_device("srv2")
        event = self.moved_event("192.0.2.42/24", make_interface(device, "eth0"), make_interface(device, "eth1"))
        self.assertEqual(event.event_type, E.INTERFACE_CHANGED)


class ParentHookTests(SimpleTestCase):
    """OP-06 hook: a lookup that knows each interface's parent id reports a different parent as reassigned."""

    def test_differing_parent_id_is_reassigned(self):
        pre = {"assigned_object_type": "virtualization.vminterface", "assigned_object_id": 1,
               "assigned_object": {"name": "eth0", "virtual_machine": {"name": "dup"}}}
        post = {"assigned_object_type": "virtualization.vminterface", "assigned_object_id": 2,
                "assigned_object": {"name": "eth1", "virtual_machine": {"name": "dup"}}}
        lookup = ObjectLookup(resolve=False)

        def classify():
            return classify_event_type(
                "update", pre_payload=pre, post_payload=post, lookup=lookup,
                pre_details=change_details(pre, lookup), post_details=change_details(post, lookup),
            )

        self.assertEqual(classify(), E.INTERFACE_CHANGED)  # parents unknown: same host name
        lookup.parent_ids = {(VMINTERFACE, 1): 10, (VMINTERFACE, 2): 10}
        self.assertEqual(classify(), E.INTERFACE_CHANGED)
        lookup.parent_ids = {(VMINTERFACE, 1): 10, (VMINTERFACE, 2): 11}
        self.assertEqual(classify(), E.REASSIGNED)
