"""Guards the templates copied from NetBox 4.7.6 against silent drift in NetBox itself."""

import hashlib
import re

from django.template import engines
from django.test import SimpleTestCase

# Normalized SHA-256 of the NetBox sources our copies are compatible with, per supported release.
# NetBox f95c567b5 ("Hide bulk action buttons when no actions are available", 4.7.3) changed the
# object_list content block; the plugin copy follows 4.7.3+ and works on 4.7.0-4.7.2 too
# (``action_buttons`` is a simple_tag there as well).
OBJECT_LIST_CONTENT_SHA256 = {
    "119a1ce408615c820eeb283bb3f5ce16eafec9825d65fff03ae538b075ae758a",  # 4.7.0-4.7.2
    "46ae54624077f21c99ffb8617457db3fbb75d2db95b9391e47d830aff575e4b8",  # 4.7.3-4.7.6
}
TABLE_CONTROLS_HTMX_SHA256 = "ba76684b93894429b2902d15e63a4aeb39c81f1924f58a6d57742306fedaf06e"

RESYNC = (
    "NetBox changed {what}. The plugin keeps a copy ({copy}) that must be re-synced: diff the "
    "NetBox template against the copy, port the change (keeping the plugin's search bar "
    "replacement), then add the new hash to the expected set in tests/test_template_compat.py."
)


def netbox_template_source(name: str) -> str:
    """Raw source of a template as NetBox's own loaders find it."""
    template = engines["django"].get_template(name)
    origin = template.origin
    return origin.loader.get_contents(origin)


def normalized_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()


def content_block(source: str) -> str:
    match = re.search(r"{%\s*block content\s*%}(.*?){%\s*endblock content\s*%}", source, re.DOTALL)
    assert match, "generic/object_list.html no longer has a 'content' block"
    return match.group(1)


class NetBoxTemplateCopyTests(SimpleTestCase):
    def test_object_list_content_block_unchanged(self):
        actual = normalized_hash(content_block(netbox_template_source("generic/object_list.html")))
        self.assertIn(
            actual,
            OBJECT_LIST_CONTENT_SHA256,
            RESYNC.format(
                what="the content block of generic/object_list.html",
                copy="templates/netbox_ip_history/historicalipevent_list.html",
            ),
        )

    def test_table_controls_unchanged(self):
        actual = normalized_hash(netbox_template_source("inc/table_controls_htmx.html"))
        self.assertEqual(
            actual,
            TABLE_CONTROLS_HTMX_SHA256,
            RESYNC.format(
                what="inc/table_controls_htmx.html",
                copy="templates/netbox_ip_history/inc/table_controls.html",
            ),
        )
