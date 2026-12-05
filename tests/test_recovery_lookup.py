"""
Unified recovery lookup (services.recovery): IP -> assets and asset -> IPs in one row shape.

Native history comes from real NetBox 4.7 event tracking (tests.qa_helpers.tracked); imported history is stored
directly so every field is controlled. Synthetic data only (RFC 5737 / RFC 3849, names such as ``vm-a``).
"""

import json
from datetime import UTC, datetime, timedelta

from dcim.models import Device
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ipam.models import VRF, IPAddress
from utilities.testing import APITestCase
from virtualization.models import VirtualMachine

from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.services.recovery import classify_recovery_query, recovery_lookup
from netbox_ip_history.signals import get_native_source

from .helpers import make_device, make_interface, make_source
from .qa_helpers import GrantMixin, plugin_config, tracked
from .test_w2_resolver import edit, make_cluster, new_ip, vm_iface

VM = "virtualization.virtualmachine"
DEVICE = "dcim.device"
T0 = datetime(2025, 1, 1, tzinfo=UTC)
ROW_KEYS = {
    "ip_address", "vrf_id", "vrf", "rd", "name", "names", "asset_type", "object_type", "object_id", "asset_pk",
    "cluster", "site", "tenant", "interfaces", "mac_addresses", "identifiers", "periods", "first_seen", "last_seen",
    "last_confirmed", "assigned_at", "released_at", "present", "deleted", "ownership", "confidence", "held_at",
}


def delete(obj):
    def run():
        obj.snapshot()
        obj.delete()

    tracked(run)


def stored(source, ip, event_type, when, fingerprint, **fields):
    fields.setdefault("evidence", "imported")
    return HistoricalIPEvent.objects.create(
        source=source, ip_address=ip, event_type=event_type, timestamp=when, fingerprint=fingerprint, **fields
    )


def rows_by_name(result):
    return {row["name"]: row for row in result["rows"]}


class ClassifyTests(SimpleTestCase):
    def test_addresses(self):
        self.assertEqual(classify_recovery_query("192.0.2.10"), ("ip", "192.0.2.10"))
        self.assertEqual(classify_recovery_query(" 192.0.2.10/24 "), ("ip", "192.0.2.10"))
        self.assertEqual(classify_recovery_query("2001:DB8::0010/64"), ("ip", "2001:db8::10"))

    def test_asset_text(self):
        for text in ("vm-a", "00:00:5e:00:53:01", "0000.5e00.5301", "12345678", "web01.example.com",
                     "6f1c2d3e-0000-4000-8000-000000000001", "SN-1"):
            with self.subTest(text=text):
                self.assertEqual(classify_recovery_query(text), ("asset", text))

    def test_empty_and_invalid(self):
        self.assertEqual(classify_recovery_query("  "), ("empty", ""))
        for text in ("host:vm-a", "-vm-a", '"vm a"', "vm-a mac:00", "'vm-a'", "x" * 256):
            with self.subTest(text=text):
                kind, message = classify_recovery_query(text)
                self.assertEqual(kind, "invalid")
                self.assertTrue(message)


class NativeLookupTests(TestCase):
    """vm-a then vm-b on 192.0.2.10; device dev-1 on 2001:db8::10."""

    def setUp(self):
        self.a_iface = vm_iface("vm-a", cluster=make_cluster("cl-1"))
        self.b_iface = vm_iface("vm-b")
        self.ip = new_ip("192.0.2.10/24", self.a_iface)
        self.during_a = timezone.now()
        edit(self.ip, assigned_object=None)
        self.gap = timezone.now()
        edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=self.b_iface)
        self.during_b = timezone.now()
        self.device = make_device("dev-1")
        new_ip("2001:db8::10/64", make_interface(self.device))

    def test_ipv4_lists_every_owner(self):
        result = recovery_lookup("192.0.2.10", None)
        self.assertEqual((result["kind"], result["ip_address"], result["error"]), ("ip", "192.0.2.10", ""))
        self.assertIsNone(result["at"])
        rows = rows_by_name(result)
        self.assertEqual(set(rows), {"vm-a", "vm-b"})
        for row in result["rows"]:
            self.assertEqual(set(row) & ROW_KEYS, ROW_KEYS)
        a, b = rows["vm-a"], rows["vm-b"]
        self.assertEqual((a["asset_type"], a["object_type"]), ("virtual_machine", VM))
        self.assertEqual(a["object_id"], self.a_iface.virtual_machine.pk)
        self.assertEqual((a["ownership"], a["confidence"]), ("confirmed", "strong"))
        self.assertEqual((a["cluster"], a["interfaces"]), ("cl-1", ["eth0"]))
        self.assertIsNotNone(a["assigned_at"])
        self.assertIsNotNone(a["released_at"])
        self.assertIsNone(b["released_at"])
        self.assertTrue(a["present"])
        self.assertIsNone(a["held_at"])
        self.assertEqual(result["vrfs"], [{"vrf_id": None, "vrf": "Global", "rd": "", "candidates": 2}])

    def test_ipv6_to_device(self):
        result = recovery_lookup("2001:DB8::10/64", None)
        (row,) = result["rows"]
        self.assertEqual((result["ip_address"], row["name"], row["asset_type"]), ("2001:db8::10", "dev-1", "device"))
        self.assertEqual(row["object_id"], self.device.pk)

    def test_vm_name_to_ip(self):
        result = recovery_lookup("vm-a", None)
        self.assertEqual(result["kind"], "asset")
        self.assertIn("assets", result)
        (row,) = result["rows"]
        self.assertEqual((row["ip_address"], row["name"], row["vrf"]), ("192.0.2.10", "vm-a", "Global"))

    def test_device_name_to_ip(self):
        (row,) = recovery_lookup("DEV-1", None)["rows"]
        self.assertEqual((row["ip_address"], row["name"]), ("2001:db8::10", "dev-1"))

    def test_point_in_time(self):
        result = recovery_lookup("192.0.2.10", None, at=self.during_a)
        self.assertEqual(result["at"], self.during_a)
        rows = rows_by_name(result)
        self.assertEqual((rows["vm-a"]["held_at"], rows["vm-b"]["held_at"]), (True, False))
        rows = rows_by_name(recovery_lookup("192.0.2.10", None, at=self.gap))
        self.assertEqual((rows["vm-a"]["held_at"], rows["vm-b"]["held_at"]), (False, False))
        (row,) = recovery_lookup("vm-b", None, at=self.during_b)["rows"]
        self.assertTrue(row["held_at"])

    def test_no_match(self):
        result = recovery_lookup("no-such-host", None)
        self.assertEqual((result["kind"], result["rows"]), ("asset", []))
        result = recovery_lookup("192.0.2.250", None)
        self.assertEqual((result["kind"], result["rows"], result["vrfs"]), ("ip", [], []))

    def test_invalid_and_empty(self):
        result = recovery_lookup("host:vm-a", None)
        self.assertEqual((result["kind"], result["rows"]), ("invalid", []))
        self.assertTrue(result["error"])
        self.assertEqual(recovery_lookup("", None)["kind"], "empty")

    def test_same_named_distinct_assets(self):
        first = vm_iface("app", cluster=make_cluster("cl-x"))
        second = vm_iface("app", cluster=make_cluster("cl-y"))
        new_ip("192.0.2.42/24", first)
        new_ip("192.0.2.43/24", second)
        rows = recovery_lookup("app", None)["rows"]
        self.assertEqual(sorted((r["ip_address"], r["cluster"]) for r in rows),
                         [("192.0.2.42", "cl-x"), ("192.0.2.43", "cl-y")])
        self.assertEqual(len({r["object_id"] for r in rows}), 2)

    def test_global_search_setting_does_not_matter(self):
        results = []
        for enabled in (True, False):
            with override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)):
                results.append([(r["ip_address"], r["name"]) for r in recovery_lookup("vm-a", None)["rows"]])
                results.append([r["name"] for r in recovery_lookup("192.0.2.10", None)["rows"]])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[1], results[3])
        self.assertEqual(results[0], [("192.0.2.10", "vm-a")])

    def test_stored_events_unchanged(self):
        def snapshot():
            return list(HistoricalIPEvent.objects.order_by("pk").values())

        before = snapshot()
        for text in ("192.0.2.10", "vm-a", "dev-1", "2001:db8::10"):
            recovery_lookup(text, None, at=self.during_a)
        self.assertEqual(snapshot(), before)


class RenamedAndDeletedTests(TestCase):
    def test_renamed_vm_keeps_its_historical_name(self):
        iface = vm_iface("vm-old")
        vm_pk = iface.virtual_machine.pk
        ip = new_ip("192.0.2.20/24", iface)
        edit(ip, assigned_object=None)
        edit(VirtualMachine.objects.get(pk=vm_pk), name="vm-new")
        (row,) = recovery_lookup("192.0.2.20", None)["rows"]
        self.assertEqual(row["name"], "vm-old")
        self.assertNotIn("vm-new", [n["name"] for n in row["names"] if n["evidence"] == "change"])
        # Historical alias: the old name finds the address; the new name finds it too, labelled as it was.
        (row,) = recovery_lookup("vm-old", None)["rows"]
        self.assertEqual((row["ip_address"], row["name"]), ("192.0.2.20", "vm-old"))
        (row,) = recovery_lookup("vm-new", None)["rows"]
        self.assertEqual((row["ip_address"], row["name"]), ("192.0.2.20", "vm-old"))

    def test_deleted_vm(self):
        iface = vm_iface("vm-gone")
        vm_pk = iface.virtual_machine.pk
        new_ip("192.0.2.21/24", iface)
        delete(VirtualMachine.objects.get(pk=vm_pk))
        for text in ("192.0.2.21", "vm-gone"):
            with self.subTest(text=text):
                (row,) = recovery_lookup(text, None)["rows"]
                self.assertEqual((row["name"], row["object_id"]), ("vm-gone", vm_pk))
                self.assertFalse(row["present"])
                self.assertIsNotNone(row["deleted"]["time"])
                self.assertIn("change_id", row["deleted"])
                self.assertIsNotNone(row["asset_pk"])
                self.assertIsNotNone(row["released_at"])

    def test_deleted_device(self):
        device = make_device("dev-gone")
        new_ip("198.51.100.20/24", tracked(lambda: make_interface(device)))
        delete(Device.objects.get(pk=device.pk))
        (row,) = recovery_lookup("198.51.100.20", None)["rows"]
        self.assertEqual((row["name"], row["asset_type"]), ("dev-gone", "device"))
        self.assertFalse(row["present"])
        self.assertIsNotNone(row["deleted"])
        (row,) = recovery_lookup("dev-gone", None)["rows"]
        self.assertEqual(row["ip_address"], "198.51.100.20")


class ImportedLookupTests(TestCase):
    def setUp(self):
        self.source = make_source("rl-csv", source_timezone="UTC")

    def test_same_ip_in_two_vrfs_and_narrowing(self):
        blue = VRF.objects.create(name="blue", rd="65000:1")
        red = VRF.objects.create(name="red", rd="65000:2")
        for vrf, owner in ((blue, "host-blue"), (red, "host-red")):
            stored(self.source, "198.51.100.30", "assigned", T0, f"rl-vrf-{vrf.pk}", owner_name=owner,
                   vrf=vrf, vrf_name=vrf.name, vrf_rd=vrf.rd)
        result = recovery_lookup("198.51.100.30", None)
        self.assertEqual(sorted((v["vrf_id"], v["vrf"], v["rd"], v["candidates"]) for v in result["vrfs"]),
                         sorted([(blue.pk, "blue", "65000:1", 1), (red.pk, "red", "65000:2", 1)]))
        self.assertEqual(sorted((r["name"], r["vrf_id"]) for r in result["rows"]),
                         sorted([("host-blue", blue.pk), ("host-red", red.pk)]))
        result = recovery_lookup("198.51.100.30", None, vrf_id=blue.pk)
        self.assertEqual(result["scope_vrf_id"], blue.pk)
        self.assertEqual([r["name"] for r in result["rows"]], ["host-blue"])
        unknown = recovery_lookup("198.51.100.30", None, vrf_id=999999)
        self.assertEqual(unknown["rows"], [])
        # Asset mode honours the narrowing too.
        self.assertEqual([r["name"] for r in recovery_lookup("host-red", None, vrf_id=blue.pk)["rows"]], [])
        self.assertEqual([r["name"] for r in recovery_lookup("host-red", None, vrf_id=red.pk)["rows"]], ["host-red"])

    def test_mac_lookup(self):
        stored(self.source, "198.51.100.40", "assigned", T0, "rl-mac", owner_name="host-mac",
               mac_address="00:00:5E:00:53:01", interface_name="eth1")
        for text in ("00:00:5e:00:53:01", "00-00-5E-00-53-01", "0000.5e00.5301"):
            with self.subTest(text=text):
                (row,) = recovery_lookup(text, None)["rows"]
                self.assertEqual((row["ip_address"], row["name"]), ("198.51.100.40", "host-mac"))
                self.assertEqual(row["mac_addresses"], ["00:00:5E:00:53:01"])

    def test_uuid_lookup(self):
        uuid = "6f1c2d3e-0000-4000-8000-000000000001"
        stored(self.source, "198.51.100.41", "assigned", T0, "rl-uuid", owner_name="host-uuid",
               owner_identifiers={"instance_uuid": {"value": uuid, "provider": "hypervisor"}})
        (row,) = recovery_lookup(uuid.upper(), None)["rows"]
        self.assertEqual((row["ip_address"], row["name"]), ("198.51.100.41", "host-uuid"))

    def test_serial_lookup(self):
        native = get_native_source()
        asset = HistoricalAsset.objects.create(
            source=native, object_type=VM, object_id=991001, name="vm-serial", serial="SN-RL-1",
            deleted_time=T0 + timedelta(days=5),
        )
        stored(native, "198.51.100.42", "assigned", T0, "rl-serial", evidence="change", owner_name="vm-serial",
               owner_type="virtualmachine", owner_object_type=VM, owner_object_id=991001)
        (row,) = recovery_lookup("SN-RL-1", None)["rows"]
        self.assertEqual((row["ip_address"], row["name"], row["asset_pk"]), ("198.51.100.42", "vm-serial", asset.pk))
        self.assertIn({"key": "serial", "value": "SN-RL-1", "provider": "netbox"}, row["identifiers"])

    def test_hostname_and_fqdn(self):
        stored(self.source, "198.51.100.50", "assigned", T0, "rl-dns", owner_name="web01",
               dns_name="web01.example.com")
        stored(self.source, "198.51.100.51", "assigned", T0, "rl-host", owner_name="db01", hostname="db01")
        (row,) = recovery_lookup("WEB01.example.com", None)["rows"]
        self.assertEqual(row["ip_address"], "198.51.100.50")
        (row,) = recovery_lookup("db01.example.net", None)["rows"]
        self.assertEqual((row["ip_address"], row["name"]), ("198.51.100.51", "db01"))

    def test_missing_evidence_is_unknown(self):
        stored(self.source, "198.51.100.60", "assigned", T0, "rl-unknown", owner_type="device")
        (row,) = recovery_lookup("198.51.100.60", None)["rows"]
        self.assertEqual((row["ownership"], row["name"], row["asset_pk"]), ("unknown", "", None))

    def test_weak_imported_owner_is_inferred(self):
        stored(self.source, "198.51.100.61", "assigned", T0, "rl-weak", owner_name="host-w")
        stored(self.source, "198.51.100.61", "unassigned", T0 + timedelta(days=1), "rl-weak-2", owner_name="host-w")
        (row,) = recovery_lookup("198.51.100.61", None)["rows"]
        self.assertEqual((row["ownership"], row["confidence"]), ("inferred", "weak"))
        self.assertEqual(row["released_at"], T0 + timedelta(days=1))

    def test_observation_only_is_observed(self):
        stored(get_native_source(), "198.51.100.62", "observed", T0, "rl-obs", evidence="observed",
               owner_name="vm-seen", owner_type="virtualmachine", owner_object_type=VM, owner_object_id=991002)
        (row,) = recovery_lookup("198.51.100.62", None)["rows"]
        self.assertEqual((row["ownership"], row["confidence"]), ("observed", "low"))
        self.assertEqual(row["last_confirmed"], T0)
        self.assertIsNone(row["assigned_at"])

    def test_ambiguous_ownership_returns_every_candidate(self):
        other = make_source("rl-other", source_timezone="UTC")
        stored(self.source, "198.51.100.70", "assigned", T0, "rl-amb-1", owner_name="host-p")
        stored(other, "198.51.100.70", "assigned", T0 + timedelta(days=1), "rl-amb-2", owner_name="host-q")
        result = recovery_lookup("198.51.100.70", None, at=T0 + timedelta(days=2))
        rows = rows_by_name(result)
        self.assertEqual(set(rows), {"host-p", "host-q"})
        for row in rows.values():
            self.assertEqual(row["ownership"], "ambiguous")
            self.assertIsNone(row["held_at"])

    def test_renamed_imported_owner_name_at(self):
        native = get_native_source()
        for i, (event_type, name) in enumerate((("assigned", "vm-r1"), ("updated", "vm-r2"))):
            stored(native, "198.51.100.63", event_type, T0 + timedelta(days=i), f"rl-ren-{i}", evidence="change",
                   identity_provenance="recorded", owner_name=name, owner_type="virtualmachine",
                   owner_object_type=VM, owner_object_id=991003)
        (row,) = recovery_lookup("198.51.100.63", None)["rows"]
        self.assertEqual(row["name"], "vm-r2")
        self.assertEqual({n["name"] for n in row["names"]}, {"vm-r1", "vm-r2"})
        (row,) = recovery_lookup("198.51.100.63", None, at=T0 + timedelta(hours=1))["rows"]
        self.assertEqual(row["name"], "vm-r1")

    def test_query_count_does_not_grow_with_history(self):
        def seed(ip, count):
            for i in range(count):
                stored(self.source, ip, "assigned" if i % 2 == 0 else "unassigned", T0 + timedelta(hours=i),
                       f"rl-q-{ip}-{i}", owner_name=f"host-{i // 2}")

        seed("198.51.100.80", 6)
        seed("198.51.100.81", 60)
        recovery_lookup("198.51.100.82", None)  # warm caches
        counts = []
        for ip in ("198.51.100.80", "198.51.100.81"):
            with CaptureQueriesContext(connection) as ctx:
                result = recovery_lookup(ip, None, at=T0 + timedelta(hours=3))
            counts.append(len(ctx.captured_queries))
        self.assertEqual(len(result["rows"]), 30)
        self.assertLessEqual(counts[1], counts[0] + 1, counts)
        self.assertLessEqual(counts[1], 16, counts)


SECRETS = ("secret-rl", "SN-RL-SECRET", "00:00:5E:00:53:77", "eth-rl")


class RestrictedLookupTests(GrantMixin, TestCase):
    """A present device the user may not view, described by current-inventory (provenance current) details."""

    def setUp(self):
        self.user = get_user_model().objects.create(username="rl-limited")
        self.device = make_device("secret-rl")
        iface = make_interface(self.device, "eth-rl")
        native = get_native_source()
        stored(native, "192.0.2.90", "assigned", T0, "rl-secret", evidence="change", identity_provenance="current",
               owner_name="secret-rl", owner_type="device", owner_object_type=DEVICE, owner_object_id=self.device.pk,
               interface_name="eth-rl", mac_address="00:00:5E:00:53:77", assigned_object_type="dcim.interface",
               assigned_object_id=iface.pk,
               owner_identifiers={"serial": {"value": "SN-RL-SECRET", "provider": "netbox"}})
        HistoricalAsset.objects.update_or_create(
            source=native, object_type=DEVICE, object_id=self.device.pk,
            defaults={"name": "secret-rl", "serial": "SN-RL-SECRET"},
        )
        self.grant("historicalipevent", ["view"])
        self.grant("historicalasset", ["view"])

    def fresh(self):
        return get_user_model().objects.get(pk=self.user.pk)

    def assert_no_secret(self, result):
        text = json.dumps(result, default=str)
        for secret in SECRETS:
            self.assertNotIn(secret, text.replace(result["query"], ""))

    def test_hidden_values_never_match(self):
        for text in ("secret-rl", "SN-RL-SECRET", "00:00:5e:00:53:77", "secret"):
            with self.subTest(text=text):
                result = recovery_lookup(text, self.user)
                self.assertEqual((result["rows"], result["assets"]), ([], []))
                self.assert_no_secret(result)

    def test_ip_mode_hides_the_owner(self):
        result = recovery_lookup("192.0.2.90", self.user)
        for row in result["rows"]:
            self.assertEqual((row["name"], row["object_id"], row["asset_pk"]), ("", None, None))
            self.assertEqual(row["ownership"], "unknown")
        self.assert_no_secret(result)

    def test_device_viewer_finds_by_mac_and_serial(self):
        self.grant("device", ["view"], app_label="dcim")
        self.grant("interface", ["view"], app_label="dcim")
        for text in ("00:00:5e:00:53:77", "SN-RL-SECRET"):
            with self.subTest(text=text):
                (row,) = recovery_lookup(text, self.fresh())["rows"]
                self.assertEqual((row["ip_address"], row["name"]), ("192.0.2.90", "secret-rl"))

    def test_no_asset_pk_without_asset_permission(self):
        iface = vm_iface("vm-del")
        new_ip("192.0.2.91/24", iface)
        delete(iface.virtual_machine)
        user = get_user_model().objects.create(username="rl-events-only")
        self.user = user
        self.grant("historicalipevent", ["view"])
        (row,) = recovery_lookup("192.0.2.91", user)["rows"]
        self.assertEqual(row["name"], "vm-del")
        self.assertIsNone(row["asset_pk"])

    def test_nothing_visible_without_permissions(self):
        user = get_user_model().objects.create(username="rl-none")
        for text in ("192.0.2.90", "secret-rl"):
            self.assertEqual(recovery_lookup(text, user)["rows"], [])

    def test_hidden_vrf_is_like_an_unknown_one(self):
        vrf = VRF.objects.create(name="hidden-vrf", rd="65000:9")
        stored(make_source("rl-vrf-src", source_timezone="UTC"), "192.0.2.92", "assigned", T0, "rl-hv",
               owner_name="host-hv", vrf=vrf, vrf_name=vrf.name, vrf_rd=vrf.rd)
        hidden = recovery_lookup("192.0.2.92", self.user, vrf_id=vrf.pk)
        unknown = recovery_lookup("192.0.2.92", self.user, vrf_id=999999)
        self.assertEqual(hidden["rows"], [])
        self.assertEqual(unknown["rows"], [])
        self.assertEqual(hidden["vrfs"], unknown["vrfs"])


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class RecoveryApiTests(GrantMixin, APITestCase):
    user_permissions = ()

    def setUp(self):
        super().setUp()
        new_ip("192.0.2.95/24", vm_iface("vm-api"))

    def get(self, **params):
        return self.client.get(reverse("plugins-api:netbox_ip_history-api:recovery"), params, **self.header)

    def test_requires_permission(self):
        self.assertEqual(self.get(q="192.0.2.95").status_code, 403)

    def test_shape_and_modes(self):
        self.grant("historicalipevent", ["view"])
        response = self.get(q="192.0.2.95")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual((data["kind"], data["ip_address"]), ("ip", "192.0.2.95"))
        (row,) = data["rows"]
        self.assertEqual(set(row) & ROW_KEYS, ROW_KEYS)
        self.assertEqual(row["name"], "vm-api")
        data = self.get(q="vm-api", at="2030-01-01").json()
        self.assertEqual((data["kind"], [r["ip_address"] for r in data["rows"]]), ("asset", ["192.0.2.95"]))
        self.assertIn("assets", data)

    def test_invalid_input(self):
        self.grant("historicalipevent", ["view"])
        for params in ({"q": ""}, {"q": "host:vm-api"}, {"q": "vm-api", "at": "yesterday"}):
            with self.subTest(params=params):
                self.assertEqual(self.get(**params).status_code, 400)

    def test_read_only(self):
        self.grant("historicalipevent", ["view"])
        response = self.client.post(reverse("plugins-api:netbox_ip_history-api:recovery"), {}, **self.header)
        self.assertEqual(response.status_code, 405)


class AssetModeAttributionTests(TestCase):
    """Review F1: each asset-mode row carries its own owner's details, one row per owner and address."""

    def test_same_named_owners_keep_their_own_details(self):
        a = VirtualMachine.objects.create(name="dupx", cluster=make_cluster("cl-pa"))
        b = VirtualMachine.objects.create(name="dupx", cluster=make_cluster("cl-pb"))
        native = get_native_source()
        HistoricalAsset.objects.filter(source=native, object_type=VM).delete()
        HistoricalAsset.objects.create(source=native, object_type=VM, object_id=a.pk, name="dupx", site_name="SITE-A")
        HistoricalAsset.objects.create(source=native, object_type=VM, object_id=b.pk, name="dupx", site_name="SITE-B")
        ip, day = "192.0.2.150", timedelta(days=1)
        common = {"evidence": "change", "identity_provenance": "recorded", "owner_name": "dupx"}
        stored(native, ip, "assigned", T0, "pa1", owner_object_type=VM, owner_object_id=a.pk, **common)
        stored(native, ip, "unassigned", T0 + day, "pa2", owner_object_type=VM, owner_object_id=a.pk, **common)
        stored(native, ip, "assigned", T0 + 2 * day, "pw1", **common)
        stored(native, ip, "unassigned", T0 + 3 * day, "pw2", **common)
        stored(native, ip, "assigned", T0 + 4 * day, "pb1", owner_object_type=VM, owner_object_id=b.pk, **common)

        rows = recovery_lookup("dupx", None)["rows"]
        keys = [(r["ip_address"], r["vrf_id"], r["owner_key"]) for r in rows]
        self.assertEqual(len(keys), len(set(keys)))  # no owner listed twice for one address
        by_object = {r["object_id"]: r for r in rows}
        self.assertEqual(by_object[a.pk]["site"], "SITE-A")
        self.assertEqual(by_object[b.pk]["site"], "SITE-B")
        self.assertNotEqual(by_object[a.pk]["asset_pk"], by_object[b.pk]["asset_pk"])
        if None in by_object:  # the name-only owner has no asset record to link
            self.assertIsNone(by_object[None]["asset_pk"])
            self.assertEqual(by_object[None]["site"], "")
