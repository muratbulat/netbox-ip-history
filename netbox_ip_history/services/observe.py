"""
Inventory observation snapshot (OP-09) and reconciliation of uncaptured changes (OP-10).

``observe_inventory()`` compares every live ``ipam.IPAddress`` with the latest native event stored for it and
writes one ``observed`` event when there is none or the comparable state differs. NetBox purges its changelog
after ``CHANGELOG_RETENTION`` and never logs changes made outside a request context (``nbshell``, management
commands, ``QuerySet.update()``), so these observations are the only record of such states.

Rules (OPERATIONAL_DESIGN.md, principles 1, 4 and 5):

* the timestamp is the observation time, never an earlier, fabricated assignment time;
* ``evidence="observed"``, ``identity_provenance="current"`` (names come from the live inventory);
* stored events are never changed: observations are inserted with ``ignore_conflicts`` only;
* the fingerprint ``netbox-obs-<ipaddress pk>-<sha1(state)[:12]>-<previous event pk|0>`` makes a re-run without
  changes a no-op, also when two runs overlap;
* owner details are derived with the same functions native recording uses (``describe_change`` with a live
  ``HistoryResolver`` and ``ObjectLookup``), so an unchanged, recorded state compares equal;
* asset rows (``HistoricalAsset``) are seeded / stamped with ``last_observed`` through bulk operations only,
  which create no change records. Status is the inventory status, never a power state.

Queries per batch are bounded by a constant, whatever the batch size; IPAddresses are read in primary-key
keyset batches of plain values (memory-bounded).
"""

import hashlib
import json
from contextlib import contextmanager

from django.db import connection, transaction
from django.utils import timezone

from ..choices import EventTypeChoices, EvidenceChoices, ProvenanceChoices, SourceTypeChoices
from ..models import NATIVE_SOURCE_SLUG, HistoricalAsset, HistoricalIPEvent, ImportSource
from .history_state import DEVICE, VIRTUAL_MACHINE, HistoryResolver
from .timeline import ObjectLookup, describe_change, native_vrf_identity

__all__ = ("STATE_FIELDS", "comparable_state", "observe_inventory")

#: Event columns whose values make up the observed state of an address.
STATE_FIELDS = (
    "ip_address", "prefix_length", "vrf_id", "vrf_name", "vrf_rd", "status", "dns_name", "tenant_name",
    "owner_type", "owner_name", "owner_object_type", "owner_object_id", "assigned_object_type",
    "assigned_object_id", "interface_name", "cluster_name", "cluster_id", "mac_address", "owner_identifiers",
)
#: State columns describing the owner. A release event (``unassigned``) records the *previous* owner, while the
#: address itself is unowned after it, so these compare as empty for such an event.
_OWNER_FIELDS = (
    "owner_type", "owner_name", "owner_object_type", "owner_object_id", "assigned_object_type",
    "assigned_object_id", "interface_name", "cluster_name", "cluster_id", "mac_address", "owner_identifiers",
)
#: The state columns events recorded before identity capture (0015) carry. A legacy latest event (blank
#: ``evidence``) is compared on these only, so the first observation after upgrading does not flag every
#: address merely because its stored event predates the identity columns.
LEGACY_STATE_FIELDS = (
    "ip_address", "prefix_length", "vrf_id", "vrf_name", "vrf_rd", "status", "dns_name", "tenant_name",
    "owner_type", "owner_name", "interface_name",
)
_INT_FIELDS = frozenset(("prefix_length", "vrf_id", "owner_object_id", "assigned_object_id", "cluster_id"))
#: The address no longer had this state after these events (deleted, or moved to another address/VRF).
_RELEASES = frozenset((EventTypeChoices.DELETED, EventTypeChoices.MOVED_AWAY))
_LATEST_COLUMNS = ("pk", "event_type", "timestamp", "related_netbox_ip_id", "evidence", *STATE_FIELDS)
_IP_COLUMNS = (
    "pk", "address", "vrf_id", "tenant_id", "status", "dns_name", "description", "assigned_object_type_id",
    "assigned_object_id",
)
_ASSET_LABELS = (DEVICE, VIRTUAL_MACHINE)


def _empty_counts() -> dict:
    return {
        "observed": 0,  # live addresses examined
        "unchanged": 0,  # state equals the latest stored event
        "created": 0,  # observed events written (dry run: would be written)
        "skipped": 0,  # an event newer than the observation exists (recorded while observing)
        "assets_seeded": 0,  # asset rows created (dry run: would be created)
        "assets_observed": 0,  # distinct devices / VMs seen as owners
    }


def comparable_state(values: dict, event_type: str = "", fields=STATE_FIELDS) -> tuple:
    """Normalized state tuple of event field values (a dict with STATE_FIELDS keys)."""
    release_owner = event_type == EventTypeChoices.UNASSIGNED
    state = []
    for field in fields:
        value = values.get(field)
        if release_owner and field in _OWNER_FIELDS:
            value = None
        if field == "owner_identifiers":
            value = json.dumps(value or {}, sort_keys=True, default=str)
        elif field in _INT_FIELDS:
            value = value if isinstance(value, int) and not isinstance(value, bool) else None
        else:
            value = str(value or "")
            if field == "mac_address":
                value = value.lower()
        state.append(value)
    return tuple(state)


def _digest(state: tuple) -> str:
    return hashlib.sha1(json.dumps(state, default=str).encode(), usedforsecurity=False).hexdigest()[:12]


class _CurrentResolver(HistoryResolver):
    """
    HistoryResolver answering from the live inventory only (an observation describes the present).

    ``live=True`` already prefers live rows; skipping the ObjectChange queries keeps a batch independent of how
    long the objects' changelogs are.
    """

    def __init__(self, changes):
        super().__init__(changes, live=True)

    def _load_changes(self, wanted, related=False) -> None:
        return None


@contextmanager
def _dry_run_transaction():
    """A transaction that is always rolled back; read-only at the database level when it is the outermost one."""
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
        try:
            yield
        finally:
            transaction.set_rollback(True)


def _native_source(dry_run: bool):
    if dry_run:
        # Never create the source in a dry run; without it there is no stored native event either.
        return ImportSource.objects.filter(slug=NATIVE_SOURCE_SLUG, source_type=SourceTypeChoices.NETBOX).first()
    from ..signals import get_native_source

    return get_native_source()


def observe_inventory(dry_run: bool = False, batch_size: int = 1000) -> dict:
    """
    Record an ``observed`` event for every live IP address whose state is not the latest stored one.

    Returns counts: observed, unchanged, created, skipped, assets_seeded, assets_observed. With ``dry_run`` the
    same counts are computed in a rolled-back (read-only) transaction and nothing is written.
    """
    batch_size = max(int(batch_size), 1)
    counts = _empty_counts()
    if dry_run:
        with _dry_run_transaction():
            _run(counts, batch_size, dry_run=True)
    else:
        _run(counts, batch_size, dry_run=False)
    return counts


def _run(counts: dict, batch_size: int, dry_run: bool) -> None:
    from ipam.models import IPAddress

    source = _native_source(dry_run)
    seen_assets: set[tuple[str, int]] = set()
    last_pk = 0
    while True:
        # Taken before the read: the state read is at least as new as this time. Events recorded at or after
        # it (a change made while observing) make the address skip this run instead of being misdated.
        read_at = timezone.now()
        rows = list(
            IPAddress.objects.filter(pk__gt=last_pk).order_by("pk").values_list(*_IP_COLUMNS)[:batch_size]
        )
        if not rows:
            break
        last_pk = rows[-1][0]
        with transaction.atomic():
            _observe_batch(rows, read_at, source, dry_run, counts, seen_assets)
    counts["assets_observed"] = len(seen_assets)


def _observe_batch(rows, read_at, source, dry_run, counts, seen_assets) -> None:
    payloads = {}
    for pk, address, vrf_id, tenant_id, status, dns_name, description, ct_id, object_id in rows:
        # Shaped like NetBox's change-log payload of an IPAddress, so native interpretation applies unchanged.
        payloads[pk] = {
            "address": str(address),
            "vrf": vrf_id,
            "tenant": tenant_id,
            "status": status,
            "dns_name": dns_name or "",
            "description": description or "",
            "assigned_object_type": ct_id,
            "assigned_object_id": object_id,
        }
    changes = {
        pk: {"action": "create", "time": read_at, "prechange_data": None, "postchange_data": payload,
             "user_name": "", "object_repr": payload["address"]}
        for pk, payload in payloads.items()
    }
    lookup = ObjectLookup(payloads.values(), interfaces=False)
    resolver = _CurrentResolver(changes.values())

    observations = {}
    for pk, change in changes.items():
        fields = describe_change(change, lookup, resolver)
        if fields is None:  # no parsable address (cannot happen for a saved IPAddress)
            continue
        vrf_id, vrf_rd = native_vrf_identity(payloads[pk], lookup)
        fields.update(
            vrf_id=vrf_id,
            vrf_rd=vrf_rd,
            event_type=EventTypeChoices.OBSERVED,
            source_event_type="observe",
            source_username="",
            evidence=EvidenceChoices.OBSERVED,
            identity_provenance=ProvenanceChoices.CURRENT,
            counterpart_ip_address=None,
        )
        observations[pk] = fields
        if fields.get("owner_object_type") in _ASSET_LABELS and fields.get("owner_object_id") is not None:
            seen_assets.add((fields["owner_object_type"], fields["owner_object_id"]))
    counts["observed"] += len(observations)

    latest = _latest_events(source, observations)
    new_events = []
    for pk, fields in observations.items():
        previous = latest.get(pk)
        if previous is not None and previous["timestamp"] >= read_at:
            counts["skipped"] += 1
            continue
        state = comparable_state(fields)
        compared = STATE_FIELDS if previous is None or previous["evidence"] else LEGACY_STATE_FIELDS
        if (
            previous is not None
            and previous["event_type"] not in _RELEASES
            and comparable_state(previous, previous["event_type"], compared)
            == comparable_state(fields, fields=compared)
        ):
            counts["unchanged"] += 1
            continue
        previous_pk = previous["pk"] if previous is not None else 0
        new_events.append(
            HistoricalIPEvent(
                **fields,
                timestamp=read_at,
                source=source,
                fingerprint=f"netbox-obs-{pk}-{_digest(state)}-{previous_pk}",
                related_netbox_ip_id=pk,
                raw_data={"observation": payloads[pk]},
            )
        )

    owners = {
        (fields["owner_object_type"], fields["owner_object_id"])
        for fields in observations.values()
        if fields.get("owner_object_type") in _ASSET_LABELS and fields.get("owner_object_id") is not None
    }
    if dry_run:
        counts["created"] += len(new_events)
        counts["assets_seeded"] += len(owners - _existing_assets(source, owners))
        return
    counts["created"] += _insert_events(new_events, read_at)
    counts["assets_seeded"] += _observe_assets(source, owners, read_at)


def _latest_events(source, observations: dict) -> dict:
    """
    {ipaddress pk: latest native event values} for a batch (two queries at most).

    Linked events (related_netbox_ip) at the address the IP has now; else, for addresses without one, the latest
    unlinked native event at the same address and VRF (e.g. history of a deleted, re-created address).
    """
    if source is None or not observations:
        return {}
    native = HistoricalIPEvent.objects.filter(source=source)
    hosts = {fields["ip_address"] for fields in observations.values()}
    result = {}
    linked = (
        native.filter(related_netbox_ip_id__in=list(observations), ip_address__in=hosts)
        .order_by("related_netbox_ip_id", "ip_address", "-timestamp", "-pk")
        .distinct("related_netbox_ip_id", "ip_address")
        .values(*_LATEST_COLUMNS)
    )
    for values in linked:
        pk = values["related_netbox_ip_id"]
        if observations[pk]["ip_address"] == values["ip_address"]:
            result[pk] = values
    missing = {pk: fields for pk, fields in observations.items() if pk not in result}
    if missing:
        unlinked = (
            native.filter(related_netbox_ip__isnull=True, ip_address__in={f["ip_address"] for f in missing.values()})
            .order_by("ip_address", "vrf_id", "-timestamp", "-pk")
            .distinct("ip_address", "vrf_id")
            .values(*_LATEST_COLUMNS)
        )
        by_scope = {(values["ip_address"], values["vrf_id"]): values for values in unlinked}
        for pk, fields in missing.items():
            if (values := by_scope.get((fields["ip_address"], fields["vrf_id"]))) is not None:
                result[pk] = values
    return result


def _insert_events(events: list, read_at) -> int:
    """Insert-only; returns how many rows this run wrote (a concurrent run's identical row is not counted)."""
    if not events:
        return 0
    from ..signals import index_for_search

    HistoricalIPEvent.objects.bulk_create(events, ignore_conflicts=True)
    written = list(
        HistoricalIPEvent.objects.filter(fingerprint__in=[event.fingerprint for event in events], timestamp=read_at)
        .order_by("pk")
    )
    index_for_search(written, remove_existing=False)
    return len(written)


def _existing_assets(source, owners) -> set:
    if source is None or not owners:
        return set()
    return set(
        HistoricalAsset.objects.filter(
            source=source,
            object_type__in={label for label, _ in owners},
            object_id__in={pk for _, pk in owners},
        ).values_list("object_type", "object_id")
    )


def _observe_assets(source, owners: set, read_at) -> int:
    """Seed missing asset rows and stamp last_observed on every seen one (bulk only: no change records)."""
    if not owners:
        return 0
    missing = owners - _existing_assets(source, owners)
    seeded = 0
    if missing:
        rows = _asset_rows(source, missing, read_at)
        HistoricalAsset.objects.bulk_create(rows, ignore_conflicts=True)
        # Rows a concurrent run inserted first are skipped by ignore_conflicts: count only this run's rows.
        seeded = HistoricalAsset.objects.filter(
            source=source,
            first_seen=read_at,
            object_type__in={row.object_type for row in rows},
            object_id__in={row.object_id for row in rows},
        ).count()
    for label in _ASSET_LABELS:
        if ids := {pk for kind, pk in owners if kind == label}:
            HistoricalAsset.objects.filter(source=source, object_type=label, object_id__in=ids).update(
                last_observed=read_at
            )
    return seeded


def _asset_rows(source, missing: set, read_at) -> list:
    """New HistoricalAsset rows from the live devices / VMs (one query per model)."""
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    from .assets import _identifiers

    seen = read_at.isoformat()
    columns = {
        DEVICE: (Device, {
            "name": "name", "status": "status", "serial": "serial", "asset_tag": "asset_tag",
            "custom_fields": "custom_field_data", "site_name": "site__name", "location_name": "location__name",
            "tenant_name": "tenant__name", "role_name": "role__name",
        }),
        VIRTUAL_MACHINE: (VirtualMachine, {
            "name": "name", "status": "status", "serial": "serial", "custom_fields": "custom_field_data",
            "cluster_id": "cluster_id", "cluster_name": "cluster__name", "site_name": "site__name",
            "tenant_name": "tenant__name", "role_name": "role__name",
        }),
    }
    rows = []
    for label, (model, fields) in columns.items():
        ids = {pk for kind, pk in missing if kind == label}
        if not ids:
            continue
        keys = list(fields)
        for pk, *values in model.objects.filter(pk__in=ids).values_list("pk", *fields.values()):
            data = dict(zip(keys, values, strict=True))
            name, status = data["name"] or "", data["status"] or ""
            rows.append(
                HistoricalAsset(
                    source=source,
                    object_type=label,
                    object_id=pk,
                    name=name,
                    names=[{"name": name, "first_seen": seen, "last_seen": seen, "evidence": EvidenceChoices.OBSERVED}]
                    if name else [],
                    cluster_id=data.get("cluster_id"),
                    cluster_name=data.get("cluster_name") or "",
                    site_name=data.get("site_name") or "",
                    location_name=data.get("location_name") or "",
                    tenant_name=data.get("tenant_name") or "",
                    role_name=data.get("role_name") or "",
                    status=status,  # inventory status, never power state
                    statuses=[{"status": status, "since": seen, "change_id": None}] if status else [],
                    serial=data.get("serial") or "",
                    identifiers=_identifiers(label, data),
                    first_seen=read_at,
                    last_seen=read_at,
                    last_observed=read_at,
                )
            )
    return rows

