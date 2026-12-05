"""Schema of migration 0015: historical identity columns, HistoricalAsset and repair audit models."""

from datetime import UTC, datetime

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.utils import timezone
from netbox.plugins import get_plugin_config

from netbox_ip_history import NetBoxIPHistoryConfig
from netbox_ip_history.choices import (
    EventTypeChoices,
    EvidenceChoices,
    ProvenanceChoices,
    RepairActionChoices,
    RepairClassificationChoices,
    RepairModeChoices,
)
from netbox_ip_history.models import (
    HistoricalAsset,
    HistoricalIPEvent,
    HistoryRepairChange,
    HistoryRepairRun,
)

from .helpers import make_source

APP = "netbox_ip_history"
M0014 = (APP, "0014_event_vrf_identity")
M0015 = (APP, "0015_historical_identity")
T0 = datetime(2025, 1, 1, 10, 0, tzinfo=UTC)
NEW_EVENT_COLUMNS = {
    "evidence",
    "identity_provenance",
    "assigned_object_type",
    "assigned_object_id",
    "owner_object_type",
    "owner_object_id",
    "cluster_name",
    "cluster_id",
    "owner_identifiers",
    "counterpart_ip_address",
}
NEW_TABLES = {"netbox_ip_history_historicalasset", "netbox_ip_history_historyrepairrun",
              "netbox_ip_history_historyrepairchange"}


def make_event(source, **kwargs):
    defaults = {
        "source": source, "ip_address": "192.0.2.10", "event_type": "updated", "timestamp": T0,
        "fingerprint": f"schema-{kwargs.get('ip_address', '192.0.2.10')}-{kwargs.get('event_type', 'updated')}",
    }
    defaults.update(kwargs)
    return HistoricalIPEvent.objects.create(**defaults)


class ChoiceTests(TestCase):
    def test_new_event_types_with_labels_and_colors(self):
        expected = {
            "moved_away": ("Moved to another address", "orange"),
            "moved_here": ("Moved from another address", "teal"),
            "observed": ("Observed in inventory", "gray"),
        }
        labels = dict(EventTypeChoices)
        for value, (label, color) in expected.items():
            self.assertEqual(str(labels[value]), label)
            self.assertEqual(EventTypeChoices.colors[value], color)
        self.assertEqual(
            (EventTypeChoices.MOVED_AWAY, EventTypeChoices.MOVED_HERE, EventTypeChoices.OBSERVED),
            ("moved_away", "moved_here", "observed"),
        )

    def test_existing_event_types_are_unchanged(self):
        values = [value for value, _ in EventTypeChoices]
        for value in ("created", "deleted", "updated", "assigned", "unassigned", "reassigned", "imported",
                      "discovered", "unknown"):
            self.assertIn(value, values)

    def test_evidence_and_provenance_choices(self):
        self.assertEqual(
            {value: str(label) for value, label in EvidenceChoices},
            {"change": "Recorded change", "observed": "Observation", "imported": "Imported"},
        )
        self.assertEqual(
            {value: str(label) for value, label in ProvenanceChoices},
            {
                "recorded": "Recorded at change time",
                "changelog": "Changelog at change time",
                "current": "Current inventory",
                "unknown": "Unknown",
                "source": "Source data",
            },
        )

    def test_repair_choices(self):
        self.assertEqual(
            [value for value, _ in RepairClassificationChoices],
            ["confirmed_correction", "supported_enrichment", "already_correct", "ambiguous",
             "insufficient_evidence", "unrecoverable"],
        )
        self.assertEqual([value for value, _ in RepairModeChoices], ["dry_run", "apply", "rollback"])
        self.assertEqual([value for value, _ in RepairActionChoices], ["update", "create"])


class SettingsTests(TestCase):
    def test_identity_custom_fields_defaults_to_empty_mapping(self):
        self.assertEqual(NetBoxIPHistoryConfig.default_settings["identity_custom_fields"], {})
        self.assertEqual(get_plugin_config(APP, "identity_custom_fields"), {})


class EventIdentityColumnTests(TestCase):
    def test_new_columns_default_to_empty_or_null(self):
        event = make_event(make_source("schema-defaults"))
        event.refresh_from_db()
        self.assertEqual(event.evidence, "")
        self.assertEqual(event.identity_provenance, "")
        self.assertEqual(event.assigned_object_type, "")
        self.assertIsNone(event.assigned_object_id)
        self.assertEqual(event.owner_object_type, "")
        self.assertIsNone(event.owner_object_id)
        self.assertEqual(event.cluster_name, "")
        self.assertIsNone(event.cluster_id)
        self.assertEqual(event.owner_identifiers, {})
        self.assertIsNone(event.counterpart_ip_address)

    def test_identity_values_round_trip(self):
        event = make_event(
            make_source("schema-values"),
            event_type=EventTypeChoices.MOVED_AWAY,
            evidence=EvidenceChoices.CHANGE,
            identity_provenance=ProvenanceChoices.CHANGELOG,
            assigned_object_type="virtualization.vminterface",
            assigned_object_id=2**40,
            owner_object_type="virtualization.virtualmachine",
            owner_object_id=2**40 + 1,
            cluster_name="Cluster A",
            cluster_id=7,
            owner_identifiers={"serial": "SN1", "vcenter_uuid": "4211-abcd"},
            counterpart_ip_address="2001:db8::20",
        )
        event.refresh_from_db()
        self.assertEqual(event.get_event_type_display(), "Moved to another address")
        self.assertEqual(event.get_event_type_color(), "orange")
        self.assertEqual(event.owner_object_id, 2**40 + 1)
        self.assertEqual(event.owner_identifiers["vcenter_uuid"], "4211-abcd")
        self.assertEqual(event.counterpart_ip_address, "2001:db8::20")
        self.assertEqual(
            HistoricalIPEvent.objects.filter(
                owner_object_type="virtualization.virtualmachine", owner_object_id=2**40 + 1
            ).get(),
            event,
        )

    def test_identity_columns_have_no_foreign_keys(self):
        for name in ("assigned_object_id", "owner_object_id", "cluster_id"):
            field = HistoricalIPEvent._meta.get_field(name)
            self.assertFalse(field.is_relation, name)

    def test_indexes_exist(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, HistoricalIPEvent._meta.db_table)
        indexed = {tuple(c["columns"]) for c in constraints.values() if c["index"]}
        self.assertIn(("owner_object_type", "owner_object_id"), indexed)
        self.assertIn(("counterpart_ip_address",), indexed)


class HistoricalAssetTests(TestCase):
    def setUp(self):
        self.source = make_source("schema-assets")

    def test_create_with_defaults(self):
        asset = HistoricalAsset.objects.create(
            source=self.source, object_type="virtualization.virtualmachine", object_id=42, name="vm-a"
        )
        asset.refresh_from_db()
        # A present asset's name is a current detail: neutral str() (security review R2-M1); deleted keeps it.
        self.assertEqual(str(asset), "virtualization.virtualmachine #42")
        self.assertEqual(str(HistoricalAsset(object_type="dcim.device", object_id=1, name="vm-a",
                                             deleted_time=timezone.now())), "vm-a")
        self.assertEqual(asset.names, [])
        self.assertEqual(asset.statuses, [])
        self.assertEqual(asset.identifiers, {})
        for name in ("cluster_name", "site_name", "location_name", "tenant_name", "role_name", "status",
                     "serial", "deleted_by"):
            self.assertEqual(getattr(asset, name), "", name)
        for name in ("cluster_id", "created_time", "deleted_time", "deleted_change_id", "first_seen",
                     "last_seen", "last_observed"):
            self.assertIsNone(getattr(asset, name), name)

    def test_str_falls_back_to_type_and_id(self):
        asset = HistoricalAsset(source=self.source, object_type="dcim.device", object_id=5)
        self.assertEqual(str(asset), "dcim.device #5")

    def test_source_object_is_unique(self):
        HistoricalAsset.objects.create(source=self.source, object_type="dcim.device", object_id=5, name="a")
        other = make_source("schema-assets-other")
        HistoricalAsset.objects.create(source=other, object_type="dcim.device", object_id=5, name="a")
        HistoricalAsset.objects.create(source=self.source, object_type="virtualization.virtualmachine",
                                       object_id=5, name="a")
        with self.assertRaises(IntegrityError), transaction.atomic():
            HistoricalAsset.objects.create(source=self.source, object_type="dcim.device", object_id=5, name="b")

    def test_ordering_by_name_then_pk(self):
        self.assertEqual(tuple(HistoricalAsset._meta.ordering), ("name", "pk"))
        for name in ("b", "a", "a"):
            HistoricalAsset.objects.create(
                source=self.source, object_type="dcim.device", object_id=HistoricalAsset.objects.count() + 1,
                name=name,
            )
        rows = list(HistoricalAsset.objects.values_list("name", "pk"))
        self.assertEqual(rows, sorted(rows))

    def test_lifecycle_values_round_trip(self):
        asset = HistoricalAsset.objects.create(
            source=self.source, object_type="dcim.device", object_id=9, name="new-name",
            names=[{"name": "old-name", "first_seen": "2024-01-01T00:00:00Z", "last_seen": "2024-06-01T00:00:00Z",
                    "evidence": "changelog"}],
            statuses=[{"status": "active", "since": "2024-01-01T00:00:00Z", "change_id": 3}],
            deleted_time=T0, deleted_by="admin", deleted_change_id=99, identifiers={"serial": "SN9"},
        )
        asset.refresh_from_db()
        self.assertEqual(asset.names[0]["name"], "old-name")
        self.assertEqual(asset.deleted_change_id, 99)


class RepairModelTests(TestCase):
    def test_run_and_change_defaults(self):
        run = HistoryRepairRun.objects.create(mode=RepairModeChoices.DRY_RUN)
        self.assertIsNotNone(run.created)
        self.assertIsNone(run.started)
        self.assertIsNone(run.finished)
        self.assertEqual(run.status, "pending")
        self.assertEqual(run.manifest_sha256, "")
        self.assertEqual(run.summary, {})
        self.assertIsNone(run.rollback_of)
        change = HistoryRepairChange.objects.create(
            run=run, action=RepairActionChoices.UPDATE,
            classification=RepairClassificationChoices.CONFIRMED_CORRECTION,
        )
        change.refresh_from_db()
        self.assertEqual((change.before, change.after, change.evidence), ({}, {}, {}))
        self.assertFalse(change.applied)
        self.assertFalse(change.rolled_back)
        self.assertIsNone(change.event)
        self.assertIsNone(change.event_pk)

    def test_event_deletion_keeps_the_change_record(self):
        event = make_event(make_source("schema-repair"))
        run = HistoryRepairRun.objects.create(mode=RepairModeChoices.APPLY)
        change = HistoryRepairChange.objects.create(
            run=run, event=event, event_pk=event.pk, action="update", classification="supported_enrichment",
            before={"owner_name": "x"}, after={"owner_name": "y"},
        )
        event_pk = event.pk
        event.delete()
        change.refresh_from_db()
        self.assertIsNone(change.event_id)
        self.assertEqual(change.event_pk, event_pk)

    def test_rollback_run_links_to_original_and_run_deletion_cascades(self):
        original = HistoryRepairRun.objects.create(mode=RepairModeChoices.APPLY, status="completed")
        rollback = HistoryRepairRun.objects.create(mode=RepairModeChoices.ROLLBACK, rollback_of=original)
        self.assertEqual(list(original.rollbacks.all()), [rollback])
        HistoryRepairChange.objects.create(run=original, action="create", classification="ambiguous")
        original.delete()
        rollback.refresh_from_db()
        self.assertIsNone(rollback.rollback_of)
        self.assertFalse(HistoryRepairChange.objects.exists())


class Migration0015ReverseTests(TestCase):
    """0015 is additive: it reverses to 0014 without touching existing rows and re-applies."""

    def migrate(self, target):
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")  # no pending FK checks before any ALTER TABLE
        MigrationExecutor(connection).migrate([target])
        return MigrationExecutor(connection).loader.project_state([target]).apps

    def event_columns(self):
        with connection.cursor() as cursor:
            description = connection.introspection.get_table_description(cursor, HistoricalIPEvent._meta.db_table)
        return {column.name for column in description}

    def tables(self):
        with connection.cursor() as cursor:
            return set(connection.introspection.table_names(cursor))

    def test_0015_is_in_the_graph_and_applied(self):
        loader = MigrationExecutor(connection).loader
        self.assertIn(M0015, loader.graph.nodes)
        self.assertIn(M0015, loader.applied_migrations)

    def test_0015_reverses_to_0014_and_reapplies_without_touching_rows(self):
        source = make_source("schema-reverse")
        make_event(source, ip_address="192.0.2.30", hostname="h", owner_name="vm-x", vrf_name="V")
        make_event(source, ip_address="192.0.2.31", event_type="deleted", raw_data={"k": [1, 2]})
        columns = ("pk", "fingerprint", "ip_address", "event_type", "hostname", "owner_name", "vrf_name",
                   "raw_data", "timestamp")
        before = sorted(HistoricalIPEvent.objects.values_list(*columns))

        old = self.migrate(M0014)

        self.assertFalse(NEW_EVENT_COLUMNS & self.event_columns())
        self.assertFalse(NEW_TABLES & self.tables())
        Event = old.get_model(APP, "HistoricalIPEvent")
        self.assertEqual(sorted(Event.objects.values_list(*columns)), before)

        self.migrate(M0015)

        self.assertTrue(self.event_columns() >= NEW_EVENT_COLUMNS)
        self.assertTrue(self.tables() >= NEW_TABLES)
        self.assertEqual(sorted(HistoricalIPEvent.objects.values_list(*columns)), before)
        self.assertEqual(
            list(HistoricalIPEvent.objects.values_list("evidence", "owner_object_id", "owner_identifiers")),
            [("", None, {})] * 2,
        )
