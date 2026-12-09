# Changelog

All notable changes to this project are documented here.

## [Unreleased]

## [1.3.2] - 2026-12-09

Turkish localization review. No migrations, and no changes to models, stored records, search semantics, the REST
API, permissions or settings. The English interface is unchanged. Upgrading from 1.3.1 needs only the package
update and a restart.

### Changed
- Every entry of the Turkish catalog (492 in total) was reviewed against its UI context: 187 existing translations
  were corrected, and an independent second review was resolved in full. Turkish now follows NetBox's own
  terminology and the new glossary, [docs/localization/tr-glossary.md](docs/localization/tr-glossary.md): for
  example *IP Geçmişi* (Timeline), *Değişiklik Kayıtları* (Events), *Cihazlar ve VM'ler* (Assets),
  *IP kullanım dönemi* (Ownership period) and *Geçmiş IP/cihaz sorgulama* (Recovery lookup).
- Translations never claim more certainty than the history supports: *at or before* is *en geç*, and confirmed,
  observed, inferred, ambiguous and uncertain evidence each have their own label.

### Fixed
- 43 Turkish labels were shown with the translation of NetBox core or of another installed plugin, because Django
  prefers the catalogs of apps listed earlier (for example *Assignment* shown as *Ödev*, *Jobs* as *Meslekler*,
  *Owner* as *Sahibi*; NetBox 4.7.7 adds *Object ID*). These strings now carry a message context (`pgettext`), so the plugin's own translation is
  used. Detail-panel labels that NetBox derived from field names are now explicit.
- Strings that could not be translated: the *NetBox (native)* and *NetBox changelog export* source types, the
  capability names on *Supported Formats* and the owner type on the event page (14 strings in total).
- The VRF label *Global* stays *Global* in Turkish, matching the literal accepted by the VRF filter and by
  `vrf:global`.

### Tests
- Every Turkish entry is checked for its placeholders and HTML, for fuzzy or missing translations, and for being
  overridden by NetBox core. The evidence labels are checked to stay distinct.
- The NetBox compatibility matrix now tests v4.7.7 and v4.7.6, and the upgrade from the released v1.3.1.

Known limitations of NetBox core's own Turkish translation, which this plugin cannot change, are listed in
[docs/localization/netbox-core-limitations.md](docs/localization/netbox-core-limitations.md).

## [1.3.1] - 2026-12-07

### Fixed
- Devices and virtual machines changed or deleted before the plugin was installed, or before the upgrade to 1.2.0
  that added asset records, had no asset record: only later changes were captured, and the change-log backfill
  ran only by hand (`import_ip_history --assets`). A deleted machine that never held an address could not be
  found at all, and one whose address events were recorded by an older version without an owner could not be
  found either. `migrate` now also records asset records from every retained Device/VirtualMachine change
  (with `backfill_on_migrate`, as for IP changes). It is idempotent: a replay changes no row, and an older change
  never replaces a value captured later. Addresses stored without an owner by 1.1.1 or earlier are still
  corrected only by the reviewed `repair_ip_history` (see [docs/REPAIR.md](docs/REPAIR.md)).
- `repair_ip_history` left a legacy event entirely untouched when only its event type differed from the change
  log, even though it already named the derived owner: the owner identity stayed blank, so the asset was not
  linked to that address. It now fills the blank identity fields of such an event and keeps the stored event type.
- A reassignment from one owner's interface to another's was recorded only for the new owner. When the previous
  owner's assignment was older than the change log, nothing recorded that it held the address, so a deleted
  machine whose address was reassigned before its deletion was not linked to that address. `repair_ip_history` now
  plans the previous owner's release (`unassigned` at the change time, fingerprint `netbox-oc-<id>-prev`), but
  only where the change log proves the previous owner and no event records it at that address. In the ownership
  periods, a release and a takeover by another owner in the same change end the earlier period as `reassigned`.

## [1.3.0] - 2026-12-07

Native NetBox user interface, and an identity-scoped address list for historical assets. No migrations, and no
changes to models, stored records, parsers, search semantics, the REST API, permissions or settings. URLs and
bookmarks are unchanged. Upgrading from 1.2.0 needs only the package update and a restart. See
[docs/ui-architecture.md](docs/ui-architecture.md).

### Changed
- Tables on the Timeline, the recovery lookup, the IP address *IP History* tab, Source Comparison, the import
  preview, Supported Formats and the asset page are NetBox tables (`BaseTable` rendered with NetBox's
  `inc/table.html`). They are no longer hand-written HTML.
- The IP address *IP History* tab and the asset page are built from NetBox layouts and panels (`netbox.ui`):
  - IP address tab: *Current ownership*, *Conflicts and hints*, *Owner at a specific date*, *Data
    completeness*, *Timeline*, *Previous and current owners* and *Ownership periods*.
  - Asset page: *Historical identity*, *Placement*, *Identifiers*, *Name history*, *Inventory status
    history* and the new *Associated IP addresses*.
- **Events** uses NetBox's own list template and quick search (same `q` and query language), with the
  syntax help behind a *Search syntax* button. The plugin's copy of NetBox's list markup is gone.
- **Timeline:**
  - The results stay directly under the search form.
  - The investigation is a one-line summary whose panels open on request.
  - Structured filters and the VRF scope are removable filter badges in NetBox's markup.
  - Export is NetBox's *Export* dropdown (CSV, JSON).
  - An invalid query is reported as on the Events list: NetBox's error message, and the reason in the empty
    results table.
- The *Timeline* panel of the IP address tab names the VRF its history is scoped to.
- The change-log part of a timeline is matched with one comparison per side of a change, whatever the number
  of addresses (on a synthetic 1,000,000-row change log: 1.05 s for 1 or 50 addresses; before, 1.96 s for one
  and one more condition group per address). Tied change-log entries are ordered by ID.
- The import rollback confirmation escapes its translated prompt for JavaScript.
- The menu has three groups: *Investigation* (Timeline, Source Comparison), *History* (Events, Assets) and
  *Import*.
- State badges (evidence, confidence, presence, deletion, support level) are outline badges with at least
  4.5:1 text contrast in light and dark mode. Event-type badges keep their NetBox colours.
- All new text is translatable; the Turkish translation is complete.

### Added
- *Associated IP addresses* on the asset page: the addresses the asset held, found by its persistent identity
  (source, object type and object ID), never by name. Renamed and deleted assets keep their addresses;
  assets that share or reuse a host name never borrow each other's; imported records, which carry no NetBox
  object identity, are not attributed to an asset. Rows have the same evidence, confidence and presence as
  the recovery lookup and use only the user's restricted history (`services.recovery.asset_addresses`).
- `services.timeline.get_timelines()`: the timelines of several addresses read together (the same entries as
  `get_timeline()` per address): one query per kind of record, and change-log entries not yet stored as events
  are resolved in one batch. The asset page uses it instead of one timeline read per address.
- CI tests the upgrade from both v1.1.1 and the current release v1.2.0.
- `tools/ui/check_ui.py`: a Playwright browser check on demonstration data. It covers 4 viewports, English
  and Turkish, light and dark mode, and an administrator and a restricted user.

### Removed
- `inc/table_controls.html` and the copied list content block, together with the hash test that guarded them.
- `ipaddress_history.html`, `inc/timeline_table.html`, the three asset panel templates and the unused
  `inc/asset_lookup.html`.

## [1.2.0] - 2026-12-05

Highlights: persistent asset history, an Investigation card, a bidirectional recovery lookup (IP address
↔ asset, optionally at a point in time), a unified free-text search, inventory observations and a reviewed
history repair for records written by 1.1.1 and earlier. Upgrading runs migrations 0013–0015; read
*Upgrading* below and [docs/installation.md](docs/installation.md#upgrading).

### Added
- Fictional demonstration data (`tools/demo/demo_data.py`) and a screenshot gallery (`docs/screenshots.md`);
  the README and the documentation under `docs/` were reorganised (installation, configuration, user guide,
  recovery lookup, history import, permissions, historical data integrity, compatibility).
- Unified search on the Timeline: one search box with *Timeline* and *Recovery lookup* modes, the
  structured filters in a collapsed *Filters* panel (active filter count, *Reset filters* separate from
  *Clear*), a one-line summary instead of the statistics cards and a compact Investigation card. The
  event list uses the same search bar. Native NetBox components only; one small plugin script switches
  the placeholder and the recovery date field (the page works without it).
- Bidirectional recovery lookup: an IPv4 or IPv6 address lists every recorded owner per VRF (optionally
  at a date and time, with the name the asset had then); a VM or device name, former name, host name,
  FQDN, MAC address, serial or UUID lists the addresses the asset held. One results table with copy
  buttons, inventory status, deletion evidence and evidence class (confirmed, observed, inferred,
  ambiguous, unknown). Read-only API endpoint `recovery/`.
- Free text search on the IP History event list and the events API (`q`): all words must match,
  "quoted phrases", `-word` exclusions, exact / partial / CIDR address matching for IPv4 and IPv6,
  `field:value` for an allowlist of recorded fields (`vrf:`, `tenant:`, `event:`, `source:`,
  `user:`, ...) and `after:` / `before:` dates. Invalid queries show an error (HTTP 400 in the API).
  It searches recorded values only, respects object permissions and does not depend on
  `enable_global_search`. See README, *Free text search*.
- Free text search on the Timeline (`q`, same syntax as the event list): searches every address
  without requiring an IP, combined with the structured filters, paginated, with streamed CSV and
  JSON exports. A search reports NetBox changelog entries not yet recorded as IP history (run
  `import_ip_history --native`).
- Turkish translation of the plugin interface.
- VRF identity end to end: the IP address button and tab, the Timeline, Compare and the timeline and
  compare API endpoints accept `vrf_id`, so VRFs that share a name are no longer mixed. An active VRF
  scope is shown on the Timeline with a link to remove it. The `vrf` name parameter keeps working.
- Timeline badges for events whose VRF name several NetBox VRFs share, and for undated events (the
  source gave no change time); undated events no longer set the first/last seen dates.
- Compare shows each source's latest event type and whether the address exists in NetBox now.
- Schema for historical asset identity (migration 0015, additive and reversible): original
  assigned-object and owner ids, cluster, evidence and name provenance, configured identifiers, the
  other address of an address change, and new event types for address moves and inventory
  observations; `HistoricalAsset` and repair audit tables. New setting `identity_custom_fields`.
- Names as of the change time: NetBox changes recorded after the fact (backfill, `--native`, live
  timeline entries not yet recorded) take device/VM, interface, cluster and MAC from the changelog as
  of the change, so renamed or deleted assets keep their names. New events store the original
  owner and interface ids, cluster, MAC, configured identifiers and name provenance.
- Address edits A→B are recorded under both addresses (*Moved to another address* on A with the
  previous owner, *Moved from another address* on B).
- **IP History → Assets**: a durable record of NetBox devices and VMs (names over time, inventory
  status history, cluster, site, serial, deletion time and user), captured live and backfilled with
  `import_ip_history --assets`. Read-only.
- Imports accept asset identity columns (`device_name`, `virtual_machine_name`, `owner_type`,
  `cluster_name`, `owner_external_id`, `owner_id`); they are not part of duplicate detection. NetBox
  changelog exports resolve owner names from the interface, device and VM changes in the same file.
- Values read from the current inventory (live timeline entries, inventory observations, events
  backfilled without change-log evidence, current details of assets that still exist) are shown only to
  users who may view that device, VM, interface or cluster; they are not indexed for global search.
  Asset *deleted by* requires `core.view_objectchange`. Sorting by such a column (API `?ordering=`, UI
  column sort) orders by the value the user sees, so the order does not reveal a hidden value.
- Inventory observations (`observe_ip_inventory`, optional system job via `observation_interval`):
  an *Observed in inventory* event records the current state of addresses whose state differs from
  their last recorded event, including changes NetBox never logged. Coverage indicators report
  tracking, change-log retention, pending changes, undated events and observations per address.
- `repair_ip_history`: explicit, reviewable and reversible repair of NetBox-recorded events from the
  change log (read-only dry run with a hashed manifest, apply with audit trail and resume, rollback).
  One apply or rollback runs at a time per database. See `docs/REPAIR.md`.
- Ownership investigation: assignment periods per address (start and end with "at or before" markers,
  end reason, confidence), owners with aliases, reuse count, point-in-time owner (one owner, all
  candidates with evidence, unassigned or unknown, with the owner's name at that time), conflicts and
  hints (a previous owner still present is a hint, never a conflict). Read-only API endpoints
  `ownership/` and `asset-lookup/`, read-only `assets/`.
- Investigation card on the Timeline (IP mode) and the IP History tab: current owner, owners, reuse,
  conflicts and hints, periods, inventory existence, deletion evidence, data completeness, and a
  point-in-time lookup. Recovery lookup on the Timeline (`?asset=`, optional `at=`): addresses an asset
  held by old or current name or identifier, with copy buttons; it states that the plugin does not know
  whether a backup exists.

### Changed
- The events `q` parameter now uses the free text syntax: `10.0.0.1/24` means the whole network,
  and integer-encoded addresses are no longer recognized there (use the `ip_address` filter).
- One compact search bar (shared by the event list and the Timeline) replaces the event list's
  separate search card and quick search box; the syntax help is behind a help icon.
- The timeline moved to `/plugins/ip-history/timeline/`; the plugin root redirects there (query
  string kept), so existing links still work.
- Recorded IP history is immutable: recording NetBox changes again (live signal, backfill on migrate,
  `import_ip_history --native`) never replaces stored names, owners, interfaces, tenants, statuses or
  timestamps, so renaming or deleting an asset no longer rewrites or erases its past events. This
  replaces the 1.1.1 behaviour of refreshing recorded rows.
- `import_ip_history --native` records only changelog entries not yet recorded, and `--dry-run`
  reports that pending count.
- NetBox events keep the asset name, the IP's DNS name and an OS hostname apart: `hostname` is no
  longer filled from the DNS name, the owner is never a DNS name, and `device_name` /
  `virtual_machine_name` are filled. `host:` / `hostname:` searches also match owner, device and VM
  names.
- An unassignment records the previous owner; an assignment change in the same save as a status
  change is recorded as the ownership change (the new status is kept).
- Moves between distinct assets with equal names are recorded as reassignments or owner changes, not
  plain updates.

### Upgrading
- With `backfill_on_migrate` (default `True`), `migrate` records pending NetBox changes with names
  resolved from the changelog as of each change. On instances with a large changelog this takes
  longer than before; set it to `False` and run `import_ip_history --native` later if needed.
- Supported NetBox versions are now 4.7.x only (`max_version = "4.7.99"`); NetBox 4.8 refuses to load
  this release.
- The fingerprint data migrations (0009, 0010) use a PostgreSQL temporary table. The database role
  needs the `TEMPORARY` privilege, which PostgreSQL grants to `PUBLIC` by default; if it was revoked
  the migration fails without applying anything.
- After upgrading, run `python manage.py reindex netbox_ip_history` (with `enable_global_search` on) so the
  search cache no longer holds current-inventory values of stored events.
- After toggling `enable_global_search`, run `python manage.py reindex` so the search cache matches
  the setting. Native NetBox search keeps working either way.
- New migrations 0013 (fingerprint v4) and 0014 (VRF identity) run in that order. 0013 recomputes the
  fingerprints of all imported events, including legacy NetBox-export sources, with bounded memory.
  It removes only exact duplicates (same import job, identical stored content, no tags or journal
  entries); every other colliding event is kept with a distinct fingerprint and the counts are logged.
  0014 is non-atomic and batched; it links existing native events to a VRF only when the match is
  unambiguous and never rewrites recorded text. Both are reversible.

### Fixed
- The *Timeline* menu item is no longer highlighted on every IP History page (NetBox highlights a
  menu item whose URL occurs in the current URL, and the timeline lived at the plugin root).
- Re-importing a file no longer creates duplicates after the source was renamed, and legacy
  NetBox-export events no longer keep outdated fingerprints: fingerprints use the source's internal
  id instead of its slug and also cover prefix length, source scope, tenant and site.
- VRFs with the same name no longer share one IP history: native events record the VRF itself and its
  RD; the IP History tab matches by VRF, then RD, then a unique exact name, and flags events whose
  VRF name is ambiguous (`vrf_ambiguous` in the API). VRF filters match exactly instead of by
  substring, and a `vrf_id` filter was added.
- Recording a native change again (backfill, repeated capture) no longer overwrites the stored VRF,
  VRF name or RD with the VRF's current values.
- Overlapping imports into the same source no longer fail: they are serialized per source and the
  overlap is counted as duplicates.
- With `enable_global_search = False`, NetBox's own global search no longer fails with
  `AttributeError` when the search cache still holds IP history rows (also rows written later by
  workers still running with the old setting). Plugin results stay hidden and the stale rows are
  purged; plugin search indexes are registered only when the setting is on.

### Performance
- Upgrade migrations 0009/0010 recompute fingerprints with bounded memory (about 20 MiB instead of
  about 1.4 GiB for 200k events) and identical results.

### Security
- Values that only reflect the current inventory are redacted for users who may not view the related
  device, VM, interface or cluster, are not written to the global search cache, and sorting by a redacted
  column orders by the value the user sees.
- The recovery lookup and the Investigation never show, match or count events, assets or VRFs the user may
  not view; a hidden VRF behaves exactly like one that does not exist.
- The API can read, tag and delete events but never change their recorded content; asset records are
  read-only.

### CI
- CI tests the two latest stable NetBox releases (v4.7.6 on Python 3.14 and v4.7.5 on Python 3.12) with
  a fresh install, the upgrade from 1.1.1, migration checks and the full test suite. PyPI publishing
  requires both to pass; release verification checks the exact package contents (including static files).
  Workflow actions are pinned to commit SHAs; runs of superseded commits are cancelled.

### Known limitations
- Results are only as complete as the recorded history: changes NetBox never logged (for example from
  `nbshell`) appear only through inventory observations, stamped with the observation time.
- Imported records that name a VRF only by name are listed separately from the NetBox VRF of the same
  name in the recovery lookup's VRF links.
- NetBox export templates render model fields directly and do not apply the plugin's redaction; grant
  them only to users who may view the related inventory.
- Only NetBox v4.7.5 and v4.7.6 are tested in CI; other 4.7.x releases are inside the declared range but
  untested. NetBox 4.8 is not supported yet.
- The plugin does not contact hypervisors or backup systems and does not verify that a backup exists.

## [1.1.1] - 2026-11-11

### Upgrading
- No migrations. To fill in the tenant of native events recorded by 1.1.0, run
  `python manage.py import_ip_history --native` once.

### Security
- Deleting an import job (single, bulk or through the API) now requires permission to delete
  every event it would delete, as rolling the job back already did. Previously the cascade
  bypassed object-level delete constraints on events.
- The *Source record* (`raw_data`) of native events, a copy of NetBox's change data, is now
  hidden in the UI and returned as `null` by the API for users without
  `core.view_objectchange`.

### Fixed
- Native events record the IP address's tenant name; 1.1.0 left it empty because NetBox's
  changelog stores the tenant's ID. Tenants deleted since are named from their changelog.
- With `enable_global_search` off, search cache entries left from when it was on are removed,
  so NetBox's global search page no longer fails when one of them matches.

## [1.1.0] - 2026-10-30

### Upgrading
- Run `manage.py migrate`: migrations `0009`–`0012` recompute import fingerprints, flag undated
  events, map legacy source types and add the date-order setting. Existing imports keep
  matching their files after the upgrade, so re-importing them does not duplicate events.

### Added
- `migrate` records ipaddress `ObjectChange` rows that aren't yet history events (e.g. history
  from before installation) and indexes them for global search, so no manual `reindex` is
  needed. Already-recorded changes are skipped; disable with `backfill_on_migrate: False`.

### Fixed
- Import duplicate detection now also compares VRF, route distinguisher, MAC address, status
  and DNS name, so the same row in two VRFs is no longer dropped as a duplicate. Migration
  `0009` recomputes the fingerprints of already-imported events (versioned algorithm v2), so
  re-importing an old file still matches what it imported; native events are untouched.
- Re-importing a file with undated rows (e.g. any Infoblox export) no longer creates new
  events each time. Such rows are flagged as *undated* events and identified without their
  import-time timestamp, and Infoblox record IDs no longer contain CSV line numbers.
  Migration `0010` flags existing undated events and recomputes their fingerprints (v3).
- Importing a file that was already imported into the same source (same SHA-256) now warns,
  in the UI and in the job summary.
- The *IP History* tab of an IP address only shows events of that address in its own VRF
  (exact match), not the same address in the global table or other VRFs; the header button
  and the tab's filter link carry the VRF to the full timeline.
- Import sources reject unknown timezones (previously a typo silently shifted every imported
  timestamp to the server timezone) and field mappings that aren't an object of known field
  names to column names, in the UI and the API. A source saved with an invalid mapping by an
  earlier version now fails its import with an error instead of a server error, and a failed
  background import no longer leaves its import job pending.
- Background imports record the uploaded file's SHA-256 on the import job (it was left empty).
- Import sources left by pre-1.0 versions are migrated (`0011`): `generic_sql` becomes
  `other`, and `netbox`-typed sources other than the native one become *NetBox changelog
  export* (they were hidden from the import form and treated as native history). The `netbox`
  source type and slug are now reserved for NetBox's own history, and the native source is
  looked up by both.
- Object-level permissions are enforced for imports and rollbacks: an import is rolled back
  if any created event falls outside the user's *add* constraints (also for background
  imports), and a rollback is refused if any event of the job falls outside the user's
  *delete* constraints. Previously both acted on every event regardless of constraints.
- The REST timeline endpoint accepts the same filters as the UI: `date_from`, `date_to`
  (YYYY-MM-DD; invalid dates return 400), `owner` and `username`, all documented in the OpenAPI
  schema. Each entry has a `kind` (`event` or `objectchange`) telling which object its `id`
  refers to.
- Imported prefix lengths are validated per address family (a `64` on an IPv4 address is no
  longer stored) and IPv4 dotted netmasks such as `255.255.255.0` are accepted.
- New per-source *date order* setting (`date_order`: `dmy`, the default and previous
  behaviour, or `mdy`) for slash-separated dates, so US-style exports (`03/04/2025` = March 4)
  are no longer silently read day-first. Migration `0012` adds it.
- The import form and `import_ip_history --delimiter` accept `tab` (or `\t`) for
  tab-separated files; the single-character field previously couldn't express a TAB.

### Security
- Timeline CSV exports prefix values starting with `=`, `+`, `-`, `@`, tab or carriage return
  with `'`, so imported data cannot inject spreadsheet formulas. JSON exports are unchanged.

## [1.0.0] - 2026-10-26

Re-engineered on NetBox's native plugin APIs. **Requires NetBox 4.7.0+ and Python 3.12+.**

### Upgrading from 0.3.x
- Run `manage.py migrate`. Migrations `0001`–`0007` are squashed (existing installs skip
  them); `0008` adds the NetBox model features and repairs data: dry-run import jobs
  left behind by earlier versions are deleted, native events are detached from their
  synthetic import job, and the global VRF is stored as an empty name.
- Optionally run `manage.py import_ip_history --native` to re-record native events with
  the improved owner/interface resolution.
- `sync_netbox_ip_history` is replaced by `import_ip_history --native`;
  `generate_sample_data` was removed.
- URLs changed: the timeline lives at `/plugins/ip-history/`, events, sources and import
  jobs have standard NetBox list/detail pages, and the REST API exposes `sources/`,
  `import-jobs/`, `events/`, `timeline/` and `compare/`.
- `ImportSource.support_level/capabilities/inspection/authority` and `ImportJob.dry_run`
  were removed; support data comes from the importer registry.

### Added
- `ImportSource`, `ImportJob` and `HistoricalIPEvent` are `NetBoxModel`s: tags, custom
  fields, change logging, journaling, bookmarks, export templates and event rules.
- Standard list, detail, edit, delete, bulk edit/delete and changelog views with NetBox
  tables, filter forms and `q` search; global search indexes.
- REST API `timeline/` and `compare/` endpoints (`?ip=`), permission-checked and
  restricted to objects the caller may view.
- Background imports through NetBox's job system (`ImportHistoryJobRunner`); large
  uploads are queued automatically.
- Infoblox NIOS CSV and NetBox changelog (`/api/core/object-changes/`) importers; flat XML
  exports for generic sources.
- Composite indexes for timeline queries: `(ip_address, vrf_name, timestamp)` and
  `(source, timestamp)`.

### Changed
- All views and API endpoints are default-closed: every workflow page requires a model
  permission and querysets honour object-level permissions.
- Vendor sources without a format-specific parser share one data-driven profile table
  and are labelled "generic" in the support matrix.
- The Django-optional fallback code paths were removed; the plugin targets NetBox only.

### Fixed
- Timeline `vrf=Global` filter excluded native events (stored as `"Global"`).
- Dry runs persisted `ImportJob` rows on every preview.
- Non-canonical IPv6 queries missed stored events, and invalid IP input could raise a
  database error.
- Timeline rendering issued several queries per native event; lookups are now batched
  into a constant number of queries.
- A cached native `ImportSource` that was deleted broke every subsequent IP change.
- Recording a native event no longer creates a change-log entry of its own.
- Bulk-imported events were missing from NetBox global search.
- Over-long source values no longer abort an import.
- XML input with DOCTYPE/ENTITY declarations is rejected (XXE / entity expansion).

## 0.x

Pre-1.0 releases are no longer available on PyPI. Installations of 0.3.x upgrade to
1.0.0 directly; see *Upgrading from 0.3.x* above.
