from django.db import migrations, models

from netbox_ip_history.migrations._fingerprints import NATIVE_PREFIX, fingerprint_v3, iter_batches, recompute

BATCH_SIZE = 2000

# Column names any importer has read a change time from, as of this migration (frozen).
TIMESTAMP_COLUMNS = frozenset({
    "timestamp", "time", "date", "datetime", "last_updated", "modified", "created", "cdate", "editdate",
})


def _clean(key):
    return str(key).strip().lower().replace(" ", "_").replace("-", "_")


def _had_timestamp(event):
    raw = event.raw_data if isinstance(event.raw_data, dict) else {}
    columns = set(TIMESTAMP_COLUMNS)
    mapped = (event.source.field_mapping or {}).get("timestamp") if isinstance(event.source.field_mapping, dict) else None
    if mapped:
        columns.add(_clean(mapped))
    return any(_clean(k) in columns and str(v or "").strip() for k, v in raw.items())


def forwards(apps, schema_editor):
    # Processed and written one batch at a time so memory does not grow with the table (1.1.1
    # collected every Infoblox instance, raw_data included, before writing). Each row's result
    # depends only on its own columns that this step never writes, so the outcome is unchanged.
    HistoricalIPEvent = apps.get_model("netbox_ip_history", "HistoricalIPEvent")
    imported = (
        HistoricalIPEvent.objects.exclude(source__source_type="netbox")
        .exclude(fingerprint__startswith=NATIVE_PREFIX)
        .select_related("source")
        .only(
            "source", "raw_data", "source_event_type", "ip_address", "hostname",
            "source__source_type", "source__field_mapping",
        )
    )
    for batch in iter_batches(imported, BATCH_SIZE):
        undated, infoblox = [], []
        for event in batch:
            if event.source.source_type == "infoblox":
                kind = (event.raw_data or {}).get("object") or event.source_event_type
                event.source_record_id = f"{kind}:{event.ip_address}:{event.hostname}"
                infoblox.append(event)
                undated.append(event.pk)
            elif not _had_timestamp(event):
                undated.append(event.pk)
        HistoricalIPEvent.objects.bulk_update(infoblox, ["source_record_id"], batch_size=BATCH_SIZE)
        HistoricalIPEvent.objects.filter(pk__in=undated).update(undated=True)
    recompute(apps, fingerprint_v3, BATCH_SIZE)


class Migration(migrations.Migration):
    """
    Undated rows (no change time in the source) are identified without their import-time
    timestamp, and Infoblox record IDs no longer include CSV line numbers, so re-importing a
    snapshot export is idempotent.
    """

    dependencies = [("netbox_ip_history", "0009_fingerprint_v2")]

    operations = [
        migrations.AddField(
            model_name="historicalipevent",
            name="undated",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
