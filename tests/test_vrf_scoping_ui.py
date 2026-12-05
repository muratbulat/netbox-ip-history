"""VRF identity (vrf_id), ambiguous/undated badges and Compare enrichment in the UI and API."""

import uuid
from datetime import UTC, datetime

from django.test import RequestFactory, override_settings
from django.urls import reverse
from ipam.models import VRF, IPAddress
from netbox.context_managers import event_tracking
from utilities.testing import TestCase

from netbox_ip_history.models import HistoricalIPEvent

from .helpers import make_source

AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
IP = "198.51.100.77"
VIEW = "netbox_ip_history.view_historicalipevent"


def ui(name):
    return reverse(f"plugins:netbox_ip_history:{name}")


def api(name):
    return reverse(f"plugins-api:netbox_ip_history-api:{name}")


class Fixture:
    """Two VRFs sharing a name, an address in each, plus imported events."""

    def build(self, user):
        request = RequestFactory().get("/")
        request.id, request.user = uuid.uuid4(), user
        self.vrf_a = VRF.objects.create(name="SHARED")
        self.vrf_b = VRF.objects.create(name="SHARED")
        self.vrf_c = VRF.objects.create(name="OTHER")
        with event_tracking(request):
            self.ip_a = IPAddress.objects.create(address=f"{IP}/24", vrf=self.vrf_a, dns_name="a.example.com")
            self.ip_b = IPAddress.objects.create(address=f"{IP}/24", vrf=self.vrf_b, dns_name="b.example.com")
        self.source = make_source("scope-csv", source_timezone="UTC")

    def imported(self, key, **fields):
        fields.setdefault("timestamp", AT)
        return HistoricalIPEvent.objects.create(
            source=self.source, ip_address=IP, event_type="updated",
            fingerprint=f"scope-{key}", source_record_id=key, **fields,
        )


class ScopedPagesTests(Fixture, TestCase):
    user_permissions = ["ipam.view_vrf", "ipam.view_ipaddress", VIEW, "core.view_objectchange"]

    def setUp(self):
        super().setUp()
        self.build(self.user)

    def test_timeline_scopes_by_vrf_id(self):
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertEqual({e["dns_name"] for e in response.context["events"]}, {"a.example.com"})
        self.assertEqual(response.context["total"], 1)

    def test_timeline_without_vrf_id_is_unscoped(self):
        self.assertEqual(self.client.get(ui("timeline"), {"ip": IP}).context["total"], 2)

    def test_name_parameter_still_works(self):
        self.assertEqual(self.client.get(ui("timeline"), {"ip": IP, "vrf": "OTHER"}).context["total"], 0)
        self.assertEqual(self.client.get(ui("timeline"), {"ip": IP, "vrf": "SHARED"}).context["total"], 2)

    def test_unknown_and_malformed_vrf_id_give_no_results(self):
        for value in ("999999", "abc", "-1", "99999999999999999999", "1.5"):
            with self.subTest(vrf_id=value):
                response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["events"], [])
                self.assertEqual(response.context["total"], 0)

    def test_search_mode_filters_by_vrf_id(self):
        self.imported("1", vrf=self.vrf_a)
        self.imported("2", vrf=self.vrf_b)
        response = self.client.get(ui("timeline"), {"q": "updated", "vrf_id": self.vrf_a.pk})
        self.assertTrue(response.context["searching"])
        self.assertEqual([e["vrf_id"] for e in response.context["events"]], [self.vrf_a.pk])

    def test_vrf_id_alone_triggers_search_mode(self):
        self.imported("1", vrf=self.vrf_b)
        response = self.client.get(ui("timeline"), {"vrf_id": self.vrf_b.pk})
        self.assertTrue(response.context["searching"])
        # The imported event plus the stored native event of the address in this VRF.
        self.assertEqual(response.context["total"], 2)

    def test_timeline_links_compare_with_vrf_id(self):
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertContains(response, f"compare/?ip={IP}&amp;vrf_id={self.vrf_a.pk}")

    def test_compare_scopes_by_vrf_id(self):
        response = self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertEqual([r["vrf"] for r in response.context["rows"]], ["SHARED"])
        self.assertEqual(response.context["rows"][0]["dns_name"], "a.example.com")
        self.assertContains(response, f"timeline/?ip={IP}&amp;vrf_id={self.vrf_a.pk}")

    def test_compare_unknown_vrf_id_is_empty(self):
        response = self.client.get(ui("compare"), {"ip": IP, "vrf_id": "999999"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["rows"], [])
        self.assertFalse(response.context["in_netbox"])

    def test_button_and_tab_pass_vrf_id(self):
        detail = self.client.get(self.ip_a.get_absolute_url())
        self.assertContains(detail, f"?ip={IP}&amp;vrf=SHARED&amp;vrf_id={self.vrf_a.pk}")
        tab = self.client.get(reverse("ipam:ipaddress_ip_history", args=[self.ip_a.pk]))
        self.assertContains(tab, f"&amp;vrf_id={self.vrf_a.pk}")

    def test_global_address_button_has_no_vrf_id(self):
        ip = IPAddress.objects.create(address="203.0.113.5/24")
        detail = self.client.get(ip.get_absolute_url())
        self.assertContains(detail, "vrf=Global")
        self.assertNotContains(detail, "vrf_id=")


class AmbiguousAndUndatedBadgeTests(Fixture, TestCase):
    user_permissions = ["ipam.view_vrf", VIEW]

    def setUp(self):
        super().setUp()
        self.build(self.user)
        self.imported("name-only", vrf_name="SHARED")
        self.imported("unique", vrf_name="OTHER")

    def test_ambiguous_vrf_badge_rendered_once_for_shared_name(self):
        response = self.client.get(ui("timeline"), {"ip": IP})
        self.assertContains(response, "Several VRFs share this name", count=1)

    def test_no_ambiguity_badge_in_unique_scope(self):
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf": "OTHER"})
        self.assertNotContains(response, "Several VRFs share this name")

    def test_undated_badge_and_period_boundaries(self):
        self.imported("undated", vrf_name="OTHER", undated=True, timestamp=datetime(2026, 6, 1, tzinfo=UTC))
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf": "OTHER"})
        self.assertContains(response, "Undated")
        self.assertEqual(response.context["first_seen"], AT)
        self.assertEqual(response.context["last_seen"], AT)

    def test_undated_excluded_from_search_aggregate(self):
        self.imported("undated", vrf_name="OTHER", undated=True, timestamp=datetime(2026, 6, 1, tzinfo=UTC))
        response = self.client.get(ui("timeline"), {"q": "updated"})
        self.assertTrue(response.context["searching"])
        self.assertEqual(response.context["last_seen"], AT)
        self.assertContains(response, "Undated")

    def test_all_undated_gives_no_boundaries(self):
        HistoricalIPEvent.objects.all().update(undated=True)
        response = self.client.get(ui("timeline"), {"ip": IP, "vrf": "OTHER"})
        self.assertIsNone(response.context["first_seen"])


class CompareEnrichmentTests(Fixture, TestCase):
    user_permissions = ["ipam.view_vrf", "ipam.view_ipaddress", VIEW, "core.view_objectchange"]

    def setUp(self):
        super().setUp()
        self.build(self.user)

    def test_event_type_badge_and_in_netbox(self):
        response = self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertContains(response, "In NetBox")
        self.assertContains(response, "Created")
        self.assertTrue(response.context["in_netbox"])

    def test_deleted_address_is_not_in_netbox(self):
        self.ip_a.delete()
        response = self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertFalse(response.context["in_netbox"])

    def test_in_netbox_is_scoped_to_the_vrf(self):
        self.ip_b.delete()
        self.assertTrue(self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk}).context["in_netbox"])
        self.assertFalse(self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_b.pk}).context["in_netbox"])
        self.assertTrue(self.client.get(ui("compare"), {"ip": IP}).context["in_netbox"])


class CompareRestrictedUserTests(Fixture, TestCase):
    """A user who may view history but not IP address objects must not learn that one exists."""

    user_permissions = ["ipam.view_vrf", VIEW, "core.view_objectchange"]

    def test_in_netbox_uses_restricted_queryset(self):
        self.build(self.user)
        response = self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertFalse(response.context["in_netbox"])


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class VrfIdPermissionTests(Fixture, TestCase):
    """Without ipam.view_vrf, vrf_id resolves to nothing: no results and no error that leaks the VRF."""

    user_permissions = [VIEW, "core.view_objectchange"]

    def setUp(self):
        super().setUp()
        self.build(self.user)

    def test_forbidden_vrf_id_looks_like_unknown(self):
        forbidden = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        unknown = self.client.get(ui("timeline"), {"ip": IP, "vrf_id": "999999"})
        self.assertEqual(forbidden.status_code, unknown.status_code)
        self.assertEqual(forbidden.context["total"], 0)
        self.assertEqual(unknown.context["total"], 0)
        compare = self.client.get(ui("compare"), {"ip": IP, "vrf_id": self.vrf_a.pk})
        self.assertEqual(compare.context["rows"], [])

    def test_api_forbidden_vrf_id_returns_empty_list(self):
        for name in ("timeline", "compare"):
            with self.subTest(endpoint=name):
                response = self.client.get(api(name), {"ip": IP, "vrf_id": self.vrf_a.pk})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class APIVrfIdTests(Fixture, TestCase):
    user_permissions = ["ipam.view_vrf", VIEW, "core.view_objectchange"]

    def setUp(self):
        super().setUp()
        self.build(self.user)

    def test_timeline_scoped_by_vrf_id(self):
        response = self.client.get(api("timeline"), {"ip": IP, "vrf_id": self.vrf_b.pk})
        self.assertEqual([e["vrf_id"] for e in response.json()], [self.vrf_b.pk])

    def test_compare_scoped_by_vrf_id(self):
        response = self.client.get(api("compare"), {"ip": IP, "vrf_id": self.vrf_b.pk})
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]["vrf"], "SHARED")

    def test_unscoped_and_name_still_work(self):
        self.assertEqual(len(self.client.get(api("timeline"), {"ip": IP}).json()), 2)
        self.assertEqual(len(self.client.get(api("timeline"), {"ip": IP, "vrf": "OTHER"}).json()), 0)

    def test_malformed_and_unknown_vrf_id_are_empty(self):
        for value in ("abc", "999999", "-3"):
            for name in ("timeline", "compare"):
                with self.subTest(vrf_id=value, endpoint=name):
                    response = self.client.get(api(name), {"ip": IP, "vrf_id": value})
                    self.assertEqual((response.status_code, response.json()), (200, []))
