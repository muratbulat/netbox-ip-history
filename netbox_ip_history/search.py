"""
Global search indexes.

They are registered only with ``enable_global_search`` on. With it off, this plugin's rows that
still reach NetBox's search cache (left from before, or written by a process still running with
the setting on) are kept out of search results by ``signals.hide_stale_search_result`` -- which
also stops NetBox from rendering them through the missing index -- and deleted by
``purge_search_cache``.
"""

from django.db import DEFAULT_DB_ALIAS
from netbox.plugins import get_plugin_config
from netbox.search import SearchIndex

from .models import HistoricalIPEvent, ImportSource


def global_search_enabled() -> bool:
    """This process's ``enable_global_search`` setting."""
    return bool(get_plugin_config("netbox_ip_history", "enable_global_search"))


class HistoricalIPEventIndex(SearchIndex):
    model = HistoricalIPEvent
    fields = (
        ("ip_address", 100),
        ("hostname", 300),
        ("dns_name", 300),
        ("owner_name", 400),
        ("mac_address", 500),
        ("vrf_name", 1000),
        ("description", 2000),
    )
    display_attrs = ("event_type", "source", "vrf_name", "hostname", "timestamp")

    # Values copied from the current inventory (provenance "current") are visible only with NetBox's own
    # model permissions (services/visibility.py); the search cache cannot apply them, so they are not indexed.
    CURRENT_ONLY_FIELDS = frozenset({"owner_name", "mac_address"})

    @staticmethod
    def get_field_value(instance, field_name):
        if (
            field_name in HistoricalIPEventIndex.CURRENT_ONLY_FIELDS
            and getattr(instance, "identity_provenance", "") == "current"
        ):
            return None
        return SearchIndex.get_field_value(instance, field_name)


class ImportSourceIndex(SearchIndex):
    model = ImportSource
    fields = (
        ("name", 100),
        ("slug", 110),
        ("description", 500),
    )
    display_attrs = ("source_type", "enabled")


indexes = [HistoricalIPEventIndex, ImportSourceIndex] if global_search_enabled() else []


_object_type_ids: dict[str, frozenset[int]] = {}


def plugin_object_type_ids(using=None) -> frozenset[int]:
    """Content type IDs of the indexed models, cached per database alias (see ``clear_object_type_ids``)."""
    from django.contrib.contenttypes.models import ContentType

    alias = using or DEFAULT_DB_ALIAS
    if (ids := _object_type_ids.get(alias)) is None:
        types = ContentType.objects.db_manager(alias).get_for_models(HistoricalIPEvent, ImportSource)
        ids = _object_type_ids[alias] = frozenset(ct.pk for ct in types.values())
    return ids


def clear_object_type_ids() -> None:
    _object_type_ids.clear()


def purge_search_cache(using=None) -> int:
    """
    Delete this plugin's entries, and only those, from NetBox's search cache (extras.CachedValue).

    A single DELETE, as NetBox's own ``clear()`` does: no rows are loaded and no signals fire.
    ``using`` selects the database alias (e.g. a netbox-branching branch schema); by default the
    database router decides.
    """
    from extras.models import CachedValue

    queryset = (CachedValue.objects.using(using) if using else CachedValue.objects).filter(
        object_type__in=plugin_object_type_ids(using)
    )
    return queryset._raw_delete(using=queryset.db)
