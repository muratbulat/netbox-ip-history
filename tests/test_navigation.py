"""
Sidebar highlighting.

NetBox's sidenav marks a menu item active when its URL occurs anywhere in the current page URL
(``window.location.href.match(new RegExp(link.href))`` in ``project-static/src/sidenav.ts``).
A menu link that is a prefix of another page's URL would therefore stay highlighted on every
plugin page, so no menu link may occur inside another menu link.
"""

from django.test import SimpleTestCase
from django.urls import reverse
from utilities.testing import TestCase as NetBoxTestCase

from netbox_ip_history.navigation import menu

from .qa_helpers import GrantMixin


def menu_urls():
    return {item.link: reverse(item.link) for group in menu.groups for item in group.items}


class SidebarHighlightTests(SimpleTestCase):
    def test_no_menu_link_occurs_inside_another(self):
        urls = menu_urls()
        for name, url in urls.items():
            for other_name, other in urls.items():
                if name != other_name:
                    with self.subTest(link=name, page=other_name):
                        self.assertNotIn(url, other)

    def test_no_menu_link_occurs_inside_event_and_object_pages(self):
        pages = [
            reverse("plugins:netbox_ip_history:historicalipevent", kwargs={"pk": 1}),
            reverse("plugins:netbox_ip_history:importsource", kwargs={"pk": 1}),
            reverse("plugins:netbox_ip_history:importjob", kwargs={"pk": 1}),
        ]
        timeline = reverse("plugins:netbox_ip_history:timeline")
        for page in pages:
            with self.subTest(page=page):
                self.assertNotIn(timeline, page)


class PluginRootTests(GrantMixin, NetBoxTestCase):
    def test_plugin_root_redirects_to_the_timeline_keeping_the_query(self):
        self.grant("historicalipevent", ["view"])
        response = self.client.get("/plugins/ip-history/", {"ip": "192.0.2.10"})
        self.assertRedirects(
            response, reverse("plugins:netbox_ip_history:timeline") + "?ip=192.0.2.10", fetch_redirect_response=False
        )
