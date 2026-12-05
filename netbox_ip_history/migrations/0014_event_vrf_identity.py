"""
Stable VRF identity for native events.

Adds HistoricalIPEvent.vrf (nullable, SET_NULL) and links existing native events to their
NetBox VRF only where it can be resolved unambiguously, in that order:

1. the VRF ID in the event's own ObjectChange payload (raw_data), if that VRF still exists;
2. the VRF of the linked live IP address, if its name equals the recorded VRF name and no other
   VRF has that name (the IP may have moved to a same-named VRF since the event);
3. the recorded VRF name, if exactly one VRF has that name (case-insensitive).

Events whose payload names a VRF ID that no longer exists, or whose name is shared by several
VRFs, stay unlinked. Recorded text (vrf_name, vrf_rd) is never rewritten. The backfill runs
outside a single transaction, in bounded keyset batches, each committed on its own.
"""

import django.db.models.deletion
from django.db import migrations, models, transaction
from django.db.models.fields.json import KT

BATCH_SIZE = 2000


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def backfill_vrf_identity(apps, schema_editor, batch_size=BATCH_SIZE):
    VRF = apps.get_model("ipam", "VRF")
    Event = apps.get_model("netbox_ip_history", "HistoricalIPEvent")
    using = schema_editor.connection.alias if schema_editor is not None else "default"

    vrf_ids = set(VRF.objects.using(using).values_list("pk", flat=True))
    by_name = {}
    for pk, name in VRF.objects.using(using).values_list("pk", "name").iterator():
        by_name.setdefault(name.lower(), []).append(pk)

    pending = (
        Event.objects.using(using)
        .filter(source__source_type="netbox", vrf__isnull=True)
        .exclude(vrf_name="")
        .annotate(
            post_vrf=KT("raw_data__postchange_data__vrf"),
            pre_vrf=KT("raw_data__prechange_data__vrf"),
            post_address=KT("raw_data__postchange_data__address"),
            ip_vrf_id=models.F("related_netbox_ip__vrf_id"),
            ip_vrf_name=models.F("related_netbox_ip__vrf__name"),
        )
        .order_by("pk")
    )
    last_pk = 0
    while True:
        rows = list(
            pending.filter(pk__gt=last_pk).values_list(
                "pk", "vrf_name", "post_vrf", "pre_vrf", "post_address", "ip_vrf_id", "ip_vrf_name"
            )[:batch_size]
        )
        if not rows:
            break
        last_pk = rows[-1][0]
        updates = {}
        for pk, vrf_name, post_vrf, pre_vrf, post_address, ip_vrf_id, ip_vrf_name in rows:
            # describe_change() reads the post-change payload when there is one, else the pre-change one.
            payload_vrf = post_vrf if (post_vrf is not None or post_address is not None) else pre_vrf
            payload_id = _as_int(payload_vrf)
            if payload_id is not None:
                if payload_id in vrf_ids:
                    updates[pk] = payload_id
                continue  # The payload names a deleted VRF: never guess another one.
            candidates = by_name.get(vrf_name.lower(), [])
            if (
                ip_vrf_id is not None
                and (ip_vrf_name or "").lower() == vrf_name.lower()
                and len(candidates) == 1
            ):
                updates[pk] = ip_vrf_id
                continue
            if len(candidates) == 1:
                updates[pk] = candidates[0]
        if updates:
            with transaction.atomic(using=using):
                for vrf_id in set(updates.values()):
                    Event.objects.using(using).filter(
                        pk__in=[pk for pk, value in updates.items() if value == vrf_id]
                    ).update(vrf_id=vrf_id)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("ipam", "0001_initial"),
        ("netbox_ip_history", "0013_fingerprint_v4"),
    ]

    operations = [
        migrations.AddField(
            model_name="historicalipevent",
            name="vrf",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="ipam.vrf",
            ),
        ),
        migrations.RunPython(backfill_vrf_identity, migrations.RunPython.noop, elidable=True),
    ]
