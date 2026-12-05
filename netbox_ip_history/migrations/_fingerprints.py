"""
Frozen fingerprint algorithms used by data migrations, and the memory-bounded driver that applies them.

The live algorithm is services.normalize.fingerprint(). Every time it changes, its new
version is copied here verbatim and a migration recomputes imported events with it, so
re-importing a file after an upgrade still matches the events it created before. Never edit
an existing ``fingerprint_v*`` function in this module: migrations that already ran depend on it.

``recompute()`` and ``iter_batches()`` are drivers, not algorithms. They may change (for example
to bound memory), but only if they leave every database in exactly the state the previous driver
left it in; tests/test_migrations.py compares them with a frozen copy of the 1.1.1 driver.
"""

import hashlib
from datetime import UTC, datetime

from django.db import DEFAULT_DB_ALIAS, connections, transaction

NATIVE_PREFIX = "netbox-oc-"

# Event fields read by fingerprint_v2 and fingerprint_v3 (v3 also reads "undated").
ALGORITHM_FIELDS = (
    "source_record_id", "ip_address", "timestamp", "event_type", "hostname", "dns_name", "owner_name",
    "interface_name", "mac_address", "vrf_name", "vrf_rd", "status", "description",
)

# Event fields read by fingerprint_v4 (plus "undated").
V4_FIELDS = ALGORITHM_FIELDS + ("prefix_length", "source_scope_identifier", "tenant_name", "site")

# Columns ignored when deciding whether two events with the same new fingerprint are exact
# duplicates (duplicates="exact"): identity and bookkeeping only. Every other stored column,
# raw_data and custom_field_data included, must be equal. import_job is compared separately.
EXACT_IGNORED_COLUMNS = ("id", "created", "last_updated", "fingerprint", "import_job_id")

# Prefix of the input hashed into a disambiguated fingerprint (see recompute(duplicates="exact")).
DISAMBIGUATION_PREFIX = "dup"

# Session-local scratch table: one (event id, new fingerprint) row per recomputed event.
# Schema-qualified so DROP/UPDATE can never resolve to a permanent table of the same name via search_path.
_SCRATCH = "pg_temp.nih_fingerprint_recompute"


def _value(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def fingerprint_v2(source_slug, event):
    fields = (
        "source_record_id", "ip_address", "timestamp", "event_type", "hostname", "dns_name", "owner_name",
        "interface_name", "mac_address", "vrf_name", "vrf_rd", "status", "description",
    )
    values = ("v2", source_slug, *(_value(getattr(event, f)) for f in fields))
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()


def iter_batches(queryset, batch_size):
    """
    Yield ``queryset`` as lists of at most ``batch_size`` instances, in primary key order.

    Keyset pagination (``pk > last ORDER BY pk LIMIT n``): each batch is one short query using the
    primary key index, no cursor stays open while the caller writes, and memory stays bounded even
    where server-side cursors are disabled (e.g. PgBouncer in transaction mode). Callers may update
    the rows of a batch as long as they do not change which rows ``queryset`` matches.
    """
    queryset = queryset.order_by("pk")
    last = None
    while True:
        page = queryset if last is None else queryset.filter(pk__gt=last)
        batch = list(page[:batch_size])
        if not batch:
            return
        yield batch
        last = batch[-1].pk


def _model_has_field(model, name):
    return any(field.name == name for field in model._meta.concrete_fields)


def disambiguated_fingerprint(fingerprint, event_pk):
    """
    Unique, deterministic fingerprint for an event that shares ``fingerprint`` with an older event
    but is not an exact duplicate of it. Mirrors the SQL in recompute(duplicates="exact").
    """
    values = (DISAMBIGUATION_PREFIX, fingerprint, str(event_pk))
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()


def _generic_guards(apps, HistoricalIPEvent, using):
    """
    SQL conditions (and params) true when an event has no tags and no journal entries.

    Rows referenced by those generic relations are never deleted as duplicates, because a historical
    model's delete() does not cascade generic relations. If either model is unavailable in the
    migration state, deletion is disabled entirely (``None``): keeping a row is always safe.
    """
    try:
        ContentType = apps.get_model("contenttypes", "ContentType")
        TaggedItem = apps.get_model("extras", "TaggedItem")
        JournalEntry = apps.get_model("extras", "JournalEntry")
    except LookupError:
        return None
    meta = HistoricalIPEvent._meta
    content_type = (
        ContentType.objects.db_manager(using).filter(app_label=meta.app_label, model=meta.model_name).first()
    )
    if content_type is None:
        return "", []  # no content type yet (fresh install): nothing can reference an event
    quote = connections[using].ops.quote_name
    sql = []
    for model, ct_field, id_field in (
        (TaggedItem, "content_type", "object_id"),
        (JournalEntry, "assigned_object_type", "assigned_object_id"),
    ):
        sql.append(
            f" AND NOT EXISTS (SELECT 1 FROM {quote(model._meta.db_table)} AS g"
            f" WHERE g.{quote(model._meta.get_field(ct_field).column)} = %s"
            f" AND g.{quote(model._meta.get_field(id_field).column)} = s.event_id)"
        )
    return "".join(sql), [content_type.pk, content_type.pk]


def recompute(
    apps, algorithm, batch_size=2000, *, events=None, fields=None, using=DEFAULT_DB_ALIAS,
    source_key="slug", duplicates="delete", report=None,
):
    """
    Recompute the fingerprint of every imported (non-native) event with ``algorithm``.

    When several events now share a fingerprint they were duplicates all along: the oldest
    (lowest pk) is kept and the others are deleted. Native ``netbox-oc-<pk>`` events are
    never touched. Returns ``(changed, removed)``.

    Memory is bounded by ``batch_size``, not by the table size:

    1. Events are read in primary key order, ``batch_size`` at a time, loading only the fields
       the algorithm reads (never ``raw_data``). Each batch's ``(pk, new fingerprint)`` pairs go
       to a temporary table instead of Python lists.
    2. Duplicates are found in SQL (``row_number() OVER (PARTITION BY fingerprint ORDER BY pk)``)
       and deleted through the ORM in batches, before any fingerprint is written, so a keeper
       never collides with the unique fingerprint of a duplicate that is still present.
    3. Changed fingerprints are written with one ``UPDATE ... FROM`` per primary key range.

    Everything runs in one transaction (a savepoint inside a migration), so a failure leaves no
    partial result. Deleted duplicates are the same rows the 1.1.1 driver deleted; kept events
    keep every other column, including ``import_job``, so import job rollback is unaffected.

    ``events`` optionally replaces the default selection (all sources except ``source_type``
    "netbox"): a callable taking the model's default manager and returning a queryset, e.g. to
    recompute only legacy NetBox export sources. Native events are always excluded. ``fields``
    lists the event fields ``algorithm`` reads, if it reads more than v2/v3 do.

    ``source_key`` is what identifies the source to ``algorithm``: "slug" (v2, v3) or "pk" (v4+).

    ``duplicates`` decides what happens to events that now share a fingerprint:

    - "delete" (v2, v3; the 1.1.1 behaviour): every event but the oldest is deleted.
    - "exact" (v4+): the oldest event of the group gets the fingerprint. A younger event is deleted
      only if an older event of the group has the same ``import_job`` (both may be empty) and is
      equal in every stored column except ``EXACT_IGNORED_COLUMNS``, and the event has no tags or
      journal entries. Every other younger event is kept with ``disambiguated_fingerprint()``, so
      nothing that differs in any stored value, or that another import job's rollback would remove,
      is ever deleted or merged.

    ``report``, if a dict, receives the counts ``selected``, ``changed``, ``removed`` and
    ``disambiguated``.
    """
    if source_key not in ("slug", "pk"):
        raise ValueError(f"unknown source_key {source_key!r}")
    if duplicates not in ("delete", "exact"):
        raise ValueError(f"unknown duplicates mode {duplicates!r}")
    HistoricalIPEvent = apps.get_model("netbox_ip_history", "HistoricalIPEvent")
    ImportSource = apps.get_model("netbox_ip_history", "ImportSource")
    manager = HistoricalIPEvent.objects.db_manager(using)
    selected = events(manager) if events is not None else manager.exclude(source__source_type="netbox")
    if fields is None:
        fields = ALGORITHM_FIELDS + (("undated",) if _model_has_field(HistoricalIPEvent, "undated") else ())
    imported = selected.exclude(fingerprint__startswith=NATIVE_PREFIX).only("source", *fields)

    events_table = connections[using].ops.quote_name(HistoricalIPEvent._meta.db_table)
    pk_column = connections[using].ops.quote_name(HistoricalIPEvent._meta.pk.column)
    fp_column = connections[using].ops.quote_name(HistoricalIPEvent._meta.get_field("fingerprint").column)

    with transaction.atomic(using=using), connections[using].cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {_SCRATCH}")
        cursor.execute(
            f"CREATE TEMPORARY TABLE {_SCRATCH} ("
            " event_id bigint PRIMARY KEY, fingerprint varchar(64) NOT NULL,"
            " duplicate boolean NOT NULL DEFAULT false, disambiguate boolean NOT NULL DEFAULT false"
            ") ON COMMIT DROP"
        )
        # Sources are few: one slug lookup per event without a join or a model instance per row.
        slugs = dict(ImportSource.objects.db_manager(using).values_list("pk", source_key))
        total = 0
        for batch in iter_batches(imported, batch_size):
            cursor.execute(
                f"INSERT INTO {_SCRATCH} (event_id, fingerprint)"
                " SELECT * FROM unnest(%s::bigint[], %s::varchar[])",
                [[e.pk for e in batch], [algorithm(slugs[e.source_id], e) for e in batch]],
            )
            total += len(batch)
        if report is not None:
            report.update(selected=total, changed=0, removed=0, disambiguated=0)
        if not total:
            cursor.execute(f"DROP TABLE {_SCRATCH}")
            return 0, 0
        cursor.execute(f"ANALYZE {_SCRATCH}")

        disambiguated = 0
        if duplicates == "delete":
            # Every event after the first (lowest pk) with the same new fingerprint is a duplicate.
            cursor.execute(
                f"UPDATE {_SCRATCH} AS s SET duplicate = true"
                f" FROM (SELECT event_id, row_number() OVER (PARTITION BY fingerprint ORDER BY event_id) AS n"
                f"       FROM {_SCRATCH}) AS ranked"
                " WHERE ranked.event_id = s.event_id AND ranked.n > 1"
            )
            removed = cursor.rowcount
        else:
            removed = 0
            guards = _generic_guards(apps, HistoricalIPEvent, using)
            job_column = connections[using].ops.quote_name(HistoricalIPEvent._meta.get_field("import_job").column)
            if guards is not None:
                # Only groups sharing a fingerprint are compared, so whole rows are serialized for
                # colliding events only. PARTITION BY treats two empty import jobs as equal.
                guard_sql, guard_params = guards
                cursor.execute(
                    f"UPDATE {_SCRATCH} AS s SET duplicate = true"
                    f" FROM (SELECT c.event_id, row_number() OVER ("
                    f"         PARTITION BY c.fingerprint, e.{job_column}, to_jsonb(e) - %s::text[]"
                    f"         ORDER BY c.event_id) AS n"
                    f"       FROM {_SCRATCH} AS c JOIN {events_table} AS e ON e.{pk_column} = c.event_id"
                    f"       WHERE c.fingerprint IN (SELECT fingerprint FROM {_SCRATCH}"
                    f"                               GROUP BY fingerprint HAVING count(*) > 1)) AS ranked"
                    f" WHERE ranked.event_id = s.event_id AND ranked.n > 1{guard_sql}",
                    [list(EXACT_IGNORED_COLUMNS), *guard_params],
                )
                removed = cursor.rowcount
            # Survivors after the first of each group keep a unique, deterministic fingerprint.
            cursor.execute(
                f"UPDATE {_SCRATCH} AS s SET disambiguate = true,"
                f" fingerprint = encode(sha256(convert_to(%s || chr(31) || s.fingerprint || chr(31)"
                f"                                        || s.event_id::text, 'UTF8')), 'hex')"
                f" FROM (SELECT event_id, row_number() OVER (PARTITION BY fingerprint ORDER BY event_id) AS n"
                f"       FROM {_SCRATCH} WHERE NOT duplicate) AS ranked"
                " WHERE ranked.event_id = s.event_id AND ranked.n > 1",
                [DISAMBIGUATION_PREFIX],
            )
            disambiguated = cursor.rowcount
        last = 0
        while removed:
            cursor.execute(
                f"SELECT event_id FROM {_SCRATCH} WHERE duplicate AND event_id > %s ORDER BY event_id LIMIT %s",
                [last, batch_size],
            )
            pks = [row[0] for row in cursor.fetchall()]
            if not pks:
                break
            manager.filter(pk__in=pks).delete()
            last = pks[-1]

        changed, last = 0, 0
        while True:
            cursor.execute(
                f"SELECT max(event_id) FROM (SELECT event_id FROM {_SCRATCH} WHERE event_id > %s"
                " ORDER BY event_id LIMIT %s) AS page",
                [last, batch_size],
            )
            upper = cursor.fetchone()[0]
            if upper is None:
                break
            cursor.execute(
                f"UPDATE {events_table} AS e SET {fp_column} = s.fingerprint FROM {_SCRATCH} AS s"
                f" WHERE e.{pk_column} = s.event_id AND s.event_id > %s AND s.event_id <= %s"
                f" AND NOT s.duplicate AND e.{fp_column} <> s.fingerprint",
                [last, upper],
            )
            changed += cursor.rowcount
            last = upper
        cursor.execute(f"DROP TABLE {_SCRATCH}")
    if report is not None:
        report.update(changed=changed, removed=removed, disambiguated=disambiguated)
    return changed, removed


def fingerprint_v3(source_slug, event):
    fields = (
        "source_record_id", "ip_address", "timestamp", "event_type", "hostname", "dns_name", "owner_name",
        "interface_name", "mac_address", "vrf_name", "vrf_rd", "status", "description",
    )
    values = (
        "v3",
        source_slug,
        *("" if event.undated and f == "timestamp" else _value(getattr(event, f)) for f in fields),
    )
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()


def fingerprint_v4(source_pk, event):
    fields = (
        "source_record_id", "ip_address", "timestamp", "event_type", "hostname", "dns_name", "owner_name",
        "interface_name", "mac_address", "vrf_name", "vrf_rd", "status", "description",
        "prefix_length", "source_scope_identifier", "tenant_name", "site",
    )
    values = (
        "v4",
        str(int(source_pk)),
        *("" if event.undated and f == "timestamp" else _value(getattr(event, f)) for f in fields),
    )
    return hashlib.sha256("\x1f".join(values).encode("utf-8")).hexdigest()
