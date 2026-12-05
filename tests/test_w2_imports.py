"""OP-14: imports carry asset identity without changing fingerprint v4."""

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from netbox_ip_history.importers.generic_csv import GenericCSVImporter
from netbox_ip_history.importers.netbox_export import NetBoxExportImporter
from netbox_ip_history.migrations._fingerprints import V4_FIELDS, fingerprint_v4
from netbox_ip_history.models import HistoricalIPEvent, ImportSource
from netbox_ip_history.services.import_service import build_importer, normalize_record, run_import
from netbox_ip_history.services.timeline import ObjectLookup, describe_change

from .helpers import make_source

FIXTURES = Path(__file__).parent / "fixtures"

IDENTITY_CSV = (
    "ip,timestamp,event_type,device_name,vm_name,cluster,owner_type,owner_external_id,owner_external_id_kind,owner_id\n"
    "192.0.2.50,2026-01-01 10:00,create,edge-01,,,device,SN-123,serial,17\n"
    "192.0.2.51,2026-01-01 10:00,create,,app-vm,prod-cluster,Virtual Machine,uuid-1,,42\n"
    "192.0.2.52,2026-01-01 10:00,create,,,,,,,\n"
)


def legacy_fingerprint(source_pk, **fields):
    """Fingerprint v4 as the pre-OP-14 code computed it (frozen copy of the algorithm)."""
    values = {name: fields.get(name, "") for name in V4_FIELDS}
    return fingerprint_v4(source_pk, SimpleNamespace(undated=fields.get("undated", False), **values))


def fake_source(pk=1, name="lab"):
    return SimpleNamespace(pk=pk, name=name, slug=name, source_timezone="UTC", date_order="dmy", field_mapping={})


class ImportAliasTests(SimpleTestCase):
    def rows(self, text, mapping=None):
        source = SimpleNamespace(name="lab", source_type="generic_csv", field_mapping=mapping or {})
        return list(GenericCSVImporter(source, io.StringIO(text)).iter_records())

    def test_identity_columns_map_to_their_own_keys(self):
        device, vm, blank = self.rows(IDENTITY_CSV)
        self.assertEqual((device["device_name"], device["owner_name"]), ("edge-01", "edge-01"))
        self.assertEqual(device["owner_external_id"], "SN-123")
        self.assertEqual(device["owner_external_id_kind"], "serial")
        self.assertEqual(device["owner_id"], "17")
        self.assertEqual((vm["virtual_machine_name"], vm["owner_name"]), ("app-vm", "app-vm"))
        self.assertEqual(vm["cluster_name"], "prod-cluster")
        self.assertNotIn("owner_name", blank)

    def test_short_aliases(self):
        (row,) = self.rows("ip,device,vm,cluster\n192.0.2.1,sw1,vm1,c1\n")
        self.assertEqual((row["device_name"], row["virtual_machine_name"], row["cluster_name"]), ("sw1", "vm1", "c1"))
        (row,) = self.rows("ip,virtual_machine\n192.0.2.1,vm2\n")
        self.assertEqual(row["virtual_machine_name"], "vm2")

    def test_existing_owner_aliases_unchanged(self):
        (row,) = self.rows("ip,name,device_name\n192.0.2.1,explicit,dev\n")
        self.assertEqual((row["owner_name"], row["device_name"]), ("explicit", "dev"))

    def test_explicit_mapping_of_new_keys(self):
        (row,) = self.rows("ip,Host,Farm\n192.0.2.1,vm9,f1\n", {"virtual_machine_name": "Host", "cluster_name": "Farm"})
        self.assertEqual((row["virtual_machine_name"], row["cluster_name"]), ("vm9", "f1"))


class NormalizeIdentityTests(SimpleTestCase):
    def normalized(self, text):
        source = fake_source()
        importer = GenericCSVImporter(source, io.StringIO(text))
        return [normalize_record(source, record) for record in importer.iter_records()]

    def test_identity_columns_are_normalized(self):
        device, vm, blank = self.normalized(IDENTITY_CSV)
        self.assertEqual(device["owner_type"], "device")
        self.assertEqual(device["owner_identifiers"]["serial"], {"value": "SN-123", "provider": "lab"})
        self.assertEqual(device["owner_identifiers"]["source_object_id"], {"value": 17, "provider": "lab"})
        self.assertIsNone(device.get("owner_object_id"))
        self.assertEqual(device["evidence"], "imported")
        self.assertEqual(device["identity_provenance"], "source")
        self.assertEqual(vm["owner_type"], "virtualmachine")
        self.assertEqual(vm["owner_identifiers"]["external"], {"value": "uuid-1", "provider": "lab"})
        self.assertEqual(
            (vm["virtual_machine_name"], vm["owner_name"], vm["cluster_name"]), ("app-vm", "app-vm", "prod-cluster")
        )
        self.assertEqual((blank.get("owner_name", ""), blank["identity_provenance"]), ("", ""))
        self.assertEqual(blank["evidence"], "imported")
        self.assertEqual(blank.get("owner_identifiers") or {}, {})

    def test_other_owner_types_are_kept_as_text(self):
        (row,) = self.normalized("ip,timestamp,owner_type\n192.0.2.1,2026-01-01 10:00,Container\n")
        self.assertEqual(row["owner_type"], "Container")

    def test_remote_ids_never_land_in_local_id_columns(self):
        source = fake_source()
        record = {"ip_address": "192.0.2.1", "timestamp": "2026-01-01T00:00:00Z", "owner_id": "5",
                  "owner_object_id": 5, "assigned_object_id": 6, "cluster_id": 7, "owner_object_type": "dcim.device"}
        row = normalize_record(source, record)
        for column in ("owner_object_id", "assigned_object_id", "cluster_id", "owner_object_type"):
            self.assertIn(row.get(column), (None, ""), column)
        self.assertEqual(row["owner_identifiers"]["source_object_id"]["value"], 5)

    def test_identity_columns_do_not_change_the_fingerprint(self):
        plain = "ip,timestamp,event_type,hostname\n192.0.2.60,2026-01-01 10:00,create,web1\n"
        rich = (
            "ip,timestamp,event_type,hostname,vm,cluster,owner_type,owner_external_id,owner_id\n"
            "192.0.2.60,2026-01-01 10:00,create,web1,app-vm,c1,vm,uuid-1,4\n"
        )
        (a,), (b,) = self.normalized(plain), self.normalized(rich)
        # W2 review S1: identity-only aliases fill the non-fingerprinted column, never owner_name.
        self.assertEqual((b.get("owner_name", ""), b["virtual_machine_name"]), ("", "app-vm"))
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertEqual(
            a["fingerprint"],
            legacy_fingerprint(1, ip_address="192.0.2.60", timestamp=a["timestamp"], event_type="created",
                               hostname="web1", dns_name="web1"),
        )

    def test_existing_owner_alias_fingerprint_unchanged(self):
        (row,) = self.normalized("ip,timestamp,device_name\n192.0.2.61,2026-01-01 10:00,dev1\n")
        self.assertEqual(
            row["fingerprint"],
            legacy_fingerprint(1, ip_address="192.0.2.61", timestamp=row["timestamp"], event_type="imported",
                               owner_name="dev1"),
        )

    def test_undated_rows_unchanged(self):
        (row,) = self.normalized("ip,device\n192.0.2.62,sw1\n")
        self.assertTrue(row["undated"])
        self.assertEqual(row["fingerprint"], legacy_fingerprint(1, ip_address="192.0.2.62", event_type="imported",
                                                                undated=True))


class FieldMappingValidationTests(SimpleTestCase):
    def source(self, mapping):
        return ImportSource(name="src", slug="src", source_type="generic_csv", field_mapping=mapping)

    def test_new_keys_are_accepted(self):
        keys = (
            "device_name", "virtual_machine_name", "owner_type", "cluster_name", "owner_external_id",
            "owner_external_id_kind", "owner_id",
        )
        mapping = dict.fromkeys(keys, "col")
        self.assertIsNone(self.source(mapping)._field_mapping_error())

    def test_unknown_keys_are_still_rejected(self):
        for key in ("owner_object_id", "assigned_object_id", "nonsense"):
            with self.subTest(key=key):
                self.assertIsNotNone(self.source({key: "col"})._field_mapping_error())


class ImportIdentityStorageTests(TestCase):
    def setUp(self):
        self.source = make_source("lab-identity", source_timezone="UTC")

    def run_data(self, data, format="csv", source=None):
        source = source or self.source
        return run_import(source, build_importer(source, data, format=format), data=data)

    def test_csv_import_stores_identity(self):
        result, _ = self.run_data(IDENTITY_CSV.encode())
        self.assertEqual(result.created, 3)
        events = {str(e.ip_address): e for e in HistoricalIPEvent.objects.filter(source=self.source)}
        device, vm, blank = events["192.0.2.50"], events["192.0.2.51"], events["192.0.2.52"]
        self.assertEqual((device.owner_name, device.device_name, device.owner_type), ("edge-01", "edge-01", "device"))
        self.assertEqual(device.owner_identifiers["serial"]["value"], "SN-123")
        self.assertEqual(device.owner_identifiers["source_object_id"]["value"], 17)
        self.assertIsNone(device.owner_object_id)
        self.assertEqual(
            (vm.owner_name, vm.virtual_machine_name, vm.cluster_name), ("app-vm", "app-vm", "prod-cluster")
        )
        self.assertEqual(vm.owner_type, "virtualmachine")
        for event in events.values():
            self.assertEqual(event.evidence, "imported")
            self.assertIsNone(event.owner_object_id)
        self.assertEqual((device.identity_provenance, blank.identity_provenance), ("source", ""))

    def test_json_import_stores_identity(self):
        source = make_source("lab-json", "generic_json", source_timezone="UTC")
        data = json.dumps([
            {"ip": "192.0.2.70", "timestamp": "2026-01-01T10:00:00Z", "virtual_machine": "vm-a", "cluster": "c9",
             "owner_external_id": "i-1", "owner_external_id_kind": "instance_id"},
            {"ip": "192.0.2.71", "timestamp": "2026-01-01T10:00:00Z", "device": "sw-b"},
        ]).encode()
        result, _ = self.run_data(data, format="json", source=source)
        self.assertEqual(result.created, 2)
        vm = HistoricalIPEvent.objects.get(source=source, ip_address="192.0.2.70")
        device = HistoricalIPEvent.objects.get(source=source, ip_address="192.0.2.71")
        self.assertEqual((vm.owner_name, vm.virtual_machine_name, vm.cluster_name), ("", "vm-a", "c9"))
        self.assertEqual(vm.owner_identifiers, {"instance_id": {"value": "i-1", "provider": "lab-json"}})
        self.assertEqual((device.owner_name, device.device_name), ("", "sw-b"))
        self.assertEqual(device.identity_provenance, "source")

    def test_gestioip_import_unaffected(self):
        source = make_source("gestio", "gestioip", source_timezone="UTC")
        data = (FIXTURES / "gestioip_inventory.csv").read_bytes()
        records = [normalize_record(source, r) for r in build_importer(source, data).iter_records()]
        self.run_data(data, source=source)
        for record in records:
            event = HistoricalIPEvent.objects.get(fingerprint=record["fingerprint"])
            expected = legacy_fingerprint(source.pk, **{f: getattr(event, f) for f in V4_FIELDS},
                                          undated=event.undated)
            self.assertEqual(event.fingerprint, expected)
            self.assertEqual((event.device_name, event.virtual_machine_name, event.cluster_name), ("", "", ""))
            self.assertEqual(event.owner_identifiers, {})
            self.assertEqual(event.evidence, "imported")

    def test_reimport_of_pre_change_file_creates_nothing(self):
        # Events as the pre-OP-14 code stored them: "device"/"vm"/"cluster" columns were ignored,
        # "vm_name" folded into owner_name.
        data = (
            b"ip,timestamp,event_type,hostname,device,vm_name,cluster\n"
            b"192.0.2.80,2026-01-01 10:00,create,h1,sw1,,c1\n"
            b"192.0.2.81,2026-01-01 10:00,create,h2,,vm2,c1\n"
            b"192.0.2.82,,create,h3,sw3,,\n"
        )
        ts = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        for ip, hostname, owner, undated in (
            ("192.0.2.80", "h1", "", False), ("192.0.2.81", "h2", "vm2", False), ("192.0.2.82", "h3", "", True)
        ):
            # The "hostname" column also feeds dns_name (existing alias).
            fields = {"ip_address": ip, "timestamp": ts, "event_type": "created", "hostname": hostname,
                      "dns_name": hostname, "owner_name": owner}
            HistoricalIPEvent.objects.create(
                source=self.source, undated=undated, **fields,
                fingerprint=legacy_fingerprint(self.source.pk, undated=undated, **fields),
            )
        result, _ = self.run_data(data)
        self.assertEqual((result.created, result.duplicates), (0, 3))


def changelog(*rows):
    return json.dumps({"results": list(rows)}).encode()


def change(pk, time, object_type, object_id, action="update", pre=None, post=None):
    return {"id": pk, "time": time, "user_name": "admin", "action": {"value": action},
            "changed_object_type": object_type, "changed_object_id": object_id,
            "prechange_data": pre, "postchange_data": post}


def ip_payload(interface_id, assigned_type=9, **extra):
    return {"address": "198.51.100.5/24", "status": "active", "assigned_object_type": assigned_type,
            "assigned_object_id": interface_id, **extra}


class NetBoxExportIdentityTests(SimpleTestCase):
    """Owners are resolved from the export's own rows; remote ids are never looked up locally."""

    def records(self, data):
        importer = NetBoxExportImporter(fake_source(name="remote-nb"), io.BytesIO(data), format="json")
        return list(importer.iter_records())

    def export_with_vm(self):
        return changelog(
            change(1, "2026-01-01T09:00:00Z", "virtualization.virtualmachine", 40, "create",
                   post={"name": "app-old", "cluster": 3}),
            change(2, "2026-01-01T09:01:00Z", "virtualization.vminterface", 12, "create",
                   post={"name": "eth0", "virtual_machine": 40}),
            change(3, "2026-01-01T09:02:00Z", "virtualization.cluster", 3, "create", post={"name": "prod"}),
            change(4, "2026-01-01T10:00:00Z", "ipam.ipaddress", 7, "create", post=ip_payload(12)),
            change(5, "2026-02-01T10:00:00Z", "virtualization.virtualmachine", 40, "update",
                   pre={"name": "app-old", "cluster": 3}, post={"name": "app-new", "cluster": 3}),
            change(6, "2026-03-01T10:00:00Z", "ipam.ipaddress", 7, "update",
                   pre=ip_payload(12), post=ip_payload(12, status="deprecated")),
        )

    def normalized(self, data):
        source = fake_source(name="remote-nb")
        return [normalize_record(source, r) for r in self.records(data)]

    def test_owner_resolved_from_file_as_of_change_time(self):
        first, second = self.normalized(self.export_with_vm())
        # W2 review S1: resolved names never go into fingerprinted columns (owner_name, interface_name).
        self.assertEqual((first.get("owner_name", ""), first["virtual_machine_name"]), ("", "app-old"))
        self.assertEqual((second.get("owner_name", ""), second["virtual_machine_name"]), ("", "app-new"))
        self.assertEqual(first["owner_identifiers"]["source_interface"]["value"], "eth0")
        self.assertEqual(first["owner_type"], "virtualmachine")
        self.assertEqual(first["cluster_name"], "prod")
        self.assertEqual(first["owner_identifiers"]["source_object_id"],
                         {"value": 40, "object_type": "virtualization.virtualmachine", "provider": "remote-nb"})
        for row in (first, second):
            self.assertIsNone(row.get("owner_object_id"))
            self.assertIsNone(row.get("assigned_object_id"))
            self.assertIsNone(row.get("cluster_id"))
            self.assertEqual(row["evidence"], "imported")
            self.assertEqual(row["identity_provenance"], "changelog")

    def test_device_interface_resolution(self):
        data = changelog(
            change(1, "2026-01-01T09:00:00Z", "dcim.device", 8, "create", post={"name": "sw-1"}),
            change(2, "2026-01-01T09:01:00Z", {"app_label": "dcim", "model": "interface"}, 12, "create",
                   post={"name": "Gi0/1", "device": 8}),
            change(3, "2026-01-01T10:00:00Z", "ipam.ipaddress", 7, "create", post=ip_payload(12)),
        )
        (row,) = self.normalized(data)
        self.assertEqual((row.get("owner_name", ""), row["device_name"]), ("", "sw-1"))
        self.assertEqual(row["owner_identifiers"]["source_interface"]["value"], "Gi0/1")
        self.assertEqual(row["owner_type"], "device")
        self.assertEqual(row["owner_identifiers"]["source_object_id"]["value"], 8)

    def test_ambiguous_interface_id_stays_blank(self):
        data = changelog(
            change(1, "2026-01-01T09:00:00Z", "dcim.interface", 12, "create", post={"name": "Gi0/1", "device": 8}),
            change(2, "2026-01-01T09:00:00Z", "virtualization.vminterface", 12, "create",
                   post={"name": "eth0", "virtual_machine": 40}),
            change(3, "2026-01-01T10:00:00Z", "ipam.ipaddress", 7, "create", post=ip_payload(12)),
        )
        (row,) = self.normalized(data)
        self.assertEqual((row.get("owner_name", ""), row.get("interface_name", "")), ("", ""))
        self.assertEqual(row.get("owner_identifiers") or {}, {})

    def test_interface_created_after_the_change_is_not_used(self):
        data = changelog(
            change(1, "2026-01-01T10:00:00Z", "ipam.ipaddress", 7, "create", post=ip_payload(12)),
            change(2, "2026-01-02T09:00:00Z", "dcim.interface", 12, "create", post={"name": "Gi0/1", "device": 8}),
        )
        (row,) = self.normalized(data)
        self.assertEqual(row.get("owner_name", ""), "")

    def test_ipaddress_only_export_unchanged(self):
        data = (FIXTURES / "netbox_changelog.json").read_bytes()
        rows = self.normalized(data)
        for row in rows:
            self.assertEqual(row.get("owner_name", ""), "")
            self.assertEqual(row.get("owner_identifiers") or {}, {})
            self.assertEqual(row["identity_provenance"], "")

    def test_fingerprints_match_pre_change_code(self):
        for data in (self.export_with_vm(), (FIXTURES / "netbox_changelog.json").read_bytes()):
            source = fake_source(name="remote-nb")
            payload = json.loads(data)["results"]
            legacy = [
                {**describe_change(row, ObjectLookup(resolve=False)), "timestamp": row["time"],
                 "source_record_id": str(row["id"])}
                for row in payload if row["changed_object_type"] == "ipam.ipaddress"
            ]
            for row, old in zip(self.normalized(data), legacy, strict=True):
                old_normalized = normalize_record(source, old)
                expected = legacy_fingerprint(source.pk, **{f: old_normalized.get(f, "") for f in V4_FIELDS})
                self.assertEqual(row["fingerprint"], expected)


class NetBoxExportReimportTests(TestCase):
    def test_reimport_of_export_after_identity_change_creates_nothing(self):
        source = make_source("remote-nb", "netbox_export")
        data = NetBoxExportIdentityTests().export_with_vm()
        for row in json.loads(data)["results"]:
            if row["changed_object_type"] != "ipam.ipaddress":
                continue
            old = describe_change(row, ObjectLookup(resolve=False))
            old_normalized = normalize_record(source, {**old, "timestamp": row["time"],
                                                       "source_record_id": str(row["id"])})
            fields = {f: old_normalized.get(f) for f in V4_FIELDS}
            HistoricalIPEvent.objects.create(
                source=source, **{k: ("" if v is None and k != "prefix_length" else v) for k, v in fields.items()},
                fingerprint=legacy_fingerprint(source.pk, **fields),
            )
        result, _ = run_import(source, build_importer(source, data, format="json"), data=data)
        self.assertEqual((result.created, result.duplicates), (0, 2))
