# Permissions

Nothing is visible without a permission. Viewing history requires
`netbox_ip_history.view_historicalipevent`; importing requires `add_historicalipevent` and
`add_importjob`; rolling back requires `delete_historicalipevent` and `change_importjob`.
Object-level permission constraints apply to the timeline, comparison and API. History
reconstructed live from NetBox's change log additionally requires `core.view_objectchange`.

Imports and rollbacks are all-or-nothing under object-level constraints: an import fails if
any record falls outside the user's `add_historicalipevent` constraints, and a rollback is
refused if any event of the job falls outside their `delete_historicalipevent` constraints.
Dry runs write nothing and therefore do not evaluate add constraints; the real import does.
Imports run from `manage.py import_ip_history` are not subject to object permissions.

Recorded history (names and identities recorded at the time, or taken from the change log as of the
change) follows the history permissions above. Values that only reflect the *current* inventory (events
recorded from inventory observations or backfilled without change log evidence, and the current details of
assets that still exist) are shown only to users who may view that device, virtual machine, interface or
cluster in NetBox; otherwise they are blanked. Such values are not written to the global search cache.
Change log user names on assets (*deleted by*) require `core.view_objectchange`.

Limitation: NetBox export templates render model fields directly and do not apply this redaction. Grant
export templates for this plugin's models only to users who may view the related inventory.

## Recovery lookup and asset records

The recovery lookup and the asset pages need `netbox_ip_history.view_historicalipevent` (UI) or
`view_historicalasset` (asset API). Results are filtered per object: hidden events, assets, VRFs and
inventory values are never shown, matched, counted or used for sorting, and a VRF the user may not view
behaves exactly like one that does not exist.

## Global search

`enable_global_search` only controls whether IP History records also appear in NetBox's global search.
With it set to `False`, NetBox's global search keeps working, and the plugin's own search, filters, API and
exports behave the same. Values that only reflect the current inventory are never written to the global
search cache.
