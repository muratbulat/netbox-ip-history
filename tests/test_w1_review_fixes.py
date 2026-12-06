"""Regression tests for the Wave 1 review findings (S1, S2, S3, N2)."""

from dcim.models import Device, Site
from django.test import TestCase
from ipam.models import IPAddress
from utilities.testing import TestCase as NetBoxTestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.models import HistoricalIPEvent

from .helpers import make_device, make_interface, make_vm_interface
from .qa_helpers import tracked
from .test_vrf_scoping_ui import IP, VIEW, Fixture, ui


def latest(address):
    return HistoricalIPEvent.objects.filter(ip_address=address).latest("timestamp", "pk")


class ReleaseWithStatusChangeTests(TestCase):
    """S1: clearing the assignment in the same save as a status change is a release with the previous owner."""

    def test_unassign_with_status_change_keeps_previous_owner(self):
        iface = make_vm_interface("vm-decom", "eth0")
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.60/24", assigned_object=iface))

        def decommission():
            ip.snapshot()
            ip.assigned_object = None
            ip.status = "deprecated"
            ip.save()

        tracked(decommission)
        event = latest("192.0.2.60")
        self.assertEqual(event.event_type, E.UNASSIGNED)
        self.assertEqual((event.owner_name, event.owner_type), ("vm-decom", "virtualmachine"))
        self.assertEqual(event.status, "deprecated")


class SameNamedDevicesTests(TestCase):
    """S2: same-named devices in two sites, eth0 -> eth1, is a reassignment between assets."""

    def test_move_between_same_named_devices_is_reassigned(self):
        first = make_device("dup")
        other_site = Site.objects.create(name="Site 2", slug="site-2")
        second = Device.objects.create(
            name="dup", site=other_site, device_type=first.device_type, role=first.role
        )
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.61/24",
                                                      assigned_object=make_interface(first, "eth0")))
        target = make_interface(second, "eth1")

        def move():
            ip.snapshot()
            ip.assigned_object = target
            ip.save()

        tracked(move)
        self.assertEqual(latest("192.0.2.61").event_type, E.REASSIGNED)


class VrfScopeIndicatorTests(Fixture, NetBoxTestCase):
    """S3 and N2: an active vrf_id scope is visible and removable; exports honour an empty scope."""

    user_permissions = ["ipam.view_vrf", "ipam.view_ipaddress", VIEW, "core.view_objectchange"]

    def setUp(self):
        super().setUp()
        self.build(self.user)

    def test_active_scope_is_shown_with_a_remove_link(self):
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        # A NetBox applied-filter badge whose link drops only the scope.
        self.assertContains(response, f"VRF scope: {self.vrf_a.name}")
        self.assertContains(response, f'href="{ui("timeline")}?ip={IP}"')

    def test_no_scope_indicator_without_vrf_id(self):
        response = self.client.get(ui("timeline"), {"ip": IP})
        self.assertNotContains(response, "VRF scope")

    def test_unknown_vrf_id_export_is_an_empty_export(self):
        csv_response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": "999999", "export": "csv"})
        self.assertTrue(csv_response["Content-Type"].startswith("text/csv"))
        json_response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": "999999", "export": "json"})
        self.assertEqual(json_response.json(), [])
