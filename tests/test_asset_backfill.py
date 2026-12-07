"""
Historical assets recovered from the NetBox change log by the post_migrate backfill.

Devices and VMs changed or deleted before the plugin was installed (or before the upgrade that added asset records)
had no asset record: live capture only sees later changes, so a deleted machine that never held an address could
not be found at all. The backfill folds every retained Device/VirtualMachine ObjectChange into the asset store,
idempotently. Synthetic data only (RFC 5737 addresses, names such as ``app-01``).
"""

import io
import tempfile
from pathlib import Path
from unittest import mock

from core.models import ObjectChange
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models.signals import post_migrate
from django.test import TestCase, override_settings
from ipam.models import VRF, IPAddress
from virtualization.models import VirtualMachine

from netbox_ip_history.choices import EventTypeChoices
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.services import repair
from netbox_ip_history.services.assets import backfill_asset_changes
from netbox_ip_history.services.ownership import lookup_assets
from netbox_ip_history.services.recovery import recovery_lookup

from .helpers import make_device
from .qa_helpers import GrantMixin, plugin_config, tracked
from .test_recovery_lookup import delete
from .test_w2_resolver import edit, make_cluster, new_ip, vm_iface
from .test_w3_repair import legacy_row

VM = "virtualization.virtualmachine"
DEVICE = "dcim.device"


def forget_plugin_history():
    """The state of an installation whose history predates the plugin (or its asset records)."""
    HistoricalIPEvent.objects.all().delete()
    HistoricalAsset.objects.all().delete()


def change_of(model, pk, action):
    return ObjectChange.objects.get(changed_object_type__model=model, changed_object_id=pk, action=action)


def snapshot():
    return sorted(HistoricalAsset.objects.values_list(
        "pk", "object_type", "object_id", "name", "names", "statuses", "created_time", "deleted_time",
        "deleted_change_id", "last_updated",
    ))


def found(text, user=None):
    result, _derived = lookup_assets(text, user)
    return {(item["object_type"], item["object_id"]): item for item in result["assets"]}


class MigrateBase(TestCase):
    def send_migrate(self, stdout=None, verbosity=0):
        sender = apps.get_app_config("netbox_ip_history")
        with self.captureOnCommitCallbacks(execute=True):
            post_migrate.send(sender=sender, app_config=sender, using="default", apps=apps, verbosity=verbosity,
                              interactive=False, plan=[], stdout=stdout)


class DeletedWithoutAddressTests(MigrateBase):
    def test_deleted_vm_with_former_names_and_no_address(self):
        vm = tracked(lambda: VirtualMachine.objects.create(name="app-01-old"))
        vm_pk = vm.pk
        edit(vm, name="app-01", status="offline")
        delete(VirtualMachine.objects.get(pk=vm_pk))
        forget_plugin_history()

        self.send_migrate()

        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm_pk)
        deletion = change_of("virtualmachine", vm_pk, "delete")
        self.assertEqual((asset.deleted_time, asset.deleted_change_id), (deletion.time, deletion.pk))
        self.assertEqual(asset.created_time, change_of("virtualmachine", vm_pk, "create").time)
        self.assertEqual([n["name"] for n in asset.names], ["app-01-old", "app-01"])
        self.assertEqual(asset.name, "app-01")
        self.assertEqual([s["status"] for s in asset.statuses], ["active", "offline"])
        self.assertFalse(HistoricalIPEvent.objects.exists())  # nothing invented: it never held an address
        for name in ("app-01", "app-01-old"):  # current and former names
            with self.subTest(name=name):
                item = found(name)[(VM, vm_pk)]
                self.assertTrue(item["deleted"])
                self.assertEqual(item["addresses"], [])
        # The recovery lookup reports it as an asset without addresses (no row is invented for it).
        result = recovery_lookup("app-01-old", None)
        self.assertEqual(result["rows"], [])
        self.assertEqual([(a["object_type"], a["object_id"], bool(a["deleted"])) for a in result["assets"]],
                         [(VM, vm_pk, True)])

    def test_deleted_device_with_no_address(self):
        device = tracked(lambda: make_device("edge-07"))
        device_pk = device.pk
        delete(device)
        forget_plugin_history()

        self.send_migrate()

        asset = HistoricalAsset.objects.get(object_type=DEVICE, object_id=device_pk)
        self.assertEqual(asset.deleted_change_id, change_of("device", device_pk, "delete").pk)
        self.assertTrue(found("edge-07")[(DEVICE, device_pk)]["deleted"])

    def test_machines_sharing_a_name_stay_separate(self):
        first = tracked(lambda: VirtualMachine.objects.create(name="dup-01"))
        first_pk = first.pk
        delete(first)
        second = tracked(lambda: VirtualMachine.objects.create(name="dup-01"))
        forget_plugin_history()

        self.send_migrate()

        matches = found("dup-01")
        self.assertEqual(set(matches), {(VM, first_pk), (VM, second.pk)})
        self.assertTrue(matches[(VM, first_pk)]["deleted"])
        self.assertFalse(matches[(VM, second.pk)]["deleted"])


class DeletedWithAddressTests(MigrateBase):
    def build_history(self, in_vrf):
        """db-02 holds 192.0.2.140 (in a VRF or Global) until both are deleted; other-02 holds it elsewhere."""
        vrf = VRF.objects.create(name="vrf-bk", rd="65000:7")
        iface = vm_iface("db-02")
        self.vm_pk = iface.virtual_machine_id
        ip = new_ip("192.0.2.140/24", iface, vrf=vrf if in_vrf else None)
        new_ip("192.0.2.140/24", vm_iface("other-02"), vrf=None if in_vrf else vrf)  # same address, other VRF
        delete(IPAddress.objects.get(pk=ip.pk))
        delete(VirtualMachine.objects.get(pk=self.vm_pk))
        return ip

    def assert_address_found(self, vrf):
        item = found("db-02")[(VM, self.vm_pk)]
        self.assertTrue(item["deleted"])
        (held,) = item["addresses"]
        self.assertEqual(held["ip_address"], "192.0.2.140")
        (period,) = held["periods"]  # other-02's address in the other VRF is never mixed in
        self.assertEqual((period["vrf"], period["end_reason"]), (vrf, EventTypeChoices.DELETED))

    def test_changelog_backfill_attributes_the_address_by_identity(self):
        self.build_history(in_vrf=True)
        forget_plugin_history()
        self.send_migrate()
        events = HistoricalIPEvent.objects.filter(owner_object_type=VM, owner_object_id=self.vm_pk)
        self.assertEqual(set(events.values_list("event_type", "vrf_name")),
                         {(EventTypeChoices.CREATED, "vrf-bk"), (EventTypeChoices.DELETED, "vrf-bk")})
        self.assert_address_found("vrf-bk")

    def test_ownerless_legacy_events_are_recovered_by_the_repair(self):
        ip = self.build_history(in_vrf=False)  # 1.1.1 rows carry no VRF: the address was in Global
        forget_plugin_history()
        # Recorded after the fact by an older version: no owner name or identity for the deleted VM.
        kinds = {"create": EventTypeChoices.CREATED, "update": EventTypeChoices.UPDATED,
                 "delete": EventTypeChoices.DELETED}
        for change in ObjectChange.objects.filter(changed_object_type__model="ipaddress", changed_object_id=ip.pk):
            legacy_row(change, event_type=kinds[change.action], owner_type="virtualmachine")
        self.send_migrate()  # records the asset; never rewrites the recorded events
        item = found("db-02")[(VM, self.vm_pk)]
        self.assertTrue(item["deleted"])
        self.assertEqual(item["addresses"], [])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repair.json"
            _plan, _content, sha = repair.dry_run(path)
            repair.apply_manifest(path, sha)
        self.assert_address_found("Global")


class IdempotenceAndSettingsTests(MigrateBase):
    def setUp(self):
        vm = tracked(lambda: VirtualMachine.objects.create(name="idem-01"))
        self.vm_pk = vm.pk
        delete(vm)
        forget_plugin_history()

    def test_repeating_the_backfill_changes_nothing(self):
        self.send_migrate()
        before = snapshot()
        self.send_migrate()
        self.assertEqual(snapshot(), before)  # not even last_updated
        self.assertEqual(backfill_asset_changes()[1], 0)

    def test_later_live_capture_is_not_overridden_by_older_changes(self):
        vm = tracked(lambda: VirtualMachine.objects.create(name="live-old"))
        forget_plugin_history()
        edit(vm, name="live-new")  # captured live after "installation"
        self.send_migrate()
        asset = HistoricalAsset.objects.get(object_type=VM, object_id=vm.pk)
        self.assertEqual(asset.name, "live-new")
        self.assertEqual(asset.created_time, change_of("virtualmachine", vm.pk, "create").time)
        self.assertEqual([n["name"] for n in asset.names], ["live-old", "live-new"])

    def test_summary_when_verbose(self):
        out = io.StringIO()
        self.send_migrate(stdout=out, verbosity=1)
        self.assertIn("applied 2 device/VM change(s) to historical asset records (1 record update(s))", out.getvalue())

    @override_settings(PLUGINS_CONFIG=plugin_config(backfill_on_migrate=False))
    def test_backfill_setting_off_records_nothing(self):
        self.send_migrate()
        self.assertFalse(HistoricalAsset.objects.exists())

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False))
    def test_tracking_off_records_nothing(self):
        self.send_migrate()
        self.assertFalse(HistoricalAsset.objects.exists())

    def test_asset_failure_is_logged_and_never_raised(self):
        with (
            mock.patch("netbox_ip_history.services.assets.backfill_asset_changes", side_effect=RuntimeError("x")),
            self.assertLogs("netbox.plugins.netbox_ip_history", level="WARNING") as logs,
        ):
            self.send_migrate()
        self.assertIn("Backfilling historical assets after migrate failed", logs.output[0])

    def test_an_ip_backfill_failure_does_not_skip_the_assets(self):
        with (
            mock.patch("netbox_ip_history.signals.backfill_native_events", side_effect=RuntimeError("x")),
            self.assertLogs("netbox.plugins.netbox_ip_history", level="WARNING"),
        ):
            self.send_migrate()
        self.assertTrue(HistoricalAsset.objects.filter(object_type=VM, object_id=self.vm_pk).exists())

    def test_backfill_writes_no_changelog_entries(self):
        before = ObjectChange.objects.count()
        self.send_migrate()
        self.assertEqual(ObjectChange.objects.count(), before)


class PermissionTests(GrantMixin, MigrateBase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="limited")
        vm = tracked(lambda: VirtualMachine.objects.create(name="secret-01"))
        self.vm_pk = vm.pk
        delete(vm)
        forget_plugin_history()
        self.send_migrate()

    def test_without_asset_permission_the_deleted_vm_is_not_found(self):
        self.assertEqual(found("secret-01", self.user), {})

    def test_with_asset_permission_it_is_found(self):
        self.grant("historicalasset", ["view"])
        self.assertIn((VM, self.vm_pk), found("secret-01", self.user))


class DecommissioningLifecycleTests(MigrateBase):
    """
    A synchronised VM's decommissioning, as an inventory sync records it in separate cycles: the VM is powered off,
    a later cycle removes its address (unassigned or deleted) while the VM stays, the address may go to another VM,
    the VM may be renamed, and a still later cycle deletes the VM. Another VM with the same name exists in another
    cluster (vCenter), and the name is reused afterwards. The deleted VM must still be found, by any of its names,
    with the address it held and the period it held it, and nothing that belonged to the other VMs.
    """

    def run_lifecycle(self, removal):
        vc1, vc2 = make_cluster("vcenter-1"), make_cluster("vcenter-2")
        iface = vm_iface("app-x", cluster=vc1)
        self.vm_pk = iface.virtual_machine_id
        ip = new_ip("192.0.2.150/24", iface)
        twin = vm_iface("app-x", cluster=vc2)  # same name, other vCenter, at the same time
        new_ip("192.0.2.151/24", twin)
        vm = VirtualMachine.objects.get(pk=self.vm_pk)
        edit(vm, status="offline")  # powered off
        other = vm_iface("app-y", cluster=vc1)
        if removal == "unassign":  # a later sync cycle removes the address from the VM
            edit(IPAddress.objects.get(pk=ip.pk), assigned_object=None)
            self.removed = ObjectChange.objects.filter(
                changed_object_type__model="ipaddress", changed_object_id=ip.pk).latest("pk")
            edit(IPAddress.objects.get(pk=ip.pk), assigned_object=other)  # the address is reused
        else:
            delete(IPAddress.objects.get(pk=ip.pk))
            self.removed = change_of("ipaddress", ip.pk, "delete")
            new_ip("192.0.2.150/24", other)  # the address is reused
        edit(VirtualMachine.objects.get(pk=self.vm_pk), name="app-x-retired")  # renamed before deletion
        delete(iface)
        delete(VirtualMachine.objects.get(pk=self.vm_pk))  # a still later cycle deletes the VM
        vm_iface("app-x", cluster=vc1)  # the name is reused
        self.twin_pk = twin.virtual_machine_id

    def assert_recoverable(self, end_reason):
        for name in ("app-x", "app-x-retired"):
            with self.subTest(name=name):
                matches = found(name)
                item = matches[(VM, self.vm_pk)]
                self.assertTrue(item["deleted"])
                (held,) = item["addresses"]  # never the twin's 192.0.2.151
                self.assertEqual(held["ip_address"], "192.0.2.150")
                (period,) = held["periods"]  # never app-y's later period
                self.assertEqual((period["end"], period["end_reason"]), (self.removed.time, end_reason))
        twin = found("app-x")[(VM, self.twin_pk)]
        self.assertEqual([a["ip_address"] for a in twin["addresses"]], ["192.0.2.151"])

    def test_address_unassigned_before_deletion_live(self):
        self.run_lifecycle("unassign")
        self.assert_recoverable(EventTypeChoices.UNASSIGNED)

    def test_address_deleted_before_deletion_live(self):
        self.run_lifecycle("delete")
        self.assert_recoverable(EventTypeChoices.DELETED)

    def test_address_unassigned_before_deletion_from_the_change_log(self):
        self.run_lifecycle("unassign")
        forget_plugin_history()
        self.send_migrate()
        self.assert_recoverable(EventTypeChoices.UNASSIGNED)

    def test_address_deleted_before_deletion_from_the_change_log(self):
        self.run_lifecycle("delete")
        forget_plugin_history()
        self.send_migrate()
        self.assert_recoverable(EventTypeChoices.DELETED)
