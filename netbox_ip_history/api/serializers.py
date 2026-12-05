from ipam.api.serializers import IPAddressSerializer, VRFSerializer
from netbox.api.serializers import NetBoxModelSerializer
from rest_framework import serializers
from users.api.serializers import UserSerializer

from ..models import HistoricalAsset, HistoricalIPEvent, ImportJob, ImportSource
from ..services.visibility import redact_assets, redact_events

__all__ = (
    "AssetLookupSerializer",
    "CompareRowSerializer",
    "HistoricalAssetSerializer",
    "HistoricalIPEventSerializer",
    "ImportJobSerializer",
    "ImportSourceSerializer",
    "OwnershipSerializer",
    "RecoverySerializer",
    "TimelineEntrySerializer",
)


class ImportSourceSerializer(NetBoxModelSerializer):
    class Meta:
        model = ImportSource
        fields = (
            "id", "url", "display_url", "display", "name", "slug", "source_type", "enabled", "description",
            "source_timezone", "date_order", "field_mapping", "source_priority", "tags", "custom_fields", "created",
            "last_updated",
        )
        brief_fields = ("id", "url", "display", "name", "slug", "source_type")


class ImportJobSerializer(NetBoxModelSerializer):
    source = ImportSourceSerializer(nested=True, read_only=True)
    user = UserSerializer(nested=True, read_only=True)

    class Meta:
        model = ImportJob
        fields = (
            "id", "url", "display_url", "display", "source", "status", "user", "started", "completed",
            "filename", "file_hash", "file_size", "import_mode", "total_records", "created_records",
            "duplicate_records", "error_records", "summary", "error_details", "tags", "custom_fields",
        )
        read_only_fields = tuple(f for f in fields if f not in ("tags", "custom_fields"))
        brief_fields = ("id", "url", "display", "status", "started")


class _RedactingListSerializer(serializers.ListSerializer):
    """
    Serializes a page, then hides current-inventory details in one batch (services.visibility): one
    ``restrict`` query per model for the page, never one per row.
    """

    def to_representation(self, data):
        items = list(data.all() if hasattr(data, "all") else data)
        self.child._batched = True
        try:
            representations = [self.child.to_representation(item) for item in items]
        finally:
            self.child._batched = False
        self.child.redact(items, representations)
        return representations


class _RedactingSerializerMixin:
    _batched = False

    def _user(self):
        return getattr(self.context.get("request"), "user", None)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._batched:
            self.redact([instance], [data])
        return data

    def redact(self, instances, representations) -> None:
        raise NotImplementedError


class HistoricalIPEventSerializer(_RedactingSerializerMixin, NetBoxModelSerializer):
    source = ImportSourceSerializer(nested=True, read_only=True)
    import_job = ImportJobSerializer(nested=True, read_only=True)
    related_netbox_ip = IPAddressSerializer(nested=True, read_only=True)
    vrf = VRFSerializer(nested=True, read_only=True)

    class Meta:
        model = HistoricalIPEvent
        fields = (
            "id", "url", "display_url", "display", "timestamp", "undated", "ip_address", "prefix_length", "vrf_name",
            "vrf_rd", "vrf", "source_scope_identifier", "tenant_name", "event_type", "source", "import_job",
            "source_record_id", "source_event_type", "source_username", "hostname", "dns_name", "description",
            "owner_type", "owner_name", "interface_name", "mac_address", "device_name", "virtual_machine_name",
            "status", "location", "site", "role", "raw_data", "fingerprint", "related_netbox_ip",
            # Historical identity (0015); custom_fields_snapshot is deliberately not exposed.
            "evidence", "identity_provenance", "assigned_object_type", "assigned_object_id", "owner_object_type",
            "owner_object_id", "cluster_name", "cluster_id", "owner_identifiers", "counterpart_ip_address",
            "tags", "custom_fields", "created", "last_updated",
        )
        read_only_fields = tuple(f for f in fields if f not in ("tags", "custom_fields"))
        brief_fields = ("id", "url", "display", "timestamp", "ip_address", "event_type")
        list_serializer_class = _RedactingListSerializer

    def redact(self, instances, representations) -> None:
        """Current-inventory details (provenance ``current``) the user may not view are blanked (OP-17)."""
        user = self._user()
        if user is not None:
            redact_events(instances, user, targets=representations)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "raw_data" in data:
            request = self.context.get("request")
            if not instance.can_view_raw_data(getattr(request, "user", None)):
                data["raw_data"] = None  # Withheld: requires core.view_objectchange for native events.
        return data


class TimelineEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk", help_text="Primary key of the object named by kind")
    kind = serializers.ChoiceField(
        choices=("event", "objectchange"),
        help_text="event: a HistoricalIPEvent; objectchange: a core.ObjectChange not yet recorded as an event",
    )
    url = serializers.CharField()
    timestamp = serializers.DateTimeField()
    native = serializers.BooleanField()
    source = serializers.CharField()
    event_type = serializers.CharField()
    event_type_display = serializers.CharField()
    ip_address = serializers.CharField()
    vrf = serializers.CharField()
    vrf_id = serializers.IntegerField(allow_null=True)
    vrf_ambiguous = serializers.BooleanField(
        help_text="The event names its VRF only by a name shared by several NetBox VRFs."
    )
    owner_type = serializers.CharField(allow_blank=True)
    owner_name = serializers.CharField(allow_blank=True)
    interface_name = serializers.CharField(allow_blank=True)
    hostname = serializers.CharField(allow_blank=True)
    dns_name = serializers.CharField(allow_blank=True)
    mac_address = serializers.CharField(allow_blank=True)
    status = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    username = serializers.CharField(allow_blank=True)
    undated = serializers.BooleanField(help_text="The source gave no change time")
    evidence = serializers.CharField(allow_blank=True, help_text="change, observed or imported")
    provenance = serializers.CharField(allow_blank=True, help_text="Where the owner and interface names came from")
    owner_object_type = serializers.CharField(allow_blank=True)
    owner_object_id = serializers.IntegerField(allow_null=True)
    cluster = serializers.CharField(allow_blank=True)
    counterpart_ip = serializers.CharField(allow_blank=True, help_text="The other address of an address change")


class CompareRowSerializer(serializers.Serializer):
    source = serializers.CharField()
    native = serializers.BooleanField()
    hostname = serializers.CharField(allow_blank=True)
    owner = serializers.CharField(allow_blank=True)
    dns_name = serializers.CharField(allow_blank=True)
    mac_address = serializers.CharField(allow_blank=True)
    vrf = serializers.CharField()
    status = serializers.CharField(allow_blank=True)
    event_type = serializers.CharField()
    last_seen = serializers.DateTimeField()


class HistoricalAssetSerializer(_RedactingSerializerMixin, NetBoxModelSerializer):
    source = ImportSourceSerializer(nested=True, read_only=True)

    class Meta:
        model = HistoricalAsset
        fields = (
            "id", "url", "display_url", "display", "source", "object_type", "object_id", "name", "names",
            "cluster_name", "cluster_id", "site_name", "location_name", "tenant_name", "role_name", "status",
            "statuses", "serial", "identifiers", "created_time", "deleted_time", "deleted_by", "deleted_change_id",
            "first_seen", "last_seen", "last_observed", "tags", "custom_fields", "created", "last_updated",
        )
        read_only_fields = fields
        brief_fields = ("id", "url", "display", "object_type", "object_id", "name")
        list_serializer_class = _RedactingListSerializer

    def redact(self, instances, representations) -> None:
        """
        M1: present devices / VMs the user may not view show no current-detail columns (key, type, deletion
        and names recorded from the changelog stay); ``deleted_by`` needs ``core.view_objectchange``.
        """
        user = self._user()
        if user is None:
            return
        hidden = redact_assets(instances, user, targets=representations)
        for instance, data in zip(instances, representations, strict=True):
            if instance.pk in hidden and "display" in data:
                data["display"] = f"{instance.object_type} #{instance.object_id}"


# Ownership (read-only, derived on demand) --------------------------------------------------------------------


class EventRefSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Primary key of the object named by kind")
    kind = serializers.CharField(help_text="event or objectchange")
    event_type = serializers.CharField()
    timestamp = serializers.DateTimeField()
    evidence = serializers.CharField(allow_blank=True)
    provenance = serializers.CharField(allow_blank=True)


class OwnershipPeriodSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Index of the period in this response")
    source = serializers.CharField()
    vrf = serializers.CharField()
    vrf_id = serializers.IntegerField(allow_null=True)
    owner_key = serializers.CharField(allow_blank=True)
    owner_known = serializers.BooleanField(help_text="False when an event shows an assignment to an unnamed owner")
    owner_name = serializers.CharField(allow_blank=True)
    names = serializers.ListField(child=serializers.CharField())
    owner_type = serializers.CharField(allow_blank=True)
    owner_object_type = serializers.CharField(allow_blank=True)
    owner_object_id = serializers.IntegerField(allow_null=True)
    cluster = serializers.CharField(allow_blank=True)
    interface = serializers.CharField(allow_blank=True)
    interfaces = serializers.ListField(child=serializers.CharField())
    start = serializers.DateTimeField()
    start_exact = serializers.BooleanField(help_text="False: the owner held the address at or before start")
    start_event = EventRefSerializer()
    start_counterpart_ip = serializers.CharField(allow_blank=True)
    end = serializers.DateTimeField(allow_null=True, help_text="Null while the period is open")
    end_exact = serializers.BooleanField()
    end_event = EventRefSerializer(allow_null=True)
    end_reason = serializers.CharField(
        allow_blank=True, help_text="unassigned, deleted, moved_away, reassigned or owner_changed"
    )
    end_counterpart_ip = serializers.CharField(allow_blank=True)
    last_seen = serializers.DateTimeField(allow_null=True)
    last_confirmed = serializers.DateTimeField(allow_null=True, help_text="Latest observation of this owner")
    evidence = serializers.ListField(child=serializers.CharField())
    confidence = serializers.CharField(help_text="strong (object id), weak (name only) or low")


class OwnerSerializer(serializers.Serializer):
    key = serializers.CharField()
    source = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    type = serializers.CharField(allow_blank=True)
    object_type = serializers.CharField(allow_blank=True)
    object_id = serializers.IntegerField(allow_null=True)
    strong = serializers.BooleanField()
    names = serializers.ListField(child=serializers.CharField())
    aliases = serializers.ListField(child=serializers.CharField())
    periods = serializers.ListField(child=serializers.IntegerField())
    open = serializers.BooleanField()
    first_start = serializers.DateTimeField()
    last_end = serializers.DateTimeField(allow_null=True)
    present = serializers.BooleanField(allow_null=True, help_text="Still in NetBox and viewable; null if not checked")
    current_name = serializers.CharField(allow_blank=True)
    asset_id = serializers.IntegerField(allow_null=True)
    deleted = serializers.JSONField(allow_null=True)


class CurrentAssignmentSerializer(serializers.Serializer):
    ip_id = serializers.IntegerField()
    address = serializers.CharField()
    vrf_id = serializers.IntegerField(allow_null=True)
    vrf = serializers.CharField()
    status = serializers.CharField()
    assigned = serializers.BooleanField()
    owner_type = serializers.CharField(allow_blank=True)
    owner_object_type = serializers.CharField(allow_blank=True)
    owner_object_id = serializers.IntegerField(allow_null=True)
    owner_name = serializers.CharField(allow_blank=True, help_text="Empty when the device or VM is not viewable")
    interface = serializers.CharField(allow_blank=True)


class ConflictSerializer(serializers.Serializer):
    code = serializers.CharField(
        help_text="current_assignment, historical_overlap, previous_owner_present, unknown_state, stale_assignment"
    )
    kind = serializers.CharField(help_text="conflict or hint")
    detail = serializers.CharField()
    periods = serializers.ListField(child=serializers.IntegerField(), required=False)
    owner = serializers.CharField(required=False)
    vrf_id = serializers.IntegerField(allow_null=True, required=False)
    count = serializers.IntegerField(required=False)


class UndatedSerializer(serializers.Serializer):
    source = serializers.CharField()
    owner_name = serializers.CharField(allow_blank=True)
    owner_key = serializers.CharField(allow_blank=True)
    event = EventRefSerializer()


class OwnerSummarySerializer(serializers.Serializer):
    key = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    type = serializers.CharField(allow_blank=True)
    object_type = serializers.CharField(allow_blank=True)
    object_id = serializers.IntegerField(allow_null=True)
    source = serializers.CharField()
    period = serializers.IntegerField()
    confidence = serializers.CharField()


class OwnerAtSerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    status = serializers.CharField(help_text="owner, candidates, unassigned or unknown")
    owner = OwnerSummarySerializer(allow_null=True)
    candidates = OwnerSummarySerializer(many=True)
    periods = serializers.ListField(child=serializers.IntegerField())
    evidence = EventRefSerializer(many=True)


class OwnershipSerializer(serializers.Serializer):
    ip_address = serializers.CharField()
    periods = OwnershipPeriodSerializer(many=True)
    owners = OwnerSerializer(many=True)
    current = CurrentAssignmentSerializer(many=True)
    current_owner = CurrentAssignmentSerializer(allow_null=True)
    previous_owners = OwnerSerializer(many=True)
    aliases = serializers.DictField(child=serializers.ListField(child=serializers.CharField()))
    reuse_count = serializers.IntegerField(help_text="Number of distinct owners recorded for the address.")
    conflicts = ConflictSerializer(many=True)
    undated = UndatedSerializer(many=True)
    owner_at = OwnerAtSerializer(required=False)


class LookupAddressSerializer(serializers.Serializer):
    ip_address = serializers.CharField()
    periods = OwnershipPeriodSerializer(many=True)


class LookupHeldSerializer(serializers.Serializer):
    ip_address = serializers.CharField()
    status = serializers.CharField()
    periods = serializers.ListField(child=serializers.IntegerField())


class LookupAssetSerializer(serializers.Serializer):
    key = serializers.CharField()
    source = serializers.CharField()
    object_type = serializers.CharField(allow_blank=True)
    object_id = serializers.IntegerField(allow_null=True)
    strong = serializers.BooleanField()
    owner_type = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    names = serializers.JSONField()
    identifiers = serializers.JSONField()
    deleted = serializers.JSONField(allow_null=True)
    asset_id = serializers.IntegerField(allow_null=True)
    addresses = LookupAddressSerializer(many=True)
    at = LookupHeldSerializer(many=True)


class AssetLookupSerializer(serializers.Serializer):
    query = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField(allow_null=True)
    truncated = serializers.BooleanField()
    assets = LookupAssetSerializer(many=True)


class RecoveryVRFSerializer(serializers.Serializer):
    vrf_id = serializers.IntegerField(allow_null=True)
    vrf = serializers.CharField()
    rd = serializers.CharField(allow_blank=True, help_text="Only for VRFs the user may view")
    candidates = serializers.IntegerField(help_text="Owners with visible history for the address in this VRF")


class RecoveryRowSerializer(serializers.Serializer):
    """One owner x address x VRF context; every value is restricted and redacted for the requesting user."""

    ip_address = serializers.CharField()
    vrf_id = serializers.IntegerField(allow_null=True)
    vrf = serializers.CharField()
    rd = serializers.CharField(allow_blank=True)
    source = serializers.CharField()
    owner_key = serializers.CharField(allow_blank=True)
    name = serializers.CharField(
        allow_blank=True, help_text="Name recorded for this period (at `at` when given); never a later name"
    )
    names = serializers.JSONField(help_text="Names with first_seen, last_seen and evidence")
    asset_type = serializers.CharField(allow_blank=True, help_text="device, virtual_machine or empty")
    object_type = serializers.CharField(allow_blank=True)
    object_id = serializers.IntegerField(allow_null=True, help_text="Original NetBox object (may no longer exist)")
    asset_pk = serializers.IntegerField(allow_null=True, help_text="Historical asset the user may view")
    cluster = serializers.CharField(allow_blank=True)
    site = serializers.CharField(allow_blank=True)
    tenant = serializers.CharField(allow_blank=True)
    interfaces = serializers.ListField(child=serializers.CharField())
    mac_addresses = serializers.ListField(child=serializers.CharField())
    identifiers = serializers.JSONField(help_text="[{key, value, provider}]")
    periods = OwnershipPeriodSerializer(many=True)
    first_seen = serializers.DateTimeField()
    last_seen = serializers.DateTimeField()
    last_confirmed = serializers.DateTimeField(allow_null=True)
    assigned_at = serializers.DateTimeField(allow_null=True, help_text="Evidenced assignment time, else null")
    released_at = serializers.DateTimeField(allow_null=True, help_text="Evidenced release time, else null")
    present = serializers.BooleanField(allow_null=True, help_text="Exists and viewable; null when not known")
    deleted = serializers.JSONField(allow_null=True, help_text="{time, by, change_id} or null")
    ownership = serializers.CharField(help_text="confirmed, observed, inferred, ambiguous or unknown")
    confidence = serializers.CharField(help_text="strong, weak or low")
    held_at = serializers.BooleanField(allow_null=True, help_text="Held the address at `at`; null if unknown")


class RecoverySerializer(serializers.Serializer):
    query = serializers.CharField(allow_blank=True)
    kind = serializers.CharField(help_text="ip or asset")
    error = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField(allow_null=True)
    truncated = serializers.BooleanField()
    ip_address = serializers.CharField(allow_blank=True)
    vrfs = RecoveryVRFSerializer(many=True)
    scope_vrf_id = serializers.IntegerField(allow_null=True)
    rows = RecoveryRowSerializer(many=True)
    assets = LookupAssetSerializer(many=True, help_text="Asset mode: the matched assets (as asset-lookup/)")
