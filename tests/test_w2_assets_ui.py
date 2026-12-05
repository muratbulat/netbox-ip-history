"""W2-assets (review S4): read-only UI for HistoricalAsset. Synthetic data only."""

from django.test import override_settings
from django.urls import NoReverseMatch, reverse
from utilities.testing import TestCase

from netbox_ip_history.models import HistoricalAsset
from netbox_ip_history.navigation import menu
from netbox_ip_history.signals import get_native_source

from .qa_helpers import GrantMixin


def url(name, *args):
    return reverse(f"plugins:netbox_ip_history:{name}", args=args)


def make_asset(name, object_id, **fields):
    defaults = {
        "names": [{"name": name, "first_seen": "2026-01-01T00:00:00+00:00", "last_seen": "2026-01-02T00:00:00+00:00",
                   "evidence": "change"}],
        "statuses": [{"status": "active", "since": "2026-01-01T00:00:00+00:00", "change_id": 7}],
        "status": "active",
    }
    return HistoricalAsset.objects.bulk_create([
        HistoricalAsset(
            source=get_native_source(), object_type="virtualization.virtualmachine", object_id=object_id, name=name,
            **{**defaults, **fields},
        )
    ])[0]


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class AssetViewTests(GrantMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.asset = make_asset(
            "vm-visible", 10, cluster_name="cluster-1",
            identifiers={"vcenter_uuid": {"value": "4211", "provider": "vCenter"}},
        )
        self.hidden = make_asset("vm-hidden", 11, deleted_time="2026-02-01T00:00:00+00:00", deleted_by="remover")

    def test_absolute_url_reverses_to_the_detail_view(self):
        self.assertEqual(self.asset.get_absolute_url(), url("historicalasset", self.asset.pk))
        self.assertEqual(url("historicalasset_list"), "/plugins/ip-history/assets/")

    def test_views_require_view_permission(self):
        self.assertEqual(self.client.get(url("historicalasset_list")).status_code, 403)
        self.assertEqual(self.client.get(self.asset.get_absolute_url()).status_code, 403)

    def test_list_and_detail_render(self):
        self.grant("historicalasset", ["view"])
        response = self.client.get(url("historicalasset_list"))
        self.assertContains(response, "vm-visible")
        self.assertContains(response, "cluster-1")
        response = self.client.get(self.asset.get_absolute_url())
        self.assertContains(response, "vm-visible")
        self.assertContains(response, "4211")
        self.assertContains(response, "vCenter")
        # deleted_by is a change log user name: shown only with core.view_objectchange (security review M1).
        self.assertNotContains(self.client.get(self.hidden.get_absolute_url()), "remover")
        self.grant("objectchange", ["view"], app_label="core")
        self.assertContains(self.client.get(self.hidden.get_absolute_url()), "remover")

    def test_constrained_user_sees_only_permitted_assets(self):
        self.grant("historicalasset", ["view"], constraints={"name": "vm-visible"})
        response = self.client.get(url("historicalasset_list"))
        self.assertContains(response, "vm-visible")
        self.assertNotContains(response, "vm-hidden")
        self.assertEqual(self.client.get(self.hidden.get_absolute_url()).status_code, 404)

    def test_filters(self):
        self.grant("historicalasset", ["view"])
        response = self.client.get(url("historicalasset_list"), {"deleted": "true"})
        self.assertContains(response, "vm-hidden")
        self.assertNotContains(response, "vm-visible")
        response = self.client.get(url("historicalasset_list"), {"name": "vm-visible"})
        self.assertNotContains(response, "vm-hidden")
        response = self.client.get(url("historicalasset_list"), {"object_type": "dcim.device"})
        self.assertNotContains(response, "vm-visible")
        response = self.client.get(url("historicalasset_list"), {"q": "hidden"})
        self.assertContains(response, "vm-hidden")
        self.assertNotContains(response, "vm-visible")

    def test_history_is_not_editable_through_the_ui(self):
        for name, args in (
            ("historicalasset_add", ()),
            ("historicalasset_edit", (self.asset.pk,)),
            ("historicalasset_delete", (self.asset.pk,)),
            ("historicalasset_bulk_edit", ()),
            ("historicalasset_bulk_delete", ()),
            ("historicalasset_bulk_import", ()),
        ):
            with self.subTest(view=name), self.assertRaises(NoReverseMatch):
                url(name, *args)
        self.grant("historicalasset", ["view", "add", "change", "delete"])
        self.assertEqual(self.client.post(url("historicalasset_list"), {"pk": [self.asset.pk]}).status_code, 405)
        self.assertTrue(HistoricalAsset.objects.filter(pk=self.asset.pk).exists())

    def test_menu_item_requires_asset_view_permission(self):
        items = {item.link: item for group in menu.groups for item in group.items}
        item = items["plugins:netbox_ip_history:historicalasset_list"]
        self.assertEqual(list(item.permissions), ["netbox_ip_history.view_historicalasset"])
