"""NetBox IP History: unified native and imported IP address lifecycle history."""

from netbox.plugins import PluginConfig

__version__ = "1.1.1"


class NetBoxIPHistoryConfig(PluginConfig):
    name = "netbox_ip_history"
    verbose_name = "NetBox IP History"
    description = "Unified native and imported IP address lifecycle history for NetBox"
    version = __version__
    author = "Murat Bulat"
    base_url = "ip-history"
    min_version = "4.7.0"
    max_version = "4.7.99"
    required_settings = []
    default_settings = {
        "enable_global_search": True,
        "enable_native_event_tracking": True,
        # Record pre-existing ipaddress ObjectChanges (and index them for search) on every migrate.
        "backfill_on_migrate": True,
        # Uploads at or above this size are queued as a background job.
        "background_import_threshold": 5 * 1024 * 1024,
        "max_upload_size": 50 * 1024 * 1024,
        # Minutes between scheduled inventory observations (observe_ip_inventory); 0 = disabled.
        "observation_interval": 0,
        # Custom fields copied into an event's owner_identifiers (and an asset's identifiers). Nothing else
        # from custom_fields is copied. Format:
        #   {"<identifier key>": {"model": "virtualization.virtualmachine" | "dcim.device",
        #                         "custom_field": "<custom field name>", "provider": "<label>"}}
        # e.g. {"vcenter_uuid": {"model": "virtualization.virtualmachine", "custom_field": "vm_uuid",
        #                        "provider": "vCenter"}}
        "identity_custom_fields": {},
    }

    def ready(self):
        super().ready()
        from . import asset_capture, signals  # noqa: F401

        asset_capture.connect()

        from .jobs import register_observation_job

        register_observation_job()


config = NetBoxIPHistoryConfig
