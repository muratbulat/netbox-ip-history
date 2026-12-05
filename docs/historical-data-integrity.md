# Historical data integrity

The plugin records facts and keeps them. This page explains what a recorded event means, where
history can be incomplete, and how older records are repaired.

## Recorded events are not rewritten

- Events are written once. Renaming or deleting a device, VM, interface, tenant or VRF later does not change
  the names stored with past events. The API can read, tag and delete events but not change their content.
- Imported events keep the original source record. Every import is an import job with a file hash and can be
  rolled back as a whole.
- Migrations never rewrite historical event content.

## Kinds of evidence

| Evidence | Meaning |
|---|---|
| Confirmed historical fact | Recorded when the change was made in NetBox (or taken from NetBox's change log as of that change), or supplied by an imported source with its timestamp. |
| Observed inventory | What NetBox showed at an observation time (`observe_ip_inventory`). It proves the state at that time only, never an earlier date. |
| Inferred | Derived from weaker evidence: an imported record with only a host name, a name taken from the current inventory, or a boundary known only as "at or before". |
| Unknown | No owner is recorded. The plugin reports it as unknown instead of guessing. |

The [recovery lookup](recovery-lookup.md) shows these as evidence classes on every result row.

NetBox inventory status (for example *active*, *offline* or *decommissioning*) is what was set in NetBox. It
is not the power state of a virtual machine reported by a hypervisor.

## Completeness

NetBox writes change-log entries only for changes made through the UI, the REST API, scripts and
jobs; changes made from `nbshell`, management commands or `QuerySet.update()` leave no trace, and
NetBox deletes change-log entries after `CHANGELOG_RETENTION` days. An inventory observation records
what NetBox shows *now* for every IP address whose state differs from its last recorded event, as an
*Observed in inventory* event stamped with the observation time (never an earlier date):

```shell
python manage.py observe_ip_inventory [--dry-run] [--batch-size 1000]
```

Set `observation_interval` (minutes, default `0` = off) to run it as a NetBox system job; restart the
RQ workers after changing it. Keep `CHANGELOG_RETENTION` longer than the backfill and observation
intervals (or `0`) so that no change ages out before it is recorded. Each IP's history reports how
complete it is: whether tracking is off, whether older change-log entries have been purged, pending
unrecorded changes, undated events and whether the address was ever observed. Observation never
changes existing events and never treats NetBox status as a VM's power state.

## Repairing history recorded by older versions

Versions up to 1.1.1 recorded changes made before installation (or while tracking was off) with today's
names. `python manage.py repair_ip_history` corrects them from the change log with a reviewed manifest, an
audit trail and rollback. It never runs automatically, during installation or during a migration. See
[REPAIR.md](REPAIR.md).
