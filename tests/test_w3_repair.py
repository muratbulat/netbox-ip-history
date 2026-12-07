"""
Wave 3 (Phase 6): explicit, reversible repair of stored native history (repair_ip_history).

Legacy rows are simulated the way the 1.1.1 native backfill wrote them: changes recorded by NetBox while the
plugin did not record them (tracking off), the asset then renamed or deleted, and the event inserted later
with the names NetBox showed *at backfill time*, NULL identity columns, blank evidence/provenance and a
``created`` time long after the change. Every ObjectChange comes from real NetBox 4.7 event tracking
(tests.qa_helpers.tracked). Synthetic data only (RFC 5737).
"""

import hashlib
import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from core.models import ObjectChange
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import F
from django.db.utils import DatabaseError
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from ipam.models import IPAddress
from virtualization.models import VirtualMachine

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.choices import ProvenanceChoices as P
from netbox_ip_history.choices import RepairClassificationChoices as C
from netbox_ip_history.models import HistoricalIPEvent, HistoryRepairChange, HistoryRepairRun
from netbox_ip_history.services import repair
from netbox_ip_history.signals import get_native_source

from .qa_helpers import tracked
from .test_w2_resolver import TRACKING_OFF, edit, make_cluster, new_ip, vm_iface

VMIFACE = "virtualization.vminterface"
VM = "virtualization.virtualmachine"
SNAPSHOT_FIELDS = tuple(
    f.attname for f in HistoricalIPEvent._meta.concrete_fields if f.attname not in ("last_updated",)
)


def ip_change(ip):
    return ObjectChange.objects.filter(changed_object_type__model="ipaddress", changed_object_id=ip.pk).order_by("pk")


def legacy_row(change, *, event_type, owner_name="", owner_type="", interface_name="", created_after=6 * 3600,
               fingerprint=None, address=None):
    """A native event as the 1.1.1 backfill stored it (names as of backfill time, no identity columns)."""
    payload = change.postchange_data or change.prechange_data
    host, length = (address or payload["address"]).split("/")
    event = HistoricalIPEvent.objects.create(
        timestamp=change.time,
        ip_address=host,
        prefix_length=int(length),
        event_type=event_type,
        source=get_native_source(),
        source_record_id=str(change.pk),
        source_event_type=change.action,
        source_username=change.user_name,
        owner_name=owner_name,
        owner_type=owner_type,
        interface_name=interface_name,
        # 1.1.1 put DNS name or host name into hostname: must never be touched by the repair.
        hostname=payload.get("dns_name") or owner_name,
        dns_name=payload.get("dns_name") or "",
        status=str(payload.get("status") or ""),
        fingerprint=fingerprint or f"netbox-oc-{change.pk}",
        raw_data={"prechange_data": change.prechange_data or {}, "postchange_data": change.postchange_data or {},
                  "object_repr": change.object_repr},
    )
    HistoricalIPEvent.objects.filter(pk=event.pk).update(created=F("timestamp") + timedelta(seconds=created_after))
    return HistoricalIPEvent.objects.get(pk=event.pk)


def snapshot():
    return {e["id"]: e for e in HistoricalIPEvent.objects.order_by("pk").values(*SNAPSHOT_FIELDS)}


def by_event(plan, event):
    return [c for c in plan.changes if c["event_pk"] == event.pk]


class RepairScenarioMixin:
    """Builders for the legacy situations the repair exists for."""

    def renamed_vm(self, address="192.0.2.10/24", old="vm-old", new="vm-new"):
        with TRACKING_OFF:
            iface = vm_iface(old)
            ip = new_ip(address, iface)
            edit(iface.virtual_machine, name=new)
        change = ip_change(ip).get()
        return legacy_row(change, event_type=E.CREATED, owner_name=new, owner_type="virtualmachine",
                          interface_name="eth0"), iface

    def deleted_vm(self, address="192.0.2.20/24"):
        with TRACKING_OFF:
            iface = vm_iface("vm-gone", with_changelog=False)
            ip = new_ip(address, iface)
            tracked(iface.virtual_machine.delete)  # also writes the IP's unassignment change
        change = ip_change(ip).first()
        # 1.1.1 could not resolve a deleted VM: no owner name.
        return legacy_row(change, event_type=E.CREATED, owner_name="", owner_type="virtualmachine",
                          interface_name="eth0"), change

    def stable_vm(self, address="192.0.2.30/24", name="vm-stable"):
        with TRACKING_OFF:
            iface = vm_iface(name, cluster=make_cluster(f"cl-{name}"))
            ip = new_ip(address, iface)
        change = ip_change(ip).get()
        return legacy_row(change, event_type=E.CREATED, owner_name=name, owner_type="virtualmachine",
                          interface_name="eth0"), iface

    def legacy_move(self, old="192.0.2.40/24", new="192.0.2.41/24"):
        with TRACKING_OFF:
            iface = vm_iface("vm-move")
            ip = new_ip(old, iface)
            edit(ip, address=new)
        create, move = ip_change(ip)
        legacy_row(create, event_type=E.CREATED, owner_name="vm-move", owner_type="virtualmachine",
                   interface_name="eth0")
        arrival = legacy_row(move, event_type=E.UPDATED, owner_name="vm-move", owner_type="virtualmachine",
                             interface_name="eth0")
        return arrival, move

    def write_plan(self, directory, **kwargs):
        path = Path(directory) / "manifest.json"
        out = io.StringIO()
        call_command("repair_ip_history", "--manifest", str(path), stdout=out, **kwargs)
        content = json.loads(path.read_text())
        return path, content["content_sha256"], out.getvalue()


class ClassificationTests(RepairScenarioMixin, TestCase):
    def test_renamed_vm_is_corrected_to_the_old_name(self):
        event, iface = self.renamed_vm()
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.CONFIRMED_CORRECTION)
        self.assertEqual(change["action"], "update")
        self.assertEqual(change["before"]["owner_name"], "vm-new")
        self.assertEqual(change["after"]["owner_name"], "vm-old")
        self.assertEqual(change["after"]["virtual_machine_name"], "vm-old")
        self.assertEqual(change["after"]["owner_object_id"], iface.virtual_machine.pk)
        self.assertEqual(change["after"]["assigned_object_type"], VMIFACE)
        self.assertEqual(change["after"]["identity_provenance"], P.CHANGELOG)
        self.assertEqual(change["after"]["evidence"], "change")
        self.assertEqual(change["evidence"]["provenance"], P.CHANGELOG)
        self.assertEqual(change["evidence"]["change_id"], int(event.source_record_id))
        for forbidden in ("hostname", "timestamp", "ip_address", "dns_name", "raw_data", "fingerprint", "vrf_name"):
            self.assertNotIn(forbidden, change["after"])

    def test_deleted_vm_is_corrected_with_its_name(self):
        event, _change = self.deleted_vm()
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.CONFIRMED_CORRECTION)
        self.assertEqual((change["before"]["owner_name"], change["after"]["owner_name"]), ("", "vm-gone"))
        self.assertIsNotNone(change["after"]["owner_object_id"])

    def test_live_recorded_row_is_already_correct_even_if_derivation_differs(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-live-old")
        new_ip("192.0.2.50/24", iface)  # recorded live by the signal (provenance recorded)
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.50")
        self.assertEqual(event.identity_provenance, P.RECORDED)
        # Stored snapshot disagrees with the changelog (e.g. a change made outside a request context).
        HistoricalIPEvent.objects.filter(pk=event.pk).update(owner_name="captured-name")
        plan = repair.plan()
        self.assertEqual(by_event(plan, event), [])
        self.assertGreaterEqual(plan.counts[C.ALREADY_CORRECT], 1)

    def test_legacy_live_row_keeps_its_names_and_is_only_enriched(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-a")
            ip = new_ip("192.0.2.51/24", iface)
        change = ip_change(ip).get()
        event = legacy_row(change, event_type=E.CREATED, owner_name="other-name", owner_type="virtualmachine",
                           interface_name="eth0", created_after=5)
        (planned,) = by_event(repair.plan(), event)
        self.assertEqual(planned["classification"], C.SUPPORTED_ENRICHMENT)
        self.assertNotIn("owner_name", planned["after"])
        self.assertEqual(planned["after"]["identity_provenance"], P.RECORDED)
        # The derivation names another owner: its identity is not taken; the VM column copies the recorded owner.
        self.assertNotIn("owner_object_id", planned["after"])
        self.assertEqual(planned["after"]["virtual_machine_name"], "other-name")
        self.assertEqual(planned["after"]["assigned_object_id"], iface.pk)

    def test_consistent_legacy_live_row_gets_identity(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-b")
            ip = new_ip("192.0.2.52/24", iface)
            edit(iface.virtual_machine, name="vm-b-renamed")
        event = legacy_row(ip_change(ip).get(), event_type=E.CREATED, owner_name="vm-b",
                           owner_type="virtualmachine", interface_name="eth0", created_after=5)
        (planned,) = by_event(repair.plan(), event)
        self.assertEqual(planned["classification"], C.SUPPORTED_ENRICHMENT)
        self.assertEqual(planned["after"]["owner_object_id"], iface.virtual_machine.pk)
        self.assertEqual(planned["after"]["virtual_machine_name"], "vm-b")
        self.assertEqual(planned["after"]["identity_provenance"], P.RECORDED)

    def test_blank_identity_fields_are_supported_enrichment(self):
        event, iface = self.stable_vm()
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.SUPPORTED_ENRICHMENT)
        self.assertNotIn("owner_name", change["after"])
        self.assertEqual(change["after"]["cluster_name"], "cl-vm-stable")
        self.assertEqual(change["after"]["virtual_machine_name"], "vm-stable")
        self.assertEqual(change["before"]["owner_object_id"], None)

    def test_unexplained_conflict_is_ambiguous(self):
        event, _iface = self.renamed_vm(address="192.0.2.11/24", old="vm-x", new="vm-y")
        HistoricalIPEvent.objects.filter(pk=event.pk).update(owner_name="somebody-else")
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.AMBIGUOUS)

    def reassigned_with_other_label(self, stored_owner):
        """The address moved from vm-a to vm-b; 1.1.1 stored the move as "assigned", without identity."""
        with TRACKING_OFF:
            first, second = vm_iface("vm-a"), vm_iface("vm-b")
            ip = new_ip("192.0.2.12/24", first)
            edit(ip, assigned_object=second)
        move = ip_change(ip).last()
        event = legacy_row(move, event_type=E.ASSIGNED, owner_name=stored_owner, owner_type="virtualmachine",
                           interface_name="eth0")
        return event, second

    def test_only_the_event_label_differs_identity_is_filled_and_the_label_kept(self):
        event, second = self.reassigned_with_other_label("vm-b")
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.SUPPORTED_ENRICHMENT)
        self.assertEqual((change["after"]["owner_object_type"], change["after"]["owner_object_id"]),
                         (VM, second.virtual_machine_id))
        self.assertNotIn("event_type", change["after"])  # the stored label stays as recorded
        self.assertEqual(change["evidence"]["dropped"], ["event_type"])

    def test_label_and_owner_both_differ_stays_ambiguous(self):
        event, _second = self.reassigned_with_other_label("vm-unrelated")
        (change,) = by_event(repair.plan(), event)
        self.assertEqual(change["classification"], C.AMBIGUOUS)

    def test_purged_objectchange_is_unrecoverable(self):
        event, _iface = self.stable_vm(address="192.0.2.31/24", name="vm-purged")
        ObjectChange.objects.filter(pk=int(event.source_record_id)).delete()
        plan = repair.plan()
        self.assertEqual(by_event(plan, event), [])
        self.assertEqual(plan.counts[C.UNRECOVERABLE], 1)

    def test_missing_departure_row_is_created(self):
        arrival, move = self.legacy_move()
        plan = repair.plan()
        creates = [c for c in plan.changes if c["action"] == "create"]
        self.assertEqual(len(creates), 1)
        create = creates[0]
        self.assertEqual(create["classification"], C.SUPPORTED_ENRICHMENT)
        self.assertEqual(create["fingerprint"], f"netbox-oc-{move.pk}-from")
        self.assertEqual(create["after"]["event_type"], E.MOVED_AWAY)
        self.assertEqual(create["after"]["ip_address"], "192.0.2.40")
        self.assertEqual(create["after"]["counterpart_ip_address"], "192.0.2.41")
        self.assertEqual(create["after"]["owner_name"], "vm-move")
        self.assertNotIn("raw_data", create["after"])
        (arrival_change,) = by_event(plan, arrival)
        self.assertEqual(arrival_change["after"]["event_type"], E.MOVED_HERE)
        self.assertEqual(arrival_change["classification"], C.CONFIRMED_CORRECTION)

    def test_query_count_per_batch_is_constant(self):
        for i in range(2):
            self.renamed_vm(address=f"198.51.100.{i + 1}/24", old=f"q-old{i}", new=f"q-new{i}")
        repair.plan()  # warm caches

        def batch_queries(events):
            with CaptureQueriesContext(connection) as ctx:
                repair._plan_batch(events, repair.Plan())
            return len(ctx.captured_queries)

        small = batch_queries(list(HistoricalIPEvent.objects.order_by("pk")[:1]))
        for i in range(2, 12):
            self.renamed_vm(address=f"198.51.100.{i + 1}/24", old=f"q-old{i}", new=f"q-new{i}")
        events = list(HistoricalIPEvent.objects.order_by("pk"))
        self.assertEqual(len(events), 12)
        self.assertEqual(batch_queries(events), small)


class DryRunTests(RepairScenarioMixin, TestCase):
    def counts(self):
        return (HistoricalIPEvent.objects.count(), HistoryRepairRun.objects.count(),
                HistoryRepairChange.objects.count(), ObjectChange.objects.count())

    def test_dry_run_writes_nothing_and_runs_read_only(self):
        self.renamed_vm()
        self.legacy_move()
        before, values = self.counts(), snapshot()
        write_errors = []
        original = repair._plan_batch

        def probe(events, result):
            try:
                with transaction.atomic():
                    HistoryRepairRun.objects.create(mode="dry_run")
            except DatabaseError as exc:
                write_errors.append(exc)
            return original(events, result)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(repair, "_plan_batch", probe):
            _path, sha, output = self.write_plan(directory)
        self.assertTrue(write_errors)
        self.assertIn("read-only", str(write_errors[0]).lower())
        self.assertEqual(self.counts(), before)
        self.assertEqual(snapshot(), values)
        self.assertIn(sha, output)
        # The connection is writable again afterwards.
        HistoryRepairRun.objects.create(mode="dry_run")

    def test_manifest_is_deterministic(self):
        self.renamed_vm()
        self.legacy_move()
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            path1, sha1, _ = self.write_plan(first)
            path2, sha2, _ = self.write_plan(second)
            content1, content2 = (json.loads(p.read_text())["content"] for p in (path1, path2))
        self.assertEqual(sha1, sha2)
        self.assertEqual(content1, content2)
        canonical = json.dumps(content1, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(hashlib.sha256(canonical.encode()).hexdigest(), sha1)
        self.assertEqual(content1["totals"]["changes"], len(content1["changes"]))

    def test_manifest_holds_no_other_custom_fields(self):
        with TRACKING_OFF:
            iface = vm_iface("vm-cf")
            ip = tracked(lambda: IPAddress.objects.create(address="192.0.2.60/24", assigned_object=iface,
                                                           description="secret-description"))
        legacy_row(ip_change(ip).get(), event_type=E.CREATED, owner_name="vm-cf", owner_type="virtualmachine",
                   interface_name="eth0")
        with tempfile.TemporaryDirectory() as directory:
            path, _sha, _ = self.write_plan(directory)
            text = path.read_text()
        self.assertNotIn("secret-description", text)
        self.assertNotIn("custom_fields", text)
        self.assertNotIn("PASSWORD", text.upper())


class ApplyRollbackTests(RepairScenarioMixin, TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def scenario(self):
        renamed, _ = self.renamed_vm()
        deleted, _ = self.deleted_vm()
        stable, _ = self.stable_vm()
        arrival, move = self.legacy_move()
        return renamed, deleted, stable, arrival, move

    def apply(self, path, sha, *args):
        out = io.StringIO()
        call_command("repair_ip_history", "--apply", "--manifest", str(path), "--sha256", sha, *args, stdout=out)
        return out.getvalue()

    def test_apply_changes_exactly_the_manifest(self):
        renamed, deleted, *_rest, move = self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        manifest = json.loads(path.read_text())["content"]
        before = snapshot()
        changes_before = ObjectChange.objects.count()

        self.apply(path, sha)

        after = snapshot()
        planned = {c["event_pk"]: c for c in manifest["changes"]
                   if c["action"] == "update" and c["classification"] in repair.DEFAULT_CLASSES}
        for pk, row in before.items():
            expected = dict(row)
            if pk in planned:
                expected.update(planned[pk]["after"])
            self.assertEqual(after[pk], expected, pk)
        created = set(after) - set(before)
        self.assertEqual(len(created), 1)
        departure = HistoricalIPEvent.objects.get(pk=created.pop())
        self.assertEqual((departure.fingerprint, departure.event_type, departure.ip_address),
                         (f"netbox-oc-{move.pk}-from", E.MOVED_AWAY, "192.0.2.40"))
        self.assertEqual(departure.source_record_id, str(move.pk))
        self.assertEqual(departure.raw_data["postchange_data"]["address"], "192.0.2.41/24")
        self.assertEqual(HistoricalIPEvent.objects.get(pk=renamed.pk).owner_name, "vm-old")
        self.assertEqual(HistoricalIPEvent.objects.get(pk=deleted.pk).owner_name, "vm-gone")
        self.assertEqual(ObjectChange.objects.count(), changes_before)  # no change-log noise
        run = HistoryRepairRun.objects.get(mode="apply")
        self.assertEqual((run.status, run.manifest_sha256), ("completed", sha))
        self.assertEqual(run.changes.filter(applied=True).count(), len(planned) + 1)

    def test_wrong_sha_is_refused(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        before = snapshot()
        with self.assertRaisesMessage(CommandError, "SHA-256"):
            self.apply(path, "0" * 64)
        with self.assertRaises(CommandError):
            call_command("repair_ip_history", "--apply", "--manifest", str(path), stdout=io.StringIO())
        self.assertEqual(snapshot(), before)
        self.assertFalse(HistoryRepairRun.objects.exists())

    def test_tampered_manifest_is_refused(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        data = json.loads(path.read_text())
        data["content"]["changes"][0]["after"]["owner_name"] = "tampered"
        path.write_text(json.dumps(data))
        with self.assertRaisesMessage(CommandError, "SHA-256"):
            self.apply(path, sha)

    def test_ambiguous_class_cannot_be_applied(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        with self.assertRaises(CommandError):
            self.apply(path, sha, "--classes", "ambiguous")

    def test_conflict_when_event_changed_since_planning(self):
        renamed, *_ = self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        HistoricalIPEvent.objects.filter(pk=renamed.pk).update(owner_name="edited-meanwhile")
        self.apply(path, sha)
        event = HistoricalIPEvent.objects.get(pk=renamed.pk)
        self.assertEqual((event.owner_name, event.owner_object_id), ("edited-meanwhile", None))
        record = HistoryRepairChange.objects.get(event_pk=renamed.pk)
        self.assertFalse(record.applied)
        self.assertIn("conflict", record.evidence)

    def test_resume_after_failure(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        full = [c for c in json.loads(path.read_text())["content"]["changes"]
                if c["classification"] in repair.DEFAULT_CLASSES]
        original, calls = repair._apply_batch, []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("simulated failure")
            return original(*args, **kwargs)

        with mock.patch.object(repair, "_apply_batch", flaky), self.assertRaisesMessage(CommandError, "failed"):
            self.apply(path, sha, "--batch-size", "1")
        failed = HistoryRepairRun.objects.get(mode="apply")
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.changes.filter(applied=True).count(), 1)

        self.apply(path, sha, "--batch-size", "1")
        resumed = HistoryRepairRun.objects.filter(mode="apply").exclude(pk=failed.pk).get()
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(resumed.changes.filter(applied=True).count(), len(full) - 1)
        self.assertEqual(resumed.summary["already_applied"], 1)
        self.assertEqual(HistoryRepairChange.objects.filter(applied=True).count(), len(full))

    def test_rollback_restores_exact_values_and_removes_created_rows(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        before = snapshot()
        changes_before = ObjectChange.objects.count()
        self.apply(path, sha)
        run = HistoryRepairRun.objects.get(mode="apply")
        self.assertNotEqual(snapshot(), before)

        call_command("repair_ip_history", "--rollback", str(run.pk), stdout=io.StringIO())

        self.assertEqual(snapshot(), before)
        self.assertEqual(ObjectChange.objects.count(), changes_before)
        rollback = HistoryRepairRun.objects.get(mode="rollback")
        self.assertEqual((rollback.rollback_of_id, rollback.status), (run.pk, "completed"))
        self.assertFalse(run.changes.filter(applied=True, rolled_back=False).exists())

        # Second rollback: a no-op.
        records = HistoryRepairChange.objects.count()
        out = io.StringIO()
        call_command("repair_ip_history", "--rollback", str(run.pk), stdout=out)
        self.assertIn("nothing to roll back", out.getvalue().lower())
        self.assertEqual(snapshot(), before)
        self.assertEqual(HistoryRepairChange.objects.count(), records)
        self.assertEqual(HistoryRepairRun.objects.filter(mode="rollback").count(), 1)

    def test_rollback_reports_conflict_and_keeps_later_edit(self):
        renamed, *_ = self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        self.apply(path, sha)
        HistoricalIPEvent.objects.filter(pk=renamed.pk).update(owner_name="edited-after-apply")
        run = HistoryRepairRun.objects.get(mode="apply")
        out = io.StringIO()
        call_command("repair_ip_history", "--rollback", str(run.pk), stdout=out)
        self.assertEqual(HistoricalIPEvent.objects.get(pk=renamed.pk).owner_name, "edited-after-apply")
        self.assertIn("conflict", out.getvalue().lower())

    def test_reapplying_after_completion_changes_nothing(self):
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        self.apply(path, sha)
        values = snapshot()
        self.apply(path, sha)
        self.assertEqual(snapshot(), values)
        second = HistoryRepairRun.objects.filter(mode="apply").order_by("pk").last()
        self.assertEqual(second.changes.count(), 0)

    def test_rollback_of_unknown_run_and_list(self):
        with self.assertRaises(CommandError):
            call_command("repair_ip_history", "--rollback", "999999", stdout=io.StringIO())
        self.scenario()
        path, sha, _ = self.write_plan(self.tmp.name)
        self.apply(path, sha)
        out = io.StringIO()
        call_command("repair_ip_history", "--list", stdout=out)
        self.assertIn(sha[:12], out.getvalue())
        self.assertIn("apply", out.getvalue())


class UntouchedNonLegacyTests(RepairScenarioMixin, TestCase):
    def test_current_backfill_output_is_already_correct(self):
        from netbox_ip_history.signals import backfill_native_events

        with TRACKING_OFF:
            iface = vm_iface("vm-modern")
            new_ip("192.0.2.70/24", iface)
            edit(iface.virtual_machine, name="vm-modern-2")
        backfill_native_events()
        plan = repair.plan()
        self.assertEqual(plan.changes, [])
        self.assertEqual(plan.counts[C.ALREADY_CORRECT], 1)
        self.assertTrue(VirtualMachine.objects.filter(name="vm-modern-2").exists())


class ExclusiveRunTests(RepairScenarioMixin, TestCase):
    """OPS-D2: one repair apply or rollback at a time per database (a session-level advisory lock)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def hold_lock(self):
        other = connection.copy()
        other.ensure_connection()
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", [repair.REPAIR_LOCK_KEY])

        def release():
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [repair.REPAIR_LOCK_KEY])
            other.close()

        return release

    def test_apply_and_rollback_refuse_while_another_run_holds_the_lock(self):
        self.renamed_vm()
        path, sha, _ = self.write_plan(self.tmp.name)
        before = snapshot()
        release = self.hold_lock()
        try:
            with self.assertRaisesMessage(repair.RepairError, "Another repair"):
                repair.apply_manifest(path, sha)
            self.assertEqual(snapshot(), before)
            self.assertFalse(HistoryRepairRun.objects.filter(mode="apply").exists())
        finally:
            release()

        run = repair.apply_manifest(path, sha)  # the lock is free again
        self.assertEqual(run.status, "completed")
        release = self.hold_lock()
        try:
            with self.assertRaisesMessage(repair.RepairError, "Another repair"):
                repair.rollback(run.pk)
        finally:
            release()
        self.assertIsNotNone(repair.rollback(run.pk))
        self.assertEqual(snapshot(), before)


class ReassignmentDepartureTests(RepairScenarioMixin, TestCase):
    """
    A reassignment whose earlier assignment is older than the change log: only the new owner was recorded. The
    repair adds the previous owner's departure (-prev) where the change log proves that owner and nothing else
    records its holding of the address.
    """

    def reassigned(self, *, purge_assignment=True, record_assignment=False, purge_interface=False, **changes):
        with TRACKING_OFF:
            first, second = vm_iface("old-owner"), vm_iface("new-owner")
            ip = new_ip("192.0.2.160/24", first)
            edit(ip, assigned_object=second, **changes)
        assignment, move = ip_change(ip)
        if record_assignment:
            legacy_row(assignment, event_type=E.CREATED, owner_name="old-owner", owner_type="virtualmachine",
                       interface_name="eth0")
        if purge_assignment:
            assignment.delete()  # older than the change log retention
        if purge_interface:  # the previous owner can then be read only from the current inventory
            ObjectChange.objects.filter(changed_object_type__model__in=["vminterface", "virtualmachine"],
                                        changed_object_id__in=[first.pk, first.virtual_machine_id]).delete()
        arrival = legacy_row(move, event_type=E.ASSIGNED, owner_name="new-owner", owner_type="virtualmachine",
                             interface_name="eth0")
        return arrival, move, first.virtual_machine_id, second.virtual_machine_id

    def departures(self, plan):
        return [c for c in plan.changes if c["action"] == "create" and c["fingerprint"].endswith("-prev")]

    def test_previous_owner_departure_is_planned_from_change_log_evidence(self):
        _arrival, move, old_vm, _new_vm = self.reassigned()
        (entry,) = self.departures(repair.plan())
        after = entry["after"]
        self.assertEqual(entry["fingerprint"], f"netbox-oc-{move.pk}-prev")
        self.assertEqual((after["event_type"], after["owner_name"], after["owner_object_id"]),
                         (E.UNASSIGNED, "old-owner", old_vm))
        self.assertEqual((after["ip_address"], after["timestamp"]), ("192.0.2.160", move.time.isoformat()))
        self.assertEqual(entry["evidence"]["provenance"], P.CHANGELOG)

    def test_a_mask_changed_with_the_reassignment_is_still_the_same_address(self):
        _arrival, move, old_vm, _new_vm = self.reassigned(address="192.0.2.160/32")
        (entry,) = self.departures(repair.plan())
        self.assertEqual((entry["after"]["owner_object_id"], entry["after"]["prefix_length"]), (old_vm, 24))

    def test_nothing_is_planned_when_the_previous_owner_is_recorded(self):
        self.reassigned(purge_assignment=False, record_assignment=True)
        self.assertEqual(self.departures(repair.plan()), [])

    def test_nothing_is_planned_from_the_current_inventory_alone(self):
        self.reassigned(purge_interface=True)
        self.assertEqual(self.departures(repair.plan()), [])

    def test_applied_departure_restores_the_previous_owner_and_is_idempotent(self):
        from netbox_ip_history.services.ownership import lookup_assets

        _arrival, move, old_vm, new_vm = self.reassigned()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            _plan, _content, sha = repair.dry_run(path)
            repair.apply_manifest(path, sha)
            repair.apply_manifest(path, sha)  # replay: nothing more
        self.assertEqual(HistoricalIPEvent.objects.filter(fingerprint=f"netbox-oc-{move.pk}-prev").count(), 1)
        again = repair.plan()
        self.assertEqual(self.departures(again), [])
        prev = HistoricalIPEvent.objects.get(fingerprint=f"netbox-oc-{move.pk}-prev")
        self.assertEqual(by_event(again, prev), [])  # already correct, not ambiguous

        result, _derived = lookup_assets("old-owner", None)
        (item,) = [i for i in result["assets"] if i["object_id"] == old_vm]
        ((period,),) = [a["periods"] for a in item["addresses"]]
        self.assertEqual((period["end"], period["end_reason"]), (move.time, E.REASSIGNED))
        self.assertFalse(period["start_exact"])  # held at least until the change; when it began is unknown
        result, _derived = lookup_assets("new-owner", None)
        (item,) = [i for i in result["assets"] if i["object_id"] == new_vm]
        ((period,),) = [a["periods"] for a in item["addresses"]]
        self.assertEqual((period["start"], period["end"]), (move.time, None))
