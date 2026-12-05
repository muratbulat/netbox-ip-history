"""Wave 3 read-only API: ownership, asset lookup, historical assets and the identity columns of events."""

from django.urls import reverse
from django.utils import timezone
from ipam.models import VRF, IPAddress
from utilities.testing import APITestCase
from virtualization.models import VirtualMachine, VMInterface

from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent

from .qa_helpers import GrantMixin, tracked

NS = "plugins-api:netbox_ip_history-api"


def vm_iface(name):
    def run():
        vm = VirtualMachine.objects.create(name=name)
        return VMInterface.objects.create(virtual_machine=vm, name="eth0")

    return tracked(run)


def edit(obj, **changes):
    def run():
        obj.snapshot()
        for key, value in changes.items():
            setattr(obj, key, value)
        obj.save()

    tracked(run)


class W3ApiBase(GrantMixin, APITestCase):
    user_permissions = ()

    def setUp(self):
        super().setUp()
        self.a_iface = vm_iface("vm-a")
        self.b_iface = vm_iface("vm-b")
        self.ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.80/24", assigned_object=self.a_iface))
        self.during_a = timezone.now()
        edit(self.ip, assigned_object=None)
        edit(IPAddress.objects.get(pk=self.ip.pk), assigned_object=self.b_iface)

    def get(self, name, **params):
        return self.client.get(reverse(f"{NS}:{name}"), params, **self.header)


class OwnershipApiTests(W3ApiBase):
    def test_requires_event_view_permission(self):
        self.assertEqual(self.get("ownership", ip="192.0.2.80").status_code, 403)

    def test_ownership_and_owner_at(self):
        self.grant("historicalipevent", ["view"])
        response = self.get("ownership", ip="192.0.2.80")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual([p["owner_name"] for p in data["periods"]], ["vm-a", "vm-b"])
        self.assertEqual(data["reuse_count"], 2)
        self.assertNotIn("owner_at", data)
        self.assertEqual(data["current"], [])  # no ipam.view_ipaddress
        # Live-inventory warnings need the model view permission; otherwise every object would look gone.
        self.assertEqual([c["code"] for c in data["conflicts"]], [])
        data = self.get("ownership", ip="192.0.2.80", at=self.during_a.isoformat()).json()
        self.assertEqual((data["owner_at"]["status"], data["owner_at"]["owner"]["name"]), ("owner", "vm-a"))

    def test_bad_input_is_400(self):
        self.grant("historicalipevent", ["view"])
        self.assertEqual(self.get("ownership", ip="not-an-ip").status_code, 400)
        for bad in ("yesterday", "2026-13-01", "2026-02-30T10:00"):
            with self.subTest(bad):
                response = self.get("ownership", ip="192.0.2.80", at=bad)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("at", response.json())
        self.assertEqual(self.get("ownership", ip="192.0.2.80", at="2026-02-01").status_code, 200)

    def test_hidden_or_unknown_vrf_gives_no_periods(self):
        self.grant("historicalipevent", ["view"])
        vrf = VRF.objects.create(name="HIDDEN")
        data = self.get("ownership", ip="192.0.2.80", vrf_id=vrf.pk).json()
        self.assertEqual((data["periods"], data["reuse_count"]), ([], 0))

    def test_ownership_is_read_only(self):
        self.grant("historicalipevent", ["view", "add", "change", "delete"])
        url = reverse(f"{NS}:ownership")
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method):
                response = getattr(self.client, method)(url, {}, format="json", **self.header)
                self.assertEqual(response.status_code, 405)


class AssetLookupApiTests(W3ApiBase):
    def test_lookup_returns_addresses(self):
        self.grant("historicalipevent", ["view"])
        self.grant("historicalasset", ["view"])
        response = self.get("asset-lookup", q="vm-a")
        self.assertEqual(response.status_code, 200, response.content)
        (asset,) = response.json()["assets"]
        self.assertEqual(asset["name"], "vm-a")
        self.assertEqual([a["ip_address"] for a in asset["addresses"]], ["192.0.2.80"])
        at = self.get("asset-lookup", q="vm-a", at=self.during_a.isoformat()).json()["assets"][0]["at"]
        self.assertEqual([a["ip_address"] for a in at], ["192.0.2.80"])

    def test_permissions_and_validation(self):
        self.assertEqual(self.get("asset-lookup", q="vm-a").status_code, 403)
        self.grant("historicalasset", ["view"])
        self.assertEqual(self.get("asset-lookup", q="").status_code, 400)
        self.assertEqual(self.get("asset-lookup", q="vm-a", at="garbage").status_code, 400)
        (asset,) = self.get("asset-lookup", q="vm-a").json()["assets"]
        self.assertEqual(asset["addresses"], [])  # events are not viewable

    def test_lookup_is_read_only(self):
        self.grant("historicalipevent", ["view", "add", "change"])
        url = reverse(f"{NS}:asset-lookup")
        for method in ("post", "put", "patch"):
            with self.subTest(method):
                self.assertEqual(getattr(self.client, method)(url, {}, format="json", **self.header).status_code, 405)


class AssetViewSetTests(W3ApiBase):
    def test_list_retrieve_filters_and_restriction(self):
        self.grant("historicalasset", ["view"], {"name": "vm-a"})
        # vm-a still exists: its current name follows the VM permission (security review M1).
        self.grant("virtualmachine", ["view"], app_label="virtualization")
        response = self.get("historicalasset-list")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([r["name"] for r in response.json()["results"]], ["vm-a"])
        hidden = HistoricalAsset.objects.get(name="vm-b")
        self.assertEqual(
            self.client.get(reverse(f"{NS}:historicalasset-detail", args=[hidden.pk]), **self.header).status_code,
            404,
        )
        self.assertEqual(self.get("historicalasset-list", q="vm-b").json()["count"], 0)
        self.assertEqual(self.get("historicalasset-list", deleted="false").json()["count"], 1)
        detail = self.client.get(
            reverse(f"{NS}:historicalasset-detail", args=[HistoricalAsset.objects.get(name="vm-a").pk]), **self.header
        ).json()
        self.assertEqual(detail["object_type"], "virtualization.virtualmachine")
        self.assertIn("names", detail)

    def test_no_permission_is_forbidden(self):
        self.assertEqual(self.get("historicalasset-list").status_code, 403)

    def test_assets_are_read_only(self):
        self.grant("historicalasset", ["view", "add", "change", "delete"])
        asset = HistoricalAsset.objects.get(name="vm-a")
        list_url = reverse(f"{NS}:historicalasset-list")
        detail_url = reverse(f"{NS}:historicalasset-detail", args=[asset.pk])
        self.assertEqual(self.client.post(list_url, {"name": "x"}, format="json", **self.header).status_code, 405)
        for method in ("put", "patch", "delete"):
            with self.subTest(method):
                response = getattr(self.client, method)(detail_url, {"name": "x"}, format="json", **self.header)
                self.assertEqual(response.status_code, 405)
        asset.refresh_from_db()
        self.assertEqual(asset.name, "vm-a")


class EventSerializerIdentityTests(W3ApiBase):
    def test_identity_columns_are_exposed_read_only(self):
        self.grant("historicalipevent", ["view", "change"])
        event = HistoricalIPEvent.objects.filter(ip_address="192.0.2.80").order_by("timestamp").first()
        url = reverse(f"{NS}:historicalipevent-detail", args=[event.pk])
        data = self.client.get(url, **self.header).json()
        for key in ("undated", "evidence", "identity_provenance", "owner_object_type", "owner_object_id",
                    "assigned_object_type", "assigned_object_id", "cluster_name", "cluster_id",
                    "owner_identifiers", "counterpart_ip_address"):
            self.assertIn(key, data)
        self.assertEqual((data["owner_object_id"], data["evidence"]), (self.a_iface.virtual_machine.pk, "change"))
        self.assertNotIn("custom_fields_snapshot", data)
        self.assertIsNone(data["raw_data"])  # native raw data needs core.view_objectchange
        response = self.client.patch(url, {"owner_object_id": 1, "evidence": "observed",
                                           "counterpart_ip_address": "192.0.2.99"}, format="json", **self.header)
        self.assertEqual(response.status_code, 200, response.content)
        event.refresh_from_db()
        self.assertEqual((event.owner_object_id, event.evidence, event.counterpart_ip_address),
                         (self.a_iface.virtual_machine.pk, "change", None))

    def test_timeline_entries_carry_identity_keys(self):
        self.grant("historicalipevent", ["view"])
        response = self.get("timeline", ip="192.0.2.80")
        self.assertEqual(response.status_code, 200, response.content)
        entry = response.json()[0]
        for key in ("undated", "evidence", "provenance", "owner_object_type", "owner_object_id", "cluster",
                    "counterpart_ip"):
            self.assertIn(key, entry)


class W3SchemaTests(APITestCase):
    def test_openapi_schema_documents_the_new_endpoints(self):
        from django.urls import include, path
        from drf_spectacular.generators import SchemaGenerator

        patterns = [path("api/plugins/ip-history/", include("netbox_ip_history.api.urls"))]
        schema = SchemaGenerator(patterns=patterns).get_schema(request=None, public=True)
        ownership = schema["paths"]["/api/plugins/ip-history/ownership/"]
        self.assertEqual(set(ownership), {"get"})
        self.assertTrue({"ip", "vrf_id", "at"} <= {p["name"] for p in ownership["get"]["parameters"]})
        self.assertEqual(set(schema["paths"]["/api/plugins/ip-history/asset-lookup/"]), {"get"})
        self.assertEqual(set(schema["paths"]["/api/plugins/ip-history/assets/"]), {"get"})
        self.assertEqual(set(schema["paths"]["/api/plugins/ip-history/assets/{id}/"]), {"get"})
