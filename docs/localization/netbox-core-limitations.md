# NetBox core localization limitations

Some text on the plugin's pages comes from NetBox itself, not from this plugin. The plugin cannot change it, and
it does not modify NetBox. These were observed with NetBox 4.7.6 in Turkish, light and dark mode (December 2026).

| Where | What is shown | Cause |
|---|---|---|
| Object tabs (import jobs, assets, events) | *dergi* (Journal), *Meslekler* (Jobs) | NetBox core's Turkish catalog. |
| IP address page, copy buttons | *Copy to clipboard* in English | NetBox's `builtins/copy_content.html` does not mark the tooltip for translation. |
| List pages, quick search | The placeholder *Hızlı arama* is clipped | NetBox core layout. |
| Table headers in upper case | *IP ADRESI* instead of *IP ADRESİ* | NetBox renders `<html lang="en">`, so browsers apply English case rules to the CSS `text-transform: uppercase`. |
| Buttons and paging | *Kopyalama*, *Sayfa Başına* | NetBox core's Turkish catalog. |

The plugin itself protects its translations from these catalogs: Django prefers the catalogs of apps listed earlier
in `INSTALLED_APPS` (NetBox core, then plugins in `PLUGINS` order). Plugin strings that NetBox or another plugin also
translates use the message context `ip history`, and `tests/test_i18n.py` fails if NetBox core overrides any plugin
string. Another plugin listed before this one in `PLUGINS` can still override a string without a context. Check
new short labels on an installation with your other plugins enabled.
