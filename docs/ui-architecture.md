# UI architecture

How the plugin's pages are built, which NetBox components they use and why the remaining custom pieces exist.
This is the reference for any change to templates, tables, panels or navigation. It was written for 1.3.0, the
release that moved the UI onto NetBox's own components; the comparative audit that drove it is at the end.

## Principles

1. **NetBox components first.** Generic views (`ObjectListView`, `ObjectView`, `ObjectEditView`, …), registered
   with `register_model_view` and routed with `get_model_urls`; declarative layouts and panels (`netbox.ui`);
   NetBox tables rendered with NetBox's `inc/table.html`; NetBox's paginator, applied-filter badges, export
   dropdown, tabs (`ViewTab`), menu (`PluginMenu`) and template extensions. NetBox core files are never patched.
2. **No copies of NetBox templates.** Pages extend NetBox templates through their documented blocks
   (`content`, `extra_controls`, `control-buttons`, `javascript`) and include NetBox fragments.
   `tests/test_template_compat.py` fails if a NetBox release renames any of them.
3. **Presentation only.** Views build tables and layouts from what the services return. Ownership inference,
   history reconstruction, search parsing, VRF matching, redaction and permissions live in `services/` and are
   not changed by the UI.
4. **No artificial models.** The merged timeline, the investigation, the recovery lookup, the source comparison
   and the import preview are computed per request. They are shown with NetBox tables over prepared rows
   (`tables_context.py`), not by storing results in models to fit `ObjectListView`.
5. **Same conventions as NetBox DNS Inventory.** Read-only historical models have no add/edit actions; detail
   pages are `generic/object.html` plus a `layout`; state badges always carry text and keep 4.5:1 contrast;
   every user-visible string is translatable and translated into Turkish. The plugins stay independent: there is
   no import or runtime dependency between them.

## Building blocks

| Module | Contents |
|---|---|
| `views.py` | Generic views of the four models; workflow views (Timeline, Source Comparison, Import, Supported Formats); the IP address tab. |
| `ui.py` | Shared `netbox.ui` layouts and panels: the investigation (Timeline IP mode and IP address tab) and `ContextLinkAction`. |
| `tables.py` | `NetBoxTable` subclasses of the models, with `_RedactingTable` (current-inventory redaction per page). |
| `tables_context.py` | Read-only NetBox tables (`BaseTable`) over prepared rows; badge helpers. |
| `templatetags/ip_history_ui.py` | `{% state_badge %}` for templates. |
| `templates/netbox_ip_history/` | Page templates (extending NetBox's), panel templates (`panels/`, extending `ui/panels/_base.html`), includes (`inc/`). |
| `static/netbox_ip_history/search_form.js` | The only script (see "Retained customisations"). |

### Tables over prepared rows

`tables_context.ContextTable` is a `netbox.tables.BaseTable` with ordering disabled and an explicit
`empty_text`. Columns are rendered by django-tables2 (escaped) or by `format_html`. They are shown through
`ContextTablePanel` on layout pages and through `{% render_table table 'inc/table.html' %}` elsewhere, so header,
row, empty-state and spacing markup is NetBox's own.

- **Ordering is off.** Row order is part of the result: chronology on the timeline, candidate order in the
  recovery lookup. A sortable header would suggest a re-sort that the services do not perform, and per-column
  sorting of a merged native + imported timeline is not defined.
- **Pagination.** The Timeline search keeps its `EnhancedPaginator` over the queryset, so only one page of
  entries is built. The page is shown with NetBox's `inc/paginator.html`, which provides per-page selection. The
  IP mode shows the whole history of one address, as before.
- **Column configuration.** It is not offered for these tables. NetBox's table configuration stores preferences
  per table class and needs the `TableConfigForm` modal of `ObjectListView`, so it does not apply to computed
  rows. The Events list, which is an `ObjectListView`, keeps full column configuration, saved table
  configurations and saved filters.

### Badges

- **Event types** use their `ChoiceSet` colours (`text-bg-<color>`), as NetBox's `ChoiceFieldColumn` does, so
  they look the same on the Events list and on the Timeline.
- **States** (evidence, confidence, presence, deletion, held-at, support level) use `state_badge()`: body-coloured
  text with a coloured 2px border. Tabler's green, cyan and orange `text-bg-*` fall below 4.5:1, so this keeps the
  contrast. The label always carries the meaning, and a `title` explains it where useful. This is the convention
  of NetBox DNS Inventory (`docs/ui.md` there). `tools/ui/check_ui.py` measures the contrast in light and dark
  mode.

## Pages

| Page | Implementation |
|---|---|
| Events | `ObjectListView` with `generic/object_list.html`, unchanged: NetBox's quick search (same `q`, read by the filterset with the IP History query language), Filters tab, saved filters, table configuration, HTMX paging, export through `RedactedExportMixin`, bulk delete. The template only adds a "Search syntax" button (`extra_controls`) and, above the list, the collapsed syntax help and the notice about change log entries not yet recorded. |
| Assets, Import jobs, Sources | `ObjectListView`, stock template. |
| Event, Import job, Source detail | `ObjectView` + `SimpleLayout` of `ObjectAttributesPanel`s, `ObjectsTablePanel`s, `JSONPanel`s and NetBox's tags and custom-field panels. |
| Historical asset | `ObjectView` + `SimpleLayout`. Panels: historical identity, placement, identifiers, name history, inventory status history (each a `ContextTablePanel`), and associated IP addresses: `services.recovery.asset_addresses()`, the addresses of this asset's persistent identity (never matched by name), in recovery-lookup rows, with a link to a recovery lookup for the asset's name (which can also list other assets of that name). Read-only: no edit or delete actions. The title comes from the redacted record. |
| IP address "IP History" tab | `ViewTab` + `register_model_view(IPAddress, "ip_history")`; `generic/object.html` with `ui.ip_tab_layout()`. Panels: current ownership, conflicts and hints, owner at a date, data completeness, the address timeline (`ui.AddressTimelinePanel`, a `ContextTablePanel` whose title names the address's VRF, with a link to filter and export on the Timeline), owners, ownership periods. The tab has no badge, so no count is computed or exposed; `additional_permissions` makes the URL return 403 for users without the permission. |
| Timeline | `generic/_base.html`, three modes from one URL. The search form sits at the top, followed by applied-filter badges in NetBox's markup (structured filters and VRF scope; "Clear all" keeps the address or search text). In IP mode, a one-line investigation summary comes next and its panels (`ui.investigation_layout()`) stay collapsed until asked for. The results card (`TimelineTable`, NetBox paginator in search mode) follows. Export is NetBox's purple dropdown (CSV, JSON). An invalid query is reported as on the Events list: NetBox's error message (`messages.error`) and the reason as the empty text of the results table. |
| Recovery lookup (Timeline mode) | VRF context badges; the ambiguity alert; a results card with the "recorded history only" notice and `RecoveryTable`. Each row's evidence (names with evidence, identifiers, MAC addresses, placement, periods) is in a collapsed accordion item under the table, opened from the row. |
| Source Comparison | NetBox input group form; `SourceComparisonTable` in a card whose header shows whether the address exists in NetBox. |
| Import | NetBox fieldset rendering (`render_fieldset`). The dry run shows an attribute table (records, would be created, duplicates, errors), alerts for warnings, `ImportPreviewTable` and an error list. |
| Supported Formats | `SupportMatrixTable`. |

### Navigation

```
IP History
├─ Investigation: Timeline, Source Comparison
├─ History:       Events, Assets
└─ Import:        Import History, Import Jobs, Sources (+ Add), Supported Formats
```

All URLs are unchanged. Every item has a permission. No two menu links are prefixes of each other, because
NetBox's sidebar highlights an item whose URL occurs in the page URL (`tests/test_navigation.py`).

## Retained customisations

| Item | Why it stays |
|---|---|
| Unified search form (`inc/search_form.html`) | The Timeline has two search directions (timeline search, recovery lookup) over one `q`, an optional point in time for the recovery lookup, and structured filters that apply to the merged native + imported timeline. NetBox has no component for this. The form uses NetBox input-group markup and NetBox buttons. |
| `search_form.js` (29 lines) | Switches placeholder, date input, Filters button and help between the two modes without a reload. It is progressive: the server renders the same state for the submitted mode, so the page works without it. It has no dependency, and the pages built in this refactor have no inline script (the import rollback button keeps its existing `confirm()` prompt, with the message JavaScript-escaped). |
| Investigation summary line (`inc/investigation.html`) | Keeps the result table above the fold in IP mode while still showing the key facts (current owner, owners, reuse, conflicts, gaps). The panels under it are standard `netbox.ui` panels. |
| `inc/applied_filters.html` | NetBox's applied-filter badge markup (about ten lines). Including NetBox's private `helpers/applied_filters.html` would make "Clear all" drop the address or search text. |
| `inc/layout.html` | Renders a `netbox.ui` layout on pages that are not object views. It is the ten-line loop of `generic/object.html`, because NetBox has no public include for it. |
| Recovery evidence accordion | `inc/table.html` has no expandable rows. A Bootstrap accordion under the table keeps each row's evidence one click away without widening the table. |
| Panel templates (`panels/*.html`) | Mixed content (attribute rows with links and badges, the point-in-time form) that no attribute type renders. They extend `ui/panels/_base.html`. |

There is no plugin CSS. Colours come from Bootstrap/Tabler utilities and NetBox's theme variables, so light and
dark mode follow NetBox. Icons are Material Design Icons from NetBox.

## Removed

- The copy of `generic/object_list.html`'s content block and of `inc/table_controls_htmx.html`, along with the
  hash test that guarded them: the Events list uses NetBox's own template.
- Hand-written HTML tables on the Timeline, IP address tab, Recovery lookup, Source Comparison, Import preview,
  Supported Formats and asset detail: replaced by `tables_context` tables.
- `ipaddress_history.html` and the three asset `TemplatePanel` templates: replaced by layouts.
- `inc/asset_lookup.html`: an unused template left over from the pre-1.2 recovery lookup.

## Security notes

- Tables only present rows that the services have already restricted (`restrict()`) and redacted
  (`services.visibility`). Model tables keep `_RedactingTable`, and exports keep `RedactedExportMixin` and the
  Timeline's streaming export. Neither path changed.
- No count, name or badge is computed outside the permission checks: the IP address tab has no badge, and the
  asset page's associated addresses use only the user's restricted events (see below).
- Panel actions check permissions (`PanelAction.permissions`). `ContextLinkAction` only builds links to
  read-only pages, which check permissions themselves.
- Actions of a `ContextTablePanel` see only `request`, `object` and `perms`, so their URL parameters are read
  from the object (the IP address; the asset's redacted name), never from other context.
- The asset page's associated addresses are matched by the asset's identity: events of the asset's source whose
  `owner_object_type` / `owner_object_id` are the asset's (indexed), from the user's restricted events, with
  the same hidden-owner guard as the recovery lookup. Names are never used, so a shared or reused host name
  cannot attach another asset's address, and imported records (no NetBox object identity) are never
  attributed. The timelines of all addresses are read at once (`services.timeline.get_timelines()`, the same
  entries as `get_timeline()`), so the panel costs a fixed number of queries. Beyond 50 addresses the panel
  shows the first 50 and says the list is partial.
- A user who may view history events but not the device or VM itself still sees that asset's recorded
  addresses (history follows the event permission, as on the recovery lookup and the Events list); rows from
  current provenance for hidden owners are dropped, and presence shows as unknown.
- Addresses the asset held only in change-log entries not yet recorded as events (native tracking off, or a
  pending backfill) are not listed until they are recorded; the IP address timeline still shows them.

## Testing

- `tests/`: Django tests, run inside NetBox with `just test`. UI tests assert behaviour and stable hooks (element
  ids on tables and panels), not incidental markup.
- `tools/ui/check_ui.py`: Playwright check against a live NetBox with the demo data. It covers 4 viewports,
  English and Turkish, light and dark mode, an administrator and a restricted user, and checks status, badge text
  and contrast, accessible names and labels, the distance from the title to the first result row, and redaction.
  It writes screenshots to a directory outside the repository.

## Comparative audit (1.2.0 → 1.3.0)

Classification: **Replace** with a native component, **Refactor** using an extension point, **Retain**
(no native equivalent), **Remove** (duplicate).

| Current implementation (1.2.0) | DNS Inventory equivalent | Native NetBox equivalent | Gap | Action | Risk | Tests |
|---|---|---|---|---|---|---|
| `historicalipevent_list.html`: copy of the object-list content block, own search bar | Report lists extend `generic/object_list.html` (`extra_controls`, `content` + `block.super`) | `ObjectListView` quick search (`q`) | Duplicated core markup, drift hash test | **Remove** copy, **Refactor** with blocks | Users lose the custom placeholder; the quick search is live (HTMX) | `test_template_compat`, events list tests, browser check |
| `inc/table_controls.html` (copy) | — | `inc/table_controls_htmx.html` | Duplicate | **Remove** | none | as above |
| `inc/timeline_table.html` (hand-written table) | Hand-written tables on non-model pages | `BaseTable` + `inc/table.html` | Non-native header and empty states | **Replace** (`TimelineTable`) | Escaping in custom renders | timeline UI tests, XSS tests |
| `ipaddress_history.html` | `ViewTab` + `generic/object.html` + own template | `ViewTab` + `layout` | Custom template | **Replace** with `ui.ip_tab_layout()` | Panel context keys | IP tab tests, permission tests |
| `inc/investigation.html` (one card, two raw tables) | Declarative panels | `TemplatePanel`, `ContextTablePanel`, `Layout` | Non-native card internals; owner-at input at full width | **Refactor** into panels; summary line **Retained** | none (same context) | investigation tests |
| `inc/recovery_results.html` (hand-written table, inline detail rows) | — | `BaseTable` + accordion | Non-native table | **Replace** table, details **Retained** as accordion | Row ids used by copy buttons | recovery UI tests |
| `inc/asset_lookup.html` | — | — | Unused | **Remove** | none | — |
| `compare.html` table | — | `BaseTable` | Hand-written | **Replace** | none | compare tests |
| `source_support.html` table | — | `BaseTable` | Hand-written | **Replace** | none | formats view test |
| `import.html` dry-run block (big numbers, raw table) | — | attribute table + `BaseTable` | Non-native "stat" layout | **Refactor** | none | import tests |
| Asset `TemplatePanel`s (identifiers, names, statuses) | `ObjectsTablePanel`/attribute panels | `ContextTablePanel` | Raw tables | **Replace** | none | asset UI tests |
| VRF scope badge + remove link | — | applied-filter badges (`helpers/applied_filters.html` markup) | Non-native indicator | **Replace** with NetBox's badge markup in `inc/applied_filters.html` (NetBox's fragment is a private template and its "Clear all" links to `?`, dropping the page subject) | none | applied-filter tests |
| Export buttons (two purple buttons) | CSV/XLSX buttons in `extra_controls` | `buttons/export.html` dropdown | Different control | **Refactor** to the native dropdown markup | none | export tests |
| Menu: History / Import | Overview / Sources / … groups | `PluginMenu` groups | Investigation pages mixed with model lists | **Refactor** (Investigation / History / Import) | Bookmarks unaffected (same URLs) | navigation tests |
| State badges `text-bg-green/orange/cyan` | Outline badges (contrast) | — | Contrast below 4.5:1 | **Refactor** (`state_badge`) | none | browser contrast check |
| `inc/search_form.html` + `search_form.js` | — | — | Two-mode search has no native equivalent | **Retain** (help and notice split out for reuse) | none | search UI tests |
| `panels/rollback.html` (TemplatePanel, POST + confirm) | Buttons via template extension | — | none | **Retain** | none | rollback tests |
| Model list/detail/edit views | Same | Same | none | unchanged | — | existing |
