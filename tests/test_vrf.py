"""VRF identity: native events keep a stable VRF reference; scoping never merges same-named VRFs."""

import importlib
from datetime import UTC, datetime

from django.apps import apps
from django.test import TestCase
from ipam.models import VRF, IPAddress

from netbox_ip_history.filtersets import HistoricalIPEventFilterSet
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.services.timeline import get_timeline

from .helpers import make_source
from .qa_helpers import tracked

migration_0014 = importlib.import_module("netbox_ip_history.migrations.0014_event_vrf_identity")

AT = datetime(2026, 1, 1, tzinfo=UTC)


class NativeVRFIdentityTests(TestCase):
    def test_native_event_records_vrf_reference_and_rd(self):
        vrf = VRF.objects.create(name="BLUE", rd="65000:1")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.10/24", vrf=vrf))
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.10")
        self.assertEqual((event.vrf_id, event.vrf_name, event.vrf_rd), (vrf.pk, "BLUE", "65000:1"))

    def test_global_native_event_has_no_vrf_reference(self):
        tracked(lambda: IPAddress.objects.create(address="192.0.2.11/24"))
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.11")
        self.assertEqual((event.vrf_id, event.vrf_name, event.vrf_rd), (None, "", ""))

    def test_deleting_the_vrf_keeps_the_recorded_name_and_rd(self):
        vrf = VRF.objects.create(name="GONE", rd="65000:9")
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.12/24", vrf=vrf))
        ip.delete()
        vrf.delete()
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.12")
        self.assertEqual((event.vrf_id, event.vrf_name, event.vrf_rd), (None, "GONE", "65000:9"))


class ReRecordKeepsVRFHistoryTests(TestCase):
    """Re-recording an already stored native event never rewrites its recorded VRF identity."""

    def record_again(self, address):
        from core.models import ObjectChange

        from netbox_ip_history.signals import record_object_changes

        event = HistoricalIPEvent.objects.get(ip_address=address)
        record_object_changes(
            list(ObjectChange.objects.filter(pk=int(event.source_record_id)).select_related("changed_object_type"))
        )
        return HistoricalIPEvent.objects.get(pk=event.pk)

    def test_re_record_after_vrf_deletion_keeps_name_and_rd(self):
        vrf = VRF.objects.create(name="VRF-A", rd="65000:1")
        ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.70/24", vrf=vrf))
        IPAddress.objects.filter(pk=ip.pk).delete()
        vrf.delete()
        event = self.record_again("192.0.2.70")
        self.assertEqual((event.vrf_name, event.vrf_rd), ("VRF-A", "65000:1"))

    def test_re_record_after_vrf_rename_keeps_id_name_and_rd(self):
        vrf = VRF.objects.create(name="VRF-B", rd="65000:2")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.71/24", vrf=vrf))
        VRF.objects.filter(pk=vrf.pk).update(name="VRF-B-RENAMED", rd="65000:99")
        event = self.record_again("192.0.2.71")
        self.assertEqual((event.vrf_id, event.vrf_name, event.vrf_rd), (vrf.pk, "VRF-B", "65000:2"))

    def test_new_event_gets_current_vrf_identity(self):
        vrf = VRF.objects.create(name="VRF-C", rd="65000:3")
        VRF.objects.filter(pk=vrf.pk).update(name="VRF-C2", rd="65000:4")
        tracked(lambda: IPAddress.objects.create(address="192.0.2.72/24", vrf=vrf))
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.72")
        self.assertEqual((event.vrf_id, event.vrf_name, event.vrf_rd), (vrf.pk, "VRF-C2", "65000:4"))


class IPTabScopeTests(TestCase):
    """The IP History tab's scoping (get_timeline(scope_vrf=...))."""

    def setUp(self):
        self.source = make_source("vrf-csv", source_timezone="UTC")
        self.a = VRF.objects.create(name="PROD", rd="65000:1")
        self.b = VRF.objects.create(name="PROD", rd="65000:2")
        self.ip_a = tracked(lambda: IPAddress.objects.create(address="10.0.0.1/24", vrf=self.a))
        self.ip_b = tracked(lambda: IPAddress.objects.create(address="10.0.0.1/24", vrf=self.b))

    def imported(self, key, **fields):
        return HistoricalIPEvent.objects.create(
            source=self.source, ip_address="10.0.0.1", event_type="updated", timestamp=AT,
            fingerprint=f"vrf-{key}", source_record_id=key, **fields,
        )

    def tab(self, vrf):
        return get_timeline("10.0.0.1", scope_vrf=vrf)

    def test_same_named_vrfs_do_not_merge_native_history(self):
        entries_a = [e for e in self.tab(self.a) if e["native"]]
        entries_b = [e for e in self.tab(self.b) if e["native"]]
        self.assertEqual(len(entries_a), 1)
        self.assertEqual(len(entries_b), 1)
        self.assertNotEqual(entries_a[0]["pk"], entries_b[0]["pk"])
        self.assertEqual(entries_a[0]["vrf_id"], self.a.pk)
        self.assertFalse(entries_a[0]["vrf_ambiguous"])

    def test_imported_events_with_rd_match_by_rd(self):
        self.imported("rd-a", vrf_name="PROD", vrf_rd="65000:1")
        self.imported("rd-b", vrf_name="PROD", vrf_rd="65000:2")
        ids_a = {e["pk"] for e in self.tab(self.a) if not e["native"]}
        self.assertEqual(ids_a, {HistoricalIPEvent.objects.get(source_record_id="rd-a").pk})

    def test_ambiguous_name_only_events_are_included_and_flagged(self):
        event = self.imported("name-only", vrf_name="prod")
        for vrf in (self.a, self.b):
            entries = {e["pk"]: e for e in self.tab(vrf) if not e["native"]}
            self.assertIn(event.pk, entries)
            self.assertTrue(entries[event.pk]["vrf_ambiguous"])

    def test_unique_name_only_events_are_attributed(self):
        c = VRF.objects.create(name="LAB")
        event = self.imported("lab", vrf_name="lab")
        self.imported("other", vrf_name="PREPROD-LAB")
        entries = {e["pk"]: e for e in get_timeline("10.0.0.1", scope_vrf=c)}
        self.assertEqual(set(entries), {event.pk})
        self.assertFalse(entries[event.pk]["vrf_ambiguous"])

    def test_global_scope_excludes_vrf_events(self):
        self.imported("global", vrf_name="")
        entries = get_timeline("10.0.0.1", vrf="Global")
        self.assertEqual([e["source"] for e in entries], ["vrf-csv"])

    def test_scope_respects_object_permissions(self):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create(username="nobody")
        self.assertEqual(get_timeline("10.0.0.1", scope_vrf=self.a, user=user), [])

    def test_tab_view_uses_vrf_identity(self):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create(username="vrf-admin", is_superuser=True)
        self.client.force_login(user)
        response = self.client.get(f"/ipam/ip-addresses/{self.ip_a.pk}/ip-history/")
        self.assertEqual(response.status_code, 200)
        pks = {e["pk"] for e in response.context["events"] if e["native"]}
        self.assertEqual(pks, set(HistoricalIPEvent.objects.filter(vrf=self.a).values_list("pk", flat=True)))


class ExactVRFFilterTests(TestCase):
    def setUp(self):
        source = make_source("exact-csv", source_timezone="UTC")
        for key, name in (("prod", "prod"), ("preprod", "preprod")):
            HistoricalIPEvent.objects.create(
                source=source, ip_address="192.0.2.50", event_type="updated", timestamp=AT,
                fingerprint=f"exact-{key}", source_record_id=key, vrf_name=name,
            )

    def test_timeline_vrf_filter_is_exact(self):
        self.assertEqual([e["vrf"] for e in get_timeline("192.0.2.50", vrf="prod")], ["prod"])
        self.assertEqual([e["vrf"] for e in get_timeline("192.0.2.50", vrf="PROD")], ["prod"])

    def test_filterset_vrf_is_exact(self):
        qs = HistoricalIPEventFilterSet({"vrf": "prod"}, HistoricalIPEvent.objects.all()).qs
        self.assertEqual(list(qs.values_list("source_record_id", flat=True)), ["prod"])

    def test_filterset_vrf_id(self):
        vrf = VRF.objects.create(name="X")
        HistoricalIPEvent.objects.filter(source_record_id="prod").update(vrf=vrf)
        qs = HistoricalIPEventFilterSet({"vrf_id": [vrf.pk]}, HistoricalIPEvent.objects.all()).qs
        self.assertEqual(list(qs.values_list("source_record_id", flat=True)), ["prod"])


class VRFBackfillMigrationTests(TestCase):
    def setUp(self):
        from netbox_ip_history.signals import get_native_source

        self.native = get_native_source()
        self.unique = VRF.objects.create(name="UNIQUE")
        self.dup1 = VRF.objects.create(name="DUP")
        self.dup2 = VRF.objects.create(name="DUP")

    def native_event(self, key, vrf_name, post=None, related=None):
        return HistoricalIPEvent.objects.create(
            source=self.native, ip_address="192.0.2.60", event_type="created", timestamp=AT,
            fingerprint=f"netbox-oc-{key}", source_record_id=key, vrf_name=vrf_name,
            raw_data={"prechange_data": {}, "postchange_data": post or {}}, related_netbox_ip=related,
        )

    def test_backfill_resolves_only_unambiguous_vrfs(self):
        by_id = self.native_event("1", "DUP", post={"address": "192.0.2.60/24", "vrf": self.dup2.pk})
        by_name = self.native_event("2", "UNIQUE")
        ambiguous = self.native_event("3", "DUP")
        missing_id = self.native_event("4", "UNIQUE", post={"vrf": 999999})
        global_event = self.native_event("5", "", post={"vrf": None})
        ip = IPAddress.objects.create(address="192.0.2.60/24", vrf=self.dup1)
        by_related = self.native_event("6", "DUP", related=ip)
        HistoricalIPEvent.objects.update(vrf=None)

        migration_0014.backfill_vrf_identity(apps, None, batch_size=2)

        def vrf_of(event):
            return HistoricalIPEvent.objects.get(pk=event.pk).vrf_id

        self.assertEqual(vrf_of(by_id), self.dup2.pk)
        self.assertEqual(vrf_of(by_name), self.unique.pk)
        self.assertIsNone(vrf_of(ambiguous))
        self.assertIsNone(vrf_of(missing_id))
        self.assertIsNone(vrf_of(global_event))
        self.assertIsNone(vrf_of(by_related))  # shared name: the live IP may have moved VRF
        # History text is never rewritten.
        self.assertEqual(HistoricalIPEvent.objects.get(pk=by_id.pk).vrf_rd, "")

    def test_backfill_never_links_a_shared_name_through_the_live_ip(self):
        # The payload has no VRF key; the IP has since moved to another VRF of the same name.
        ip = IPAddress.objects.create(address="192.0.2.61/24", vrf=self.dup2)
        moved = self.native_event("7", "DUP", related=ip)
        HistoricalIPEvent.objects.update(vrf=None)

        migration_0014.backfill_vrf_identity(apps, None)

        moved = HistoricalIPEvent.objects.get(pk=moved.pk)
        self.assertIsNone(moved.vrf_id)
        self.assertEqual((moved.vrf_name, moved.vrf_rd), ("DUP", ""))
