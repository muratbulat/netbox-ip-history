import csv
import hashlib
import io
import json
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, Max, Min, Q
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext, pgettext_lazy
from django.views.generic import View
from extras.ui.panels import CustomFieldsPanel, TagsPanel
from ipam.models import IPAddress
from netbox.object_actions import AddObject, BulkDelete, BulkEdit, BulkExport, DeleteObject, EditObject
from netbox.plugins import get_plugin_config
from netbox.ui import attrs, layout, panels
from netbox.views import generic
from utilities.htmx import htmx_partial
from utilities.paginator import EnhancedPaginator, get_paginate_count
from utilities.query import count_related
from utilities.views import ContentTypePermissionRequiredMixin, ViewTab, register_model_view

from . import filtersets, forms, tables, tables_context, ui
from .choices import ImportStatusChoices
from .importers import support_matrix
from .jobs import ImportHistoryJobRunner
from .models import GLOBAL_VRF, HistoricalAsset, HistoricalIPEvent, ImportJob, ImportSource
from .services.coverage import ip_coverage
from .services.import_service import ImportPermissionError, build_importer, rollback_job, run_import
from .services.ownership import MAX_LOOKUP_ADDRESSES, ownership
from .services.query import QuerySyntaxError
from .services.query import parse as parse_search
from .services.timeline import (
    compare_sources,
    get_timeline,
    pending_native_changes,
    search_entries,
    search_events,
)
from .services.visibility import redact_assets, redact_events

PLUGIN = "netbox_ip_history"


class PermissionRequiredView(ContentTypePermissionRequiredMixin, View):
    """Base for plugin workflow pages: default-closed, gated on a single model permission."""

    permission_required: str = ""

    def get_required_permission(self):
        return self.permission_required


#
# Panels
#

class ImportSourcePanel(panels.ObjectAttributesPanel):
    name = attrs.TextAttr("name", label=pgettext_lazy("ip history", "Name"))
    slug = attrs.TextAttr("slug", style="font-monospace", label=pgettext_lazy("ip history", "Slug"))
    source_type = attrs.ChoiceAttr("source_type", label=_("Type"))
    enabled = attrs.BooleanAttr("enabled", label=pgettext_lazy("ip history", "Enabled"))
    source_timezone = attrs.TextAttr("source_timezone", label=_("Timezone"))
    date_order = attrs.ChoiceAttr("date_order", label=_("Date order"))
    source_priority = attrs.NumericAttr("source_priority", label=_("Priority"))
    description = attrs.TextAttr("description", label=pgettext_lazy("ip history", "Description"))


class ImportJobPanel(panels.ObjectAttributesPanel):
    source = attrs.RelatedObjectAttr("source", linkify=True, label=pgettext_lazy("ip history", "Source"))
    status = attrs.ChoiceAttr("status", label=pgettext_lazy("ip history", "Status"))
    import_mode = attrs.ChoiceAttr("import_mode", label=pgettext_lazy("ip history", "Mode"))
    user = attrs.TextAttr("user", label=pgettext_lazy("ip history", "User"))
    started = attrs.DateTimeAttr("started", label=pgettext_lazy("ip history", "Started"))
    completed = attrs.DateTimeAttr("completed", label=pgettext_lazy("ip history", "Completed"))
    filename = attrs.TextAttr("filename", style="font-monospace", label=pgettext_lazy("ip history", "Filename"))
    file_size = attrs.NumericAttr("file_size", label=_("Size (bytes)"))
    file_hash = attrs.TextAttr("file_hash", label=_("SHA-256"), style="font-monospace", copy_button=True)


class ImportJobResultPanel(panels.ObjectAttributesPanel):
    total_records = attrs.NumericAttr("total_records", label=_("Records"))
    created_records = attrs.NumericAttr("created_records", label=pgettext_lazy("import record count", "Created"))
    duplicate_records = attrs.NumericAttr("duplicate_records", label=_("Duplicates"))
    error_records = attrs.NumericAttr("error_records", label=_("Errors"))


class HistoricalIPEventPanel(panels.ObjectAttributesPanel):
    timestamp = attrs.DateTimeAttr("timestamp", label=pgettext_lazy("ip history", "Timestamp"))
    undated = attrs.BooleanAttr("undated", display_false=False, label=pgettext_lazy("ip history", "Undated"))
    ip_address = attrs.TextAttr("ip_address", label=_("IP address"), style="font-monospace", copy_button=True)
    prefix_length = attrs.NumericAttr("prefix_length", label=pgettext_lazy("ip history", "Prefix length"))
    scope = attrs.TextAttr("scope", label=_("VRF"))
    vrf_rd = attrs.TextAttr("vrf_rd", label=_("RD"))
    event_type = attrs.ChoiceAttr("event_type", label=pgettext_lazy("ip history", "Event"))
    source = attrs.RelatedObjectAttr("source", linkify=True, label=pgettext_lazy("ip history", "Source"))
    import_job = attrs.RelatedObjectAttr("import_job", linkify=True, label=pgettext_lazy("ip history", "Import job"))
    source_username = attrs.TextAttr("source_username", label=_("User"))
    source_record_id = attrs.TextAttr("source_record_id", label=_("Source record"))
    related_netbox_ip = attrs.RelatedObjectAttr("related_netbox_ip", linkify=True, label=_("NetBox IP"))


class OwnerTypeAttr(attrs.TextAttr):
    """The stored owner type, translated; the English labels equal the stored values."""

    LABELS = {
        "device": pgettext_lazy("ip history owner type", "device"),
        "virtualmachine": pgettext_lazy("ip history owner type", "virtualmachine"),
    }

    def get_value(self, obj):
        value = super().get_value(obj)
        return self.LABELS.get(value, value)


class HistoricalIPEventOwnerPanel(panels.ObjectAttributesPanel):
    owner_name = attrs.TextAttr("owner_name", label=pgettext_lazy("ip history", "Owner"))
    owner_type = OwnerTypeAttr("owner_type", label=_("Owner type"))
    hostname = attrs.TextAttr("hostname", label=pgettext_lazy("ip history", "Hostname"))
    dns_name = attrs.TextAttr("dns_name", label=_("DNS name"))
    interface_name = attrs.TextAttr("interface_name", label=_("Interface"))
    mac_address = attrs.TextAttr("mac_address", label=_("MAC address"), style="font-monospace")
    device_name = attrs.TextAttr("device_name", label=_("Device"))
    virtual_machine_name = attrs.TextAttr("virtual_machine_name", label=_("Virtual machine"))
    tenant_name = attrs.TextAttr("tenant_name", label=_("Tenant"))
    site = attrs.TextAttr("site", label=pgettext_lazy("ip history", "Site"))
    status = attrs.TextAttr("status", label=pgettext_lazy("ip history", "Status"))
    description = attrs.TextAttr("description", label=pgettext_lazy("ip history", "Description"))


class SourceRecordPanel(panels.JSONPanel):
    """raw_data, hidden for native events from users who may not view the NetBox changelog."""

    def should_render(self, context):
        request = context.get("request")
        return context["object"].can_view_raw_data(getattr(request, "user", None))


#
# Import sources
#

@register_model_view(ImportSource, "list", path="", detail=False)
class ImportSourceListView(generic.ObjectListView):
    queryset = ImportSource.objects.annotate(
        job_count=count_related(ImportJob, "source"),
        event_count=count_related(HistoricalIPEvent, "source"),
    )
    table = tables.ImportSourceTable
    filterset = filtersets.ImportSourceFilterSet
    filterset_form = forms.ImportSourceFilterForm
    actions = (AddObject, BulkExport, BulkEdit, BulkDelete)


@register_model_view(ImportSource)
class ImportSourceView(generic.ObjectView):
    template_name = "generic/object.html"
    queryset = ImportSource.objects.all()
    layout = layout.SimpleLayout(
        left_panels=[ImportSourcePanel(), TagsPanel()],
        right_panels=[panels.JSONPanel("field_mapping", title=_("Field mapping")), CustomFieldsPanel()],
        bottom_panels=[
            panels.ObjectsTablePanel(
                model="netbox_ip_history.ImportJob",
                title=_("Import jobs"),
                filters={"source_id": lambda ctx: ctx["object"].pk},
            ),
        ],
    )


@register_model_view(ImportSource, "add", detail=False)
@register_model_view(ImportSource, "edit")
class ImportSourceEditView(generic.ObjectEditView):
    queryset = ImportSource.objects.all()
    form = forms.ImportSourceForm


@register_model_view(ImportSource, "delete")
class ImportSourceDeleteView(generic.ObjectDeleteView):
    queryset = ImportSource.objects.all()


@register_model_view(ImportSource, "bulk_edit", path="edit", detail=False)
class ImportSourceBulkEditView(generic.BulkEditView):
    queryset = ImportSource.objects.all()
    filterset = filtersets.ImportSourceFilterSet
    table = tables.ImportSourceTable
    form = forms.ImportSourceBulkEditForm


@register_model_view(ImportSource, "bulk_delete", path="delete", detail=False)
class ImportSourceBulkDeleteView(generic.BulkDeleteView):
    queryset = ImportSource.objects.all()
    filterset = filtersets.ImportSourceFilterSet
    table = tables.ImportSourceTable


#
# Import jobs
#

@register_model_view(ImportJob, "list", path="", detail=False)
class ImportJobListView(generic.ObjectListView):
    queryset = ImportJob.objects.select_related("source", "user")
    table = tables.ImportJobTable
    filterset = filtersets.ImportJobFilterSet
    filterset_form = forms.ImportJobFilterForm
    actions = (BulkExport, BulkDelete)


@register_model_view(ImportJob)
class ImportJobView(generic.ObjectView):
    template_name = "generic/object.html"
    queryset = ImportJob.objects.select_related("source", "user")
    actions = (EditObject, DeleteObject)
    layout = layout.SimpleLayout(
        left_panels=[ImportJobPanel(), TagsPanel()],
        right_panels=[
            ImportJobResultPanel(title=_("Result")),
            panels.TemplatePanel("netbox_ip_history/panels/rollback.html", title=_("Rollback")),
            panels.JSONPanel("error_details", title=_("Errors")),
        ],
        bottom_panels=[
            panels.ObjectsTablePanel(
                model="netbox_ip_history.HistoricalIPEvent",
                title=_("Events"),
                filters={"import_job_id": lambda ctx: ctx["object"].pk},
            ),
        ],
    )


@register_model_view(ImportJob, "edit")
class ImportJobEditView(generic.ObjectEditView):
    """Only tags and custom fields are editable; job data is produced by the import."""

    queryset = ImportJob.objects.all()
    form = forms.ImportJobForm


@register_model_view(ImportJob, "delete")
class ImportJobDeleteView(generic.ObjectDeleteView):
    queryset = ImportJob.objects.all()


@register_model_view(ImportJob, "bulk_delete", path="delete", detail=False)
class ImportJobBulkDeleteView(generic.BulkDeleteView):
    queryset = ImportJob.objects.all()
    filterset = filtersets.ImportJobFilterSet
    table = tables.ImportJobTable


@register_model_view(ImportJob, "rollback")
class ImportJobRollbackView(PermissionRequiredView):
    permission_required = f"{PLUGIN}.delete_historicalipevent"

    def post(self, request, pk):
        job = get_object_or_404(ImportJob.objects.restrict(request.user, "change"), pk=pk)
        if job.status == ImportStatusChoices.ROLLED_BACK:
            messages.warning(request, _("Import job {job} was already rolled back.").format(job=job))
        else:
            try:
                deleted = rollback_job(job, user=request.user)
            except ImportPermissionError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(
                    request, _("Rolled back import job {job}: {count} events deleted.").format(job=job, count=deleted)
                )
        return redirect(job.get_absolute_url())


#
# Historical IP events
#

# Pending native changelog entries are counted up to this cap for the search notice.
PENDING_NATIVE_CAP = 10_000


def search_bar_context(request, *, exclude=(), modes=False) -> dict:
    """
    State of the shared search form (inc/search_form.html): the query, every other parameter to keep when the
    query changes (filters, page size; not those named in ``exclude``, which the page renders as inputs itself)
    and the Clear URL, which drops only the query (and the recovery-only parameters).
    A new query starts on page one.
    """
    dropped = {"q", "page", "export", "mode", "at", "asset"}
    preserved = [
        (name, value) for name, values in request.GET.lists()
        if name not in dropped and name not in exclude for value in values
    ]
    params = request.GET.copy()
    for name in dropped:
        params.pop(name, None)
    query = request.GET.get("q", "")
    context = {
        "search_query": query,
        "search_preserved_params": preserved,
        "search_clear_url": f"{request.path}?{params.urlencode()}" if params else request.path,
        "search_mode": "timeline",
        "search_modes": modes,
        "pending_native": 0,
    }
    if query.strip():
        context["pending_native"] = pending_native_changes(request.user)[: PENDING_NATIVE_CAP + 1].count()
        context["pending_native_capped"] = context["pending_native"] > PENDING_NATIVE_CAP
    return context


class RedactedExportMixin:
    """
    Table CSV export (NetBox's ``export=table`` and default export) through the table's ``redact()``: current
    inventory details hidden from the user (services.visibility) are blanked chunk by chunk (one batch of
    queries per chunk, bounded memory), and every cell is neutralised against spreadsheet formulas.
    """

    def export_table(self, table, columns=None, filename=None, delimiter=None):
        from django.conf import settings
        from django.utils.encoding import force_str
        from django.utils.http import content_disposition_header
        from django_tables2.data import TableQuerysetData
        from django_tables2.rows import BoundRow
        from utilities.constants import CSV_DELIMITERS

        exclude_columns = {"pk", "actions"}
        all_columns = [name for name, _column in table.selected_columns + table.available_columns]
        if columns:
            exclude_columns.update(name for name in all_columns if name not in columns)
        table._apply_prefetching(columns=[name for name in all_columns if name not in exclude_columns])
        filename = filename or f"netbox_{self.queryset.model._meta.verbose_name_plural}.csv"
        exported = [
            column for column in table.columns.iterall()
            if not (column.column.exclude_from_export or column.name in exclude_columns)
        ]
        writer = csv.writer(_EchoBuffer(), delimiter=CSV_DELIMITERS[delimiter or "comma"])
        user = self.request.user

        def records():
            if isinstance(table.data, TableQuerysetData):
                return table.data.data.iterator(chunk_size=EXPORT_CHUNK)
            return iter(table.data)

        def body():
            yield writer.writerow([force_str(column.header, strings_only=True) for column in exported])
            for chunk in _chunks(records(), EXPORT_CHUNK):
                table.redact(chunk, user)
                for record in chunk:
                    row = BoundRow(record, table=table)
                    yield writer.writerow([
                        _csv_safe(force_str(row.get_cell_value(column.name), strings_only=True))
                        for column in exported
                    ])

        if getattr(settings, "STREAMING_EXPORTS", False):
            response = StreamingHttpResponse(body(), content_type="text/csv; charset=utf-8")
        else:  # as NetBox's own export: one response body
            response = HttpResponse("".join(body()), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
        return response


class _EchoBuffer:
    def write(self, value):
        return value


@register_model_view(HistoricalIPEvent, "list", path="", detail=False)
class HistoricalIPEventListView(RedactedExportMixin, generic.ObjectListView):
    queryset = HistoricalIPEvent.objects.select_related("source", "import_job", "related_netbox_ip")
    table = tables.HistoricalIPEventTable
    filterset = filtersets.HistoricalIPEventFilterSet
    filterset_form = forms.HistoricalIPEventFilterForm
    actions = (BulkExport, BulkDelete)
    template_name = "netbox_ip_history/historicalipevent_list.html"

    def get(self, request):
        # The filterset returns no rows for an invalid query; say why instead of an empty list.
        self.search_error = None
        try:
            parse_search(request.GET.get("q", ""))
        except QuerySyntaxError as exc:
            self.search_error = _("Invalid search query: {error}").format(error=" ".join(exc.messages))
            if not htmx_partial(request) and "export" not in request.GET:
                messages.error(request, self.search_error)
        return super().get(request)

    def get_extra_context(self, request):
        return {**super().get_extra_context(request), **search_bar_context(request)}

    def get_table(self, data, request, bulk_actions=True):
        table = super().get_table(data, request, bulk_actions)
        if self.search_error:
            table.empty_text = self.search_error
        return table


@register_model_view(HistoricalIPEvent)
class HistoricalIPEventView(generic.ObjectView):
    template_name = "generic/object.html"
    queryset = HistoricalIPEvent.objects.select_related("source", "import_job", "related_netbox_ip")
    actions = (DeleteObject,)
    layout = layout.SimpleLayout(
        left_panels=[HistoricalIPEventPanel(), TagsPanel()],
        right_panels=[
            HistoricalIPEventOwnerPanel(title=pgettext_lazy("ip history", "Assignment")),
            CustomFieldsPanel(),
        ],
        bottom_panels=[SourceRecordPanel("raw_data", title=_("Source record"))],
    )

    def get_extra_context(self, request, instance):
        # Current-inventory details the user may not view are blanked for display (never saved).
        redact_events([instance], request.user)
        return super().get_extra_context(request, instance)


@register_model_view(HistoricalIPEvent, "delete")
class HistoricalIPEventDeleteView(generic.ObjectDeleteView):
    queryset = HistoricalIPEvent.objects.all()


@register_model_view(HistoricalIPEvent, "bulk_delete", path="delete", detail=False)
class HistoricalIPEventBulkDeleteView(generic.BulkDeleteView):
    queryset = HistoricalIPEvent.objects.all()
    filterset = filtersets.HistoricalIPEventFilterSet
    table = tables.HistoricalIPEventTable


#
# Historical assets (read-only: recorded lifecycle history is never edited through the UI)
#

class HistoricalAssetPanel(panels.ObjectAttributesPanel):
    name = attrs.TextAttr("name", label=_("Last known name"))
    object_type = attrs.TextAttr("object_type_label", label=_("Type"))
    object_id = attrs.NumericAttr("object_id", label=pgettext_lazy("ip history", "Object ID"))
    source = attrs.RelatedObjectAttr("source", linkify=True, label=pgettext_lazy("ip history", "Source"))
    status = attrs.TextAttr("status", label=_("Inventory status"))
    serial = attrs.TextAttr("serial", label=_("Serial number"), style="font-monospace")
    created_time = attrs.DateTimeAttr("created_time", label=_("Created at"))
    deleted_time = attrs.DateTimeAttr("deleted_time", label=_("Deleted at"))
    deleted_by = attrs.TextAttr("deleted_by", label=_("Deleted by"))
    first_seen = attrs.DateTimeAttr("first_seen", label=_("First seen"))
    last_seen = attrs.DateTimeAttr("last_seen", label=_("Last seen"))


class HistoricalAssetPlacementPanel(panels.ObjectAttributesPanel):
    cluster_name = attrs.TextAttr("cluster_name", label=_("Cluster"))
    cluster_id = attrs.NumericAttr("cluster_id", label=_("Cluster ID"))
    site_name = attrs.TextAttr("site_name", label=_("Site"))
    location_name = attrs.TextAttr("location_name", label=_("Location"))
    tenant_name = attrs.TextAttr("tenant_name", label=_("Tenant"))
    role_name = attrs.TextAttr("role_name", label=_("Role"))


def _parse_times(entries, *keys) -> list:
    """Copies of JSON timeline entries with their ISO timestamps parsed for display (invalid ones shown empty)."""
    from datetime import datetime

    parsed = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        entry = dict(entry)
        for key in keys:
            try:
                value = entry.get(key)
                entry[key] = value if isinstance(value, datetime) or not value else datetime.fromisoformat(value)
            except (TypeError, ValueError):
                entry[key] = None
        parsed.append(entry)
    return parsed


@register_model_view(HistoricalAsset, "list", path="", detail=False)
class HistoricalAssetListView(RedactedExportMixin, generic.ObjectListView):
    queryset = HistoricalAsset.objects.select_related("source")
    table = tables.HistoricalAssetTable
    filterset = filtersets.HistoricalAssetFilterSet
    filterset_form = forms.HistoricalAssetFilterForm
    actions = (BulkExport,)

    def get_queryset(self, request):
        return HistoricalAsset.objects.restrict(request.user, "view").select_related("source")


@register_model_view(HistoricalAsset)
class HistoricalAssetView(generic.ObjectView):
    template_name = "netbox_ip_history/historicalasset.html"
    queryset = HistoricalAsset.objects.select_related("source")
    actions = ()
    layout = layout.SimpleLayout(
        left_panels=[
            HistoricalAssetPanel(title=_("Historical identity")),
            panels.ContextTablePanel("asset_identifier_table", title=_("Identifiers")),
            TagsPanel(),
        ],
        right_panels=[
            HistoricalAssetPlacementPanel(title=pgettext_lazy("ip history", "Placement")),
            panels.ContextTablePanel("asset_name_table", title=_("Name history")),
            panels.ContextTablePanel("asset_status_table", title=_("Inventory status history")),
            CustomFieldsPanel(),
        ],
        bottom_panels=[
            ui.ContextTemplatePanel(
                "netbox_ip_history/panels/lookup_truncated.html", require="asset_address_truncated",
                title=_("Associated IP addresses: partial list"),
            ),
            panels.ContextTablePanel(
                "asset_address_table",
                title=_("Associated IP addresses"),
                actions=[
                    ui.ContextLinkAction(
                        f"plugins:{PLUGIN}:timeline",
                        # The panel context holds the (redacted) object only; a blanked name links to the empty form.
                        url_params={"mode": "recovery", "q": lambda ctx: getattr(ctx.get("object"), "name", "")},
                        label=_("Recovery lookup"), button_icon="magnify",
                        permissions=[f"{PLUGIN}.view_historicalipevent"],
                    ),
                ],
            ),
        ],
    )

    def get_queryset(self, request):
        return HistoricalAsset.objects.restrict(request.user, "view").select_related("source")

    def get_extra_context(self, request, instance):
        # M1: current-detail columns of a present device / VM the user may not view, and deleted_by without
        # the changelog permission, are blanked for display (never saved).
        redact_assets([instance], request.user)
        instance.object_type_label = tables.ASSET_TYPE_LABELS.get(instance.object_type, instance.object_type)
        identifiers = instance.identifiers if isinstance(instance.identifiers, dict) else {}
        asset_names = _parse_times(instance.names, "first_seen", "last_seen")
        asset_statuses = _parse_times(instance.statuses, "since")
        asset_identifiers = [
            {"key": key, "value": value.get("value"), "provider": value.get("provider", "")}
            if isinstance(value, dict)
            else {"key": key, "value": value, "provider": ""}
            for key, value in sorted(identifiers.items())
        ]
        address_table = asset_address_table(request, instance)
        return {
            **super().get_extra_context(request, instance),
            "asset_title": instance.name,  # blank after redaction where the user may not see it
            "asset_identifier_table": tables_context.AssetIdentifierTable(
                asset_identifiers, empty_text=_("No identifiers recorded.")
            ),
            "asset_name_table": tables_context.AssetNameTable(asset_names, empty_text=_("No names recorded.")),
            "asset_status_table": tables_context.AssetStatusTable(
                asset_statuses, empty_text=_("No status changes recorded.")
            ),
            "asset_address_table": address_table,
            "asset_address_truncated": address_table.truncated,
            "address_limit": MAX_LOOKUP_ADDRESSES,
        }


def asset_address_table(request, asset):
    """
    The addresses this asset held, by its persistent identity (services.recovery.asset_addresses): never by
    name, so renamed and deleted assets keep theirs and assets sharing a host name never borrow each other's.
    ``asset`` is the restricted, redacted instance of the page.
    """
    result = recovery_service().asset_addresses(asset, request.user)
    rows = [_row_presentation(row, n) for n, row in enumerate(result["rows"], start=1)]
    if request.user.has_perm("netbox_ip_history.view_historicalipevent"):
        empty_text = _("No address recorded for this asset.")
    else:
        empty_text = _("Viewing the addresses requires permission to view IP history events.")
    table = tables_context.RecoveryTable(rows, empty_text=empty_text, exclude=("name", "type_label", "actions"))
    table.truncated = result["truncated"]
    return table


#
# Investigation card (shared by the Timeline IP mode and the IP address tab) and the recovery lookup
#

_END_REASONS = {
    "unassigned": pgettext_lazy("ip history", "Unassigned"),
    "deleted": pgettext_lazy("ip history", "Deleted"),
    "moved_away": _("Moved away"),
    "reassigned": _("Reassigned"), "owner_changed": _("Owner changed"),
}
_CONFIDENCE = {"strong": _("Strong"), "weak": _("Weak"), "low": _("Low")}
_CONFIDENCE_COLORS = {"strong": "success", "weak": "warning", "low": "secondary"}
_OWNER_AT_STATUS = {
    "owner": pgettext_lazy("ip history", "Owner"),
    "candidates": _("Several candidates"),
    "unassigned": pgettext_lazy("ip history", "Unassigned"),
    "unknown": _("Unknown"),
}
_OWNER_AT_REASONS = {
    "unassigned": _("The address had been released and was not assigned again at that time."),
    "unknown": _("No recorded evidence covers that time."),
    "candidates": _("The recorded evidence does not identify a single owner; every candidate is listed."),
}
_RECOVERY_TYPES = {"device": _("Device"), "virtual_machine": _("Virtual machine")}
_RECOVERY_OWNERSHIP = {
    "confirmed": pgettext_lazy("ip history", "Confirmed"), "observed": _("Observed"), "inferred": _("Inferred"),
    "ambiguous": _("Ambiguous"), "unknown": _("Unknown"),
}
_RECOVERY_OWNERSHIP_COLORS = {
    "confirmed": "success", "observed": "info", "inferred": "warning", "ambiguous": "danger", "unknown": "secondary",
}
_OBJECT_URLS = {"dcim.device": "dcim:device", "virtualization.virtualmachine": "virtualization:virtualmachine"}


def _object_url(object_type, object_id):
    if object_id is None or object_type not in _OBJECT_URLS:
        return ""
    try:
        return reverse(_OBJECT_URLS[object_type], args=[object_id])
    except NoReverseMatch:  # pragma: no cover - core NetBox routes
        return ""


def coverage_labels(coverage) -> list:
    """Translated labels for the warning codes of ``ip_coverage()`` (one line each)."""
    labels = []
    for code in coverage["warnings"]:
        if code == "tracking_disabled":
            labels.append(_("Native tracking is disabled"))
        elif code == "changelog_retention":
            labels.append(
                _("Older change log entries may have been purged (retention {days} days)").format(
                    days=coverage["changelog_retention_days"]
                )
            )
        elif code == "pending_changes":
            labels.append(
                ngettext(
                    "{count} change not yet recorded", "{count} changes not yet recorded", coverage["pending_changes"]
                ).format(count=coverage["pending_changes"])
            )
        elif code == "undated_events":
            labels.append(_("Undated events present ({count})").format(count=coverage["undated_count"]))
        elif code == "no_observation":
            labels.append(_("Never observed in inventory"))
        elif code == "uncaptured_paths_possible":
            labels.append(_("Changes made outside NetBox requests are not recorded"))
    if coverage["possibly_incomplete"] and "changelog_retention" not in coverage["warnings"]:
        labels.append(_("History may start before the first recorded event"))
    return labels


def _present_period(period, **extra):
    return {
        **period,
        "end_reason_label": _END_REASONS.get(period["end_reason"], period["end_reason"]),
        "confidence_label": _CONFIDENCE.get(period["confidence"], period["confidence"]),
        "confidence_color": _CONFIDENCE_COLORS.get(period["confidence"], "secondary"),
        **extra,
    }


def _present_at(result):
    """Shape the owner_at() result for the template; several candidates are never reduced to one."""
    rows = [result["owner"]] if result["owner"] else list(result["candidates"])
    return {
        **result,
        "status_label": _OWNER_AT_STATUS.get(result["status"], result["status"]),
        "reason": _OWNER_AT_REASONS.get(result["status"], "") if result["status"] != "owner" else "",
        "rows": [
            {**row, "confidence_label": _CONFIDENCE.get(row.get("confidence"), row.get("confidence", "")),
             "url": _object_url(row.get("object_type"), row.get("object_id"))}
            for row in rows
        ],
    }


def investigation_context(request, ip, *, scope_vrf=None, vrf="") -> dict:
    """
    Context of ``inc/investigation.html`` for one address: ownership() and ip_coverage() as ``request.user``
    may see them, plus the optional point-in-time lookup (``at``). One producer for the Timeline IP mode and
    the IP address tab, so both show the same card.
    """
    at_form = forms.OwnerAtForm(request.GET or None)
    at = at_form.cleaned_data.get("at") if request.GET and at_form.is_valid() else None
    data = ownership(ip, request.user, scope_vrf=scope_vrf, vrf=vrf, at=at)
    coverage = ip_coverage(ip, request.user, scope_vrf=scope_vrf)

    owners = []
    for owner in data["owners"]:
        names = owner["names"]
        owners.append({
            **owner,
            "original_name": names[0] if names else owner["name"],
            "url": _object_url(owner["object_type"], owner["object_id"]) if owner.get("present") else "",
        })
    current = data["current_owner"]
    dropped = {"at", "page", "export"}
    periods = [_present_period(p) for p in data["periods"]]
    conflicts = [c for c in data["conflicts"] if c["kind"] == "conflict"]
    hints = [c for c in data["conflicts"] if c["kind"] == "hint"]
    owner_at = _present_at(data["owner_at"]) if at is not None and "owner_at" in data else None
    return {
        "inv_vrf_id": scope_vrf.pk if scope_vrf is not None else None,
        "inv_layout": ui.investigation_layout(),
        "inv_owner_table": tables_context.OwnerTable(owners, empty_text=_("No owner recorded.")),
        "inv_period_table": tables_context.OwnershipPeriodTable(periods, empty_text=_("No ownership period recorded.")),
        "inv_flags": bool(conflicts or hints),
        # The details open when the user asked for a point in time (or mistyped one).
        "inv_expanded": owner_at is not None or bool(at_form.errors),
        "inv_ip": ip,
        "inv_owners": owners,
        "inv_current": current,
        "inv_current_url": _object_url(current["owner_object_type"], current["owner_object_id"]) if current else "",
        "inv_live": data["current"],
        "inv_reuse_count": data["reuse_count"],
        # reuse_count is the number of distinct owners; the address passed to another owner one time less.
        "inv_reuse_times": max(data["reuse_count"] - 1, 0),
        "inv_conflicts": conflicts,
        "inv_hints": hints,
        "inv_deleted": [o for o in owners if o["deleted"]],
        "inv_deleted_periods": [p for p in data["periods"] if p["end_reason"] == "deleted" and p["owner_known"]],
        "inv_coverage_labels": coverage_labels(coverage),
        "inv_at_form": at_form,
        "inv_at": owner_at,
        "inv_action": request.path,
        "inv_hidden": [
            (name, value) for name, values in request.GET.lists() if name not in dropped for value in values
        ],
    }


def recovery_service():
    """The recovery lookup service (services/recovery.py); a function so tests can substitute it."""
    from .services import recovery

    return recovery


def _row_presentation(row, n) -> dict:
    """One contract RecoveryRow shaped for ``inc/recovery_results.html`` (labels, URLs, parsed values)."""
    ip = row.get("ip_address", "")
    vrf_id = row.get("vrf_id")
    timeline = f"{reverse('plugins:netbox_ip_history:timeline')}?ip={quote(str(ip))}"
    if vrf_id is not None:
        timeline += f"&vrf_id={vrf_id}"
    asset_url = ""
    if row.get("asset_pk"):
        asset_url = reverse("plugins:netbox_ip_history:historicalasset", args=[row["asset_pk"]])
    periods = []
    for period in row.get("periods") or []:
        if isinstance(period, dict):
            periods.append(_present_period({"end_reason": "", "confidence": "", **period}))
    return {
        **row,
        "n": n,
        "timeline_url": timeline,
        "asset_url": asset_url,
        "object_url": _object_url(row.get("object_type"), row.get("object_id")) if row.get("present") else "",
        "type_label": _RECOVERY_TYPES.get(row.get("asset_type"), ""),
        "ownership_label": _RECOVERY_OWNERSHIP.get(row.get("ownership"), row.get("ownership") or ""),
        "ownership_color": _RECOVERY_OWNERSHIP_COLORS.get(row.get("ownership"), "secondary"),
        "confidence_label": _CONFIDENCE.get(row.get("confidence"), row.get("confidence") or ""),
        "confidence_color": _CONFIDENCE_COLORS.get(row.get("confidence"), "secondary"),
        "name_rows": [
            {**name, "label": tables_context.NAME_EVIDENCE.get(name.get("evidence"), _("Uncertain")),
             "confirmed": name.get("evidence") == "change"}
            for name in _parse_times(row.get("names") or [], "first_seen", "last_seen")
        ],
        "period_rows": periods,
    }


def recovery_table(rows, kind, at):
    empty = _("No history recorded for this address.") if kind == "ip" else _(
        "No matching asset found in the recorded history."
    )
    return tables_context.RecoveryTable(rows, at=at, empty_text=empty)


def recovery_context(request, text, at_form) -> dict:
    """
    Recovery mode of the unified search: ``recovery_lookup()`` for ``text`` as ``request.user`` may see it.
    Invalid syntax shows the service's own message; nothing is reinterpreted.
    """
    context = {"lookup": None, "recovery_vrf_id": ""}
    text = (text or "").strip()
    if not text or not at_form.is_valid():
        return context
    service = recovery_service()
    kind, _value = service.classify_recovery_query(text)
    if kind == "empty":
        return context
    vrf_id = None
    scope_vrf, scoped = forms.resolve_vrf_id(request.user, request.GET.get("vrf_id"))
    if scoped:
        context["recovery_vrf_id"] = scope_vrf.pk if scope_vrf else request.GET.get("vrf_id", "").strip()
        if scope_vrf is None and kind != "invalid":
            # Malformed, unknown or hidden VRF: indistinguishable from "no history". Invalid syntax still
            # gets the service's own message below (review F3).
            context["lookup"] = {"query": text, "kind": kind, "error": "", "at": at_form.cleaned_data["at"],
                                 "truncated": False, "rows": [], "vrfs": [],
                                 "ip_address": _value if kind == "ip" else ""}
            context["lookup_rows"] = []
            context["recovery_table"] = recovery_table([], kind, at_form.cleaned_data["at"])
            return context
        vrf_id = scope_vrf.pk if scope_vrf else None
    result = service.recovery_lookup(text, request.user, at=at_form.cleaned_data["at"], vrf_id=vrf_id)
    rows = [_row_presentation(row, n) for n, row in enumerate(result.get("rows") or [], start=1)]
    context["recovery_table"] = recovery_table(rows, result.get("kind", kind), result.get("at"))
    context["lookup"] = {**result, "rows": rows}
    context["lookup_rows"] = rows
    context["lookup_vrfs"] = result.get("vrfs") or []
    # Several rows holding the address at the requested time are candidates, never reduced to one.
    context["lookup_ambiguous"] = (
        any(row.get("ownership") == "ambiguous" for row in rows)
        or (result.get("at") is not None and sum(1 for row in rows if row.get("held_at")) > 1)
    )
    return context


#
# NetBox IP address tab
#

@register_model_view(IPAddress, "ip_history", path="ip-history")
class IPAddressHistoryView(generic.ObjectView):
    queryset = IPAddress.objects.all()
    # The tab permission only hides the link; additional_permissions enforces it on the URL too.
    additional_permissions = [f"{PLUGIN}.view_historicalipevent"]
    template_name = "generic/object.html"
    tab = ViewTab(label=_("IP History"), permission=f"{PLUGIN}.view_historicalipevent", weight=5000)
    layout = ui.ip_tab_layout()

    def get_extra_context(self, request, instance):
        # Scoped to this address's own VRF by identity (VRF names are not unique): the same
        # address in other VRFs, even ones sharing this VRF's name, is a different object.
        ip = str(instance.address.ip)
        if instance.vrf:
            events = get_timeline(ip, scope_vrf=instance.vrf, user=request.user)
            investigation = investigation_context(request, ip, scope_vrf=instance.vrf)
        else:
            events = get_timeline(ip, vrf=GLOBAL_VRF, user=request.user)
            investigation = investigation_context(request, ip, vrf=GLOBAL_VRF)
        return {
            "events": events,
            "timeline_table": tables_context.TimelineTable(
                events, empty_text=_("No history recorded for this address.")
            ),
            **investigation,
        }


#
# Workflows
#

_EXPORT_COLUMNS = (
    "timestamp", "ip_address", "vrf", "event_type", "source", "owner_name", "hostname", "dns_name",
    "interface_name", "mac_address", "status", "username", "description",
)


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


EXPORT_CHUNK = 2000


def _chunks(iterable, size):
    chunk = []
    for item in iterable:
        chunk.append(item)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _csv_safe(value):
    """Neutralize spreadsheet formulas (CSV injection) in untrusted imported strings."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def timeline_applied_filters(request, form) -> list[dict]:
    """
    The Timeline's structured filters (and VRF scope) as NetBox applied-filter badges (helpers/applied_filters.html):
    each links to the same page without that filter. The IP address is the page's subject, not a filter.
    """
    applied = []
    for name, field in form.fields.items():
        if name == "ip":
            continue
        value = request.GET.get(name, "").strip()
        if not value:
            continue
        if name == "event_type":
            value = dict(field.choices).get(value, value)
        elif name == "oldest_first":
            value = _("Yes")
        params = request.GET.copy()
        params.pop(name, None)
        params.pop("page", None)
        applied.append({
            "link_url": f"{request.path}?{params.urlencode()}",
            "link_text": _("{label}: {value}").format(label=field.label, value=value),
        })
    if request.GET.get("vrf_id", "").strip():
        params = request.GET.copy()
        for name in ("vrf_id", "page"):
            params.pop(name, None)
        applied.append(
            {"link_url": f"{request.path}?{params.urlencode()}", "link_text": _("VRF scope"), "vrf_scope": True}
        )
    return applied


def timeline_clear_filters_url(request) -> str:
    """The Timeline without any structured filter or VRF scope, keeping its subject (address or search text)."""
    params = {name: request.GET[name] for name in ("ip", "q") if request.GET.get(name, "").strip()}
    return request.path + (f"?{urlencode(params)}" if params else "")


class TimelineView(PermissionRequiredView):
    """
    Without a search query, an IP's merged timeline (stored events plus live changelog entries).
    With a query (or structured filters but no IP), a paginated search of stored events across
    all addresses, using the same query language as the event list.
    """

    permission_required = f"{PLUGIN}.view_historicalipevent"
    template_name = "netbox_ip_history/timeline.html"

    def get(self, request):
        legacy = request.GET.get("asset", "").strip()
        if request.GET.get("mode") == "recovery" or (legacy and "mode" not in request.GET):
            return self.recovery(request, legacy)
        form = forms.TimelineSearchForm(request.GET or None)
        query = request.GET.get("q", "").strip()
        filter_names = set(form.fields)
        context = {
            "form": form, "ip": "", "events": [], "searching": False, "recovery": False,
            **search_bar_context(request, exclude=filter_names, modes=True),
            "search_at_form": forms.RecoverySearchForm(),
            "search_filters_template": "netbox_ip_history/inc/timeline_filters.html",
            "filters_expanded": bool(form.errors) if request.GET else False,
            "filter_count": sum(1 for name in filter_names if request.GET.get(name, "").strip()),
            "search_reset_url": request.path + (f"?{urlencode({'q': query})}" if query else ""),
            "applied_filters": timeline_applied_filters(request, form),
            "applied_filters_clear_url": timeline_clear_filters_url(request),
        }
        if not form.is_valid():
            return render(request, self.template_name, context)
        kwargs = form.timeline_kwargs()
        ip = kwargs["ip_address"]
        scope_vrf, scoped = forms.resolve_vrf_id(request.user, request.GET.get("vrf_id"))
        if scoped:
            context["vrf_id"] = scope_vrf.pk if scope_vrf else request.GET.get("vrf_id", "").strip()
            context["scope_vrf"] = scope_vrf
            for applied in context["applied_filters"]:
                if applied.get("vrf_scope"):
                    applied["link_text"] = _("VRF scope: {vrf}").format(
                        vrf=f"{scope_vrf.name} ({scope_vrf.rd})" if scope_vrf and scope_vrf.rd
                        else scope_vrf.name if scope_vrf else _("unavailable")
                    )
            if scope_vrf is None:
                # Malformed, unknown or hidden VRF id: no results, indistinguishable from "none".
                export = request.GET.get("export")
                if export in ("csv", "json"):
                    return self._export([], ip or "search", export)
                context.update(
                    ip=ip, total=0, source_count=0, first_seen=None, last_seen=None, searching=not ip,
                    timeline_table=tables_context.TimelineTable(
                        [], show_ip=not ip, empty_text=_("No history recorded for this address.") if ip else _(
                            "No events match the search."
                        ),
                    ),
                )
                return render(request, self.template_name, context)
            kwargs["scope_vrf"] = scope_vrf
        filters = {k: v for k, v in kwargs.items() if k not in ("ip_address", "oldest_first") and v}
        export = request.GET.get("export")

        if query or (filters and not ip):
            try:
                queryset = search_events(query, user=request.user, **kwargs)
            except QuerySyntaxError as exc:
                # As on the Events list: NetBox's error message, and the reason in the (empty) results table.
                error = _("Invalid search query: {error}").format(error=" ".join(exc.messages))
                messages.error(request, error)
                context.update(
                    ip=ip, search_error=error, total=0, source_count=0, first_seen=None,
                    last_seen=None, timeline_table=tables_context.TimelineTable([], show_ip=True, empty_text=error),
                )
                return render(request, self.template_name, context)
            if export in ("csv", "json"):
                return self._stream_export(queryset, export, user=request.user)
            paginator = EnhancedPaginator(queryset, get_paginate_count(request))
            page = paginator.get_page(request.GET.get("page"))
            summary = queryset.order_by().aggregate(
                sources=Count("source", distinct=True),
                first_seen=Min("timestamp", filter=Q(undated=False)),
                last_seen=Max("timestamp", filter=Q(undated=False)),
            )
            events = search_entries(page.object_list, user=request.user)
            context.update(
                ip=ip, searching=True, paginator=paginator, page=page, events=events,
                timeline_table=tables_context.TimelineTable(
                    events, show_ip=True, empty_text=_("No events match the search.")
                ),
                total=paginator.count, source_count=summary["sources"],
                first_seen=summary["first_seen"], last_seen=summary["last_seen"],
            )
            return render(request, self.template_name, context)

        if ip:
            events = get_timeline(**kwargs, user=request.user)
            if export in ("csv", "json"):
                return self._export(events, ip, export)
            context.update(
                investigation_context(request, ip, scope_vrf=kwargs.get("scope_vrf"), vrf=kwargs.get("vrf", "")),
            )
            context.update(
                ip=ip, events=events, total=len(events), source_count=len({e["source"] for e in events}),
                timeline_table=tables_context.TimelineTable(
                    events, empty_text=_("No history recorded for this address.")
                ),
                # Undated events carry the import time, not a change time: not a period boundary.
                first_seen=min((e["timestamp"] for e in events if not e["undated"]), default=None),
                last_seen=max((e["timestamp"] for e in events if not e["undated"]), default=None),
            )
        return render(request, self.template_name, context)

    def recovery(self, request, legacy=""):
        """Recovery lookup mode: ``?mode=recovery&q=&at=&vrf_id=`` (legacy ``?asset=&at=`` is the same)."""
        text = request.GET.get("q", "").strip() or legacy
        at_form = forms.RecoverySearchForm(request.GET)
        timeline_only = {*forms.TimelineSearchForm.base_fields, "page", "export"}
        context = {
            "recovery": True, "search_mode": "recovery", "search_modes": True, "search_query": text,
            "search_preserved_params": [], "search_at_form": at_form,
            "search_clear_url": f"{request.path}?mode=recovery", "search_filters_template": "",
            "recovery_ignored": any(request.GET.get(name, "").strip() for name in timeline_only),
            **recovery_context(request, text, at_form),
        }
        return render(request, self.template_name, context)

    @staticmethod
    def _stream_export(queryset, export_format, user=None):
        """Export every matching event, streamed in chunks (bounded memory for any result size)."""

        def rows():
            for chunk in _chunks(queryset.iterator(chunk_size=EXPORT_CHUNK), EXPORT_CHUNK):
                for entry in search_entries(chunk, user=user):
                    yield {key: entry.get(key) for key in _EXPORT_COLUMNS}

        filename = f"ip-history-search-{timezone.now():%Y%m%d%H%M%S}.{export_format}"
        if export_format == "json":
            def body():
                yield "["
                for index, row in enumerate(rows()):
                    yield ("," if index else "") + "\n  " + json.dumps(row, cls=DjangoJSONEncoder)
                yield "\n]\n"

            response = StreamingHttpResponse(body(), content_type="application/json")
        else:
            def body():
                buffer = io.StringIO()
                writer = csv.DictWriter(buffer, fieldnames=_EXPORT_COLUMNS)
                writer.writeheader()
                for row in rows():
                    writer.writerow({key: _csv_safe(value) for key, value in row.items()})
                    if buffer.tell() > 65536:
                        yield buffer.getvalue()
                        buffer.seek(0)
                        buffer.truncate()
                yield buffer.getvalue()

            response = StreamingHttpResponse(body(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @staticmethod
    def _export(events, ip, export_format):
        filename = f"ip-history-{ip.replace(':', '_')}-{timezone.now():%Y%m%d%H%M%S}.{export_format}"
        rows = [{key: event.get(key) for key in _EXPORT_COLUMNS} for event in events]
        if export_format == "json":
            response = HttpResponse(
                json.dumps(rows, cls=DjangoJSONEncoder, indent=2), content_type="application/json"
            )
        else:
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=_EXPORT_COLUMNS)
            writer.writeheader()
            writer.writerows({key: _csv_safe(value) for key, value in row.items()} for row in rows)
            response = HttpResponse(buffer.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class CompareView(PermissionRequiredView):
    permission_required = f"{PLUGIN}.view_historicalipevent"

    def get(self, request):
        form = forms.CompareForm(request.GET or None)
        rows, ip, in_netbox, vrf_id = [], "", False, ""
        if form.is_valid() and form.cleaned_data["ip"]:
            ip = form.cleaned_data["ip"]
            scope_vrf, scoped = forms.resolve_vrf_id(request.user, request.GET.get("vrf_id"))
            if scoped:
                vrf_id = scope_vrf.pk if scope_vrf else request.GET.get("vrf_id", "").strip()
            if not scoped or scope_vrf is not None:
                rows = compare_sources(ip, user=request.user, scope_vrf=scope_vrf)
                # Only objects the user may view count: a hidden address must not be revealed.
                existing = IPAddress.objects.restrict(request.user, "view").filter(address__net_host=ip)
                if scope_vrf is not None:
                    existing = existing.filter(vrf=scope_vrf)
                in_netbox = existing.exists()
        return render(
            request,
            "netbox_ip_history/compare.html",
            {
                "form": form, "ip": ip, "rows": rows, "in_netbox": in_netbox, "vrf_id": vrf_id,
                "comparison_table": tables_context.SourceComparisonTable(
                    rows, empty_text=_("No source has a record of this address.")
                ),
            },
        )


class SourceSupportView(PermissionRequiredView):
    permission_required = f"{PLUGIN}.view_importsource"

    def get(self, request):
        matrix = support_matrix()
        return render(
            request,
            "netbox_ip_history/source_support.html",
            {"support_table": tables_context.SupportMatrixTable(matrix)},
        )


class ImportView(PermissionRequiredView):
    permission_required = f"{PLUGIN}.add_historicalipevent"
    additional_permissions = [f"{PLUGIN}.add_importjob"]
    template_name = "netbox_ip_history/import.html"

    def get(self, request):
        return render(request, self.template_name, {"form": forms.ImportForm(user=request.user)})

    def post(self, request):
        form = forms.ImportForm(request.POST, request.FILES, user=request.user)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        source = form.cleaned_data["source"]
        upload = form.cleaned_data["file"]
        data = upload.read()
        fmt, delimiter = form.cleaned_data["format"], form.cleaned_data["delimiter"] or ","
        dry_run = form.cleaned_data["dry_run"]

        threshold = get_plugin_config(PLUGIN, "background_import_threshold")
        if not dry_run and (form.cleaned_data["background"] or len(data) >= threshold):
            job = ImportJob.objects.create(
                source=source, user=request.user, filename=upload.name[:255], file_size=len(data),
                file_hash=hashlib.sha256(data).hexdigest(), status=ImportStatusChoices.PENDING,
            )
            ImportHistoryJobRunner.enqueue(
                instance=job, user=request.user, data=data, format=fmt, delimiter=delimiter
            )
            messages.info(request, _("Import queued as a background job."))
            return redirect(job.get_absolute_url())

        try:
            importer = build_importer(source, data, format=fmt, delimiter=delimiter)
            result, job = run_import(
                source, importer, dry_run=dry_run, user=request.user, filename=upload.name, data=data
            )
        except Exception as exc:
            form.add_error(None, _("Import failed: {error}").format(error=exc))
            return render(request, self.template_name, {"form": form})

        for warning in result.warnings:
            messages.warning(request, warning)
        if job is not None:
            messages.success(
                request,
                _("Imported {created} of {total} records.").format(created=result.created, total=result.total),
            )
            return redirect(job.get_absolute_url())
        return render(
            request,
            self.template_name,
            {
                "form": form, "result": result, "source": source, "filename": upload.name,
                "preview_table": tables_context.ImportPreviewTable(result.preview) if result.preview else None,
            },
        )
