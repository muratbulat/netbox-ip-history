"""Regression tests for the Wave 2 review findings."""

from django.test import TestCase

from netbox_ip_history.migrations._fingerprints import fingerprint_v4
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.services.import_service import build_importer, run_import

from . import test_w2_imports
from .helpers import make_source

ALIAS_CSV = (
    b"ip,timestamp,event_type,device,vm,cluster\n"
    b"192.0.2.70,2026-01-01 10:00,create,edge-07,,\n"
    b"192.0.2.71,2026-01-01 10:00,create,,app-07,prod\n"
)


class StoredFingerprintTests(TestCase):
    """S1: a stored event's fingerprint must equal fingerprint v4 recomputed from its stored columns."""

    def assert_recomputable(self, source):
        events = list(HistoricalIPEvent.objects.filter(source=source))
        self.assertTrue(events)
        for event in events:
            self.assertEqual(fingerprint_v4(source.pk, event), event.fingerprint, event.ip_address)

    def test_csv_identity_aliases_do_not_change_fingerprinted_columns(self):
        source = make_source("alias-csv", source_timezone="UTC")
        run_import(source, build_importer(source, ALIAS_CSV), data=ALIAS_CSV)
        self.assert_recomputable(source)
        device = HistoricalIPEvent.objects.get(source=source, ip_address="192.0.2.70")
        self.assertEqual(device.device_name, "edge-07")

    def test_netbox_export_resolved_names_do_not_change_fingerprinted_columns(self):
        source = make_source("remote-nb", "netbox_export")
        data = test_w2_imports.NetBoxExportIdentityTests().export_with_vm()
        run_import(source, build_importer(source, data, format="json"), data=data)
        self.assert_recomputable(source)
        self.assertTrue(HistoricalIPEvent.objects.filter(source=source).exclude(virtual_machine_name="").exists())


class CurrentNameLeakTests(TestCase):
    """S2: a name read from the live inventory is hidden even when the combined provenance is unknown."""

    def setUp(self):
        from django.contrib.auth import get_user_model

        self.user = get_user_model().objects.create(username="restricted-s2")
        self.grant("core", "objectchange")

    def grant(self, app_label, model):
        from core.models import ObjectType
        from users.models import ObjectPermission

        permission = ObjectPermission.objects.create(name=f"s2-view-{app_label}-{model}", actions=["view"])
        permission.object_types.add(ObjectType.objects.get(app_label=app_label, model=model))
        permission.users.add(self.user)

    def test_live_owner_name_hidden_when_interface_state_is_unknown(self):
        from datetime import timedelta

        from core.models import ObjectChange, ObjectType
        from virtualization.models import VirtualMachine, VMInterface

        from netbox_ip_history.services.timeline import native_events

        from .test_w2_resolver import TRACKING_OFF, new_ip

        vm = VirtualMachine.objects.create(name="vm-secret")  # no changelog: name known only from the live row
        iface = VMInterface.objects.create(virtual_machine=vm, name="eth0")
        with TRACKING_OFF:
            new_ip("192.0.2.90/24", iface)
        ip_change = ObjectChange.objects.filter(changed_object_type__model="ipaddress").latest("pk")
        # The interface's only changelog entry is a later create: its state at the IP change is unknown.
        ObjectChange.objects.create(
            changed_object_type=ObjectType.objects.get_for_model(VMInterface), changed_object_id=iface.pk,
            related_object_type=ObjectType.objects.get_for_model(VirtualMachine), related_object_id=vm.pk,
            action="create", object_repr="eth0", user_name="importer", request_id=ip_change.request_id,
            time=ip_change.time + timedelta(hours=1), postchange_data={"name": "eth0", "virtual_machine": vm.pk},
        )
        (entry,) = native_events("192.0.2.90", user=self.user)
        self.assertNotEqual(entry["owner_name"], "vm-secret")
        self.assertIsNone(entry["owner_object_id"])


class ResolverLoadingTests(TestCase):
    """S3: the resolver loads only the payload keys it uses, and the live path skips the changelog."""

    def scenario(self):
        from core.models import ObjectChange, ObjectType
        from extras.models import CustomField
        from virtualization.models import VirtualMachine

        from .test_w2_resolver import new_ip, vm_iface

        field = CustomField.objects.create(name="secret_note", type="text")
        field.object_types.add(ObjectType.objects.get_for_model(VirtualMachine))
        iface = vm_iface("vm-keys", custom_field_data={"secret_note": "do-not-copy"})
        new_ip("192.0.2.95/24", iface)
        return list(ObjectChange.objects.filter(changed_object_type__model="ipaddress"))

    def test_only_used_keys_are_loaded(self):
        from netbox_ip_history.services.history_state import VIRTUAL_MACHINE, HistoryResolver

        resolver = HistoryResolver(self.scenario())
        loaded = [
            payload
            for (model, _pk), changes in resolver._changes.items()
            for change in changes
            for payload in (change.prechange_data, change.postchange_data)
            if payload and model == VIRTUAL_MACHINE
        ]
        self.assertTrue(loaded)
        for payload in loaded:
            self.assertNotIn("secret_note", str(payload))
            self.assertLessEqual(set(payload), {"name", "cluster", "serial", "custom_fields"})

    def test_live_path_queries_no_changelog_when_objects_exist(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_ip_history.services.history_state import HistoryResolver

        changes = self.scenario()
        with CaptureQueriesContext(connection) as queries:
            HistoryResolver(changes, live=True)
        self.assertFalse([q for q in queries.captured_queries if "core_objectchange" in q["sql"]])


class AssetSearchTests(TestCase):
    """N3: asset search matches former names, not JSON keys or timestamps."""

    def test_search_matches_name_values_only(self):
        from netbox_ip_history.filtersets import HistoricalAssetFilterSet
        from netbox_ip_history.models import HistoricalAsset
        from netbox_ip_history.signals import get_native_source

        asset = HistoricalAsset.objects.create(
            source=get_native_source(), object_type="virtualization.virtualmachine", object_id=1, name="vm-new",
            names=[{"name": "vm_old", "first_seen": "2026-01-01T00:00:00Z", "last_seen": "2026-02-01T00:00:00Z",
                    "evidence": "change"}, {"name": "vm-new", "first_seen": "2026-02-01T00:00:00Z"}],
        )

        def found(text):
            return list(HistoricalAssetFilterSet({"q": text}, HistoricalAsset.objects.all()).qs)

        self.assertEqual(found("vm_old"), [asset])
        self.assertEqual(found("seen"), [])
        self.assertEqual(found("2026"), [])
        self.assertEqual(found("m_o"), [asset])
        self.assertEqual(found("m%o"), [])


class AssetCommandOptionTests(TestCase):
    """N4: --native / --assets refuse --source / --file instead of ignoring them."""

    def test_assets_with_source_is_an_error(self):
        from django.core.management import CommandError, call_command

        with self.assertRaises(CommandError):
            call_command("import_ip_history", "--assets", "--source", "x")
        with self.assertRaises(CommandError):
            call_command("import_ip_history", "--native", "--file", "x.csv")


class AssetLiveCaptureTests(TestCase):
    """N1: live capture records the related object's live name (the state at change time)."""

    def test_unlogged_cluster_rename_uses_live_name(self):
        from virtualization.models import Cluster, ClusterType, VirtualMachine

        from netbox_ip_history.models import HistoricalAsset

        from .qa_helpers import tracked

        cluster_type = ClusterType.objects.create(name="KVM-n1", slug="kvm-n1")
        cluster = tracked(lambda: Cluster.objects.create(name="c-old", type=cluster_type))
        Cluster.objects.filter(pk=cluster.pk).update(name="c-new")  # outside a request: not in the changelog
        vm = tracked(lambda: VirtualMachine.objects.create(name="vm-n1", cluster_id=cluster.pk))
        asset = HistoricalAsset.objects.get(object_type="virtualization.virtualmachine", object_id=vm.pk)
        self.assertEqual(asset.cluster_name, "c-new")
