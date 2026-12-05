from django.core.management.base import BaseCommand, CommandError

from ...services.observe import observe_inventory


class Command(BaseCommand):
    help = (
        "Observe the live IP address inventory: record an 'observed' event (timestamp = now) for every address "
        "whose current state differs from its latest recorded event or that has no history yet, and stamp "
        "last_observed on the owning devices/VMs. Re-running without changes records nothing. Also reconciles "
        "changes NetBox did not log (made outside a request context)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would be recorded; write nothing")
        parser.add_argument("--batch-size", type=int, default=1000, help="Addresses per batch (default 1000)")

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be a positive integer")
        dry_run = options["dry_run"]
        counts = observe_inventory(dry_run=dry_run, batch_size=options["batch_size"])
        verb = "would be recorded" if dry_run else "recorded"
        seeded = "would be seeded" if dry_run else "seeded"
        self.stdout.write(
            f"{counts['observed']} address(es) examined: {counts['created']} observation(s) {verb}, "
            f"{counts['unchanged']} unchanged, {counts['skipped']} skipped (changed while observing); "
            f"{counts['assets_observed']} device/VM owner(s) seen, {counts['assets_seeded']} asset(s) {seeded}."
        )
        if dry_run:
            self.stdout.write("Dry run: nothing was written.")
