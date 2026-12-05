"""Wave 3 integration decisions (lead): departure rows never carry current-inventory names."""

import tempfile
from pathlib import Path

from django.test import TestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.choices import ProvenanceChoices as P
from netbox_ip_history.services import repair

from . import test_w3_repair as base
from .test_w2_resolver import TRACKING_OFF, edit, new_ip, vm_iface


class DepartureProvenanceTests(TestCase):
    def test_departure_from_current_inventory_only_keeps_names_blank(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-live-only", with_changelog=False)  # name known only from the live row
            ip = new_ip("192.0.2.150/24", iface)
            edit(ip, address="192.0.2.151/24")
        create, move = base.ip_change(ip)
        base.legacy_row(create, event_type=E.CREATED, owner_name="vm-live-only", owner_type="virtualmachine",
                        interface_name="eth0")
        base.legacy_row(move, event_type=E.UPDATED, owner_name="vm-live-only", owner_type="virtualmachine",
                        interface_name="eth0")
        (departure,) = [c for c in repair.plan().changes if c["action"] == "create"]
        after = departure["after"]
        self.assertEqual(after["event_type"], E.MOVED_AWAY)
        self.assertEqual(after["ip_address"], "192.0.2.150")
        for name in ("owner_name", "device_name", "virtual_machine_name", "interface_name", "cluster_name"):
            self.assertIn(after.get(name) or "", ("",), name)
        self.assertEqual(after["identity_provenance"], P.UNKNOWN)


class LegacyObservationTests(TestCase):
    """The first observation after upgrading does not flag addresses whose legacy event still matches."""

    def test_legacy_event_matching_current_state_is_unchanged(self):
        from ipam.models import IPAddress

        from netbox_ip_history.models import HistoricalIPEvent
        from netbox_ip_history.services.observe import observe_inventory

        from .qa_helpers import tracked

        iface = vm_iface("vm-legacy")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.160/24", assigned_object=iface,
                                                 dns_name="legacy.example.net"))
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.160")
        # What a 1.1.1 row looks like: no evidence and no identity columns.
        HistoricalIPEvent.objects.filter(pk=event.pk).update(
            evidence="", identity_provenance="", assigned_object_type="", assigned_object_id=None,
            owner_object_type="", owner_object_id=None, cluster_name="", cluster_id=None, mac_address="",
            owner_identifiers={}, device_name="", virtual_machine_name="",
        )
        counts = observe_inventory()
        self.assertEqual((counts["created"], counts["unchanged"]), (0, 1))

    def test_legacy_event_with_a_different_owner_is_observed(self):
        from ipam.models import IPAddress

        from netbox_ip_history.models import HistoricalIPEvent
        from netbox_ip_history.services.observe import observe_inventory

        from .qa_helpers import tracked

        iface = vm_iface("vm-now")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.161/24", assigned_object=iface))
        HistoricalIPEvent.objects.filter(ip_address="192.0.2.161").update(
            evidence="", owner_name="vm-then", owner_object_id=None, assigned_object_id=None,
        )
        self.assertEqual(observe_inventory()["created"], 1)


class DepartureReplanTests(TestCase):
    """A second plan after apply leaves a departure row with blank (unevidenced) owner details alone."""

    def test_replan_does_not_fill_departure_owner_from_current_inventory(self):
        import io
        import json
        import tempfile
        from pathlib import Path

        from django.core.management import call_command

        with TRACKING_OFF:
            iface = vm_iface("vm-live-only2", with_changelog=False)
            ip = new_ip("192.0.2.170/24", iface)
            edit(ip, address="192.0.2.171/24")
        create, move = base.ip_change(ip)
        base.legacy_row(create, event_type=E.CREATED, owner_name="vm-live-only2", owner_type="virtualmachine",
                        interface_name="eth0")
        base.legacy_row(move, event_type=E.UPDATED, owner_name="vm-live-only2", owner_type="virtualmachine",
                        interface_name="eth0")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "m.json"
            call_command("repair_ip_history", "--manifest", str(path), stdout=io.StringIO())
            sha = json.loads(path.read_text())["content_sha256"]
            call_command("repair_ip_history", "--apply", "--manifest", str(path), "--sha256", sha,
                         stdout=io.StringIO())
        departure_fingerprint = f"netbox-oc-{move.pk}-from"
        replanned = [c for c in repair.plan().changes if c["fingerprint"] == departure_fingerprint]
        self.assertEqual([c["classification"] for c in replanned if c["classification"] != "ambiguous"], [])


class DeletedDepartureTests(TestCase):
    """OPS-D1: a departure row a repair created and a user later deleted is not offered again."""

    def test_deleted_departure_is_not_offered_again_until_rolled_back(self):
        from netbox_ip_history.models import HistoricalIPEvent

        with TRACKING_OFF:
            iface = vm_iface("vm-live-only3", with_changelog=False)
            ip = new_ip("192.0.2.180/24", iface)
            edit(ip, address="192.0.2.181/24")
        create, move = base.ip_change(ip)
        base.legacy_row(create, event_type=E.CREATED, owner_name="vm-live-only3", owner_type="virtualmachine",
                        interface_name="eth0")
        arrival = base.legacy_row(move, event_type=E.UPDATED, owner_name="vm-live-only3",
                                  owner_type="virtualmachine", interface_name="eth0")
        departure = f"netbox-oc-{move.pk}-from"
        result, content, sha = repair.dry_run()
        self.assertIn(departure, [c["fingerprint"] for c in result.changes])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "m.json"
            repair.dry_run(manifest_path=path)
            run = repair.apply_manifest(path, sha)
        arrival.refresh_from_db()
        self.assertEqual(arrival.identity_provenance, "")  # the arrival itself was not applied
        HistoricalIPEvent.objects.filter(fingerprint=departure).delete()  # a user deletes the row

        self.assertNotIn(departure, [c["fingerprint"] for c in repair.plan().changes])

        repair.rollback(run.pk)  # the run no longer stands: the departure is evidence-backed again
        self.assertIn(departure, [c["fingerprint"] for c in repair.plan().changes])
