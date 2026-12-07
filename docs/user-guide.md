# User guide

**IP History** in the NetBox navigation menu has three groups:

- *Investigation*: **Timeline** (search, the history of one address and the recovery lookup) and
  **Source Comparison**.
- *History*: **Events** (every recorded event as a NetBox table) and **Assets** (devices and virtual
  machines over time).
- *Import*: **Import History**, **Import Jobs**, **Sources** and **Supported Formats**
  (see [history-import.md](history-import.md)).

Every NetBox IP address also has an *IP History* tab.

## Timeline

Enter an IP address (with an optional VRF) to see its complete history: events recorded by the plugin,
imported events and NetBox change log entries read live, newest first. The results table stays directly
under the search form; above it, a one-line [investigation](recovery-lookup.md) summary (current owner,
owners, reuse, conflicts, data gaps) opens the investigation panels on request. Enter a query instead to
search all addresses. Active filters and the VRF scope are shown as removable badges; *Clear all* keeps the
address or query. **Export** offers CSV and JSON, which contain every match.

![Timeline](assets/screenshots/timeline.png)

**Source Comparison** shows the latest state of one address in every source side by side.

![Source comparison](assets/screenshots/source-comparison.png)

## Free text search

The search language is the same on **IP History → Timeline** (`/plugins/ip-history/timeline/`) and
**IP History → Events** (`/plugins/ip-history/events/`); both send `q`, the same parameter as the REST API
(`/api/plugins/ip-history/events/?q=...`).

- On the **Timeline**, a search box with *Search* and *Clear* buttons and the syntax help behind the **?**
  icon. The structured filters are behind the *Filters* button (collapsed, with the number of active
  filters); *Reset filters* keeps the query and *Clear* keeps the filters. The results card header shows the
  number of events, sources, and first and last seen.
- On **Events**, NetBox's own quick search above the table (results update as you type), with the syntax
  help behind the **Search syntax** button. The query appears as a removable filter badge, like any NetBox
  filter, and the *Filters* tab, saved filters, table configuration and exports work as on any NetBox list.

Other filters are kept when the query changes, and pagination and exports keep the query. It searches the values recorded with each event, never the
current state of NetBox objects.

On the Timeline, a query (or the structured filters without an IP address) searches every
address, ANDed with the structured filters and *Oldest first*, in pages; CSV and JSON exports
contain every match and are streamed. Without a query, entering an IP shows that address's
complete timeline as before, including NetBox changelog entries read live. Searches cover the
events stored by the plugin: NetBox changelog entries made before the plugin was installed are
stored only after `python manage.py import_ip_history --native` (or `backfill_on_migrate`).
Until then a search shows how many changelog entries it does not cover.

Free text search does not depend on NetBox's global search: `enable_global_search` only decides
whether IP History records also appear in NetBox's global search (the search bar at the top of
every page). With `enable_global_search = False` they don't, NetBox's own global search keeps
working, and the plugin's search, filters, API and exports behave exactly the same.

The query language:

| Query | Matches |
|-------|---------|
| `web prod` | events matching every word, each in any text field (case-insensitive, partial) |
| `"web production"` | the exact phrase |
| `web -test` | `web` but not `test` (`-` also works on phrases and fields) |
| `192.168.10.25` | that address exactly |
| `192.168.10` / `2001:db8` | addresses starting with that text |
| `192.168.10.0/24` / `2001:db8::/32` | addresses inside the network |
| `vrf:PROD`, `tenant:Infrastructure`, `event:deleted`, `source:infoblox`, `user:admin` | one field |
| `after:2026-01-01 before:2026-12-01` | a time range |

Plain words are searched in hostname, DNS name, description, owner, MAC address, VRF name and RD,
tenant, site, user, device, virtual machine, interface, source scope, event type and source name.
Fields for `field:value`: `ip`, `vrf` (name or RD; `vrf:global` for addresses outside any VRF),
`rd`, `tenant`, `site`, `location`, `role`, `host`/`hostname`, `dns`, `mac`, `owner`, `device`,
`vm`, `interface`, `status`, `desc`/`description`, `user`, `event`, `source` (name, slug or type),
`scope`, `after` and `before`. Any other `word:` prefix is ordinary text, so IPv6 addresses and
MAC addresses are never read as fields.

`after:` is inclusive and `before:` is exclusive; a date means midnight, and dates or times
without an offset use NetBox's time zone (`TIME_ZONE`). A query may have at most 512 characters
and 16 terms. Invalid queries (unbalanced quotes, a bad network or date) show an error in the UI
and return HTTP 400 from the API. Raw source data and custom field snapshots are not searched.
Free text search combines with the other filters (all must match) and only ever returns events
the user may view.

Notes: `event:` matches event type values and their English names; `before:` is exclusive while the
*Before* filter field is inclusive; IPv6 zone IDs (`fe80::1%eth0`) are rejected; and `10.0.0.1/24`
in the search box means the whole network (use `ip:10.0.0.1` or the *IP address* filter for one
address).

### Examples

| Goal | Query |
|---|---|
| Everything in a subnet | `192.0.2.0/24` |
| One address exactly | `ip:192.0.2.25` |
| A host by name, current or former | `PROD-APP-01` |
| A DNS name | `dns:erp.example.com` |
| A MAC address | `00:50:56:9a:00:25` |
| One VRF | `vrf:PROD` or `vrf:65000:100` |
| Deletions in a time range | `event:deleted after:2025-01-01 before:2026-01-01` |
| Changes by one user, excluding the test VRF | `user:bob.ops -vrf:TEST` |
| Imported history only | `source:legacy-ipam` |

![Events](assets/screenshots/events.png)

## Asset history and names over time

Events recorded from NetBox keep the asset as it was at the change: the device or VM name, its
id (kept after the asset is deleted), cluster, the interface's MAC address and where each name came
from (*recorded* at change time, the NetBox *changelog* as of that time, the *current* inventory, or
*unknown*). Changes recorded later (for example by `import_ip_history --native` after tracking was
off) take names from the changelog as of the change, not today's names. Editing an IP address from
A to B is recorded under both addresses: *Moved to another address* on A (with the previous owner)
and *Moved from another address* on B.

**IP History → Assets** keeps a record of every NetBox device and virtual machine: its names over
time, inventory status changes (NetBox status, not power state), cluster, site, serial number and
when and by whom it was deleted. It is filled as changes happen, and `migrate` records the changes
still in NetBox's changelog (with `backfill_on_migrate`). To record them without a migrate:

```shell
python manage.py import_ip_history --assets [--dry-run]
```

Names taken from the current inventory are shown only to users who may view that device or VM.

An asset's page shows its historical identity, placement, identifiers, name history and inventory status
history, and *Associated IP addresses*: the addresses recorded for this very device or VM (by its NetBox
identity, never by name), with the same evidence and presence as the [recovery lookup](recovery-lookup.md)
and a link to it. A renamed or deleted asset keeps its addresses, and another asset with the same host name
never appears. Imported records name owners only by text, so they are not listed here; the recovery lookup
finds them by name or identifier. More than 50 addresses: the first 50 are listed and the page says so.

## REST API

| Endpoint | Description |
|----------|-------------|
| `GET /api/plugins/ip-history/timeline/?ip=192.0.2.10[&vrf=Global&date_from=2026-01-01&owner=...]` | Merged timeline for one address; each entry's `kind` says whether `id` is an event or an ObjectChange |
| `GET /api/plugins/ip-history/compare/?ip=192.0.2.10` | Latest state per source |
| `/api/plugins/ip-history/events/` | Historical events (read, tag, delete) |
| `/api/plugins/ip-history/import-jobs/` | Import jobs (read, tag, delete) |
| `/api/plugins/ip-history/sources/` | Import sources (full CRUD) |
| `/api/plugins/ip-history/assets/` | Asset records (read only) |
| `GET /api/plugins/ip-history/recovery/?q=&at=&vrf_id=` | Recovery lookup, see [recovery-lookup.md](recovery-lookup.md) |

Events are immutable: the API can read, tag and delete them, never change their recorded content.
