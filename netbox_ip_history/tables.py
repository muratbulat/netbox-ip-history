import django_tables2 as tables
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django_tables2.data import TableQuerysetData
from django_tables2.rows import BoundRows
from netbox.tables import NetBoxTable, columns

from .filtersets import ASSET_TYPE_CHOICES
from .models import HistoricalAsset, HistoricalIPEvent, ImportJob, ImportSource
from .services.visibility import (
    asset_ordering_guards,
    event_ordering_guards,
    guard_ordering,
    redact_assets,
    redact_events,
)

__all__ = ("HistoricalAssetTable", "HistoricalIPEventTable", "ImportJobTable", "ImportSourceTable")


class ImportSourceTable(NetBoxTable):
    name = tables.Column(verbose_name=pgettext_lazy("ip history", "Name"), linkify=True)
    source_type = columns.ChoiceFieldColumn(verbose_name=_("Type"))
    enabled = columns.BooleanColumn(verbose_name=_("Enabled"))
    job_count = columns.LinkedCountColumn(
        viewname="plugins:netbox_ip_history:importjob_list",
        url_params={"source_id": "pk"},
        verbose_name=pgettext_lazy("ip history", "Jobs"),
    )
    event_count = columns.LinkedCountColumn(
        viewname="plugins:netbox_ip_history:historicalipevent_list",
        url_params={"source_id": "pk"},
        verbose_name=_("Events"),
    )
    tags = columns.TagColumn(url_name="plugins:netbox_ip_history:importsource_list")

    class Meta(NetBoxTable.Meta):
        model = ImportSource
        fields = (
            "pk", "id", "name", "slug", "source_type", "enabled", "source_timezone", "source_priority",
            "job_count", "event_count", "description", "tags", "created", "last_updated", "actions",
        )
        default_columns = ("pk", "name", "source_type", "enabled", "job_count", "event_count", "description")


class ImportJobTable(NetBoxTable):
    id = tables.Column(verbose_name=pgettext_lazy("ip history", "ID"), linkify=True)
    source = tables.Column(verbose_name=_("Source"), linkify=True)
    status = columns.ChoiceFieldColumn(verbose_name=_("Status"))
    user = tables.Column(verbose_name=_("User"))
    tags = columns.TagColumn(url_name="plugins:netbox_ip_history:importjob_list")
    actions = columns.ActionsColumn(actions=("delete",))

    class Meta(NetBoxTable.Meta):
        model = ImportJob
        fields = (
            "pk", "id", "source", "status", "started", "completed", "user", "filename", "file_size", "file_hash",
            "import_mode", "total_records", "created_records", "duplicate_records", "error_records", "tags",
            "actions",
        )
        default_columns = (
            "pk", "id", "source", "status", "started", "user", "filename", "total_records", "created_records",
            "duplicate_records", "error_records",
        )


class _RedactingTable(NetBoxTable):
    """
    Hides current-inventory details the user may not view (services.visibility) on the rendered page, in one
    batch per page. The records are display copies only: nothing is saved. Exports go through
    views.RedactedExportMixin, which applies the same rule chunk by chunk.
    """

    _ordering_guards: dict = {}

    @staticmethod
    def redact(records, user) -> None:
        raise NotImplementedError

    @staticmethod
    def ordering_guards(user) -> dict:
        raise NotImplementedError

    @NetBoxTable.order_by.setter
    def order_by(self, value):
        # Sorting by a hidden column orders by the value the user sees, before the page is sliced (R2-L1).
        NetBoxTable.order_by.fset(self, value)
        if self._ordering_guards and isinstance(self.data, TableQuerysetData):
            self.data.data = guard_ordering(self.data.data, self._ordering_guards)

    def configure(self, request):
        self._ordering_guards = self.ordering_guards(request.user)
        super().configure(request)
        if (page := getattr(self, "page", None)) is not None:
            records = list(page.object_list.data)
            self.redact(records, request.user)
            page.object_list = BoundRows(data=records, table=self)


class HistoricalIPEventTable(_RedactingTable):
    timestamp = columns.DateTimeColumn(verbose_name=_("Timestamp"), linkify=True)
    undated = columns.BooleanColumn(verbose_name=_("Undated"), false_mark=None)
    ip_address = tables.Column(verbose_name=pgettext_lazy("ip history", "IP Address"), linkify=True)
    event_type = columns.ChoiceFieldColumn(verbose_name=pgettext_lazy("ip history", "Event"))
    source = tables.Column(verbose_name=_("Source"), linkify=True)
    import_job = tables.Column(verbose_name=_("Import Job"), linkify=True)
    related_netbox_ip = tables.Column(verbose_name=_("NetBox IP"), linkify=True)
    tags = columns.TagColumn(url_name="plugins:netbox_ip_history:historicalipevent_list")
    actions = columns.ActionsColumn(actions=("delete",))

    class Meta(NetBoxTable.Meta):
        model = HistoricalIPEvent
        fields = (
            "pk", "id", "timestamp", "undated", "ip_address", "prefix_length", "vrf_name", "vrf_rd", "event_type",
            "source", "import_job", "source_username", "hostname", "dns_name", "owner_type", "owner_name",
            "device_name", "virtual_machine_name", "interface_name", "mac_address", "status", "tenant_name", "site",
            "description", "related_netbox_ip", "tags", "created", "actions",
        )
        default_columns = (
            "pk", "timestamp", "ip_address", "vrf_name", "event_type", "source", "owner_name", "dns_name",
            "interface_name", "source_username",
        )

    @staticmethod
    def redact(records, user) -> None:
        redact_events(records, user)

    @staticmethod
    def ordering_guards(user) -> dict:
        return event_ordering_guards(user)


ASSET_TYPE_LABELS = dict(ASSET_TYPE_CHOICES)


class HistoricalAssetTable(_RedactingTable):
    """Read-only: recorded asset history has no edit or delete actions."""

    name = tables.Column(verbose_name=pgettext_lazy("ip history", "Name"), linkify=True)
    object_type = tables.Column(verbose_name=_("Type"))
    object_id = tables.Column(verbose_name=pgettext_lazy("ip history", "Object ID"))
    source = tables.Column(verbose_name=_("Source"), linkify=True)
    cluster_name = tables.Column(verbose_name=_("Cluster"))
    site_name = tables.Column(verbose_name=_("Site"))
    location_name = tables.Column(verbose_name=_("Location"))
    tenant_name = tables.Column(verbose_name=_("Tenant"))
    role_name = tables.Column(verbose_name=_("Role"))
    status = tables.Column(verbose_name=_("Status"))
    serial = tables.Column(verbose_name=_("Serial number"))
    created_time = columns.DateTimeColumn(verbose_name=_("Created at"))
    deleted_time = columns.DateTimeColumn(verbose_name=_("Deleted at"))
    deleted_by = tables.Column(verbose_name=_("Deleted by"))
    first_seen = columns.DateTimeColumn(verbose_name=_("First seen"))
    last_seen = columns.DateTimeColumn(verbose_name=_("Last seen"))
    tags = columns.TagColumn(url_name="plugins:netbox_ip_history:historicalasset_list")
    actions = columns.ActionsColumn(actions=())

    class Meta(NetBoxTable.Meta):
        model = HistoricalAsset
        fields = (
            "pk", "id", "name", "object_type", "object_id", "source", "cluster_name", "site_name", "location_name",
            "tenant_name", "role_name", "status", "serial", "created_time", "deleted_time", "deleted_by",
            "first_seen", "last_seen", "tags", "actions",
        )
        default_columns = ("name", "object_type", "cluster_name", "site_name", "status", "deleted_time", "last_seen")

    @staticmethod
    def redact(records, user) -> None:
        redact_assets(records, user)

    @staticmethod
    def ordering_guards(user) -> dict:
        return asset_ordering_guards(user)

    def render_object_type(self, value):
        return ASSET_TYPE_LABELS.get(value, value)
