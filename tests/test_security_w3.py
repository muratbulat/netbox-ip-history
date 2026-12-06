"""
Security review fixes (security-review.md H1, M1): current inventory details read from the live inventory
(provenance ``current``) and present-asset columns are shown only to users who may view the device / VM.

The probe of the review as regression tests. Device ``secret-dev`` (serial SN-SECRET, asset tag AT-SECRET)
exists without any change record; an observation (``observe_inventory``) and a native backfill row describe
it with provenance ``current``. The test user holds only the event (and asset) view permission.
Synthetic data only (RFC 5737).
"""

import csv
import io
import json
import os
import stat
import tempfile
from unittest import mock

from dcim.models import Device
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ipam.models import IPAddress
from utilities.testing import APITestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.choices import ProvenanceChoices as P
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent, HistoryRepairChange
from netbox_ip_history.services import repair
from netbox_ip_history.services.observe import observe_inventory
from netbox_ip_history.signals import get_native_source, record_object_changes

from .helpers import make_device, make_interface
from .qa_helpers import GrantMixin, tracked
from .test_w2_resolver import TRACKING_OFF, new_ip, vm_iface
from .test_w3_repair import RepairScenarioMixin, by_event, ip_change, legacy_row

API = "plugins-api:netbox_ip_history-api"
UI = "plugins:netbox_ip_history"
SECRETS = ("secret-dev", "SN-SECRET", "AT-SECRET", "eth-secret", "00:00:5E:00:53:99")
EVENT_IDENTITY = (
    "owner_name", "device_name", "virtual_machine_name", "interface_name", "mac_address", "cluster_name",
    "owner_object_type", "assigned_object_type",
)


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class CurrentDetailsBase(GrantMixin, APITestCase):
    user_permissions = ()

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.device = make_device("secret-dev")
        Device.objects.filter(pk=self.device.pk).update(serial="SN-SECRET", asset_tag="AT-SECRET")
        self.iface = make_interface(self.device, "eth-secret")
        # No change record: what the observation and the backfill describe comes from the live inventory.
        self.observed_ip = IPAddress.objects.create(address="192.0.2.99/24", assigned_object=self.iface)
        observe_inventory()
        # Backfill: an ipaddress change recorded later (outside the request), the device never changed.
        self.backfill_ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.98/24",
                                                                    assigned_object=self.iface))
        change = self.backfill_ip_change()
        HistoricalIPEvent.objects.filter(source_record_id=str(change.pk)).delete()
        record_object_changes([change])
        self.observed = HistoricalIPEvent.objects.get(ip_address="192.0.2.99", event_type="observed")
        self.backfilled = HistoricalIPEvent.objects.get(ip_address="192.0.2.98", source_record_id=str(change.pk))
        # Precondition: both rows hold current-inventory details.
        for event in (self.observed, self.backfilled):
            self.assertEqual(event.identity_provenance, P.CURRENT)
            self.assertEqual(event.owner_name, "secret-dev")
            self.assertEqual(event.owner_identifiers["serial"]["value"], "SN-SECRET")
        self.asset = HistoricalAsset.objects.get(object_type="dcim.device", object_id=self.device.pk)
        self.assertEqual(self.asset.serial, "SN-SECRET")
        self.deleted_asset = HistoricalAsset.objects.create(
            source=get_native_source(), object_type="dcim.device", object_id=self.device.pk + 1000,
            name="gone-dev", serial="SN-GONE", deleted_time="2026-02-01T00:00:00+00:00", deleted_by="remover",
            names=[{"name": "gone-dev", "first_seen": "2026-01-01T00:00:00+00:00",
                    "last_seen": "2026-01-02T00:00:00+00:00", "evidence": "change"}],
        )
        self.grant("historicalipevent", ["view"])

    def backfill_ip_change(self):
        from core.models import ObjectChange

        return ObjectChange.objects.get(changed_object_type__model="ipaddress",
                                        changed_object_id=self.backfill_ip.pk)

    def api(self, view, **params):
        return self.client.get(reverse(f"{API}:{view}"), params, **self.header)

    def ui(self, view, *args, **params):
        return self.client.get(reverse(f"{UI}:{view}", args=args), params)

    def grant_device_view(self):
        self.grant("device", ["view"], app_label="dcim")
        self.grant("interface", ["view"], app_label="dcim")

    def assert_no_secret(self, text):
        for secret in SECRETS:
            self.assertNotIn(secret, text)


class EventApiTests(CurrentDetailsBase):
    def test_list_hides_current_details(self):
        response = self.api("historicalipevent-list")
        self.assertEqual(response.status_code, 200, response.content)
        rows = {row["id"]: row for row in response.json()["results"]}
        for event in (self.observed, self.backfilled):
            row = rows[event.pk]
            for field in EVENT_IDENTITY:
                self.assertFalse(row[field], field)
            for field in ("owner_object_id", "assigned_object_id", "cluster_id"):
                self.assertIsNone(row[field], field)
            self.assertEqual(row["owner_identifiers"], {})
            self.assertEqual(row["identity_provenance"], P.UNKNOWN)
            self.assertEqual(row["ip_address"], event.ip_address)  # the event itself stays visible
        self.assert_no_secret(response.content.decode())

    def test_detail_hides_current_details(self):
        response = self.client.get(
            reverse(f"{API}:historicalipevent-detail", args=[self.observed.pk]), **self.header
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["owner_name"], "")
        self.assert_no_secret(response.content.decode())

    def test_device_viewer_sees_everything(self):
        self.grant_device_view()
        response = self.api("historicalipevent-list")
        rows = {row["id"]: row for row in response.json()["results"]}
        for event in (self.observed, self.backfilled):
            row = rows[event.pk]
            self.assertEqual((row["owner_name"], row["interface_name"]), ("secret-dev", "eth-secret"))
            self.assertEqual(row["owner_identifiers"]["serial"]["value"], "SN-SECRET")
            self.assertEqual(row["owner_object_id"], self.device.pk)
            self.assertEqual(row["identity_provenance"], P.CURRENT)

    def test_name_filters_do_not_match_hidden_values(self):
        total = self.api("historicalipevent-list").json()["count"]
        for params in ({"q": "secret-dev"}, {"q": "host:secret-dev"}, {"q": "interface:eth-secret"},
                       {"owner_name": "secret-dev"}, {"owner_name__ic": "secret"}, {"device_name": "secret-dev"},
                       {"interface_name": "eth-secret"}, {"q": "SN-SECRET"}):
            with self.subTest(params=params):
                self.assertEqual(self.api("historicalipevent-list", **params).json()["count"], 0)
        # Negations behave as if the hidden value were blank: hiding a row would reveal the name too.
        self.assertEqual(self.api("historicalipevent-list", owner_name__n="secret-dev").json()["count"], total)
        self.assertEqual(self.api("historicalipevent-list", q="-secret-dev").json()["count"], total)
        # Non-identity terms still find the (redacted) rows.
        self.assertEqual(self.api("historicalipevent-list", q="192.0.2.99").json()["count"], 1)

    def test_name_filters_match_for_device_viewers(self):
        self.grant_device_view()
        self.assertEqual(self.api("historicalipevent-list", q="secret-dev").json()["count"], 2)
        self.assertEqual(self.api("historicalipevent-list", owner_name="secret-dev").json()["count"], 2)

    def test_list_query_count_is_constant(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                response = self.api("historicalipevent-list", limit=100)
            self.assertEqual(response.status_code, 200)
            return len(queries)

        few = count()
        for index in range(10):
            IPAddress.objects.create(address=f"192.0.2.{150 + index}/24", assigned_object=self.iface)
        observe_inventory()
        self.assertGreaterEqual(HistoricalIPEvent.objects.count(), 12)
        self.assertEqual(count(), few)


class TimelineTests(CurrentDetailsBase):
    def test_timeline_api_hides_current_details(self):
        for ip in ("192.0.2.99", "192.0.2.98"):
            response = self.api("timeline", ip=ip)
            self.assertEqual(response.status_code, 200)
            entries = response.json()
            self.assertTrue(entries)
            for entry in entries:
                self.assertEqual((entry["owner_name"], entry["interface_name"], entry["mac_address"]), ("", "", ""))
                self.assertIsNone(entry["owner_object_id"])
                self.assertEqual(entry["provenance"], P.UNKNOWN)
            self.assert_no_secret(response.content.decode())

    def test_timeline_owner_filter_does_not_match_hidden_names(self):
        self.assertEqual(self.api("timeline", ip="192.0.2.99", owner="secret").json(), [])
        self.grant_device_view()
        self.assertEqual(len(self.api("timeline", ip="192.0.2.99", owner="secret").json()), 1)

    def test_timeline_ui_search_and_exports(self):
        for params in ({"ip": "192.0.2.99"}, {"q": "192.0.2"},
                       {"q": "192.0.2", "export": "csv"}, {"q": "192.0.2", "export": "json"},
                       {"ip": "192.0.2.99", "export": "csv"}):
            with self.subTest(params=params):
                response = self.ui("timeline", **params)
                self.assertEqual(response.status_code, 200)
                body = b"".join(response.streaming_content) if response.streaming else response.content
                self.assertIn(b"192.0.2.9", body)
                self.assert_no_secret(body.decode())

    def test_search_does_not_match_hidden_names(self):
        response = self.ui("timeline", q="secret-dev", export="csv")
        rows = list(csv.DictReader(io.StringIO(b"".join(response.streaming_content).decode())))
        self.assertEqual(rows, [])

    def test_device_viewer_sees_names_in_timeline(self):
        self.grant_device_view()
        entries = self.api("timeline", ip="192.0.2.99").json()
        self.assertEqual([e["owner_name"] for e in entries], ["secret-dev"])
        response = self.ui("timeline", q="secret-dev", export="csv")
        self.assertIn(b"secret-dev", b"".join(response.streaming_content))

    def test_compare_hides_current_details(self):
        response = self.api("compare", ip="192.0.2.99")
        self.assertEqual(response.status_code, 200)
        self.assert_no_secret(response.content.decode())

    def test_event_list_detail_and_export_ui(self):
        response = self.ui("historicalipevent_list")
        self.assertContains(response, "192.0.2.99")
        self.assert_no_secret(response.content.decode())
        response = self.ui("historicalipevent_list", export="table")
        body = b"".join(response.streaming_content) if response.streaming else response.content
        self.assertIn(b"192.0.2.99", body)
        self.assert_no_secret(body.decode())
        self.assertEqual(self.ui("historicalipevent_list", q="secret-dev").status_code, 200)
        self.assertNotContains(self.ui("historicalipevent_list", q="secret-dev"), "192.0.2.99")
        response = self.ui("historicalipevent", self.observed.pk)
        self.assertContains(response, "192.0.2.99")
        self.assert_no_secret(response.content.decode())


class OwnershipTests(CurrentDetailsBase):
    def test_ownership_has_no_hidden_owner(self):
        response = self.api("ownership", ip="192.0.2.99")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["owners"], [])
        self.assertTrue(all(not p["owner_known"] or not p["owner_name"] for p in data["periods"]))
        self.assert_no_secret(response.content.decode())
        self.assertNotIn(f'"owner_object_id":{self.device.pk}', response.content.decode().replace(" ", ""))

    def test_ownership_for_device_viewer(self):
        self.grant_device_view()
        data = self.api("ownership", ip="192.0.2.99").json()
        self.assertEqual([o["name"] for o in data["owners"]], ["secret-dev"])

    def test_asset_lookup_finds_nothing_hidden(self):
        self.grant("historicalasset", ["view"])
        for text in ("SN-SECRET", "secret-dev", "AT-SECRET", "secret"):
            with self.subTest(text=text):
                response = self.api("asset-lookup", q=text)
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data.pop("assets"), [])
                self.assertEqual(data.pop("query"), text)  # the echoed query is the user's own input
                self.assert_no_secret(json.dumps(data))

    def test_asset_lookup_for_device_viewer(self):
        self.grant("historicalasset", ["view"])
        self.grant_device_view()
        data = self.api("asset-lookup", q="SN-SECRET").json()
        self.assertEqual([a["name"] for a in data["assets"]], ["secret-dev"])
        self.assertIn("192.0.2.99", [a["ip_address"] for a in data["assets"][0]["addresses"]])

    def test_investigation_card_and_ip_tab(self):
        # The Timeline form field is "ip" (security review round 2: "ip_address" never rendered the card).
        response = self.ui("timeline", ip="192.0.2.99")
        self.assertContains(response, 'id="investigation"')
        self.assert_no_secret(response.content.decode())
        self.grant("ipaddress", ["view"], app_label="ipam")
        response = self.client.get(reverse("ipam:ipaddress_ip_history", args=[self.observed_ip.pk]))
        self.assertContains(response, 'id="investigation-ownership"')
        self.assert_no_secret(response.content.decode())


class AssetTests(CurrentDetailsBase):
    def setUp(self):
        super().setUp()
        self.grant("historicalasset", ["view"])

    def test_generic_asset_tabs_do_not_show_a_present_hidden_name(self):
        # NetBox's changelog and journal tabs render str(object) in the title (security review R2-M1).
        for tab in ("historicalasset_changelog", "historicalasset_journal"):
            with self.subTest(tab=tab):
                response = self.ui(tab, self.asset.pk)
                self.assertEqual(response.status_code, 200)
                self.assert_no_secret(response.content.decode())
        self.assertEqual(str(self.asset), f"dcim.device #{self.device.pk}")
        self.assertEqual(str(self.deleted_asset), self.deleted_asset.name)  # deleted: history, name kept

    def test_assets_api_hides_present_hidden_device(self):
        response = self.api("historicalasset-list")
        self.assertEqual(response.status_code, 200)
        rows = {row["id"]: row for row in response.json()["results"]}
        row = rows[self.asset.pk]
        for field in ("name", "serial", "site_name", "role_name", "status", "tenant_name", "location_name"):
            self.assertFalse(row[field], field)
        self.assertEqual(row["identifiers"], {})
        self.assertEqual(row["names"], [])  # the only name came from the live inventory
        self.assertEqual((row["object_type"], row["object_id"]), ("dcim.device", self.device.pk))
        self.assert_no_secret(response.content.decode())
        # A deleted device stays visible (history); deleted_by needs the changelog permission.
        gone = rows[self.deleted_asset.pk]
        self.assertEqual((gone["name"], gone["serial"]), ("gone-dev", "SN-GONE"))
        self.assertEqual(gone["deleted_by"], "")
        self.assertNotIn("remover", response.content.decode())

    def test_asset_api_detail(self):
        response = self.client.get(reverse(f"{API}:historicalasset-detail", args=[self.asset.pk]), **self.header)
        self.assertEqual(response.status_code, 200)
        self.assert_no_secret(response.content.decode())

    def test_deleted_by_with_changelog_permission(self):
        self.grant("objectchange", ["view"], app_label="core")
        rows = {r["id"]: r for r in self.api("historicalasset-list").json()["results"]}
        self.assertEqual(rows[self.deleted_asset.pk]["deleted_by"], "remover")
        response = self.ui("historicalasset", self.deleted_asset.pk)
        self.assertContains(response, "remover")

    def test_asset_filters_do_not_match_hidden_columns(self):
        for params in ({"q": "secret"}, {"q": "SN-SECRET"}, {"name": "secret-dev"}, {"serial": "SN-SECRET"}):
            with self.subTest(params=params):
                self.assertEqual(self.api("historicalasset-list", **params).json()["count"], 0)
        self.assertEqual(self.api("historicalasset-list", q="gone").json()["count"], 1)
        self.assertEqual(self.api("historicalasset-list", deleted_by="remover").json()["count"], 0)

    def test_asset_ui_list_detail_and_export(self):
        response = self.ui("historicalasset_list")
        self.assertContains(response, "gone-dev")
        self.assertNotContains(response, "remover")
        self.assert_no_secret(response.content.decode())
        response = self.ui("historicalasset_list", export="table")
        body = b"".join(response.streaming_content) if response.streaming else response.content
        self.assertIn(b"gone-dev", body)
        self.assert_no_secret(body.decode())
        response = self.ui("historicalasset", self.asset.pk)
        self.assertEqual(response.status_code, 200)
        self.assert_no_secret(response.content.decode())
        response = self.ui("historicalasset", self.deleted_asset.pk)
        self.assertContains(response, "SN-GONE")
        self.assertNotContains(response, "remover")

    def test_device_viewer_sees_asset_columns(self):
        self.grant_device_view()
        rows = {r["id"]: r for r in self.api("historicalasset-list").json()["results"]}
        self.assertEqual((rows[self.asset.pk]["name"], rows[self.asset.pk]["serial"]), ("secret-dev", "SN-SECRET"))
        self.assertEqual(self.api("historicalasset-list", q="SN-SECRET").json()["count"], 1)

    def test_asset_page_title_names_the_asset_only_for_device_viewers(self):
        # OPS-D14: the detail page title shows the name where the user may see it, else the neutral label.
        neutral = f"<title>dcim.device #{self.device.pk}"
        self.assertContains(self.ui("historicalasset", self.asset.pk), neutral)
        self.assertContains(self.ui("historicalasset", self.deleted_asset.pk), "<title>gone-dev")
        self.grant_device_view()
        response = self.ui("historicalasset", self.asset.pk)
        self.assertContains(response, "<title>secret-dev")

    def test_asset_csv_export_neutralises_formulas(self):
        HistoricalAsset.objects.filter(pk=self.deleted_asset.pk).update(name="=1+1")
        response = self.ui("historicalasset_list", export="table")
        body = (b"".join(response.streaming_content) if response.streaming else response.content).decode()
        self.assertIn("'=1+1", body)
        self.assertNotIn(",=1+1", body)


# Repair (security review L2, L3, L4; W3 review S3) ----------------------------------------------------------


class RepairHardeningTests(RepairScenarioMixin, TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_manifest_is_private(self):
        self.legacy_move()
        path, _sha, _out = self.write_plan(self.tmp.name)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        # Also when an existing world-readable file is overwritten.
        os.chmod(path, 0o644)
        self.write_plan(self.tmp.name)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_manifest_binding_includes_host_and_port(self):
        self.legacy_move()
        path, sha, _out = self.write_plan(self.tmp.name)
        database = json.loads(path.read_text())["content"]["database"]
        settings = connection.settings_dict
        self.assertEqual(database, {"name": settings["NAME"], "host": settings.get("HOST") or "",
                                    "port": str(settings.get("PORT") or "")})
        with mock.patch.dict(connection.settings_dict, {"HOST": "staging.example.invalid"}), \
                self.assertRaisesMessage(repair.RepairError, "planned on database"):
            repair.apply_manifest(path, sha)

    def rehashed_create(self, **after):
        self.legacy_move()
        path, _sha, _out = self.write_plan(self.tmp.name)
        document = json.loads(path.read_text())
        (create,) = [c for c in document["content"]["changes"] if c["action"] == "create"]
        create["after"].update(after)
        sha = repair.manifest_sha256(document["content"])
        path.write_text(json.dumps(document))
        return path, sha, create

    def test_create_with_invented_values_is_a_conflict(self):
        for after in ({"timestamp": "2020-01-01T00:00:00+00:00"}, {"ip_address": "192.0.2.77"},
                      {"prefix_length": 25}):
            with self.subTest(after=after):
                sid = transaction.savepoint()
                path, sha, create = self.rehashed_create(**after)
                run = repair.apply_manifest(path, sha)
                self.assertFalse(HistoricalIPEvent.objects.filter(fingerprint=create["fingerprint"]).exists())
                record = HistoryRepairChange.objects.get(run=run, action="create")
                self.assertFalse(record.applied)
                self.assertIn("conflict", record.evidence)
                transaction.savepoint_rollback(sid)

    def test_untampered_create_is_applied(self):
        path, sha, create = self.rehashed_create()
        repair.apply_manifest(path, sha)
        self.assertTrue(
            HistoricalIPEvent.objects.filter(fingerprint=create["fingerprint"], event_type=E.MOVED_AWAY).exists()
        )

    def test_legacy_row_without_created_time_is_not_stamped_recorded(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-null-created")
            ip = new_ip("192.0.2.53/24", iface)
        event = legacy_row(ip_change(ip).get(), event_type=E.CREATED, owner_name="vm-null-created",
                           owner_type="virtualmachine", interface_name="eth0")
        HistoricalIPEvent.objects.filter(pk=event.pk).update(created=None)
        (planned,) = by_event(repair.plan(), event)
        self.assertEqual(planned["after"]["identity_provenance"], P.UNKNOWN)
        self.assertNotIn("owner_name", planned["after"])  # live protection: never replaced
