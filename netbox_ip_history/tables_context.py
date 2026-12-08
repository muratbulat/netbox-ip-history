"""
NetBox tables over prepared rows (lists of dicts), not querysets.

The merged timeline, the investigation, the recovery lookup, the source comparison, the import preview and the
asset history are computed per request by the services (with the user's restrictions and redaction already
applied). These tables only present those rows with NetBox's own table markup (``netbox.tables.BaseTable``
rendered through ``inc/table.html``, usually in a ``ContextTablePanel``), so the pages look and behave like
NetBox lists without creating models for analytical results.

Rules
- Columns are not orderable: row order is part of the result (chronology, evidence order); a header link
  would suggest a re-sort that the services do not perform.
- Every cell is escaped: values are rendered by django-tables2 (autoescaped) or through ``format_html``.
- Badges always carry text and a ``title`` where the colour alone would carry meaning.
- Nothing here queries the database: rows arrive complete.
"""

import django_tables2 as tables
from django.template.defaultfilters import date as date_filter
from django.template.defaultfilters import truncatechars
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from netbox.tables import BaseTable

__all__ = (
    "AssetIdentifierTable",
    "AssetNameTable",
    "AssetStatusTable",
    "ImportPreviewTable",
    "OwnerTable",
    "OwnershipPeriodTable",
    "RecoveryTable",
    "SourceComparisonTable",
    "SupportMatrixTable",
    "TimelineTable",
)

DATETIME = "Y-m-d H:i"
DATETIME_SECONDS = "Y-m-d H:i:s"
PLACEHOLDER = mark_safe('<span class="text-muted">&mdash;</span>')  # noqa: S308 - constant markup


def badge(label, color="secondary", title=""):
    """A NetBox badge (``text-bg-<color>``), always with its text label."""
    if title:
        return format_html('<span class="badge text-bg-{}" title="{}">{}</span>', color, title, label)
    return format_html('<span class="badge text-bg-{}">{}</span>', color, label)


_TONE_BORDERS = {
    "green": "border-success", "success": "border-success", "red": "border-danger", "danger": "border-danger",
    "orange": "border-warning", "warning": "border-warning", "cyan": "border-info", "info": "border-info",
    "blue": "border-primary", "primary": "border-primary", "secondary": "border-secondary",
}


def state_badge(label, tone="secondary", title=""):
    """
    A state badge (evidence, confidence, presence): body-colour text with a coloured border, so the label keeps
    4.5:1 contrast in light and dark mode (Tabler's green, cyan and orange ``text-bg-*`` do not). The label always
    carries the meaning; the colour only repeats it. Same convention as NetBox DNS Inventory (docs/ui.md there).
    """
    border = _TONE_BORDERS.get(tone, "border-secondary")
    if title:
        return format_html('<span class="badge bg-transparent text-body border border-2 {}" title="{}">{}</span>',
                           border, title, label)
    return format_html('<span class="badge bg-transparent text-body border border-2 {}">{}</span>', border, label)


def native_source_badge():
    return badge("NetBox", "primary", _("Recorded by NetBox change logging"))


def copy_button(target_id):
    """NetBox's clipboard button (``.copy-content``, handled by NetBox's own script), ghost style as in panels."""
    return format_html(
        '<a class="btn btn-sm btn-ghost-secondary copy-content" data-clipboard-target="#{}" title="{}">'
        '<i class="mdi mdi-content-copy" aria-hidden="true"></i><span class="visually-hidden">{}</span></a>',
        target_id, _("Copy to clipboard"), _("Copy to clipboard"),
    )


def dt(value, spec=DATETIME):
    return date_filter(value, spec) if value else ""


def approx(value, exact, title):
    """A boundary time, prefixed with ≤ (and explained) when the event only bounds it."""
    if not value:
        return PLACEHOLDER
    if exact:
        return dt(value)
    return format_html('<span title="{}">≤ {}</span>', title, dt(value))


class ContextTable(BaseTable):
    """A read-only NetBox table over prepared rows: no ordering, no pagination (rows arrive paged or bounded)."""

    class Meta(BaseTable.Meta):
        orderable = False
        attrs = {"class": "table table-hover object-list"}
        default = PLACEHOLDER

    def __init__(self, *args, empty_text=None, **kwargs):
        super().__init__(*args, empty_text=empty_text or _("Nothing recorded."), **kwargs)


#
# Timeline (Timeline page, its search mode and the IP address tab)
#

class TimelineTable(ContextTable):
    """Rows of ``get_timeline()`` / ``search_entries()``: stored events and live change log entries."""

    timestamp = tables.Column(verbose_name=_("Time"), attrs={"td": {"class": "text-nowrap"}})
    ip_address = tables.Column(verbose_name=_("IP address"), attrs={"td": {"class": "font-monospace text-nowrap"}})
    event_type = tables.Column(verbose_name=pgettext_lazy("ip history", "Event"))
    source = tables.Column(verbose_name=_("Source"))
    vrf = tables.Column(verbose_name=_("VRF"))
    owner_name = tables.Column(verbose_name=pgettext_lazy("ip history", "Owner"))
    interface_name = tables.Column(verbose_name=_("Interface"))
    dns_name = tables.Column(verbose_name=_("DNS name"))
    username = tables.Column(verbose_name=_("User"))
    description = tables.Column(verbose_name=_("Description"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "timeline-table"}

    def __init__(self, *args, show_ip=False, **kwargs):
        super().__init__(*args, exclude=() if show_ip else ("ip_address",), **kwargs)

    def render_timestamp(self, value, record):
        link = format_html('<a href="{}">{}</a>', record.get("url") or "#", dt(value, DATETIME_SECONDS))
        if record.get("undated"):
            return format_html(
                "{} {}", link,
                badge(_("Undated"), "secondary",
                      _("The source gave no timestamp; this time is when the record was imported.")),
            )
        return link

    def render_event_type(self, value, record):
        parts = [badge(record.get("event_type_display") or value, record.get("color") or "secondary")]
        counterpart = record.get("counterpart_ip")
        if counterpart and value == "moved_away":
            parts.append(format_html('<span class="text-secondary small">{}</span>',
                                     _("to {ip}").format(ip=counterpart)))
        elif counterpart and value == "moved_here":
            parts.append(format_html('<span class="text-secondary small">{}</span>',
                                     _("from {ip}").format(ip=counterpart)))
        if record.get("evidence") == "observed":
            parts.append(state_badge(_("Observed"), "info", _(
                "Seen during an inventory observation; the time is the observation time, not the change time."
            )))
        return format_html_join(" ", "{}", ((part,) for part in parts))

    def render_source(self, value, record):
        return native_source_badge() if record.get("native") else value

    def render_vrf(self, value, record):
        if record.get("vrf_ambiguous"):
            return format_html(
                '{} <span class="badge text-bg-warning" title="{}"><i class="mdi mdi-alert-outline" '
                'aria-hidden="true"></i> {}</span>',
                value, _("Several VRFs share this name"), _("Ambiguous"),
            )
        return value

    def render_owner_name(self, value, record):
        provenance = record.get("provenance")
        if provenance == "current":
            return format_html(
                '{}<div class="text-secondary small" title="{}">{}</div>', value,
                _("The name was read from the current inventory, not recorded at the time of the change."),
                _("from current inventory"),
            )
        if provenance == "unknown":
            return format_html('{}<div class="text-secondary small">{}</div>', value, _("name unverified"))
        return value

    def render_description(self, value):
        return truncatechars(value, 80)


#
# Investigation (owners and ownership periods of one address)
#

class OwnerTable(ContextTable):
    name = tables.Column(verbose_name=pgettext_lazy("ip history", "Owner"))
    type = tables.Column(verbose_name=_("Type"))
    original_name = tables.Column(verbose_name=_("Original name"))
    aliases = tables.Column(verbose_name=_("Aliases"))
    open = tables.Column(verbose_name=_("Status"), empty_values=())

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "investigation-owners"}

    def render_name(self, value, record):
        if record.get("url"):
            return format_html('<a href="{}">{}</a>', record["url"], value)
        return value

    def render_aliases(self, value):
        return ", ".join(str(alias) for alias in value) if value else PLACEHOLDER

    def render_open(self, value, record):
        parts = [state_badge(_("Current"), "green") if value else state_badge(_("Previous"), "secondary")]
        if record.get("present") is False:
            parts.append(format_html('<span class="text-secondary small">{}</span>', _("no longer exists")))
        if record.get("deleted"):
            parts.append(format_html('<span class="text-secondary small">{} {}</span>', _("deleted"),
                                     dt(record["deleted"].get("time"), "Y-m-d")))
        return format_html_join(" ", "{}", ((part,) for part in parts))


class OwnershipPeriodTable(ContextTable):
    owner_name = tables.Column(verbose_name=pgettext_lazy("ip history", "Owner"))
    interface = tables.Column(verbose_name=_("Interface"))
    start = tables.Column(verbose_name=_("From"), attrs={"td": {"class": "text-nowrap"}})
    end = tables.Column(verbose_name=_("To"), empty_values=(), attrs={"td": {"class": "text-nowrap"}})
    end_reason_label = tables.Column(verbose_name=_("End reason"))
    confidence_label = tables.Column(verbose_name=_("Confidence"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "investigation-periods"}

    def render_start(self, value, record):
        cell = approx(value, record.get("start_exact", True), _("The assignment began at or before this time."))
        if record.get("start_counterpart_ip"):
            return format_html('{} <span class="text-secondary small">({})</span>', cell,
                               _("from {ip}").format(ip=record["start_counterpart_ip"]))
        return cell

    def render_end(self, value, record):
        if not value:
            return _("ongoing")
        return approx(value, record.get("end_exact", True), _("The release happened at or before this time."))

    def render_end_reason_label(self, value, record):
        if record.get("end_counterpart_ip"):
            return format_html('{} <span class="text-secondary small">({})</span>', value,
                               _("to {ip}").format(ip=record["end_counterpart_ip"]))
        return value

    def render_confidence_label(self, value, record):
        return state_badge(value, record.get("confidence_color") or "secondary", _("Confidence"))


#
# Recovery lookup
#

class RecoveryTable(ContextTable):
    """Rows of ``recovery_lookup()`` shaped by ``views._row_presentation`` (one owner x address x VRF)."""

    ip_address = tables.Column(verbose_name=_("IP address"), attrs={"td": {"class": "text-nowrap"}})
    name = tables.Column(verbose_name=_("Asset name"), attrs={"td": {"class": "text-nowrap"}})
    type_label = tables.Column(verbose_name=_("Type"))
    vrf = tables.Column(verbose_name=_("VRF"), empty_values=())
    cluster = tables.Column(verbose_name=_("Cluster"))
    period = tables.Column(verbose_name=_("Ownership period"), empty_values=(), attrs={"td": {"class": "text-nowrap"}})
    inventory = tables.Column(verbose_name=_("Inventory status"), empty_values=())
    evidence = tables.Column(verbose_name=_("Evidence"), empty_values=(), attrs={"td": {"class": "text-nowrap"}})
    actions = tables.Column(verbose_name="", empty_values=(), attrs={"td": {"class": "text-end text-nowrap noprint"}})

    def __init__(self, *args, at=None, **kwargs):
        self.at = at
        super().__init__(*args, **kwargs)

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "recovery-rows"}
        row_attrs = {
            "data-recovery-row": lambda record: record.get("n"),
            "class": lambda record, table: "text-secondary" if table.at and record.get("held_at") is False else None,
        }

    def render_ip_address(self, value, record):
        return format_html('<a href="{}" class="font-monospace" id="lookup-ip-{}">{}</a>',
                           record["timeline_url"], record["n"], value)

    def render_name(self, value, record):
        return format_html('<span id="lookup-name-{}">{}</span> {}', record["n"], value,
                           copy_button(f"lookup-name-{record['n']}"))

    def render_vrf(self, value):
        return value or pgettext_lazy("ip history", "Global")

    def render_period(self, record):
        if record.get("assigned_at"):
            start = dt(record["assigned_at"])
        elif record.get("first_seen"):
            start = format_html('<span title="{}">≤ {}</span>',
                                _("Start not confirmed: first time the assignment was seen."), dt(record["first_seen"]))
        else:
            start = PLACEHOLDER
        if record.get("released_at"):
            end = dt(record["released_at"])
        elif record.get("ended_at"):
            end = approx(record["ended_at"], record.get("end_exact"), _("Ended at or before this time."))
        elif record.get("present"):
            end = _("ongoing")
        else:
            end = format_html('<span title="{}">{}</span>',
                              _("The period has no recorded end and the asset is not visible in NetBox now."),
                              _("no release recorded"))
        held = ""
        if self.at and record.get("held_at"):
            held = format_html("<div>{}</div>", state_badge(_("Held at that time"), "green"))
        elif self.at and record.get("held_at") is False:
            held = format_html('<div class="small">{}</div>', _("Did not hold it then"))
        return format_html("{} – {}{}", start, end, held)

    def render_inventory(self, record):
        deleted = record.get("deleted")
        if deleted:
            by = format_html(" · {}", deleted["by"]) if deleted.get("by") else ""
            return format_html('{}<div class="small text-secondary">{}{}</div>',
                               state_badge(pgettext_lazy("ip history", "Deleted"), "red"), dt(deleted.get("time")), by)
        if record.get("present"):
            return state_badge(_("Present"), "green")
        return state_badge(_("Unknown"), "secondary", _("Not visible in NetBox now and no deletion recorded."))

    def render_evidence(self, record):
        return format_html(
            "{} {}",
            state_badge(record["ownership_label"], record["ownership_color"], _("Ownership evidence")),
            state_badge(record["confidence_label"], record["confidence_color"], _("Identity confidence")),
        )

    def render_actions(self, record):
        n = record["n"]
        buttons = []
        if record.get("asset_url"):
            buttons.append(format_html(
                '<a href="{}" class="btn btn-sm btn-ghost-primary" title="{}"><i class="mdi mdi-server" '
                'aria-hidden="true"></i><span class="visually-hidden">{}</span></a>',
                record["asset_url"], _("Asset history"), _("Asset history"),
            ))
        buttons.append(format_html(
            '<a href="{}" class="btn btn-sm btn-ghost-primary" title="{}"><i class="mdi mdi-timeline-clock-outline" '
            'aria-hidden="true"></i><span class="visually-hidden">{}</span></a>',
            record["timeline_url"], pgettext_lazy("ip history", "Timeline"), pgettext_lazy("ip history", "Timeline"),
        ))
        buttons.append(format_html(
            '<button type="button" class="btn btn-sm btn-ghost-secondary" data-bs-toggle="collapse" '
            'data-bs-target="#recovery-details-{}" aria-expanded="false" aria-controls="recovery-details-{}" '
            'title="{}"><i class="mdi mdi-chevron-down" aria-hidden="true"></i>'
            '<span class="visually-hidden">{}</span></button>',
            n, n, _("Details"), _("Details"),
        ))
        return format_html_join("", "{}", ((button,) for button in buttons))


#
# Source comparison, supported formats, import preview
#

class SourceComparisonTable(ContextTable):
    source = tables.Column(verbose_name=_("Source"))
    hostname = tables.Column(verbose_name=_("Hostname"))
    owner = tables.Column(verbose_name=pgettext_lazy("ip history", "Owner"))
    dns_name = tables.Column(verbose_name=_("DNS name"))
    mac_address = tables.Column(verbose_name=_("MAC address"), attrs={"td": {"class": "font-monospace"}})
    vrf = tables.Column(verbose_name=_("VRF"))
    status = tables.Column(verbose_name=_("Status"))
    event_type = tables.Column(verbose_name=pgettext_lazy("ip history", "Event"))
    last_seen = tables.Column(verbose_name=_("Last seen"), attrs={"td": {"class": "text-nowrap"}})

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "compare-table"}

    def render_source(self, value, record):
        return native_source_badge() if record.get("native") else value

    def render_event_type(self, value, record):
        return badge(record.get("event_type_display") or value, record.get("color") or "secondary")

    def render_last_seen(self, value):
        return dt(value)


class SupportMatrixTable(ContextTable):
    name = tables.Column(verbose_name=_("Source"))
    source_type = tables.Column(verbose_name=_("Type"), attrs={"td": {"class": "font-monospace"}})
    support_level = tables.Column(verbose_name=_("Support"))
    formats = tables.Column(verbose_name=_("Formats"))
    capabilities = tables.Column(verbose_name=pgettext_lazy("ip history", "Data"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "support-matrix"}

    def render_support_level(self, value):
        if value == "native":
            return state_badge(_("Native"), "green", _("Format-specific parser"))
        return state_badge(
            _("Generic"), "secondary", _("Parsed with common column names and the source's field mapping")
        )

    def render_formats(self, value):
        return ", ".join(str(item).upper() for item in value)

    def render_capabilities(self, value):
        return ", ".join(str(CAPABILITY_LABELS.get(str(item), item)) for item in value)


# The English labels equal the capability keys, so the English page is unchanged.
CAPABILITY_LABELS = {
    "addresses": pgettext_lazy("ip history capability", "addresses"),
    "prefixes": pgettext_lazy("ip history capability", "prefixes"),
    "vrfs": pgettext_lazy("ip history capability", "vrfs"),
    "dns": pgettext_lazy("ip history capability", "dns"),
    "devices": pgettext_lazy("ip history capability", "devices"),
    "interfaces": pgettext_lazy("ip history capability", "interfaces"),
    "history": pgettext_lazy("ip history capability", "history"),
}


class ImportPreviewTable(ContextTable):
    timestamp = tables.Column(verbose_name=_("Time"), attrs={"td": {"class": "text-nowrap"}})
    ip_address = tables.Column(verbose_name=_("IP address"), attrs={"td": {"class": "font-monospace"}})
    vrf_name = tables.Column(verbose_name=_("VRF"), empty_values=())
    event_type = tables.Column(verbose_name=pgettext_lazy("ip history", "Event"))
    hostname = tables.Column(verbose_name=_("Hostname"))
    owner_name = tables.Column(verbose_name=pgettext_lazy("ip history", "Owner"))
    source_username = tables.Column(verbose_name=_("User"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "import-preview"}

    def render_timestamp(self, value):
        return dt(value, DATETIME_SECONDS)

    def render_ip_address(self, value, record):
        if record.get("prefix_length"):
            return f"{value}/{record['prefix_length']}"
        return value

    def render_vrf_name(self, value):
        return value or pgettext_lazy("ip history", "Global")


#
# Historical asset detail
#

class AssetIdentifierTable(ContextTable):
    key = tables.Column(verbose_name=_("Identifier"))
    value = tables.Column(verbose_name=_("Value"), attrs={"td": {"class": "font-monospace"}})
    provider = tables.Column(verbose_name=_("Provider"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "asset-identifiers"}


NAME_EVIDENCE = {
    "change": _("Confirmed (change log)"), "event": _("Inferred from address history"),
    "observed": _("Observed"), "imported": _("Imported"),
}


class AssetNameTable(ContextTable):
    name = tables.Column(verbose_name=pgettext_lazy("ip history", "Name"))
    first_seen = tables.Column(verbose_name=_("First seen"), attrs={"td": {"class": "text-nowrap"}})
    last_seen = tables.Column(verbose_name=_("Last seen"), attrs={"td": {"class": "text-nowrap"}})
    evidence = tables.Column(verbose_name=_("Evidence"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "asset-names"}

    def render_first_seen(self, value):
        return dt(value)

    def render_last_seen(self, value):
        return dt(value)

    def render_evidence(self, value):
        if value == "change":
            return state_badge(NAME_EVIDENCE[value], "green")
        return state_badge(NAME_EVIDENCE.get(value, value), "orange" if value in NAME_EVIDENCE else "secondary")


class AssetStatusTable(ContextTable):
    status = tables.Column(verbose_name=_("Status"))
    since = tables.Column(verbose_name=_("Since"), attrs={"td": {"class": "text-nowrap"}})
    change_id = tables.Column(verbose_name=pgettext_lazy("ip history", "Change"))

    class Meta(ContextTable.Meta):
        attrs = {"class": "table table-hover object-list", "id": "asset-statuses"}

    def render_since(self, value):
        return dt(value)
