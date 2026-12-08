"""
Changelog exports from another NetBox instance.

Accepts the JSON returned by ``/api/core/object-changes/`` (a paginated ``results``
envelope, a plain list, or JSON Lines). Only ``ipam.ipaddress`` changes are imported.
Payloads are interpreted from their own content: object IDs from the remote instance are
never resolved against this one.

Owner names are resolved within the file: interface, VM interface, device, virtual machine and
cluster change rows of the same export form a source-scoped map of remote ids, read as of each
address change's time. Anything the file cannot prove stays blank.
"""

from collections import defaultdict
from datetime import datetime

from django.utils.translation import gettext_lazy as _

from ..choices import EventTypeChoices, ProvenanceChoices
from ..services.timeline import INTERFACE, VMINTERFACE, ObjectLookup, describe_change, resolve_assigned_object_type
from .base import BaseImporter, Capability, SupportLevel
from .generic_csv import iter_json_rows

__all__ = ("NetBoxExportImporter",)

_IPADDRESS = "ipam.ipaddress"
_DEVICE = "dcim.device"
_VIRTUAL_MACHINE = "virtualization.virtualmachine"
_CLUSTER = "virtualization.cluster"
_DCIM_INTERFACE = "dcim.interface"
_VM_INTERFACE = "virtualization.vminterface"
#: Interface object type -> (payload key of its parent, parent object type, owner type)
_PARENTS = {
    _DCIM_INTERFACE: ("device", _DEVICE, "device"),
    _VM_INTERFACE: ("virtual_machine", _VIRTUAL_MACHINE, "virtualmachine"),
}
_TRACKED = frozenset({_DEVICE, _VIRTUAL_MACHINE, _CLUSTER, _DCIM_INTERFACE, _VM_INTERFACE})


def _object_type(row: dict) -> str:
    object_type = row.get("changed_object_type")
    if isinstance(object_type, dict):
        object_type = f"{object_type.get('app_label', '')}.{object_type.get('model', '')}"
    return str(object_type or "").lower()


def _is_ipaddress_change(row: dict) -> bool:
    return _object_type(row) == _IPADDRESS


def _remote_id(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _time(row: dict) -> datetime | None:
    value = row.get("time")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo is not None else None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


class RemoteObjects:
    """
    States of remote objects taken from one export's change rows, keyed by (object type, remote id).

    The state at time T is the post-change data of the latest change at or before T (its pre-change
    data for a deletion), else the pre-change data of the earliest later change. Rows without a
    parsable, timezone-aware time are ignored: their order relative to T is unknown.
    """

    def __init__(self, rows, provider: str = ""):
        self.provider = provider
        self.changes: dict[tuple[str, int], list] = defaultdict(list)
        for row in rows:
            object_type = _object_type(row)
            object_id = _remote_id(row.get("changed_object_id"))
            when = _time(row)
            if object_type not in _TRACKED or object_id is None or when is None:
                continue
            pre, post = row.get("prechange_data"), row.get("postchange_data")
            order = _remote_id(row.get("id")) or 0
            self.changes[(object_type, object_id)].append(
                (when, order, pre if isinstance(pre, dict) else {}, post if isinstance(post, dict) else {})
            )
        for history in self.changes.values():
            history.sort(key=lambda change: (change[0], change[1]))

    def __bool__(self):
        return bool(self.changes)

    def state(self, object_type: str, object_id, when: datetime | None) -> dict:
        history = self.changes.get((object_type, object_id)) if _remote_id(object_id) is not None else None
        if not history or when is None:
            return {}
        before = [change for change in history if change[0] <= when]
        if before:
            _, _, pre, post = before[-1]
            return post or pre
        return history[0][2]

    def identity(self, payload: dict, when: datetime | None) -> dict:
        """Owner identity of an ipaddress payload's assigned interface at ``when``, as far as the file proves it."""
        interface_id = _remote_id(payload.get("assigned_object_id"))
        if interface_id is None or when is None:
            return {}
        kind = resolve_assigned_object_type(payload, ObjectLookup(resolve=False))
        candidates = {INTERFACE: (_DCIM_INTERFACE,), VMINTERFACE: (_VM_INTERFACE,), None: tuple(_PARENTS)}.get(kind, ())
        found = [(t, state) for t in candidates if (state := self.state(t, interface_id, when))]
        if len(found) != 1:  # unknown, or the same id is both a device and a VM interface: never guess
            return {}
        interface_type, interface = found[0]
        parent_key, parent_type, owner_type = _PARENTS[interface_type]
        identity = {"interface_name": _text(interface.get("name"))}
        parent_id = _remote_id(interface.get(parent_key))
        if parent_id is None:
            if not identity["interface_name"]:
                return {}
            return {**identity, "identity_provenance": ProvenanceChoices.CHANGELOG}
        parent = self.state(parent_type, parent_id, when)
        owner = _text(parent.get("name"))
        identity.update(
            owner_type=owner_type,
            owner_name=owner,
            owner_identifiers={
                "source_object_id": {"value": parent_id, "object_type": parent_type, "provider": self.provider}
            },
            identity_provenance=ProvenanceChoices.CHANGELOG,
        )
        identity["device_name" if owner_type == "device" else "virtual_machine_name"] = owner
        if owner_type == "virtualmachine":
            identity["cluster_name"] = _text(self.state(_CLUSTER, parent.get("cluster"), when).get("name"))
        return identity


class NetBoxExportImporter(BaseImporter):
    source_type = "netbox_export"
    display_name = _("NetBox changelog export")
    support_level = SupportLevel.NATIVE
    capabilities = frozenset(
        {Capability.ADDRESSES, Capability.VRFS, Capability.DNS, Capability.INTERFACES, Capability.HISTORY}
    )
    formats = ("json",)

    def iter_records(self):
        lookup = ObjectLookup(resolve=False)
        rows = list(iter_json_rows(self.read_text()))
        remote = RemoteObjects(rows, provider=str(getattr(self.source, "name", "") or ""))
        for row in rows:
            if not _is_ipaddress_change(row):
                continue
            fields = describe_change(row, lookup)
            if fields is None:
                continue
            record = {
                **fields,
                "timestamp": row.get("time"),
                "source_record_id": str(row.get("id") or ""),
                "raw_data": row,
            }
            if remote:
                pre, post = row.get("prechange_data"), row.get("postchange_data")
                pre, post = (pre if isinstance(pre, dict) else {}), (post if isinstance(post, dict) else {})
                # The same payload describe_change() takes the owner from: a release names the previous owner.
                payload = pre if fields["event_type"] == EventTypeChoices.UNASSIGNED and pre else post or pre
                if identity := remote.identity(payload, _time(row)):
                    # Not fingerprinted (see import_service.normalize_record): older files still deduplicate.
                    record["identity"] = identity
            yield record
