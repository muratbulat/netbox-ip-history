"""
Coverage indicators (OP-11): how complete the recorded history of one address, and of the system, can be.

Every count and time comes from querysets restricted to what ``user`` may view (``restrict(user, "view")``;
changelog figures additionally require ``core.view_objectchange``), so hidden events, changes, assets or jobs
never show up as numbers. Nothing here reads NetBox's global search cache.

Warning codes (``warnings``, in this order):

``tracking_disabled``
    ``enable_native_event_tracking`` is off: new NetBox changes are not recorded as they happen.
``changelog_retention``
    ``CHANGELOG_RETENTION`` is non-zero and the start of the address's history is not proven (see
    ``possibly_incomplete``): earlier changes may have been purged before they were recorded.
``pending_changes``
    Visible ipaddress ObjectChanges naming this address are not yet recorded as events.
``undated_events``
    Visible events whose source gave no change time; they are excluded from first/last event.
``no_observation``
    Neither an observation of this address nor any observation run is visible: the history was never
    reconciled with the inventory.
``uncaptured_paths_possible``
    Changes made outside a request context (``nbshell``, management commands, ``QuerySet.update()``) are not
    logged by NetBox; only observation runs reconcile them. Raised when observation is not scheduled
    (``observation_interval`` absent or 0), no run is visible, or the last visible run is older than twice the
    interval.

``possibly_incomplete`` is True when the address has history or exists in the inventory and its first dated
visible event is not a creation fact (``created``, ``discovered``, ``moved_here``): the address may have existed
before the first recorded fact (assigned before the plugin was installed or before the retained changelog, or
created outside a request). It is also True with pending changes or native tracking disabled. Observations
(``observed``) never prove a start: they carry the observation time, not the assignment time.
"""

from datetime import timedelta

from django.db.models import Count, Max, Min, Q
from django.utils import timezone
from netbox.plugins import get_plugin_config

from ..choices import EventTypeChoices, EvidenceChoices
from ..models import HistoricalAsset, HistoricalIPEvent
from .normalize import RecordError, normalize_ip
from .timeline import pending_native_changes, vrf_scope_q

__all__ = ("CREATION_EVENTS", "PENDING_NATIVE_CAP", "WARNING_CODES", "ip_coverage", "system_health")

#: Pending native changes are counted up to this many (as views.PENDING_NATIVE_CAP).
PENDING_NATIVE_CAP = 10_000
#: Event types that open an address's history (a provable start).
CREATION_EVENTS = frozenset((EventTypeChoices.CREATED, EventTypeChoices.DISCOVERED, EventTypeChoices.MOVED_HERE))
WARNING_CODES = (
    "tracking_disabled", "changelog_retention", "pending_changes", "undated_events", "no_observation",
    "uncaptured_paths_possible",
)


def _restrict(model, user):
    return model.objects.all() if user is None else model.objects.restrict(user, "view")


def _can_view_changelog(user) -> bool:
    return user is None or user.has_perm("core.view_objectchange")


def changelog_retention_days() -> int:
    """NetBox's CHANGELOG_RETENTION (days; 0 = kept forever), from settings or the dynamic configuration."""
    from netbox.config import get_config

    try:
        return int(get_config().CHANGELOG_RETENTION or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def _tracking_enabled() -> bool:
    return bool(get_plugin_config("netbox_ip_history", "enable_native_event_tracking"))


def _observation_interval() -> int:
    from ..jobs import observation_interval

    return observation_interval()


def oldest_retained_change(user):
    """Time of the oldest core.ObjectChange visible to ``user`` (None without changelog permission)."""
    from core.models import ObjectChange

    if not _can_view_changelog(user):
        return None
    return _restrict(ObjectChange, user).order_by("time").values_list("time", flat=True).first()


def last_observation_run(user):
    """
    Latest time an observation run is known to have happened, from evidence visible to ``user``.

    Observation runs leave three traces: observed events, ``last_observed`` on the devices/VMs they saw, and the
    completed NetBox jobs of InventoryObservationJob (command runs leave no job). None when nothing is visible.
    """
    from core.models import Job

    from ..jobs import InventoryObservationJob

    times = [
        _restrict(HistoricalIPEvent, user)
        .filter(event_type=EventTypeChoices.OBSERVED)
        .aggregate(t=Max("timestamp"))["t"],
        _restrict(HistoricalAsset, user).aggregate(t=Max("last_observed"))["t"],
        _restrict(Job, user)
        .filter(name=InventoryObservationJob.name, status="completed", data__has_key="observed")
        .aggregate(t=Max("completed"))["t"],
    ]
    times = [value for value in times if value is not None]
    return max(times) if times else None


def _reconciliation_stale(interval: int, last_run, now) -> bool:
    return not interval or last_run is None or last_run < now - timedelta(minutes=2 * interval)


def _pending_for_address(canonical_ip: str, user, scope_vrf=None):
    """Pending ipaddress ObjectChanges whose pre- or post-change data (or repr) names this address."""
    ip_filter = Q()
    for field in ("postchange_data__address", "prechange_data__address", "object_repr"):
        ip_filter |= Q(**{field: canonical_ip}) | Q(**{f"{field}__startswith": f"{canonical_ip}/"})
    queryset = pending_native_changes(user).filter(ip_filter)
    if scope_vrf is not None:
        queryset = queryset.filter(Q(postchange_data__vrf=scope_vrf.pk) | Q(prechange_data__vrf=scope_vrf.pk))
    return queryset


def ip_coverage(ip_address, user, scope_vrf=None) -> dict:
    """
    Coverage of one address's history as visible to ``user`` (optionally within NetBox VRF ``scope_vrf``).

    See the module docstring for the warning codes and ``possibly_incomplete``. Invalid addresses yield an
    empty coverage (no events, no pending changes).
    """
    from ipam.models import IPAddress

    try:
        canonical_ip, _ = normalize_ip(ip_address)
    except RecordError:
        canonical_ip = None

    now = timezone.now()
    tracking = _tracking_enabled()
    retention = changelog_retention_days()
    interval = _observation_interval()
    last_run = last_observation_run(user)

    first_event = last_event = last_observation = first_type = None
    undated_count = total = observed_count = pending = 0
    live_exists = False
    if canonical_ip is not None:
        events = _restrict(HistoricalIPEvent, user).filter(ip_address=canonical_ip)
        if scope_vrf is not None:
            events = events.filter(vrf_scope_q(scope_vrf))
        dated = Q(undated=False)
        summary = events.aggregate(
            first=Min("timestamp", filter=dated),
            last=Max("timestamp", filter=dated),
            undated=Count("pk", filter=Q(undated=True)),
            total=Count("pk"),
            observed=Count("pk", filter=Q(evidence=EvidenceChoices.OBSERVED)),
            last_observation=Max("timestamp", filter=Q(event_type=EventTypeChoices.OBSERVED)),
        )
        first_event, last_event = summary["first"], summary["last"]
        undated_count, total, observed_count = summary["undated"], summary["total"], summary["observed"]
        last_observation = summary["last_observation"]
        if first_event is not None:
            first_type = (
                events.filter(undated=False).order_by("timestamp", "pk").values_list("event_type", flat=True).first()
            )
        pending = _pending_for_address(canonical_ip, user, scope_vrf).count()
        live = _restrict(IPAddress, user).filter(address__net_host=canonical_ip)
        if scope_vrf is not None:
            live = live.filter(vrf=scope_vrf)
        live_exists = live.exists()

    unproven_start = (total > 0 or live_exists) and first_type not in CREATION_EVENTS
    warnings = []
    if not tracking:
        warnings.append("tracking_disabled")
    if retention and unproven_start:
        warnings.append("changelog_retention")
    if pending:
        warnings.append("pending_changes")
    if undated_count:
        warnings.append("undated_events")
    if last_observation is None and last_run is None:
        warnings.append("no_observation")
    if _reconciliation_stale(interval, last_run, now):
        warnings.append("uncaptured_paths_possible")

    return {
        "ip_address": canonical_ip,
        "native_tracking_enabled": tracking,
        "changelog_retention_days": retention,
        "oldest_retained_change": oldest_retained_change(user),
        "first_event": first_event,
        "last_event": last_event,
        "event_count": total,
        "undated_count": undated_count,
        "pending_changes": pending,
        "last_observation": last_observation,
        "last_observation_run": last_run,
        "observed_only": total > 0 and observed_count == total,
        "possibly_incomplete": unproven_start or bool(pending) or not tracking,
        "warnings": warnings,
    }


def system_health(user) -> dict:
    """System-wide coverage figures visible to ``user`` (pending changes capped at PENDING_NATIVE_CAP)."""
    now = timezone.now()
    tracking = _tracking_enabled()
    retention = changelog_retention_days()
    interval = _observation_interval()
    last_run = last_observation_run(user)
    pending = pending_native_changes(user)[: PENDING_NATIVE_CAP + 1].count()
    capped = pending > PENDING_NATIVE_CAP

    warnings = []
    if not tracking:
        warnings.append("tracking_disabled")
    if retention:
        warnings.append("changelog_retention")
    if pending:
        warnings.append("pending_changes")
    if last_run is None:
        warnings.append("no_observation")
    if _reconciliation_stale(interval, last_run, now):
        warnings.append("uncaptured_paths_possible")

    return {
        "native_tracking_enabled": tracking,
        "global_search_enabled": bool(get_plugin_config("netbox_ip_history", "enable_global_search")),
        "changelog_retention_days": retention,
        "oldest_retained_change": oldest_retained_change(user),
        "pending_native": min(pending, PENDING_NATIVE_CAP),
        "pending_native_capped": capped,
        "observation_interval": interval,
        "observation_scheduled": bool(interval),
        "last_observation_run": last_run,
        "asset_count": _restrict(HistoricalAsset, user).count(),
        "warnings": warnings,
    }
