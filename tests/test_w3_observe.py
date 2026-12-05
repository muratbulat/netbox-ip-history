"""
Wave 3 (Phase 5, OP-09 / OP-10): inventory observation snapshot and reconciliation.

Inventory is built inside NetBox event tracking (tests.qa_helpers.tracked) where a changelog is wanted, and
outside it to model data that predates the changelog (OP-09) or changes made outside a request context (OP-10).
Synthetic data only (RFC 5737 addresses, RFC 7042 MAC addresses).
"""

import io

from core.models import Job, ObjectChange
from dcim.models import MACAddress
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ipam.models import VRF, IPAddress
from netbox.registry import registry
from tenancy.models import Tenant
from virtualization.models import Cluster, ClusterType, VirtualMachine, VMInterface

from netbox_ip_history.choices import EventTypeChoices
from netbox_ip_history.jobs import InventoryObservationJob, register_observation_job
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.services.observe import observe_inventory
from netbox_ip_history.signals import get_native_source

from .helpers import make_device, make_interface
from .qa_helpers import plugin_config, tracked

VM = "virtualization.virtualmachine"
DEVICE = "dcim.device"
TRACKING_OFF = override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))


def make_cluster(name):
    cluster_type, _ = ClusterType.objects.get_or_create(name="Hypervisor", slug="hypervisor")
    return Cluster.objects.create(name=name, type=cluster_type)


def vm_iface(name, cluster=None, iface="eth0", **vm_fields):
    """A VM with one interface, created outside event tracking (no changelog, no asset row)."""
    vm = VirtualMachine.objects.create(name=name, cluster=cluster, **vm_fields)
    return VMInterface.objects.create(virtual_machine=vm, name=iface)


def edit(obj, **changes):
    def run():
        obj.snapshot()
        for key, value in changes.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


def event_rows():
    """Every stored column of every event (to prove observation never rewrites one)."""
    return list(HistoricalIPEvent.objects.order_by("pk").values())


def observed(ip):
    return list(HistoricalIPEvent.objects.filter(ip_address=ip, event_type=EventTypeChoices.OBSERVED).order_by("pk"))


class PreChangelogInventoryTests(TestCase):
    """OP-09: an inventory with no recorded history gets one observation per address, then nothing."""

    def setUp(self):
        self.cluster = make_cluster("cl-obs")
        self.vrf = VRF.objects.create(name="vrf-obs", rd="65000:10")
        self.tenant = Tenant.objects.create(name="tenant-obs", slug="tenant-obs")
        self.vm_iface = vm_iface("vm-obs", cluster=self.cluster, serial="VM-SN-9")
        mac = MACAddress.objects.create(mac_address="00:00:5E:00:53:21", assigned_object=self.vm_iface)
        self.vm_iface.primary_mac_address = mac
        self.vm_iface.save()
        self.device = make_device("dev-obs")
        self.dev_iface = make_interface(self.device, "xe-0/0/1")
        # Created without event tracking: NetBox has no changelog for them (assigned before retention).
        self.vm_ip = IPAddress.objects.create(
            address="192.0.2.10/24", assigned_object=self.vm_iface, vrf=self.vrf, tenant=self.tenant,
            dns_name="vm-obs.example.net", status="active",
        )
        self.dev_ip = IPAddress.objects.create(address="198.51.100.10/25", assigned_object=self.dev_iface)
        self.free_ip = IPAddress.objects.create(address="203.0.113.10/24", status="reserved")

    def test_first_run_creates_one_observation_per_ip_at_observation_time(self):
        self.assertFalse(HistoricalIPEvent.objects.exists())
        before = timezone.now()
        counts = observe_inventory()
        after = timezone.now()
        self.assertEqual(counts["observed"], 3)
        self.assertEqual(counts["created"], 3)
        self.assertEqual(counts["unchanged"], 0)

        events = list(HistoricalIPEvent.objects.order_by("ip_address"))
        self.assertEqual(len(events), 3)
        native = get_native_source()
        for event in events:
            self.assertEqual(event.event_type, EventTypeChoices.OBSERVED)
            self.assertEqual(event.evidence, "observed")
            self.assertEqual(event.identity_provenance, "current")
            self.assertEqual(event.source, native)
            self.assertFalse(event.undated)
            # Never an earlier, fabricated assignment time.
            self.assertTrue(before <= event.timestamp <= after, event.timestamp)
            self.assertTrue(event.fingerprint.startswith(f"netbox-obs-{event.related_netbox_ip_id}-"))
            self.assertTrue(event.fingerprint.endswith("-0"))
            self.assertLessEqual(len(event.fingerprint), 64)

        vm_event = HistoricalIPEvent.objects.get(ip_address="192.0.2.10")
        self.assertEqual(vm_event.related_netbox_ip_id, self.vm_ip.pk)
        self.assertEqual(vm_event.prefix_length, 24)
        self.assertEqual((vm_event.vrf_id, vm_event.vrf_name, vm_event.vrf_rd), (self.vrf.pk, "vrf-obs", "65000:10"))
        self.assertEqual(vm_event.tenant_name, "tenant-obs")
        self.assertEqual((vm_event.status, vm_event.dns_name), ("active", "vm-obs.example.net"))
        self.assertEqual((vm_event.owner_type, vm_event.owner_name), ("virtualmachine", "vm-obs"))
        self.assertEqual(vm_event.virtual_machine_name, "vm-obs")
        self.assertEqual((vm_event.owner_object_type, vm_event.owner_object_id), (VM, self.vm_iface.virtual_machine_id))
        self.assertEqual((vm_event.assigned_object_type, vm_event.assigned_object_id),
                         ("virtualization.vminterface", self.vm_iface.pk))
        self.assertEqual((vm_event.interface_name, vm_event.cluster_name, vm_event.cluster_id),
                         ("eth0", "cl-obs", self.cluster.pk))
        self.assertEqual(vm_event.mac_address.upper(), "00:00:5E:00:53:21")
        self.assertEqual(vm_event.owner_identifiers, {"serial": {"value": "VM-SN-9", "provider": "netbox"}})
        self.assertEqual(vm_event.hostname, "")

        dev_event = HistoricalIPEvent.objects.get(ip_address="198.51.100.10")
        self.assertEqual((dev_event.owner_object_type, dev_event.owner_name, dev_event.device_name),
                         (DEVICE, "dev-obs", "dev-obs"))
        self.assertEqual((dev_event.vrf_id, dev_event.vrf_name, dev_event.prefix_length), (None, "", 25))
        free_event = HistoricalIPEvent.objects.get(ip_address="203.0.113.10")
        self.assertEqual((free_event.owner_name, free_event.owner_object_id, free_event.status), ("", None, "reserved"))

    def test_second_run_creates_nothing(self):
        observe_inventory()
        rows = event_rows()
        counts = observe_inventory()
        self.assertEqual((counts["observed"], counts["created"], counts["unchanged"]), (3, 0, 3))
        self.assertEqual(event_rows(), rows)

    def test_change_outside_a_request_is_reconciled(self):
        """OP-10: QuerySet.update() writes no ObjectChange; the next observation records the new state."""
        observe_inventory()
        first = observed("192.0.2.10")[0]
        changes = ObjectChange.objects.count()
        IPAddress.objects.filter(pk=self.vm_ip.pk).update(dns_name="renamed.example.net")
        self.assertEqual(ObjectChange.objects.count(), changes)  # invisible to the changelog

        counts = observe_inventory()
        self.assertEqual((counts["created"], counts["unchanged"]), (1, 2))
        events = observed("192.0.2.10")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1].dns_name, "renamed.example.net")
        self.assertTrue(events[1].fingerprint.endswith(f"-{first.pk}"))
        self.assertGreater(events[1].timestamp, first.timestamp)
        self.assertEqual(observe_inventory()["created"], 0)

    def test_owner_renamed_outside_a_request_is_reconciled(self):
        observe_inventory()
        VirtualMachine.objects.filter(pk=self.vm_iface.virtual_machine_id).update(name="vm-obs-renamed")
        self.assertEqual(observe_inventory()["created"], 1)
        self.assertEqual(observed("192.0.2.10")[-1].owner_name, "vm-obs-renamed")

    def test_dry_run_writes_nothing(self):
        changes, jobs = ObjectChange.objects.count(), Job.objects.count()
        counts = observe_inventory(dry_run=True)
        self.assertEqual((counts["observed"], counts["created"], counts["unchanged"]), (3, 3, 0))
        self.assertEqual(counts["assets_seeded"], 2)
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.assertFalse(HistoricalAsset.objects.exists())
        self.assertEqual((ObjectChange.objects.count(), Job.objects.count()), (changes, jobs))

    def test_assets_are_seeded_without_change_records(self):
        changes = ObjectChange.objects.count()
        before = timezone.now()
        counts = observe_inventory()
        self.assertEqual(counts["assets_seeded"], 2)
        self.assertEqual(ObjectChange.objects.count(), changes)

        vm_asset = HistoricalAsset.objects.get(object_type=VM, object_id=self.vm_iface.virtual_machine_id)
        self.assertEqual(vm_asset.source, get_native_source())
        self.assertEqual(vm_asset.name, "vm-obs")
        self.assertEqual(len(vm_asset.names), 1)
        self.assertEqual(vm_asset.names[0]["name"], "vm-obs")
        self.assertEqual(vm_asset.names[0]["evidence"], "observed")
        self.assertGreaterEqual(vm_asset.first_seen, before)
        self.assertEqual(vm_asset.last_observed, vm_asset.first_seen)
        self.assertEqual(vm_asset.names[0]["first_seen"], vm_asset.first_seen.isoformat())
        self.assertIsNone(vm_asset.created_time)  # creation time is unknown, never fabricated
        self.assertEqual((vm_asset.cluster_name, vm_asset.cluster_id), ("cl-obs", self.cluster.pk))
        self.assertEqual(vm_asset.status, "active")  # inventory status
        self.assertEqual(vm_asset.serial, "VM-SN-9")
        dev_asset = HistoricalAsset.objects.get(object_type=DEVICE, object_id=self.device.pk)
        self.assertEqual((dev_asset.name, dev_asset.site_name, dev_asset.role_name), ("dev-obs", "Site 1", "Role 1"))

        # A second run only refreshes last_observed; nothing is seeded again.
        rows = list(HistoricalAsset.objects.order_by("pk").values())
        counts = observe_inventory()
        self.assertEqual(counts["assets_seeded"], 0)
        after = list(HistoricalAsset.objects.order_by("pk").values())
        for old, new in zip(rows, after, strict=True):
            self.assertGreater(new.pop("last_observed"), old.pop("last_observed"))
            self.assertEqual(new, old)
        self.assertEqual(ObjectChange.objects.count(), changes)

    def test_assets_seeded_by_a_concurrent_run_are_not_counted(self):
        # OPS-D4: rows another run inserted between the existence check and the insert are skipped by
        # ignore_conflicts and must not be counted as seeded by this run.
        from unittest import mock

        from netbox_ip_history.services import observe

        vm_id = self.vm_iface.virtual_machine_id
        HistoricalAsset.objects.create(source=get_native_source(), object_type=VM, object_id=vm_id, name="vm-obs")
        with mock.patch.object(observe, "_existing_assets", return_value=set()):
            counts = observe_inventory()
        self.assertEqual(counts["assets_seeded"], 1)
        self.assertEqual(HistoricalAsset.objects.count(), 2)


class RecordedHistoryTests(TestCase):
    """Addresses whose state is already recorded by native capture are not observed again."""

    def test_recorded_state_is_unchanged(self):
        iface = tracked(lambda: VMInterface.objects.create(
            virtual_machine=VirtualMachine.objects.create(name="vm-rec"), name="eth0"))
        tracked(lambda: IPAddress.objects.create(address="192.0.2.20/24", assigned_object=iface))
        counts = observe_inventory()
        self.assertEqual((counts["created"], counts["unchanged"]), (0, 1))

    def test_release_and_move_do_not_look_like_drift(self):
        iface = tracked(lambda: VMInterface.objects.create(
            virtual_machine=VirtualMachine.objects.create(name="vm-rel"), name="eth0"))
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.21/24", assigned_object=iface))
        # Unassigned: the release event carries the previous owner; the address itself is now unowned.
        edit(ip, assigned_object=None)
        moved = tracked(lambda: IPAddress.objects.create(address="192.0.2.22/24", assigned_object=iface))
        edit(moved, address="192.0.2.23/24")
        counts = observe_inventory()
        self.assertEqual((counts["created"], counts["unchanged"]), (0, 2))

    def test_observation_never_alters_existing_events(self):
        iface = tracked(lambda: VMInterface.objects.create(
            virtual_machine=VirtualMachine.objects.create(name="vm-keep"), name="eth0"))
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.24/24", assigned_object=iface))
        edit(ip, dns_name="keep.example.net")
        rows = event_rows()
        IPAddress.objects.filter(pk=ip.pk).update(description="changed in nbshell", dns_name="shell.example.net")
        VirtualMachine.objects.filter(pk=iface.virtual_machine_id).update(name="vm-keep-new")
        self.assertEqual(observe_inventory()["created"], 1)
        self.assertEqual(event_rows()[: len(rows)], rows)
        latest = observed("192.0.2.24")[0]
        self.assertEqual((latest.owner_name, latest.dns_name), ("vm-keep-new", "shell.example.net"))
        self.assertTrue(latest.fingerprint.endswith(f"-{rows[-1]['id']}"))

    def test_recreated_address_with_deleted_history_is_observed(self):
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.25/24"))
        tracked(lambda: (ip.snapshot(), ip.delete()))
        IPAddress.objects.create(address="192.0.2.25/24")  # re-created outside a request
        self.assertEqual(observe_inventory()["created"], 1)

    def test_existing_asset_gets_last_observed_without_change_records(self):
        vm = tracked(lambda: VirtualMachine.objects.create(name="vm-asset"))
        iface = tracked(lambda: VMInterface.objects.create(virtual_machine=vm, name="eth0"))
        tracked(lambda: IPAddress.objects.create(address="192.0.2.26/24", assigned_object=iface))
        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk)
        self.assertIsNone(asset.last_observed)
        before = list(HistoricalAsset.objects.values())[0]
        changes = ObjectChange.objects.count()
        counts = observe_inventory()
        self.assertEqual(counts["assets_seeded"], 0)
        after = list(HistoricalAsset.objects.values())[0]
        self.assertIsNotNone(after.pop("last_observed"))
        before.pop("last_observed")
        self.assertEqual(after, before)
        self.assertEqual(ObjectChange.objects.count(), changes)


class ObservationQueryBoundTests(TestCase):
    def make(self, prefix, count, cluster):
        for index in range(count):
            iface = vm_iface(f"{prefix}-vm{index}", cluster=cluster)
            IPAddress.objects.create(
                address=f"192.0.2.{len(IPAddress.objects.all()) + 1}/24", assigned_object=iface,
                dns_name=f"{prefix}{index}.example.net",
            )

    def test_query_count_per_batch_is_constant(self):
        cluster = make_cluster("cl-bound")
        get_native_source()
        self.make("a", 2, cluster)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(observe_inventory(batch_size=100)["created"], 2)
        self.make("b", 15, cluster)
        with CaptureQueriesContext(connection) as large:
            counts = observe_inventory(batch_size=100)
        self.assertEqual((counts["created"], counts["unchanged"], counts["assets_seeded"]), (15, 2, 15))
        self.assertEqual(len(large.captured_queries), len(small.captured_queries),
                         "\n".join(q["sql"] for q in large.captured_queries))

    def test_batches_cover_every_address(self):
        cluster = make_cluster("cl-batch")
        self.make("c", 7, cluster)
        counts = observe_inventory(batch_size=3)
        self.assertEqual((counts["observed"], counts["created"]), (7, 7))
        self.assertEqual(observe_inventory(batch_size=2)["created"], 0)


class ObserveCommandTests(TestCase):
    def test_command_dry_run_and_apply(self):
        IPAddress.objects.create(address="192.0.2.30/24")
        out = io.StringIO()
        call_command("observe_ip_inventory", "--dry-run", stdout=out)
        self.assertIn("1 address(es) examined", out.getvalue())
        self.assertIn("dry run", out.getvalue().lower())
        self.assertFalse(HistoricalIPEvent.objects.exists())
        out = io.StringIO()
        call_command("observe_ip_inventory", "--batch-size", "10", stdout=out)
        self.assertIn("1 observation(s) recorded", out.getvalue())
        self.assertEqual(HistoricalIPEvent.objects.count(), 1)


class ObservationJobTests(TestCase):
    def setUp(self):
        IPAddress.objects.create(address="192.0.2.40/24")

    def test_job_does_nothing_without_interval_setting(self):
        job = InventoryObservationJob.enqueue(immediate=True, interval=60)
        job.refresh_from_db()
        self.assertEqual(job.status, "completed")
        self.assertFalse(HistoricalIPEvent.objects.exists())
        self.assertEqual(job.data, {"disabled": True})
        self.assertIsNone(job.interval)  # a disabled job does not reschedule itself
        self.assertFalse(Job.objects.filter(name=InventoryObservationJob.name, status="scheduled").exists())

    @override_settings(PLUGINS_CONFIG=plugin_config(observation_interval=0))
    def test_job_does_nothing_with_zero_interval(self):
        InventoryObservationJob.enqueue(immediate=True)
        self.assertFalse(HistoricalIPEvent.objects.exists())

    @override_settings(PLUGINS_CONFIG=plugin_config(observation_interval=30))
    def test_job_observes_when_enabled(self):
        job = InventoryObservationJob.enqueue(immediate=True)
        job.refresh_from_db()
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.data["created"], 1)
        self.assertEqual(HistoricalIPEvent.objects.get().event_type, EventTypeChoices.OBSERVED)

    def test_registration_is_conditional(self):
        registry["system_jobs"].pop(InventoryObservationJob, None)
        self.assertFalse(register_observation_job())
        self.assertNotIn(InventoryObservationJob, registry["system_jobs"])
        with override_settings(PLUGINS_CONFIG=plugin_config(observation_interval="junk")):
            self.assertFalse(register_observation_job())
        with override_settings(PLUGINS_CONFIG=plugin_config(observation_interval=45)):
            try:
                self.assertTrue(register_observation_job())
                self.assertEqual(registry["system_jobs"][InventoryObservationJob], {"interval": 45})
            finally:
                registry["system_jobs"].pop(InventoryObservationJob, None)


@TRACKING_OFF
class TrackingOffTests(TestCase):
    def test_observation_works_with_tracking_off(self):
        IPAddress.objects.create(address="192.0.2.50/24")
        self.assertEqual(observe_inventory()["created"], 1)
