"""
Bidirectional recovery lookup: an IP address -> the assets that held it, an asset -> the addresses it held.

Both directions return the same row shape (``RecoveryRow``, one per owner x address x VRF context) so one
table can show either. Everything is derived on demand from the user's restricted history
(services.ownership); nothing is stored and nothing is fabricated: a value without evidence is None / blank.
User documentation: docs/recovery-lookup.md.

Rules
- ``classify_recovery_query`` accepts one IP address (``/prefix`` allowed: the host address is used) or one
  asset text (name, former name, MAC address, host name / FQDN, UUID, serial, provider identifier). Timeline
  search syntax (``field:value``, a leading ``-``, quotes) is rejected, never reinterpreted.
- A row's ``name`` is the name recorded for that period stream (as of ``at`` when given), never a later name
  read from the live inventory.
- ``ownership``: ``confirmed`` (exact start from a recorded change or the change log, strong identity),
  ``observed`` (from observations only), ``inferred`` (imported / legacy / name-only evidence), ``ambiguous``
  (candidates at ``at`` or an overlap with another owner in the same VRF), ``unknown`` (owner not known).
- ``at=None`` never means "now": ``held_at`` is then None.
"""

import re

from django.utils.translation import gettext_lazy as _

from ..choices import EventTypeChoices as E
from ..choices import EvidenceChoices, ProvenanceChoices, SourceTypeChoices
from ..models import HistoricalIPEvent
from .normalize import RecordError, normalize_ip
from .ownership import (
    DEVICE,
    MAX_LOOKUP_ADDRESSES,
    NATIVE_LABEL,
    VIRTUAL_MACHINE,
    _assets_for,
    _derive_periods,
    _name_at,
    _names_from_periods,
    _overlaps,
    _present_objects,
    _resolve_at,
    _restricted,
    _same_owner,
    asset_details,
    lookup_assets,
    ownership,
)
from .query import FIELDS as QUERY_FIELDS
from .timeline import get_timelines
from .visibility import OWNER, event_guard, unrestricted

__all__ = ("MAX_QUERY_LENGTH", "MAX_ROWS", "asset_addresses", "classify_recovery_query", "recovery_lookup")

#: Longest accepted lookup text (asset names are at most 255 characters).
MAX_QUERY_LENGTH = 255
#: Bound on returned rows (each row is one owner x address x VRF context).
MAX_ROWS = 500
_MAX_VRF_ID = 2**63 - 1

TOO_LONG = _("Enter at most {limit} characters.")
SEARCH_SYNTAX = _(
    "The recovery lookup takes one IP address or one asset name, MAC address, host name or identifier. "
    "Search syntax such as field:value, quotes or a leading '-' belongs to the timeline search."
)

_QUALIFIER = re.compile(r"^([A-Za-z]+):")
_ASSET_TYPES = {DEVICE: "device", VIRTUAL_MACHINE: "virtual_machine"}
_OWNER_TYPES = {"device": "device", "virtualmachine": "virtual_machine"}
_STRONG_PROVENANCE = frozenset((ProvenanceChoices.RECORDED, ProvenanceChoices.CHANGELOG))
_UNVERIFIED_PROVENANCE = frozenset((ProvenanceChoices.CURRENT, ProvenanceChoices.UNKNOWN))
_RELEASE_REASONS = frozenset(("unassigned", "deleted", "moved_away", "reassigned", "owner_changed"))


def classify_recovery_query(text) -> tuple[str, str]:
    """``("ip", host address)`` | ``("asset", text)`` | ``("empty", "")`` | ``("invalid", message)``."""
    text = (text or "").strip()
    if not text:
        return "empty", ""
    if len(text) > MAX_QUERY_LENGTH:
        return "invalid", str(TOO_LONG).format(limit=MAX_QUERY_LENGTH)
    if '"' in text or "'" in text:
        return "invalid", str(SEARCH_SYNTAX)
    for token in text.split():
        match = _QUALIFIER.match(token)
        if token.startswith("-") or (match and match.group(1).lower() in QUERY_FIELDS):
            return "invalid", str(SEARCH_SYNTAX)
    # Only dotted / colon notation is an address: a bare number (e.g. a serial) is asset text.
    if (" " not in text) and ("." in text or ":" in text):
        try:
            return "ip", normalize_ip(text)[0]
        except RecordError:
            pass
    return "asset", text


def _resolve_vrf(user, vrf_id):
    """(requested, vrf id as asked or None, VRF or None). A malformed, unknown or hidden id gives no VRF."""
    from ipam.models import VRF

    raw = "" if vrf_id is None else str(vrf_id).strip()
    if not raw:
        return False, None, None
    if not raw.isascii() or not raw.isdigit() or int(raw) > _MAX_VRF_ID:
        return True, None, None
    queryset = VRF.objects.all() if user is None else VRF.objects.restrict(user, "view")
    return True, int(raw), queryset.filter(pk=int(raw)).first()


def _empty_result(text, kind, at) -> dict:
    return {
        "query": (text or "").strip(), "kind": kind, "error": "", "at": at, "truncated": False,
        "ip_address": "", "vrfs": [], "scope_vrf_id": None, "rows": [], "assets": [],
    }


def recovery_lookup(text, user, at=None, vrf_id=None) -> dict:
    """
    One lookup for both directions, as ``user`` may see it (``user=None``: unrestricted, internal use only).
    ``vrf_id`` narrows to one NetBox VRF; an unknown or hidden id gives no rows (indistinguishable).
    """
    kind, value = classify_recovery_query(text)
    result = _empty_result(text, kind, at)
    if kind == "invalid":
        result["error"] = value
        return result
    if kind == "empty":
        return result
    requested, asked, scope = _resolve_vrf(user, vrf_id)
    result["scope_vrf_id"] = asked
    if kind == "ip":
        _ip_lookup(result, value, user, at, requested, scope)
    else:
        _asset_lookup(result, value, user, at, requested, scope)
    if len(result["rows"]) > MAX_ROWS:
        result["rows"] = result["rows"][:MAX_ROWS]
        result["truncated"] = True
    return result


# Contexts --------------------------------------------------------------------------------------------------


def _context_key(period: dict) -> tuple:
    return ("id", period["vrf_id"]) if period["vrf_id"] is not None else ("name", period["vrf"].lower())


def _vrf_rds(ids, user) -> dict:
    """VRF id -> RD for the VRFs ``user`` may view (one query)."""
    from ipam.models import VRF

    ids = {pk for pk in ids if pk is not None}
    if not ids:
        return {}
    queryset = VRF.objects.all() if user is None else VRF.objects.restrict(user, "view")
    return {pk: rd or "" for pk, rd in queryset.filter(pk__in=ids).values_list("pk", "rd")}


def _contexts(periods: list[dict]) -> dict[tuple, list[dict]]:
    contexts: dict[tuple, list[dict]] = {}
    for period in periods:
        contexts.setdefault(_context_key(period), []).append(period)
    return contexts


def _in_scope(period: dict, scope) -> bool:
    if period["vrf_id"] is not None:
        return period["vrf_id"] == scope.pk
    return period["vrf"].lower() in {scope.name.lower(), (scope.rd or "").lower()} - {""}


# IP -> assets ----------------------------------------------------------------------------------------------


def _ip_lookup(result, ip, user, at, requested, scope) -> None:
    result["ip_address"] = ip
    full = ownership(ip, user, at=at)
    contexts = _contexts(full["periods"])
    rds = _vrf_rds((key[1] for key in contexts if key[0] == "id"), user)
    owners = {owner["key"]: owner for owner in full["owners"]}
    if requested:
        if scope is None:
            rows = []
        else:
            scoped = ownership(ip, user, scope_vrf=scope, at=at)
            owners.update({owner["key"]: owner for owner in scoped["owners"]})
            context = {"vrf_id": scope.pk, "vrf": scope.name, "rd": scope.rd or ""}
            rows = _rows(ip, context, scoped["periods"], scoped["periods"], at, _owner_info(owners, user))
    else:
        rows = []
    vrfs = []
    for _key, periods in contexts.items():
        first = periods[0]
        context = {"vrf_id": first["vrf_id"], "vrf": first["vrf"], "rd": rds.get(first["vrf_id"], "")}
        context_rows = _rows(ip, context, periods, periods, at, _owner_info(owners, user))
        vrfs.append({**context, "candidates": sum(1 for row in context_rows if row["owner_known"])})
        if not requested:
            rows.extend(context_rows)
    result["vrfs"] = sorted(vrfs, key=lambda v: (v["vrf_id"] is not None, v["vrf"].lower(), v["vrf_id"] or 0))
    result["rows"] = rows


def _owner_info(owners: dict, user):
    def info(owner_key: str, _group: list) -> dict:
        owner = owners.get(owner_key)
        if owner is None or owner["present"] is None:
            details = (owner or {}).get("asset") or {}
            return {"present": None, **_details(details)}
        details = owner.get("asset") or {}
        return {"present": _present(owner["present"], details.get("deleted"), user), **_details(details)}

    return info


def _details(details: dict) -> dict:
    return {
        "asset_pk": details.get("asset_pk"), "site": details.get("site", ""), "tenant": details.get("tenant", ""),
        "asset_cluster": details.get("cluster", ""), "identifiers": details.get("identifiers", []),
        "deleted": details.get("deleted"),
    }


def _present(visible: bool, deleted, user) -> bool | None:
    """True: exists and viewable; False: deleted (or gone, for unrestricted callers); None: cannot tell."""
    if visible:
        return True
    if deleted or unrestricted(user):
        return False
    return None  # a hidden object must look the same as one without any deletion record


# Asset -> IPs ----------------------------------------------------------------------------------------------


def _asset_lookup(result, text, user, at, requested, scope) -> None:
    found, derived = lookup_assets(text, user, at)
    result["assets"], result["truncated"] = found["assets"], found["truncated"]
    if requested and scope is None:
        return
    native_keys = set()
    for item in found["assets"]:
        for address in item["addresses"]:
            native_keys |= {
                (p["owner_object_type"], p["owner_object_id"]) for p in address["periods"]
                if p["source"] == NATIVE_LABEL and p["owner_object_type"] in _ASSET_TYPES
                and p["owner_object_id"] is not None
            }
    present = _present_objects(native_keys, user)
    assets = _assets_for(native_keys, user)
    details = {key: asset_details(asset) for key, asset in assets.items()}
    rds = _vrf_rds(
        (p["vrf_id"] for item in found["assets"] for a in item["addresses"] for p in a["periods"]), user
    )

    def info(owner_key: str, group: list) -> dict:
        # The row's own owner (review F1): never the first period of another owner at the same address.
        key = (group[0]["owner_object_type"], group[0]["owner_object_id"])
        if key not in native_keys:
            return {"present": None, **_details({})}
        asset = details.get(key, {})
        return {"present": _present(key in present, asset.get("deleted"), user), **_details(asset)}

    rows, seen = [], set()
    for item in found["assets"]:
        for address in item["addresses"]:
            ip = address["ip_address"]
            for key, periods in _contexts(address["periods"]).items():
                if scope is not None and not all(_in_scope(p, scope) for p in periods):
                    continue
                first = periods[0]
                context = {"vrf_id": first["vrf_id"], "vrf": first["vrf"], "rd": rds.get(first["vrf_id"], "")}
                everything = [p for p in derived.get(ip, []) if _context_key(p) == key]
                for row in _rows(ip, context, periods, everything, at, info):
                    # A name-only identity also matches another asset's periods: one row per owner and address.
                    if (marker := (ip, key, row["owner_key"])) not in seen:
                        seen.add(marker)
                        rows.append(row)
    rows.sort(key=lambda r: (r["ip_address"], r["vrf"].lower(), r["first_seen"]))
    result["rows"] = rows


def asset_addresses(asset, user) -> dict:
    """
    The addresses one historical asset held, by its persistent identity: events of the asset's own source
    whose owner is the asset's object (``owner_object_type`` / ``owner_object_id``, indexed). Never by name,
    so a renamed asset keeps its addresses, a reused host name never borrows another asset's, and imported
    records (which carry no NetBox object identity) are not attributed to it; they still count as other
    owners when a row's overlaps and periods are derived. Same rows as the recovery lookup (``RecoveryRow``,
    one per address x VRF context of this asset), from the user's restricted history only.

    ``asset`` must come from the user's restricted queryset and already be redacted (as on the asset page).
    ``truncated`` is True when the asset held more than ``MAX_LOOKUP_ADDRESSES`` addresses (the first ones in
    address order are shown); it is never reported as "no address".
    """
    result = {"rows": [], "truncated": False}
    native = asset.source.source_type == SourceTypeChoices.NETBOX
    label = NATIVE_LABEL if native else asset.source.name
    key = (asset.object_type, asset.object_id)
    events = _restricted(HistoricalIPEvent, user)
    if (owner_visible := event_guard(user, OWNER)) is not None:
        events = events.filter(owner_visible)  # as in the recovery lookup: a hidden owner never matches
    ips = list(
        events.filter(source_id=asset.source_id, owner_object_type=asset.object_type, owner_object_id=asset.object_id)
        .order_by("ip_address").values_list("ip_address", flat=True).distinct()[: MAX_LOOKUP_ADDRESSES + 1]
    )
    if len(ips) > MAX_LOOKUP_ADDRESSES:
        result["truncated"] = True
        ips = ips[:MAX_LOOKUP_ADDRESSES]
    if not ips:
        return result

    held = {}
    for ip, entries in get_timelines(ips, user).items():  # one read for all addresses (no per-address queries)
        periods_raw, _undated = _derive_periods(entries)
        periods = [p.as_dict(i) for i, p in enumerate(periods_raw)]
        mine = [
            p for p in periods
            if p["owner_known"] and p["source"] == label and (p["owner_object_type"], p["owner_object_id"]) == key
        ]
        if mine:
            held[ip] = (mine, periods)

    present = _present_objects({key}, user) if native and asset.object_type in _ASSET_TYPES else {}
    details = asset_details(asset)
    rds = _vrf_rds((p["vrf_id"] for mine, _all in held.values() for p in mine), user)

    def info(_owner_key: str, _group: list) -> dict:
        if not native or asset.object_type not in _ASSET_TYPES:
            return {"present": None, **_details(details)}
        return {"present": _present(key in present, details.get("deleted"), user), **_details(details)}

    rows = []
    for ip, (mine, periods) in held.items():
        for context_key, context_periods in _contexts(mine).items():
            first = context_periods[0]
            context = {"vrf_id": first["vrf_id"], "vrf": first["vrf"], "rd": rds.get(first["vrf_id"], "")}
            everything = [p for p in periods if _context_key(p) == context_key]
            rows.extend(_rows(ip, context, context_periods, everything, None, info))
    rows.sort(key=lambda r: (r["ip_address"], r["vrf"].lower(), r["first_seen"]))
    result["rows"] = rows
    return result


# Rows ------------------------------------------------------------------------------------------------------


def _rows(ip, context, periods, context_periods, at, info) -> list[dict]:
    """One row per owner of ``periods`` (all in one VRF context); ``context_periods`` hold every owner."""
    groups: dict[str, list[dict]] = {}
    for period in periods:
        groups.setdefault(period["owner_key"] if period["owner_known"] else "", []).append(period)
    state = _resolve_at(context_periods, at) if at is not None else None
    rows = [_row(ip, context, group, context_periods, at, state, info(key, group)) for key, group in groups.items()]
    rows.sort(key=lambda r: r["first_seen"])
    return rows


def _focus(periods: list[dict], at) -> dict:
    """The period a row describes: the one held at ``at`` (else the latest before it), or the latest."""
    if at is None:
        return periods[-1]
    for period in periods:
        if period["start"] <= at and (period["end"] is None or at < period["end"]):
            return period
    before = [p for p in periods if p["start"] <= at]
    return before[-1] if before else periods[0]


def _recorded_name(periods: list[dict]) -> str:
    """The latest name recorded at change time or supplied by a source; else the latest name at all."""
    for period in reversed(periods):
        evidence = period.get("name_evidence") or {}
        for item in reversed(period.get("name_history") or []):
            if evidence.get(item["name"]) in ("change", "imported"):
                return item["name"]
    return periods[-1]["owner_name"]


def _observed(ref: dict | None) -> bool:
    return bool(ref) and (ref.get("evidence") == EvidenceChoices.OBSERVED or ref.get("event_type") == E.OBSERVED)


def _confirmed_boundary(ref: dict | None, exact: bool) -> bool:
    """An exact boundary evidenced by a recorded or imported event (not an observation or current value)."""
    return bool(ref) and exact and not _observed(ref) and ref.get("provenance") not in _UNVERIFIED_PROVENANCE


def _ownership_class(focus: dict, known: bool, ambiguous: bool) -> str:
    if not known:
        return "unknown"
    if ambiguous:
        return "ambiguous"
    start = focus["start_event"]
    if _observed(start):
        return "observed"
    strong_evidence = start.get("provenance") in _STRONG_PROVENANCE or (
        start.get("evidence") == EvidenceChoices.CHANGE and start.get("provenance") not in _UNVERIFIED_PROVENANCE
    )
    if focus["confidence"] == "strong" and focus["start_exact"] and strong_evidence:
        return "confirmed"
    return "inferred"


def _row(ip, context, periods, context_periods, at, state, info) -> dict:
    known = periods[0]["owner_known"]
    keys = {p["owner_key"] for p in periods}
    ids = {p["id"] for p in periods}
    focus = _focus(periods, at)
    overlap = known and any(
        other["owner_known"] and other["owner_key"] not in keys and not _same_owner(period, other)
        and _overlaps(period, other)
        for period in periods for other in context_periods
    )
    held_at, involved = None, False
    if state is not None:
        involved = bool(ids & set(state["periods"]))
        if state["status"] == "owner":
            held_at = state["owner"]["key"] in keys if state["owner"]["key"] else involved
        elif state["status"] == "candidates":
            held_at = None if involved else False
        elif state["status"] == "unassigned":
            held_at = False
    ambiguous = overlap or (state is not None and state["status"] == "candidates" and involved)
    name = (_name_at(focus, at) if at is not None else _recorded_name(periods)) if known else ""
    object_type = focus["owner_object_type"] if known else ""
    clusters = [p["cluster"] for p in periods if p["cluster"]]
    last_seen = [p["last_seen"] or p["start"] for p in periods]
    confirmed = [p["last_confirmed"] for p in periods if p["last_confirmed"] is not None]
    end_ref = focus["end_event"]
    released = (
        focus["end"] if end_ref and focus["end_reason"] in _RELEASE_REASONS
        and _confirmed_boundary(end_ref, focus["end_exact"]) else None
    )
    return {
        "ip_address": ip, **context,
        "source": focus["source"],
        "owner_key": focus["owner_key"] if known else "",
        "owner_known": known,
        "name": name,
        "names": _names_from_periods(periods) if known else [],
        "asset_type": _ASSET_TYPES.get(object_type) or (_OWNER_TYPES.get(focus["owner_type"], "") if known else ""),
        "object_type": object_type,
        "object_id": focus["owner_object_id"] if known else None,
        "asset_pk": info["asset_pk"] if known else None,
        "cluster": clusters[-1] if clusters else info["asset_cluster"],
        "site": info["site"],
        "tenant": info["tenant"],
        "interfaces": list(dict.fromkeys(i for p in periods for i in p["interfaces"])),
        "mac_addresses": list(dict.fromkeys(m for p in periods for m in p.get("mac_addresses", []))),
        "identifiers": info["identifiers"] if known else [],
        "periods": periods,
        "first_seen": min(p["start"] for p in periods),
        "last_seen": max(last_seen),
        "last_confirmed": max(confirmed) if confirmed else None,
        "assigned_at": focus["start"] if _confirmed_boundary(focus["start_event"], focus["start_exact"]) else None,
        "released_at": released,
        # The period described ends (exactly or "at or before"); None = no end recorded (review F2).
        "ended_at": focus["end"], "end_exact": bool(focus["end_exact"]),
        "present": info["present"] if known else None,
        "deleted": info["deleted"] if known else None,
        "ownership": _ownership_class(focus, known, ambiguous),
        "confidence": focus["confidence"],
        "held_at": held_at,
    }
