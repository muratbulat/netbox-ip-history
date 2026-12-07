"""Real-time capture of native NetBox IP address changes."""

import inspect
import logging

from core.models import ObjectChange
from django.core.signals import request_started
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models.signals import post_init, post_migrate, post_save, pre_delete
from django.dispatch import receiver
from netbox.plugins import get_plugin_config

logger = logging.getLogger("netbox.plugins.netbox_ip_history")

__all__ = ("backfill_native_events", "get_native_source", "record_object_changes")

# Columns updated when an already recorded ObjectChange is recorded again: only the live link to
# the IPAddress. Every descriptive fact (names, owner, interface, tenant, VRF, DNS, status, time,
# raw payload) is insert-only: it is resolved from NetBox as it is now, so updating it would rewrite
# recorded history after an asset, interface, tenant or VRF is renamed or deleted (OP-01).
# raw_data too: NetBox may later amend an ObjectChange's postchange_data in the same request (tag
# changes, core/signals.py), so raw_data is the payload as first recorded, not a refreshed copy.
_UPSERT_FIELDS = ("related_netbox_ip",)


def get_native_source():
    """The singleton ImportSource representing NetBox itself (re-created if deleted)."""
    from django.core.exceptions import ImproperlyConfigured

    from .choices import SourceTypeChoices
    from .models import NATIVE_SOURCE_SLUG, ImportSource

    if ImportSource.objects.filter(slug=NATIVE_SOURCE_SLUG).exclude(source_type=SourceTypeChoices.NETBOX).exists():
        raise ImproperlyConfigured(
            f"ImportSource {NATIVE_SOURCE_SLUG!r} is not of type 'netbox'; rename it so native history can be recorded."
        )
    source, _ = ImportSource.objects.get_or_create(
        slug=NATIVE_SOURCE_SLUG,
        source_type=SourceTypeChoices.NETBOX,
        defaults={
            "name": "NetBox",
            "description": "Native NetBox IP address lifecycle events",
            "source_priority": 1,
        },
    )
    return source


def record_object_changes(changes, source=None, lookup=None, at_change_time=False) -> list:
    """
    Record HistoricalIPEvents for ipaddress ObjectChanges (idempotent per ObjectChange).

    Insert-only for recorded facts: an ObjectChange recorded again only refreshes the event's link
    to the live IPAddress (``_UPSERT_FIELDS``); stored descriptive values are never replaced.
    Writes go through a single bulk upsert: no per-object save() signals, so recording an
    audit event never produces a change-log entry of its own.

    Owner, interface, cluster and MAC are resolved as of each change's time (HistoryResolver):
    from the current objects with provenance ``recorded`` when ``at_change_time`` (the signal,
    which runs as the change is made), else from the changelog (backfill, later recording). An
    address change yields two events (departure and arrival, see describe_facts()).
    """
    from ipam.models import IPAddress

    from .models import HistoricalIPEvent
    from .services.history_state import HistoryResolver
    from .services.timeline import ObjectLookup, describe_facts, native_vrf_identity

    changes = [c for c in changes if c.changed_object_type.model == "ipaddress"]
    if not changes:
        return []
    source = source or get_native_source()
    lookup = lookup or ObjectLookup(
        (p for c in changes for p in (c.prechange_data, c.postchange_data)), interfaces=False
    )
    resolver = HistoryResolver(changes, live=at_change_time)
    live_ips = set(
        IPAddress.objects.filter(pk__in={c.changed_object_id for c in changes}).values_list("pk", flat=True)
    )

    events = []
    for change in changes:
        for suffix, fields, payload, _identity in describe_facts(change, lookup, resolver):
            # The payload the fact describes: VRF names are not unique, so keep the VRF's id and RD.
            vrf_id, vrf_rd = native_vrf_identity(payload, lookup)
            events.append(
                HistoricalIPEvent(
                    **fields,
                    vrf_id=vrf_id,
                    vrf_rd=vrf_rd,
                    timestamp=change.time,
                    source=source,
                    source_record_id=str(change.pk),
                    fingerprint=f"netbox-oc-{change.pk}{suffix}",
                    related_netbox_ip_id=change.changed_object_id if change.changed_object_id in live_ips else None,
                    raw_data={
                        "prechange_data": change.prechange_data or {},
                        "postchange_data": change.postchange_data or {},
                        "object_repr": change.object_repr,
                    },
                )
            )
    if not events:
        return []
    events = HistoricalIPEvent.objects.bulk_create(
        events,
        update_conflicts=True,
        unique_fields=["fingerprint"],
        update_fields=_UPSERT_FIELDS,
    )
    # The instances hold the values resolved now; for changes recorded before, the stored (and
    # authoritative) facts differ. Reload them so callers and the search cache see what is stored.
    events = list(HistoricalIPEvent.objects.filter(pk__in=[e.pk for e in events]).order_by("pk"))

    index_for_search(events, remove_existing=True)
    return events


def index_for_search(events, remove_existing) -> None:
    """
    Add events to NetBox's search cache once the transaction that wrote them commits.

    bulk_create() emits no post_save, so NetBox does not index these events itself. Skipped with
    global search disabled. A failure is logged and never reaches the (committed) caller.
    """
    from .search import global_search_enabled

    if not events or not global_search_enabled():
        return
    using = events[0]._state.db or DEFAULT_DB_ALIAS

    def index():
        from netbox.search.backends import search_backend

        try:
            # NetBox's CachedValue backend writes to the given alias (e.g. a branch schema); the base
            # backend contract has no such argument, so only pass it where it is accepted.
            accepts_using = "using" in inspect.signature(search_backend.cache).parameters
            search_backend.cache(events, remove_existing=remove_existing, **({"using": using} if accepts_using else {}))
        except Exception:
            logger.warning("Adding %s IP history event(s) to global search failed", len(events), exc_info=True)

    transaction.on_commit(index, using=using)


@receiver(post_save, sender=ObjectChange, dispatch_uid="netbox_ip_history_objectchange")
def object_change_receiver(sender, instance, **kwargs):
    if instance.changed_object_type.model != "ipaddress":
        return
    if not get_plugin_config("netbox_ip_history", "enable_native_event_tracking"):
        return
    try:
        # Savepoint: a failure here must never break the IP change being logged.
        with transaction.atomic():
            record_object_changes([instance], at_change_time=True)
    except Exception:
        logger.warning("Failed to record ObjectChange %s as IP history", instance.pk, exc_info=True)


@receiver(pre_delete, sender="netbox_ip_history.ImportJob", dispatch_uid="netbox_ip_history_importjob_delete")
def guard_import_job_delete(sender, instance, **kwargs):
    """
    Deleting an ImportJob cascades to its events, so a user-initiated delete (UI, bulk or API)
    must be allowed to delete every one of them, exactly as a rollback must.
    """
    from netbox.context import current_request
    from utilities.exceptions import AbortRequest

    from .services.import_service import denied_event_deletes

    request = current_request.get()
    if request is None or not getattr(request, "user", None):
        return  # Not a request (shell, management command, job): no acting user to check.
    if denied := denied_event_deletes(instance, request.user):
        # No object names here: NetBox renders this message as HTML.
        raise AbortRequest(
            f"Deleting this import job would delete {denied} event(s) that your object permissions do not "
            "allow you to delete; nothing was deleted."
        )


def backfill_native_events(batch_size=1000) -> int:
    """
    Record every ipaddress ObjectChange that is not yet stored as a native event.

    Already-recorded changes are skipped, so this is cheap to repeat. New events are added
    to NetBox's global search cache as they are written.
    """
    from .services.timeline import pending_native_changes

    pending = pending_native_changes().select_related("changed_object_type").order_by("pk")
    source, total, last_pk = None, 0, 0
    while batch := list(pending.filter(pk__gt=last_pk)[:batch_size]):
        source = source or get_native_source()
        total += len(record_object_changes(batch, source=source))
        last_pk = batch[-1].pk
    return total


@receiver(post_migrate, dispatch_uid="netbox_ip_history_backfill")
def backfill_after_migrate(sender, using=DEFAULT_DB_ALIAS, apps=None, verbosity=1, stdout=None, **kwargs):
    """Make NetBox history recorded before installation (or while tracking was off) visible after migrate."""
    if getattr(sender, "name", None) != "netbox_ip_history" or using != DEFAULT_DB_ALIAS:
        return
    if not (
        get_plugin_config("netbox_ip_history", "enable_native_event_tracking")
        and get_plugin_config("netbox_ip_history", "backfill_on_migrate")
    ):
        return
    try:
        if apps is not None:
            apps.get_model("netbox_ip_history", "HistoricalIPEvent")  # absent after "migrate ... zero"
    except LookupError:
        return
    try:
        recorded = backfill_native_events()
    except Exception:
        logger.warning("Backfilling native IP history after migrate failed", exc_info=True)
    else:
        if recorded and verbosity and stdout is not None:
            stdout.write(f"  netbox_ip_history: recorded {recorded} existing NetBox IP change(s) as history events\n")
    # Devices and VMs changed or deleted before installation (or before the upgrade that added asset records)
    # get their asset records too; without them a deleted machine that never held an address cannot be found.
    try:
        from .services.assets import backfill_asset_changes

        applied, updates = backfill_asset_changes()
    except Exception:
        logger.warning("Backfilling historical assets after migrate failed", exc_info=True)
        return
    if updates and verbosity and stdout is not None:
        # Updates are counted per batch, so one asset spanning several batches counts more than once.
        stdout.write(
            f"  netbox_ip_history: applied {applied} device/VM change(s) to historical asset records "
            f"({updates} record update(s))\n"
        )


# Global search disabled
#
# Rows of this plugin can reach NetBox's search cache after the setting was turned off: left from
# before, or written later by a process still running with it on (RQ worker, un-restarted web
# worker, a deferred indexing batch drained by such a worker), possibly in a netbox-branching
# schema. Two hooks keep them out of global search without touching NetBox:
#   1. hide_stale_search_result (post_init of CachedValue) resolves each such row's object to None
#      as it is loaded. NetBox's search drops results whose object is None (its object permission
#      check) before rendering them, so they are never rendered -- which would fail, as the indexes
#      are not registered -- counted or linked, in any schema.
#   2. purge_stale_search_cache (request_started) deletes them: on the first request of each
#      process, and again on the next request after a search came across one.

_SEARCH_PURGE_UID = "netbox_ip_history_purge_search_cache"
_SEARCH_HIDE_UID = "netbox_ip_history_hide_stale_search_results"


def purge_stale_search_cache(**kwargs):
    """Delete this plugin's search cache entries once, then disconnect (until a search finds more)."""
    from .search import purge_search_cache

    try:
        deleted = purge_search_cache()
    except Exception:
        logger.warning("Removing IP history entries from the global search cache failed", exc_info=True)
        return  # Stay connected and retry on the next request.
    request_started.disconnect(dispatch_uid=_SEARCH_PURGE_UID)
    if deleted:
        logger.info("Global search is disabled: removed %s cached IP history search value(s)", deleted)


def hide_stale_search_result(sender, instance, **kwargs):
    """Make a cached value of this plugin's models resolve to no object while global search is disabled."""
    from .search import global_search_enabled, plugin_object_type_ids

    object_type_id = instance.__dict__.get("object_type_id")  # Never trigger a deferred-field query.
    # The row's database is not known yet in post_init; content type IDs are the same in every
    # schema (netbox-branching copies them), so the default alias's cached IDs apply.
    if object_type_id is None or object_type_id not in plugin_object_type_ids() or global_search_enabled():
        return
    # The object stays cached as None, so prefetch_related() skips it and the GenericForeignKey
    # never looks it up; object_type/object_id themselves are left untouched.
    sender._meta.get_field("object").set_cached_value(instance, None)
    request_started.connect(purge_stale_search_cache, dispatch_uid=_SEARCH_PURGE_UID)


def schedule_search_cache_purge() -> bool:
    """Connect the disabled-search hooks (or disconnect them when enabled); returns whether they are connected."""
    from extras.models import CachedValue

    if get_plugin_config("netbox_ip_history", "enable_global_search"):
        request_started.disconnect(dispatch_uid=_SEARCH_PURGE_UID)
        post_init.disconnect(sender=CachedValue, dispatch_uid=_SEARCH_HIDE_UID)
        return False
    post_init.connect(hide_stale_search_result, sender=CachedValue, dispatch_uid=_SEARCH_HIDE_UID)
    request_started.connect(purge_stale_search_cache, dispatch_uid=_SEARCH_PURGE_UID)
    return True


@receiver(post_migrate, dispatch_uid="netbox_ip_history_search_type_ids")
def reset_search_object_type_ids(**kwargs):
    """Content types can be (re)created by migrate; drop the cached IDs."""
    from .search import clear_object_type_ids

    clear_object_type_ids()


schedule_search_cache_purge()
