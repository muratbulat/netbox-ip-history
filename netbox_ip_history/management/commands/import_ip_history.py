from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from ...importers.base import parse_delimiter
from ...models import ImportSource
from ...services.import_service import build_importer, run_import

CHUNK = 1000


class Command(BaseCommand):
    help = (
        "Import IP history from an export file (--source/--file), or backfill native NetBox history from "
        "core.ObjectChange (--native, pending changes only), or build the device/VM lifecycle store from retained "
        "Device/VirtualMachine ObjectChanges (--assets). Runs synchronously; uses the same service as the "
        "web workflow."
    )

    def add_arguments(self, parser):
        parser.add_argument("--source", help="Slug of the ImportSource to import into")
        parser.add_argument("--file", type=Path, help="Path of the export file")
        parser.add_argument("--format", choices=("csv", "json", "xml"), default="csv")
        parser.add_argument("--delimiter", default=",", help='One character, or "tab" for tab-separated files')
        parser.add_argument("--dry-run", action="store_true", help="Validate and count without saving")
        parser.add_argument(
            "--native",
            action="store_true",
            help="Record ipaddress ObjectChanges not yet stored as native events (recorded events are never changed)",
        )
        parser.add_argument(
            "--assets",
            action="store_true",
            help="Apply every retained Device/VirtualMachine ObjectChange to the asset lifecycle store (idempotent)",
        )

    def handle(self, *args, **options):
        if options["native"] and options["assets"]:
            raise CommandError("Use --native and --assets in separate runs")
        if (options["native"] or options["assets"]) and (options["source"] or options["file"]):
            raise CommandError("--native and --assets take no --source or --file")
        if options["native"]:
            return self.backfill_native(options["dry_run"])
        if options["assets"]:
            return self.backfill_assets(options["dry_run"])
        if not options["source"] or not options["file"]:
            raise CommandError("--source and --file are required (or use --native or --assets)")

        source = ImportSource.objects.filter(slug=options["source"], enabled=True).first()
        if source is None:
            raise CommandError(f"No enabled import source with slug '{options['source']}'")
        try:
            data = options["file"].read_bytes()
        except OSError as exc:
            raise CommandError(str(exc)) from exc

        try:
            delimiter = parse_delimiter(options["delimiter"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        importer = build_importer(source, data, format=options["format"], delimiter=delimiter)
        result, job = run_import(
            source, importer, dry_run=options["dry_run"], filename=options["file"].name, data=data
        )
        label = "Dry run" if job is None else f"Import job #{job.pk}"
        self.stdout.write(
            self.style.SUCCESS(
                f"{label}: {result.total} records, {result.created} new, {result.duplicates} duplicates, "
                f"{result.error_count} errors"
            )
        )
        for error in result.errors[:20]:
            self.stderr.write(f"  row {error['row']}: {error['error']}")

    def backfill_native(self, dry_run):
        """Record only pending ipaddress ObjectChanges; already recorded events are never rewritten."""
        from ...services.timeline import pending_native_changes
        from ...signals import backfill_native_events

        if dry_run:
            pending = pending_native_changes().count()
            self.stdout.write(f"Dry run: {pending} pending ipaddress changes would be recorded")
            return
        recorded = backfill_native_events(batch_size=CHUNK)
        self.stdout.write(
            self.style.SUCCESS(
                f"Recorded {recorded} pending native IP changes (already recorded events are left unchanged)"
            )
        )

    def backfill_assets(self, dry_run):
        """Apply retained Device/VM changes in pk-ordered chunks; replaying already applied changes changes nothing."""
        from ...services.assets import apply_asset_changes, asset_changes

        changes = asset_changes()
        if dry_run:
            self.stdout.write(f"Dry run: {changes.count()} device/VM changes would be applied to the asset store")
            return
        applied, written, last_pk = 0, 0, 0
        # Keyset pagination: each chunk is a bounded query, so memory does not grow with the changelog.
        while batch := list(changes.filter(pk__gt=last_pk)[:CHUNK]):
            written += apply_asset_changes(batch)
            applied += len(batch)
            last_pk = batch[-1].pk
        self.stdout.write(
            self.style.SUCCESS(f"Applied {applied} device/VM changes; {written} asset record updates")
        )
