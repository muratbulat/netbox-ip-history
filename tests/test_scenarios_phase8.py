"""
Phase 8: the 25 mandatory operational scenarios, end to end.

Every ObjectChange comes from real NetBox 4.7 event tracking (tests.qa_helpers.tracked), so live capture,
the changelog and the plugin's read paths (timeline, ownership, asset lookup, API, exports) are exercised
together. "Tracking off" (TRACKING_OFF) reproduces history that NetBox logged but the plugin did not record.
Each test method is one scenario, named test_sNN_<short>. Synthetic data only (RFC 5737, RFC 3849).
"""

import csv
import hashlib
import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from core.models import ObjectChange
from django.core.management import call_command
from django.db import transaction
from django.db.utils import DatabaseError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from ipam.models import VRF, IPAddress
from utilities.testing import APITestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent, HistoryRepairChange, HistoryRepairRun
from netbox_ip_history.services import repair
from netbox_ip_history.services.observe import observe_inventory
from netbox_ip_history.services.ownership import find_by_asset, owner_at, ownership
from netbox_ip_history.services.timeline import get_timeline, search_events
from netbox_ip_history.signals import backfill_native_events

from .helpers import make_device, make_interface
from .qa_helpers import GrantMixin, plugin_config, tracked
from .test_w2_resolver import TRACKING_OFF, edit, make_cluster, new_ip, vm_iface
from .test_w3_repair import RepairScenarioMixin, snapshot

API = "plugins-api:netbox_ip_history-api"
UI = "plugins:netbox_ip_history"
VM_TYPE = "virtualization.virtualmachine"
DEVICE_TYPE = "dcim.device"


def delete(obj):
    def run():
        obj.snapshot()
        obj.delete()

    tracked(run)


def stored(ip, **filters):
    return list(HistoricalIPEvent.objects.filter(ip_address=ip, **filters).order_by("timestamp", "pk"))


def digest():
    """A checksum over every stored event column (the immutable history)."""
    return hashlib.sha256(json.dumps(snapshot(), default=str, sort_keys=True).encode()).hexdigest()


class ScenarioBase(GrantMixin, APITestCase):
    """A superuser that can see everything; restricted users build their own context."""

    user_permissions = ()

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)

    def api(self, name, **params):
        response = self.client.get(reverse(f"{API}:{name}"), params, **self.header)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def ui_timeline(self, **params):
        return self.client.get(reverse(f"{UI}:timeline"), params)

    def timeline(self, ip, **kwargs):
        return get_timeline(ip, user=self.user, oldest_first=kwargs.pop("oldest_first", True), **kwargs)

    def own(self, ip, **kwargs):
        return ownership(ip, self.user, **kwargs)

    def owner_names(self, ip, **kwargs):
        return [p["owner_name"] for p in self.own(ip, **kwargs)["periods"]]


class AssetIdentityScenarios(ScenarioBase):
    """Scenarios 1-7: what happens to the asset behind an address."""

    def test_s01_offline_vm_keeps_ip_and_status_is_not_a_power_state(self):
        iface = vm_iface("vm-off", status="active")
        new_ip("192.0.2.10/24", iface)
        edit(iface.virtual_machine, status="offline")
        observe_inventory()

        # The address stays in the records and the owner period is still open: offline is not a release.
        entries = self.timeline("192.0.2.10")
        self.assertEqual([e["event_type"] for e in entries if e["event_type"] != E.OBSERVED], [E.CREATED])
        (period,) = self.own("192.0.2.10")["periods"]
        self.assertEqual((period["owner_name"], period["end"]), ("vm-off", None))

        asset = HistoricalAsset.objects.get(object_type=VM_TYPE, object_id=iface.virtual_machine.pk)
        self.assertEqual(asset.status, "offline")  # the NetBox status value, as NetBox names it
        payloads = [
            json.dumps(self.api("historicalasset-list")),
            json.dumps(self.api("timeline", ip="192.0.2.10"), default=str),
            json.dumps(self.api("ownership", ip="192.0.2.10"), default=str),
            json.dumps(self.api("asset-lookup", q="vm-off"), default=str),
        ]
        for text in payloads:
            self.assertNotIn("power", text.lower())
        detail = self.client.get(reverse(f"{UI}:historicalasset", args=[asset.pk]))
        self.assertEqual(detail.status_code, 200)
        page = detail.content.decode()
        body = page[page.index('class="page-body') :] if 'class="page-body' in page else page
        self.assertIn('id="attr_status">offline<', body)  # NetBox's own status value
        self.assertNotIn("powered", body.lower())

    def test_s02_ip_assigned_to_a_different_vm_gives_two_periods(self):
        a, b = vm_iface("vm-a"), vm_iface("vm-b")
        ip = new_ip("192.0.2.11/24", a)
        edit(ip, assigned_object=b)

        result = self.own("192.0.2.11")
        first, second = result["periods"]
        self.assertEqual((first["owner_name"], second["owner_name"]), ("vm-a", "vm-b"))
        self.assertIsNotNone(first["end"])
        self.assertIsNone(second["end"])
        self.assertEqual(result["reuse_count"], 2)

    def test_s03_renamed_vm_keeps_the_old_name_and_lists_both_aliases(self):
        iface = vm_iface("vm-old")
        vm = iface.virtual_machine
        ip = new_ip("192.0.2.12/24", iface)
        before_rename = timezone.now()
        edit(vm, name="vm-new")
        edit(IPAddress.objects.get(pk=ip.pk), description="touched after the rename")

        entries = self.timeline("192.0.2.12")
        self.assertEqual([e["owner_name"] for e in entries], ["vm-old", "vm-new"])  # names as of each change
        result = self.own("192.0.2.12", at=before_rename)
        self.assertEqual(result["owner_at"]["owner"]["object_id"], vm.pk)
        self.assertEqual(result["periods"][0]["names"], ["vm-old", "vm-new"])
        (owner,) = result["owners"]
        self.assertEqual({owner["name"], *owner["aliases"]}, {"vm-old", "vm-new"})
        asset = HistoricalAsset.objects.get(object_type=VM_TYPE, object_id=vm.pk)
        self.assertEqual({n["name"] for n in asset.names}, {"vm-old", "vm-new"})
        for text in ("vm-old", "vm-new"):  # either name finds the address
            (found,) = find_by_asset(text, self.user)["assets"]
            self.assertEqual([a["ip_address"] for a in found["addresses"]], ["192.0.2.12"])

    def test_s04_deleted_vm_leaves_deletion_evidence_and_is_found_by_name(self):
        iface = vm_iface("vm-gone")
        vm_pk = iface.virtual_machine.pk
        new_ip("192.0.2.13/24", iface)
        delete(iface.virtual_machine)

        asset = HistoricalAsset.objects.get(object_type=VM_TYPE, object_id=vm_pk)
        self.assertIsNotNone(asset.deleted_time)
        self.assertEqual(asset.deleted_by, "operator")
        (owner,) = self.own("192.0.2.13")["owners"]
        self.assertFalse(owner["present"])
        self.assertEqual(owner["deleted"]["by"], "operator")
        (found,) = find_by_asset("vm-gone", self.user)["assets"]
        self.assertEqual(found["deleted"]["by"], "operator")
        self.assertEqual([a["ip_address"] for a in found["addresses"]], ["192.0.2.13"])

    def test_s05_new_vm_with_the_same_name_is_a_distinct_asset(self):
        old = vm_iface("vm-twin")
        ip = new_ip("192.0.2.14/24", old)
        old_pk = old.virtual_machine.pk
        delete(old.virtual_machine)
        self.assertFalse(IPAddress.objects.filter(pk=ip.pk).exists())  # NetBox removes the IP with its interface
        new = vm_iface("vm-twin")
        new_ip("192.0.2.14/24", new)

        self.assertNotEqual(old_pk, new.virtual_machine.pk)
        self.assertEqual(HistoricalAsset.objects.filter(name="vm-twin").count(), 2)
        result = self.own("192.0.2.14")
        self.assertEqual(len(result["owners"]), 2)  # identity by object id: not merged by name
        self.assertEqual({o["object_id"] for o in result["owners"]}, {old_pk, new.virtual_machine.pk})
        self.assertEqual(len(find_by_asset("vm-twin", self.user)["assets"]), 2)

    def test_s06_same_vm_name_in_two_clusters_is_distinguished(self):
        one, two = vm_iface("vm-dup", make_cluster("cluster-1")), vm_iface("vm-dup", make_cluster("cluster-2"))
        new_ip("192.0.2.15/24", one)
        new_ip("192.0.2.16/24", two)

        events = {e.ip_address: e for e in HistoricalIPEvent.objects.filter(owner_name="vm-dup")}
        self.assertEqual(
            (events["192.0.2.15"].cluster_name, events["192.0.2.16"].cluster_name), ("cluster-1", "cluster-2")
        )
        self.assertNotEqual(events["192.0.2.15"].owner_object_id, events["192.0.2.16"].owner_object_id)
        assets = find_by_asset("vm-dup", self.user)["assets"]
        self.assertEqual({a["object_id"] for a in assets}, {one.virtual_machine.pk, two.virtual_machine.pk})
        self.assertEqual(self.own("192.0.2.15")["periods"][0]["cluster"], "cluster-1")
        self.assertEqual(self.own("192.0.2.16")["periods"][0]["cluster"], "cluster-2")

    def test_s07_device_and_vm_with_the_same_name_are_distinguished_by_type(self):
        device = tracked(lambda: make_device("same-name"))
        dev_iface = tracked(lambda: make_interface(device, "eth0"))
        vm = vm_iface("same-name")
        new_ip("192.0.2.17/24", dev_iface)
        new_ip("192.0.2.18/24", vm)

        events = {e.ip_address: e for e in HistoricalIPEvent.objects.filter(owner_name="same-name")}
        self.assertEqual(events["192.0.2.17"].owner_object_type, DEVICE_TYPE)
        self.assertEqual(events["192.0.2.18"].owner_object_type, VM_TYPE)
        self.assertNotEqual(events["192.0.2.17"].owner_type, events["192.0.2.18"].owner_type)
        assets = find_by_asset("same-name", self.user)["assets"]
        self.assertEqual({a["object_type"] for a in assets}, {DEVICE_TYPE, VM_TYPE})
        self.assertEqual(len({a["key"] for a in assets}), 2)


class AddressLifecycleScenarios(ScenarioBase):
    """Scenarios 8-15: address moves, reuse, VRFs, interfaces, searchability and point-in-time lookups."""

    def test_s08_address_change_records_moved_away_and_moved_here(self):
        iface = vm_iface("vm-move")
        ip = new_ip("192.0.2.20/24", iface)
        edit(ip, address="192.0.2.21/24")

        (away,) = stored("192.0.2.20", event_type=E.MOVED_AWAY)
        (here,) = stored("192.0.2.21", event_type=E.MOVED_HERE)
        self.assertEqual(away.counterpart_ip_address, "192.0.2.21")
        self.assertEqual(here.counterpart_ip_address, "192.0.2.20")
        self.assertEqual((away.owner_name, here.owner_name), ("vm-move", "vm-move"))
        self.assertEqual(away.source_record_id, here.source_record_id)  # one change, two facts
        old = self.own("192.0.2.20")["periods"][0]
        self.assertEqual((old["end_reason"], old["end_counterpart_ip"]), ("moved_away", "192.0.2.21"))
        new = self.own("192.0.2.21")["periods"][0]
        self.assertEqual((new["start_event"]["event_type"], new["start_counterpart_ip"]), ("moved_here", "192.0.2.20"))
        rows = self.api("timeline", ip="192.0.2.20")
        self.assertEqual([r["counterpart_ip"] for r in rows if r["event_type"] == E.MOVED_AWAY], ["192.0.2.21"])

    def test_s09_unassigned_and_reused_address_has_release_period_and_reuse_count(self):
        a, b = vm_iface("vm-first"), vm_iface("vm-second")
        ip = new_ip("192.0.2.22/24", a)
        edit(ip, assigned_object=None)
        released = timezone.now()
        edit(IPAddress.objects.get(pk=ip.pk), assigned_object=b)

        result = self.own("192.0.2.22", at=released)
        first, second = result["periods"]
        self.assertEqual((first["owner_name"], first["end_reason"]), ("vm-first", "unassigned"))
        self.assertEqual(second["owner_name"], "vm-second")
        self.assertGreater(second["start"], first["end"])
        self.assertEqual(result["reuse_count"], 2)
        self.assertEqual([o["name"] for o in result["previous_owners"]], ["vm-first"])
        self.assertEqual(result["owner_at"]["status"], "unassigned")  # the release window is explicit

    def test_s10_identical_ips_in_different_vrfs_stay_apart(self):
        red, blue = VRF.objects.create(name="RED", rd="65000:1"), VRF.objects.create(name="BLUE", rd="65000:2")
        new_ip("192.0.2.30/24", vm_iface("vm-red"), vrf=red)
        new_ip("192.0.2.30/24", vm_iface("vm-blue"), vrf=blue)

        for vrf, name in ((red, "vm-red"), (blue, "vm-blue")):
            with self.subTest(vrf.name):
                self.assertEqual([e["owner_name"] for e in self.timeline("192.0.2.30", scope_vrf=vrf)], [name])
                self.assertEqual(self.owner_names("192.0.2.30", scope_vrf=vrf), [name])
                rows = self.api("timeline", ip="192.0.2.30", vrf_id=vrf.pk)
                self.assertEqual([r["owner_name"] for r in rows], [name])
                self.assertEqual([r["vrf_id"] for r in rows], [vrf.pk])
                ownership_api = self.api("ownership", ip="192.0.2.30", vrf_id=vrf.pk)
                self.assertEqual([p["owner_name"] for p in ownership_api["periods"]], [name])
                events = self.api("historicalipevent-list", ip_address="192.0.2.30", vrf_id=vrf.pk)
                self.assertEqual([r["owner_name"] for r in events["results"]], [name])

    def test_s11_renamed_or_deleted_vrf_keeps_the_recorded_label_and_stays_reachable(self):
        vrf = VRF.objects.create(name="OLDVRF", rd="65000:7")
        iface = vm_iface("vm-vrf")
        ip = new_ip("192.0.2.31/24", iface, vrf=vrf)
        edit(vrf, name="NEWVRF")
        (created,) = stored("192.0.2.31", event_type=E.CREATED)
        self.assertEqual((created.vrf_name, created.vrf_id), ("OLDVRF", vrf.pk))  # rename does not rewrite it
        self.assertEqual(self.api("historicalipevent-list", vrf_id=vrf.pk)["count"], 1)

        delete(IPAddress.objects.get(pk=ip.pk))
        vrf_pk = vrf.pk
        VRF.objects.get(pk=vrf_pk).delete()
        created.refresh_from_db()
        self.assertEqual((created.vrf_name, created.vrf_rd, created.vrf_id), ("OLDVRF", "65000:7", None))
        reachable = self.api("historicalipevent-list", vrf="OLDVRF")
        self.assertIn(created.pk, [r["id"] for r in reachable["results"]])
        self.assertIn(created.pk, [e["pk"] for e in self.timeline("192.0.2.31", vrf="OLDVRF") if e["kind"] == "event"])
        self.assertTrue(self.api("timeline", ip="192.0.2.31", vrf="65000:7"))  # by the recorded RD as well

    def test_s12_renamed_or_deleted_interface_keeps_the_recorded_name(self):
        iface = vm_iface("vm-if", iface="eth0")
        ip = new_ip("192.0.2.32/24", iface)
        edit(iface, name="eth9")
        edit(IPAddress.objects.get(pk=ip.pk), description="after the interface rename")
        delete(iface)

        names = [e["interface_name"] for e in self.timeline("192.0.2.32")]
        self.assertEqual(names[0], "eth0")  # as recorded at creation
        self.assertEqual(names[1], "eth9")
        self.assertEqual(set(names), {"eth0", "eth9"})  # the deletion keeps the last recorded name
        self.assertFalse(IPAddress.objects.filter(pk=ip.pk).exists())
        self.assertEqual([p["interfaces"] for p in self.own("192.0.2.32")["periods"]], [["eth0", "eth9"]])

    def test_s13_deleted_assets_ip_remains_searchable_everywhere(self):
        iface = vm_iface("vm-searchable")
        new_ip("192.0.2.33/24", iface)
        delete(iface.virtual_machine)

        self.assertEqual({r["ip_address"] for r in self.api("historicalipevent-list", q="vm-searchable")["results"]},
                         {"192.0.2.33"})
        self.assertTrue(search_events("vm-searchable", user=self.user))
        self.assertTrue(self.timeline("192.0.2.33"))
        (found,) = find_by_asset("vm-searchable", self.user)["assets"]
        self.assertEqual([a["ip_address"] for a in found["addresses"]], ["192.0.2.33"])
        api_asset = self.api("asset-lookup", q="vm-searchable")["assets"][0]
        self.assertEqual([a["ip_address"] for a in api_asset["addresses"]], ["192.0.2.33"])
        for page in (self.ui_timeline(q="vm-searchable"), self.ui_timeline(asset="vm-searchable"),
                     self.ui_timeline(ip="192.0.2.33")):
            self.assertContains(page, "192.0.2.33")

    def test_s14_point_in_time_lookup_identifies_the_historical_owner(self):
        a, b = vm_iface("vm-then"), vm_iface("vm-now")
        ip = new_ip("192.0.2.34/24", a)
        during_a = timezone.now()
        edit(ip, assigned_object=b)
        during_b = timezone.now()

        self.assertEqual(owner_at("192.0.2.34", during_a, self.user)["owner"]["name"], "vm-then")
        self.assertEqual(owner_at("192.0.2.34", during_b, self.user)["owner"]["name"], "vm-now")
        data = self.api("ownership", ip="192.0.2.34", at=during_a.isoformat())
        self.assertEqual((data["owner_at"]["status"], data["owner_at"]["owner"]["name"]), ("owner", "vm-then"))
        lookup = find_by_asset("vm-then", self.user, at=during_a)["assets"][0]
        self.assertEqual([x["ip_address"] for x in lookup["at"]], ["192.0.2.34"])
        self.assertEqual(find_by_asset("vm-then", self.user, at=during_b)["assets"][0]["at"], [])

    def test_s15_insufficient_evidence_reports_uncertainty_never_a_silent_owner(self):
        before_everything = timezone.now() - timedelta(days=365)
        ip = new_ip("192.0.2.35/24", vm_iface("vm-evidence"))
        self.assertEqual(owner_at("192.0.2.35", before_everything, self.user)["status"], "unknown")
        self.assertEqual(owner_at("192.0.2.36", timezone.now(), self.user)["status"], "unknown")  # never seen

        # Known only from an inventory observation: the start is "at or before", so earlier times are candidates.
        iface = vm_iface("vm-seen", with_changelog=False)
        IPAddress.objects.create(address="192.0.2.37/24", assigned_object=iface)  # no change record at all
        observe_inventory()
        earlier = owner_at("192.0.2.37", before_everything, self.user)
        self.assertEqual(earlier["status"], "candidates")
        self.assertIsNone(earlier["owner"])
        self.assertEqual([c["name"] for c in earlier["candidates"]], ["vm-seen"])
        data = self.api("ownership", ip="192.0.2.37", at=before_everything.isoformat())
        self.assertEqual((data["owner_at"]["status"], data["owner_at"]["owner"]), ("candidates", None))
        self.assertTrue(ip.pk)


class RecordedFactScenarios(ScenarioBase):
    """Scenarios 16-19: recorded facts stay recorded; DNS and observations never pose as identity or dates."""

    def test_s16_historical_names_survive_repeated_native_backfills(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-h1")
            new_ip("192.0.2.40/24", iface)
            edit(iface.virtual_machine, name="vm-h2")
        call_command("import_ip_history", "--native", stdout=io.StringIO())
        (event,) = stored("192.0.2.40")
        self.assertEqual(event.owner_name, "vm-h1")  # as of the change, not the name at backfill time
        before = digest()
        fingerprints = [event.fingerprint]

        edit(iface.virtual_machine, name="vm-h3")  # later renames never leak into recorded facts
        call_command("import_ip_history", "--native", stdout=io.StringIO())
        call_command("import_ip_history", "--native", stdout=io.StringIO())
        backfill_native_events()

        self.assertEqual(digest(), before)
        self.assertEqual([e.fingerprint for e in stored("192.0.2.40")], fingerprints)
        self.assertEqual(stored("192.0.2.40")[0].owner_name, "vm-h1")

    def test_s17_historical_identity_survives_deletion_of_the_live_object(self):
        iface = vm_iface("vm-ident", cluster=make_cluster("cluster-ident"))
        vm_pk = iface.virtual_machine.pk
        new_ip("192.0.2.41/24", iface)
        (created,) = stored("192.0.2.41", event_type=E.CREATED)
        identity = (created.owner_name, created.owner_object_type, created.owner_object_id, created.cluster_name,
                    created.assigned_object_type, created.assigned_object_id, created.identity_provenance)
        delete(iface.virtual_machine)

        created.refresh_from_db()
        self.assertEqual(identity, (created.owner_name, created.owner_object_type, created.owner_object_id,
                                    created.cluster_name, created.assigned_object_type, created.assigned_object_id,
                                    created.identity_provenance))
        self.assertEqual((created.owner_object_type, created.owner_object_id), (VM_TYPE, vm_pk))
        (owner,) = self.own("192.0.2.41")["owners"]
        self.assertEqual((owner["object_id"], owner["name"], owner["present"]), (vm_pk, "vm-ident", False))
        self.assertTrue(owner["strong"])

    def test_s18_dns_names_never_replace_verified_asset_names(self):
        iface = vm_iface("vm-app")
        new_ip("192.0.2.42/24", iface, dns_name="web01.example.net")
        new_ip("192.0.2.43/24", None, dns_name="orphan.example.net")

        (entry,) = self.timeline("192.0.2.42")
        self.assertEqual((entry["owner_name"], entry["dns_name"]), ("vm-app", "web01.example.net"))
        self.assertEqual(self.own("192.0.2.42")["periods"][0]["owner_name"], "vm-app")
        (unassigned,) = self.timeline("192.0.2.43")
        self.assertEqual((unassigned["owner_name"], unassigned["dns_name"]), ("", "orphan.example.net"))
        self.assertEqual(self.own("192.0.2.43")["periods"], [])  # a DNS name is not an owner
        self.assertEqual(find_by_asset("web01", self.user)["assets"], [])

    def test_s19_initial_snapshot_invents_no_assignment_date(self):
        iface = vm_iface("vm-snap", with_changelog=False)
        IPAddress.objects.create(address="192.0.2.44/24", assigned_object=iface)  # existed before the plugin
        started = timezone.now()
        observe_inventory()
        finished = timezone.now()

        (event,) = stored("192.0.2.44")
        self.assertEqual((event.event_type, event.evidence), (E.OBSERVED, "observed"))
        self.assertTrue(started <= event.timestamp <= finished)  # the observation time, nothing earlier
        result = self.own("192.0.2.44")
        for period in result["periods"]:
            self.assertFalse(period["start_exact"])  # never an exact assignment start
            self.assertEqual(period["confidence"], "low")
            self.assertNotEqual(period["start_event"]["event_type"], E.ASSIGNED)
        entry = self.timeline("192.0.2.44")[0]
        self.assertEqual((entry["event_type"], entry["evidence"]), (E.OBSERVED, "observed"))
        self.assertNotEqual(entry["event_type"], E.ASSIGNED)


class RepairScenarios(RepairScenarioMixin, ScenarioBase):
    """Scenarios 20-22: the explicit repair of legacy rows."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.renamed_vm()
        self.deleted_vm()
        self.legacy_move()

    def counts(self):
        return (HistoricalIPEvent.objects.count(), HistoryRepairRun.objects.count(),
                HistoryRepairChange.objects.count(), ObjectChange.objects.count(), HistoricalAsset.objects.count())

    def apply(self, path, sha):
        call_command("repair_ip_history", "--apply", "--manifest", str(path), "--sha256", sha, stdout=io.StringIO())

    def test_s20_repair_dry_run_performs_no_writes(self):
        before, checksum = self.counts(), digest()
        write_errors, original = [], repair._plan_batch

        def probe(events, result):
            try:
                with transaction.atomic():
                    HistoryRepairRun.objects.create(mode="dry_run")
            except DatabaseError as exc:
                write_errors.append(exc)
            return original(events, result)

        with mock.patch.object(repair, "_plan_batch", probe):
            _path, sha, output = self.write_plan(self.tmp.name)
        self.assertIn("read-only", str(write_errors[0]).lower())  # the transaction itself refuses writes
        self.assertEqual((self.counts(), digest()), (before, checksum))
        self.assertIn(sha, output)
        content = json.loads(Path(_path).read_text())["content"]
        self.assertGreater(content["totals"]["changes"], 0)  # the dry run did find something to repair

    def test_s21_repair_apply_is_idempotent(self):
        path, sha, _ = self.write_plan(self.tmp.name)
        before = digest()
        self.apply(path, sha)
        applied = digest()
        self.assertNotEqual(applied, before)

        self.apply(path, sha)
        self.assertEqual(digest(), applied)
        replan = [c for c in repair.plan().changes if c["classification"] in repair.DEFAULT_CLASSES]
        self.assertEqual(replan, [])  # nothing left to repair
        path2, sha2, _ = self.write_plan(self.tmp.name)
        self.apply(path2, sha2)
        self.assertEqual(digest(), applied)

    def test_s22_repair_rollback_restores_the_exact_original_state(self):
        path, sha, _ = self.write_plan(self.tmp.name)
        original, before = snapshot(), digest()
        self.apply(path, sha)
        run = HistoryRepairRun.objects.get(mode="apply")
        self.assertNotEqual(digest(), before)

        call_command("repair_ip_history", "--rollback", str(run.pk), stdout=io.StringIO())
        self.assertEqual(snapshot(), original)  # every column of every event, including removed departure rows
        self.assertEqual(digest(), before)


class ConsistencyScenarios(ScenarioBase):
    """Scenarios 24-25: every surface tells the same story; the plugin does not depend on global search."""

    def build(self):
        a, b = vm_iface("vm-one"), vm_iface("vm-two")
        ip = new_ip("192.0.2.50/24", a)
        edit(ip, assigned_object=b)
        edit(IPAddress.objects.get(pk=ip.pk), assigned_object=None)
        return [(E.CREATED, "vm-one"), (E.REASSIGNED, "vm-two"), (E.UNASSIGNED, "vm-two")]

    @staticmethod
    def pairs(rows):
        def value(v):
            return v["value"] if isinstance(v, dict) else v

        return [(value(r["event_type"]), r["owner_name"]) for r in rows]

    def test_s24_events_timeline_api_and_exports_agree(self):
        expected = self.build()
        service = self.pairs(self.timeline("192.0.2.50"))
        self.assertEqual(len(service), 3)
        sources = {
            "service": service,
            "timeline api": self.pairs(self.api("timeline", ip="192.0.2.50", oldest_first="true")),
            "events api": self.pairs(
                sorted(self.api("historicalipevent-list", ip_address="192.0.2.50")["results"], key=lambda r: r["id"])
            ),
        }
        csv_export = self.ui_timeline(ip="192.0.2.50", oldest_first="1", export="csv")
        sources["csv export"] = self.pairs(csv.DictReader(io.StringIO(csv_export.content.decode())))
        json_export = self.ui_timeline(ip="192.0.2.50", oldest_first="1", export="json")
        sources["json export"] = self.pairs(json.loads(json_export.content))
        events_csv = self.client.get(reverse(f"{UI}:historicalipevent_list"), {"ip_address": "192.0.2.50",
                                                                                   "export": "table"})
        table = [{k.lower(): v for k, v in row.items()}
                 for row in csv.DictReader(io.StringIO(events_csv.content.decode()))]
        owner_column = next(k for k in table[0] if k.startswith("owner") and "type" not in k)
        sources["events table"] = [(r["event"], r[owner_column]) for r in sorted(table, key=lambda r: r["timestamp"])]
        labels = {E.CREATED: "Created", E.REASSIGNED: "Reassigned", E.UNASSIGNED: "Unassigned"}
        for name, rows in sources.items():
            with self.subTest(name):
                if name == "events table":
                    self.assertEqual(rows, [(labels[t], owner) for t, owner in expected])
                else:
                    self.assertEqual(rows, expected)
        ownership_api = self.api("ownership", ip="192.0.2.50")
        self.assertEqual([p["owner_name"] for p in ownership_api["periods"]], ["vm-one", "vm-two"])

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=False))
    def test_s25_investigation_works_with_global_search_disabled(self):
        self.build()
        self.assertEqual(self.pairs(self.api("timeline", ip="192.0.2.50", oldest_first="true")),
                         [(E.CREATED, "vm-one"), (E.REASSIGNED, "vm-two"), (E.UNASSIGNED, "vm-two")])
        self.assertEqual(len(self.api("historicalipevent-list", q="vm-two")["results"]), 2)
        self.assertEqual(len(self.api("ownership", ip="192.0.2.50")["periods"]), 2)
        self.assertEqual(len(self.api("asset-lookup", q="vm-one")["assets"]), 1)
        self.assertEqual(self.api("historicalasset-list", q="vm-one")["count"], 1)
        self.assertEqual(len(search_events("vm-one", user=self.user)), 1)
        for params in ({"ip": "192.0.2.50"}, {"q": "vm-two"}, {"asset": "vm-one"}):
            with self.subTest(params):
                page = self.ui_timeline(**params)
                self.assertContains(page, "192.0.2.50")
        self.assertEqual(self.ui_timeline(ip="192.0.2.50", export="csv").status_code, 200)
        self.assertEqual(self.client.get(reverse(f"{UI}:historicalipevent_list"), {"q": "vm-one"}).status_code, 200)
        self.assertEqual(self.client.get(reverse(f"{UI}:historicalasset_list")).status_code, 200)
        # The native global search stays free of plugin results; the plugin's own search is independent of it.
        search = self.client.get(reverse("search"), {"q": "vm-one"})
        self.assertEqual(search.status_code, 200)
        self.assertNotIn(str(HistoricalIPEvent._meta.verbose_name_plural).lower(), search.content.decode().lower())


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class RestrictedUserScenarios(GrantMixin, APITestCase):
    """Scenario 23: a user holding only some permissions sees only those historical and current facts."""

    user_permissions = ()

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def get_api(self, name, expected=200, **params):
        response = self.client.get(reverse(f"{API}:{name}"), params, **self.header)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json() if expected == 200 else response

    def test_s23_restricted_users_cannot_read_unauthorized_facts_or_current_metadata(self):
        new_ip("192.0.2.60/24", vm_iface("vm-visible"))
        new_ip("192.0.2.61/24", vm_iface("vm-hidden"))
        hidden_event = HistoricalIPEvent.objects.get(ip_address="192.0.2.61")

        # 1. Event permission constraints bound every historical read path.
        permission = self.grant("historicalipevent", ["view"], {"owner_name": "vm-visible"})
        listing = self.get_api("historicalipevent-list")
        self.assertEqual({r["ip_address"] for r in listing["results"]}, {"192.0.2.60"})
        detail = self.client.get(reverse(f"{API}:historicalipevent-detail", args=[hidden_event.pk]), **self.header)
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(self.get_api("timeline", ip="192.0.2.61"), [])
        self.assertEqual(self.get_api("ownership", ip="192.0.2.61")["periods"], [])
        self.assertEqual([p["owner_name"] for p in self.get_api("ownership", ip="192.0.2.60")["periods"]],
                         ["vm-visible"])
        self.assertEqual(self.get_api("asset-lookup", q="vm-hidden")["assets"], [])  # no asset or event access
        self.assertNotContains(self.client.get(reverse(f"{UI}:timeline"), {"ip": "192.0.2.61"}), "vm-hidden")
        self.assertNotContains(
            self.client.get(reverse(f"{UI}:timeline"), {"ip": "192.0.2.61", "export": "csv"}), "vm-hidden"
        )
        self.assertEqual(search_events("vm-hidden", user=self.user).count(), 0)
        permission.delete()

        # 2. Current inventory details (a name read from the live inventory) follow the VM permission.
        iface = vm_iface("vm-current", with_changelog=False)
        IPAddress.objects.create(address="192.0.2.62/24", assigned_object=iface)
        observe_inventory()
        self.grant("historicalipevent", ["view"])
        self.grant("historicalasset", ["view"])
        observed = self.get_api("historicalipevent-list", ip_address="192.0.2.62")["results"][0]
        self.assertEqual((observed["owner_name"], observed["identity_provenance"]), ("", "unknown"))
        self.assertNotContains(self.client.get(reverse(f"{UI}:timeline"), {"ip": "192.0.2.62"}), "vm-current")
        asset = HistoricalAsset.objects.get(object_type=VM_TYPE, object_id=iface.virtual_machine.pk)
        url = reverse(f"{API}:historicalasset-detail", args=[asset.pk])
        redacted = self.client.get(url, **self.header).json()
        self.assertEqual((redacted["name"], redacted["status"]), ("", ""))

        self.grant("virtualmachine", ["view"], app_label="virtualization")
        self.grant("vminterface", ["view"], app_label="virtualization")
        visible = self.get_api("historicalipevent-list", ip_address="192.0.2.62")["results"][0]
        self.assertEqual(visible["owner_name"], "vm-current")
        self.assertEqual(self.client.get(url, **self.header).json()["name"], "vm-current")

