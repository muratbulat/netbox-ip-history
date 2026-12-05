# Importing history

1. **IP History → Sources**: add an import source, choose its type, and set its timezone
   (applied to timestamps without an offset), its date order (*day first* by default, so
   `03/04/2025` is 3 April; choose *month first* for US-style exports) and an optional field
   mapping such as `{"hostname": "Server Name"}`.
2. **IP History → Import History**: upload an export. Leave *Dry run* checked to preview
   what would be imported; uncheck it to import. Every import is an *Import Job* that can be
   rolled back.
3. **IP History → Timeline**, or the *IP History* tab on any IP address: the merged history.

The same import is available from the command line:

```shell
python manage.py import_ip_history --source lab-csv --file export.csv [--format json] [--dry-run]
```

![Import job](assets/screenshots/import-history.png)

## File format

Column names are matched case-insensitively against common aliases (`ip`, `address`,
`hostname`, `fqdn`, `mac`, `vrf`, `action`, `date`, `user`, ...). A minimal history file:

```csv
timestamp,ip,event_type,hostname,vrf,user
2026-01-05T09:00:00+00:00,192.0.2.10,created,device-01.example.com,,admin
2026-02-10T12:30:00+00:00,192.0.2.10,deleted,device-01.example.com,,admin
```

Asset identity columns are optional: `device_name` (alias `device`), `virtual_machine_name`
(`vm_name`, `vm`, `virtual_machine`), `owner_type` (`asset_type`; `device` / `virtualmachine` or
any other text), `cluster_name` (`cluster`), `owner_external_id` with `owner_external_id_kind`
(an identifier from another system, stored under its kind with the source name as provider) and
`owner_id` (the asset's id in the source system; never treated as a NetBox id). The owner shown
for an event is the explicit owner column, else the device or VM name. These columns are not part
of duplicate detection: adding them to a file creates no duplicates, and re-importing an older
file does not fill them on events already imported.

NetBox changelog exports from another instance carry only object ids. Include the interface,
VM interface, device and virtual machine changes in the export to get owner, interface and
cluster names: they are resolved within the file as of each change, never against this NetBox's
objects. Exports with only IP address changes keep the owner blank.

IPv4 and IPv6 addresses are canonicalized (`2001:0db8::0001` → `2001:db8::1`); rows that
can't be parsed are reported individually and never abort an import. *IP History →
Supported Formats* lists every source type and whether it has a dedicated parser.

Formats: CSV/TSV, JSON / JSON Lines and flat XML, with dedicated parsers for GestióIP, phpIPAM, Infoblox NIOS and
NetBox changelog exports. *IP History → Supported Formats* lists every source type and whether it has a dedicated parser.
