"""
W2-assets: durable lifecycle records (HistoricalAsset) for NetBox devices and virtual machines.

Every ObjectChange comes from real NetBox 4.7 event tracking (tests.qa_helpers.tracked). Synthetic data only.
"""

import io
import itertools

from core.models import ObjectChange, ObjectType
from dcim.models import Device, Location, Site
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase, override_settings
from extras.models import CustomField
from tenancy.models import Tenant
from virtualization.models import Cluster, ClusterType, VirtualMachine

from netbox_ip_history.models import HistoricalAsset
from netbox_ip_history.services.assets import apply_asset_changes
from netbox_ip_history.signals import get_native_source

from .helpers import make_device
from .qa_helpers import plugin_config, tracked

VM = "virtualization.virtualmachine"
DEVICE = "dcim.device"

# Everything apply_asset_changes() maintains; replay must leave all of it unchanged.
STATE = (
    "pk", "source_id", "object_type", "object_id", "name", "names", "cluster_name", "cluster_id", "site_name",
    "location_name", "tenant_name", "role_name", "status", "statuses", "serial", "identifiers", "created_time",
    "deleted_time", "deleted_by", "deleted_change_id", "first_seen", "last_seen",
)


def asset_changes():
    types = [ContentType.objects.get_for_model(m).pk for m in (VirtualMachine, Device)]
    return list(
        ObjectChange.objects.filter(changed_object_type_id__in=types).select_related("changed_object_type").order_by("pk")
    )


def state():
    return list(HistoricalAsset.objects.order_by("pk").values(*STATE))


def update(obj, **fields):
    def run():
        obj.snapshot()
        for key, value in fields.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


def delete_tracked(obj, username="operator"):
    """Delete as NetBox's views do: snapshot first, so the change carries the current state."""

    def run():
        obj.snapshot()
        obj.delete()

    tracked(run, username=username)


def create_vm(name, **fields):
    return tracked(lambda: VirtualMachine.objects.create(name=name, **fields))


class AssetLifecycleTests(TestCase):
    def test_vm_renamed_twice_keeps_three_names_in_order(self):
        vm = create_vm("vm-a")
        update(vm, name="vm-b")
        update(vm, name="vm-c")

        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk)
        self.assertEqual([entry["name"] for entry in asset.names], ["vm-a", "vm-b", "vm-c"])
        self.assertTrue(all(entry["evidence"] == "change" for entry in asset.names))
        self.assertEqual(asset.name, "vm-c")
        self.assertEqual(asset.source, get_native_source())
        changes = asset_changes()
        # vm-a was seen from its creation until the first rename; vm-b from that rename until the second.
        self.assertEqual(asset.names[0]["first_seen"], changes[0].time.isoformat())
        self.assertEqual(asset.names[0]["last_seen"], changes[1].time.isoformat())
        self.assertEqual(asset.names[1]["first_seen"], changes[1].time.isoformat())
        self.assertEqual(asset.names[1]["last_seen"], changes[2].time.isoformat())
        self.assertEqual(asset.created_time, changes[0].time)
        self.assertEqual(asset.first_seen, changes[0].time)
        self.assertEqual(asset.last_seen, changes[2].time)

    def test_vm_deleted_records_time_and_user_and_keeps_name(self):
        vm = create_vm("vm-gone")
        pk = vm.pk
        delete_tracked(vm, username="remover")

        asset = HistoricalAsset.objects.get(object_type=VM, object_id=pk)
        delete = ObjectChange.objects.get(
            changed_object_id=pk, action="delete", changed_object_type__model="virtualmachine"
        )
        self.assertEqual(asset.name, "vm-gone")
        self.assertEqual(asset.deleted_time, delete.time)
        self.assertEqual(asset.deleted_by, "remover")
        self.assertEqual(asset.deleted_change_id, delete.pk)
        self.assertEqual([entry["name"] for entry in asset.names], ["vm-gone"])

    def test_deleted_and_recreated_vm_with_same_name_are_two_assets(self):
        first = create_vm("vm-reused")
        first_pk = first.pk
        delete_tracked(first)
        second = create_vm("vm-reused")

        assets = HistoricalAsset.objects.filter(name="vm-reused").order_by("object_id")
        self.assertEqual([a.object_id for a in assets], [first_pk, second.pk])
        self.assertIsNotNone(assets[0].deleted_time)
        self.assertIsNone(assets[1].deleted_time)

    def test_status_change_is_recorded_as_inventory_status(self):
        vm = create_vm("vm-status", status="active")
        update(vm, status="offline")
        update(vm, description="no status change")

        asset = HistoricalAsset.objects.get(object_id=vm.pk, object_type=VM)
        changes = asset_changes()
        self.assertEqual(asset.status, "offline")
        self.assertEqual(
            asset.statuses,
            [
                {"status": "active", "since": changes[0].time.isoformat(), "change_id": changes[0].pk},
                {"status": "offline", "since": changes[1].time.isoformat(), "change_id": changes[1].pk},
            ],
        )

    def test_replay_and_out_of_order_replay_change_nothing(self):
        vm = create_vm("vm-replay", status="planned")
        update(vm, name="vm-replay-2", status="active")
        update(vm, name="vm-replay-3")
        delete_tracked(vm)
        before = state()

        apply_asset_changes(asset_changes())
        self.assertEqual(state(), before)
        apply_asset_changes(list(reversed(asset_changes())))
        self.assertEqual(state(), before)

    def test_backfill_after_partial_capture_in_any_order_yields_the_same_lists(self):
        vm = create_vm("vm-x", status="planned")
        update(vm, name="vm-y", status="active")
        update(vm, name="vm-z", status="offline")
        expected = state()
        changes = asset_changes()

        # Live capture saw only the last change; the backfill then supplies the earlier ones.
        HistoricalAsset.objects.all().delete()
        apply_asset_changes([changes[2]])
        apply_asset_changes([changes[1], changes[0]])
        got = state()
        for row in (*expected, *got):
            row.pop("pk")
        self.assertEqual(got, expected)

    def test_every_application_order_yields_the_same_record(self):
        vm = create_vm("vm-p", status="planned")
        update(vm, name="vm-q", status="active")
        update(vm, name="vm-p")
        delete_tracked(vm)
        expected = state()
        for row in expected:
            row.pop("pk")
        changes = asset_changes()
        for order in itertools.permutations(changes):
            with self.subTest(order=[c.pk for c in order]):
                HistoricalAsset.objects.all().delete()
                for change in order:
                    apply_asset_changes([change])
                got = state()
                for row in got:
                    row.pop("pk")
                self.assertEqual(got, expected)
        self.assertEqual([e["name"] for e in expected[0]["names"]], ["vm-p", "vm-q", "vm-p"])

    def test_asset_writes_create_no_change_records(self):
        vm = create_vm("vm-quiet")
        update(vm, name="vm-quiet-2")
        changes = asset_changes()
        HistoricalAsset.objects.all().delete()
        count = ObjectChange.objects.count()

        # Inside event tracking, so any save() of a NetBox model would be logged.
        tracked(lambda: apply_asset_changes(changes))
        self.assertEqual(HistoricalAsset.objects.count(), 1)
        self.assertEqual(ObjectChange.objects.count(), count)

    def test_device_identifiers_and_location_names(self):
        device = make_device("dev-1")
        location = Location.objects.create(name="Room 1", slug="room-1", site=device.site)
        tenant = Tenant.objects.create(name="Tenant 1", slug="tenant-1")
        update(device, serial="SN-1", asset_tag="AT-1", location=location, tenant=tenant)

        asset = HistoricalAsset.objects.get(object_type=DEVICE, object_id=device.pk)
        self.assertEqual(asset.serial, "SN-1")
        self.assertEqual(asset.identifiers, {"asset_tag": {"value": "AT-1", "provider": "netbox"}})
        self.assertEqual(asset.site_name, "Site 1")
        self.assertEqual(asset.location_name, "Room 1")
        self.assertEqual(asset.tenant_name, "Tenant 1")
        self.assertEqual(asset.role_name, "Role 1")
        self.assertEqual(asset.status, "active")

    def test_cluster_name_is_resolved_as_of_the_change(self):
        cluster_type = ClusterType.objects.create(name="Type 1", slug="type-1")
        cluster = tracked(lambda: Cluster.objects.create(name="cluster-old", type=cluster_type))
        vm = create_vm("vm-in-cluster", cluster=cluster, serial="VM-SN")
        update(cluster, name="cluster-new")

        # Backfill from scratch: the VM's only change predates the cluster rename.
        HistoricalAsset.objects.all().delete()
        call_command("import_ip_history", "--assets", stdout=io.StringIO())
        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk)
        self.assertEqual(asset.cluster_name, "cluster-old")
        self.assertEqual(asset.cluster_id, cluster.pk)
        self.assertEqual(asset.serial, "VM-SN")

    def test_unknown_related_object_stays_empty(self):
        site = Site.objects.create(name="Site gone", slug="site-gone")
        vm = create_vm("vm-site", site=site)
        HistoricalAsset.objects.all().delete()
        change = asset_changes()[0]
        vm.site = None
        vm.save()  # untracked: no change record
        site.delete()  # untracked: no change record, the object no longer exists
        apply_asset_changes([change])
        self.assertEqual(HistoricalAsset.objects.get(object_id=vm.pk, object_type=VM).site_name, "")


class IdentityCustomFieldTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        vm_type = ObjectType.objects.get_for_model(VirtualMachine)
        for name in ("vm_uuid", "secret_note"):
            field = CustomField.objects.create(name=name, type="text")
            field.object_types.set([vm_type])

    @override_settings(
        PLUGINS_CONFIG=plugin_config(
            identity_custom_fields={
                "vcenter_uuid": {"model": VM, "custom_field": "vm_uuid", "provider": "vCenter"},
                "device_only": {"model": DEVICE, "custom_field": "secret_note", "provider": "other"},
            }
        )
    )
    def test_only_configured_custom_fields_are_copied(self):
        vm = create_vm("vm-cf", custom_field_data={"vm_uuid": "4211-abcd", "secret_note": "do not copy"})
        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk)
        self.assertEqual(asset.identifiers, {"vcenter_uuid": {"value": "4211-abcd", "provider": "vCenter"}})
        self.assertNotIn("do not copy", str(HistoricalAsset.objects.values().get(pk=asset.pk)))

    def test_no_custom_fields_without_configuration(self):
        vm = create_vm("vm-cf2", custom_field_data={"vm_uuid": "4211-abcd", "secret_note": "do not copy"})
        self.assertEqual(HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk).identifiers, {})


class CaptureAndBackfillTests(TestCase):
    @override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))
    def test_capture_disabled_without_native_tracking(self):
        create_vm("vm-untracked")
        self.assertFalse(HistoricalAsset.objects.exists())

    def test_non_asset_changes_are_ignored(self):
        tracked(lambda: Site.objects.create(name="Site X", slug="site-x"))
        self.assertFalse(HistoricalAsset.objects.exists())

    def test_backfill_command_after_live_capture_creates_no_duplicates(self):
        vm = create_vm("vm-live")
        update(vm, name="vm-live-2")
        tracked(lambda: make_device("dev-live"))
        before = state()
        out = io.StringIO()
        call_command("import_ip_history", "--assets", stdout=out)
        self.assertEqual(state(), before)
        self.assertEqual(HistoricalAsset.objects.count(), 2)
        self.assertIn("Applied 3 device/VM changes", out.getvalue())

    def test_backfill_creates_assets_missing_from_live_capture(self):
        with override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False)):
            vm = create_vm("vm-before-install")
        self.assertFalse(HistoricalAsset.objects.exists())
        call_command("import_ip_history", "--assets", stdout=io.StringIO())
        self.assertEqual(HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk).name, "vm-before-install")

    def test_backfill_dry_run_counts_only(self):
        with override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False)):
            create_vm("vm-dry")
        out = io.StringIO()
        call_command("import_ip_history", "--assets", "--dry-run", stdout=out)
        self.assertIn("Dry run: 1 ", out.getvalue())
        self.assertFalse(HistoricalAsset.objects.exists())
