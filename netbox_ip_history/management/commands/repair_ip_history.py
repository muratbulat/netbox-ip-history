from django.core.management.base import BaseCommand, CommandError

from ...services import repair

SAMPLES = 10
CREATE_SAMPLE_FIELDS = ("ip_address", "event_type", "owner_name", "interface_name", "counterpart_ip_address")


class Command(BaseCommand):
    help = (
        "Explicit, reversible repair of stored native IP history. Default: dry run inside a READ ONLY transaction "
        "that prints a summary and (with --manifest) writes a manifest plus its SHA-256. --apply applies a "
        "reviewed manifest (requires --sha256); --rollback RUN_ID undoes an apply run; --list shows runs."
    )

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true", help="Apply a reviewed manifest (needs --manifest, --sha256)")
        mode.add_argument("--rollback", type=int, metavar="RUN_ID", help="Roll back an apply run")
        mode.add_argument("--list", action="store_true", help="List repair runs")
        parser.add_argument("--manifest", help="Manifest path (written by the dry run, read by --apply)")
        parser.add_argument("--sha256", help="SHA-256 printed by the dry run; must match the manifest content")
        parser.add_argument(
            "--classes",
            default=",".join(repair.DEFAULT_CLASSES),
            help=f"Comma-separated classes to apply (default and allowed: {','.join(repair.DEFAULT_CLASSES)})",
        )
        parser.add_argument("--batch-size", type=int, default=repair.BATCH_SIZE)
        parser.add_argument("--samples", type=int, default=SAMPLES, help="Sample changes to print in a dry run")

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        try:
            if options["list"]:
                return self.list_runs()
            if options["rollback"] is not None:
                return self.rollback(options["rollback"], options["batch_size"])
            if options["apply"]:
                return self.apply(options)
            return self.dry_run(options)
        except repair.RepairError as exc:
            raise CommandError(str(exc)) from exc

    # Modes -----------------------------------------------------------------------------------------------

    def dry_run(self, options):
        result, content, sha = repair.dry_run(options["manifest"], batch_size=options["batch_size"])
        totals = content["totals"]
        self.stdout.write("Dry run (read-only transaction, nothing was written to the database)")
        self.stdout.write(f"  Native events scanned: {totals['events_scanned']}")
        self.stdout.write("  Events per classification:")
        for name, count in totals["classifications"].items():
            self.stdout.write(f"    {name}: {count}")
        self.stdout.write(f"  Planned changes: {totals['changes']} ({totals['creates']} departure row(s) to create)")
        for name, count in totals["changes_by_class"].items():
            self.stdout.write(f"    {name}: {count}")
        if totals["fields"]:
            self.stdout.write("  Fields changed by applicable changes:")
            for name, count in totals["fields"].items():
                self.stdout.write(f"    {name}: {count}")
        if totals["live_rows_with_differing_derivation"]:
            self.stdout.write(
                f"  Live-recorded rows whose derivation differs (kept as recorded): "
                f"{totals['live_rows_with_differing_derivation']}"
            )
        samples = [c for c in content["changes"] if c["classification"] in repair.DEFAULT_CLASSES]
        samples += [c for c in content["changes"] if c["classification"] not in repair.DEFAULT_CLASSES]
        if samples and options["samples"] > 0:
            self.stdout.write("  Samples:")
            for change in samples[: options["samples"]]:
                self.stdout.write(f"    {change['classification']} {change['action']} {change['fingerprint']}"
                                  f" (event {change['event_pk']})")
                for field, value in change["after"].items():
                    if change["action"] == "update":
                        self.stdout.write(f"      {field}: {change['before'].get(field)!r} -> {value!r}")
                    elif field in CREATE_SAMPLE_FIELDS:
                        self.stdout.write(f"      {field}: {value!r}")
        if options["manifest"]:
            self.stdout.write(f"Manifest written to {options['manifest']}")
        self.stdout.write(f"Manifest SHA-256: {sha}")
        if options["manifest"] and samples:
            self.stdout.write(
                f"Review it, then apply with: repair_ip_history --apply --manifest {options['manifest']} --sha256 {sha}"
            )

    def apply(self, options):
        if not options["manifest"] or not options["sha256"]:
            raise CommandError("--apply requires --manifest PATH and --sha256 HEX (printed by the dry run)")
        classes = tuple(c.strip() for c in options["classes"].split(",") if c.strip())
        not_allowed = sorted(set(classes) - set(repair.DEFAULT_CLASSES))
        if not classes or not_allowed:
            raise CommandError(
                f"Cannot apply class(es) {', '.join(not_allowed) or '(none)'}; allowed: "
                f"{', '.join(repair.DEFAULT_CLASSES)}"
            )
        run = repair.apply_manifest(options["manifest"], options["sha256"], classes, options["batch_size"])
        summary = run.summary
        self.stdout.write(self.style.SUCCESS(
            f"Repair run #{run.pk}: {summary['applied']} applied, {summary['conflicts']} conflict(s) skipped, "
            f"{summary['already_applied']} already applied by an earlier run of this manifest"
        ))
        if summary["conflicts"]:
            self.stdout.write(
                f"Conflict: events changed since planning were skipped; see the changes of run #{run.pk}"
            )
        self.stdout.write(f"Roll back with: repair_ip_history --rollback {run.pk}")

    def rollback(self, run_id, batch_size):
        run = repair.rollback(run_id, batch_size)
        if run is None:
            self.stdout.write(f"Nothing to roll back for run #{run_id}")
            return
        summary = run.summary
        self.stdout.write(self.style.SUCCESS(
            f"Rollback run #{run.pk} of #{run_id}: {summary['restored']} restored, {summary['deleted']} created "
            f"row(s) deleted, {summary['conflicts']} conflict(s)"
        ))
        if summary["conflicts"]:
            self.stdout.write(
                f"Conflict: {summary['conflicts']} event(s) changed after the repair were left as they are"
            )

    def list_runs(self):
        from ...models import HistoryRepairRun

        runs = HistoryRepairRun.objects.order_by("-created", "-pk")
        if not runs.exists():
            self.stdout.write("No repair runs")
            return
        for run in runs:
            summary = run.summary or {}
            counts = ", ".join(
                f"{key}={summary[key]}" for key in ("applied", "conflicts", "already_applied", "restored", "deleted")
                if key in summary
            )
            rollback = f" rollback_of=#{run.rollback_of_id}" if run.rollback_of_id else ""
            self.stdout.write(
                f"#{run.pk} {run.mode} {run.status} {run.created:%Y-%m-%d %H:%M:%S} "
                f"sha={run.manifest_sha256[:12] or '-'}{rollback} {counts}".rstrip()
            )
