from datetime import date, datetime, time

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.translation import gettext as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from netbox.api.authentication import IsAuthenticatedOrLoginNotRequired
from netbox.api.viewsets import NetBoxModelViewSet, NetBoxReadOnlyModelViewSet
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import filtersets
from ..forms import resolve_vrf_id
from ..models import HistoricalAsset, HistoricalIPEvent, ImportJob, ImportSource
from ..services.normalize import RecordError, normalize_ip
from ..services.ownership import empty_ownership, find_by_asset, ownership
from ..services.recovery import classify_recovery_query, recovery_lookup
from ..services.timeline import compare_sources, get_timeline
from ..services.visibility import asset_ordering_guards, event_ordering_guards, guard_ordering
from .serializers import (
    AssetLookupSerializer,
    CompareRowSerializer,
    HistoricalAssetSerializer,
    HistoricalIPEventSerializer,
    ImportJobSerializer,
    ImportSourceSerializer,
    OwnershipSerializer,
    RecoverySerializer,
    TimelineEntrySerializer,
)

VIEW_PERMISSION = "netbox_ip_history.view_historicalipevent"
ASSET_VIEW_PERMISSION = "netbox_ip_history.view_historicalasset"
_READ_ONLY_METHODS = ["get", "head", "options"]
#: Longest accepted asset lookup text (asset names are at most 255 characters).
MAX_LOOKUP_TEXT = 255
_IP_PARAMETER = OpenApiParameter("ip", OpenApiTypes.STR, required=True, description="IPv4 or IPv6 address")


class ImportSourceViewSet(NetBoxModelViewSet):
    queryset = ImportSource.objects.all()
    serializer_class = ImportSourceSerializer
    filterset_class = filtersets.ImportSourceFilterSet


class ImportJobViewSet(NetBoxModelViewSet):
    """Jobs are created by imports; the API can read, tag and delete them."""

    queryset = ImportJob.objects.select_related("source", "user").prefetch_related("tags")
    serializer_class = ImportJobSerializer
    filterset_class = filtersets.ImportJobFilterSet
    http_method_names = ["get", "patch", "delete", "head", "options"]


class HistoricalIPEventViewSet(NetBoxModelViewSet):
    """Events are immutable facts; the API can read, tag and delete them."""

    queryset = HistoricalIPEvent.objects.select_related(
        "source", "import_job", "related_netbox_ip"
    ).prefetch_related("tags")
    serializer_class = HistoricalIPEventSerializer
    filterset_class = filtersets.HistoricalIPEventFilterSet
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def filter_queryset(self, queryset):
        # ?ordering= on a hidden column orders by the value the user sees (security review R2-L1).
        return guard_ordering(super().filter_queryset(queryset), event_ordering_guards(self.request.user))


class HistoricalAssetViewSet(NetBoxReadOnlyModelViewSet):
    """Asset lifecycle records are history: the API can only read them (restricted per object)."""

    queryset = HistoricalAsset.objects.select_related("source").prefetch_related("tags")
    serializer_class = HistoricalAssetSerializer
    filterset_class = filtersets.HistoricalAssetFilterSet
    http_method_names = _READ_ONLY_METHODS

    def filter_queryset(self, queryset):
        return guard_ordering(super().filter_queryset(queryset), asset_ordering_guards(self.request.user))


class _IPQueryView(APIView):
    permission_classes = [IsAuthenticatedOrLoginNotRequired]
    http_method_names = _READ_ONLY_METHODS

    def get_ip(self, request) -> str:
        if not request.user.has_perm(VIEW_PERMISSION):
            raise PermissionDenied()
        try:
            return normalize_ip(request.query_params.get("ip", ""))[0]
        except RecordError as exc:
            raise ValidationError({"ip": _("A valid IPv4 or IPv6 address is required.")}) from exc


def _scope_vrf(request):
    """(vrf, empty): the VRF named by ``vrf_id``; ``empty`` when it is malformed, unknown or hidden."""
    vrf, requested = resolve_vrf_id(request.user, request.query_params.get("vrf_id"))
    return vrf, requested and vrf is None


_VRF_ID_PARAMETER = OpenApiParameter(
    "vrf_id", OpenApiTypes.INT, description="NetBox VRF id; scopes by VRF identity (overrides vrf)"
)


def _date_param(params, name):
    value = params.get(name, "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError({name: _("Use the YYYY-MM-DD date format.")}) from exc


class TimelineView(_IPQueryView):
    """Merged native and imported history for one IP address, newest first."""

    @extend_schema(
        parameters=[
            _IP_PARAMETER,
            _VRF_ID_PARAMETER,
            OpenApiParameter("vrf", OpenApiTypes.STR, description="VRF name/RD, or 'Global'"),
            OpenApiParameter("source", OpenApiTypes.STR),
            OpenApiParameter("event_type", OpenApiTypes.STR),
            OpenApiParameter("date_from", OpenApiTypes.DATE, description="Events on or after this date (YYYY-MM-DD)"),
            OpenApiParameter("date_to", OpenApiTypes.DATE, description="Events on or before this date (YYYY-MM-DD)"),
            OpenApiParameter("owner", OpenApiTypes.STR, description="Owner, hostname, device or VM name contains"),
            OpenApiParameter("username", OpenApiTypes.STR, description="Acting/source user name contains"),
            OpenApiParameter("oldest_first", OpenApiTypes.BOOL),
        ],
        responses={200: TimelineEntrySerializer(many=True)},
    )
    def get(self, request):
        ip = self.get_ip(request)
        params = request.query_params
        scope_vrf, empty = _scope_vrf(request)
        if empty:
            return Response([])
        entries = get_timeline(
            ip,
            vrf=params.get("vrf", ""),
            source=params.get("source", ""),
            event_type=params.get("event_type", ""),
            date_from=_date_param(params, "date_from"),
            date_to=_date_param(params, "date_to"),
            owner=params.get("owner", ""),
            username=params.get("username", ""),
            oldest_first=params.get("oldest_first", "").lower() in ("1", "true", "yes"),
            user=request.user,
            scope_vrf=scope_vrf,
        )
        return Response(TimelineEntrySerializer(entries, many=True).data)


class CompareView(_IPQueryView):
    """Latest state of one IP address according to each source."""

    @extend_schema(parameters=[_IP_PARAMETER, _VRF_ID_PARAMETER], responses={200: CompareRowSerializer(many=True)})
    def get(self, request):
        ip = self.get_ip(request)
        scope_vrf, empty = _scope_vrf(request)
        if empty:
            return Response([])
        rows = compare_sources(ip, user=request.user, scope_vrf=scope_vrf)
        return Response(CompareRowSerializer(rows, many=True).data)


def _datetime_param(params, name):
    """An ISO 8601 date-time (or date = start of that day) in the current time zone; 400 when invalid."""
    value = params.get(name, "").strip()
    if not value:
        return None
    error = ValidationError({name: _("Use an ISO 8601 date-time (YYYY-MM-DDTHH:MM[:SS][+HH:MM]) or date.")})
    try:
        parsed = parse_datetime(value)
        if parsed is None and (day := parse_date(value)) is not None:
            parsed = datetime.combine(day, time.min)
        if parsed is None:
            raise error
        return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
    except (ValueError, OverflowError) as exc:
        raise error from exc


_AT_PARAMETER = OpenApiParameter(
    "at", OpenApiTypes.DATETIME, description="Point in time (ISO 8601; a date means the start of that day)"
)


class OwnershipView(_IPQueryView):
    """Ownership periods, current and previous owners, reuse and conflicts of one IP; owner at ``at``."""

    @extend_schema(parameters=[_IP_PARAMETER, _VRF_ID_PARAMETER, _AT_PARAMETER], responses={200: OwnershipSerializer})
    def get(self, request):
        ip = self.get_ip(request)
        at = _datetime_param(request.query_params, "at")
        scope_vrf, empty = _scope_vrf(request)
        if empty:
            return Response(OwnershipSerializer(empty_ownership(ip, at)).data)
        result = ownership(ip, request.user, scope_vrf=scope_vrf, at=at)
        return Response(OwnershipSerializer(result).data)


class AssetLookupView(APIView):
    """Recovery lookup: addresses held by an asset found by current or former name, or identifier."""

    permission_classes = [IsAuthenticatedOrLoginNotRequired]
    http_method_names = _READ_ONLY_METHODS

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "q", OpenApiTypes.STR, required=True,
                description="Asset name or former name (case-insensitive, exact or prefix), or identifier (exact)",
            ),
            _AT_PARAMETER,
        ],
        responses={200: AssetLookupSerializer},
    )
    def get(self, request):
        if not (request.user.has_perm(VIEW_PERMISSION) or request.user.has_perm(ASSET_VIEW_PERMISSION)):
            raise PermissionDenied()
        text = request.query_params.get("q", "").strip()
        if not text or len(text) > MAX_LOOKUP_TEXT:
            raise ValidationError({"q": _("An asset name or identifier of at most 255 characters is required.")})
        at = _datetime_param(request.query_params, "at")
        return Response(AssetLookupSerializer(find_by_asset(text, request.user, at=at)).data)


class RecoveryView(APIView):
    """Recovery lookup in both directions: an IP address -> its owners, an asset -> its addresses (one row shape)."""

    permission_classes = [IsAuthenticatedOrLoginNotRequired]
    http_method_names = _READ_ONLY_METHODS

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "q", OpenApiTypes.STR, required=True,
                description="One IP address (a /prefix is ignored), or one asset name, former name, MAC address, "
                            "host name / FQDN, UUID, serial or identifier. Timeline search syntax is rejected.",
            ),
            _AT_PARAMETER,
            OpenApiParameter("vrf_id", OpenApiTypes.INT, description="NetBox VRF id; narrows rows to that VRF"),
        ],
        responses={200: RecoverySerializer},
    )
    def get(self, request):
        if not (request.user.has_perm(VIEW_PERMISSION) or request.user.has_perm(ASSET_VIEW_PERMISSION)):
            raise PermissionDenied()
        text = request.query_params.get("q", "")
        kind, message = classify_recovery_query(text)
        if kind == "empty":
            raise ValidationError({"q": _("An IP address, asset name or identifier is required.")})
        if kind == "invalid":
            raise ValidationError({"q": message})
        at = _datetime_param(request.query_params, "at")
        result = recovery_lookup(text, request.user, at=at, vrf_id=request.query_params.get("vrf_id"))
        return Response(RecoverySerializer(result).data)
