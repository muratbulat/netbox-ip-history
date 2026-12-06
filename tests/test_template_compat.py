"""
The NetBox templates and template blocks the plugin's pages build on (docs/ui-architecture.md).

The plugin no longer keeps copies of NetBox templates (until 1.2 the Events list duplicated the content block of
generic/object_list.html and inc/table_controls_htmx.html). It extends NetBox's templates through their blocks and
includes a few of NetBox's own fragments; these tests fail early if a NetBox release renames any of them.
"""

import re

from django.template import engines
from django.template.loader import get_template
from django.test import SimpleTestCase

# Templates included or extended by the plugin.
REQUIRED_TEMPLATES = (
    "generic/_base.html",
    "generic/object.html",
    "generic/object_list.html",
    "inc/table.html",  # tables_context tables (render_table ... 'inc/table.html')
    "inc/paginator.html",  # Timeline search pagination
    "ui/panels/_base.html",  # plugin panel templates
    "ui/panels/context_table.html",  # ContextTablePanel
)
# Blocks the plugin overrides, per template.
REQUIRED_BLOCKS = {
    "generic/object_list.html": ("extra_controls", "content"),
    "generic/_base.html": ("title", "control-buttons", "content", "javascript"),
    "generic/object.html": ("content", "title"),
}


def template_source(name: str) -> str:
    template = engines["django"].get_template(name)
    return template.origin.loader.get_contents(template.origin)


class NetBoxTemplateContractTests(SimpleTestCase):
    def test_required_templates_exist(self):
        for name in REQUIRED_TEMPLATES:
            with self.subTest(template=name):
                get_template(name)

    def test_required_blocks_exist(self):
        for name, blocks in REQUIRED_BLOCKS.items():
            # Blocks may be declared in an ancestor (generic/_base.html -> base/layout.html -> base/base.html).
            source, current = "", name
            while current:
                text = template_source(current)
                source += text
                parent = re.search(r"{%\s*extends\s+['\"]([^'\"]+)['\"]", text)
                current = parent.group(1) if parent else None
            for block in blocks:
                with self.subTest(template=name, block=block):
                    self.assertRegex(source, r"{%\s*block " + re.escape(block) + r"\s*%}")

    def test_no_netbox_template_is_copied(self):
        from pathlib import Path

        import netbox_ip_history

        root = Path(netbox_ip_history.__file__).parent / "templates" / "netbox_ip_history"
        for path in root.rglob("*.html"):
            text = path.read_text()
            with self.subTest(template=path.name):
                # The copied object list carried NetBox's bulk-action form and table-config modal markup.
                self.assertNotIn('id="select-all-box"', text)
                self.assertNotIn("table_save_link", text)
