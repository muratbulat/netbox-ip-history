"""
Ordering side channel (security review round 2 R2-L1, BACKLOG OPS-D13).

Sorting by a column whose value is hidden from the user must not order rows by the hidden value: the order
against visible comparison rows would bound (or binary-search) it. A hidden value sorts as the blank value
the user sees. Users who may view the device keep the full ordering. Synthetic data only (RFC 5737).
"""

from django.urls import reverse

from netbox_ip_history.choices import ProvenanceChoices as P
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
from netbox_ip_history.signals import get_native_source

from .test_security_w3 import UI, CurrentDetailsBase


class OrderingBase(CurrentDetailsBase):
    def setUp(self):
        super().setUp()
        self.grant("historicalasset", ["view"])
        # Visible comparison rows around the hidden values ("secret-dev", "SN-SECRET").
        self.low_event, self.high_event = (self.history_copy(name) for name in ("aaa-host", "zzz-host"))
        self.low_asset, self.high_asset = (self.deleted_copy(serial) for serial in ("SN-A", "SN-Z"))
        self.deleted_asset.delete()

    def history_copy(self, name):
        event = HistoricalIPEvent.objects.get(pk=self.observed.pk)
        event.pk = None
        event.fingerprint = f"{event.fingerprint}-{name}"
        event.identity_provenance = P.RECORDED
        event.owner_name = event.device_name = name
        event.owner_object_id = None
        event.owner_identifiers = {}
        event.save()
        return event

    def deleted_copy(self, serial):
        return HistoricalAsset.objects.create(
            source=get_native_source(), object_type="dcim.device", object_id=self.device.pk + 2000 + ord(serial[-1]),
            name=f"gone-{serial}", serial=serial, deleted_time="2026-02-01T00:00:00+00:00",
        )

    def api_order(self, view, ordering):
        response = self.api(view, ordering=ordering, limit=100)
        self.assertEqual(response.status_code, 200, response.content)
        return [row["id"] for row in response.json()["results"]]

    def ui_order(self, view, detail, sort, pks):
        content = self.ui(view, sort=sort, per_page=100).content.decode()
        positions = {pk: content.find(reverse(f"{UI}:{detail}", args=[pk]) + '"') for pk in pks}
        self.assertTrue(all(position >= 0 for position in positions.values()), positions)
        return sorted(pks, key=positions.get)


class EventOrderingTests(OrderingBase):
    def hidden(self):
        return [self.observed.pk, self.backfilled.pk]

    def test_api_ordering_does_not_reveal_hidden_owner_names(self):
        for field in ("owner_name", "device_name"):
            with self.subTest(field=field):
                ids = [pk for pk in self.api_order("historicalipevent-list", field)
                       if pk in {*self.hidden(), self.low_event.pk, self.high_event.pk}]
                # Hidden rows sort as blank: before both comparison rows, not between them.
                self.assertEqual(set(ids[:2]), set(self.hidden()))
                self.assertEqual(ids[2:], [self.low_event.pk, self.high_event.pk])
                ids = [pk for pk in self.api_order("historicalipevent-list", f"-{field}")
                       if pk in {*self.hidden(), self.low_event.pk, self.high_event.pk}]
                self.assertEqual(ids[:2], [self.high_event.pk, self.low_event.pk])

    def test_ui_sort_does_not_reveal_hidden_owner_names(self):
        pks = [*self.hidden(), self.low_event.pk, self.high_event.pk]
        ids = self.ui_order("historicalipevent_list", "historicalipevent", "owner_name", pks)
        self.assertEqual(set(ids[:2]), set(self.hidden()))
        self.assertEqual(ids[2:], [self.low_event.pk, self.high_event.pk])

    def test_device_viewer_keeps_full_ordering(self):
        self.grant_device_view()
        ids = [pk for pk in self.api_order("historicalipevent-list", "owner_name")
               if pk in {*self.hidden(), self.low_event.pk, self.high_event.pk}]
        self.assertEqual(ids[0], self.low_event.pk)
        self.assertEqual(ids[-1], self.high_event.pk)
        self.assertEqual(set(ids[1:3]), set(self.hidden()))


class AssetOrderingTests(OrderingBase):
    def test_api_ordering_does_not_reveal_hidden_serials(self):
        for field in ("serial", "name"):
            with self.subTest(field=field):
                ids = self.api_order("historicalasset-list", field)
                self.assertEqual(ids, [self.asset.pk, self.low_asset.pk, self.high_asset.pk])

    def test_ui_sort_does_not_reveal_hidden_serials(self):
        # The ID column links every row (a hidden asset has no name to link).
        self.user.config.set("tables.HistoricalAssetTable.columns", ["id", "name", "serial"], commit=True)
        pks = [self.asset.pk, self.low_asset.pk, self.high_asset.pk]
        self.assertEqual(self.ui_order("historicalasset_list", "historicalasset", "serial", pks),
                         [self.asset.pk, self.low_asset.pk, self.high_asset.pk])
        self.assertEqual(self.ui_order("historicalasset_list", "historicalasset", "-serial", pks),
                         [self.high_asset.pk, self.low_asset.pk, self.asset.pk])

    def test_deleted_by_ordering_needs_the_changelog_permission(self):
        HistoricalAsset.objects.filter(pk=self.low_asset.pk).update(deleted_by="zzz-user")
        HistoricalAsset.objects.filter(pk=self.high_asset.pk).update(deleted_by="aaa-user")
        by_pk = sorted([self.asset.pk, self.low_asset.pk, self.high_asset.pk])
        for ordering in ("deleted_by", "-deleted_by"):
            with self.subTest(ordering=ordering):
                self.assertEqual(self.api_order("historicalasset-list", ordering), by_pk)
        self.grant("objectchange", ["view"], app_label="core")
        self.assertEqual(self.api_order("historicalasset-list", "deleted_by")[1:],
                         [self.high_asset.pk, self.low_asset.pk])

    def test_device_viewer_keeps_full_ordering(self):
        self.grant_device_view()
        self.assertEqual(self.api_order("historicalasset-list", "serial"),
                         [self.low_asset.pk, self.asset.pk, self.high_asset.pk])
