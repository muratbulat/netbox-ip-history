"""
Benchmark the fingerprint data migrations (0009 v2 recompute + 0010) on synthetic 1.0.x-style events.

Development tool for the isolated environment only; it refuses databases whose name does not start
with "nbih". Run from NetBox's ``netbox/`` directory, e.g. for slot 2:

    source ~/nbih-dev/bin/nbih-env.sh   # with NBIH_SLOT=2
    cd ~/nbih-dev/netbox/netbox
    export DJANGO_SETTINGS_MODULE=netbox.settings PYTHONPATH=.:$NBIH_SRC
    python $NBIH_SRC/tools/bench/bench_fingerprint_migration.py seed --rows 200000
    python $NBIH_SRC/tools/bench/bench_fingerprint_migration.py run --impl baseline [--trace]
    python $NBIH_SRC/tools/bench/bench_fingerprint_migration.py run --impl new [--trace]
    python $NBIH_SRC/tools/bench/bench_fingerprint_migration.py clean

``seed`` commits synthetic events (legacy fingerprints, ``undated`` unset, Infoblox ids with line
numbers, ~2 % duplicates, ~10 % native rows, ~600 B raw_data each). ``run`` executes both steps
in one transaction and rolls it back, so every implementation sees identical rows; run each in a
fresh process. ``baseline`` is the frozen 1.1.1 driver from tests/test_migrations.py.

Output is one JSON line: wall seconds per step, peak RSS growth (Linux VmHWM, reset before the
run) and, with ``--trace``, the tracemalloc peak (slower; take wall times from runs without it),
plus a digest of the resulting rows that must match between implementations.
"""

import argparse
import contextlib
import hashlib
import json
import random
import sys
import time
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

SOURCES = {"bench-csv": "generic_csv", "bench-nios": "infoblox", "bench-other": "other"}


def _kib(field):
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1])
    return 0


def _reset_peak_rss():
    with contextlib.suppress(OSError):
        Path("/proc/self/clear_refs").write_text("5")  # resets VmHWM to the current RSS


def seed(rows, models):
    ImportSource, ImportJob, HistoricalIPEvent = models
    rng = random.Random(4)  # noqa: S311 - deterministic synthetic data, not security relevant
    native = ImportSource.objects.get_or_create(slug="netbox", defaults={"name": "NetBox", "source_type": "netbox"})[0]
    sources = {slug: ImportSource.objects.create(name=slug, slug=slug, source_type=kind)
               for slug, kind in SOURCES.items()}
    jobs = {slug: ImportJob.objects.create(source=source, status="completed") for slug, source in sources.items()}
    start, batch, previous = datetime(2024, 1, 1, tzinfo=UTC), [], None
    for i in range(rows):
        if i % 10 == 9:
            source = native
        elif i % 20 == 0:
            source = sources["bench-nios"]
        else:
            source = sources["bench-csv" if i % 3 else "bench-other"]
        fields = {
            "source": source,
            "import_job": None if source is native else jobs[source.slug],
            "timestamp": start + timedelta(minutes=i),
            "event_type": rng.choice(("created", "updated", "deleted")),
            "ip_address": f"10.{(i >> 16) & 255}.{(i >> 8) & 255}.{i & 255}",
            "hostname": f"host-{i}.example.com",
            "dns_name": f"host-{i}.example.com",
            "owner_name": rng.choice(("ops", "dev", "net")),
            "interface_name": "eth0",
            "mac_address": f"00:00:5e:00:{(i >> 8) & 255:02x}:{i & 255:02x}",
            "vrf_name": rng.choice(("", "", "VRF-A")),
            "status": "active",
            "description": "synthetic benchmark row",
            "source_record_id": f"hostrecord:{i + 2}:0" if source.source_type == "infoblox" else str(i),
            "source_event_type": "hostrecord" if source.source_type == "infoblox" else "",
        }
        if previous is not None and i % 50 == 1 and previous["source"] is source:
            fields = {**previous, "source_record_id": fields["source_record_id"]} if source.source_type == "infoblox" \
                else dict(previous)  # duplicate content under a different legacy fingerprint
        raw = {f"column_{k}": f"value {i} {k} " + "x" * 30 for k in range(12)}
        if i % 3:  # one in three rows had no change time in the file
            raw["timestamp"] = fields["timestamp"].isoformat()
        if source.source_type == "infoblox":
            raw["object"] = "hostrecord"
        fingerprint = f"netbox-oc-bench-{i}" if source is native else f"legacy-{i}"
        batch.append(HistoricalIPEvent(fingerprint=fingerprint, raw_data=raw, **fields))
        previous = fields
        if len(batch) == 5000:
            HistoricalIPEvent.objects.bulk_create(batch)
            batch = []
    HistoricalIPEvent.objects.bulk_create(batch)


def clean(models):
    ImportSource, ImportJob, HistoricalIPEvent = models
    # Raw deletes: only synthetic rows created by seed(); skips the per-row collector and signals.
    for events in (HistoricalIPEvent.objects.filter(source__slug__in=SOURCES),
                   HistoricalIPEvent.objects.filter(fingerprint__startswith="netbox-oc-bench-")):
        events._raw_delete(events.db)
    ImportJob.objects.filter(source__slug__in=SOURCES).delete()
    ImportSource.objects.filter(slug__in=SOURCES).delete()


def digest(HistoricalIPEvent):
    h, count = hashlib.sha256(), 0
    rows = HistoricalIPEvent.objects.order_by("pk").values_list(
        "pk", "fingerprint", "source_record_id", "undated", "import_job_id", "timestamp"
    )
    for row in rows.iterator(chunk_size=5000):
        h.update(repr(row).encode())
        count += 1
    return count, h.hexdigest()[:16]


def run(impl, trace, apps, models):
    from django.db import transaction

    from netbox_ip_history.migrations import _fingerprints as fingerprints

    if impl == "baseline":
        from tests.test_migrations import baseline_0010_forwards as forwards_0010
        from tests.test_migrations import baseline_recompute as recompute
    else:
        import importlib

        forwards_0010 = importlib.import_module("netbox_ip_history.migrations.0010_snapshot_fingerprint_v3").forwards
        recompute = fingerprints.recompute

    HistoricalIPEvent = models[2]
    result = {"impl": impl, "rows_before": HistoricalIPEvent.objects.count()}
    rss_before = _kib("VmRSS")
    _reset_peak_rss()
    if trace:
        tracemalloc.start()
    with transaction.atomic():
        started = time.perf_counter()
        result["0009_changed_removed"] = recompute(apps, fingerprints.fingerprint_v2)
        result["0009_seconds"] = round(time.perf_counter() - started, 2)
        if trace:
            result["0009_tracemalloc_peak_mib"] = round(tracemalloc.get_traced_memory()[1] / 2**20, 1)
            tracemalloc.reset_peak()
        started = time.perf_counter()
        forwards_0010(apps, None)
        result["0010_seconds"] = round(time.perf_counter() - started, 2)
        if trace:
            result["0010_tracemalloc_peak_mib"] = round(tracemalloc.get_traced_memory()[1] / 2**20, 1)
            tracemalloc.stop()
        result["peak_rss_growth_mib"] = round((_kib("VmHWM") - rss_before) / 1024, 1)
        result["rows_after"], result["digest"] = digest(HistoricalIPEvent)
        transaction.set_rollback(True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("seed", "run", "clean"))
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--impl", choices=("baseline", "new"), default="new")
    parser.add_argument("--trace", action="store_true", help="measure the tracemalloc peak (slow)")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repository root: tests/ for the oracle
    import django

    django.setup()
    from django.apps import apps
    from django.db import connection

    if not connection.settings_dict["NAME"].startswith("nbih"):
        sys.exit(f"refusing to run against database {connection.settings_dict['NAME']!r}")
    models = tuple(apps.get_model("netbox_ip_history", m) for m in ("ImportSource", "ImportJob", "HistoricalIPEvent"))
    started = time.perf_counter()
    if args.action == "seed":
        seed(args.rows, models)
        print(json.dumps({"seeded": args.rows, "seconds": round(time.perf_counter() - started, 1)}))
    elif args.action == "clean":
        clean(models)
        print(json.dumps({"cleaned": True}))
    else:
        print(json.dumps(run(args.impl, args.trace, apps, models)))


if __name__ == "__main__":
    main()
