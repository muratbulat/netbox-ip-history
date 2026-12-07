# Repairing recorded NetBox history

Recorded IP history is never rewritten by normal operation: live capture, `migrate`, `import_ip_history
--native`, imports and inventory observations only add events. Events recorded by older plugin versions can
still hold wrong or missing values, because versions up to 1.1.1 resolved names "as of now" when they
recorded changes after the fact (a renamed VM got its new name, a deleted VM got none) and did not store
asset identity. `repair_ip_history` is the only way to correct them. It is explicit, reviewable and
reversible.

## What it can and cannot do

- It re-derives each NetBox-recorded event from the NetBox change log as of the change time, so it can only
  repair events whose `ObjectChange` still exists (`CHANGELOG_RETENTION`). Others are counted as
  *unrecoverable* and left unchanged.
- It changes only owner and interface names, owner type, device / VM name, event type, MAC address, cluster
  and the identity columns (asset ids, identifiers, evidence, provenance). It never changes timestamps,
  addresses, VRFs, sources, fingerprints, raw payloads, DNS names, tenants, statuses, descriptions or
  hostnames, and never invents a value.
- It adds the missing *Moved to another address* row of an address change recorded only at the new address.
  The move is proven by the IP change; owner names are added to it only with change-log evidence.
- It adds the previous owner's release (*Unassigned*, `netbox-oc-<id>-prev`) of a reassignment recorded only for
  the new owner, when the change log proves the previous owner and no event records it at that address. It is
  never added from the current inventory alone.
- Events recorded live (at the time of the change) are never overwritten; only their blank fields are filled.
- When only the event type differs from the derivation and the row already names the derived owner and interface,
  the blank identity fields are filled (`supported_enrichment`) and the stored event type is kept; the manifest
  lists it under `evidence.dropped`.

Each planned change is classified:

| Classification | Meaning | Applied |
|---|---|---|
| `confirmed_correction` | A value recorded after the fact differs from the change log as of the change, and the stored value is a later or current name of the asset (or blank). | yes (default) |
| `supported_enrichment` | A blank field gets a value backed by recorded or change-log evidence. | yes (default) |
| `already_correct` | Nothing to change. | counted |
| `ambiguous` | The derivation conflicts with the stored value without that evidence. | never |
| `insufficient_evidence` | Only current-inventory or no evidence. | never |
| `unrecoverable` | The change-log entry no longer exists. | counted |

## Procedure

Take a database backup first, and run the dry run on a copy of production if you can.

1. **Dry run.** It runs in a read-only transaction and writes nothing to the database:

   ```shell
   python manage.py repair_ip_history --manifest /path/repair.json
   ```

   It prints counts per classification and per field, samples, and the manifest's SHA-256. The manifest
   file is created readable by its owner only (mode 0600): it holds inventory names and identifiers.
2. **Review** the manifest (`totals`, then `before` / `after` / `evidence` of the corrections). Do not edit
   it: any change alters the hash. Take the hash from the dry run's output, not from the file. A manifest
   applies only to the database it was planned on (same database name, host and port). A departure row is
   created only if it matches its change exactly (change time, previous address, change id); otherwise it is
   recorded as a conflict. A departure row a repair created and someone deleted afterwards is not offered
   again unless that repair run is rolled back.
3. **Apply** with the printed hash (optionally one class at a time):

   ```shell
   python manage.py repair_ip_history --apply --manifest /path/repair.json --sha256 <hash> \
       [--classes supported_enrichment]
   ```

   Every change is recorded with its previous value (`HistoryRepairRun`, `HistoryRepairChange`). An event that
   changed since the dry run is skipped as a conflict. If the run stops, run the same command again; it
   resumes.
4. **Verify**: `python manage.py repair_ip_history --list`; a new dry run shows the applied events as
   `already_correct`; check the timelines of renamed and deleted assets.
5. **Roll back** if needed:

   ```shell
   python manage.py repair_ip_history --rollback <run id>
   ```

   It restores the previous values and removes added rows. Events edited after the repair are reported as
   conflicts and left alone. Running it again does nothing.

## Limits

- Events recorded live by 1.1.1 and later overwritten by a 1.1.1 re-record (`--native`) look live and are not
  corrected: nothing records that the overwrite happened.
- An event type that differs only because the current version classifies more precisely (for example a
  reassignment between same-named assets), with no name evidence, is reported as `ambiguous`.
- Only one `--apply` or `--rollback` runs at a time per database (a PostgreSQL advisory lock); a second one
  stops before writing anything with "Another repair apply or rollback is running". Run it again when the
  first has finished.
