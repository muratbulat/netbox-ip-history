import django_filters
from django import forms
from django.db.models import Q
from django.db.models.expressions import RawSQL
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django_filters.constants import EMPTY_VALUES
from ipam.models import VRF
from netbox.filtersets import NetBoxModelFilterSet
from utilities.filtersets import register_filterset

from .choices import EventTypeChoices, ImportStatusChoices, SourceTypeChoices
from .models import HistoricalAsset, HistoricalIPEvent, ImportJob, ImportSource
from .services.normalize import RecordError, normalize_ip
from .services.query import QuerySyntaxError, parse, search
from .services.visibility import ASSET_GUARDED_FIELDS, asset_guard, can_view_deleted_by, event_field_guards

__all__ = ("HistoricalAssetFilterSet", "HistoricalIPEventFilterSet", "ImportJobFilterSet", "ImportSourceFilterSet")


@register_filterset
class ImportSourceFilterSet(NetBoxModelFilterSet):
    source_type = django_filters.MultipleChoiceFilter(choices=SourceTypeChoices)

    class Meta:
        model = ImportSource
        fields = ("id", "name", "slug", "source_type", "enabled", "source_timezone", "source_priority")

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(name__icontains=value) | Q(slug__icontains=value) | Q(description__icontains=value)
        )


@register_filterset
class ImportJobFilterSet(NetBoxModelFilterSet):
    source_id = django_filters.ModelMultipleChoiceFilter(queryset=ImportSource.objects.all(), label=_("Source (ID)"))
    source = django_filters.ModelMultipleChoiceFilter(
        field_name="source__slug", queryset=ImportSource.objects.all(), to_field_name="slug", label=_("Source (slug)")
    )
    status = django_filters.MultipleChoiceFilter(choices=ImportStatusChoices)

    class Meta:
        model = ImportJob
        fields = ("id", "status", "import_mode", "filename", "file_hash", "started", "completed")

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(filename__icontains=value) | Q(file_hash__istartswith=value) | Q(source__name__icontains=value)
        )


def _request_user(filterset):
    return getattr(getattr(filterset, "request", None), "user", None)


def _guarded_filter_queryset(filterset, queryset, guards):
    """
    django-filter's filter_queryset(), except that a filter on a column ``guards`` names treats rows whose
    value is hidden from the user as if the value were blank: a positive match never selects them, a negated
    one (``__n``, ``__nic``, ...) and ``__empty=true`` always keep them. Hidden values can thus neither be
    matched nor be told apart by excluding them.
    """
    for name, value in filterset.form.cleaned_data.items():
        filter_ = filterset.filters[name]
        guard = guards.get(filter_.field_name) if guards else None
        if guard is None or filter_.method is not None or value in EMPTY_VALUES:
            queryset = filter_.filter(queryset, value)
            continue
        matched = filter_.filter(queryset.filter(guard), value)
        blank_matches = (filter_.lookup_expr == "empty" and bool(value)) or (
            filter_.exclude and filter_.lookup_expr != "empty"
        )
        queryset = queryset.filter(Q(pk__in=matched.values("pk")) | ~guard) if blank_matches else matched
    return queryset


class SearchQueryField(forms.CharField):
    """The ``q`` form field: validates the free text search syntax (services.query)."""

    def validate(self, value):
        super().validate(value)
        parse(value)


class SearchQueryFilter(django_filters.CharFilter):
    field_class = SearchQueryField


@register_filterset
class HistoricalIPEventFilterSet(NetBoxModelFilterSet):
    q = SearchQueryFilter(method="search", label=pgettext_lazy("field label", "Search"))
    ip_address = django_filters.CharFilter(method="filter_ip_address", label=_("IP address"))
    source_id = django_filters.ModelMultipleChoiceFilter(queryset=ImportSource.objects.all(), label=_("Source (ID)"))
    source = django_filters.ModelMultipleChoiceFilter(
        field_name="source__slug", queryset=ImportSource.objects.all(), to_field_name="slug", label=_("Source (slug)")
    )
    import_job_id = django_filters.ModelMultipleChoiceFilter(
        queryset=ImportJob.objects.all(), label=_("Import job (ID)")
    )
    event_type = django_filters.MultipleChoiceFilter(choices=EventTypeChoices)
    vrf = django_filters.CharFilter(method="filter_vrf", label=_("VRF (exact name, RD or 'Global')"))
    vrf_id = django_filters.ModelMultipleChoiceFilter(
        field_name="vrf", queryset=VRF.objects.all(), label=_("NetBox VRF (ID)")
    )
    timestamp_after = django_filters.DateTimeFilter(field_name="timestamp", lookup_expr="gte")
    timestamp_before = django_filters.DateTimeFilter(field_name="timestamp", lookup_expr="lte")

    class Meta:
        model = HistoricalIPEvent
        fields = (
            "id",
            "timestamp",
            "prefix_length",
            "vrf_name",
            "vrf_rd",
            "tenant_name",
            "hostname",
            "dns_name",
            "owner_name",
            "owner_type",
            "interface_name",
            "mac_address",
            "device_name",
            "virtual_machine_name",
            "status",
            "source_username",
            "source_record_id",
        )

    def search(self, queryset, name, value):
        try:
            return search(queryset, value, user=_request_user(self))
        except QuerySyntaxError:
            return queryset.none()

    def filter_queryset(self, queryset):
        # An invalid query must not silently fall back to the unfiltered list (the REST API
        # rejects it with 400 before getting here; the UI shows the error and no rows).
        if "q" in self.form.errors:
            return queryset.none()
        user = _request_user(self)
        return _guarded_filter_queryset(self, queryset, event_field_guards(user) if user is not None else {})

    def filter_ip_address(self, queryset, name, value):
        try:
            return queryset.filter(ip_address=normalize_ip(value)[0])
        except RecordError:
            return queryset.none()

    def filter_vrf(self, queryset, name, value):
        from .services.timeline import global_scope_q

        value = value.strip()
        if not value:
            return queryset
        if value.lower() == "global":
            return queryset.filter(global_scope_q())
        # Exact (case-insensitive): a substring match would let "prod" select "preprod".
        return queryset.filter(Q(vrf_name__iexact=value) | Q(vrf_rd__iexact=value))


#: Object types kept as historical assets, with display labels.
ASSET_TYPE_CHOICES = (
    ("dcim.device", _("Device")),
    ("virtualization.virtualmachine", _("Virtual machine")),
)


@register_filterset
class HistoricalAssetFilterSet(NetBoxModelFilterSet):
    source_id = django_filters.ModelMultipleChoiceFilter(queryset=ImportSource.objects.all(), label=_("Source (ID)"))
    object_type = django_filters.MultipleChoiceFilter(choices=ASSET_TYPE_CHOICES, label=_("Object type"))
    deleted = django_filters.BooleanFilter(method="filter_deleted", label=pgettext_lazy("asset filter", "Deleted"))

    class Meta:
        model = HistoricalAsset
        fields = (
            "id", "object_id", "name", "cluster_name", "cluster_id", "site_name", "location_name", "tenant_name",
            "role_name", "status", "serial", "deleted_by", "deleted_time", "created_time", "first_seen", "last_seen",
        )

    def _guards(self) -> dict:
        """M1: current-detail columns of present assets hidden from the user; deleted_by (changelog)."""
        user = _request_user(self)
        if user is None:
            return {}
        guards = {}
        if (guard := asset_guard(user)) is not None:
            guards = dict.fromkeys(ASSET_GUARDED_FIELDS, guard)
        if not can_view_deleted_by(user):
            guards["deleted_by"] = Q(pk__in=[])
        return guards

    def filter_queryset(self, queryset):
        return _guarded_filter_queryset(self, queryset, self._guards())

    def search(self, queryset, name, value):
        value = value.strip()
        if not value:
            return queryset
        # names (JSON) holds every name the asset had, so former names are found too. Match the name
        # values only, never the JSON text (keys, timestamps).
        pattern = "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        former = RawSQL(
            "SELECT a.id FROM netbox_ip_history_historicalasset a, jsonb_array_elements(a.names) n "
            "WHERE jsonb_typeof(a.names) = 'array' AND n->>'name' ILIKE %s",
            (pattern,),
        )
        current = Q(name__icontains=value) | Q(pk__in=former) | Q(cluster_name__icontains=value) | Q(
            serial__icontains=value
        )
        guard = asset_guard(_request_user(self)) if _request_user(self) is not None else None
        if guard is None:
            return queryset.filter(current)
        # Present assets the user may not view: only names recorded from the changelog (history) match.
        history = RawSQL(
            "SELECT a.id FROM netbox_ip_history_historicalasset a, jsonb_array_elements(a.names) n "
            "WHERE jsonb_typeof(a.names) = 'array' AND n->>'name' ILIKE %s "
            "AND COALESCE(n->>'evidence', '') NOT IN ('observed', 'current')",
            (pattern,),
        )
        return queryset.filter((current & guard) | Q(pk__in=history))

    def filter_deleted(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.filter(deleted_time__isnull=not value)
