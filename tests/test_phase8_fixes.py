"""Regression tests for defects found during Phase 8 integration."""

from django.test import TestCase
from django.utils import timezone
from ipam.models import IPAddress

from netbox_ip_history.services.ownership import owner_at

from .test_w2_resolver import edit, new_ip, vm_iface


class OwnerAtNameTests(TestCase):
    """Point-in-time lookup reports the owner's name as of the requested time (recovery by that name)."""

    def test_owner_name_is_the_name_at_the_requested_time(self):
        iface = vm_iface("vm-old")
        vm = iface.virtual_machine
        ip = new_ip("192.0.2.12/24", iface)
        before_rename = timezone.now()
        edit(vm, name="vm-new")
        edit(IPAddress.objects.get(pk=ip.pk), description="touched after the rename")
        after = timezone.now()

        early = owner_at("192.0.2.12", before_rename, None)
        self.assertEqual(early["status"], "owner")
        self.assertEqual(early["owner"]["object_id"], vm.pk)
        self.assertEqual(early["owner"]["name"], "vm-old")
        self.assertEqual(owner_at("192.0.2.12", after, None)["owner"]["name"], "vm-new")


class ReuseWordingTests(TestCase):
    """The card says how often the address passed to another owner (distinct owners - 1), not 'reused 2x'."""

    def test_two_owners_read_as_reused_once(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        a = vm_iface("vm-a")
        b = vm_iface("vm-b")
        ip = new_ip("192.0.2.10/24", a)
        edit(IPAddress.objects.get(pk=ip.pk), assigned_object=b)
        user = get_user_model().objects.create_user(username="reuse-admin", is_superuser=True)
        self.client.force_login(user)
        response = self.client.get(reverse("plugins:netbox_ip_history:timeline"), {"ip": "192.0.2.10"})
        self.assertContains(response, "2 historical owners")
        self.assertContains(response, "reused 1×")
        self.assertNotContains(response, "reused 2×")


class LookupNameEvidenceTests(TestCase):
    """OPS-D15: names derived from period events are labelled by how the events recorded them."""

    def test_recorded_names_are_confirmed_not_inferred(self):
        from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
        from netbox_ip_history.services.ownership import find_by_asset

        iface = vm_iface("vm-rec-old")
        ip = new_ip("192.0.2.30/24", iface)
        edit(iface.virtual_machine, name="vm-rec-new")
        edit(IPAddress.objects.get(pk=ip.pk), description="after the rename")
        self.assertTrue(HistoricalIPEvent.objects.filter(owner_name="vm-rec-old", identity_provenance="recorded")
                        .exists())
        HistoricalAsset.objects.all().delete()  # names now come from the address history only

        (found,) = find_by_asset("vm-rec-old", None)["assets"]
        self.assertEqual({n["name"]: n["evidence"] for n in found["names"]},
                         {"vm-rec-old": "change", "vm-rec-new": "change"})

    def test_names_without_evidence_stay_inferred(self):
        from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
        from netbox_ip_history.services.ownership import find_by_asset

        iface = vm_iface("vm-legacy")
        new_ip("192.0.2.31/24", iface)
        HistoricalIPEvent.objects.update(identity_provenance="")  # a legacy row: no identity evidence
        HistoricalAsset.objects.all().delete()

        (found,) = find_by_asset("vm-legacy", None)["assets"]
        self.assertEqual([n["evidence"] for n in found["names"]], ["event"])

    def test_names_from_an_import_source_are_imported(self):
        from datetime import UTC, datetime

        from netbox_ip_history.models import HistoricalIPEvent
        from netbox_ip_history.services.ownership import find_by_asset

        from .helpers import make_source

        HistoricalIPEvent.objects.create(
            source=make_source("evidence-csv", source_timezone="UTC"), ip_address="192.0.2.32", event_type="created",
            timestamp=datetime(2026, 2, 1, tzinfo=UTC), fingerprint="evidence-1", owner_name="vm-imported",
            hostname="vm-imported",
        )
        (found,) = find_by_asset("vm-imported", None)["assets"]
        self.assertEqual([n["evidence"] for n in found["names"]], ["imported"])
