"""
Asset lifecycle store: HistoricalAsset rows built from NetBox Device and VirtualMachine ObjectChanges.

NetBox purges its changelog after CHANGELOG_RETENTION; these rows keep each device's and virtual
machine's names over time, inventory status history, placement names, identifiers and deletion.

Writes use only bulk_create() and bulk_update() (queryset updates): no save() on a NetBox model, so
recording an asset produces no change record and no signal loop. Applying changes is idempotent and
order-independent: replaying a change, or supplying older changes after newer ones (backfill after
live capture), yields the same names and statuses lists.
"""

from datetime import datetime

from core.models import ObjectChange
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from netbox.plugins import get_plugin_config

__all__ = ("ASSET_MODELS", "apply_asset_changes", "asset_change_type_ids", "asset_changes", "backfill_asset_changes")

#: Object types kept as assets ("app_label.model").
ASSET_MODELS = ("dcim.device", "virtualization.virtualmachine")

#: Payload key -> (app_label, model) of the related object whose name is stored, and the asset column.
RELATED = {
    "cluster": (("virtualization", "cluster"), "cluster_name"),
    "site": (("dcim", "site"), "site_name"),
    "location": (("dcim", "location"), "location_name"),
    "tenant": (("tenancy", "tenant"), "tenant_name"),
    "role": (("dcim", "devicerole"), "role_name"),
}

#: Columns written by bulk_update() for an existing asset.
UPDATE_FIELDS = (
    "name", "names", "cluster_name", "cluster_id", "site_name", "location_name", "tenant_name", "role_name",
    "status", "statuses", "serial", "identifiers", "created_time", "deleted_time", "deleted_by",
    "deleted_change_id", "first_seen", "last_seen", "last_updated",
)

EVIDENCE_CHANGE = "change"
NETBOX_PROVIDER = "netbox"


def asset_change_type_ids() -> list:
    """Content type ids of the asset models (cached by Django's ContentType manager)."""
    return [ContentType.objects.get_by_natural_key(*label.split(".")).pk for label in ASSET_MODELS]


def asset_changes():
    """Every retained Device/VirtualMachine ObjectChange, oldest first."""
    return (
        ObjectChange.objects.filter(changed_object_type_id__in=asset_change_type_ids())
        .select_related("changed_object_type")
        .order_by("pk")
    )


def _label(change) -> str:
    content_type = ContentType.objects.get_for_id(change.changed_object_type_id)
    return f"{content_type.app_label}.{content_type.model}"


def _iso(value) -> str:
    return value.isoformat()


def _time(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


class RelatedNames:
    """
    Names of related objects (cluster, site, ...) as of a change's time, for one batch of changes.

    Evidence order (OPERATIONAL_DESIGN, principle 2): the related object's own changelog valid at T
    (latest change at or before T, else the earliest later change's pre-change name), then its live
    name if it still exists, else empty. Two queries per related model per batch.
    """

    def __init__(self, changes, live: bool = False):
        # live: capture at change time, where the live related object is the state at that time.
        self.at_change_time = live
        wanted = {key: set() for key in RELATED}
        for change in changes:
            for payload in (change.prechange_data, change.postchange_data):
                for key in RELATED:
                    value = (payload or {}).get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        wanted[key].add(value)
        self.history, self.live = {}, {}
        for key, ids in wanted.items():
            if not ids:
                continue
            content_type = ContentType.objects.get_by_natural_key(*RELATED[key][0])
            rows = (
                ObjectChange.objects.filter(changed_object_type=content_type, changed_object_id__in=ids)
                .order_by("time", "pk")
                .values_list("changed_object_id", "time", "action", "prechange_data__name", "postchange_data__name")
            )
            for object_id, time, action, pre, post in rows:
                self.history.setdefault((key, object_id), []).append((time, action, pre, post))
            model = content_type.model_class()
            if model is not None:
                for object_id, name in model.objects.filter(pk__in=ids).values_list("pk", "name"):
                    self.live[(key, object_id)] = name

    def name(self, key, object_id, at) -> str:
        if not isinstance(object_id, int) or isinstance(object_id, bool):
            return ""
        if self.at_change_time and (key, object_id) in self.live:
            return self.live[(key, object_id)]
        entries = self.history.get((key, object_id), [])
        before = [entry for entry in entries if entry[0] <= at]
        if before:
            _, _action, pre, post = before[-1]
            return post or pre or ""
        if entries:
            _, action, pre, _post = entries[0]
            # A later create means the object did not exist yet: a later name is no evidence.
            return "" if str(action).lower() == "create" else (pre or "")
        return self.live.get((key, object_id), "")


def _identifier_fields(label) -> dict:
    """Configured identity custom fields for one model: {identifier key: (custom field, provider)}."""
    configured = get_plugin_config("netbox_ip_history", "identity_custom_fields") or {}
    return {
        key: (spec["custom_field"], spec.get("provider", ""))
        for key, spec in configured.items()
        if isinstance(spec, dict) and spec.get("model") == label and spec.get("custom_field")
    }


def _identifiers(label, payload) -> dict:
    identifiers = {}
    if asset_tag := payload.get("asset_tag"):
        identifiers["asset_tag"] = {"value": asset_tag, "provider": NETBOX_PROVIDER}
    custom_fields = payload.get("custom_fields") or {}
    for key, (field, provider) in _identifier_fields(label).items():
        value = custom_fields.get(field)
        if value not in (None, "", [], {}):
            identifiers[key] = {"value": value, "provider": provider}
    return identifiers


def _merge_names(entries, observations) -> list:
    """
    Collapse name observations into consecutive runs.

    Each stored entry contributes its first_seen (as a start) and last_seen (as an end); each change
    contributes its pre-change name (an end, at the change time) and post-change name (a start).
    At equal times the order is: names that ended there because another name started at that instant
    (rank 0, like a pre-change name), starts (rank 1, like a post-change name), then names still seen
    there (rank 2); stored entries keep their list order within a rank. Sorting by (time, rank, order)
    and collapsing equal consecutive names makes the result independent of the order and repetition of
    the inputs.
    """
    points = []
    for index, entry in enumerate(entries):
        evidence = entry.get("evidence", EVIDENCE_CHANGE)
        first, last = _time(entry.get("first_seen")), _time(entry.get("last_seen"))
        following = entries[index + 1] if index + 1 < len(entries) else None
        ended_by_next = following is not None and _time(following.get("first_seen")) == last
        if first:
            points.append((first, 1, index, entry["name"], evidence))
        if last:
            points.append((last, 0 if ended_by_next else 2, index, entry["name"], evidence))
    offset = len(entries)
    points.extend(
        (time, rank, offset + index, name, evidence) for index, (time, rank, name, evidence) in enumerate(observations)
    )
    points.sort(key=lambda point: point[:3])
    merged = []
    for time, _, _, name, evidence in points:
        if merged and merged[-1]["name"] == name:
            merged[-1]["last_seen"] = _iso(time)
        else:
            merged.append({"name": name, "first_seen": _iso(time), "last_seen": _iso(time), "evidence": evidence})
    return merged


def _merge_statuses(entries, observations) -> list:
    """Collapse status observations (time, change id, status) into runs; each run starts at its first change."""
    points = [(_time(e["since"]), e.get("change_id"), e["status"]) for e in entries if e.get("since")]
    points.extend(observations)
    # An entry without a change id (e.g. a future observation) sorts first at its time and keeps None.
    points.sort(key=lambda point: (point[0], point[1] or 0))
    merged = []
    for time, change_id, status in points:
        if not merged or merged[-1]["status"] != status:
            merged.append({"status": status, "since": _iso(time), "change_id": change_id})
    return merged


def _apply(asset, changes, related, label):
    """Fold ``changes`` (sorted by time, pk) into ``asset`` in memory."""
    name_points, status_points = [], []
    # Changes newer than everything stored set the latest-state columns; a stored change at the same
    # time is never overridden, so replaying it cannot replace a stored value.
    latest = (asset.last_seen, float("inf")) if asset.last_seen else None
    for change in changes:
        pre, post = change.prechange_data or {}, change.postchange_data or {}
        if pre.get("name"):
            name_points.append((change.time, 0, pre["name"], EVIDENCE_CHANGE))
        if post.get("name"):
            name_points.append((change.time, 1, post["name"], EVIDENCE_CHANGE))
        if post.get("status"):
            status_points.append((change.time, change.pk, post["status"]))
        if change.action == "create" and (asset.created_time is None or change.time < asset.created_time):
            asset.created_time = change.time
        if change.action == "delete":
            asset.deleted_time = change.time
            asset.deleted_by = change.user_name or ""
            asset.deleted_change_id = change.pk
        asset.first_seen = min(filter(None, (asset.first_seen, change.time)))
        asset.last_seen = max(filter(None, (asset.last_seen, change.time)))

        if latest is None or (change.time, change.pk) > latest:
            latest = (change.time, change.pk)
            state = post or pre
            for key, (_, column) in RELATED.items():
                setattr(asset, column, related.name(key, state.get(key), change.time))
            cluster_id = state.get("cluster")
            asset.cluster_id = cluster_id if isinstance(cluster_id, int) else None
            # Identifiers keep the last known value: a cleared field does not erase what was recorded.
            if state.get("serial"):
                asset.serial = state["serial"]
            asset.identifiers = {**(asset.identifiers or {}), **_identifiers(label, state)}

    asset.names = _merge_names(asset.names or [], name_points)
    asset.statuses = _merge_statuses(asset.statuses or [], status_points)
    if asset.names:
        asset.name = asset.names[-1]["name"]
    if asset.statuses:
        asset.status = asset.statuses[-1]["status"]


def apply_asset_changes(changes, source=None, live: bool = False) -> int:
    """
    Upsert HistoricalAssets for Device/VirtualMachine ObjectChanges; returns the number of assets changed.

    Other ObjectChanges are ignored. Rows are created empty (ignoring conflicts) and then locked, so
    concurrent capture and backfill of the same asset serialize instead of overwriting each other.
    """
    from ..models import HistoricalAsset
    from ..signals import get_native_source

    type_ids = set(asset_change_type_ids())
    grouped = {}
    for change in changes:
        if change.changed_object_type_id in type_ids:
            grouped.setdefault((_label(change), change.changed_object_id), []).append(change)
    if not grouped:
        return 0
    source = source or get_native_source()
    related = RelatedNames([change for group in grouped.values() for change in group], live=live)

    with transaction.atomic():
        HistoricalAsset.objects.bulk_create(
            [HistoricalAsset(source=source, object_type=label, object_id=pk) for label, pk in grouped],
            ignore_conflicts=True,
        )
        object_ids = {pk for _, pk in grouped}
        assets = {
            (asset.object_type, asset.object_id): asset
            for asset in HistoricalAsset.objects.select_for_update()
            .filter(source=source, object_type__in={label for label, _ in grouped}, object_id__in=object_ids)
            .order_by("pk")
            if (asset.object_type, asset.object_id) in grouped
        }
        now, changed = timezone.now(), []
        for key, group in grouped.items():
            asset = assets[key]
            before = _snapshot(asset)
            group.sort(key=lambda change: (change.time, change.pk))
            _apply(asset, group, related, key[0])
            if _snapshot(asset) != before:
                asset.last_updated = now
                changed.append(asset)
        # A replay leaves the rows untouched (not even last_updated).
        HistoricalAsset.objects.bulk_update(changed, UPDATE_FIELDS)
    return len(changed)


def backfill_asset_changes(batch_size: int = 1000) -> tuple[int, int]:
    """
    Fold every retained Device/VirtualMachine ObjectChange into the asset store.

    Returns (changes read, record updates); updates are counted per batch, so an asset whose changes span several
    batches counts once per batch that changed it, and a replay returns 0.

    Changes logged before the plugin was installed, or before an upgrade to the version that added asset records,
    are otherwise never recorded: live capture only sees later changes. Replaying already applied changes changes
    nothing, and a change older than what is stored never replaces a stored value, so this is safe to repeat.
    Keyset pagination keeps memory bounded on a large change log.
    """
    changes = asset_changes()
    applied, written, last_pk = 0, 0, 0
    while batch := list(changes.filter(pk__gt=last_pk)[:batch_size]):
        written += apply_asset_changes(batch)
        applied += len(batch)
        last_pk = batch[-1].pk
    return applied, written


def _snapshot(asset) -> tuple:
    return tuple(getattr(asset, field) for field in UPDATE_FIELDS if field != "last_updated")
