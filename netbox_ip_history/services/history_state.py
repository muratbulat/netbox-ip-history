"""
Time-aware resolution of the NetBox objects an IP address change refers to.

``HistoryResolver`` takes a batch of ipaddress ObjectChanges and answers "what did this object look like at
time T?" for the objects those changes need: the assigned interface (dcim.Interface /
virtualization.VMInterface), its parent device or virtual machine, the VM's cluster and the interface's
primary MAC address. Their ObjectChanges and live rows are loaded once per batch with a constant number of
queries, so resolving one change or a thousand costs the same.

Evidence order for ``state_at(model, pk, t)`` (see OPERATIONAL_DESIGN.md, "Time-aware resolution"):

1. the object's latest ObjectChange at or before ``t``: its post-change data, or the pre-change data of a
   delete (the object existed until then) -- provenance ``changelog``;
2. else the earliest later ObjectChange's pre-change data -- ``changelog``;
3. else, only when no change of the object is recorded at all, the live row -- ``current`` (lower
   confidence: changes made outside a request context are not logged);
4. else nothing -- ``unknown``.

With ``live=True`` (signal capture, which runs at change time) the live row *is* the state at ``t`` and is
returned first with provenance ``recorded``; the changelog is only consulted for objects already gone.

Names are never taken from the latest state to prove an earlier one.
"""

import re
from collections import defaultdict
from typing import Any

from django.db.models import BooleanField, ExpressionWrapper, Q
from netbox.plugins import get_plugin_config

from ..choices import ProvenanceChoices

__all__ = (
    "CLUSTER", "DEVICE", "INTERFACE", "MACADDRESS", "VIRTUAL_MACHINE", "VMINTERFACE", "HistoryResolver", "weakest",
)

INTERFACE = "dcim.interface"
VMINTERFACE = "virtualization.vminterface"
FHRPGROUP = "ipam.fhrpgroup"
DEVICE = "dcim.device"
VIRTUAL_MACHINE = "virtualization.virtualmachine"
CLUSTER = "virtualization.cluster"
MACADDRESS = "dcim.macaddress"

# Interface model -> (payload key naming its parent, parent model).
_PARENTS = {INTERFACE: ("device", DEVICE), VMINTERFACE: ("virtual_machine", VIRTUAL_MACHINE)}
_ASSIGNABLE = (INTERFACE, VMINTERFACE, FHRPGROUP)
# Weakest evidence wins when names come from several objects.
_RANK = {
    ProvenanceChoices.RECORDED: 0,
    ProvenanceChoices.CHANGELOG: 1,
    ProvenanceChoices.CURRENT: 2,
    ProvenanceChoices.UNKNOWN: 3,
}
_BUILTIN_IDENTIFIERS = {DEVICE: ("serial", "asset_tag"), VIRTUAL_MACHINE: ("serial",)}
_NETBOX_PROVIDER = "netbox"


def weakest(*provenances) -> str:
    return max(provenances, key=lambda p: _RANK.get(p, _RANK[ProvenanceChoices.UNKNOWN]))


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _get(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _label(model) -> str:
    return model if isinstance(model, str) else model._meta.label_lower


# Payload keys read from interface / device / VM / cluster / MAC address changes (see _load_changes).
_PAYLOAD_KEYS = (
    "name", "device", "virtual_machine", "primary_mac_address", "serial", "asset_tag", "cluster", "mac_address",
)
_CUSTOM_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _payload(paths, values) -> dict:
    """Rebuild a (reduced) change payload from key-path values; missing / null keys are left out."""
    payload: dict[str, Any] = {}
    for path, value in zip(paths, values, strict=True):
        if value is None:
            continue
        if len(path) == 1:
            payload[path[0]] = value
        else:
            payload.setdefault(path[0], {})[path[1]] = value
    return payload


class _Change:
    """The parts of an ObjectChange the resolver needs (no model instances, no extra queries)."""

    __slots__ = ("action", "object_repr", "pk", "postchange_data", "prechange_data", "time")

    def __init__(self, pk, time, action, prechange_data, postchange_data, object_repr):
        self.pk, self.time, self.action = pk, time, str(action or "").lower()
        self.prechange_data = prechange_data if isinstance(prechange_data, dict) else None
        self.postchange_data = postchange_data if isinstance(postchange_data, dict) else None
        self.object_repr = object_repr or ""


class HistoryResolver:
    """Batch, time-aware state of the objects referenced by ipaddress ObjectChanges."""

    def __init__(self, changes=(), live: bool = False):
        from django.contrib.contenttypes.models import ContentType

        self.live = live
        self._changes: dict[tuple[str, int], list[_Change]] = defaultdict(list)
        self._live: dict[tuple[str, int], dict] = {}
        # Parent (model, id) of interfaces, from their ObjectChanges' related object (deleted interfaces).
        self._related_parent: dict[tuple[str, int], tuple[str, int]] = {}
        self._ct_labels: dict[int, str] = {}
        self._ct_ids: dict[str, int] = {}
        for label in (INTERFACE, VMINTERFACE, FHRPGROUP, DEVICE, VIRTUAL_MACHINE, CLUSTER, MACADDRESS):
            app_label, model = label.split(".")
            content_type = ContentType.objects.get_by_natural_key(app_label, model)  # cached by Django
            self._ct_labels[content_type.pk] = label
            self._ct_ids[label] = content_type.pk
        self._identifier_fields = self._configured_identifiers()

        interfaces = defaultdict(set)
        for change in changes:
            for payload in (_get(change, "prechange_data"), _get(change, "postchange_data")):
                model, pk = self.assigned_object(payload)
                if model in _PARENTS:
                    interfaces[model].add(pk)
        if not interfaces:
            return
        self._load(interfaces)

    # Loading -------------------------------------------------------------------------------------------

    def _load(self, interfaces: dict[str, set[int]]) -> None:
        from dcim.models import Device, Interface, MACAddress
        from virtualization.models import Cluster, VirtualMachine, VMInterface

        # Live rows first: on the live path (signal, at change time) the changelog is read only for
        # objects that no longer exist; the backfill path reads both (state as of the change time).
        self._load_rows(INTERFACE, Interface, interfaces[INTERFACE],
                        name="name", device="device_id", primary_mac_address="primary_mac_address_id")
        self._load_rows(VMINTERFACE, VMInterface, interfaces[VMINTERFACE],
                        name="name", virtual_machine="virtual_machine_id",
                        primary_mac_address="primary_mac_address_id")
        self._load_changes(interfaces, related=True)

        parents, macs = defaultdict(set), set()
        for model, ids in interfaces.items():
            key, parent_model = _PARENTS[model]
            for pk in ids:
                for payload in self._payloads(model, pk):
                    if parent := _int(payload.get(key)):
                        parents[parent_model].add(parent)
                    if mac := _int(payload.get("primary_mac_address")):
                        macs.add(mac)
                if related := self._related_parent.get((model, pk)):
                    parents[related[0]].add(related[1])
        self._load_rows(DEVICE, Device, parents[DEVICE],
                        name="name", serial="serial", asset_tag="asset_tag", custom_fields="custom_field_data")
        self._load_rows(VIRTUAL_MACHINE, VirtualMachine, parents[VIRTUAL_MACHINE],
                        name="name", cluster="cluster_id", serial="serial", custom_fields="custom_field_data")
        self._load_changes(parents)

        clusters = {
            cluster
            for pk in parents[VIRTUAL_MACHINE]
            for payload in self._payloads(VIRTUAL_MACHINE, pk)
            if (cluster := _int(payload.get("cluster")))
        }
        self._load_rows(CLUSTER, Cluster, clusters, name="name")
        self._load_rows(MACADDRESS, MACAddress, macs, mac_address="mac_address")
        self._load_changes({CLUSTER: clusters, MACADDRESS: macs})

    def _payload_columns(self) -> list[tuple[str, ...]]:
        """Payload keys the resolver reads (key paths); nothing else of a change is loaded."""
        columns = [(key,) for key in _PAYLOAD_KEYS]
        for fields in self._identifier_fields.values():
            columns.extend(("custom_fields", custom_field) for _key, custom_field, _provider in fields
                           if _CUSTOM_FIELD_NAME.fullmatch(custom_field))
        return list(dict.fromkeys(columns))

    def _load_changes(self, wanted: dict[str, set[int]], related: bool = False) -> None:
        """
        One query: the ObjectChanges of the wanted objects, oldest first, reduced to the payload keys
        the resolver reads (JSON key transforms), so memory does not grow with payload size and fields
        that must not be copied (e.g. unconfigured custom fields) are never loaded. On the live path,
        objects that still exist are skipped: their live row is the state at the change.
        """
        from core.models import ObjectChange

        condition = Q()
        for model, ids in wanted.items():
            if self.live:
                ids = {pk for pk in ids if (model, pk) not in self._live}
            if ids:
                condition |= Q(changed_object_type_id=self._ct_ids[model], changed_object_id__in=ids)
        if not condition:
            return
        paths = self._payload_columns()
        sides = ("prechange_data", "postchange_data")
        columns = [f"{side}__{'__'.join(path)}" for side in sides for path in paths]
        rows = (
            ObjectChange.objects.filter(condition)
            .annotate(
                _has_pre=ExpressionWrapper(Q(prechange_data__isnull=False), output_field=BooleanField()),
                _has_post=ExpressionWrapper(Q(postchange_data__isnull=False), output_field=BooleanField()),
            )
            .order_by("time", "pk")
            .values_list(
                "changed_object_type_id", "changed_object_id", "pk", "time", "action", "object_repr",
                "related_object_type_id", "related_object_id", "_has_pre", "_has_post", *columns,
            )
            .iterator(chunk_size=2000)
        )
        width = len(paths)
        for ct_id, pk, change_pk, time, action, object_repr, related_ct, related_id, has_pre, has_post, *values in rows:
            pre = _payload(paths, values[:width]) if has_pre else None
            post = _payload(paths, values[width:]) if has_post else None
            model = self._ct_labels[ct_id]
            self._changes[(model, pk)].append(_Change(change_pk, time, action, pre, post, object_repr))
            related_model = self._ct_labels.get(related_ct)
            if related and related_id and related_model == _PARENTS.get(model, (None, None))[1]:
                self._related_parent[(model, pk)] = (related_model, related_id)

    def _load_rows(self, label: str, model, ids: set[int], **fields) -> None:
        """One query: the live rows, as payload-shaped dicts (keys as in NetBox's change log)."""
        if not ids:
            return
        keys, columns = list(fields), list(fields.values())
        for pk, *values in model.objects.filter(pk__in=ids).values_list("pk", *columns):
            row = dict(zip(keys, values, strict=True))
            if "mac_address" in row and row["mac_address"] is not None:
                row["mac_address"] = str(row["mac_address"])
            self._live[(label, pk)] = row

    def _payloads(self, model: str, pk: int):
        for change in self._changes.get((model, pk), ()):
            for payload in (change.prechange_data, change.postchange_data):
                if payload:
                    yield payload
        if row := self._live.get((model, pk)):
            yield row

    # Read access for other services (repair, observation) -----------------------------------------------

    def changes_of(self, model: str, pk) -> tuple:
        """Loaded (reduced) changes of ``model``/``pk``, oldest first; no queries."""
        if not model or pk is None:
            return ()
        return tuple(self._changes.get((model, pk), ()))

    def live_row(self, model: str, pk) -> dict | None:
        """Loaded live row of ``model``/``pk`` (payload-shaped), or None; no queries."""
        return self._live.get((model, pk))

    @staticmethod
    def parent_of(model: str) -> tuple[str, str] | None:
        """(payload key, parent model) for interface models, else None."""
        return _PARENTS.get(model)

    @staticmethod
    def _configured_identifiers() -> dict[str, list[tuple[str, str, str]]]:
        """identity_custom_fields as {model: [(key, custom field, provider)]}; malformed entries are ignored."""
        configured = get_plugin_config("netbox_ip_history", "identity_custom_fields") or {}
        result = defaultdict(list)
        if not isinstance(configured, dict):
            return result
        for key, spec in configured.items():
            if isinstance(spec, dict) and spec.get("model") in (DEVICE, VIRTUAL_MACHINE) and spec.get("custom_field"):
                result[spec["model"]].append((str(key), str(spec["custom_field"]), str(spec.get("provider") or "")))
        return result

    # Resolution ----------------------------------------------------------------------------------------

    def assigned_object(self, payload) -> tuple[str | None, int | None]:
        """(``app_label.model``, id) of an ipaddress payload's assigned object, if it names one."""
        if not isinstance(payload, dict):
            return None, None
        pk = _int(payload.get("assigned_object_id"))
        if pk is None:
            return None, None
        for key in ("assigned_object_type", "assigned_object_type_id"):
            value = payload.get(key)
            label = None
            if _int(value) is not None:
                label = self._ct_labels.get(value)
            elif isinstance(value, str):
                label = value.strip().lower()
            elif isinstance(value, dict):
                label = f"{value.get('app_label', '')}.{value.get('model', '')}".lower()
            if label in _ASSIGNABLE:
                return label, pk
        return None, None

    def state_at(self, model, pk, t) -> tuple[dict | None, str]:
        """(payload, provenance) of object ``model``/``pk`` as of time ``t`` (see the module docstring)."""
        key = (_label(model), pk)
        live_row = self._live.get(key)
        if self.live and live_row is not None:
            return live_row, ProvenanceChoices.RECORDED
        changes = self._changes.get(key, ())
        before = after = None
        for change in changes:
            if t is None or change.time <= t:
                before = change
            else:
                after = change
                break
        if before is not None:
            if before.action == "delete":
                return before.prechange_data or {"name": before.object_repr}, ProvenanceChoices.CHANGELOG
            payload = before.postchange_data or before.prechange_data
            return (payload, ProvenanceChoices.CHANGELOG) if payload else (None, ProvenanceChoices.UNKNOWN)
        if after is not None:
            if after.prechange_data:
                return after.prechange_data, ProvenanceChoices.CHANGELOG
            if after.action == "delete":
                return {"name": after.object_repr}, ProvenanceChoices.CHANGELOG
            return None, ProvenanceChoices.UNKNOWN  # created after t: it did not exist yet
        if live_row is not None:
            return live_row, ProvenanceChoices.CURRENT
        return None, ProvenanceChoices.UNKNOWN

    @property
    def base_provenance(self) -> str:
        """Provenance of facts read from the ipaddress change itself."""
        return ProvenanceChoices.RECORDED if self.live else ProvenanceChoices.CHANGELOG

    def identity(self, payload, t) -> dict[str, Any]:
        """
        Identity of an ipaddress payload's assignment as of ``t``.

        ``resolved`` is True when the payload names an interface (so owner and interface names come from
        here); unassigned payloads and FHRP groups only carry their own facts.
        """
        result = {
            "resolved": False,
            "assigned_object_type": "",
            "assigned_object_id": None,
            "interface_name": "",
            "owner_object_type": "",
            "owner_object_id": None,
            "owner_name": "",
            "cluster_name": "",
            "cluster_id": None,
            "mac_address": "",
            "owner_identifiers": {},
            "provenance": self.base_provenance,
            # Parts read from the live inventory ("current"), as {"owner"|"interface"|"cluster"|"mac":
            # (model, id)}: user-facing callers show each only to users who may view that object. Tracked
            # per part, not via the combined provenance (which may be "unknown" while a part is current).
            "current_details": {},
        }
        model, pk = self.assigned_object(payload)
        if model is None:
            return result
        result.update(assigned_object_type=model, assigned_object_id=pk)
        if model not in _PARENTS:
            return result
        result["resolved"] = True
        parent_key, parent_model = _PARENTS[model]

        interface, interface_provenance = self.state_at(model, pk, t)
        interface = interface or {}
        result["interface_name"] = str(interface.get("name") or "")
        if interface_provenance == ProvenanceChoices.CURRENT and result["interface_name"]:
            result["current_details"]["interface"] = (model, pk)
        parent_id = _int(interface.get(parent_key))
        if parent_id is None and (related := self._related_parent.get((model, pk))):
            parent_id = related[1]
        if (mac_id := _int(interface.get("primary_mac_address"))) is not None:
            mac, mac_provenance = self.state_at(MACADDRESS, mac_id, t)
            result["mac_address"] = str((mac or {}).get("mac_address") or "")
            if mac_provenance == ProvenanceChoices.CURRENT:
                result["current_details"]["mac"] = (MACADDRESS, mac_id)
        if parent_id is None:
            result["provenance"] = ProvenanceChoices.UNKNOWN
            return result

        owner, owner_provenance = self.state_at(parent_model, parent_id, t)
        result.update(owner_object_type=parent_model, owner_object_id=parent_id)
        result["provenance"] = weakest(interface_provenance, owner_provenance)
        if not owner:
            return result
        result["owner_name"] = str(owner.get("name") or "")
        result["owner_identifiers"] = self._identifiers(parent_model, owner)
        if owner_provenance == ProvenanceChoices.CURRENT:
            result["current_details"]["owner"] = (parent_model, parent_id)
        if parent_model == VIRTUAL_MACHINE and (cluster_id := _int(owner.get("cluster"))) is not None:
            cluster, cluster_provenance = self.state_at(CLUSTER, cluster_id, t)
            result.update(cluster_id=cluster_id, cluster_name=str((cluster or {}).get("name") or ""))
            if cluster_provenance == ProvenanceChoices.CURRENT:
                result["current_details"]["cluster"] = (CLUSTER, cluster_id)
        return result

    def _identifiers(self, model: str, owner: dict) -> dict[str, dict[str, str]]:
        """Serial / asset tag, plus only the custom fields configured in identity_custom_fields."""
        identifiers = {}
        for field in _BUILTIN_IDENTIFIERS.get(model, ()):
            if value := owner.get(field):
                identifiers[field] = {"value": str(value), "provider": _NETBOX_PROVIDER}
        custom_fields = owner.get("custom_fields")
        if isinstance(custom_fields, dict):
            for key, field, provider in self._identifier_fields.get(model, ()):
                value = custom_fields.get(field)
                if value not in (None, "", [], {}):
                    identifiers[key] = {"value": value, "provider": provider}
        return identifiers
