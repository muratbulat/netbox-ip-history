"""
The plugin's own Free Text Search is independent of ``enable_global_search``.

That setting only decides whether IP History records take part in NetBox's global search; the
search section on the event list, the ``q`` filter of the REST API, structured filters, pagination
and filtered exports must behave identically either way.
"""

import csv
import io
from urllib.parse import parse_qs, urlsplit

from django.test import override_settings
from django.urls import reverse
from utilities.testing import APITestCase
from utilities.testing import TestCase as NetBoxTestCase

from netbox_ip_history.models import HistoricalIPEvent

from .qa_helpers import GrantMixin, plugin_config
from .test_free_text_search import _make_events

LIST_URL = "plugins:netbox_ip_history:historicalipevent_list"
SETTINGS = (True, False)


class FreeTextSearchSectionTests(GrantMixin, NetBoxTestCase):
    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})

    def get(self, **params):
        return self.client.get(reverse(LIST_URL), params)

    def test_section_is_always_visible_above_the_table(self):
        for enabled in SETTINGS:
            with self.subTest(enable_global_search=enabled), override_settings(
                PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)
            ):
                html = self.get().content.decode()
                # NetBox's own quick search (same q) and the plugin's syntax help, above the table and outside
                # the advanced filters tab.
                self.assertIn('id="quicksearch"', html)
                self.assertIn('id="ip-history-search-help-toggle"', html)
                self.assertIn('id="search-syntax-help"', html)
                self.assertLess(html.index('id="search-syntax-help"'), html.index('id="object-list"'))
                self.assertLess(html.index('id="quicksearch"'), html.index('id="filters-form"'))

    def test_results_are_identical_with_global_search_on_and_off(self):
        results = {}
        for enabled in SETTINGS:
            with override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)):
                response = self.get(q="match -match-1 198.51.100.0/27", event_type="created", per_page=5)
                self.assertEqual(response.status_code, 200)
                table = response.context["table"]
                results[enabled] = (table.page.paginator.count, table.page.paginator.num_pages)
        # 198.51.100.0-31 visible, minus match-1 and match-10..19 (match-1*), no hidden source rows.
        self.assertEqual(results[True][0], 19)
        self.assertGreater(results[True][1], 1)  # several pages (NetBox's paginator merges orphans)
        self.assertEqual(results[True], results[False])

    def test_query_and_filters_survive_a_new_search(self):
        for enabled in SETTINGS:
            with self.subTest(enable_global_search=enabled), override_settings(
                PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)
            ):
                response = self.get(q="match", event_type="created", per_page=5, page=2)
                context = response.context
                self.assertEqual(context["search_query"], "match")
                preserved = dict(context["search_preserved_params"])
                self.assertEqual(preserved, {"event_type": "created", "per_page": "5"})
                self.assertContains(response, 'value="match"')
                clear = parse_qs(urlsplit(context["search_clear_url"]).query)
                self.assertEqual(clear, {"event_type": ["created"], "per_page": ["5"]})

    def test_clear_without_other_filters_returns_to_the_plain_list(self):
        response = self.get(q="match")
        self.assertEqual(response.context["search_clear_url"], reverse(LIST_URL))

    def test_filtered_export_is_identical_with_global_search_on_and_off(self):
        exports = {}
        for enabled in SETTINGS:
            with override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)):
                response = self.get(q="match -match-1", export="table")
                exports[enabled] = list(csv.reader(io.StringIO(response.content.decode())))[1:]
        self.assertEqual(len(exports[True]), 19)
        self.assertEqual(exports[True], exports[False])

    def test_invalid_query_reports_an_error_either_way(self):
        for enabled in SETTINGS:
            with self.subTest(enable_global_search=enabled), override_settings(
                PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)
            ):
                response = self.get(q='"open')
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Unbalanced quotes")

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=False))
    def test_native_global_search_works_without_plugin_results_while_local_search_finds_them(self):
        response = self.client.get(reverse("search"), {"q": "match-2"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(str(HistoricalIPEvent._meta.verbose_name), response.content.decode().lower())
        local = self.get(q="198.51.100.2 match-2")
        self.assertEqual(local.context["table"].page.paginator.count, 1)


class FreeTextSearchAPIIndependenceTests(GrantMixin, APITestCase):
    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})
        self.url = reverse("plugins-api:netbox_ip_history-api:historicalipevent-list")

    def test_api_q_is_identical_with_global_search_on_and_off(self):
        results = {}
        for enabled in SETTINGS:
            with override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)):
                response = self.client.get(
                    self.url, {"q": "198.51.100.0/28 -match-1", "event_type": "created", "limit": 5}, **self.header
                )
                self.assertEqual(response.status_code, 200)
                body = response.json()
                results[enabled] = (body["count"], [row["id"] for row in body["results"]])
                invalid = self.client.get(self.url, {"q": "after:notadate"}, **self.header)
                self.assertEqual(invalid.status_code, 400)
        self.assertEqual(results[True][0], 9)
        self.assertEqual(results[True], results[False])
