import hashlib
import io
from dataclasses import dataclass, field
from typing import Any

from django.db import connections, router, transaction
from django.utils import timezone

from ..choices import EvidenceChoices, ImportStatusChoices, ProvenanceChoices
from ..importers import importer_for
from ..models import HistoricalIPEvent, ImportJob, ImportSource
from .normalize import (
    FINGERPRINT_FIELDS,
    RecordError,
    fingerprint,
    normalize_event_type,
    normalize_ip,
    normalize_owner_type,
    normalize_prefix_length,
    normalize_timestamp,
    normalize_vrf,
)

__all__ = (
    "BATCH_SIZE",
    "IMPORT_LOCK_NAMESPACE",
    "ImportPermissionError",
    "ImportResult",
    "build_importer",
    "denied_event_deletes",
    "normalize_record",
    "rollback_job",
    "run_import",
    "source_lock_key",
)

BATCH_SIZE = 1000
PREVIEW_ROWS = 25
#: First key of the two-key PostgreSQL advisory lock serializing live imports per source
#: (a fixed constant, never derived from hash(), so every process agrees on it).
IMPORT_LOCK_NAMESPACE = 0x4E424948  # "NBIH"
MAX_REPORTED_ERRORS = 500

#: Columns no importer record may set directly. Object ids belong to this NetBox (a remote id is
#: stored in owner_identifiers["source_object_id"] instead); evidence and provenance are decided here.
_RESERVED_FIELDS = frozenset({
    "evidence",
    "identity_provenance",
    "owner_object_type",
    "owner_object_id",
    "assigned_object_type",
    "assigned_object_id",
    "cluster_id",
    "owner_identifiers",
    "counterpart_ip_address",
})
_EVENT_FIELDS = (
    frozenset(f.name for f in HistoricalIPEvent._meta.concrete_fields)
    - {"id", "source", "import_job", "related_netbox_ip", "vrf", "created", "last_updated", "custom_field_data"}
    - _RESERVED_FIELDS
)
#: Asset names an importer resolved itself (``record["identity"]``, e.g. from other rows of the same
#: file). They fill blank columns after fingerprinting, so they never change a record's identity.
_IDENTITY_FIELDS = ("owner_name", "owner_type", "device_name", "virtual_machine_name", "interface_name", "cluster_name")
_OWNER_NAME_FIELDS = ("owner_name", "device_name", "virtual_machine_name")
_MAX_LENGTHS = {
    f.name: f.max_length for f in HistoricalIPEvent._meta.concrete_fields if getattr(f, "max_length", None)
}


class ImportPermissionError(PermissionError):
    """The acting user's object permissions don't cover every event the operation touches."""


@dataclass
class ImportResult:
    """Outcome of an import; persisted onto an ImportJob for live runs, in-memory only for dry runs."""

    dry_run: bool
    total: int = 0
    created: int = 0
    duplicates: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    preview: list[dict[str, Any]] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return len(self.errors)

    def as_summary(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "created": self.created,
            "duplicates": self.duplicates,
            "errors": self.error_count,
            "warnings": self.warnings,
            "dry_run": self.dry_run,
        }


def normalize_record(source: ImportSource, record: dict[str, Any], default_timestamp=None) -> dict[str, Any]:
    ip, prefix = normalize_ip(record.get("ip_address", record.get("ip")))
    prefix_length = normalize_prefix_length(record.get("prefix_length"), ip)
    normalized = {k: v for k, v in record.items() if k in _EVENT_FIELDS}
    for key, value in normalized.items():
        if isinstance(value, str):
            normalized[key] = value.strip()[: _MAX_LENGTHS.get(key)]
    normalized.update(
        ip_address=ip,
        prefix_length=prefix if prefix_length is None else prefix_length,
        timestamp=normalize_timestamp(
            record.get("timestamp"), source.source_timezone, default_timestamp, getattr(source, "date_order", "dmy")
        ),
        undated=not str(record.get("timestamp") or "").strip(),
        event_type=normalize_event_type(record.get("event_type") or record.get("source_event_type")),
        vrf_name=normalize_vrf(record.get("vrf_name")),
        raw_data=record.get("raw_data") or {k: v for k, v in record.items() if k != "raw_data"},
    )
    if normalized.get("owner_type"):
        normalized["owner_type"] = normalize_owner_type(normalized["owner_type"])[: _MAX_LENGTHS["owner_type"]]
    source_named_owner = any(normalized.get(f) for f in _OWNER_NAME_FIELDS)
    # Identity-only values are added after this point: fingerprint v4 sees exactly what it saw before
    # OP-14, so re-importing an older file still matches the events it created.
    normalized["fingerprint"] = fingerprint(source.pk, normalized)
    _apply_identity(source, record, normalized, source_named_owner)
    return normalized


def _identifier_value(value: Any):
    text = str(value).strip()
    return int(text) if text.isascii() and text.isdigit() else text[:255]


def _owner_identifiers(source: ImportSource, record: dict[str, Any]) -> dict[str, Any]:
    """Identifiers supplied by the row: an external id (keyed by its kind) and the source's own object id."""
    provider = str(getattr(source, "name", "") or "")
    identifiers: dict[str, Any] = {}
    external = str(record.get("owner_external_id") or "").strip()
    if external:
        kind = str(record.get("owner_external_id_kind") or "").strip()[:64] or "external"
        identifiers[kind] = {"value": external[:255], "provider": provider or kind}
    remote_id = str(record.get("owner_id") or "").strip()
    if remote_id:
        identifiers["source_object_id"] = {"value": _identifier_value(remote_id), "provider": provider}
    return identifiers


def _apply_identity(source: ImportSource, record: dict[str, Any], normalized: dict[str, Any], named: bool) -> None:
    """Fill identity columns that are not part of the fingerprint; values from the row itself always win."""
    identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
    provenance = ProvenanceChoices.SOURCE if named else ""
    resolved = False
    # Never write a fingerprinted column here (owner_name, interface_name, ...): the stored row must
    # recompute to the fingerprint it was deduplicated with (any later recompute or v5 migration).
    # Display falls back to device_name / virtual_machine_name when owner_name is blank.
    for name in _IDENTITY_FIELDS:
        value = identity.get(name)
        if name in FINGERPRINT_FIELDS or not (isinstance(value, str) and value.strip()) or normalized.get(name):
            continue
        normalized[name] = value.strip()[: _MAX_LENGTHS.get(name)]
        resolved = resolved or name in _OWNER_NAME_FIELDS
    identifiers = _owner_identifiers(source, record)
    interface = identity.get("interface_name")
    if isinstance(interface, str) and interface.strip() and not normalized.get("interface_name"):
        identifiers["source_interface"] = {"value": interface.strip()[:255], "provider": str(source.name or "")}
        resolved = True
    for key, value in (identity.get("owner_identifiers") or {}).items():
        identifiers.setdefault(key, value)
    if identifiers:
        normalized["owner_identifiers"] = identifiers
    if not provenance and resolved:
        provenance = identity.get("identity_provenance") or ProvenanceChoices.SOURCE
    normalized["evidence"] = EvidenceChoices.IMPORTED
    normalized["identity_provenance"] = provenance


def source_lock_key(source: ImportSource) -> tuple[int, int]:
    """Stable advisory lock key for live imports into ``source``."""
    return IMPORT_LOCK_NAMESPACE, source.pk


def _lock_source(source: ImportSource) -> None:
    """
    Serialize live imports into one source until the current transaction ends.

    The duplicate check and insert of an import run in one transaction; without this lock, two
    overlapping imports both miss each other's uncommitted rows, and the second fails on the
    unique fingerprint once the first commits. With it, the second waits, then sees the first's
    committed events and counts them as duplicates. Released automatically on commit or rollback.
    """
    using = router.db_for_write(HistoricalIPEvent)
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", source_lock_key(source))


def _previous_import_warning(source: ImportSource, file_hash: str, exclude_pk=None) -> str | None:
    """Warn when this exact file (by SHA-256) was already imported into the same source."""
    if not file_hash:
        return None
    previous = (
        ImportJob.objects.filter(source=source, file_hash=file_hash, status=ImportStatusChoices.COMPLETED)
        .exclude(pk=exclude_pk)
        .order_by("-started")
        .first()
    )
    if previous is None:
        return None
    return (
        f"This file was already imported into {source} as import job #{previous.pk} "
        f"on {previous.started:%Y-%m-%d %H:%M}; matching records are counted as duplicates."
    )


def build_importer(source: ImportSource, data: bytes, format: str = "csv", delimiter: str = ","):
    importer_class = importer_for(source.source_type)
    return importer_class(source, io.BytesIO(data), format=format, delimiter=delimiter or ",")


def _index_for_search(instances: list[HistoricalIPEvent]) -> None:
    """bulk_create() emits no post_save, so feed NetBox's search cache once the import commits."""
    from ..signals import index_for_search

    index_for_search(instances, remove_existing=False)


def _process(source: ImportSource, importer, job: ImportJob | None, result: ImportResult) -> None:
    snapshot_time = timezone.now()
    seen: set[str] = set()
    batch: list[dict[str, Any]] = []

    def flush():
        existing = set(
            HistoricalIPEvent.objects.filter(fingerprint__in=[r["fingerprint"] for r in batch]).values_list(
                "fingerprint", flat=True
            )
        )
        new = [r for r in batch if r["fingerprint"] not in existing]
        result.duplicates += len(batch) - len(new)
        result.created += len(new)
        if job is not None and new:
            events = HistoricalIPEvent.objects.bulk_create(
                [HistoricalIPEvent(source=source, import_job=job, **record) for record in new],
                batch_size=BATCH_SIZE,
            )
            _index_for_search(events)
        batch.clear()

    for row_number, raw in enumerate(importer.iter_records(), start=1):
        result.total = row_number
        try:
            record = normalize_record(source, raw, default_timestamp=snapshot_time)
        except (RecordError, ValueError, TypeError) as exc:
            if len(result.errors) < MAX_REPORTED_ERRORS:
                result.errors.append({"row": row_number, "error": str(exc)})
            continue
        if record["fingerprint"] in seen:
            result.duplicates += 1
            continue
        seen.add(record["fingerprint"])
        if len(result.preview) < PREVIEW_ROWS:
            result.preview.append(record)
        batch.append(record)
        if len(batch) >= BATCH_SIZE:
            flush()
    if batch:
        flush()


def run_import(
    source: ImportSource,
    importer,
    *,
    dry_run: bool = False,
    job: ImportJob | None = None,
    user=None,
    filename: str = "",
    data: bytes = b"",
) -> tuple[ImportResult, ImportJob | None]:
    """
    Import every record ``importer`` yields for ``source``.

    Dry runs only read the database (for duplicate detection) and return an in-memory
    result; nothing is persisted. Live runs create (or complete the given pending) ImportJob
    and insert events in batches inside a single transaction, so a failure leaves no
    partial import behind.
    """
    result = ImportResult(dry_run=dry_run)
    file_hash = (job.file_hash if job is not None else "") or (hashlib.sha256(data).hexdigest() if data else "")
    if warning := _previous_import_warning(source, file_hash, exclude_pk=job.pk if job is not None else None):
        result.warnings.append(warning)
    if dry_run:
        _process(source, importer, None, result)
        return result, None

    if job is None:
        job = ImportJob(
            source=source,
            user=user,
            filename=filename[:255],
            file_hash=file_hash,
            file_size=len(data) if data else None,
        )
    try:
        with transaction.atomic():
            _lock_source(source)
            job.status = ImportStatusChoices.RUNNING
            job.save()
            _process(source, importer, job, result)
            _check_add_constraints(job, user)
            job.status = ImportStatusChoices.COMPLETED
            _finalize(job, result)
    except Exception as exc:
        job.status = ImportStatusChoices.FAILED
        result.errors.append({"row": None, "error": str(exc)})
        _finalize(job, result)
        raise
    return result, job


def _check_add_constraints(job: ImportJob, user) -> None:
    """
    Enforce object-level "add" constraints on bulk-created events: every event of the job
    must be visible through the user's add permissions, or the whole import is rolled back.
    """
    if user is None:
        return
    created = HistoricalIPEvent.objects.filter(import_job=job)
    permitted = HistoricalIPEvent.objects.restrict(user, "add").filter(import_job=job)
    denied = created.count() - permitted.count()
    if denied:
        raise ImportPermissionError(
            f"{denied} record(s) are not permitted by your object permissions; nothing was imported."
        )


def _finalize(job: ImportJob, result: ImportResult) -> None:
    job.completed = timezone.now()
    job.total_records = job.processed_records = result.total
    job.created_records = result.created
    job.duplicate_records = result.duplicates
    job.error_records = result.error_count
    job.error_details = result.errors
    job.summary = result.as_summary()
    if job.pk is None or not ImportJob.objects.filter(pk=job.pk).exists():
        job.pk = None
    job.save()


def denied_event_deletes(job: ImportJob, user) -> int:
    """Number of ``job``'s events that ``user``'s object-level "delete" permissions don't cover."""
    events = HistoricalIPEvent.objects.filter(import_job=job)
    return events.count() - HistoricalIPEvent.objects.restrict(user, "delete").filter(import_job=job).count()


@transaction.atomic
def rollback_job(job: ImportJob, user=None) -> int:
    """
    Delete every event created by ``job`` and mark it rolled back.

    With ``user``, the rollback is all-or-nothing under the user's object-level "delete"
    constraints: if any event of the job falls outside them, nothing is deleted.
    """
    events = HistoricalIPEvent.objects.filter(import_job=job)
    if user is not None and (denied := denied_event_deletes(job, user)):
        raise ImportPermissionError(
            f"Deleting {denied} event(s) of this import is not permitted by your object permissions; "
            "nothing was rolled back."
        )
    deleted, _ = events.delete()
    job.status = ImportStatusChoices.ROLLED_BACK
    job.summary = {**(job.summary or {}), "rolled_back_events": deleted}
    job.save()
    return deleted
