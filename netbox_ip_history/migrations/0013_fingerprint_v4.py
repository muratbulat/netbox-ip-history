import logging

from django.db import migrations

from netbox_ip_history.migrations._fingerprints import V4_FIELDS, fingerprint_v3, fingerprint_v4, recompute

BATCH_SIZE = 2000

logger = logging.getLogger("netbox_ip_history.migrations")


def every_imported_event(manager):
    """
    Every event except native captures. Native rows are recognised by their ``netbox-oc-<pk>``
    fingerprint (recompute() always excludes it; native capture has never written anything else),
    not by ``source_type``: legacy external NetBox exports that 0009/0010 skipped while they were
    still typed "netbox" (D2), and CLI imports into the native source, are recomputed too.
    """
    return manager.all()


def _run(apps, schema_editor, label, algorithm, **kwargs):
    report = {}
    recompute(
        apps, algorithm, BATCH_SIZE,
        events=every_imported_event,
        using=schema_editor.connection.alias,
        duplicates="exact",
        report=report,
        **kwargs,
    )
    log = logger.warning if report.get("removed") or report.get("disambiguated") else logger.info
    log(
        f"{label}: "
        "%(selected)d imported events, %(changed)d fingerprints changed, "
        "%(removed)d exact duplicates removed, %(disambiguated)d colliding events kept with a "
        "disambiguated fingerprint.",
        {"selected": 0, "changed": 0, "removed": 0, "disambiguated": 0, **report},
    )
    return report


def forwards(apps, schema_editor):
    return _run(apps, schema_editor, "Fingerprint v4", fingerprint_v4, fields=(*V4_FIELDS, "undated"), source_key="pk")


def backwards(apps, schema_editor):
    # Restore v3 (slug-keyed) fingerprints so 1.1.x code deduplicates re-imports again. Uses the
    # same exact-duplicate rule, so reversing never deletes an event that is not an exact duplicate.
    return _run(apps, schema_editor, "Fingerprint v3 (reverse of 0013)", fingerprint_v3, source_key="slug")


class Migration(migrations.Migration):
    """
    Fingerprint v4: imported events are identified by their source's primary key instead of its
    editable slug (D3), and by prefix length, scope identifier, tenant and site as well (D4).
    Recomputes every imported event, including legacy NetBox-export sources still on pre-v2
    fingerprints (D2). Only exact duplicates within one import job are removed; see
    _fingerprints.recompute(duplicates="exact").

    Reverse recomputes v3 (slug-keyed) fingerprints with the same exact-duplicate rule, so 1.1.x
    code deduplicates again; no event content changes in either direction.
    """

    dependencies = [("netbox_ip_history", "0012_importsource_date_order")]

    operations = [migrations.RunPython(forwards, backwards, elidable=False)]
