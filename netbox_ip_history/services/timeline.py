"""
Timeline assembly and NetBox ObjectChange interpretation.

``ObjectLookup`` resolves every NetBox object referenced by a batch of ObjectChange
payloads with a fixed number of queries (no per-row lookups), so rendering a timeline
costs O(1) queries regardless of how many events it contains. Pass ``resolve=False`` to
interpret payloads purely from their own content (e.g. changelog exports from another
NetBox instance, whose object IDs mean nothing locally).
"""

from collections.abc import Iterable
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Count, F, Func, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower
from django.db.models.lookups import In

from ..choices import EventTypeChoices, EvidenceChoices, SourceTypeChoices
from ..models import GLOBAL_VRF, HistoricalIPEvent
from .history_state import HistoryResolver
from .normalize import RecordError, normalize_ip

__all__ = (
    "ObjectLookup",
    "change_details",
    "classify_event_type",
    "compare_sources",
    "describe_change",
    "describe_facts",
    "extract_ip_from_change",
    "filter_events",
    "get_timeline",
    "native_events",
    "native_vrf_identity",
    "owner_type",
    "pending_native_changes",
    "resolve_assigned_object_type",
    "search_entries",
    "search_events",
)

INTERFACE = "interface"
VMINTERFACE = "vminterface"
FHRPGROUP = "fhrpgroup"
_OWNER_TYPES = {INTERFACE: "device", VMINTERFACE: "virtualmachine", FHRPGROUP: "fhrpgroup"}
_EVENT_LABELS = {value: label for value, label, *_ in EventTypeChoices.CHOICES}


def _get(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _name(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("display") or "")
    return value if isinstance(value, str) else ""


def _split_repr(text: str) -> tuple[str, str]:
    """Split NetBox interface representations ("host > iface" / "host: iface")."""
    text = str(text or "").strip()
    for separator in (" > ", ": "):
        if separator in text:
            host, iface = text.split(separator, 1)
            return host.strip(), iface.strip()
    return "", text


def status_label(value) -> str:
    if isinstance(value, dict):
        return str(value.get("label") or value.get("value") or "")
    return str(value or "")


def extract_ip_from_change(change) -> tuple[str | None, int | None]:
    """Return the canonical (ip, prefix_length) an ipaddress ObjectChange refers to."""
    candidates = [
        payload.get("address")
        for payload in (_get(change, "postchange_data"), _get(change, "prechange_data"))
        if isinstance(payload, dict) and payload.get("address")
    ]
    candidates.append(_get(change, "object_repr"))
    for value in candidates:
        if not value:
            continue
        try:
            return normalize_ip(value)
        except RecordError:
            continue
    return None, None


class ObjectLookup:
    """
    Batch resolver for object IDs referenced by ObjectChange payloads.

    ``interfaces=False`` skips the assigned-interface tables: callers that pass a HistoryResolver to
    describe_change() resolve interfaces and their owners as of the change time there instead.
    """

    def __init__(self, payloads: Iterable[dict] = (), resolve: bool = True, interfaces: bool = True):
        self.resolve = resolve
        self.load_interfaces = interfaces
        self.content_types: dict[int, str] = {}
        self.interfaces: dict[int, tuple[str, str]] = {}
        self.vminterfaces: dict[int, tuple[str, str]] = {}
        self.devices: dict[int, str] = {}
        self.virtual_machines: dict[int, str] = {}
        self.vrfs: dict[int, str] = {}
        self.vrf_rds: dict[int, str] = {}
        self.tenants: dict[int, str] = {}
        self.device_names: set[str] = set()
        self.vm_names: set[str] = set()
        # Parent (device / VM) id per assigned interface, keyed by (INTERFACE | VMINTERFACE, interface id).
        # Filled for interfaces that still exist; classify_event_type() then tells same-named parents apart.
        self.parent_ids: dict[tuple[str, int], int] = {}
        if resolve:
            self._prefetch([p for p in payloads if isinstance(p, dict)])

    def _prefetch(self, payloads: list[dict]) -> None:
        from core.models import ObjectChange
        from dcim.models import Device, Interface
        from ipam.models import VRF
        from tenancy.models import Tenant
        from virtualization.models import VirtualMachine, VMInterface

        ct_ids, assigned, devices, vms, vrfs, tenants = set(), set(), set(), set(), set(), set()
        for payload in payloads:
            for key in ("assigned_object_type", "assigned_object_type_id"):
                if isinstance(payload.get(key), int):
                    ct_ids.add(payload[key])
            if isinstance(payload.get("assigned_object_id"), int):
                assigned.add(payload["assigned_object_id"])
            for key, bucket in (
                ("device", devices), ("host", devices), ("virtual_machine", vms), ("vrf", vrfs), ("tenant", tenants)
            ):
                if isinstance(payload.get(key), int):
                    bucket.add(payload[key])

        if ct_ids:
            self.content_types = {ct.pk: ct.model for ct in ContentType.objects.filter(pk__in=ct_ids)}
        if assigned and self.load_interfaces:
            for pk, parent, dev, name in Interface.objects.filter(pk__in=assigned).values_list(
                "pk", "device_id", "device__name", "name"
            ):
                self.interfaces[pk] = (dev or "", name)
                if parent is not None:
                    self.parent_ids[(INTERFACE, pk)] = parent
            for pk, parent, vm, name in VMInterface.objects.filter(pk__in=assigned).values_list(
                "pk", "virtual_machine_id", "virtual_machine__name", "name"
            ):
                self.vminterfaces[pk] = (vm or "", name)
                if parent is not None:
                    self.parent_ids[(VMINTERFACE, pk)] = parent
            # Interfaces deleted since the change: fall back to their own last changelog entry.
            # Intersection, not union: dcim and virtualization interface PKs overlap, so an ID
            # found in one table may still be a deleted object of the other type. Each changelog
            # row only fills its own model's table, and only where that table has no entry.
            missing = assigned - (self.interfaces.keys() & self.vminterfaces.keys())
            if missing:
                last_changes = (
                    ObjectChange.objects.filter(
                        changed_object_type__model__in=(INTERFACE, VMINTERFACE), changed_object_id__in=missing
                    )
                    .order_by("changed_object_type_id", "changed_object_id", "-time")
                    .distinct("changed_object_type_id", "changed_object_id")
                    .values_list("changed_object_type__model", "changed_object_id", "object_repr")
                )
                for model, pk, object_repr in last_changes:
                    target = self.interfaces if model == INTERFACE else self.vminterfaces
                    target.setdefault(pk, _split_repr(object_repr))
        if devices:
            self.devices = dict(Device.objects.filter(pk__in=devices).values_list("pk", "name"))
        if vms:
            self.virtual_machines = dict(VirtualMachine.objects.filter(pk__in=vms).values_list("pk", "name"))
        if vrfs:
            for pk, name, rd in VRF.objects.filter(pk__in=vrfs).values_list("pk", "name", "rd"):
                self.vrfs[pk] = name
                self.vrf_rds[pk] = rd or ""
        if tenants:
            self.tenants = dict(Tenant.objects.filter(pk__in=tenants).values_list("pk", "name"))
            # Tenants deleted since the change: their last changelog entry still names them.
            if missing_tenants := tenants - self.tenants.keys():
                deleted = (
                    ObjectChange.objects.filter(
                        changed_object_type__app_label="tenancy",
                        changed_object_type__model="tenant",
                        changed_object_id__in=missing_tenants,
                    )
                    .order_by("changed_object_id", "-time")
                    .distinct("changed_object_id")
                    .values_list("changed_object_id", "object_repr")
                )
                self.tenants.update(deleted)

        names = set()
        for payload in payloads:
            details = _raw_details(payload, self)
            names.update(n.lower() for n in (details["dns_name"], details["host_name"]) if n)
        if names:
            self.device_names = set(
                Device.objects.annotate(lname=Lower("name")).filter(lname__in=names).values_list("lname", flat=True)
            )
            self.vm_names = set(
                VirtualMachine.objects.annotate(lname=Lower("name"))
                .filter(lname__in=names)
                .values_list("lname", flat=True)
            )

    def is_device(self, name: str) -> bool:
        return bool(name) and name.lower() in self.device_names

    def is_vm(self, name: str) -> bool:
        return bool(name) and name.lower() in self.vm_names

    def parent_id(self, kind: str | None, interface_id) -> int | None:
        """Id of the device / VM owning an interface, if known (see ``parent_ids``)."""
        if not kind or not isinstance(interface_id, int) or isinstance(interface_id, bool):
            return None
        return self.parent_ids.get((kind, interface_id))


def _type_from_text(text: str) -> str | None:
    text = text.lower()
    if "vminterface" in text or "vm interface" in text or "virtualization" in text:
        return VMINTERFACE
    if "fhrp" in text:
        return FHRPGROUP
    if "interface" in text or "dcim" in text:
        return INTERFACE
    return None


def resolve_assigned_object_type(
    payload, lookup: ObjectLookup | None = None, change=None, hint: str = ""
) -> str | None:
    """Return 'interface', 'vminterface', 'fhrpgroup' or None for an ipaddress payload."""
    if not isinstance(payload, dict):
        return None
    lookup = lookup or ObjectLookup(resolve=False)

    for key in ("assigned_object_type", "assigned_object_type_id"):
        value = payload.get(key)
        if isinstance(value, int) and value in lookup.content_types:
            resolved = _type_from_text(lookup.content_types[value])
            if resolved:
                return resolved
        elif isinstance(value, dict):
            resolved = _type_from_text(f"{value.get('app_label', '')} {value.get('model') or value.get('name') or ''}")
            if resolved:
                return resolved
        elif isinstance(value, str) and value:
            resolved = _type_from_text(value)
            if resolved:
                return resolved

    assigned = payload.get("assigned_object")
    if isinstance(assigned, dict):
        url = str(assigned.get("url") or "").lower()
        if "/virtualization/interfaces/" in url:
            return VMINTERFACE
        if "/dcim/interfaces/" in url:
            return INTERFACE
        if "/fhrp-groups/" in url:
            return FHRPGROUP
        if "device" in assigned:
            return INTERFACE
        if "virtual_machine" in assigned:
            return VMINTERFACE

    if "device" in payload and "virtual_machine" not in payload:
        return INTERFACE
    if "virtual_machine" in payload and "device" not in payload:
        return VMINTERFACE

    if change is not None:
        for other in (_get(change, "prechange_data"), _get(change, "postchange_data")):
            if isinstance(other, dict) and other is not payload:
                resolved = resolve_assigned_object_type(other, lookup)
                if resolved:
                    return resolved

    assigned_id = payload.get("assigned_object_id")
    if assigned_id and hint:
        hint = hint.lower()
        if lookup.interfaces.get(assigned_id, ("", ""))[0].lower() == hint:
            return INTERFACE
        if lookup.vminterfaces.get(assigned_id, ("", ""))[0].lower() == hint:
            return VMINTERFACE
    return None


def _raw_details(payload: dict, lookup: ObjectLookup, change=None) -> dict[str, str]:
    """Host/interface/DNS/VRF/status from a payload, before name-based disambiguation."""
    host, iface = "", ""
    dns_name = str(payload.get("dns_name") or payload.get("hostname") or "")

    assigned = payload.get("assigned_object")
    if isinstance(assigned, dict):
        iface = _name(assigned)
        for key, table in (("virtual_machine", lookup.virtual_machines), ("device", lookup.devices)):
            value = assigned.get(key)
            host = (table.get(value, "") if isinstance(value, int) else _name(value)) or host
        if not host:
            host = _name(assigned.get("parent"))
    elif isinstance(assigned, str) and assigned:
        host, iface = _split_repr(assigned)

    if not host:
        for key in ("virtual_machine", "device", "host", "hostname", "server"):
            value = payload.get(key)
            if isinstance(value, int):
                table = lookup.virtual_machines if key in ("virtual_machine", "server") else lookup.devices
                value = table.get(value, "")
            host = _name(value)
            if host:
                break
    if not iface:
        iface = next((_name(payload.get(k)) for k in ("interface", "vminterface", "port") if _name(payload.get(k))), "")

    assigned_id = payload.get("assigned_object_id")
    if assigned_id and (not host or not iface):
        target = resolve_assigned_object_type(payload, lookup, change, hint=dns_name)
        if target is None and lookup.is_device(dns_name):
            target = INTERFACE
        candidates = {
            INTERFACE: [lookup.interfaces],
            VMINTERFACE: [lookup.vminterfaces],
            None: [lookup.interfaces, lookup.vminterfaces],
        }.get(target, [])
        for table in candidates:
            if assigned_id in table:
                owner, name = table[assigned_id]
                host, iface = host or owner, iface or name
                if host:
                    break

    vrf = payload.get("vrf")
    if isinstance(vrf, dict):
        vrf_name = str(vrf.get("name") or vrf.get("rd") or vrf.get("display") or "")
    elif isinstance(vrf, int):
        vrf_name = lookup.vrfs.get(vrf, "")
    else:
        vrf_name = vrf if isinstance(vrf, str) else ""
    if vrf_name.lower() == GLOBAL_VRF.lower():
        vrf_name = ""

    return {
        "host_name": host,
        "interface_name": iface,
        "dns_name": dns_name,
        "description": str(payload.get("description") or payload.get("comments") or ""),
        "vrf_name": vrf_name,
        "status": status_label(payload.get("status")),
    }


def _content_type_owner(payload: dict, lookup: ObjectLookup) -> str | None:
    """
    Assignment type from the payload's content type id, as resolved by this NetBox's lookup.

    Only native payloads (``lookup.resolve``) have resolvable content type ids; foreign exports
    and name-only payloads yield None.
    """
    for key in ("assigned_object_type", "assigned_object_type_id"):
        value = payload.get(key)
        known = isinstance(value, int) and not isinstance(value, bool) and value in lookup.content_types
        if known and (resolved := _type_from_text(lookup.content_types[value])):
            return resolved
    return None


def change_details(payload, lookup: ObjectLookup | None = None, change=None) -> dict[str, str]:
    """
    Interpret one ipaddress ObjectChange payload.

    When the owner type cannot be resolved from the payload's content type id (exports from
    another instance, payloads without one), and the IP's DNS name is a known Device (or VM)
    but the resolved owner is not, the DNS name wins: interface IDs are reused across
    dcim/virtualization, so a stale or ambiguous ID must not attach the address to the wrong
    kind of object. A resolvable content type makes the interface's owner definite; a DNS name
    (possibly another asset's name) never replaces it.
    """
    if not isinstance(payload, dict):
        payload = {}
    lookup = lookup or ObjectLookup(resolve=False)
    details = _raw_details(payload, lookup, change)
    if _content_type_owner(payload, lookup) is not None:
        return details
    dns_name, host = details["dns_name"], details["host_name"]
    if dns_name and host and host.lower() != dns_name.lower():
        if lookup.is_device(dns_name):
            prefer_dns = lookup.is_vm(host) or not lookup.is_device(host)
        else:
            prefer_dns = lookup.is_vm(dns_name) and (lookup.is_device(host) or not lookup.is_vm(host))
        if prefer_dns:
            details["host_name"] = dns_name
    elif dns_name and not host and (lookup.is_device(dns_name) or lookup.is_vm(dns_name)):
        details["host_name"] = dns_name
    return details


def owner_type(payload, lookup: ObjectLookup | None = None) -> str:
    """'device', 'virtualmachine', 'fhrpgroup' or '' (unknown) for the payload's assignment."""
    return _OWNER_TYPES.get(resolve_assigned_object_type(payload, lookup), "")


def classify_event_type(
    action,
    user_str="",
    pre_payload=None,
    post_payload=None,
    pre_details=None,
    post_details=None,
    pre_status=None,
    post_status=None,
    lookup: ObjectLookup | None = None,
):
    """
    Most specific EventType for an ObjectChange action, or None for unknown actions.

    Updates are ranked: status change, then (un/re)assignment and owner-type change, then
    interface, DNS name and hostname changes, falling back to UPDATED.

    Owners are compared by name and, where the payloads carry them, by assignment type and id:
    a move between distinct assets with equal names is OWNER_CHANGED (device vs VM) or
    REASSIGNED (another interface of the same name, which one host cannot have twice, or a
    different parent id when ``lookup.parent_ids`` knows it), never a plain update. Ownership
    transitions (assigned, unassigned, reassigned, owner changed) take precedence over a status change.
    """
    action = str(action or "").lower()
    if action == "create":
        if any(hint in str(user_str or "").lower() for hint in ("ping", "discover", "scan")):
            return EventTypeChoices.DISCOVERED
        return EventTypeChoices.CREATED
    if action == "delete":
        return EventTypeChoices.DELETED
    if action != "update":
        return None

    status_changed = bool(pre_status and post_status and str(pre_status).lower() != str(post_status).lower())
    pre_details, post_details = pre_details or {}, post_details or {}

    def field(details, key):
        return str(details.get(key) or "").strip()

    pre_host, post_host = field(pre_details, "host_name"), field(post_details, "host_name")
    if pre_host.lower() != post_host.lower():
        if not pre_host:
            return EventTypeChoices.ASSIGNED
        if not post_host:
            return EventTypeChoices.UNASSIGNED
        pre_type, post_type = owner_type(pre_payload, lookup), owner_type(post_payload, lookup)
        if pre_type and post_type and pre_type != post_type:
            return EventTypeChoices.OWNER_CHANGED
        return EventTypeChoices.REASSIGNED

    pre_iface, post_iface = field(pre_details, "interface_name"), field(post_details, "interface_name")
    if pre_host:
        pre_payload, post_payload = pre_payload or {}, post_payload or {}
        pre_kind = resolve_assigned_object_type(pre_payload, lookup)
        post_kind = resolve_assigned_object_type(post_payload, lookup)
        if pre_kind and post_kind and _OWNER_TYPES[pre_kind] != _OWNER_TYPES[post_kind]:
            return EventTypeChoices.OWNER_CHANGED
        pre_id, post_id = pre_payload.get("assigned_object_id"), post_payload.get("assigned_object_id")
        moved = pre_id is not None and post_id is not None and pre_id != post_id
        if moved and pre_iface.lower() == post_iface.lower():
            return EventTypeChoices.REASSIGNED  # same host and interface names, another interface
        if moved and lookup is not None and pre_kind == post_kind:
            pre_parent, post_parent = lookup.parent_id(pre_kind, pre_id), lookup.parent_id(post_kind, post_id)
            if pre_parent is not None and post_parent is not None and pre_parent != post_parent:
                return EventTypeChoices.REASSIGNED

    # Ownership transitions above outrank a status change made in the same save (a decommission that
    # also clears the assignment is a release); the new status is still stored with the event.
    if status_changed:
        return EventTypeChoices.STATUS_CHANGED

    if pre_host and pre_iface.lower() != post_iface.lower():
        return EventTypeChoices.INTERFACE_CHANGED

    pre_dns, post_dns = field(pre_details, "dns_name"), field(post_details, "dns_name")
    if pre_dns.lower() != post_dns.lower():
        return EventTypeChoices.DNS_CHANGED

    pre_hostname = str((pre_payload or {}).get("hostname") or "").strip()
    post_hostname = str((post_payload or {}).get("hostname") or "").strip()
    if pre_hostname.lower() != post_hostname.lower():
        return EventTypeChoices.HOSTNAME_CHANGED

    return EventTypeChoices.UPDATED


def _action(change) -> str:
    action = _get(change, "action")
    if isinstance(action, dict):
        action = action.get("value")
    return str(action or "").lower()


_OWNERSHIP_TRANSITIONS = frozenset((
    EventTypeChoices.ASSIGNED, EventTypeChoices.UNASSIGNED, EventTypeChoices.REASSIGNED, EventTypeChoices.OWNER_CHANGED,
))


def describe_change(change, lookup: ObjectLookup | None = None, resolver=None) -> dict[str, Any] | None:
    """
    Normalized event fields for an ipaddress ObjectChange (model instance or dict), or None
    if no IP address can be determined.

    Names are kept separately: ``owner_name`` is the asset (device / VM) name, copied into
    ``device_name`` or ``virtual_machine_name`` by owner type; ``dns_name`` is the IP's DNS name.
    NetBox has no OS hostname, so native events (``lookup.resolve``) record an empty ``hostname``;
    exports from other instances keep their historical value (it is part of their fingerprint).
    An unassignment records the owner the address was released from (the pre-change owner),
    as a deletion does.

    With a ``resolver`` (services.history_state.HistoryResolver, native changes only) owner and
    interface names are resolved as of the change time and the identity fields (evidence,
    provenance, assigned/owner object, cluster, MAC, identifiers) are added. An address change
    is described here as one update; describe_facts() splits it into departure and arrival.
    """
    facts = _describe(change, lookup, resolver, split_moves=False)
    return facts[0][1] if facts else None


def describe_facts(change, lookup: ObjectLookup | None = None, resolver=None) -> list[tuple]:
    """
    Every fact a native ipaddress ObjectChange yields, as ``(fingerprint suffix, fields, payload, identity)``.

    Usually one fact (suffix ""). An update whose (host address, VRF id) differs between pre and post
    yields two (OP-03): ``moved_away`` at the old address with the previous owner (suffix "-from") and
    ``moved_here`` at the new one with the new owner (suffix ""), each naming the other address in
    ``counterpart_ip_address``. ``payload`` is the side the fact describes (its VRF identity);
    ``identity`` is the resolver's identity of the fact's owner (None without a resolver).
    """
    return _describe(change, lookup, resolver, split_moves=True)


def reassignment_departure(change, lookup: ObjectLookup | None, resolver) -> tuple | None:
    """
    The previous owner's departure for a reassignment, as a fact ``("-prev", fields, pre, identity)``, or None.

    A reassignment (the same address and VRF moved from one assigned interface to another owner's) is recorded as
    one event, for the new owner. When the previous assignment is older than the change log, nothing else records
    that the previous owner held the address; this fact does, as an ``unassigned`` of the previous owner at the
    change time. Only the repair adds it, and only where the previous owner has no record of the address (it is
    not part of the normal recording, which would otherwise duplicate the release of every reassignment).
    """
    if resolver is None or _action(change) != "update":
        return None
    pre, post = _get(change, "prechange_data") or {}, _get(change, "postchange_data") or {}
    if not (isinstance(pre, dict) and isinstance(post, dict)):
        return None
    before = (pre.get("assigned_object_type"), pre.get("assigned_object_id"))
    after = (post.get("assigned_object_type"), post.get("assigned_object_id"))
    (old_ip, _old_length, old_vrf), (new_ip, _new_length, new_vrf) = _host_and_vrf(pre), _host_and_vrf(post)
    if not (before[1] and after[1]) or before == after or not old_ip or (old_ip, old_vrf) != (new_ip, new_vrf):
        return None  # the same address (a changed mask included) in the same VRF; a move is recorded as such
    when = _get(change, "time")
    previous, current = resolver.identity(pre, when), resolver.identity(post, when)
    if not previous or previous["owner_object_id"] is None or (
        current and (current["owner_object_type"], current["owner_object_id"])
        == (previous["owner_object_type"], previous["owner_object_id"])
    ):
        return None
    lookup = lookup or ObjectLookup(resolve=False)
    ip, prefix_length, _vrf = _host_and_vrf(pre)
    details = change_details(pre, lookup, change)
    if previous["resolved"]:
        details["host_name"] = previous["owner_name"]
        details["interface_name"] = previous["interface_name"] or details["interface_name"]
    fields = _fields(
        action="update", username=str(_get(change, "user_name") or ""), lookup=lookup, payload=pre,
        details=details, owner_payload=pre, owner_details=details, identity=previous,
        event_type=EventTypeChoices.UNASSIGNED, ip=ip, prefix_length=prefix_length, counterpart=None,
    )
    return ("-prev", fields, pre, previous)


def _host_and_vrf(payload: dict) -> tuple[str | None, int | None, Any]:
    """(host address, prefix length, raw VRF) of an ipaddress payload."""
    try:
        host, length = normalize_ip(payload.get("address"))
    except RecordError:
        return None, None, None
    vrf = payload.get("vrf")
    return host, length, vrf if _payload_int(vrf) is not None else None


def _payload_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _describe(change, lookup, resolver, split_moves: bool) -> list[tuple]:
    ip, prefix_length = extract_ip_from_change(change)
    if not ip:
        return []
    lookup = lookup or ObjectLookup(resolve=False)
    pre = _get(change, "prechange_data") or {}
    post = _get(change, "postchange_data") or {}
    pre = pre if isinstance(pre, dict) else {}
    post = post if isinstance(post, dict) else {}
    payload = post or pre
    action = _action(change)
    when = _get(change, "time")
    identities: dict[int, dict | None] = {}

    def identity(side: dict) -> dict | None:
        if resolver is None:
            return None
        if id(side) not in identities:
            identities[id(side)] = resolver.identity(side, when)
        return identities[id(side)]

    def details_of(side: dict) -> dict[str, str]:
        details = change_details(side, lookup, change)
        if (resolved := identity(side)) and resolved["resolved"]:
            # Names as of the change time (never the current name as proof of an earlier one).
            details["host_name"] = resolved["owner_name"]
            details["interface_name"] = resolved["interface_name"] or details["interface_name"]
        return details

    details = details_of(payload)
    is_update = action == "update"
    username = str(_get(change, "user_name") or "")
    pre_details = details_of(pre) if is_update and pre else {}
    post_details = details_of(post) if is_update and post else {}

    if split_moves and resolver is not None and is_update and pre and post:
        old_ip, old_length, old_vrf = _host_and_vrf(pre)
        new_ip, new_length, new_vrf = _host_and_vrf(post)
        if old_ip and new_ip and (old_ip, old_vrf) != (new_ip, new_vrf):
            common = {"action": action, "username": username, "lookup": lookup}
            away = _fields(
                **common, payload=pre, details=pre_details, owner_payload=pre, owner_details=pre_details,
                identity=identity(pre), event_type=EventTypeChoices.MOVED_AWAY, ip=old_ip,
                prefix_length=old_length, counterpart=new_ip,
            )
            here = _fields(
                **common, payload=post, details=post_details, owner_payload=post, owner_details=post_details,
                identity=identity(post), event_type=EventTypeChoices.MOVED_HERE, ip=new_ip,
                prefix_length=new_length, counterpart=old_ip,
            )
            return [("-from", away, pre, identity(pre)), ("", here, post, identity(post))]

    event_type = classify_event_type(
        action,
        username,
        pre_payload=pre,
        post_payload=post,
        pre_details=pre_details,
        post_details=post_details,
        pre_status=status_label(pre.get("status")),
        post_status=status_label(post.get("status")),
        lookup=lookup,
    ) or EventTypeChoices.UPDATED
    if is_update and event_type not in _OWNERSHIP_TRANSITIONS and pre and post:
        # Distinct assets with equal names (same-named VMs in two clusters, a re-created VM): the
        # resolved owner ids tell them apart where names cannot.
        before, after = identity(pre), identity(post)
        if (
            before and after and before["owner_object_id"] is not None and after["owner_object_id"] is not None
            and (before["owner_object_type"], before["owner_object_id"])
            != (after["owner_object_type"], after["owner_object_id"])
        ):
            event_type = EventTypeChoices.REASSIGNED
    owner_payload, owner_details = payload, details
    if event_type == EventTypeChoices.UNASSIGNED and pre:
        owner_payload, owner_details = pre, pre_details  # released from: the previous owner
    fields = _fields(
        action=action, username=username, lookup=lookup, payload=payload, details=details,
        owner_payload=owner_payload, owner_details=owner_details, identity=identity(owner_payload),
        event_type=event_type, ip=ip, prefix_length=prefix_length, counterpart=None,
    )
    return [("", fields, payload, identity(owner_payload))]


def _fields(
    *, action, username, lookup, payload, details, owner_payload, owner_details, identity, event_type, ip,
    prefix_length, counterpart,
) -> dict[str, Any]:
    owner = owner_details["host_name"]
    kind = owner_type(owner_payload, lookup)
    tenant = payload.get("tenant")
    fields = {
        "ip_address": ip,
        "prefix_length": prefix_length,
        "event_type": event_type,
        "source_event_type": action,
        "source_username": username,
        "vrf_name": details["vrf_name"],
        # Native changelogs store the tenant's ID; exports from elsewhere may carry a name or object.
        "tenant_name": lookup.tenants.get(tenant, "") if isinstance(tenant, int) else _name(tenant),
        "hostname": "" if lookup.resolve else details["dns_name"] or details["host_name"],
        "dns_name": details["dns_name"],
        "description": details["description"],
        "owner_name": owner,
        "owner_type": kind,
        "device_name": owner if kind == "device" else "",
        "virtual_machine_name": owner if kind == "virtualmachine" else "",
        "interface_name": owner_details["interface_name"],
        "status": details["status"],
    }
    if identity is not None:
        fields.update(
            evidence=EvidenceChoices.CHANGE,
            identity_provenance=identity["provenance"],
            assigned_object_type=identity["assigned_object_type"],
            assigned_object_id=identity["assigned_object_id"],
            owner_object_type=identity["owner_object_type"],
            owner_object_id=identity["owner_object_id"],
            cluster_name=identity["cluster_name"],
            cluster_id=identity["cluster_id"],
            mac_address=identity["mac_address"],
            owner_identifiers=identity["owner_identifiers"],
            counterpart_ip_address=counterpart,
        )
    return fields


def native_vrf_identity(payload, lookup: ObjectLookup) -> tuple[int | None, str]:
    """
    (VRF id, RD) of a native ipaddress payload's VRF, if it is a VRF that exists in this NetBox.

    Only for payloads of this NetBox's own changelog (``lookup.resolve``): IDs in changelogs
    exported from another instance mean nothing here.
    """
    vrf = payload.get("vrf") if isinstance(payload, dict) else None
    if lookup.resolve and isinstance(vrf, int) and not isinstance(vrf, bool) and vrf in lookup.vrfs:
        return vrf, lookup.vrf_rds.get(vrf, "")
    return None, ""


def _matches(entry: dict, vrf: str, event_type: str, owner: str, scope_vrf=None) -> bool:
    if scope_vrf is not None:
        if entry["vrf_id"] != scope_vrf.pk:
            return False
    elif vrf:
        wanted, actual = vrf.lower(), entry["vrf"].lower()
        if wanted == GLOBAL_VRF.lower():
            matched = actual == GLOBAL_VRF.lower() and entry["vrf_id"] is None
        else:
            matched = wanted == actual
        if not matched:
            return False
    if event_type and entry["event_type"] != event_type:
        return False
    if owner:
        haystack = " ".join(str(entry.get(k) or "") for k in ("owner_name", "hostname", "dns_name")).lower()
        if owner.lower() not in haystack:
            return False
    return True


def _entry_from_event(event: HistoricalIPEvent) -> dict[str, Any]:
    native = event.source.source_type == SourceTypeChoices.NETBOX
    return {
        "pk": event.pk,
        "kind": "event",
        "url": event.get_absolute_url(),
        "timestamp": event.timestamp,
        "event_type": event.event_type,
        "event_type_display": event.get_event_type_display(),
        "color": event.get_event_type_color(),
        "source": event.source.name,
        "native": native,
        "ip_address": event.ip_address,
        "vrf": event.scope,
        "vrf_id": event.vrf_id,
        "vrf_rd": event.vrf_rd,
        "vrf_ambiguous": False,
        "owner_type": event.owner_type,
        # An asset name only: never the hostname or DNS name (empty = unassigned).
        "owner_name": event.owner_name or event.device_name or event.virtual_machine_name,
        "interface_name": event.interface_name,
        "hostname": event.hostname,
        "dns_name": event.dns_name,
        "mac_address": event.mac_address,
        "status": event.status,
        "description": event.description,
        "username": event.source_username,
        "undated": event.undated,
        # Identity (0015); blank evidence on older rows is derived from the source type.
        "evidence": event.evidence or (EvidenceChoices.CHANGE if native else EvidenceChoices.IMPORTED),
        "provenance": event.identity_provenance,
        "owner_object_type": event.owner_object_type,
        "owner_object_id": event.owner_object_id,
        "cluster": event.cluster_name,
        "counterpart_ip": event.counterpart_ip_address or "",
    }


def _host_part(expression):
    return Func(expression, Value("/"), Value(1), function="split_part", output_field=CharField())


def _ip_change_q(canonical_ips) -> Q:
    """
    Exact-or-"<ip>/" prefix match of ipaddress changes in SQL; the canonical comparison is authoritative.

    The host part (before "/") of each side is compared with the whole list at once, so the cost per change row
    does not grow with the number of addresses (one OR group per address did).
    """
    ips = list(canonical_ips)
    return (
        Q(In(_host_part(KeyTextTransform("address", "postchange_data")), ips))
        | Q(In(_host_part(KeyTextTransform("address", "prechange_data")), ips))
        | Q(In(_host_part(F("object_repr")), ips))
    )


def native_events(ip_address, user=None, date_from=None, date_to=None, username="", exclude_pks=()):
    """
    Timeline entries read live from core.ObjectChange for an IP, covering changes made before
    the plugin was installed (or while native tracking was disabled).
    """
    from core.models import ObjectChange

    try:
        canonical_ip, _ = normalize_ip(ip_address)
    except RecordError:
        return []
    if user is not None and not user.has_perm("core.view_objectchange"):
        return []

    queryset = ObjectChange.objects.all() if user is None else ObjectChange.objects.restrict(user, "view")
    queryset = queryset.filter(changed_object_type__model="ipaddress").filter(_ip_change_q([canonical_ip]))
    queryset = queryset.order_by("-time", "-pk")
    if date_from:
        queryset = queryset.filter(time__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(time__date__lte=date_to)
    if username:
        queryset = queryset.filter(user_name__icontains=username)
    if exclude_pks:
        queryset = queryset.exclude(pk__in=exclude_pks)

    # A change belongs to this address if either side names it: an address change (OP-03) is a
    # departure from the old address as well as an arrival at the new one.
    changes = [c for c in queryset if canonical_ip in _change_hosts(c)]
    return _native_entries(changes, {canonical_ip}, user)


def _native_entries(changes, wanted: set[str], user, excluded: dict[str, set[int]] | None = None) -> list[dict]:
    """
    Timeline entries of ``changes`` for the addresses in ``wanted`` (each entry names its address). ``excluded``
    maps an address to change ids already stored as events for it. Objects are resolved in one batch; each
    object's state is resolved on its own, so the entries of one address do not depend on the other changes.
    """
    lookup = ObjectLookup(
        (payload for change in changes for payload in (change.prechange_data, change.postchange_data)),
        interfaces=False,
    )
    resolver = HistoryResolver(changes)
    entries, current_details = [], []
    for change in changes:
        for _suffix, fields, payload, identity in describe_facts(change, lookup, resolver):
            ip = fields["ip_address"]
            if ip not in wanted or (excluded and change.pk in excluded.get(ip, ())):
                continue
            current_details.append(identity["current_details"] if identity else {})
            vrf = payload.get("vrf") if isinstance(payload, dict) else None
            entries.append({
                "pk": change.pk,
                "kind": "objectchange",
                "url": change.get_absolute_url(),
                "timestamp": change.time,
                "event_type": fields["event_type"],
                "event_type_display": _EVENT_LABELS.get(fields["event_type"], fields["event_type"]),
                "color": EventTypeChoices.colors.get(fields["event_type"]),
                "source": "NetBox",
                "native": True,
                "ip_address": ip,
                "vrf": fields["vrf_name"] or GLOBAL_VRF,
                "vrf_id": _payload_int(vrf),
                "vrf_rd": "",
                "vrf_ambiguous": False,
                "owner_type": fields["owner_type"],
                "owner_name": fields["owner_name"],
                "interface_name": fields["interface_name"],
                "hostname": fields["hostname"],
                "dns_name": fields["dns_name"],
                "mac_address": fields["mac_address"],
                "status": fields["status"],
                "description": fields["description"],
                "username": fields["source_username"],
                "undated": False,
                "evidence": fields["evidence"],
                "provenance": fields["identity_provenance"],
                "owner_object_type": fields["owner_object_type"],
                "owner_object_id": fields["owner_object_id"],
                "cluster": fields["cluster_name"],
                "counterpart_ip": fields["counterpart_ip_address"] or "",
            })
    if user is not None:
        _hide_unpermitted_current_names(entries, current_details, user)
    return entries


def _change_hosts(change) -> set[str]:
    """Canonical host addresses named by either side of an ipaddress change (object_repr as fallback)."""
    hosts = set()
    for payload in (_get(change, "prechange_data"), _get(change, "postchange_data")):
        if isinstance(payload, dict) and payload.get("address"):
            try:
                hosts.add(normalize_ip(payload["address"])[0])
            except RecordError:
                continue
    if not hosts and (ip := extract_ip_from_change(change)[0]):
        hosts.add(ip)
    return hosts


def _hide_unpermitted_current_names(entries: list[dict], current_details: list[dict], user) -> None:
    """
    Snapshot semantics (OP-17) for live changelog entries: a name read from the live inventory (provenance
    ``current``) is a current detail, shown only if ``user`` may view that device / VM (cluster, interface and
    MAC address likewise follow their own view permission). Names recorded at change time or resolved from
    the changelog are history and stay. ``current_details`` is parallel to ``entries``. Same rule as stored
    events (services.visibility).
    """
    from .visibility import redact_live_entries

    redact_live_entries(entries, current_details, user)


def _stored_entries(events, user) -> list[dict[str, Any]]:
    """Timeline entries of stored events, current-inventory details hidden as for live entries (OP-17)."""
    from .visibility import redact_event_entries

    entries = [_entry_from_event(event) for event in events]
    if user is not None:
        redact_event_entries(events, entries, user)
    return entries


def get_timeline(
    ip_address,
    vrf="",
    source="",
    event_type="",
    oldest_first=False,
    date_from=None,
    date_to=None,
    owner="",
    username="",
    user=None,
    vrf_exact=True,
    scope_vrf=None,
):
    """
    Merged, sorted timeline for one IP address: stored HistoricalIPEvents plus native
    ObjectChanges not yet recorded as events. Invalid IPs yield an empty timeline.

    ``vrf="Global"`` matches events outside any VRF, however the source recorded that. Other
    ``vrf`` values match a VRF name or RD exactly (case-insensitive); ``vrf_exact`` is kept for
    compatibility and has no effect (substring matching merged unrelated VRFs).

    ``scope_vrf`` (a NetBox VRF; overrides ``vrf``) scopes the timeline to that VRF by identity:
    native events by VRF id, other events by RD when they carry one, else by name. Events that
    name their VRF only by a name several VRFs share are included with ``vrf_ambiguous`` set,
    in every timeline, never silently attributed.

    When ``user`` is given, results are restricted to objects the user may view.
    """
    try:
        canonical_ip, _ = normalize_ip(ip_address)
    except RecordError:
        return []

    queryset = HistoricalIPEvent.objects.all() if user is None else HistoricalIPEvent.objects.restrict(user, "view")
    queryset = filter_events(
        queryset.filter(ip_address=canonical_ip).select_related("source"),
        vrf=vrf, source=source, event_type=event_type, date_from=date_from, date_to=date_to,
        owner=owner, username=username, scope_vrf=scope_vrf, user=user,
    )

    entries = _stored_entries(list(queryset), user)

    if not source or source.lower() in "netbox":
        recorded = _recorded_change_ids(canonical_ip)
        entries.extend(
            entry
            for entry in native_events(
                canonical_ip, user=user, date_from=date_from, date_to=date_to, username=username, exclude_pks=recorded
            )
            if _matches(entry, vrf, event_type, owner, scope_vrf)
        )

    _flag_ambiguous_vrfs(entries)
    entries.sort(key=lambda entry: entry["timestamp"], reverse=not oldest_first)
    return entries


def get_timelines(ip_addresses, user=None) -> dict[str, list[dict[str, Any]]]:
    """
    ``get_timeline(ip, user=user, oldest_first=True)`` of several addresses at once, keyed by canonical
    address (invalid addresses are skipped). The same entries, read with one query per kind of record
    (stored events, already stored change ids, change log) for all addresses instead of one set per address.
    """
    from core.models import ObjectChange

    canonical = []
    for ip_address in ip_addresses:
        try:
            canonical.append(normalize_ip(ip_address)[0])
        except RecordError:
            continue
    canonical = list(dict.fromkeys(canonical))
    timelines: dict[str, list[dict[str, Any]]] = {ip: [] for ip in canonical}
    if not canonical:
        return timelines

    queryset = HistoricalIPEvent.objects.all() if user is None else HistoricalIPEvent.objects.restrict(user, "view")
    events = list(filter_events(queryset.filter(ip_address__in=canonical).select_related("source"), user=user))
    entries = _stored_entries(events, user)

    if user is None or user.has_perm("core.view_objectchange"):
        recorded: dict[str, set[int]] = {}
        for ip, record_id in HistoricalIPEvent.objects.filter(
            ip_address__in=canonical, source__source_type=SourceTypeChoices.NETBOX
        ).values_list("ip_address", "source_record_id"):
            if str(record_id).isdigit():
                recorded.setdefault(ip, set()).add(int(record_id))
        changes_qs = ObjectChange.objects.all() if user is None else ObjectChange.objects.restrict(user, "view")
        changes_qs = changes_qs.filter(changed_object_type__model="ipaddress").filter(_ip_change_q(canonical))
        wanted = set(canonical)
        # Changes already stored for every address they name are skipped before any resolution.
        changes = [
            change for change in changes_qs.order_by("-time", "-pk")
            if (hosts := _change_hosts(change) & wanted) and any(change.pk not in recorded.get(h, ()) for h in hosts)
        ]
        entries.extend(_native_entries(changes, wanted, user, excluded=recorded))

    _flag_ambiguous_vrfs(entries)
    entries.sort(key=lambda entry: entry["timestamp"])
    for entry in entries:
        key = entry["ip_address"]
        if key not in timelines:
            # Stored addresses come back in PostgreSQL's text form, which can differ from Python's canonical form
            # (IPv4-mapped IPv6 on Python < 3.13: "::ffff:192.0.2.1" vs "::ffff:c000:201").
            key = normalize_ip(key)[0]
        timelines[key].append(entry)
    return timelines


def filter_events(
    queryset, vrf="", source="", event_type="", date_from=None, date_to=None, owner="", username="", scope_vrf=None,
    user=None,
):
    """
    The Timeline's structured filters, applied to a HistoricalIPEvent queryset (AND semantics).

    With ``user``, the owner filter never matches names ``user`` may not see (services.visibility).
    """
    if scope_vrf is not None:
        queryset = queryset.filter(vrf_scope_q(scope_vrf))
    elif vrf.lower() == GLOBAL_VRF.lower():
        queryset = queryset.filter(global_scope_q())
    elif vrf:
        queryset = queryset.filter(Q(vrf_name__iexact=vrf) | Q(vrf_rd__iexact=vrf))
    if source:
        queryset = queryset.filter(Q(source__slug__icontains=source) | Q(source__name__icontains=source))
    if event_type:
        queryset = queryset.filter(event_type=event_type)
    if date_from:
        queryset = queryset.filter(timestamp__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(timestamp__date__lte=date_to)
    if owner:
        from .visibility import OWNER, event_guard

        names = Q(owner_name__icontains=owner) | Q(device_name__icontains=owner) | Q(
            virtual_machine_name__icontains=owner
        )
        if (guard := event_guard(user, OWNER)) is not None:
            names &= guard
        queryset = queryset.filter(Q(hostname__icontains=owner) | names)
    if username:
        queryset = queryset.filter(source_username__icontains=username)
    return queryset


def search_events(text, user=None, ip_address="", oldest_first=False, **filters):
    """
    Stored events matching free text ``text`` (services.query syntax) and the Timeline's
    structured filters, for any number of addresses. Returns a lazy, ordered queryset for the
    caller to paginate or stream; raises QuerySyntaxError for invalid text.

    Unlike get_timeline() this does not read core.ObjectChange live (that is only bounded for
    one address): changelog entries not yet recorded as events are reported by
    pending_native_changes() and recorded by the native backfill.
    """
    from .query import search

    queryset = HistoricalIPEvent.objects.all() if user is None else HistoricalIPEvent.objects.restrict(user, "view")
    if ip_address:
        try:
            canonical_ip, _ = normalize_ip(ip_address)
        except RecordError:
            return queryset.none()
        queryset = queryset.filter(ip_address=canonical_ip)
    queryset = search(filter_events(queryset, user=user, **filters), text, user=user)
    order = ("timestamp", "pk") if oldest_first else ("-timestamp", "-pk")
    return queryset.select_related("source").order_by(*order)


def search_entries(events, user=None) -> list[dict[str, Any]]:
    """
    Timeline entries for a page of stored events (VRF ambiguity flagged). Pass the requesting ``user``:
    current-inventory details it may not see are hidden (one query per model for the page).
    """
    entries = _stored_entries(list(events), user)
    _flag_ambiguous_vrfs(entries)
    return entries


def pending_native_changes(user=None):
    """
    ipaddress ObjectChanges not yet recorded as native events (what the native backfill records).

    Restricted to changes ``user`` may view when given; none for users who cannot view the changelog.
    """
    from core.models import ObjectChange
    from django.db.models import BigIntegerField
    from django.db.models.functions import Cast

    if user is not None and not user.has_perm("core.view_objectchange"):
        return ObjectChange.objects.none()
    recorded = (
        HistoricalIPEvent.objects.filter(
            source__source_type=SourceTypeChoices.NETBOX, source_record_id__regex=r"^[0-9]+$"
        )
        .annotate(change_id=Cast("source_record_id", BigIntegerField()))
        .values("change_id")
    )
    queryset = ObjectChange.objects.all() if user is None else ObjectChange.objects.restrict(user, "view")
    return queryset.filter(changed_object_type__model="ipaddress").exclude(pk__in=recorded)


def global_scope_q() -> Q:
    """Events outside any VRF, however the source recorded that."""
    return (Q(vrf_name="") | Q(vrf_name__iexact=GLOBAL_VRF)) & Q(vrf_rd="") & Q(vrf__isnull=True)


def vrf_scope_q(vrf) -> Q:
    """
    Events belonging to NetBox VRF ``vrf``: linked to it; else (unlinked) carrying its RD; else
    (no RD) carrying its name. Name-only matches may be ambiguous; see _flag_ambiguous_vrfs().
    """
    unlinked = Q(vrf_rd="") & Q(vrf_name__iexact=vrf.name)
    if vrf.rd:
        unlinked |= Q(vrf_rd__iexact=vrf.rd)
    return Q(vrf=vrf) | (Q(vrf__isnull=True) & unlinked)


def _flag_ambiguous_vrfs(entries: list[dict]) -> None:
    """
    Flag stored events identified only by a VRF name that several NetBox VRFs share.

    Counted over all VRFs, not only those the user may view: whether a name identifies one VRF
    is a property of the data, and attributing history must not depend on the viewer.
    """
    from ipam.models import VRF

    def name_only(entry):
        return (
            entry["kind"] == "event" and entry["vrf_id"] is None and not entry["vrf_rd"]
            and entry["vrf"].lower() != GLOBAL_VRF.lower()
        )

    names = {entry["vrf"].lower() for entry in entries if name_only(entry)}
    if not names:
        return
    shared = set(
        VRF.objects.annotate(lname=Lower("name"))
        .filter(lname__in=names)
        .order_by()
        .values("lname")
        .annotate(count=Count("pk"))
        .filter(count__gt=1)
        .values_list("lname", flat=True)
    )
    for entry in entries:
        if name_only(entry) and entry["vrf"].lower() in shared:
            entry["vrf_ambiguous"] = True


def _recorded_change_ids(canonical_ip: str) -> list[int]:
    """ObjectChange PKs already stored as native events for this IP (regardless of user scope)."""
    values = HistoricalIPEvent.objects.filter(
        ip_address=canonical_ip, source__source_type=SourceTypeChoices.NETBOX
    ).values_list("source_record_id", flat=True)
    return [int(value) for value in values if str(value).isdigit()]


def compare_sources(ip_address, user=None, scope_vrf=None) -> list[dict[str, Any]]:
    """Latest known state of an IP according to each source (NetBox first), optionally within one VRF."""
    entries = get_timeline(ip_address, user=user, scope_vrf=scope_vrf)
    latest: dict[str, dict] = {}
    for entry in entries:  # newest first
        latest.setdefault("NetBox" if entry["native"] else entry["source"], entry)
    rows = [
        {
            "source": name,
            "native": entry["native"],
            "hostname": entry["hostname"],
            "owner": entry["owner_name"],
            "dns_name": entry["dns_name"],
            "mac_address": entry["mac_address"],
            "vrf": entry["vrf"],
            "status": entry["status"],
            "event_type": entry["event_type"],
            "event_type_display": entry["event_type_display"],
            "color": entry["color"],
            "last_seen": entry["timestamp"],
        }
        for name, entry in latest.items()
    ]
    rows.sort(key=lambda row: (not row["native"], row["source"].lower()))
    return rows
