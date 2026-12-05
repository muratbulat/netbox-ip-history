"""
Upgrade-path tests for migrations 0011 (legacy source types) and 0012 (date order).

Each test migrates the test database back to the 1.0.x schema state, seeds it through the
historical models, migrates forward and checks the result. 0009/0010 (fingerprints) are
covered by tests/test_migrations.py and are not repeated here.
"""

from datetime import UTC, datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

APP = "netbox_ip_history"
M0010 = (APP, "0010_snapshot_fingerprint_v3")
M0011 = (APP, "0011_legacy_source_types")
M0012 = (APP, "0012_importsource_date_order")


class MigrationStateMixin:
    """Migrate to an arbitrary node and always return to the latest state afterwards."""

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate([target])
        executor = MigrationExecutor(connection)  # fresh loader: recorder state changed
        return executor.loader.project_state([target]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    @staticmethod
    def column_names(table="netbox_ip_history_importsource"):
        with connection.cursor() as cursor:
            return {c.name for c in connection.introspection.get_table_description(cursor, table)}


class LegacySourceTypeMigrationTests(MigrationStateMixin, TransactionTestCase):
    def seed(self, apps):
        ImportSource = apps.get_model(APP, "ImportSource")
        for slug, source_type in [
            ("netbox", "netbox"),  # the native source: must stay as-is
            ("old-netbox-export", "netbox"),  # external changelog export typed "netbox" by pre-1.0
            ("old-sql", "generic_sql"),  # never implemented
            ("csv", "generic_csv"),
            ("phpipam", "phpipam"),
        ]:
            ImportSource.objects.create(name=slug, slug=slug, source_type=source_type)
        return ImportSource

    def types_after_upgrade(self):
        apps = self.migrate(M0012)
        return dict(apps.get_model(APP, "ImportSource").objects.values_list("slug", "source_type"))

    def test_legacy_types_are_remapped_and_others_untouched(self):
        self.seed(self.migrate(M0010))
        self.assertEqual(
            self.types_after_upgrade(),
            {
                "netbox": "netbox",
                "old-netbox-export": "netbox_export",
                "old-sql": "other",
                "csv": "generic_csv",
                "phpipam": "phpipam",
            },
        )

    def test_events_survive_the_upgrade_unchanged(self):
        apps = self.migrate(M0010)
        ImportSource = self.seed(apps)
        Event = apps.get_model(APP, "HistoricalIPEvent")
        source = ImportSource.objects.get(slug="old-netbox-export")
        when = datetime(2025, 5, 1, 12, 0, tzinfo=UTC)
        Event.objects.create(
            source=source, ip_address="192.0.2.10", timestamp=when, event_type="created", fingerprint="kept-1",
            hostname="host-a",
        )
        Event.objects.create(
            source=source, ip_address="2001:db8::10", timestamp=when, event_type="deleted", fingerprint="kept-2",
        )

        apps = self.migrate(M0012)

        Event = apps.get_model(APP, "HistoricalIPEvent")
        rows = {e.fingerprint: (e.ip_address, e.event_type, e.source.source_type) for e in Event.objects.all()}
        self.assertEqual(
            rows,
            {
                "kept-1": ("192.0.2.10", "created", "netbox_export"),
                "kept-2": ("2001:db8::10", "deleted", "netbox_export"),
            },
        )

    def test_reverse_of_0011_is_a_noop_so_remapped_types_stay(self):
        self.seed(self.migrate(M0010))
        self.migrate(M0011)
        apps = self.migrate(M0010)
        types = dict(apps.get_model(APP, "ImportSource").objects.values_list("slug", "source_type"))
        self.assertEqual(types["old-netbox-export"], "netbox_export")
        self.assertEqual(types["old-sql"], "other")

    def test_reapplying_0011_is_idempotent(self):
        self.seed(self.migrate(M0010))
        first = self.types_after_upgrade()
        self.migrate(M0010)
        self.assertEqual(self.types_after_upgrade(), first)

    def test_native_source_is_not_retyped(self):
        apps = self.migrate(M0010)
        apps.get_model(APP, "ImportSource").objects.create(name="NetBox", slug="netbox", source_type="netbox")
        self.assertEqual(self.types_after_upgrade()["netbox"], "netbox")


class DateOrderMigrationTests(MigrationStateMixin, TransactionTestCase):
    def test_0012_adds_column_defaulting_existing_rows_to_day_first(self):
        apps = self.migrate(M0011)
        self.assertNotIn("date_order", self.column_names())
        apps.get_model(APP, "ImportSource").objects.create(name="old", slug="old", source_type="generic_csv")

        apps = self.migrate(M0012)

        self.assertIn("date_order", self.column_names())
        self.assertEqual(apps.get_model(APP, "ImportSource").objects.get(slug="old").date_order, "dmy")

    def test_0012_reverse_drops_column_and_forward_restores_it(self):
        self.migrate(M0012)
        self.assertIn("date_order", self.column_names())
        self.migrate(M0011)
        self.assertNotIn("date_order", self.column_names())
        self.migrate(M0012)
        self.assertIn("date_order", self.column_names())

    def test_migration_default_matches_model_default(self):
        from netbox_ip_history.choices import DateOrderChoices
        from netbox_ip_history.models import ImportSource

        self.assertEqual(ImportSource._meta.get_field("date_order").default, DateOrderChoices.DAY_FIRST)
        self.assertEqual(DateOrderChoices.DAY_FIRST, "dmy")

    def test_upgrade_from_1_0_x_state_applies_0011_then_0012(self):
        apps = self.migrate(M0010)
        apps.get_model(APP, "ImportSource").objects.create(name="sql", slug="sql", source_type="generic_sql")
        applied = set(MigrationExecutor(connection).loader.applied_migrations)
        self.assertNotIn(M0011, applied)
        self.assertNotIn(M0012, applied)

        self.migrate(M0012)

        executor = MigrationExecutor(connection)
        self.assertTrue({M0011, M0012} <= set(executor.loader.applied_migrations))
        # One linear history that still contains 0012 (later migrations may follow it).
        leaves = executor.loader.graph.leaf_nodes(APP)
        self.assertEqual(len(leaves), 1)
        self.assertIn(M0012, executor.loader.graph.forwards_plan(leaves[0]))
