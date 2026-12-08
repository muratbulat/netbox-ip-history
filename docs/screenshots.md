# Screenshots

All screenshots are taken from a real NetBox 4.7.6 instance with the plugin installed, at 1920 × 1080,
using only the fictional demonstration data described below (documentation address ranges,
`example.com` names, invented users and identifiers).

| | |
|---|---|
| **Timeline and historical search** (`192.0.2.0/24`) ![Timeline](assets/screenshots/timeline.png) | **IP address *IP History* tab**: current ownership, hints, owner at a date, completeness, timeline, owners and periods (NetBox panels) ![Investigation](assets/screenshots/investigation.png) |
| **Recovery lookup, IP → asset**: a deleted physical server at a chosen date ![Recovery IP](assets/screenshots/recovery-ip.png) | **Recovery lookup, asset → IP**: a renamed and deleted VM found by its former name ![Recovery asset](assets/screenshots/recovery-asset.png) |
| **Historical asset**: identity, name and status history, deletion and associated IP addresses of a server that no longer exists ![Historical asset](assets/screenshots/historical-asset.png) | **Point in time**: who held the address on a given date ![Point in time](assets/screenshots/point-in-time.png) |
| **Events**: NetBox's quick search with the IP History query language ![Events](assets/screenshots/events.png) | **Source comparison**: NetBox and an imported IPAM side by side ![Source comparison](assets/screenshots/source-comparison.png) |
| **Imported history**: a completed import job with audit hash and rollback ![Import](assets/screenshots/import-history.png) | **Conflict indicator**: investigation details on the Timeline; a stale legacy IPAM record overlaps the NetBox owner (light theme) ![Light theme](assets/screenshots/light-theme.png) |
| **Dark theme**: recovery lookup across two VRFs ![Dark theme](assets/screenshots/dark-theme.png) | **Turkish**: recovery lookup by a former name (taken before the 1.3.2 terminology review) ![Turkish](assets/screenshots/turkish-ui.png) |

## Demonstration data

[`tools/demo/demo_data.py`](../tools/demo/demo_data.py) creates the data shown above. It builds a fictional
estate (Production, DMZ, Test and DR sites, four tenants, four VRFs, five clusters, virtual machines and
physical servers with interfaces, MAC addresses, DNS names and VM UUIDs) and replays its history from 2021 to
2026:

- a legacy IPAM export (2021–2023) imported once through the normal import path;
- changes made in NetBox from 2024 onwards through NetBox's normal save and delete paths with change logging,
  dated with a simulated clock, so the plugin records them exactly as it would in production;
- an IP address reused by several VMs (`192.0.2.25`), a VM renamed and later deleted (`TEST-APP-02`), a
  physical server replaced and deleted (`PROD-DB-01`), the same address in two VRFs, and a stale legacy record
  that overlaps the NetBox owner (`198.51.100.20`).

Run it only against an empty, disposable NetBox database:

1. Create a new PostgreSQL database for the demo.
2. Copy [`tools/demo/configuration_demo.py`](../tools/demo/configuration_demo.py) next to NetBox's
   `configuration.py`, adjust the database name, and select it for every command below with
   `export NETBOX_CONFIGURATION=netbox.configuration_demo`. It enables `identity_custom_fields` for VM UUIDs
   and sets a neutral host name for the page footer.
3. `python manage.py migrate`
4. `python manage.py shell -c "import runpy; runpy.run_path('<checkout>/tools/demo/demo_data.py', run_name='__main__')"`
5. `python manage.py createsuperuser`, then start NetBox and log in.

The script is idempotent: a second run detects the demo data and changes nothing. Recreate the database for a
fresh copy.
