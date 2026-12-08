from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from utilities.choices import ChoiceSet


class EventTypeChoices(ChoiceSet):
    CREATED = "created"
    DELETED = "deleted"
    UPDATED = "updated"
    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    REASSIGNED = "reassigned"
    HOSTNAME_CHANGED = "hostname_changed"
    DNS_CHANGED = "dns_changed"
    STATUS_CHANGED = "status_changed"
    DESCRIPTION_CHANGED = "description_changed"
    OWNER_CHANGED = "owner_changed"
    INTERFACE_CHANGED = "interface_changed"
    IMPORTED = "imported"
    DISCOVERED = "discovered"
    UNKNOWN = "unknown"
    # An address change (A -> B) yields a release fact on A and an arrival fact on B.
    MOVED_AWAY = "moved_away"
    MOVED_HERE = "moved_here"
    OBSERVED = "observed"

    CHOICES = [
        (CREATED, pgettext_lazy("ip history", "Created"), "green"),
        (DELETED, pgettext_lazy("ip history", "Deleted"), "red"),
        (UPDATED, _("Updated"), "blue"),
        (ASSIGNED, pgettext_lazy("ip history", "Assigned"), "green"),
        (UNASSIGNED, pgettext_lazy("ip history", "Unassigned"), "red"),
        (REASSIGNED, _("Reassigned"), "cyan"),
        (HOSTNAME_CHANGED, _("Hostname changed"), "azure"),
        (DNS_CHANGED, _("DNS changed"), "azure"),
        (STATUS_CHANGED, _("Status changed"), "yellow"),
        (DESCRIPTION_CHANGED, _("Description changed"), "purple"),
        (OWNER_CHANGED, _("Owner changed"), "purple"),
        (INTERFACE_CHANGED, _("Interface changed"), "purple"),
        (IMPORTED, _("Imported"), "teal"),
        (DISCOVERED, _("Discovered"), "indigo"),
        (UNKNOWN, _("Unknown"), "gray"),
        (MOVED_AWAY, _("Moved to another address"), "orange"),
        (MOVED_HERE, _("Moved from another address"), "teal"),
        (OBSERVED, _("Observed in inventory"), "gray"),
    ]


class EvidenceChoices(ChoiceSet):
    """How an event's fact was obtained. Blank on legacy rows (native -> change, otherwise imported)."""

    CHANGE = "change"
    OBSERVED = "observed"
    IMPORTED = "imported"

    CHOICES = [
        (CHANGE, _("Recorded change")),
        (OBSERVED, _("Observation")),
        (IMPORTED, _("Imported")),
    ]


class ProvenanceChoices(ChoiceSet):
    """Where an event's owner and interface names came from."""

    RECORDED = "recorded"
    CHANGELOG = "changelog"
    CURRENT = "current"
    UNKNOWN = "unknown"
    SOURCE = "source"

    CHOICES = [
        (RECORDED, _("Recorded at change time")),
        (CHANGELOG, _("Changelog at change time")),
        (CURRENT, _("Current inventory")),
        (UNKNOWN, _("Unknown")),
        (SOURCE, _("Source data")),
    ]


class SourceTypeChoices(ChoiceSet):
    NETBOX = "netbox"
    GENERIC_CSV = "generic_csv"
    GENERIC_JSON = "generic_json"
    GESTIOIP = "gestioip"
    PHPIPAM = "phpipam"
    INFOBLOX = "infoblox"
    NETBOX_EXPORT = "netbox_export"
    BLUECAT = "bluecat"
    DEVICE42 = "device42"
    EFFICIENTIP = "efficientip"
    GLPI = "glpi"
    MANAGEENGINE = "manageengine"
    MICETRO = "micetro"
    MICROSOFT_IPAM = "microsoft_ipam"
    NAUTOBOT = "nautobot"
    NIPAP = "nipap"
    RACKTABLES = "racktables"
    RALPH = "ralph"
    SOLARWINDS = "solarwinds"
    TEEMIP = "teemip"
    OTHER = "other"

    CHOICES = [
        (NETBOX, _("NetBox (native)")),
        (GENERIC_CSV, "CSV"),
        (GENERIC_JSON, "JSON"),
        (GESTIOIP, "GestióIP"),
        (PHPIPAM, "phpIPAM"),
        (INFOBLOX, "Infoblox NIOS"),
        (NETBOX_EXPORT, _("NetBox changelog export")),
        (BLUECAT, "BlueCat Address Manager"),
        (DEVICE42, "Device42"),
        (EFFICIENTIP, "EfficientIP SOLIDserver"),
        (GLPI, "GLPI"),
        (MANAGEENGINE, "ManageEngine OpUtils"),
        (MICETRO, "BlueCat Micetro"),
        (MICROSOFT_IPAM, "Microsoft Windows Server IPAM"),
        (NAUTOBOT, "Nautobot"),
        (NIPAP, "NIPAP"),
        (RACKTABLES, "RackTables"),
        (RALPH, "Ralph"),
        (SOLARWINDS, "SolarWinds IPAM"),
        (TEEMIP, "TeemIP / iTop"),
        (OTHER, _("Other")),
    ]


class DateOrderChoices(ChoiceSet):
    DAY_FIRST = "dmy"
    MONTH_FIRST = "mdy"

    CHOICES = [
        (DAY_FIRST, _("Day first (31/12/2025)")),
        (MONTH_FIRST, _("Month first (12/31/2025)")),
    ]


class ImportModeChoices(ChoiceSet):
    HISTORY_ONLY = "history_only"
    INVENTORY_HISTORY = "inventory_history"

    CHOICES = [
        (HISTORY_ONLY, _("History only")),
        (INVENTORY_HISTORY, _("Inventory and history")),
    ]


class ImportStatusChoices(ChoiceSet):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"

    CHOICES = [
        (PENDING, _("Pending"), "cyan"),
        (RUNNING, pgettext_lazy("ip history", "Running"), "blue"),
        (COMPLETED, _("Completed"), "green"),
        (FAILED, _("Failed"), "red"),
        (ROLLED_BACK, _("Rolled back"), "gray"),
    ]


class RepairClassificationChoices(ChoiceSet):
    CONFIRMED_CORRECTION = "confirmed_correction"
    SUPPORTED_ENRICHMENT = "supported_enrichment"
    ALREADY_CORRECT = "already_correct"
    AMBIGUOUS = "ambiguous"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    UNRECOVERABLE = "unrecoverable"

    CHOICES = [
        (CONFIRMED_CORRECTION, _("Confirmed correction")),
        (SUPPORTED_ENRICHMENT, _("Supported enrichment")),
        (ALREADY_CORRECT, _("Already correct")),
        (AMBIGUOUS, _("Ambiguous")),
        (INSUFFICIENT_EVIDENCE, _("Insufficient evidence")),
        (UNRECOVERABLE, _("Unrecoverable")),
    ]


class RepairModeChoices(ChoiceSet):
    DRY_RUN = "dry_run"
    APPLY = "apply"
    ROLLBACK = "rollback"

    CHOICES = [
        (DRY_RUN, _("Dry run")),
        (APPLY, _("Apply")),
        (ROLLBACK, _("Rollback")),
    ]


class RepairActionChoices(ChoiceSet):
    UPDATE = "update"
    CREATE = "create"

    CHOICES = [
        (UPDATE, _("Update")),
        (CREATE, pgettext_lazy("ip history", "Create")),
    ]
