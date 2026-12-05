"""
Snapshot semantics (OP-17) for every user-facing read: one rule, batched.

A value taken from the live inventory (provenance ``current``) is a *current* detail. It is shown only
when the user may view the object it was read from (NetBox's own ``restrict(user, "view")``); names
recorded at change time, resolved from the changelog or supplied by a source are history and follow
the event / asset permission (OPERATIONAL_DESIGN.md, principle 6).

The rule is decided per part:

- ``owner``: the device / virtual machine (owner name, device / VM name, owner object, owner identifiers).
  A hidden owner hides every other part as well and reports the provenance as ``unknown``;
- ``interface``: the interface / VM interface (interface name, assigned object; the MAC address of a stored
  event goes with its interface);
- ``cluster``: the cluster (name and id);
- ``mac``: the MAC address object (live changelog entries only).

An object that no longer exists has no current details to protect, but a stored current-derived value
for it cannot be verified either: a missing object counts as not visible.

``user=None`` (internal callers) and superusers are not filtered. Every check costs at most one query per
model per batch, never one per row. The SQL guards (``*_guard``) express the same rule for filters, so a
hidden value can neither be displayed nor matched by a search.
"""

from django.db.models import Case, F, Q, Value, When

from ..choices import EvidenceChoices, ProvenanceChoices
from .history_state import CLUSTER, DEVICE, INTERFACE, MACADDRESS, VIRTUAL_MACHINE, VMINTERFACE

__all__ = (
    "ASSET_CURRENT_FIELDS",
    "EVENT_PART_FIELDS",
    "OWNER",
    "asset_guard",
    "asset_ordering_guards",
    "can_view_deleted_by",
    "event_field_guards",
    "event_guard",
    "event_ordering_guards",
    "guard_ordering",
    "hidden_assets",
    "hidden_parts",
    "redact_asset",
    "redact_assets",
    "redact_event_entries",
    "redact_events",
    "stored_parts",
    "unrestricted",
)

OWNER, INTERFACE_PART, CLUSTER_PART, MAC_PART = "owner", "interface", "cluster", "mac"
OWNER_LABELS = (DEVICE, VIRTUAL_MACHINE)
INTERFACE_LABELS = (INTERFACE, VMINTERFACE)

#: Stored event columns blanked per hidden part (model field names; also the events API representation).
EVENT_PART_FIELDS = {
    OWNER: {
        "owner_name": "", "device_name": "", "virtual_machine_name": "", "owner_object_type": "",
        "owner_object_id": None, "owner_identifiers": {},
    },
    INTERFACE_PART: {"interface_name": "", "mac_address": "", "assigned_object_type": "", "assigned_object_id": None},
    CLUSTER_PART: {"cluster_name": "", "cluster_id": None},
}

#: Timeline entry keys blanked per hidden part (services.timeline entries).
ENTRY_PART_FIELDS = {
    OWNER: {"owner_name": "", "owner_object_type": "", "owner_object_id": None},
    INTERFACE_PART: {"interface_name": "", "mac_address": ""},
    CLUSTER_PART: {"cluster": ""},
    MAC_PART: {"mac_address": ""},
}

#: Live changelog entries carry the MAC address as its own part (the MAC address object).
LIVE_PART_FIELDS = {**ENTRY_PART_FIELDS, INTERFACE_PART: {"interface_name": ""}}

#: HistoricalAsset columns that mirror the current inventory while the object exists (M1).
ASSET_CURRENT_FIELDS = {
    "name": "", "serial": "", "identifiers": {}, "site_name": "", "location_name": "", "tenant_name": "",
    "role_name": "", "status": "", "cluster_name": "", "cluster_id": None,
}
#: Asset name evidence read from the live inventory (current details); others are history.
_CURRENT_NAME_EVIDENCE = frozenset((EvidenceChoices.OBSERVED, ProvenanceChoices.CURRENT))

#: Filterable event columns -> the part whose visibility governs them.
_FIELD_PARTS = {
    "owner_name": OWNER, "device_name": OWNER, "virtual_machine_name": OWNER,
    "interface_name": INTERFACE_PART, "mac_address": INTERFACE_PART,
    "cluster_name": CLUSTER_PART,
}
#: Filterable asset columns hidden for present objects the user may not view.
ASSET_GUARDED_FIELDS = frozenset(f for f in ASSET_CURRENT_FIELDS if f != "identifiers")


def unrestricted(user) -> bool:
    return user is None or bool(getattr(user, "is_superuser", False))


def _models() -> dict:
    from dcim.models import Device, Interface, MACAddress
    from virtualization.models import Cluster, VirtualMachine, VMInterface

    return {
        DEVICE: Device, VIRTUAL_MACHINE: VirtualMachine, CLUSTER: Cluster, MACADDRESS: MACAddress,
        INTERFACE: Interface, VMINTERFACE: VMInterface,
    }


def visible_keys(user, keys) -> set:
    """The ``(model label, pk)`` keys whose object exists and ``user`` may view (one query per model)."""
    models = _models()
    wanted: dict[str, set[int]] = {}
    for key in keys:
        if key is None:
            continue
        label, pk = key
        if label in models and pk is not None:
            wanted.setdefault(label, set()).add(pk)
    return {
        (label, pk)
        for label, ids in wanted.items()
        for pk in models[label].objects.restrict(user, "view").filter(pk__in=ids).values_list("pk", flat=True)
    }


def hidden_parts(parts_list, user) -> list[set]:
    """
    Per row, the parts ``user`` may not see. ``parts_list`` holds one ``{part: (label, pk) | None}`` per row
    (``None``: the object cannot be identified, hence not verifiable). A hidden owner hides every part.
    """
    parts_list = list(parts_list)
    if unrestricted(user):
        return [set() for _parts in parts_list]
    visible = visible_keys(user, (key for parts in parts_list for key in parts.values()))
    result = []
    for parts in parts_list:
        hidden = {part for part, key in parts.items() if key is None or key not in visible}
        if OWNER in hidden:
            hidden |= set(parts) | {OWNER, INTERFACE_PART, CLUSTER_PART, MAC_PART}
        result.append(hidden)
    return result


def _get(row, name, default=None):
    return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)


def _set(row, name, value) -> None:
    if isinstance(row, dict):
        if name in row:
            row[name] = value
    else:
        setattr(row, name, value)


def _key(label, pk, allowed) -> tuple | None:
    return (label, pk) if label in allowed and pk is not None else None


def stored_parts(row) -> dict:
    """
    ``{part: key}`` of a stored event (instance or values dict with model field names) whose names came from
    the live inventory; empty for history (recorded / changelog / source / blank provenance).
    """
    if _get(row, "identity_provenance") != ProvenanceChoices.CURRENT:
        return {}
    parts = {}
    if any(_get(row, f) for f in ("owner_name", "device_name", "virtual_machine_name", "owner_identifiers")) or (
        _get(row, "owner_object_id") is not None
    ):
        parts[OWNER] = _key(_get(row, "owner_object_type"), _get(row, "owner_object_id"), OWNER_LABELS)
    if _get(row, "interface_name") or _get(row, "mac_address") or _get(row, "assigned_object_id") is not None:
        parts[INTERFACE_PART] = _key(
            _get(row, "assigned_object_type"), _get(row, "assigned_object_id"), INTERFACE_LABELS
        )
    if _get(row, "cluster_name") or _get(row, "cluster_id") is not None:
        parts[CLUSTER_PART] = _key(CLUSTER, _get(row, "cluster_id"), (CLUSTER,))
    return parts


def _apply(row, hidden: set, fields: dict, provenance_key: str) -> None:
    for part in hidden:
        for name, blank in fields.get(part, {}).items():
            _set(row, name, blank.copy() if isinstance(blank, dict) else blank)
    if OWNER in hidden:
        _set(row, provenance_key, ProvenanceChoices.UNKNOWN)


def redact_events(events, user, targets=None) -> None:
    """
    Blank the current details of stored events ``user`` may not see. ``targets`` (parallel to ``events``,
    e.g. serializer output dicts) receive the blanking instead of the events themselves.
    """
    events = list(events)
    targets = events if targets is None else list(targets)
    for target, hidden in zip(targets, hidden_parts((stored_parts(e) for e in events), user), strict=True):
        if hidden:
            _apply(target, hidden, EVENT_PART_FIELDS, "identity_provenance")


def redact_event_entries(events, entries, user) -> None:
    """Blank the current details of timeline entries built from stored ``events`` (parallel lists)."""
    events = list(events)
    for entry, hidden in zip(entries, hidden_parts((stored_parts(e) for e in events), user), strict=True):
        if hidden:
            _apply(entry, hidden, ENTRY_PART_FIELDS, "provenance")


def redact_live_entries(entries, current_details, user) -> None:
    """Blank the current details of live changelog entries (``current_details`` parallel to ``entries``)."""
    for entry, hidden in zip(entries, hidden_parts(current_details, user), strict=True):
        if hidden:
            _apply(entry, hidden, LIVE_PART_FIELDS, "provenance")


# SQL guards ------------------------------------------------------------------------------------------------


def _visible_q(user, label_field, id_field, labels) -> Q:
    models = _models()
    query = Q(pk__in=[])
    for label in labels:
        query |= Q(**{label_field: label, f"{id_field}__in": models[label].objects.restrict(user, "view").values("pk")})
    return query


def event_guard(user, part) -> Q | None:
    """
    A HistoricalIPEvent filter true where ``part`` is shown to ``user`` (None: no restriction). History rows
    always qualify; current-provenance rows only where the owner (and the part's object) is visible.
    """
    if unrestricted(user):
        return None
    history = ~Q(identity_provenance=ProvenanceChoices.CURRENT)
    no_owner = Q(owner_name="", device_name="", virtual_machine_name="", owner_object_id__isnull=True) & (
        Q(owner_identifiers={}) | Q(owner_identifiers__isnull=True)
    )
    guard = no_owner | _visible_q(user, "owner_object_type", "owner_object_id", OWNER_LABELS)
    if part == INTERFACE_PART:
        guard &= Q(interface_name="", mac_address="", assigned_object_id__isnull=True) | _visible_q(
            user, "assigned_object_type", "assigned_object_id", INTERFACE_LABELS
        )
    elif part == CLUSTER_PART:
        guard &= Q(cluster_name="", cluster_id__isnull=True) | Q(
            cluster_id__in=_models()[CLUSTER].objects.restrict(user, "view").values("pk")
        )
    return history | guard


def event_field_guards(user) -> dict:
    """``{event field: guard Q}`` for the name columns derived from the live inventory ({} = unrestricted)."""
    if unrestricted(user):
        return {}
    guards = {part: event_guard(user, part) for part in set(_FIELD_PARTS.values())}
    return {field: guards[part] for field, part in _FIELD_PARTS.items()}


def asset_guard(user) -> Q | None:
    """
    A HistoricalAsset filter true where the current-detail columns are shown: the object no longer exists
    (deleted history) or ``user`` may view it. None: no restriction.
    """
    if unrestricted(user):
        return None
    models = _models()
    present_hidden = Q(pk__in=[])
    for label in OWNER_LABELS:
        model = models[label]
        present_hidden |= Q(object_type=label, object_id__in=model.objects.values("pk")) & ~Q(
            object_type=label, object_id__in=model.objects.restrict(user, "view").values("pk")
        )
    return ~present_hidden


def can_view_deleted_by(user) -> bool:
    """``deleted_by`` is a changelog user name: shown only with the changelog permission."""
    return user is None or user.has_perm("core.view_objectchange")


def event_ordering_guards(user) -> dict:
    """``{event field: guard Q}`` for every column a hidden part blanks ({} = unrestricted)."""
    if unrestricted(user):
        return {}
    guards = {part: event_guard(user, part) for part in EVENT_PART_FIELDS}
    return {field: guards[part] for part, fields in EVENT_PART_FIELDS.items() for field in fields}


def asset_ordering_guards(user) -> dict:
    """``{asset field: guard Q}`` for the current-detail columns and ``deleted_by`` ({} = unrestricted)."""
    if unrestricted(user):
        return {}
    guard = asset_guard(user)
    guards = dict.fromkeys(ASSET_CURRENT_FIELDS, guard)
    if not can_view_deleted_by(user):
        guards["deleted_by"] = Q(pk__in=[])
    return guards


def guard_ordering(queryset, guards: dict):
    """
    Order guarded columns by the value the user sees (blank where hidden), never by the stored value: the
    order against visible rows would otherwise bound a hidden value (security review R2-L1). A primary key
    tie-breaker keeps the order total once hidden values tie.
    """
    ordering = queryset.query.order_by
    if not guards or not ordering:
        return queryset
    aliases, terms = {}, []
    for term in ordering:
        name = term.lstrip("-") if isinstance(term, str) else None
        if name not in guards:
            terms.append(term)
            continue
        field = queryset.model._meta.get_field(name)
        blank = "" if field.empty_strings_allowed and not field.null else field.get_default()
        alias = f"_nih_order_{name}"
        aliases[alias] = Case(When(guards[name], then=F(name)), default=Value(blank, output_field=field),
                              output_field=field)
        terms.append(f"-{alias}" if term.startswith("-") else alias)
    if not aliases:
        return queryset
    if not any(isinstance(term, str) and term.lstrip("-") in ("pk", "id") for term in terms):
        terms.append("pk")
    return queryset.alias(**aliases).order_by(*terms)


def hidden_assets(assets, user) -> set:
    """PKs of ``assets`` whose object exists and ``user`` may not view (one query per model, two at most)."""
    assets = list(assets)
    if unrestricted(user) or not assets:
        return set()
    models = _models()
    hidden = set()
    for label in OWNER_LABELS:
        ids = {a.object_id for a in assets if a.object_type == label}
        if not ids:
            continue
        model = models[label]
        present = set(model.objects.filter(pk__in=ids).values_list("pk", flat=True))
        visible = set(model.objects.restrict(user, "view").filter(pk__in=present).values_list("pk", flat=True))
        hidden |= {a.pk for a in assets if a.object_type == label and a.object_id in present - visible}
    return hidden


def _history_names(names) -> list:
    return [
        n for n in (names if isinstance(names, list) else [])
        if isinstance(n, dict) and n.get("evidence") not in _CURRENT_NAME_EVIDENCE
    ]


def _history_statuses(statuses) -> list:
    # Statuses seeded from the live inventory carry no change id; those from the changelog do.
    return [s for s in (statuses if isinstance(statuses, list) else []) if isinstance(s, dict) and s.get("change_id")]


def redact_asset(target, hidden: bool, show_deleted_by: bool) -> None:
    """Blank one asset (instance or representation dict) as decided by redact_assets()."""
    if hidden:
        for name, blank in ASSET_CURRENT_FIELDS.items():
            _set(target, name, blank.copy() if isinstance(blank, dict) else blank)
        _set(target, "names", _history_names(_get(target, "names")))
        _set(target, "statuses", _history_statuses(_get(target, "statuses")))
    if not show_deleted_by:
        _set(target, "deleted_by", "")


def redact_assets(assets, user, targets=None) -> set:
    """
    M1: blank the current-detail columns of assets whose object exists and ``user`` may not view, and
    ``deleted_by`` without the changelog permission. Returns the hidden asset PKs.
    """
    assets = list(assets)
    targets = assets if targets is None else list(targets)
    hidden = hidden_assets(assets, user)
    show_deleted_by = can_view_deleted_by(user)
    for asset, target in zip(assets, targets, strict=True):
        redact_asset(target, asset.pk in hidden, show_deleted_by)
    return hidden
