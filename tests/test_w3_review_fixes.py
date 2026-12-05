"""Regression tests for the Wave 3 review round 1 findings (docs/development/reports/ops-dev/w3-review.md)."""

import json
import tempfile

from django.test import TestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.models import HistoricalIPEvent, HistoryRepairChange
from netbox_ip_history.services import repair

from .helpers import make_source
from .test_w3_repair import RepairScenarioMixin


class ReviewFixTests(RepairScenarioMixin, TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def apply(self, path, sha, *args):
        import io

        from django.core.management import call_command

        call_command("repair_ip_history", "--apply", "--manifest", str(path), "--sha256", sha, *args,
                     stdout=io.StringIO())

    def test_s1_deleted_departure_row_is_not_recreated_for_a_repaired_arrival(self):
        _arrival, move = self.legacy_move()
        path, sha, _ = self.write_plan(self.tmp.name)
        self.apply(path, sha)
        HistoricalIPEvent.objects.filter(fingerprint=f"netbox-oc-{move.pk}-from").delete()
        creates = [c for c in repair.plan().changes if c["action"] == "create"]
        self.assertEqual(creates, [])

    def test_s2_update_entry_cannot_target_an_imported_event(self):
        self.renamed_vm()
        imported = HistoricalIPEvent.objects.create(
            timestamp="2026-01-01T00:00:00Z", ip_address="198.51.100.7", prefix_length=24,
            event_type=E.ASSIGNED, source=make_source(), source_record_id="r1", owner_name="srv-a",
            fingerprint="import-r1",
        )
        path, _sha, _ = self.write_plan(self.tmp.name)
        data = json.loads(path.read_text())
        entry = next(c for c in data["content"]["changes"] if c["action"] == "update")
        entry["event_pk"] = imported.pk
        entry["before"] = {k: getattr(imported, k) for k in entry["after"]}
        entry["before"] = json.loads(json.dumps(entry["before"], default=str))
        data["content"]["changes"] = [entry]
        sha = repair.manifest_sha256(data["content"])
        data["content_sha256"] = sha
        path.write_text(json.dumps(data))
        self.apply(path, sha)
        imported.refresh_from_db()
        self.assertEqual(imported.owner_name, "srv-a")
        self.assertFalse(HistoryRepairChange.objects.filter(event_pk=imported.pk, applied=True).exists())
        self.assertTrue(HistoryRepairChange.objects.filter(event_pk=imported.pk, evidence__has_key="conflict").exists())

    def test_n6_rollback_is_idempotent_when_a_created_row_was_deleted(self):
        self.legacy_move()
        path, sha, _ = self.write_plan(self.tmp.name)
        self.apply(path, sha)
        from netbox_ip_history.models import HistoryRepairRun

        run = HistoryRepairRun.objects.get(mode="apply")
        HistoricalIPEvent.objects.filter(fingerprint__endswith="-from").delete()
        repair.rollback(run.pk)
        self.assertIsNone(repair.rollback(run.pk))


class LookupMinimumPrefixTests(TestCase):
    """Nit 13: a one-character lookup text matches names exactly, never as a prefix."""

    def test_single_character_is_not_a_prefix(self):
        from netbox_ip_history.services.ownership import find_by_asset

        HistoricalIPEvent.objects.create(
            timestamp="2026-01-01T00:00:00Z", ip_address="198.51.100.8", prefix_length=24, event_type=E.ASSIGNED,
            source=make_source(), source_record_id="r2", owner_name="vm-a", owner_type="virtualmachine",
            fingerprint="import-r2",
        )
        self.assertEqual(find_by_asset("v", None)["assets"], [])
        self.assertEqual(len(find_by_asset("vm", None)["assets"]), 1)
