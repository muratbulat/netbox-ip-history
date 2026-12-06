# Investigation and recovery lookup

## Investigation

The Timeline for one address shows a one-line **Investigation** summary above the results; *Details*
opens its panels. The *IP History* tab of every NetBox IP address shows the same panels (*Current
ownership*, *Conflicts and hints*, *Owner at a specific date*, *Data completeness*, *Previous and current
owners*, *Ownership periods*) around the address's timeline:

- the current owner and whether the IP address still exists in NetBox;
- every historical owner, with former names (aliases) and whether it still exists;
- how often the address passed to another owner (reuse);
- the assignment periods, each with its end reason and confidence. A start or end marked "at or before"
  is bounded by evidence, not known exactly;
- conflicts and hints (see below), deletion evidence and data completeness.

*Owner at a specific date* answers who held the address at a date and time. When the evidence does not identify one owner,
every candidate is listed with its evidence; missing evidence is reported as unknown.

![Investigation](assets/screenshots/investigation.png)

### Conflicts and hints

| Indicator | Meaning |
|---|---|
| Conflict: several current addresses | More than one NetBox IP address with this address exists in the same VRF. |
| Conflict: historical overlap | Two sources record different owners for the same time. |
| Conflict: unknown state | The owner of an open period no longer exists (or is not visible) and no release was recorded. |
| Conflict: stale assignment | History ends with an assignment, but no assigned IP address is visible in NetBox now. |
| Hint: previous owner present | A previous owner still exists in NetBox; verify that it no longer uses the address. |

These are indicators for a person to check, not automatic corrections.

## Recovery lookup

The Timeline search has two modes, **Timeline** (default) and **Recovery lookup**
(`/plugins/ip-history/timeline/?mode=recovery&q=...`). The recovery lookup takes one value and an optional
date and time (`at`), and works in both directions.

### IP address → assets

Enter an IPv4 or IPv6 address. The result lists every recorded owner of the address, per VRF (the VRF links
narrow it to one VRF): the VM or device name as recorded, former names, cluster, ownership period, inventory
status (present, or deleted with when and by whom) and the evidence class.

With a date and time, the row that held the address at that moment is marked *Held at that time* and shows
the name the asset had then. Without a date the lookup lists all known owners; it never means "now".

![IP to asset](assets/screenshots/recovery-ip.png)

### Asset → IP addresses

Enter a current or former VM or device name, a host name or FQDN, a MAC address, or a recorded identifier
(serial number, or a custom-field identifier such as a VM UUID, see [configuration.md](configuration.md)).
The result lists every address the asset held, with periods and VRF. Two assets with the same name stay
separate rows. The details row shows every known name with its evidence, the identifiers, interfaces, MAC
addresses, site and tenant, each with a copy button.

![Asset to IP](assets/screenshots/recovery-asset.png)

### Evidence classes

| Class | Meaning |
|---|---|
| Confirmed | The ownership period starts with an exact event recorded when the change was made (or supplied by an import with strong provenance). |
| Observed | The period starts with an inventory observation: NetBox showed this owner at the observation time, not when it began. |
| Inferred | The owner is derived from weaker evidence, for example an imported record with a host name only, or a boundary known only as "at or before". |
| Ambiguous | Several owners overlap, or the evidence at the requested time names more than one candidate. Every candidate is listed. |
| Unknown | No owner is recorded for the period. |

Confidence (strong, weak, low) is shown next to the class.

### What the lookup does not do

- It reports recorded history only. It does not know whether a backup of an asset exists, and does not
  contact hypervisors or backup systems.
- NetBox inventory status (for example *active* or *offline*) is what NetBox recorded, not the power state of
  a virtual machine.
- Values the user may not view are never shown, matched or counted (see [permissions.md](permissions.md)).
- Search syntax such as `field:value`, quotes or a leading `-` belongs to the timeline mode and is rejected,
  never reinterpreted. Searches shorter than two characters match names exactly.

## Three investigations

**An address used by several machines.** Search the address in Timeline mode and open the investigation details:
it shows the current owner, the previous owners with their periods and the reuse count. Use *Owner at*, or
the recovery lookup with a date, to see who held it at the time of an incident.

**A machine renamed and then deleted.** Search any of its names (or its MAC address or UUID) in the
recovery lookup. The asset row keeps every name, the identifiers, the interfaces and every address it held,
with the deletion time and user. **IP History → Assets** shows the same record.

![Deleted asset](assets/screenshots/historical-asset.png)

**Restoring a server from backup when only its old IP address is known.** Search the address in the
recovery lookup with the date of the backup. The row marked *Held at that time* gives the VM or device
name as it was then (copy it with the button next to it), which is the name to look for in the backup
system. Confirm the result there: the plugin does not verify backups.

## REST API

The same data is available read-only from the REST API:

| Endpoint | Description |
|---|---|
| `GET /api/plugins/ip-history/recovery/?q=&at=&vrf_id=` | Recovery lookup (both directions) |
| `GET /api/plugins/ip-history/ownership/?ip=&at=&vrf_id=` | Investigation data for one address |
| `GET /api/plugins/ip-history/asset-lookup/?q=&at=` | Addresses held by an asset |
| `GET /api/plugins/ip-history/assets/` | Asset records (read only) |
