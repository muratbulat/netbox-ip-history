from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from netbox.models import NetBoxModel
from netbox.models.features import JobsMixin

from .choices import (
    DateOrderChoices,
    EventTypeChoices,
    EvidenceChoices,
    ImportModeChoices,
    ImportStatusChoices,
    ProvenanceChoices,
    RepairActionChoices,
    RepairClassificationChoices,
    RepairModeChoices,
    SourceTypeChoices,
)

__all__ = (
    "HistoricalAsset",
    "HistoricalIPEvent",
    "HistoryRepairChange",
    "HistoryRepairRun",
    "ImportJob",
    "ImportSource",
)

#: Canonical scope label for addresses outside any VRF.
GLOBAL_VRF = "Global"

#: Slug of the single ImportSource representing NetBox itself (source_type "netbox").
NATIVE_SOURCE_SLUG = "netbox"


class ImportSource(NetBoxModel):
    """A system of record that IP history is imported from (or NetBox itself)."""

    name = models.CharField(verbose_name=_("name"), max_length=100, unique=True)
    slug = models.SlugField(verbose_name=_("slug"), max_length=100, unique=True)
    source_type = models.CharField(verbose_name=_("source type"), max_length=20, choices=SourceTypeChoices)
    enabled = models.BooleanField(verbose_name=_("enabled"), default=True)
    description = models.TextField(verbose_name=_("description"), blank=True)
    source_timezone = models.CharField(
        verbose_name=_("source timezone"),
        max_length=64,
        blank=True,
        help_text=_("IANA timezone applied to naive timestamps in imported files (e.g. Europe/Istanbul)."),
    )
    date_order = models.CharField(
        verbose_name=_("date order"),
        max_length=3,
        choices=DateOrderChoices,
        default=DateOrderChoices.DAY_FIRST,
        help_text=_("How ambiguous slash-separated dates such as 03/04/2025 are read."),
    )
    field_mapping = models.JSONField(
        verbose_name=_("field mapping"),
        default=dict,
        blank=True,
        help_text=_("Optional mapping of normalized field name to source column name."),
    )
    source_priority = models.PositiveIntegerField(verbose_name=_("priority"), default=100)

    clone_fields = ("source_type", "enabled", "source_timezone", "date_order", "field_mapping", "source_priority")

    class Meta:
        ordering = ("name",)
        verbose_name = _("import source")
        verbose_name_plural = _("import sources")

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("plugins:netbox_ip_history:importsource", args=[self.pk])

    def clean(self):
        super().clean()
        errors = {}
        if self.source_timezone:
            try:
                ZoneInfo(self.source_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                errors["source_timezone"] = _(
                    "Unknown timezone {name!r}; use an IANA name such as Europe/Istanbul."
                ).format(name=self.source_timezone)
        if mapping_error := self._field_mapping_error():
            errors["field_mapping"] = mapping_error
        is_native_type = self.source_type == SourceTypeChoices.NETBOX
        if is_native_type and self.slug != NATIVE_SOURCE_SLUG:
            errors["source_type"] = _(
                "Reserved for NetBox's own history. To import another NetBox instance's changelog, "
                "use \"NetBox changelog export\"."
            )
        elif self.slug == NATIVE_SOURCE_SLUG and not is_native_type:
            errors["slug"] = _("The slug \"{slug}\" is reserved for NetBox's own history.").format(slug=self.slug)
        if errors:
            raise ValidationError(errors)

    def _field_mapping_error(self):
        from .importers.base import DEFAULT_ALIASES  # importers import models; avoid the import cycle

        mapping = self.field_mapping
        if mapping in (None, ""):
            return None
        if not isinstance(mapping, dict):
            return _("Must be a JSON object mapping field names to source column names.")
        unknown = sorted(str(key) for key in mapping if key not in DEFAULT_ALIASES)
        if unknown:
            return _("Unknown field(s): {unknown}. Valid fields: {valid}.").format(
                unknown=", ".join(unknown), valid=", ".join(sorted(DEFAULT_ALIASES))
            )
        if not all(isinstance(column, str) and column.strip() for column in mapping.values()):
            return _("Every field must map to a non-empty source column name.")
        return None


class ImportJob(JobsMixin, NetBoxModel):
    """One import of a file into HistoricalIPEvent rows; the unit of rollback."""

    source = models.ForeignKey(
        to=ImportSource, on_delete=models.PROTECT, related_name="jobs", verbose_name=_("source")
    )
    started = models.DateTimeField(verbose_name=pgettext_lazy("ip history", "started"), auto_now_add=True)
    completed = models.DateTimeField(verbose_name=pgettext_lazy("ip history", "completed"), null=True, blank=True)
    status = models.CharField(
        verbose_name=_("status"), max_length=20, choices=ImportStatusChoices, default=ImportStatusChoices.PENDING
    )
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    filename = models.CharField(verbose_name=_("filename"), max_length=255, blank=True)
    file_hash = models.CharField(verbose_name=_("SHA-256"), max_length=64, blank=True)
    file_size = models.PositiveBigIntegerField(verbose_name=_("file size"), null=True, blank=True)
    import_mode = models.CharField(
        verbose_name=_("import mode"),
        max_length=30,
        choices=ImportModeChoices,
        default=ImportModeChoices.HISTORY_ONLY,
    )
    total_records = models.PositiveIntegerField(default=0)
    processed_records = models.PositiveIntegerField(default=0)
    created_records = models.PositiveIntegerField(default=0)
    updated_records = models.PositiveIntegerField(default=0)
    skipped_records = models.PositiveIntegerField(default=0)
    duplicate_records = models.PositiveIntegerField(default=0)
    conflict_records = models.PositiveIntegerField(default=0)
    error_records = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict, blank=True)
    error_details = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ("-started",)
        verbose_name = _("import job")
        verbose_name_plural = _("import jobs")

    def __str__(self):
        return f"{self.source} #{self.pk}" if self.pk else str(self.source)

    def get_absolute_url(self):
        return reverse("plugins:netbox_ip_history:importjob", args=[self.pk])

    def get_status_color(self):
        return ImportStatusChoices.colors.get(self.status)


class HistoricalIPEvent(NetBoxModel):
    """A single point-in-time fact about an IP address, native or imported."""

    timestamp = models.DateTimeField(verbose_name=_("timestamp"))
    # Not "snapshot": NetBox's change logging calls instance.snapshot() before deletes.
    undated = models.BooleanField(
        verbose_name=_("undated"),
        default=False,
        help_text=_("The source gave no change time; the timestamp is when the record was imported."),
    )
    ip_address = models.GenericIPAddressField(verbose_name=_("IP address"))
    prefix_length = models.PositiveSmallIntegerField(null=True, blank=True)
    vrf_name = models.CharField(verbose_name=_("VRF"), max_length=255, blank=True)
    vrf_rd = models.CharField(verbose_name=_("route distinguisher"), max_length=255, blank=True)
    # Stable identity of the NetBox VRF a native event belongs to (VRF names are not unique).
    # vrf_name/vrf_rd keep the recorded text when the VRF is later renamed or deleted.
    vrf = models.ForeignKey(
        to="ipam.VRF",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("NetBox VRF"),
    )
    source_scope_identifier = models.CharField(max_length=255, blank=True)
    tenant_name = models.CharField(verbose_name=_("tenant"), max_length=255, blank=True)
    event_type = models.CharField(verbose_name=_("event type"), max_length=30, choices=EventTypeChoices)
    source = models.ForeignKey(
        to=ImportSource, on_delete=models.PROTECT, related_name="events", verbose_name=_("source")
    )
    source_record_id = models.CharField(max_length=255, blank=True)
    source_event_type = models.CharField(max_length=255, blank=True)
    source_username = models.CharField(verbose_name=_("user"), max_length=255, blank=True)
    hostname = models.CharField(verbose_name=_("hostname"), max_length=255, blank=True)
    dns_name = models.CharField(verbose_name=_("DNS name"), max_length=255, blank=True)
    description = models.TextField(verbose_name=_("description"), blank=True)
    owner_type = models.CharField(max_length=64, blank=True)
    owner_name = models.CharField(verbose_name=pgettext_lazy("ip history", "owner"), max_length=255, blank=True)
    interface_name = models.CharField(verbose_name=_("interface"), max_length=255, blank=True)
    mac_address = models.CharField(verbose_name=_("MAC address"), max_length=64, blank=True)
    device_name = models.CharField(verbose_name=_("device"), max_length=255, blank=True)
    virtual_machine_name = models.CharField(verbose_name=_("virtual machine"), max_length=255, blank=True)
    status = models.CharField(verbose_name=_("status"), max_length=255, blank=True)
    location = models.CharField(max_length=255, blank=True)
    site = models.CharField(max_length=255, blank=True)
    role = models.CharField(max_length=255, blank=True)
    tags_snapshot = models.JSONField(default=list, blank=True)
    custom_fields_snapshot = models.JSONField(default=dict, blank=True)
    raw_data = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64, unique=True, editable=False)
    import_job = models.ForeignKey(
        to=ImportJob, on_delete=models.CASCADE, related_name="events", null=True, blank=True
    )
    related_netbox_ip = models.ForeignKey(
        to="ipam.IPAddress", on_delete=models.SET_NULL, related_name="+", null=True, blank=True
    )
    # Historical identity (0015). Insert-only for native recording; blank/NULL on legacy rows.
    evidence = models.CharField(
        verbose_name=_("evidence"), max_length=16, choices=EvidenceChoices, blank=True,
        help_text=_("How the fact was obtained. Blank on older events (native: recorded change; else imported)."),
    )
    identity_provenance = models.CharField(
        verbose_name=_("identity provenance"), max_length=16, choices=ProvenanceChoices, blank=True,
        help_text=_("Where the owner and interface names came from."),
    )
    # Object ids are plain integers, not foreign keys: they must survive deletion of the object.
    assigned_object_type = models.CharField(verbose_name=_("assigned object type"), max_length=100, blank=True)
    assigned_object_id = models.BigIntegerField(verbose_name=_("assigned object ID"), null=True, blank=True)
    owner_object_type = models.CharField(verbose_name=_("owner object type"), max_length=100, blank=True)
    owner_object_id = models.BigIntegerField(verbose_name=_("owner object ID"), null=True, blank=True)
    cluster_name = models.CharField(verbose_name=_("cluster"), max_length=255, blank=True)
    cluster_id = models.BigIntegerField(verbose_name=_("cluster ID"), null=True, blank=True)
    owner_identifiers = models.JSONField(verbose_name=_("owner identifiers"), default=dict, blank=True)
    counterpart_ip_address = models.GenericIPAddressField(
        verbose_name=_("counterpart IP address"), null=True, blank=True,
        help_text=_("The other address of an address change."),
    )

    class Meta:
        ordering = ("-timestamp", "-pk")
        verbose_name = _("historical IP event")
        verbose_name_plural = _("historical IP events")
        indexes = [
            models.Index(fields=("ip_address", "vrf_name", "-timestamp"), name="nih_event_ip_vrf_time"),
            models.Index(fields=("source", "-timestamp"), name="nih_event_source_time"),
            models.Index(fields=("event_type", "-timestamp"), name="nih_event_type_time"),
            models.Index(fields=("import_job",), name="nih_event_job"),
            # Partial: legacy rows have no owner/counterpart, so the indexes only cover rows that can match.
            models.Index(
                fields=("owner_object_type", "owner_object_id"),
                name="nih_event_owner_object",
                condition=models.Q(owner_object_id__isnull=False),
            ),
            models.Index(
                fields=("counterpart_ip_address",),
                name="nih_event_counterpart",
                condition=models.Q(counterpart_ip_address__isnull=False),
            ),
        ]

    def __str__(self):
        return f"{self.ip_address} {self.get_event_type_display()} @ {self.timestamp:%Y-%m-%d %H:%M}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_ip_history:historicalipevent", args=[self.pk])

    def get_event_type_color(self):
        return EventTypeChoices.colors.get(self.event_type)

    @property
    def scope(self):
        return self.vrf_name or self.vrf_rd or GLOBAL_VRF

    @property
    def is_native(self):
        return self.source.source_type == SourceTypeChoices.NETBOX

    def can_view_raw_data(self, user) -> bool:
        """
        Native events copy a core.ObjectChange's full pre/post-change data into raw_data, so
        only users who may view the changelog may see it (as for live ObjectChanges).
        """
        return not self.is_native or (user is not None and user.has_perm("core.view_objectchange"))


class HistoricalAsset(NetBoxModel):
    """
    Lifecycle of a device or virtual machine as seen by one source (names, status, deletion).

    Written only through bulk/queryset operations so that it creates no change records. Kept because
    NetBox purges its changelog; the object id survives deletion of the object.
    """

    source = models.ForeignKey(
        to=ImportSource, on_delete=models.PROTECT, related_name="assets", verbose_name=_("source")
    )
    object_type = models.CharField(verbose_name=_("object type"), max_length=100)
    object_id = models.BigIntegerField(verbose_name=_("object ID"))
    name = models.CharField(verbose_name=_("name"), max_length=255, blank=True)
    # [{"name", "first_seen", "last_seen", "evidence"}]
    names = models.JSONField(verbose_name=_("names"), default=list, blank=True)
    cluster_name = models.CharField(verbose_name=_("cluster"), max_length=255, blank=True)
    cluster_id = models.BigIntegerField(verbose_name=_("cluster ID"), null=True, blank=True)
    site_name = models.CharField(verbose_name=pgettext_lazy("ip history", "site"), max_length=255, blank=True)
    location_name = models.CharField(verbose_name=_("location"), max_length=255, blank=True)
    tenant_name = models.CharField(verbose_name=_("tenant"), max_length=255, blank=True)
    role_name = models.CharField(verbose_name=_("role"), max_length=255, blank=True)
    # Inventory status, never power state.
    status = models.CharField(verbose_name=_("status"), max_length=50, blank=True)
    # [{"status", "since", "change_id"}]
    statuses = models.JSONField(verbose_name=_("statuses"), default=list, blank=True)
    serial = models.CharField(verbose_name=_("serial number"), max_length=255, blank=True)
    identifiers = models.JSONField(verbose_name=_("identifiers"), default=dict, blank=True)
    created_time = models.DateTimeField(verbose_name=_("created at"), null=True, blank=True)
    deleted_time = models.DateTimeField(verbose_name=_("deleted at"), null=True, blank=True)
    deleted_by = models.CharField(verbose_name=_("deleted by"), max_length=255, blank=True)
    deleted_change_id = models.BigIntegerField(verbose_name=_("deletion change ID"), null=True, blank=True)
    first_seen = models.DateTimeField(verbose_name=_("first seen"), null=True, blank=True)
    last_seen = models.DateTimeField(verbose_name=_("last seen"), null=True, blank=True)
    last_observed = models.DateTimeField(verbose_name=_("last observed"), null=True, blank=True)

    class Meta:
        ordering = ("name", "pk")
        verbose_name = _("historical asset")
        verbose_name_plural = _("historical assets")
        constraints = [
            models.UniqueConstraint(fields=("source", "object_type", "object_id"), name="nih_asset_source_object"),
        ]
        indexes = [
            models.Index(fields=("name",), name="nih_asset_name"),
            models.Index(fields=("object_type", "object_id"), name="nih_asset_object"),
        ]

    def __str__(self):
        # NetBox's generic pages (change log, journal, bookmarks) render str() without object permissions on the
        # inventory: the name of an asset that still exists is a current detail (services/visibility.py), so
        # only a deleted asset's (historical) name is used here.
        if self.deleted_time and self.name:
            return self.name
        return f"{self.object_type} #{self.object_id}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_ip_history:historicalasset", args=[self.pk])


class HistoryRepairRun(models.Model):
    """One run of the history repair command (dry run, apply or rollback); command-only."""

    created = models.DateTimeField(verbose_name=pgettext_lazy("ip history", "created"), auto_now_add=True)
    started = models.DateTimeField(verbose_name=pgettext_lazy("ip history", "started"), null=True, blank=True)
    finished = models.DateTimeField(verbose_name=_("finished"), null=True, blank=True)
    mode = models.CharField(verbose_name=_("mode"), max_length=16, choices=RepairModeChoices)
    status = models.CharField(
        verbose_name=_("status"), max_length=20, choices=ImportStatusChoices, default=ImportStatusChoices.PENDING
    )
    manifest_sha256 = models.CharField(verbose_name=_("manifest SHA-256"), max_length=64, blank=True)
    summary = models.JSONField(verbose_name=_("summary"), default=dict, blank=True)
    rollback_of = models.ForeignKey(
        to="self", on_delete=models.SET_NULL, related_name="rollbacks", null=True, blank=True,
        verbose_name=_("rollback of"),
    )

    class Meta:
        ordering = ("-created", "-pk")
        verbose_name = _("history repair run")
        verbose_name_plural = _("history repair runs")

    def __str__(self):
        return f"{self.get_mode_display()} #{self.pk}"


class HistoryRepairChange(models.Model):
    """One proposed or applied change of a repair run, with before/after values for rollback."""

    run = models.ForeignKey(
        to=HistoryRepairRun, on_delete=models.CASCADE, related_name="changes", verbose_name=_("run")
    )
    event = models.ForeignKey(
        to=HistoricalIPEvent, on_delete=models.SET_NULL, related_name="+", null=True, blank=True,
        verbose_name=pgettext_lazy("ip history", "event"),
    )
    # Survives deletion of the event.
    event_pk = models.BigIntegerField(verbose_name=_("event ID"), null=True, blank=True)
    action = models.CharField(
        verbose_name=pgettext_lazy("ip history", "action"), max_length=16, choices=RepairActionChoices
    )
    classification = models.CharField(
        verbose_name=_("classification"), max_length=32, choices=RepairClassificationChoices
    )
    before = models.JSONField(verbose_name=pgettext_lazy("ip history", "before"), default=dict, blank=True)
    after = models.JSONField(verbose_name=pgettext_lazy("ip history", "after"), default=dict, blank=True)
    evidence = models.JSONField(verbose_name=_("evidence"), default=dict, blank=True)
    applied = models.BooleanField(verbose_name=_("applied"), default=False)
    rolled_back = models.BooleanField(verbose_name=_("rolled back"), default=False)

    class Meta:
        ordering = ("run", "pk")
        verbose_name = _("history repair change")
        verbose_name_plural = _("history repair changes")
        indexes = [
            models.Index(fields=("run", "event_pk"), name="nih_repairchange_run_event"),
        ]

    def __str__(self):
        return f"{self.run} {self.get_action_display()} {self.event_pk or ''}".strip()
