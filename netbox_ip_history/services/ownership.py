"""
Ownership of an IP address over time, derived on demand from its history (nothing is stored).

Input is the restricted, VRF-scoped, oldest-first timeline of one address (services.timeline.get_timeline)
plus restricted HistoricalAssets; the current owner comes from NetBox's own models, restricted to what
the user may view. See docs/development/OPERATIONAL_DESIGN.md, "Ownership".

Rules
- Owner key: ``(source, owner_object_type, owner_object_id)`` (strong), else ``(source, owner_type,
  lower(name))`` (weak). Within one stream a weak and a strong identity with the same name are one owner.
- Streams: one per source and VRF identity; each stream holds at most one open period.
- ``created/assigned/reassigned/owner_changed/moved_here`` open a period for the shown owner (closing a
  different open one); ``unassigned/deleted/moved_away`` close it. Any other event showing an owner with no
  open period opens one whose start is "at or before" that event (``start_exact`` False).
- Observations never set exact boundaries (they extend ``last_confirmed``); undated events are listed apart
  and never take part in periods. No date is ever invented: every boundary is an event's own timestamp.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from django.db.models import Q
from django.db.models.expressions import RawSQL
from django.utils.translation import gettext as _

from ..choices import EventTypeChoices as E
from ..choices import EvidenceChoices, ProvenanceChoices, SourceTypeChoices
from ..models import GLOBAL_VRF, HistoricalAsset, HistoricalIPEvent
from .normalize import RecordError, normalize_ip
from .timeline import get_timeline
from .visibility import INTERFACE_PART, OWNER, asset_guard, event_guard, redact_assets

__all__ = ("asset_details", "empty_ownership", "find_by_asset", "lookup_assets", "owner_at", "ownership")

NATIVE_LABEL = "NetBox"
DEVICE = "dcim.device"
VIRTUAL_MACHINE = "virtualization.virtualmachine"
_TYPE_LABELS = {DEVICE: "device", VIRTUAL_MACHINE: "virtualmachine"}
_VIEW_PERMS = {DEVICE: "dcim.view_device", VIRTUAL_MACHINE: "virtualization.view_virtualmachine"}

OPENING = frozenset((E.CREATED, E.ASSIGNED, E.REASSIGNED, E.OWNER_CHANGED, E.MOVED_HERE))
RELEASE = frozenset((E.UNASSIGNED, E.DELETED, E.MOVED_AWAY))

# End reasons
UNASSIGNED, DELETED, MOVED_AWAY, REASSIGNED, OWNER_CHANGED = (
    "unassigned", "deleted", "moved_away", "reassigned", "owner_changed",
)
_RELEASE_REASONS = frozenset((UNASSIGNED, DELETED, MOVED_AWAY))

STRONG, WEAK, LOW = "strong", "weak", "low"
CONFLICT, HINT = "conflict", "hint"

#: Bounds of the recovery lookup (each address costs one timeline).
MAX_LOOKUP_ASSETS = 50
MAX_LOOKUP_ADDRESSES = 50
_MAX_LOOKUP_ROWS = 2000
#: Bound on reported historical overlaps (each pair is reported once).
MAX_OVERLAPS = 20


@dataclass
class _Identity:
    source: str
    name: str
    owner_type: str
    object_type: str = ""
    object_id: int | None = None
    known: bool = True

    @property
    def strong(self) -> bool:
        return self.object_id is not None

    @property
    def type_label(self) -> str:
        return _TYPE_LABELS.get(self.object_type) or self.owner_type.lower()

    @property
    def key(self) -> str:
        if not self.known:
            return ""
        if self.strong:
            return f"{self.source}|{self.object_type}|{self.object_id}"
        return f"{self.source}|{self.owner_type.lower()}|name:{self.name.lower()}"

    def same(self, other: "_Identity") -> bool:
        if not self.known or not other.known:
            return self.known == other.known
        if self.strong and other.strong:
            return (self.object_type, self.object_id) == (other.object_type, other.object_id)
        return _same_name(self, other)


def _same_name(a, b) -> bool:
    """Equal names (case-insensitive) and compatible owner types; blank names never match."""
    if not a.name or not b.name or a.name.lower() != b.name.lower():
        return False
    return not a.type_label or not b.type_label or a.type_label == b.type_label


def _event_ref(entry: dict) -> dict:
    return {
        "id": entry["pk"], "kind": entry["kind"], "event_type": entry["event_type"],
        "timestamp": entry["timestamp"], "evidence": entry.get("evidence", ""),
        "provenance": entry.get("provenance", ""),
    }


#: How a name is known, weakest first: inferred from the address history, observed in the live inventory,
#: supplied by an import source, recorded at change time / resolved from the change log.
_NAME_EVIDENCE_RANK = {"event": 0, "observed": 1, "imported": 2, "change": 3}


def _name_evidence(entry: dict) -> str:
    provenance = entry.get("provenance") or ""
    if provenance in (ProvenanceChoices.RECORDED, ProvenanceChoices.CHANGELOG):
        return "change"
    if provenance == ProvenanceChoices.SOURCE or (
        provenance != ProvenanceChoices.CURRENT and entry.get("evidence") == EvidenceChoices.IMPORTED
    ):
        return "imported"
    if _observed(entry):
        return "observed"
    return "event"  # legacy rows and current-inventory values are no evidence for the past


@dataclass
class _Period:
    owner: _Identity
    stream: tuple
    scope: str
    vrf: str
    vrf_id: int | None
    start: Any
    start_exact: bool
    start_entry: dict
    names: list = field(default_factory=list)
    # (timestamp, name) whenever the recorded name changes: the name as of a point in time.
    name_history: list = field(default_factory=list)
    # name -> the strongest evidence any event gave for it (recovery lookup labels, OPS-D15).
    name_evidence: dict = field(default_factory=dict)
    interfaces: list = field(default_factory=list)
    mac_addresses: list = field(default_factory=list)
    cluster: str = ""
    evidence: set = field(default_factory=set)
    last_seen: Any = None
    last_confirmed: Any = None
    end: Any = None
    end_exact: bool = True
    end_entry: dict | None = None
    end_reason: str = ""

    def add(self, entry: dict, identity: _Identity | None) -> None:
        self.evidence.add(entry.get("evidence") or "")
        if identity is not None and identity.known:
            if identity.name and identity.name not in self.names:
                self.names.append(identity.name)
            if identity.name and (not self.name_history or self.name_history[-1][1] != identity.name):
                self.name_history.append((entry["timestamp"], identity.name))
            if identity.name:
                evidence = _name_evidence(entry)
                if _NAME_EVIDENCE_RANK[evidence] > _NAME_EVIDENCE_RANK[self.name_evidence.get(identity.name, "event")]:
                    self.name_evidence[identity.name] = evidence
            if identity.strong and not self.owner.strong:
                # A legacy name-only event and an identified one of the same name: keep the stable id.
                self.owner = _Identity(
                    self.owner.source, self.owner.name or identity.name, identity.owner_type or self.owner.owner_type,
                    identity.object_type, identity.object_id,
                )
            if identity.name:
                self.owner.name = identity.name
            if entry.get("interface_name") and entry["interface_name"] not in self.interfaces:
                self.interfaces.append(entry["interface_name"])
            if entry.get("mac_address") and entry["mac_address"] not in self.mac_addresses:
                self.mac_addresses.append(entry["mac_address"])
            if entry.get("cluster"):
                self.cluster = entry["cluster"]
            if entry["event_type"] not in RELEASE:
                self.last_seen = entry["timestamp"]
        if _observed(entry):
            self.last_confirmed = entry["timestamp"]

    def close(self, entry: dict, reason: str, exact: bool) -> None:
        self.end, self.end_entry, self.end_reason, self.end_exact = entry["timestamp"], entry, reason, exact
        self.evidence.add(entry.get("evidence") or "")

    @property
    def confidence(self) -> str:
        boundaries = [self.start_entry] + ([self.end_entry] if self.end_entry else [])
        if not self.owner.known or any(
            e.get("provenance") == ProvenanceChoices.CURRENT or _observed(e) for e in boundaries
        ):
            return LOW
        return STRONG if self.owner.strong else WEAK

    def as_dict(self, index: int) -> dict:
        return {
            "id": index,
            "source": self.owner.source,
            "vrf": self.vrf,
            "vrf_id": self.vrf_id,
            "owner_key": self.owner.key,
            "owner_known": self.owner.known,
            "owner_name": self.owner.name,
            "names": list(self.names),
            "name_history": [{"time": t, "name": n} for t, n in self.name_history],
            "name_evidence": dict(self.name_evidence),
            "owner_type": self.owner.type_label,
            "owner_object_type": self.owner.object_type,
            "owner_object_id": self.owner.object_id,
            "cluster": self.cluster,
            "interface": self.interfaces[0] if self.interfaces else "",
            "interfaces": list(self.interfaces),
            "mac_addresses": list(self.mac_addresses),
            "start": self.start,
            "start_exact": self.start_exact,
            "start_event": _event_ref(self.start_entry),
            "start_counterpart_ip": self.start_entry.get("counterpart_ip") or ""
            if self.start_entry["event_type"] == E.MOVED_HERE else "",
            "end": self.end,
            "end_exact": self.end_exact if self.end_entry else True,
            "end_event": _event_ref(self.end_entry) if self.end_entry else None,
            "end_reason": self.end_reason,
            "end_counterpart_ip": (self.end_entry or {}).get("counterpart_ip") or ""
            if self.end_reason == MOVED_AWAY else "",
            "last_seen": self.last_seen,
            "last_confirmed": self.last_confirmed,
            "evidence": sorted(e for e in self.evidence if e),
            "confidence": self.confidence,
        }


def _observed(entry: dict) -> bool:
    return entry.get("evidence") == EvidenceChoices.OBSERVED or entry["event_type"] == E.OBSERVED


def _source_label(entry: dict) -> str:
    return NATIVE_LABEL if entry["native"] else entry["source"]


def _scope_label(entry: dict) -> str:
    return (entry.get("vrf") or GLOBAL_VRF).lower()


def _identity(entry: dict) -> _Identity | None:
    """The owner an entry shows; None when it shows none (hidden or unassigned)."""
    name = (entry.get("owner_name") or "").strip()
    object_type, object_id = entry.get("owner_object_type") or "", entry.get("owner_object_id")
    if object_id is not None and object_type:
        return _Identity(_source_label(entry), name, entry.get("owner_type") or "", object_type, object_id)
    if name:
        return _Identity(_source_label(entry), name, entry.get("owner_type") or "")
    return None


def _derive_periods(entries: list[dict]) -> tuple[list[_Period], list[dict]]:
    """Periods (oldest first per stream) and undated owner mentions, from oldest-first entries."""
    streams: dict[tuple, list[dict]] = {}
    undated = []
    for entry in entries:
        if entry.get("undated"):
            if identity := _identity(entry):
                undated.append({
                    "source": identity.source, "owner_name": identity.name, "owner_key": identity.key,
                    "event": _event_ref(entry),
                })
            continue
        vrf_key = entry["vrf_id"] if entry.get("vrf_id") is not None else _scope_label(entry)
        streams.setdefault((_source_label(entry), vrf_key), []).append(entry)

    periods: list[_Period] = []
    for stream, stream_entries in streams.items():
        current: _Period | None = None
        released: _Period | None = None  # the period the latest release closed
        # One change can record a release and an arrival at the same instant (a reassignment's previous owner and
        # its new owner): the release comes first, whatever order the rows were stored in.
        stream_entries = sorted(stream_entries, key=lambda e: (e["timestamp"], e["event_type"] not in RELEASE))

        def open_period(identity, entry, exact, _stream=stream):
            period = _Period(
                owner=identity, stream=_stream, scope=_scope_label(entry), vrf=entry.get("vrf") or GLOBAL_VRF,
                vrf_id=entry.get("vrf_id"), start=entry["timestamp"], start_exact=exact, start_entry=entry,
            )
            period.add(entry, identity)
            periods.append(period)
            return period

        for entry in stream_entries:
            identity = _identity(entry)
            event_type = entry["event_type"]
            if _observed(entry):
                if identity is None:
                    continue
                if current is not None and current.owner.same(identity):
                    current.add(entry, identity)
                    continue
                if current is not None:
                    current.close(entry, REASSIGNED, exact=False)
                current = open_period(identity, entry, exact=False)
            elif event_type in RELEASE:
                released = None
                if current is not None and (identity is None or current.owner.same(identity)):
                    current.add(entry, identity)  # a release names the owner as of its time
                    current.close(entry, event_type, exact=True)
                    released = current
                elif identity is not None:
                    if current is not None:
                        current.close(entry, REASSIGNED, exact=False)
                    released = open_period(identity, entry, exact=False)
                    released.close(entry, event_type, exact=True)
                current = None
            elif event_type in OPENING:
                if identity is None:
                    if event_type == E.CREATED and not entry.get("owner_type"):
                        continue  # created without an assignment
                    identity = _Identity(_source_label(entry), "", entry.get("owner_type") or "", known=False)
                if current is not None and current.owner.same(identity):
                    current.add(entry, identity)
                    continue
                if current is not None:
                    current.close(entry, OWNER_CHANGED if event_type == E.OWNER_CHANGED else REASSIGNED, exact=True)
                elif (
                    released is not None and released.end_reason == E.UNASSIGNED and released.end == entry["timestamp"]
                    and not released.owner.same(identity)
                ):
                    released.end_reason = REASSIGNED  # released and taken by another owner in the same change
                current = open_period(identity, entry, exact=True)
            elif identity is not None:
                if current is not None and current.owner.same(identity):
                    current.add(entry, identity)
                    continue
                if current is not None:
                    current.close(entry, REASSIGNED, exact=False)
                current = open_period(identity, entry, exact=False)
    periods.sort(key=lambda p: (p.start, p.owner.source.lower()))
    return periods, undated


def _timeline(ip_address, user, scope_vrf, vrf):
    return get_timeline(ip_address, vrf=vrf, user=user, scope_vrf=scope_vrf, oldest_first=True)


# Point in time ---------------------------------------------------------------------------------------------


def _name_at(period: dict, when) -> str:
    """The period's recorded name as of ``when`` (the first name before its first record); else the latest."""
    history = period.get("name_history") or []
    if when is None or not history:
        return period["owner_name"]
    name = history[0]["name"]
    for item in history:
        if item["time"] is not None and item["time"] <= when:
            name = item["name"]
    return name


def _owner_summary(period: dict, when=None) -> dict:
    return {
        "key": period["owner_key"], "name": _name_at(period, when), "type": period["owner_type"],
        "object_type": period["owner_object_type"], "object_id": period["owner_object_id"],
        "source": period["source"], "period": period["id"], "confidence": period["confidence"],
    }


def _same_owner(a: dict, b: dict) -> bool:
    if a["owner_object_id"] is not None and b["owner_object_id"] is not None:
        return (a["owner_object_type"], a["owner_object_id"]) == (b["owner_object_type"], b["owner_object_id"])
    return _same_name(_NameView(a), _NameView(b))


class _NameView:
    def __init__(self, period: dict):
        self.name = period["owner_name"]
        self.type_label = period["owner_type"]


def _resolve_at(periods: list[dict], when) -> dict:
    """owner / candidates / unassigned / unknown at ``when`` (inclusive start, exclusive end)."""
    streams: dict[tuple, list[dict]] = {}
    for period in periods:
        streams.setdefault((period["source"], period["vrf_id"], period["vrf"].lower()), []).append(period)
    certain, candidates, unassigned = [], [], False
    for stream_periods in streams.values():
        previous = None
        for period in stream_periods:
            start, end = period["start"], period["end"]
            if start <= when and (end is None or when < end):
                if period["end_exact"] or end is None or (period["last_seen"] and when <= period["last_seen"]):
                    certain.append(period)
                else:
                    candidates.append(period)  # between the last sighting and an "at or before" end
            elif when < start and not period["start_exact"] and (
                previous is None or previous["end"] is None or previous["end"] <= when
            ):
                candidates.append(period)  # before an "at or before" start
            if (
                previous is not None and previous["end"] is not None and previous["end_reason"] in _RELEASE_REASONS
                and previous["end_exact"] and previous["end"] <= when < start and period["start_exact"]
            ):
                unassigned = True
            previous = period
        if (
            previous is not None and previous["end"] is not None and previous["end"] <= when
            and previous["end_reason"] in _RELEASE_REASONS and previous["end_exact"]
        ):
            unassigned = True
    known = [p for p in certain if p["owner_known"]]
    distinct: list[dict] = []
    for period in known + [p for p in candidates if p["owner_known"]]:
        if not any(_same_owner(period, other) for other in distinct):
            distinct.append(period)
    relevant = certain + candidates
    evidence = [
        ref for p in relevant for ref in (p["start_event"], p["end_event"]) if ref is not None
    ]
    result = {
        "at": when, "status": "unknown", "owner": None, "candidates": [], "periods": [p["id"] for p in relevant],
        "evidence": evidence,
    }
    if known and len(distinct) == 1 and not [p for p in candidates if not _same_owner(p, known[0])]:
        result.update(status="owner", owner=_owner_summary(known[0], when))
    elif distinct:
        result.update(status="candidates", candidates=[_owner_summary(p, when) for p in distinct])
    elif certain:
        result.update(status="owner", owner=_owner_summary(certain[0], when))  # assigned, but the owner is not nameable
    elif candidates:
        result["status"] = "candidates"
    elif unassigned:
        result["status"] = "unassigned"
    return result


def owner_at(ip_address, when, user, scope_vrf=None, vrf="") -> dict:
    """
    Who held ``ip_address`` at ``when``: ``status`` is ``owner`` (one owner), ``candidates`` (inexact
    boundaries or sources that disagree), ``unassigned`` (between an explicit release and the next exact
    start) or ``unknown`` (no evidence). Uses only the user's restricted history.
    """
    periods, _undated = _derive_periods(_timeline(ip_address, user, scope_vrf, vrf))
    return _resolve_at([p.as_dict(i) for i, p in enumerate(periods)], when)


# Live inventory --------------------------------------------------------------------------------------------


def _restricted(model, user):
    return model.objects.all() if user is None else model.objects.restrict(user, "view")


def _live_assignments(canonical_ip: str, user, scope_vrf, vrf: str) -> list[dict]:
    """Live IPAddresses with this host (restricted); owner details only where the user may view them."""
    from dcim.models import Device, Interface
    from ipam.models import IPAddress
    from virtualization.models import VirtualMachine, VMInterface

    queryset = _restricted(IPAddress, user).filter(address__net_host=canonical_ip)
    if scope_vrf is not None:
        queryset = queryset.filter(vrf=scope_vrf)
    elif vrf.lower() == GLOBAL_VRF.lower():
        queryset = queryset.filter(vrf__isnull=True)
    elif vrf:
        queryset = queryset.filter(Q(vrf__name__iexact=vrf) | Q(vrf__rd__iexact=vrf))
    addresses = list(queryset.select_related("vrf", "assigned_object_type").order_by("pk"))
    interface_ids = {"interface": set(), "vminterface": set()}
    for address in addresses:
        kind = address.assigned_object_type.model if address.assigned_object_type_id else ""
        if kind in interface_ids and address.assigned_object_id is not None:
            interface_ids[kind].add(address.assigned_object_id)
    # (kind, id) -> (name, parent id); visibility of interfaces and parents is checked separately.
    interfaces, visible_interfaces = {}, set()
    parents = {"interface": set(), "vminterface": set()}
    for kind, model, parent_field in (("interface", Interface, "device_id"), ("vminterface", VMInterface,
                                                                             "virtual_machine_id")):
        if not interface_ids[kind]:
            continue
        for pk, name, parent in model.objects.filter(pk__in=interface_ids[kind]).values_list("pk", "name",
                                                                                             parent_field):
            interfaces[(kind, pk)] = (name, parent)
            parents[kind].add(parent)
        visible = _restricted(model, user).filter(pk__in=interface_ids[kind]).values_list("pk", flat=True)
        visible_interfaces |= {(kind, pk) for pk in visible}
    visible_parents = {}
    for kind, model, object_type in (("interface", Device, DEVICE), ("vminterface", VirtualMachine, VIRTUAL_MACHINE)):
        if parents[kind]:
            for pk, name in _restricted(model, user).filter(pk__in=parents[kind]).values_list("pk", "name"):
                visible_parents[(object_type, pk)] = name
    result = []
    for address in addresses:
        kind = address.assigned_object_type.model if address.assigned_object_type_id else ""
        item = {
            "ip_id": address.pk, "address": str(address.address), "vrf_id": address.vrf_id,
            "vrf": address.vrf.name if address.vrf_id else GLOBAL_VRF, "status": address.status,
            "assigned": address.assigned_object_id is not None, "owner_type": "", "owner_object_type": "",
            "owner_object_id": None, "owner_name": "", "interface": "",
        }
        if (kind, address.assigned_object_id) in interfaces:
            name, parent = interfaces[(kind, address.assigned_object_id)]
            object_type = DEVICE if kind == "interface" else VIRTUAL_MACHINE
            item["owner_type"] = _TYPE_LABELS[object_type]
            if (object_type, parent) in visible_parents:
                item.update(owner_object_type=object_type, owner_object_id=parent,
                            owner_name=visible_parents[(object_type, parent)])
                if (kind, address.assigned_object_id) in visible_interfaces:
                    item["interface"] = name
        result.append(item)
    return result


def _present_objects(keys: set[tuple[str, int]], user) -> dict[tuple[str, int], str]:
    """(object type, id) -> current name, for the strong owner keys that still exist and the user may view."""
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    present = {}
    for object_type, model in ((DEVICE, Device), (VIRTUAL_MACHINE, VirtualMachine)):
        ids = {pk for kind, pk in keys if kind == object_type}
        if ids:
            for pk, name in _restricted(model, user).filter(pk__in=ids).values_list("pk", "name"):
                present[(object_type, pk)] = name
    return present


def _assets_for(keys: set[tuple[str, int]], user) -> dict[tuple[str, int], HistoricalAsset]:
    """Restricted native HistoricalAssets for strong owner keys."""
    if not keys:
        return {}
    match = Q()
    for object_type in {kind for kind, _pk in keys}:
        match |= Q(object_type=object_type, object_id__in=[pk for kind, pk in keys if kind == object_type])
    queryset = _restricted(HistoricalAsset, user).filter(match, source__source_type=SourceTypeChoices.NETBOX)
    assets = list(queryset)
    if user is not None:
        redact_assets(assets, user)  # M1: in memory only, never saved
    return {(asset.object_type, asset.object_id): asset for asset in assets}


def asset_details(asset: HistoricalAsset) -> dict:
    """Placement, identifiers and deletion of a (restricted, already redacted) HistoricalAsset."""
    identifiers = []
    if asset.serial:
        identifiers.append({"key": "serial", "value": asset.serial, "provider": "netbox"})
    for key, value in (asset.identifiers or {}).items() if isinstance(asset.identifiers, dict) else ():
        if isinstance(value, dict) and value.get("value") not in (None, ""):
            identifiers.append({"key": key, "value": str(value["value"]), "provider": value.get("provider") or ""})
    deleted = None
    if asset.deleted_time:
        deleted = {"time": asset.deleted_time, "by": asset.deleted_by, "change_id": asset.deleted_change_id}
    return {
        "asset_pk": asset.pk, "site": asset.site_name, "tenant": asset.tenant_name, "cluster": asset.cluster_name,
        "identifiers": identifiers, "deleted": deleted,
        "names": [n for n in (asset.names or []) if isinstance(n, dict) and n.get("name")],
    }


# Ownership summary -----------------------------------------------------------------------------------------


def empty_ownership(ip: str, at=None) -> dict:
    """The ownership result for an address without visible history (e.g. a hidden or unknown VRF scope)."""
    result = _empty_result(ip)
    if at is not None:
        result["owner_at"] = _resolve_at([], at)
    return result


def _empty_result(ip: str) -> dict:
    return {
        "ip_address": ip, "periods": [], "owners": [], "current": [], "current_owner": None,
        "previous_owners": [], "aliases": {}, "reuse_count": 0, "conflicts": [], "undated": [],
    }


def _reuse_count(owners: list[dict]) -> int:
    """Distinct owners: strong keys by object identity; a name-keyed owner joins an owner of the same name."""
    groups: list[list[dict]] = []
    for owner in sorted(owners, key=lambda o: o["object_id"] is None):
        for group in groups:
            if any(_same_owner(_as_period(owner), _as_period(member)) for member in group):
                group.append(owner)
                break
        else:
            groups.append([owner])
    return len(groups)


def _as_period(owner: dict) -> dict:
    return {
        "owner_object_type": owner["object_type"], "owner_object_id": owner["object_id"],
        "owner_name": owner["name"], "owner_type": owner["type"],
    }


def _overlaps(a: dict, b: dict) -> bool:
    a_end, b_end = a["end"], b["end"]
    return (b_end is None or a["start"] < b_end) and (a_end is None or b["start"] < a_end)


def ownership(ip_address, user, scope_vrf=None, vrf="", at=None) -> dict:
    """
    Ownership of ``ip_address`` as ``user`` may see it: periods, owners, the live owner, previous owners,
    aliases, reuse count, conflicts and (with ``at``) the owner at that time. ``user=None`` is unrestricted
    (internal use only).
    """
    try:
        canonical_ip, _length = normalize_ip(ip_address)
    except RecordError:
        return _empty_result(str(ip_address))
    result = _empty_result(canonical_ip)
    periods_raw, undated = _derive_periods(_timeline(canonical_ip, user, scope_vrf, vrf))
    periods = [p.as_dict(i) for i, p in enumerate(periods_raw)]
    result["periods"], result["undated"] = periods, undated

    owners: dict[str, dict] = {}
    for period in periods:
        if not period["owner_known"]:
            continue
        owner = owners.setdefault(period["owner_key"], {
            "key": period["owner_key"], "source": period["source"], "name": period["owner_name"],
            "type": period["owner_type"], "object_type": period["owner_object_type"],
            "object_id": period["owner_object_id"], "strong": period["owner_object_id"] is not None,
            "names": [], "aliases": [], "periods": [], "open": False, "last_end": None, "first_start": period["start"],
            "present": None, "current_name": "", "deleted": None, "asset_id": None, "asset": None,
        })
        owner["name"] = period["owner_name"] or owner["name"]
        owner["periods"].append(period["id"])
        owner["names"].extend(n for n in period["names"] if n not in owner["names"])
        if period["end"] is None:
            owner["open"] = True
        elif owner["last_end"] is None or period["end"] > owner["last_end"]:
            owner["last_end"] = period["end"]

    native_keys = {
        (o["object_type"], o["object_id"]) for o in owners.values()
        if o["strong"] and o["source"] == NATIVE_LABEL and o["object_type"] in _TYPE_LABELS
    }
    present = _present_objects(native_keys, user)
    assets = _assets_for(native_keys, user)
    for owner in owners.values():
        object_key = (owner["object_type"], owner["object_id"])
        if object_key not in native_keys:
            continue
        owner["present"] = object_key in present
        owner["current_name"] = present.get(object_key, "")
        if asset := assets.get(object_key):
            asset_names = [n.get("name") for n in (asset.names or []) if isinstance(n, dict) and n.get("name")]
            owner["aliases"] = [n for n in dict.fromkeys(asset_names + owner["names"]) if n != owner["name"]]
            owner["asset_id"] = asset.pk
            owner["asset"] = asset_details(asset)
            owner["deleted"] = owner["asset"]["deleted"]
        else:
            owner["aliases"] = [n for n in owner["names"] if n != owner["name"]]
    for owner in owners.values():
        if not owner["aliases"] and owner["object_type"] not in _TYPE_LABELS:
            owner["aliases"] = [n for n in owner["names"] if n != owner["name"]]
    result["owners"] = list(owners.values())
    result["aliases"] = {key: owner["aliases"] for key, owner in owners.items() if owner["aliases"]}
    result["reuse_count"] = _reuse_count(result["owners"])
    previous = [o for o in owners.values() if not o["open"]]
    previous.sort(key=lambda o: o["last_end"], reverse=True)
    result["previous_owners"] = previous

    current = _live_assignments(canonical_ip, user, scope_vrf, vrf)
    result["current"] = current
    assigned = [c for c in current if c["assigned"]]
    result["current_owner"] = next((c for c in assigned if c["owner_name"]), assigned[0] if assigned else None)

    result["conflicts"] = _conflicts(periods, owners, current, present, native_keys, user)
    if at is not None:
        result["owner_at"] = _resolve_at(periods, at)
    return result


def _conflicts(periods, owners, current, present, native_keys, user) -> list[dict]:
    conflicts = []
    by_vrf: dict[Any, int] = {}
    for item in current:
        by_vrf[item["vrf_id"]] = by_vrf.get(item["vrf_id"], 0) + 1
    for vrf_id, count in by_vrf.items():
        if count > 1:
            conflicts.append({
                "code": "current_assignment", "kind": CONFLICT, "vrf_id": vrf_id, "count": count,
                "detail": _("{count} NetBox IP addresses with this address exist in the same VRF.").format(count=count),
            })

    reported = 0
    for i, a in enumerate(periods):
        for b in periods[i + 1:]:
            if reported >= MAX_OVERLAPS:
                break
            if (
                a["owner_known"] and b["owner_known"] and a["vrf"].lower() == b["vrf"].lower()
                and not _same_owner(a, b) and _overlaps(a, b)
            ):
                reported += 1
                conflicts.append({
                    "code": "historical_overlap", "kind": CONFLICT, "periods": [a["id"], b["id"]],
                    "detail": _("{source_a} records {owner_a} while {source_b} records {owner_b} at the same time.")
                    .format(source_a=a["source"], owner_a=a["owner_name"], source_b=b["source"],
                            owner_b=b["owner_name"]),
                })

    for owner in owners.values():
        if owner["open"] or not owner["present"]:
            continue
        conflicts.append({
            "code": "previous_owner_present", "kind": HINT, "owner": owner["key"],
            "detail": _("Previous owner {name} still exists in NetBox (now named {current}); verify it no longer "
                        "uses this address.").format(name=owner["name"], current=owner["current_name"]),
        })

    # Warnings that depend on the live inventory are only raised where the user may view that model at all;
    # otherwise an object the user cannot see would always look gone.
    def can_view(model_perm):
        return user is None or user.has_perm(model_perm)

    for period in periods:
        object_key = (period["owner_object_type"], period["owner_object_id"])
        model_perm = _VIEW_PERMS.get(period["owner_object_type"], "")
        if (
            period["end"] is None and object_key in native_keys and object_key not in present
            and can_view(model_perm)
        ):
            conflicts.append({
                "code": "unknown_state", "kind": CONFLICT, "periods": [period["id"]],
                "detail": _("The owner {name} of an open period no longer exists (or is not visible) and no release "
                            "was recorded.").format(name=period["owner_name"] or "?"),
            })

    native_open = [p for p in periods if p["end"] is None and p["source"] == NATIVE_LABEL]
    if not can_view("ipam.view_ipaddress"):
        native_open = []
    for period in native_open:
        def same_vrf(item, period=period):
            if period["vrf_id"] is not None:
                return item["vrf_id"] == period["vrf_id"]
            return item["vrf"].lower() == period["vrf"].lower()

        live = [c for c in current if c["assigned"] and same_vrf(c)]
        if not live:
            conflicts.append({
                "code": "stale_assignment", "kind": CONFLICT, "periods": [period["id"]],
                "detail": _(
                    "History ends with an assignment, but no assigned IP address for it is visible in NetBox now."
                ),
            })
    return conflicts


# Recovery lookup -------------------------------------------------------------------------------------------


MIN_LOOKUP_PREFIX = 2


def _like_prefix(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


_EVENT_IDENTIFIER_SQL = (
    "SELECT t.id FROM netbox_ip_history_historicalipevent t, jsonb_each(t.owner_identifiers) i "
    "WHERE jsonb_typeof(t.owner_identifiers) = 'object' AND t.owner_identifiers <> '{}'::jsonb "
    "AND jsonb_typeof(i.value) = 'object' AND lower(i.value->>'value') = lower(%s)"
)
_ASSET_IDENTIFIER_SQL = (
    "SELECT t.id FROM netbox_ip_history_historicalasset t, jsonb_each(t.identifiers) i "
    "WHERE jsonb_typeof(t.identifiers) = 'object' AND t.identifiers <> '{}'::jsonb "
    "AND jsonb_typeof(i.value) = 'object' AND lower(i.value->>'value') = lower(%s)"
)
_ASSET_FORMER_NAME_SQL = (
    "SELECT a.id FROM netbox_ip_history_historicalasset a, jsonb_array_elements(a.names) n "
    "WHERE jsonb_typeof(a.names) = 'array' AND n->>'name' ILIKE %s"
)
#: Former names recorded from the changelog (history), not read from the live inventory.
_ASSET_HISTORY_NAME_SQL = _ASSET_FORMER_NAME_SQL + " AND COALESCE(n->>'evidence', '') NOT IN ('observed', 'current')"

_MAC_COLONS = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_MAC_DOTS = re.compile(r"^[0-9A-Fa-f]{4}(\.[0-9A-Fa-f]{4}){2}$")
_MAC_BARE = re.compile(r"^[0-9A-Fa-f]{12}$")
_HOST_LABEL = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


def mac_pattern(text: str) -> str | None:
    """A case-insensitive regex matching every common spelling of the MAC address ``text``; None if no MAC."""
    if not (_MAC_COLONS.match(text) or _MAC_DOTS.match(text) or _MAC_BARE.match(text)):
        return None
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).lower()
    return "^" + "[:.-]?".join(digits[i:i + 2] for i in range(0, 12, 2)) + "$"


def fqdn_label(text: str) -> str:
    """The first label of a fully qualified host name (``web01`` of ``web01.example.com``), else ''."""
    label, dot, rest = text.partition(".")
    if not dot or not rest or not _HOST_LABEL.match(label) or label.isdigit():
        return ""
    return label


def find_by_asset(text, user, at=None) -> dict:
    """
    Recovery lookup (scenario C): assets whose name (current or former, case-insensitive exact or prefix),
    configured identifier, serial or UUID (exact, case-insensitive), source hostname / DNS name (exact; a
    FQDN's first label may name the asset) or MAC address (exact, any spelling) matches ``text``, with the
    addresses they held and when. Only restricted events and assets are used; a current-inventory value the
    user may not see never matches; nothing is taken from the live inventory, and no claim is made about backups.
    """
    return lookup_assets(text, user, at)[0]


def lookup_assets(text, user, at=None) -> tuple[dict, dict]:
    """find_by_asset() and the derived periods of every address it reports (``{ip: [period dicts]}``)."""
    text = (text or "").strip()
    result = {"query": text, "at": at, "assets": [], "truncated": False}
    if not text:
        return result, {}
    events = _restricted(HistoricalIPEvent, user)
    # Prefix matching only from MIN_LOOKUP_PREFIX characters on (bounded cost); shorter text matches exactly.
    short = len(text) < MIN_LOOKUP_PREFIX
    op = "iexact" if short else "istartswith"
    prefix = Q(**{f"owner_name__{op}": text}) | Q(**{f"device_name__{op}": text}) | Q(
        **{f"virtual_machine_name__{op}": text}
    )
    by_ident = RawSQL(_EVENT_IDENTIFIER_SQL, (text,))  # noqa: S611 - constant SQL, bound parameter
    # Host names (source hostname / DNS name, exact); a FQDN's first label may name the asset.
    event_match = prefix | Q(pk__in=by_ident) | Q(hostname__iexact=text) | Q(dns_name__iexact=text)
    label = fqdn_label(text)
    if label:
        event_match |= (
            Q(owner_name__iexact=label) | Q(device_name__iexact=label) | Q(virtual_machine_name__iexact=label)
            | Q(hostname__iexact=label)
        )
    if mac := mac_pattern(text):
        # A MAC address goes with its interface: hidden interfaces never match (OP-17).
        mac_match = Q(mac_address__iregex=mac)
        if (interface_visible := event_guard(user, INTERFACE_PART)) is not None:
            mac_match &= interface_visible
        event_match |= mac_match
    # Names and identifiers read from the live inventory match only where the user may view the owner (OP-17).
    owner_visible = event_guard(user, OWNER)
    if owner_visible is not None:
        events = events.filter(owner_visible)
    rows = list(
        events.filter(event_match)
        .values_list(
            "ip_address", "source__source_type", "source__name", "owner_object_type", "owner_object_id",
            "owner_type", "owner_name", "device_name", "virtual_machine_name", "owner_identifiers",
        )
        .order_by("-timestamp", "-pk")[:_MAX_LOOKUP_ROWS]
    )
    assets_qs = _restricted(HistoricalAsset, user).select_related("source")
    pattern = _like_prefix(text)
    former = RawSQL(_ASSET_FORMER_NAME_SQL, (pattern[:-1] if short else pattern,))  # noqa: S611 - constant SQL
    by_asset_ident = RawSQL(_ASSET_IDENTIFIER_SQL, (text,))  # noqa: S611 - constant SQL
    asset_match = Q(**{f"name__{op}": text}) | Q(pk__in=former) | Q(serial__iexact=text) | Q(pk__in=by_asset_ident)
    if label:
        asset_match |= Q(name__iexact=label)
    if (guard := asset_guard(user)) is not None:
        # M1: present devices / VMs the user may not view match only by names recorded from the changelog.
        history = RawSQL(_ASSET_HISTORY_NAME_SQL, (pattern[:-1] if short else pattern,))  # noqa: S611
        asset_match = (asset_match & guard) | Q(pk__in=history)
    matched_assets = list(assets_qs.filter(asset_match).order_by("name", "pk")[: MAX_LOOKUP_ASSETS + 1])
    if user is not None:
        redact_assets(matched_assets, user)  # in memory only, never saved

    found: dict[str, dict] = {}
    addresses: dict[str, set[str]] = {}

    def entry_for(identity: _Identity) -> dict | None:
        if identity.key not in found:
            if len(found) >= MAX_LOOKUP_ASSETS:
                result["truncated"] = True
                return None
            found[identity.key] = {
                "key": identity.key, "source": identity.source, "object_type": identity.object_type,
                "object_id": identity.object_id, "strong": identity.strong, "owner_type": identity.type_label,
                "name": identity.name, "names": [], "identifiers": {}, "deleted": None, "asset_id": None,
                "addresses": [], "at": [], "asset": None, "_identity": identity,
            }
            addresses[identity.key] = set()
        return found[identity.key]

    asset_keys = {}
    for asset in matched_assets[:MAX_LOOKUP_ASSETS]:
        source = NATIVE_LABEL if asset.source.source_type == SourceTypeChoices.NETBOX else asset.source.name
        identity = _Identity(source, asset.name, _TYPE_LABELS.get(asset.object_type, ""), asset.object_type,
                             asset.object_id)
        if (item := entry_for(identity)) is None:
            break
        details = asset_details(asset)
        item.update(name=asset.name, asset_id=asset.pk, names=details["names"], deleted=details["deleted"],
                    asset=details)
        if asset.serial:
            item["identifiers"]["serial"] = {"value": asset.serial, "provider": "netbox"}
        item["identifiers"].update(asset.identifiers or {})
        asset_keys[(source, asset.object_type, asset.object_id)] = identity.key
    if len(matched_assets) > MAX_LOOKUP_ASSETS:
        result["truncated"] = True
    if len(rows) >= _MAX_LOOKUP_ROWS:
        result["truncated"] = True

    for ip, source_type, source_name, object_type, object_id, owner_type, owner_name, device, vm, idents in rows:
        source = NATIVE_LABEL if source_type == SourceTypeChoices.NETBOX else source_name
        name = owner_name or device or vm
        if object_id is not None and object_type:
            identity = _Identity(source, name, owner_type or "", object_type, object_id)
        elif name:
            identity = _Identity(source, name, owner_type or "")
        else:
            continue
        if (item := entry_for(identity)) is None:
            continue
        if name and not item["name"]:
            item["name"] = name
        for key, value in (idents or {}).items():
            item["identifiers"].setdefault(key, value)
        addresses[identity.key].add(ip)

    # Addresses of matched assets that never carried the searched text (e.g. found by a former name).
    strong = [(k, i) for k, i in found.items() if i["strong"] and not addresses[k]]
    if strong:
        match = Q()
        for _key, item in strong:
            match |= Q(owner_object_type=item["object_type"], owner_object_id=item["object_id"])
        for ip, object_type, object_id in (
            events.filter(match, source__source_type=SourceTypeChoices.NETBOX)
            .values_list("ip_address", "owner_object_type", "owner_object_id").distinct()[:_MAX_LOOKUP_ROWS]
        ):
            if key := asset_keys.get((NATIVE_LABEL, object_type, object_id)):
                addresses[key].add(ip)

    all_addresses = sorted({ip for ips in addresses.values() for ip in ips})
    if len(all_addresses) > MAX_LOOKUP_ADDRESSES:
        result["truncated"] = True
        all_addresses = all_addresses[:MAX_LOOKUP_ADDRESSES]
    derived = {}
    for ip in all_addresses:
        periods_raw, _undated = _derive_periods(_timeline(ip, user, None, ""))
        derived[ip] = [p.as_dict(i) for i, p in enumerate(periods_raw)]

    for key, item in found.items():
        identity = item.pop("_identity")
        if not item["names"]:
            item["names"] = _names_from_periods(
                [p for ip in addresses[key] if ip in derived for p in derived[ip] if _belongs(p, identity)]
            )
        for ip in sorted(addresses[key]):
            if ip not in derived:
                continue
            mine = [p for p in derived[ip] if _belongs(p, identity)]
            if not mine:
                continue
            item["addresses"].append({"ip_address": ip, "periods": mine})
            if at is not None:
                state = _resolve_at(derived[ip], at)
                held = [p for p in mine if p["id"] in state["periods"]]
                if held:
                    item["at"].append({"ip_address": ip, "status": state["status"], "periods": [p["id"] for p in held]})
        result["assets"].append(item)
    return result, derived


def _belongs(period: dict, identity: _Identity) -> bool:
    if not period["owner_known"]:
        return False
    if period["owner_key"] == identity.key:
        return True
    if identity.strong:
        return (period["owner_object_type"], period["owner_object_id"]) == (identity.object_type, identity.object_id)
    return period["source"] == identity.source and identity.name.lower() in {n.lower() for n in period["names"]}


def _names_from_periods(periods: list[dict]) -> list[dict]:
    names: dict[str, dict] = {}
    for period in periods:
        for name in period["names"]:
            entry = names.setdefault(name, {"name": name, "first_seen": period["start"], "last_seen": None,
                                            "evidence": "event"})
            evidence = period.get("name_evidence", {}).get(name, "event")
            if _NAME_EVIDENCE_RANK[evidence] > _NAME_EVIDENCE_RANK[entry["evidence"]]:
                entry["evidence"] = evidence
            entry["first_seen"] = min(entry["first_seen"], period["start"])
            last = period["last_seen"] or period["start"]
            entry["last_seen"] = last if entry["last_seen"] is None else max(entry["last_seen"], last)
    return sorted(names.values(), key=lambda n: n["first_seen"])
