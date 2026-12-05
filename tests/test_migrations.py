import importlib
import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from django.apps import apps
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from netbox_ip_history.models import HistoricalIPEvent, ImportJob, ImportSource
from netbox_ip_history.services.import_service import build_importer, run_import
from netbox_ip_history.services.normalize import FINGERPRINT_FIELDS, fingerprint

from .helpers import ip_change, make_source

fingerprints = importlib.import_module("netbox_ip_history.migrations._fingerprints")
migration_0009 = importlib.import_module("netbox_ip_history.migrations.0009_fingerprint_v2")
migration_0010 = importlib.import_module("netbox_ip_history.migrations.0010_snapshot_fingerprint_v3")
FIXTURES = Path(__file__).parent / "fixtures"
APP = "netbox_ip_history"
RELEASE_1_0 = (APP, "0008_netbox_models")
T0 = datetime(2025, 1, 1, 10, 0, tzinfo=UTC)


# --- Oracle: the 1.1.1 drivers, copied verbatim (5822d3c). Do not "fix" them. -------------------------------


def baseline_recompute(apps, algorithm, batch_size=2000):
    HistoricalIPEvent = apps.get_model("netbox_ip_history", "HistoricalIPEvent")
    imported = (
        HistoricalIPEvent.objects.exclude(source__source_type="netbox")
        .exclude(fingerprint__startswith=fingerprints.NATIVE_PREFIX)
        .select_related("source")
        .order_by("pk")
    )
    keepers, duplicates, changed = set(), [], []
    for event in imported.iterator(chunk_size=batch_size):
        new = algorithm(event.source.slug, event)
        if new in keepers:
            duplicates.append(event.pk)
            continue
        keepers.add(new)
        if event.fingerprint != new:
            event.fingerprint = new
            changed.append(event)

    for start in range(0, len(duplicates), batch_size):
        HistoricalIPEvent.objects.filter(pk__in=duplicates[start:start + batch_size]).delete()
    HistoricalIPEvent.objects.bulk_update(changed, ["fingerprint"], batch_size=batch_size)
    return len(changed), len(duplicates)


def baseline_0010_forwards(apps, schema_editor):
    HistoricalIPEvent = apps.get_model("netbox_ip_history", "HistoricalIPEvent")
    imported = (
        HistoricalIPEvent.objects.exclude(source__source_type="netbox")
        .exclude(fingerprint__startswith=fingerprints.NATIVE_PREFIX)
        .select_related("source")
    )
    undated, infoblox = [], []
    for event in imported.iterator(chunk_size=2000):
        if event.source.source_type == "infoblox":
            kind = (event.raw_data or {}).get("object") or event.source_event_type
            event.source_record_id = f"{kind}:{event.ip_address}:{event.hostname}"
            infoblox.append(event)
            undated.append(event.pk)
        elif not migration_0010._had_timestamp(event):
            undated.append(event.pk)
    HistoricalIPEvent.objects.bulk_update(infoblox, ["source_record_id"], batch_size=2000)
    for start in range(0, len(undated), 2000):
        HistoricalIPEvent.objects.filter(pk__in=undated[start:start + 2000]).update(undated=True)
    baseline_recompute(apps, fingerprints.fingerprint_v3)


# --- Shared fixtures --------------------------------------------------------------------------------------------


def seed_legacy_events(Source, Job, Event):
    """
    Events as 1.0.x left them: legacy fingerprints, ``undated`` unset, Infoblox record ids with CSV
    line numbers. Works with the live models and with the historical models of any migration state.
    Rows are inserted in list order (ascending pk), so "oldest" below means lowest pk.
    """
    has_undated = any(f.name == "undated" for f in Event._meta.concrete_fields)
    csv, other, nios, export, native = Source.objects.bulk_create([
        Source(name="Lab CSV", slug="lab-csv", source_type="generic_csv", field_mapping={"timestamp": "Changed At"}),
        Source(name="Other", slug="other", source_type="other"),
        Source(name="NIOS", slug="nios", source_type="infoblox"),
        Source(name="Old export", slug="old-export", source_type="netbox"),  # pre-1.0 external export (D2)
        Source(name="NetBox", slug="netbox", source_type="netbox"),
    ])
    job_csv, job_nios = Job.objects.bulk_create([Job(source=csv, status="completed"), Job(source=nios)])
    serial = itertools.count()
    rows = []

    def add(source, job=None, fingerprint=None, **fields):
        values = {"ip_address": "203.0.113.7", "timestamp": T0, "event_type": "created", "hostname": "web1"}
        rows.append(Event(source=source, import_job=job, **{**values, **fields}))
        rows[-1].fingerprint = fingerprint or f"legacy-{next(serial)}"
        return rows[-1]

    dated = {"Changed At": "2025-01-01 10:00"}  # the source's mapped timestamp column
    rich = {
        "dns_name": "web1.example.com", "owner_name": "Ops", "interface_name": "eth0", "status": "active",
        "mac_address": "00:00:5e:00:53:07", "vrf_rd": "65000:1", "description": "multi\nline çö",
    }
    add(csv, job_csv, raw_data=dated)  # keeper
    add(other, raw_data={"timestamp": "x"})  # same fields, other source: never a duplicate
    add(csv, job_csv, raw_data=dated)  # duplicate of the keeper under v2 and v3
    add(csv, job_csv, raw_data=dated, vrf_name="VRF-B")
    add(csv, job_csv, raw_data={**dated, **{"big": "x" * 2000}}, **rich)
    add(csv, job_csv, raw_data=dated, **rich)  # duplicate with different raw_data: still removed
    add(csv, job_csv, raw_data={"Changed At": " "}, ip_address="2001:db8::7", hostname="höst")  # undated
    add(csv, job_csv, raw_data={}, ip_address="2001:db8::7", hostname="höst", timestamp=T0 + timedelta(hours=1))
    # Infoblox snapshot rows: same record on two CSV lines -> identical once the line number is dropped.
    host = {"ip_address": "192.0.2.40", "hostname": "device-01.example.com", "source_event_type": "hostrecord"}
    add(nios, job_nios, source_record_id="hostrecord:2:0", raw_data={"object": "hostrecord"}, **host)
    add(nios, job_nios, source_record_id="hostrecord:7:0", raw_data={"object": "hostrecord"},
        timestamp=T0 + timedelta(hours=2), **host)
    add(nios, job_nios, source_record_id="fixedaddress:3:0", source_event_type="fixedaddress", raw_data={},
        ip_address="192.0.2.41")
    # Never touched: legacy "netbox"-typed export (D2, fixed separately) and native events.
    add(export, raw_data={"timestamp": "x"})
    add(export, raw_data={"timestamp": "x"})
    add(native, fingerprint="netbox-oc-1", raw_data={"prechange_data": None})
    add(native, fingerprint="netbox-oc-2", raw_data={"prechange_data": None})
    # A newer row already holds the keeper's new fingerprint: it must go before the keeper takes it.
    add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed")
    newer = add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed")
    newer.fingerprint = fingerprints.fingerprint_v2("other", newer)
    # The keeper already holds its new fingerprint; the newer copy is removed.
    older = add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed-2")
    older.fingerprint = fingerprints.fingerprint_v2("other", older)
    add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed-2")
    if has_undated:
        add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed-3")
        newer = add(other, raw_data={"timestamp": "t"}, hostname="pre-hashed-3")
        newer.fingerprint = fingerprints.fingerprint_v3("other", newer)
    for i in range(7):  # filler so small batch sizes span many batches
        add(csv, job_csv if i % 2 else None, raw_data=dated, ip_address=f"198.51.100.{i}")
    Event.objects.bulk_create(rows)
    return len(rows)


# Columns added by 0015. Reversing below 0015 drops them by design (their values are lost), so
# reverse/re-apply round trips through older migrations compare every column that existed before.
COLUMNS_0015 = {
    "evidence", "identity_provenance", "assigned_object_type", "assigned_object_id", "owner_object_type",
    "owner_object_id", "cluster_name", "cluster_id", "owner_identifiers", "counterpart_ip_address",
}


def table_state(exclude=()):
    """Every column of every event (except ``exclude``), in pk order."""
    fields = [f.attname for f in HistoricalIPEvent._meta.concrete_fields if f.attname not in exclude]
    return list(HistoricalIPEvent.objects.order_by("pk").values_list(*fields))


def rolled_back(func):
    """Run ``func`` and return its result and the resulting table state, then undo its changes."""
    with transaction.atomic():
        result = func()
        state = table_state()
        transaction.set_rollback(True)
    return result, state


def upgrade_rest_to_latest():
    """Apply the fingerprint steps after 0010 (0013 v4) to the current database, as an upgrade would."""
    migration_0013.forwards(apps, type("SchemaEditor", (), {"connection": connection})())


def live_fingerprint(event):
    return fingerprint(
        event.source_id, {**{f: getattr(event, f) for f in FINGERPRINT_FIELDS}, "undated": event.undated}
    )


class FingerprintMigrationTests(TestCase):
    def setUp(self):
        self.source = make_source(source_timezone="UTC")
        self.job = ImportJob.objects.create(source=self.source, status="completed")

    def legacy_event(self, fingerprint, **fields):
        defaults = {
            "ip_address": "203.0.113.7",
            "timestamp": datetime(2025, 1, 1, 10, 0, tzinfo=UTC),
            "event_type": "created",
            "hostname": "web1",
        }
        return HistoricalIPEvent.objects.create(
            source=self.source, import_job=self.job, fingerprint=fingerprint, **{**defaults, **fields}
        )

    def test_latest_frozen_algorithm_matches_live(self):
        event = self.legacy_event(
            "x", vrf_name="VRF-B", mac_address="00:00:5e:00:53:07", undated=True, prefix_length=24,
            source_scope_identifier="internal", tenant_name="Tenant A", site="IST-1",
        )
        self.assertEqual(fingerprints.fingerprint_v4(self.source.pk, event), live_fingerprint(event))
        self.assertEqual(set(fingerprints.V4_FIELDS), set(FINGERPRINT_FIELDS))

    def test_v2_recompute_dedupes_and_skips_native(self):
        keeper = self.legacy_event("legacy-1")
        self.legacy_event("legacy-2")  # same fields, different legacy hash: a duplicate all along
        other_vrf = self.legacy_event("legacy-3", vrf_name="VRF-B")
        ip_change("203.0.113.7/24")
        native = HistoricalIPEvent.objects.get(fingerprint__startswith="netbox-oc-")

        changed, removed = fingerprints.recompute(apps, fingerprints.fingerprint_v2)

        self.assertEqual((changed, removed), (2, 1))
        self.assertEqual(
            set(HistoricalIPEvent.objects.values_list("pk", flat=True)), {keeper.pk, other_vrf.pk, native.pk}
        )
        for event in HistoricalIPEvent.objects.filter(pk__in=(keeper.pk, other_vrf.pk)):
            self.assertEqual(event.fingerprint, fingerprints.fingerprint_v2(self.source.slug, event))
        native_after = HistoricalIPEvent.objects.get(pk=native.pk)
        self.assertEqual(native_after.fingerprint, native.fingerprint)

    def test_0010_flags_undated_rows_and_makes_reimport_idempotent(self):
        data = (
            b"ip,timestamp,event_type,hostname\n"
            b"203.0.113.8,2025-01-01 10:00,create,web1\n"
            b"203.0.113.9,,create,web2\n"
        )
        _, job = run_import(self.source, build_importer(self.source, data))
        # State left by 1.0.0: no undated flag and fingerprints from an older algorithm.
        for event in HistoricalIPEvent.objects.filter(import_job=job):
            HistoricalIPEvent.objects.filter(pk=event.pk).update(undated=False, fingerprint=f"pre-upgrade-{event.pk}")

        migration_0010.forwards(apps, None)
        upgrade_rest_to_latest()  # 0013: the live importer computes v4

        flags = dict(HistoricalIPEvent.objects.filter(import_job=job).values_list("ip_address", "undated"))
        self.assertEqual(flags, {"203.0.113.8": False, "203.0.113.9": True})
        result, _ = run_import(self.source, build_importer(self.source, data))
        self.assertEqual((result.created, result.duplicates), (0, 2))

    def test_0010_rewrites_infoblox_record_ids(self):
        source = make_source("nios", "infoblox")
        data = (FIXTURES / "infoblox_nios.csv").read_bytes()
        _, job = run_import(source, build_importer(source, data))
        for i, event in enumerate(HistoricalIPEvent.objects.filter(import_job=job)):
            HistoricalIPEvent.objects.filter(pk=event.pk).update(
                source_record_id=f"{event.source_event_type}:{i + 2}:0", undated=False, fingerprint=f"old-{i}"
            )

        migration_0010.forwards(apps, None)
        upgrade_rest_to_latest()  # 0013: the live importer computes v4

        ids = set(HistoricalIPEvent.objects.filter(import_job=job).values_list("source_record_id", flat=True))
        self.assertIn("hostrecord:192.0.2.40:device-01.example.com", ids)
        self.assertTrue(all(HistoricalIPEvent.objects.filter(import_job=job).values_list("undated", flat=True)))
        self.assertEqual(run_import(source, build_importer(source, b"\n" + data))[0].created, 0)


class BoundedRecomputeTests(TestCase):
    """The memory-bounded drivers leave the database exactly as the 1.1.1 drivers did."""

    def setUp(self):
        self.seeded = seed_legacy_events(ImportSource, ImportJob, HistoricalIPEvent)

    def test_recompute_matches_1_1_1_driver(self):
        for algorithm in (fingerprints.fingerprint_v2, fingerprints.fingerprint_v3):
            for batch_size in (1, 2, 3, 2000):
                with self.subTest(algorithm=algorithm.__name__, batch_size=batch_size):
                    expected = rolled_back(lambda: baseline_recompute(apps, algorithm, batch_size))  # noqa: B023
                    actual = rolled_back(lambda: fingerprints.recompute(apps, algorithm, batch_size))  # noqa: B023
                    self.assertEqual(actual, expected)
                    self.assertGreater(expected[0][1], 0)  # the fixture does contain duplicates

    def test_0010_matches_1_1_1_migration(self):
        expected = rolled_back(lambda: baseline_0010_forwards(apps, None))
        for batch_size in (1, 3, 2000):
            with self.subTest(batch_size=batch_size), mock.patch.object(migration_0010, "BATCH_SIZE", batch_size):
                self.assertEqual(rolled_back(lambda: migration_0010.forwards(apps, None)), expected)

    def test_upgrade_sequence_matches_1_1_1_and_keeps_import_jobs(self):
        """1.0 -> 1.1 runs 0009 (v2) and then 0010 (v3) on the same rows."""

        def upgrade(recompute, forwards_0010):
            recompute(apps, fingerprints.fingerprint_v2)
            forwards_0010(apps, None)

        seeded_jobs = dict(HistoricalIPEvent.objects.values_list("pk", "import_job_id"))
        expected = rolled_back(lambda: upgrade(baseline_recompute, baseline_0010_forwards))
        actual = rolled_back(lambda: upgrade(fingerprints.recompute, migration_0010.forwards))
        self.assertEqual(actual, expected)
        self.assertLess(len(actual[1]), self.seeded)
        job_index = [f.attname for f in HistoricalIPEvent._meta.concrete_fields].index("import_job_id")
        self.assertEqual({row[0]: row[job_index] for row in actual[1]},
                         {row[0]: seeded_jobs[row[0]] for row in actual[1]})

    def test_recompute_never_loads_raw_data_and_queries_scale_with_batches(self):
        table = HistoricalIPEvent._meta.db_table
        selected = HistoricalIPEvent.objects.exclude(source__source_type="netbox").exclude(
            fingerprint__startswith=fingerprints.NATIVE_PREFIX
        ).count()
        with CaptureQueriesContext(connection) as queries:
            fingerprints.recompute(apps, fingerprints.fingerprint_v3, batch_size=4)
        reads = [q["sql"] for q in queries if q["sql"].startswith("SELECT") and f'FROM "{table}"' in q["sql"]]
        scans = [sql for sql in reads if "LIMIT" in sql]
        self.assertTrue(scans)
        self.assertFalse([sql for sql in scans if "raw_data" in sql])
        self.assertLessEqual(len(scans), -(-selected // 4) + 1)  # one read per batch, none per row
        # The only full-row reads are Django's delete collector loading one batch of duplicates (as in 1.1.1).
        for sql in set(reads) - set(scans):
            self.assertRegex(sql, r'WHERE "[a-z_]+"\."id" IN \(\d+(, \d+){0,3}\)$')

    def test_recompute_is_a_no_op_on_migrated_data(self):
        fingerprints.recompute(apps, fingerprints.fingerprint_v3)
        before = table_state()
        self.assertEqual(fingerprints.recompute(apps, fingerprints.fingerprint_v3), (0, 0))  # same transaction
        self.assertEqual(table_state(), before)

    def test_scratch_table_never_touches_a_permanent_table_of_the_same_name(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE public.nih_fingerprint_recompute (marker integer)")
            cursor.execute("INSERT INTO public.nih_fingerprint_recompute VALUES (42)")
        fingerprints.recompute(apps, fingerprints.fingerprint_v3)
        with connection.cursor() as cursor:
            cursor.execute("SELECT marker FROM public.nih_fingerprint_recompute")
            self.assertEqual(cursor.fetchall(), [(42,)])

    def test_failure_leaves_no_partial_result(self):
        before = table_state()
        expected = rolled_back(lambda: baseline_recompute(apps, fingerprints.fingerprint_v3))[0]
        calls = itertools.count()

        def failing(slug, event):
            if next(calls) == 5:
                raise RuntimeError("boom")
            return fingerprints.fingerprint_v3(slug, event)

        with self.assertRaises(RuntimeError):
            fingerprints.recompute(apps, failing, batch_size=2)
        self.assertEqual(table_state(), before)
        # The scratch table went with the failed savepoint: a retry in the same transaction works.
        self.assertEqual(fingerprints.recompute(apps, fingerprints.fingerprint_v3), expected)

    def test_recompute_can_target_selected_sources(self):
        """Hook for recomputing legacy NetBox export sources (D2): only the selected rows change."""
        before = {row[0]: row for row in table_state()}
        export_pks = sorted(HistoricalIPEvent.objects.filter(source__slug="old-export").values_list("pk", flat=True))

        result = fingerprints.recompute(
            apps, fingerprints.fingerprint_v3,
            events=lambda manager: manager.filter(source__slug__in=("old-export", "netbox")),
        )

        self.assertEqual(result, (1, 1))  # the two identical export rows: the older is kept and rehashed
        after = {row[0]: row for row in table_state()}
        self.assertEqual(set(before) - set(after), {export_pks[1]})
        self.assertEqual({pk: row for pk, row in after.items() if pk != export_pks[0]},
                         {pk: row for pk, row in before.items() if pk in after and pk != export_pks[0]})
        kept = HistoricalIPEvent.objects.get(pk=export_pks[0])
        self.assertEqual(kept.fingerprint, fingerprints.fingerprint_v3("old-export", kept))


class UpgradePathTests(TestCase):
    """Migrate a 1.0.x database (state 0008) to the latest state through the real migration graph."""

    def test_upgrade_from_1_0_matches_1_1_1_and_is_not_repeated(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes(APP)
        executor.migrate([RELEASE_1_0])
        old_apps = MigrationExecutor(connection).loader.project_state([RELEASE_1_0]).apps
        seeded = seed_legacy_events(
            *(old_apps.get_model(APP, name) for name in ("ImportSource", "ImportJob", "HistoricalIPEvent"))
        )
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")  # no pending FK checks before ALTER TABLE

        run_python_0010 = next(op for op in migration_0010.Migration.operations if hasattr(op, "code"))
        with (
            transaction.atomic(),
            mock.patch.object(migration_0009, "recompute", baseline_recompute),
            mock.patch.object(run_python_0010, "code", baseline_0010_forwards),
        ):
            MigrationExecutor(connection).migrate(latest)
            expected = table_state()
            transaction.set_rollback(True)

        MigrationExecutor(connection).migrate(latest)

        self.assertEqual(table_state(), expected)
        self.assertLess(len(expected), seeded)
        self.assertEqual(HistoricalIPEvent.objects.filter(fingerprint__startswith="netbox-oc-").count(), 2)
        self.assertEqual(ImportSource.objects.get(slug="old-export").source_type, "netbox_export")
        # Already migrated: nothing is planned, so the fingerprint steps never run again.
        self.assertEqual(MigrationExecutor(connection).migration_plan(latest), [])


migration_0013 = importlib.import_module("netbox_ip_history.migrations.0013_fingerprint_v4")
M0012 = (APP, "0012_importsource_date_order")
M0013 = (APP, "0013_fingerprint_v4")


def recompute_v4(**kwargs):
    report = {}
    result = fingerprints.recompute(
        apps, fingerprints.fingerprint_v4, events=migration_0013.every_imported_event,
        fields=(*fingerprints.V4_FIELDS, "undated"), source_key="pk", duplicates="exact", report=report, **kwargs,
    )
    return result, report


def content(event, names=None):
    """Every stored column except the fingerprint (of the event's own model state), or only ``names``."""
    return {f.attname: getattr(event, f.attname) for f in type(event)._meta.concrete_fields
            if f.name != "fingerprint" and (names is None or f.attname in names)}


class FingerprintV4RecomputeTests(TestCase):
    """recompute(duplicates="exact"): only exact duplicates within one import job are removed."""

    def setUp(self):
        self.source = make_source("nios-v4", source_type="infoblox", source_timezone="UTC")
        self.job = ImportJob.objects.create(source=self.source, status="completed")
        self.job2 = ImportJob.objects.create(source=self.source, status="completed")
        self.serial = itertools.count()

    def event(self, job="default", **fields):
        values = {
            "ip_address": "192.0.2.40", "timestamp": T0, "event_type": "imported", "hostname": "host-01",
            "source_record_id": "hostrecord:192.0.2.40:host-01", "source_scope_identifier": "internal",
            "raw_data": {"view": fields.get("source_scope_identifier", "internal")},
        }
        return HistoricalIPEvent.objects.create(
            source=self.source, import_job=self.job if job == "default" else job,
            fingerprint=f"old-{next(self.serial)}", **{**values, **fields},
        )

    def test_exact_duplicates_go_and_every_other_collision_survives(self):
        keeper = self.event()
        exact = self.event()  # identical except pk/created/fingerprint, same job: removed
        other_view = self.event(source_scope_identifier="external")  # D4: a different record under v4
        other_tenant = self.event(tenant_name="Tenant B")
        other_prefix = self.event(prefix_length=24)
        near_miss = self.event(device_name="dev-01")  # same v4 identity, an unhashed column differs
        other_job = self.event(job=self.job2)  # exact copy, but another job's rollback owns it
        no_job = self.event(job=None)  # no provenance: not the same job either
        ip_change("192.0.2.40/24")
        native = HistoricalIPEvent.objects.get(fingerprint__startswith="netbox-oc-")
        before = {e.pk: content(e) for e in HistoricalIPEvent.objects.all()}

        (changed, removed), report = recompute_v4(batch_size=3)

        self.assertEqual((changed, removed), (7, 1))
        self.assertEqual(report, {"selected": 8, "changed": 7, "removed": 1, "disambiguated": 3})
        self.assertFalse(HistoricalIPEvent.objects.filter(pk=exact.pk).exists())
        after = {e.pk: e for e in HistoricalIPEvent.objects.all()}
        self.assertEqual({pk: content(e) for pk, e in after.items()}, {pk: before[pk] for pk in after})
        canonical = fingerprints.fingerprint_v4(self.source.pk, keeper)
        self.assertEqual(after[keeper.pk].fingerprint, canonical)
        for event in (other_view, other_tenant, other_prefix):
            self.assertEqual(after[event.pk].fingerprint, fingerprints.fingerprint_v4(self.source.pk, event))
            self.assertNotEqual(after[event.pk].fingerprint, canonical)
        for event in (near_miss, other_job, no_job):  # the SQL disambiguation equals the Python definition
            self.assertEqual(after[event.pk].fingerprint, fingerprints.disambiguated_fingerprint(canonical, event.pk))
        self.assertEqual(after[native.pk].fingerprint, native.fingerprint)
        # Rolling back job2 still removes exactly its own event.
        self.assertEqual(list(HistoricalIPEvent.objects.filter(import_job=self.job2).values_list("pk", flat=True)),
                         [other_job.pk])
        # Deterministic and idempotent: a second run changes nothing.
        self.assertEqual(recompute_v4(), ((0, 0), {"selected": 7, "changed": 0, "removed": 0, "disambiguated": 3}))

    def test_tagged_or_journaled_duplicates_are_kept(self):
        from extras.models import JournalEntry, Tag

        keeper = self.event()
        tagged = self.event()
        journaled = self.event()
        tagged.tags.add(Tag.objects.create(name="keep", slug="keep"))
        JournalEntry.objects.create(assigned_object=journaled, comments="note")

        (_, removed), report = recompute_v4()

        self.assertEqual((removed, report["disambiguated"]), (0, 2))
        self.assertEqual(HistoricalIPEvent.objects.filter(pk__in=[keeper.pk, tagged.pk, journaled.pk]).count(), 3)

    def test_v2_and_v3_defaults_are_unchanged(self):
        """The new keywords default to the 1.1.1 behaviour (slug key, delete every collision)."""
        self.event()
        self.event(device_name="dev-01")  # deleted under the legacy rule, kept under "exact"
        default = rolled_back(lambda: fingerprints.recompute(apps, fingerprints.fingerprint_v3))
        explicit = rolled_back(lambda: fingerprints.recompute(
            apps, fingerprints.fingerprint_v3, source_key="slug", duplicates="delete"))
        baseline = rolled_back(lambda: baseline_recompute(apps, fingerprints.fingerprint_v3))
        self.assertEqual(default, baseline)
        self.assertEqual(explicit, baseline)
        self.assertEqual(default[0], (1, 1))


IMPORT_CSV = (
    b"ip,timestamp,event_type,hostname\n"
    b"198.51.100.7,2026-02-01T10:00:00+00:00,created,web-01\n"
    b"198.51.100.8,2026-02-01T11:00:00+00:00,updated,web-02\n"
)


class FingerprintV4UpgradeTests(TestCase):
    """Upgrade a 1.1.x database (state 0012) through 0013 with the real migration graph."""

    def migrate(self, target):
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")  # no pending FK checks before any ALTER TABLE
        MigrationExecutor(connection).migrate([target])
        return MigrationExecutor(connection).loader.project_state([target]).apps

    def latest(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes(APP)[0]

    def test_upgrade_from_1_1_recomputes_legacy_exports_and_survives_slug_renames(self):
        export_json = (FIXTURES / "netbox_changelog.json").read_bytes()
        csv_source = make_source("before-rename", source_timezone="UTC")
        export = make_source("old-export", source_type="netbox_export", source_timezone="UTC")
        run_import(csv_source, build_importer(csv_source, IMPORT_CSV), data=IMPORT_CSV)
        run_import(export, build_importer(export, export_json, format="json"), data=export_json)
        ip_change("198.51.100.7/24")

        # Back to 1.1.x: the reverse restores slug-keyed v3 fingerprints, as 1.1.x stored them.
        old = self.migrate(M0012)
        Event = old.get_model(APP, "HistoricalIPEvent")
        Job = old.get_model(APP, "ImportJob")
        for event in Event.objects.exclude(fingerprint__startswith="netbox-oc-").select_related("source"):
            self.assertEqual(event.fingerprint, fingerprints.fingerprint_v3(event.source.slug, event))
        # 1.1.x history: the legacy export kept pre-v2 fingerprints (D2) plus an exact legacy duplicate,
        # a 1.1.x re-import duplicated one export event under a second job, and a slug was renamed (D3).
        export_events = list(Event.objects.filter(source_id=export.pk).order_by("pk"))
        for event in export_events:
            Event.objects.filter(pk=event.pk).update(fingerprint=f"legacy-{event.pk}")
        first = export_events[0]
        copy = {f.attname: getattr(first, f.attname) for f in Event._meta.concrete_fields if f.name != "id"}
        legacy_duplicate = Event.objects.create(**{**copy, "fingerprint": "legacy-dup"})
        job2 = Job.objects.create(source_id=export.pk, status="completed")
        reimported = Event.objects.create(**{**copy, "import_job_id": job2.pk, "fingerprint": "v3-reimport"})
        old.get_model(APP, "ImportSource").objects.filter(pk=csv_source.pk).update(slug="after-rename")
        before = {e.pk: content(e) for e in Event.objects.all()}

        with self.assertLogs("netbox_ip_history.migrations", "WARNING") as logs:
            self.migrate(self.latest())

        self.assertIn("1 exact duplicates removed, 1 colliding events kept", logs.output[0])
        after = {e.pk: e for e in HistoricalIPEvent.objects.all()}
        self.assertEqual(set(before) - set(after), {legacy_duplicate.pk})
        self.assertEqual({pk: content(e, before[pk]) for pk, e in after.items()}, {pk: before[pk] for pk in after})
        canonical = fingerprints.fingerprint_v4(export.pk, after[first.pk])
        self.assertEqual(after[first.pk].fingerprint, canonical)
        self.assertEqual(
            after[reimported.pk].fingerprint, fingerprints.disambiguated_fingerprint(canonical, reimported.pk)
        )
        self.assertEqual(after[reimported.pk].import_job_id, job2.pk)
        for event in after.values():
            if not event.fingerprint.startswith("netbox-oc-") and event.pk != reimported.pk:
                self.assertEqual(event.fingerprint, live_fingerprint(event))

        # Re-importing both files after the upgrade (and the slug rename) creates nothing.
        csv_source.refresh_from_db()
        export.refresh_from_db()
        result, _ = run_import(csv_source, build_importer(csv_source, IMPORT_CSV), data=IMPORT_CSV)
        self.assertEqual((result.created, result.duplicates), (0, 2))
        result, _ = run_import(export, build_importer(export, export_json, format="json"), data=export_json)
        self.assertEqual((result.created, result.duplicates), (0, len(export_events)))

        # Rollback path: 0013 reverses and re-applies to exactly the same state.
        state = table_state(exclude=COLUMNS_0015)
        self.migrate(M0012)
        self.migrate(self.latest())
        self.assertEqual(table_state(exclude=COLUMNS_0015), state)

    def test_fresh_install_applies_0013(self):
        executor = MigrationExecutor(connection)
        self.assertIn(M0013, executor.loader.applied_migrations)
        self.assertEqual(executor.migration_plan([self.latest()]), [])


class MigrationReverseTests(TestCase):
    """0013 and 0014 reverse cleanly and re-apply to the same table."""

    def migrate(self, target):
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")  # no pending FK checks before any ALTER TABLE
        MigrationExecutor(connection).migrate([target])
        return MigrationExecutor(connection).loader.project_state([target]).apps

    def latest(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes(APP)[0]

    def event_columns(self):
        with connection.cursor() as cursor:
            description = connection.introspection.get_table_description(cursor, HistoricalIPEvent._meta.db_table)
        return {column.name for column in description}

    def test_0013_reverses_to_v3_slug_fingerprints_and_reapplies_identically(self):
        source = make_source("reverse-csv", source_timezone="UTC")
        run_import(source, build_importer(source, IMPORT_CSV), data=IMPORT_CSV)
        HistoricalIPEvent.objects.create(
            source=source, ip_address="198.51.100.9", event_type="updated", timestamp=T0, hostname="h",
            vrf_name="VRF-R", vrf_rd="65000:7", source_record_id="r9", fingerprint="pending",
        )
        upgrade_rest_to_latest()
        ip_change("198.51.100.7/24")
        state = table_state(exclude=COLUMNS_0015)
        v4 = dict(HistoricalIPEvent.objects.values_list("pk", "fingerprint"))

        old = self.migrate(M0012)

        Event = old.get_model(APP, "HistoricalIPEvent")
        ordinary = list(Event.objects.exclude(fingerprint__startswith="netbox-oc-"))
        self.assertEqual(len(ordinary), 3)
        for event in ordinary:
            self.assertEqual(event.fingerprint, fingerprints.fingerprint_v3("reverse-csv", event))
            self.assertNotEqual(event.fingerprint, v4[event.pk])
        native = Event.objects.get(fingerprint__startswith="netbox-oc-")
        self.assertEqual(native.fingerprint, v4[native.pk])

        self.migrate(self.latest())
        self.assertEqual(table_state(exclude=COLUMNS_0015), state)

    def test_0014_reverses_cleanly_and_reapplies(self):
        from ipam.models import VRF

        vrf = VRF.objects.create(name="VRF-REV", rd="65000:8")
        ip_change("198.51.100.20/24", post={"address": "198.51.100.20/24", "vrf": vrf.pk})
        source = make_source("reverse-0014", source_timezone="UTC")
        HistoricalIPEvent.objects.create(
            source=source, ip_address="198.51.100.21", event_type="updated", timestamp=T0,
            vrf_name="VRF-REV", vrf_rd="65000:8", source_record_id="x", fingerprint="reverse-0014-x",
        )
        native = HistoricalIPEvent.objects.get(fingerprint__startswith="netbox-oc-")
        self.assertEqual((native.vrf_id, native.vrf_name, native.vrf_rd), (vrf.pk, "VRF-REV", "65000:8"))
        text = sorted(HistoricalIPEvent.objects.values_list("pk", "vrf_name", "vrf_rd"))
        state = table_state(exclude=COLUMNS_0015)

        old = self.migrate(M0013)

        self.assertNotIn("vrf_id", self.event_columns())
        Event = old.get_model(APP, "HistoricalIPEvent")
        self.assertEqual(sorted(Event.objects.values_list("pk", "vrf_name", "vrf_rd")), text)

        self.migrate(self.latest())
        self.assertIn("vrf_id", self.event_columns())
        self.assertEqual(table_state(exclude=COLUMNS_0015), state)
