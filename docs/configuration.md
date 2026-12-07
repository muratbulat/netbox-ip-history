# Configuration

All settings are optional. Put them in NetBox's `configuration.py`; the values below are the defaults.

```python
PLUGINS = ["netbox_ip_history"]

PLUGINS_CONFIG = {
    "netbox_ip_history": {
        "enable_native_event_tracking": True,  # record NetBox IP changes as they happen
        "backfill_on_migrate": True,           # record existing NetBox IP history on every migrate
        "enable_global_search": True,          # index events and sources in NetBox's global search
        "background_import_threshold": 5 * 1024 * 1024,  # queue uploads at/above this size
        "max_upload_size": 50 * 1024 * 1024,
        "identity_custom_fields": {},          # extra asset identifiers to record (see below)
        "observation_interval": 0,             # minutes between inventory observations; 0 = off
    },
}
```

| Setting | Effect |
|---|---|
| `enable_native_event_tracking` | Record every IP address create, update and delete made in NetBox as an event, with the owner as it is at that moment. |
| `backfill_on_migrate` | On every `migrate`, record IP address changes already in NetBox's change log that the plugin has not seen yet (for example history from before installation), and the asset records of every device and virtual machine in it. On very large change logs set it to `False` and run `python manage.py import_ip_history --native` and `--assets` when convenient. |
| `enable_global_search` | Whether events and import sources also appear in NetBox's global search. The plugin's own search, filters, API and exports work the same either way. |
| `background_import_threshold` | Uploads at or above this size run as a background job on the NetBox RQ worker. |
| `max_upload_size` | Largest accepted import file. |
| `identity_custom_fields` | Custom fields recorded as asset identifiers (see below). No other custom field is copied. |
| `observation_interval` | Run the inventory observation as a NetBox system job every N minutes (`0` = off). Restart the RQ workers after changing it. |

## Asset identifiers from custom fields

`identity_custom_fields` names the only custom fields recorded as asset identifiers, for example a
hypervisor UUID kept in a custom field on virtual machines:

```python
"identity_custom_fields": {
    "vm_uuid": {"model": "virtualization.virtualmachine", "custom_field": "vm_uuid", "provider": "Hypervisor"},
},
```

Identifiers are stored with new events and asset records and can be searched in the
[recovery lookup](recovery-lookup.md). Device serial numbers are recorded without configuration.

## Change log retention

NetBox deletes change log entries after `CHANGELOG_RETENTION` days. Keep it longer than the backfill and
observation intervals (or `0`), so that no change ages out before the plugin records it. See
[historical-data-integrity.md](historical-data-integrity.md) for what each history source can and cannot
show.
