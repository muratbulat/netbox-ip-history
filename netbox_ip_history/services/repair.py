"""
Explicit, reversible repair of stored native history (Phase 6, OPERATIONAL_DESIGN.md Principle 1).

Ordinary processing never changes a stored event. This module is the only code that does, and only when an
operator runs ``repair_ip_history``:

1. ``plan()`` re-derives every native event (``netbox-oc-<pk>`` / ``netbox-oc-<pk>-from``) whose ObjectChange
   still exists, with the same time-aware derivation as the current backfill (HistoryResolver +
   describe_facts), and classifies it (RepairClassificationChoices). Batches use a constant number of queries.
2. ``dry_run()`` runs the plan inside a READ ONLY transaction (always rolled back) and builds a manifest whose
   ``content`` is hashed (SHA-256 of canonical JSON) so the reviewed plan is exactly what gets applied.
3. ``apply_manifest()`` applies the selected classes of a verified manifest batch by batch, each batch in its
   own transaction; a change is applied only while the event still holds the planned ``before`` values.
   Writes are queryset/bulk operations (no ObjectChange noise); HistoryRepairRun / HistoryRepairChange are the
   audit trail. Re-running the same manifest resumes: changes already applied by it are skipped.
4. ``rollback()`` restores ``before`` where the event still holds ``after`` and deletes rows the run created.

Classification rules (per event; see docs/REPAIR.md):

- live-recorded rows (provenance ``recorded``, or legacy rows written within ``LIVE_WINDOW`` of the change)
  keep every stored value; only blank fields may be filled (``supported_enrichment``) else ``already_correct``.
- backfilled legacy rows (blank provenance) whose owner / interface / event type differ from a ``changelog``
  derivation are ``confirmed_correction`` only when every stored differing name is blank or equals a later or
  current name of that asset (evidence that the 1.1.1 backfill read the current inventory); else ``ambiguous``.
- weak derivations (``current`` / ``unknown``) never replace a value (``insufficient_evidence``); ``current``
  data only fills blanks, and the resolver returns ``current`` only for objects with no recorded change at all.
- an ObjectChange purged from the changelog makes its events ``unrecoverable`` (counted, never changed).
- a legacy address move recorded only at the new address gets its missing ``moved_away`` row (``create``).
"""

import hashlib
import ipaddress
import json
import os
import re
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from ..choices import (
    EventTypeChoices,
    EvidenceChoices,
    ImportStatusChoices,
    ProvenanceChoices,
    RepairActionChoices,
    RepairClassificationChoices,
    RepairModeChoices,
    SourceTypeChoices,
)

__all__ = (
    "DEFAULT_CLASSES", "LIVE_WINDOW", "Plan", "RepairError", "apply_manifest", "build_manifest", "dry_run",
    "load_manifest", "manifest_sha256", "plan", "read_only_transaction", "rollback",
)

C = RepairClassificationChoices
LIVE_WINDOW = timedelta(seconds=120)
BATCH_SIZE = 1000
MANIFEST_FORMAT = "netbox-ip-history-repair-manifest/1"
DEFAULT_CLASSES = (C.CONFIRMED_CORRECTION, C.SUPPORTED_ENRICHMENT)
FINGERPRINT_RE = re.compile(r"^netbox-oc-(\d+)(-from|-prev)?$")
# Created rows: the previous address of a move (-from) and the previous owner of a reassignment (-prev).
DEPARTURE_TYPES = {"-from": EventTypeChoices.MOVED_AWAY, "-prev": EventTypeChoices.UNASSIGNED}
#: Session-level advisory lock key held by an apply or rollback: one repair run at a time per database.
REPAIR_LOCK_KEY = int.from_bytes(hashlib.sha256(b"netbox_ip_history.repair").digest()[:8], "big", signed=True)

# Names the 1.1.1 backfill resolved from the inventory at backfill time.
NAME_FIELDS = ("owner_name", "device_name", "virtual_machine_name", "interface_name")
# Values that depend on the state of related objects (interface, device/VM, cluster, MAC) at change time.
RESOLVED_FIELDS = NAME_FIELDS + (
    "owner_object_type", "owner_object_id", "cluster_name", "cluster_id", "mac_address", "owner_identifiers",
)
# Compared with the derivation. Never: timestamp, ip_address, prefix_length, vrf*, source*, fingerprint,
# raw_data, dns_name, tenant_name, status, description, hostname.
COMPARED_FIELDS = RESOLVED_FIELDS + ("owner_type", "event_type", "assigned_object_type", "assigned_object_id",
                                     "counterpart_ip_address")
# Only ever filled when blank; a differing stored value is left alone (not a conflict).
FILL_ONLY_FIELDS = ("counterpart_ip_address",)
REPAIR_FIELDS = COMPARED_FIELDS + ("evidence", "identity_provenance")
# Fields a created departure row may carry (raw_data and the IP link are rebuilt at apply time).
CREATE_FIELDS = frozenset((
    "ip_address", "prefix_length", "event_type", "source_event_type", "source_username", "vrf_name", "vrf_id",
    "vrf_rd", "tenant_name", "hostname", "dns_name", "description", "status", "timestamp", "source_id",
    "source_record_id", "fingerprint",
) + REPAIR_FIELDS)


# Owner details a departure row only carries when they come from recorded or changelog evidence.
_DEPARTURE_OWNER_FIELDS = (
    "owner_name", "device_name", "virtual_machine_name", "interface_name", "mac_address", "cluster_name",
    "cluster_id", "owner_object_type", "owner_object_id", "owner_identifiers",
)
_BLANK = {"cluster_id": None, "owner_object_id": None, "owner_identifiers": {}}


class RepairError(Exception):
    """An expected, user-facing failure (the command turns it into a CommandError)."""


class _Rollback(Exception):
    pass


# Helpers -----------------------------------------------------------------------------------------------


def _jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _empty(value) -> bool:
    return value in (None, "", {}, [])


def _same_ip(a, b) -> bool:
    try:
        return ipaddress.ip_address(str(a)) == ipaddress.ip_address(str(b))
    except ValueError:
        return False


def canonical_json(content) -> bytes:
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def manifest_sha256(content) -> str:
    return hashlib.sha256(canonical_json(content)).hexdigest()


def _database_name(using=DEFAULT_DB_ALIAS) -> dict:
    """The database a manifest is bound to: name, host and port (a same-named copy elsewhere is refused)."""
    settings = connections[using].settings_dict
    return {
        "name": str(settings.get("NAME") or ""),
        "host": str(settings.get("HOST") or ""),
        "port": str(settings.get("PORT") or ""),
    }


@contextmanager
def read_only_transaction(using=DEFAULT_DB_ALIAS):
    """
    A transaction (or savepoint) in which PostgreSQL refuses every write; always rolled back on exit.

    ``SET TRANSACTION READ ONLY`` is reverted with the (sub)transaction, so the connection is writable again
    afterwards, also when this runs nested inside another transaction.
    """
    connection = connections[using]
    try:
        with transaction.atomic(using=using):
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
            yield
            raise _Rollback
    except _Rollback:
        pass


def _native_events():
    from ..models import HistoricalIPEvent

    return HistoricalIPEvent.objects.filter(
        source__source_type=SourceTypeChoices.NETBOX, fingerprint__regex=r"^netbox-oc-[0-9]+(-from|-prev)?$"
    )


# Evidence from the resolver's loaded changelog ----------------------------------------------------------
# HistoryResolver keeps every loaded change and live row of a batch; read via its public accessors (no queries).


def _changes_of(resolver, model, pk):
    return resolver.changes_of(model, pk)


def _state_change_id(resolver, model, pk, t):
    """Id of the ObjectChange state_at() reads for ``model``/``pk`` at ``t`` (None for live/unknown)."""
    before = after = None
    for change in _changes_of(resolver, model, pk):
        if change.time <= t:
            before = change
        else:
            after = change
            break
    chosen = before or after
    return chosen.pk if chosen else None


def _later_states(resolver, model, pk, t):
    """Payloads of ``model``/``pk`` after ``t``: post-change data of later changes, then the live row."""
    for change in _changes_of(resolver, model, pk):
        if change.time > t:
            if change.postchange_data:
                yield change.postchange_data
            elif change.action == "delete":
                yield {"name": change.object_repr}
    if row := resolver.live_row(model, pk):
        yield row


def _later_names(resolver, model, pk, t) -> set[str]:
    return {str(p.get("name")) for p in _later_states(resolver, model, pk, t) if p.get("name")}


def _later_owner_names(resolver, identity, t) -> set[str]:
    """Names the owner had after ``t``, plus names of any later parent of the interface (an interface move)."""
    names = _later_names(resolver, identity["owner_object_type"], identity["owner_object_id"], t)
    model, pk = identity["assigned_object_type"], identity["assigned_object_id"]
    if link := resolver.parent_of(model):
        key, parent_model = link
        for payload in _later_states(resolver, model, pk, t):
            parent = payload.get(key)
            if isinstance(parent, int) and not isinstance(parent, bool):
                names |= _later_names(resolver, parent_model, parent, t)
                if row := resolver.live_row(parent_model, parent):
                    names.add(str(row.get("name") or ""))
    names.discard("")
    return names


# Planning ----------------------------------------------------------------------------------------------


class Plan:
    """Result of plan(): planned changes (manifest entries) plus counters."""

    def __init__(self):
        self.changes: list[dict] = []
        self.counts: Counter = Counter(dict.fromkeys(C.values(), 0))
        self.fields: Counter = Counter()
        self.scanned = 0
        self.live_conflicts = 0

    def add(self, entry: dict) -> None:
        self.changes.append(entry)
        if entry["classification"] in DEFAULT_CLASSES:
            for field in entry["after"]:
                self.fields[f"{entry['action']}:{field}" if entry["action"] == "create" else field] += 1

    def sorted_changes(self) -> list[dict]:
        return sorted(self.changes, key=lambda c: (c["evidence"]["change_id"], c["fingerprint"], c["action"]))


def plan(batch_size: int = BATCH_SIZE) -> Plan:
    """Classify every native event (keyset batches of ``batch_size``); writes nothing."""
    result, last = Plan(), 0
    queryset = _native_events().order_by("pk")
    while batch := list(queryset.filter(pk__gt=last)[:batch_size]):
        _plan_batch(batch, result)
        last = batch[-1].pk
    return result


def _plan_batch(events, result: Plan) -> None:
    """Classify one batch of events with a constant number of queries."""
    from core.models import ObjectChange

    from ..models import HistoricalIPEvent, HistoryRepairChange
    from .history_state import HistoryResolver
    from .timeline import ObjectLookup, describe_facts, reassignment_departure

    parsed = []
    for event in events:
        match = FINGERPRINT_RE.match(event.fingerprint)
        parsed.append((event, int(match.group(1)), match.group(2) or ""))
    change_ids = {change_id for _, change_id, _ in parsed}
    changes = {
        c.pk: c
        for c in ObjectChange.objects.filter(pk__in=change_ids, changed_object_type__model="ipaddress").order_by("pk")
    }
    lookup = ObjectLookup(
        (p for c in changes.values() for p in (c.prechange_data, c.postchange_data)), interfaces=False
    )
    resolver = HistoryResolver(changes.values())
    wanted = [f"netbox-oc-{pk}{suffix}" for pk in changes for suffix in DEPARTURE_TYPES]
    departures = set(HistoricalIPEvent.objects.filter(fingerprint__in=wanted).values_list("fingerprint", flat=True))
    # A departure row an earlier apply created and someone deleted since is not offered again (OPS-D1);
    # rolling that apply back makes it eligible again.
    departures |= set(
        HistoryRepairChange.objects.filter(
            action=RepairActionChoices.CREATE, applied=True, rolled_back=False, after__fingerprint__in=wanted
        ).values_list("after__fingerprint", flat=True)
    )
    facts = {pk: describe_facts(change, lookup, resolver) for pk, change in changes.items()}
    for pk, change in changes.items():
        if previous := reassignment_departure(change, lookup, resolver):
            facts[pk] = [*facts[pk], previous]
    held = _previous_owner_records(facts)

    for event, change_id, suffix in parsed:
        result.scanned += 1
        change = changes.get(change_id)
        if change is None:
            result.counts[C.UNRECOVERABLE] += 1
            continue
        fact = next((f for f in facts[change_id] if f[0] == suffix), None)
        if (
            suffix == "" and not event.identity_provenance and any(f[0] == "-from" for f in facts[change_id])
            and f"netbox-oc-{change_id}-from" not in departures
        ):
            # Only for legacy arrivals: a departure row deleted after a repair is not offered again.
            departure = next(f for f in facts[change_id] if f[0] == "-from")
            result.add(_departure_entry(event, change, departure, lookup))
            departures.add(f"netbox-oc-{change_id}-from")
        previous = next((f for f in facts[change_id] if f[0] == "-prev"), None)
        if (
            suffix == "" and previous is not None and f"netbox-oc-{change_id}-prev" not in departures
            and previous[3]["provenance"] in (ProvenanceChoices.RECORDED, ProvenanceChoices.CHANGELOG)
            and not held.get(change_id)
        ):
            # Only where the previous owner is proven by the change log and has no record of this address at or
            # before the change: otherwise its holding is already recorded, or the owner is not known.
            result.add(_departure_entry(event, change, previous, lookup))
            departures.add(f"netbox-oc-{change_id}-prev")
        classification, entry = _classify(event, change, fact, resolver, result)
        result.counts[classification] += 1
        if entry is not None:
            result.add(entry)


def _previous_owner_records(facts) -> dict[int, bool]:
    """
    For each reassignment's previous owner: does any native event record it at this address and VRF, at or before
    the change? By identity, or by name for rows still without identity (one query for the batch).
    """
    from core.models import ObjectChange
    from django.db.models import Q

    wanted = {pk: f for pk, items in facts.items() for f in items if f[0] == "-prev"}
    if not wanted:
        return {}
    match = Q()
    for _suffix, fields, _payload, identity in wanted.values():
        match |= Q(ip_address=fields["ip_address"]) & (
            Q(owner_object_type=identity["owner_object_type"], owner_object_id=identity["owner_object_id"])
            | Q(owner_object_id=None, owner_name=fields["owner_name"], owner_type=fields["owner_type"])
        )
    rows = list(
        _native_events().filter(match).exclude(fingerprint__endswith="-prev").values_list(
            "ip_address", "vrf_name", "owner_object_type", "owner_object_id", "owner_name", "timestamp"
        )
    )
    times = dict(ObjectChange.objects.filter(pk__in=list(wanted)).values_list("pk", "time"))
    result = {}
    for pk, (_suffix, fields, _payload, identity) in wanted.items():
        key = (identity["owner_object_type"], identity["owner_object_id"])
        result[pk] = any(
            _same_ip(ip, fields["ip_address"]) and vrf == fields["vrf_name"] and when <= times[pk]
            and ((otype, oid) == key or (oid is None and name == fields["owner_name"]))
            for ip, vrf, otype, oid, name, when in rows
        )
    return result


def _departure_entry(arrival, change, fact, lookup) -> dict:
    """The departure row the repair creates: a move's ``moved_away`` (-from) or a reassignment's previous owner
    (-prev, ``unassigned``)."""
    from .timeline import native_vrf_identity

    suffix, fields, payload, identity = fact
    vrf_id, vrf_rd = native_vrf_identity(payload, lookup)
    fingerprint = f"netbox-oc-{change.pk}{suffix}"
    after = {key: _jsonable(value) for key, value in fields.items()}
    after.update(
        vrf_id=vrf_id, vrf_rd=vrf_rd, timestamp=_jsonable(change.time), source_id=arrival.source_id,
        source_record_id=str(change.pk), fingerprint=fingerprint,
    )
    provenance = identity["provenance"] if identity else ProvenanceChoices.UNKNOWN
    if provenance not in (ProvenanceChoices.RECORDED, ProvenanceChoices.CHANGELOG):
        # The move itself is proven by the ipaddress change; who owned the address is not. Names from the
        # current inventory are no evidence for the past, so the departure row keeps them blank.
        for key in _DEPARTURE_OWNER_FIELDS:
            if key in after:
                after[key] = _BLANK.get(key, "")
        after["identity_provenance"] = ProvenanceChoices.UNKNOWN
    return {
        "event_pk": None,
        "fingerprint": fingerprint,
        "action": RepairActionChoices.CREATE,
        "classification": C.SUPPORTED_ENRICHMENT,
        "before": {},
        "after": dict(sorted(after.items())),
        "evidence": {
            "change_id": change.pk,
            "provenance": identity["provenance"] if identity else ProvenanceChoices.UNKNOWN,
            "arrival_event_pk": arrival.pk,
            "reason": "legacy address move recorded only at the new address" if suffix == "-from"
            else "reassignment recorded only for the new owner; the previous owner has no record of this address",
        },
    }


def _classify(event, change, fact, resolver, result: Plan):
    """(classification, manifest entry or None) for one event."""
    legacy = not event.identity_provenance
    created = event.created
    entry = partial(_entry, event, change, resolver)
    # Unknown creation time: the live window cannot be ruled out, so treat as live (never replace).
    live = event.identity_provenance == ProvenanceChoices.RECORDED or (
        legacy and (created is None or created - change.time <= LIVE_WINDOW)
    )
    entry = partial(entry, live=live, legacy=legacy)
    if fact is None:
        return C.AMBIGUOUS, entry(C.AMBIGUOUS, {}, {}, None,
                                   reason="the change no longer yields a fact for this fingerprint")
    _suffix, fields, _payload, identity = fact
    if identity is None or not fields.get("ip_address"):
        return C.INSUFFICIENT_EVIDENCE, None
    provenance = identity["provenance"]
    if not _same_ip(fields["ip_address"], event.ip_address):
        return C.AMBIGUOUS, entry(C.AMBIGUOUS, {}, {}, identity,
                                   reason="derived address differs from the stored address")

    fills, conflicts = {}, {}
    for field in COMPARED_FIELDS:
        derived, stored = _jsonable(fields.get(field)), _jsonable(getattr(event, field))
        if field == "counterpart_ip_address" and derived and stored and _same_ip(derived, stored):
            continue
        if _empty(derived) or derived == stored:
            continue  # never erase, nothing to do
        if _empty(stored):
            fills[field] = derived
        elif field not in FILL_ONLY_FIELDS:
            conflicts[field] = derived

    weak = provenance in (ProvenanceChoices.CURRENT, ProvenanceChoices.UNKNOWN)
    departure = event.fingerprint.endswith(tuple(DEPARTURE_TYPES))
    if provenance == ProvenanceChoices.UNKNOWN or (departure and weak):
        # Departure rows (as created by _departure_entry) never take owner details from current-inventory
        # evidence: the move is proven by the ipaddress change, the previous owner is not.
        for field in RESOLVED_FIELDS:
            fills.pop(field, None)
    weak_conflict = weak and any(f in RESOLVED_FIELDS or f == "event_type" for f in conflicts)

    if live:
        if conflicts:
            result.live_conflicts += 1
        changes = dict(fills)
        if any(f in conflicts for f in ("owner_name", "interface_name", "owner_type", "owner_object_id")):
            # The derivation describes another owner than the one recorded: its identity is not this row's.
            for field in RESOLVED_FIELDS:
                changes.pop(field, None)
        # Device / VM name columns copy the recorded owner by type (never a derived name beside it).
        final_type = changes.get("owner_type", event.owner_type)
        for field, kind in (("device_name", "device"), ("virtual_machine_name", "virtualmachine")):
            changes.pop(field, None)
            if not getattr(event, field) and event.owner_name and final_type == kind:
                changes[field] = event.owner_name
        name_filled = any(f in changes for f in ("owner_name", "interface_name"))
        # A legacy row without a creation time is only *possibly* live: its names are kept, but whether they
        # were recorded at change time is not known (W3 review S3).
        kept = ProvenanceChoices.UNKNOWN if legacy and created is None else ProvenanceChoices.RECORDED
        _meta(event, changes, kept if not name_filled else provenance)
        if not changes:
            return C.ALREADY_CORRECT, None
        return C.SUPPORTED_ENRICHMENT, entry(C.SUPPORTED_ENRICHMENT, changes, {}, identity,
                                              dropped=sorted(conflicts))

    if weak_conflict or (conflicts and provenance != ProvenanceChoices.CHANGELOG and legacy):
        return C.INSUFFICIENT_EVIDENCE, entry(C.INSUFFICIENT_EVIDENCE, fills, conflicts, identity)
    if conflicts and not legacy:
        return C.AMBIGUOUS, entry(C.AMBIGUOUS, fills, conflicts, identity,
                                   reason="stored value differs from the derivation on a non-legacy row")

    matched = {}
    if conflicts:
        owner_names = _later_owner_names(resolver, identity, change.time)
        interface_names = _later_names(
            resolver, identity["assigned_object_type"], identity["assigned_object_id"], change.time
        )
        unconfirmed = []
        for field in conflicts:
            stored = getattr(event, field)
            names = interface_names if field == "interface_name" else owner_names
            if field in NAME_FIELDS and stored in names:
                matched[field] = stored
            elif field != "event_type":
                unconfirmed.append(field)
        if "event_type" in conflicts:
            derived_type = conflicts["event_type"]
            if (
                derived_type in (EventTypeChoices.MOVED_HERE, EventTypeChoices.MOVED_AWAY)
                or any(f in matched or f in fills for f in ("owner_name", "interface_name"))
            ):
                matched["event_type"] = event.event_type
            else:
                unconfirmed.append("event_type")
        if unconfirmed == ["event_type"] and _same_owner(event, fields) and fills:
            # Only the event label is unproven, and the row already names the very owner the change log derives
            # (same owner and interface names): the blank identity fields belong to that owner. Fill them and keep
            # the stored event type, which stays as recorded.
            _meta(event, fills, _backfill_provenance(event, fills, fields, provenance))
            return C.SUPPORTED_ENRICHMENT, entry(C.SUPPORTED_ENRICHMENT, fills, {}, identity,
                                                  dropped=["event_type"])
        if unconfirmed:
            return C.AMBIGUOUS, entry(C.AMBIGUOUS, fills, conflicts, identity,
                                       reason=f"no evidence the stored {', '.join(sorted(unconfirmed))} came from "
                                              "the later inventory")

    changes = {**fills, **conflicts}
    _meta(event, changes, _backfill_provenance(event, changes, fields, provenance))
    if not changes:
        return C.ALREADY_CORRECT, None
    # A backfilled row whose owner or event type was lost or replaced by the 1.1.1 backfill is a correction.
    corrected = conflicts or (legacy and any(f in fills for f in ("owner_name", "event_type")))
    classification = C.CONFIRMED_CORRECTION if corrected else C.SUPPORTED_ENRICHMENT
    return classification, entry(classification, changes, {}, identity,
                                  matched=matched)


def _same_owner(event, fields) -> bool:
    """The stored row names the derived owner: equal, non-empty owner name and equal interface name."""
    return bool(event.owner_name) and all(
        _jsonable(getattr(event, f)) == _jsonable(fields.get(f) or "") for f in ("owner_name", "interface_name")
    )


def _backfill_provenance(event, changes, fields, provenance) -> str:
    """Provenance of a backfilled row's names once ``changes`` are applied."""
    names_match = all(
        _jsonable(changes.get(f, getattr(event, f))) == _jsonable(fields.get(f) or "")
        for f in ("owner_name", "interface_name")
    )
    if names_match:
        return provenance
    # The 1.1.1 backfill read names from the inventory as it was then.
    if event.owner_name or event.interface_name:
        return ProvenanceChoices.CURRENT
    return ProvenanceChoices.UNKNOWN


def _meta(event, changes, provenance) -> None:
    if not event.evidence:
        changes["evidence"] = EvidenceChoices.CHANGE
    if not event.identity_provenance:
        changes["identity_provenance"] = provenance


def _entry(event, change, resolver, classification, changes, proposed, identity, *, live, legacy, **extra) -> dict:
    after = {**changes, **proposed}
    evidence = {
        "change_id": change.pk,
        "provenance": identity["provenance"] if identity else ProvenanceChoices.UNKNOWN,
        "recorded_live": live,
        "legacy": legacy,
    }
    if identity:
        t = change.time
        resolver_ids = {
            "interface_change_id": (identity["assigned_object_type"], identity["assigned_object_id"]),
            "owner_change_id": (identity["owner_object_type"], identity["owner_object_id"]),
        }
        for key, (model, pk) in resolver_ids.items():
            if (cid := _state_change_id(resolver, model, pk, t)) is not None:
                evidence[key] = cid
    for key, value in extra.items():
        if value:
            evidence[key] = value
    return {
        "event_pk": event.pk,
        "fingerprint": event.fingerprint,
        "action": RepairActionChoices.UPDATE,
        "classification": classification,
        "before": {f: _jsonable(getattr(event, f)) for f in sorted(after)},
        "after": dict(sorted(after.items())),
        "evidence": evidence,
    }


# Manifest ----------------------------------------------------------------------------------------------


def build_manifest(result: Plan, batch_size: int = BATCH_SIZE, using=DEFAULT_DB_ALIAS) -> dict:
    """
    The hashed manifest content: deterministic for an unchanged database (no timestamps inside).

    Holds only event facts the repair may write (never raw_data, other custom fields or settings).
    """
    from .. import __version__

    changes = result.sorted_changes()
    return {
        "format": MANIFEST_FORMAT,
        "plugin_version": __version__,
        "database": _database_name(using),
        "batch_size": batch_size,
        "totals": {
            "events_scanned": result.scanned,
            "classifications": dict(sorted(result.counts.items())),
            "changes": len(changes),
            "changes_by_class": dict(sorted(Counter(c["classification"] for c in changes).items())),
            "creates": sum(1 for c in changes if c["action"] == RepairActionChoices.CREATE),
            "fields": dict(sorted(result.fields.items())),
            "live_rows_with_differing_derivation": result.live_conflicts,
        },
        "changes": changes,
    }


def dry_run(manifest_path=None, batch_size: int = BATCH_SIZE, using=DEFAULT_DB_ALIAS):
    """Plan inside a READ ONLY transaction; optionally write the manifest. Returns (plan, content, sha)."""
    with read_only_transaction(using):
        result = plan(batch_size)
        content = build_manifest(result, batch_size, using)
    sha = manifest_sha256(content)
    if manifest_path:
        document = {
            "format": MANIFEST_FORMAT,
            "generated": timezone.now().isoformat(),  # not hashed
            "content_sha256": sha,  # informational; apply recomputes it from "content"
            "content": content,
        }
        try:
            _write_private(manifest_path, json.dumps(document, sort_keys=True, indent=1, ensure_ascii=False) + "\n")
        except OSError as exc:
            raise RepairError(f"Cannot write manifest {manifest_path}: {exc}") from exc
    return result, content, sha


def _write_private(path, text: str) -> None:
    """Write ``text`` readable by the owner only (0600): manifests hold inventory names and identifiers."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)  # also for an existing file created with another mode
        handle.write(text)


def load_manifest(path) -> tuple[dict, str]:
    """(content, recomputed SHA-256) of a manifest file; RepairError if unreadable or malformed."""
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise RepairError(f"Cannot read manifest {path}: {exc}") from exc
    content = document.get("content") if isinstance(document, dict) else None
    if not isinstance(content, dict) or content.get("format") != MANIFEST_FORMAT:
        raise RepairError(f"{path} is not a {MANIFEST_FORMAT} manifest")
    if not isinstance(content.get("changes"), list):
        raise RepairError(f"{path} has no change list")
    return content, manifest_sha256(content)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _validate_change(entry) -> None:
    """Defense in depth: a hashed manifest may still only touch repair fields or create departure rows."""
    if not isinstance(entry, dict) or not isinstance(entry.get("after"), dict) or not isinstance(
        entry.get("before"), dict
    ):
        raise RepairError("Malformed manifest entry")
    action = entry.get("action")
    if action == RepairActionChoices.UPDATE:
        if _int(entry.get("event_pk")) is None or not entry["after"] or not set(entry["after"]) <= set(REPAIR_FIELDS):
            raise RepairError(f"Manifest update for event {entry.get('event_pk')} changes fields outside the repair")
        if set(entry["before"]) != set(entry["after"]):
            raise RepairError(f"Manifest update for event {entry.get('event_pk')} has mismatched before/after")
    elif action == RepairActionChoices.CREATE:
        after = entry["after"]
        match = FINGERPRINT_RE.match(str(after.get("fingerprint") or ""))
        if (
            not match or not match.group(2) or after.get("source_record_id") != match.group(1)
            or after.get("event_type") != DEPARTURE_TYPES[match.group(2)] or not set(after) <= CREATE_FIELDS
            or entry.get("fingerprint") != after.get("fingerprint")
        ):
            raise RepairError(f"Manifest create {entry.get('fingerprint')} is not a departure row of a native change")
    else:
        raise RepairError(f"Unknown manifest action {action!r}")


def _key(action, event_pk, after):
    if action == RepairActionChoices.CREATE:
        return action, (after or {}).get("fingerprint")
    return action, event_pk


def _applied_keys(sha: str) -> set:
    """Changes of this manifest applied by earlier runs and not rolled back."""
    from ..models import HistoryRepairChange

    rows = HistoryRepairChange.objects.filter(
        run__mode=RepairModeChoices.APPLY, run__manifest_sha256=sha, applied=True, rolled_back=False
    ).values_list("action", "event_pk", "after")
    return {_key(action, event_pk, after) for action, event_pk, after in rows}


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _finish(run, status, counters, **extra):
    run.status = status
    run.finished = timezone.now()
    run.summary = {**run.summary, **dict(counters), **extra}
    run.save(update_fields=("status", "finished", "summary"))


def _current(event, fields) -> dict:
    return {f: _jsonable(getattr(event, f)) for f in fields}


def _equal(current: dict, expected: dict) -> bool:
    for field, value in expected.items():
        have = current.get(field)
        if field in ("counterpart_ip_address", "ip_address") and have and value:
            if not _same_ip(have, value):
                return False
        elif have != value:
            return False
    return True


# Apply -------------------------------------------------------------------------------------------------


@contextmanager
def _exclusive(using):
    """Hold the repair lock for one apply or rollback; refuse when another run holds it (OPS-D2)."""
    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [REPAIR_LOCK_KEY])
        if not cursor.fetchone()[0]:
            raise RepairError(
                "Another repair apply or rollback is running on this database; run again when it has finished"
            )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [REPAIR_LOCK_KEY])


def apply_manifest(path, sha256: str, classes=DEFAULT_CLASSES, batch_size: int = BATCH_SIZE, using=DEFAULT_DB_ALIAS):
    """Apply the ``classes`` of a verified manifest; returns the HistoryRepairRun."""
    with _exclusive(using):
        return _apply_manifest(path, sha256, classes, batch_size, using)


def _apply_manifest(path, sha256, classes, batch_size, using):
    from ..models import HistoryRepairRun
    from ..signals import get_native_source

    classes = tuple(classes or DEFAULT_CLASSES)
    if not set(classes) <= set(DEFAULT_CLASSES):
        raise RepairError(f"Only {', '.join(DEFAULT_CLASSES)} can be applied")
    content, actual = load_manifest(path)
    if not sha256 or actual != str(sha256).strip().lower():
        raise RepairError(f"Manifest SHA-256 mismatch: the file's content hashes to {actual}")
    if content.get("database") != _database_name(using):
        raise RepairError(
            f"The manifest was planned on database {content.get('database')!r}, not {_database_name(using)!r}"
        )
    selected = [entry for entry in content["changes"] if entry.get("classification") in classes]
    for entry in selected:
        _validate_change(entry)
    if any(entry["action"] == RepairActionChoices.CREATE for entry in selected):
        native_pk = get_native_source().pk
        for entry in selected:
            if entry["action"] == RepairActionChoices.CREATE and entry["after"].get("source_id") != native_pk:
                raise RepairError(f"Manifest create {entry['fingerprint']} is not for the native source")

    done = _applied_keys(actual)
    run = HistoryRepairRun.objects.create(
        mode=RepairModeChoices.APPLY, status=ImportStatusChoices.RUNNING, started=timezone.now(),
        manifest_sha256=actual, summary={"classes": list(classes), "manifest": Path(path).name},
    )
    counters = Counter(applied=0, conflicts=0, already_applied=0, selected=len(selected))
    try:
        for batch in _chunks(selected, max(1, batch_size)):
            with transaction.atomic(using=using):
                _apply_batch(run, batch, done, counters)
    except Exception as exc:
        _finish(run, ImportStatusChoices.FAILED, counters, error=f"{type(exc).__name__}: {exc}")
        raise RepairError(
            f"Repair run #{run.pk} failed after {counters['applied']} applied change(s); completed batches are "
            f"kept and re-running the same manifest resumes: {exc}"
        ) from exc
    _finish(run, ImportStatusChoices.COMPLETED, counters)
    return run


def _apply_batch(run, batch, done, counters) -> None:
    """Apply one batch (inside the caller's transaction); events stay locked while compared and written."""
    from ..models import HistoryRepairChange
    from ..signals import index_for_search

    batch_counts = Counter()
    records, touched = _apply_updates(run, batch, done, batch_counts)
    created_records, created = _apply_creates(run, batch, done, batch_counts)
    HistoryRepairChange.objects.bulk_create(records + created_records)
    index_for_search(touched + created, remove_existing=True)
    counters.update(batch_counts)  # only once the batch has been written


def _apply_updates(run, batch, done, counters):
    from ..models import HistoricalIPEvent, HistoryRepairChange
    from ..signals import get_native_source

    updates = [e for e in batch if e["action"] == RepairActionChoices.UPDATE]
    if not updates:
        return [], []
    events = {
        e.pk: e
        for e in HistoricalIPEvent.objects.select_for_update().filter(pk__in=[u["event_pk"] for u in updates])
    }
    native_id = get_native_source().pk
    records, touched, fields = [], [], set()
    for entry in updates:
        if _key(entry["action"], entry["event_pk"], entry["after"]) in done:
            counters["already_applied"] += 1
            continue
        event = events.get(entry["event_pk"])
        record = HistoryRepairChange(
            run=run, event=event, event_pk=entry["event_pk"], action=entry["action"],
            classification=entry["classification"], before=entry["before"], after=entry["after"],
            evidence=entry["evidence"],
        )
        if event is None:
            record.evidence = {**entry["evidence"], "conflict": "the event no longer exists"}
            counters["conflicts"] += 1
        elif event.source_id != native_id or not FINGERPRINT_RE.match(event.fingerprint or ""):
            # Defense in depth: only NetBox-recorded events are ever repaired, whatever the manifest says.
            record.evidence = {**entry["evidence"], "conflict": "not an event recorded from the NetBox change log"}
            counters["conflicts"] += 1
        elif not _equal(current := _current(event, entry["before"]), entry["before"]):
            record.evidence = {**entry["evidence"], "conflict": {"current": current}}
            counters["conflicts"] += 1
        else:
            for field, value in entry["after"].items():
                setattr(event, field, value)
            fields.update(entry["after"])
            touched.append(event)
            record.applied = True
            counters["applied"] += 1
        records.append(record)
    if touched:
        # One statement, no save() signals: no ObjectChange, last_updated untouched (rollback is exact).
        HistoricalIPEvent.objects.bulk_update(touched, sorted(fields))
    return records, touched


def _apply_creates(run, batch, done, counters):
    from core.models import ObjectChange
    from ipam.models import IPAddress

    from ..models import HistoricalIPEvent, HistoryRepairChange

    creates = [e for e in batch if e["action"] == RepairActionChoices.CREATE]
    if not creates:
        return [], []
    changes = {
        c.pk: c
        for c in ObjectChange.objects.select_related("changed_object_type").filter(
            pk__in=[int(e["after"]["source_record_id"]) for e in creates]
        )
    }
    existing = set(
        HistoricalIPEvent.objects.filter(fingerprint__in=[e["fingerprint"] for e in creates])
        .values_list("fingerprint", flat=True)
    )
    live_ips = set(
        IPAddress.objects.filter(pk__in={c.changed_object_id for c in changes.values()}).values_list("pk", flat=True)
    )
    from ipam.models import VRF

    vrf_ids = {e["after"].get("vrf_id") for e in creates} - {None}
    live_vrfs = set(VRF.objects.filter(pk__in=vrf_ids).values_list("pk", flat=True)) if vrf_ids else set()
    records, new_events, new_records = [], [], []
    for entry in creates:
        if _key(entry["action"], None, entry["after"]) in done:
            counters["already_applied"] += 1
            continue
        record = HistoryRepairChange(
            run=run, action=entry["action"], classification=entry["classification"], before={},
            after=entry["after"], evidence=entry["evidence"],
        )
        change = changes.get(int(entry["after"]["source_record_id"]))
        conflict = None
        if entry["fingerprint"] in existing:
            conflict = "an event with this fingerprint exists"
        elif change is None:
            conflict = "the ObjectChange no longer exists"
        else:
            conflict = _departure_mismatch(entry["after"], change)
        if conflict:
            record.evidence = {**entry["evidence"], "conflict": conflict}
            counters["conflicts"] += 1
            records.append(record)
            continue
        values = dict(entry["after"])
        values["timestamp"] = datetime.fromisoformat(values["timestamp"])
        if values.get("vrf_id") is not None and values["vrf_id"] not in live_vrfs:
            values["vrf_id"] = None  # VRF deleted since planning; vrf_name / vrf_rd keep the recorded label
        new_events.append(HistoricalIPEvent(
            **values,
            related_netbox_ip_id=change.changed_object_id if change.changed_object_id in live_ips else None,
            # As signals.record_object_changes() stores it; rebuilt here so the manifest never carries it.
            raw_data={
                "prechange_data": change.prechange_data or {},
                "postchange_data": change.postchange_data or {},
                "object_repr": change.object_repr,
            },
        ))
        record.applied = True
        new_records.append(record)
    if new_events:
        new_events = HistoricalIPEvent.objects.bulk_create(new_events)
        for event, record in zip(new_events, new_records, strict=True):
            record.event, record.event_pk = event, event.pk
        counters["applied"] += len(new_events)
    return records + new_records, new_events


def _departure_mismatch(after: dict, change) -> str | None:
    """
    Defense in depth (security review L2): a departure row describes its ObjectChange exactly -- the change's
    time, the address before the change and the change's pk. Anything else would be an invented fact.
    """
    from .normalize import RecordError, normalize_ip

    if str(after.get("source_record_id")) != str(change.pk) or change.changed_object_type.model != "ipaddress":
        return "the departure row does not belong to this ipaddress change"
    try:
        timestamp = datetime.fromisoformat(str(after.get("timestamp")))
    except ValueError:
        return "the departure time is not a valid time"
    if timestamp != change.time:
        return "the departure time differs from the change time"
    pre = change.prechange_data if isinstance(change.prechange_data, dict) else {}
    try:
        host, length = normalize_ip(pre.get("address"))
    except RecordError:
        return "the change has no previous address"
    if not _same_ip(after.get("ip_address"), host) or after.get("prefix_length") != length:
        return "the departure address differs from the change's previous address"
    if str(after.get("fingerprint") or "").endswith("-prev"):
        post = change.postchange_data if isinstance(change.postchange_data, dict) else {}
        before = (pre.get("assigned_object_type"), pre.get("assigned_object_id"))
        if not before[1] or before == (post.get("assigned_object_type"), post.get("assigned_object_id")):
            return "the change is not a reassignment from an assigned interface"
    return None


# Rollback ----------------------------------------------------------------------------------------------


def rollback(run_id, batch_size: int = BATCH_SIZE, using=DEFAULT_DB_ALIAS):
    """
    Undo an apply run: restore ``before`` where the event still holds ``after``; delete the rows it created.

    Returns the rollback HistoryRepairRun, or None when nothing is left to roll back (idempotent).
    """
    with _exclusive(using):
        return _rollback(run_id, batch_size, using)


def _rollback(run_id, batch_size, using):
    from ..models import HistoryRepairRun

    run = HistoryRepairRun.objects.filter(pk=run_id, mode=RepairModeChoices.APPLY).first()
    if run is None:
        raise RepairError(f"No apply run #{run_id}")
    pending = list(run.changes.filter(applied=True, rolled_back=False).order_by("pk"))
    if not pending:
        return None
    rollback_run = HistoryRepairRun.objects.create(
        mode=RepairModeChoices.ROLLBACK, status=ImportStatusChoices.RUNNING, started=timezone.now(),
        manifest_sha256=run.manifest_sha256, rollback_of=run, summary={"pending": len(pending)},
    )
    counters = Counter(restored=0, deleted=0, conflicts=0)
    try:
        for batch in _chunks(pending, max(1, batch_size)):
            with transaction.atomic(using=using):
                batch_counts = Counter()
                _rollback_batch(rollback_run, batch, batch_counts)
            counters.update(batch_counts)
    except Exception as exc:
        _finish(rollback_run, ImportStatusChoices.FAILED, counters, error=f"{type(exc).__name__}: {exc}")
        raise RepairError(f"Rollback run #{rollback_run.pk} failed; completed batches are kept: {exc}") from exc
    _finish(rollback_run, ImportStatusChoices.COMPLETED, counters)
    return rollback_run


def _rollback_batch(rollback_run, batch, counters) -> None:
    from ..models import HistoricalIPEvent, HistoryRepairChange
    from ..signals import index_for_search

    event_ids = [c.event_pk for c in batch if c.event_pk is not None]
    events = {e.pk: e for e in HistoricalIPEvent.objects.select_for_update().filter(pk__in=event_ids)}
    records, restored, fields, deleted, done = [], [], set(), [], []
    for change in batch:
        event = events.get(change.event_pk)
        record = HistoryRepairChange(
            run=rollback_run, event=event, event_pk=change.event_pk, action=change.action,
            classification=change.classification, evidence={"rollback_of_change": change.pk},
        )
        conflict = None
        if change.action == RepairActionChoices.CREATE:
            compared = {f: v for f, v in change.after.items() if f in REPAIR_FIELDS}
            record.before, record.after = change.after, {}
            if event is None:
                # Already gone (deleted after the repair): nothing is left to undo.
                record.evidence["note"] = "the created event no longer exists"
            elif event.fingerprint != change.after.get("fingerprint") or not _equal(
                _current(event, compared), compared
            ):
                conflict = {"current": _current(event, compared)}
            else:
                deleted.append(event.pk)
                record.event = None
        else:
            record.before, record.after = change.after, change.before
            if event is None:
                conflict = "the event no longer exists"
            elif not _equal(current := _current(event, change.after), change.after):
                conflict = {"current": current}
            else:
                for field, value in change.before.items():
                    setattr(event, field, value)
                fields.update(change.before)
                restored.append(event)
        if conflict:
            record.evidence["conflict"] = conflict
            counters["conflicts"] += 1
        else:
            record.applied = True
            done.append(change.pk)
        records.append(record)
    if restored:
        HistoricalIPEvent.objects.bulk_update(restored, sorted(fields))
        counters["restored"] += len(restored)
    if deleted:
        # Model deletion: NetBox's post_delete receiver drops their search cache rows; without a request
        # context no ObjectChange is written. HistoryRepairChange.event is SET_NULL, event_pk is kept.
        HistoricalIPEvent.objects.filter(pk__in=deleted).delete()
        counters["deleted"] += len(deleted)
    HistoryRepairChange.objects.filter(pk__in=done).update(rolled_back=True)
    HistoryRepairChange.objects.bulk_create(records)
    index_for_search(restored, remove_existing=True)
