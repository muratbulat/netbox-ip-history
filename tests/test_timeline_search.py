"""
Free text search on the Timeline page and the simplified search bar shared with the event list.

The Timeline reuses services/query.py through ``q``: with a query (or structured filters but no
IP) it searches stored events across all addresses, paginated, ANDed with the structured
filters. Without a query, an IP's timeline still merges live changelog entries.
"""

import csv
import io
import json
from urllib.parse import parse_qs, urlsplit

from django.test import override_settings
from django.urls import reverse
from ipam.models import IPAddress
from utilities.testing import TestCase as NetBoxTestCase

from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.signals import backfill_native_events

from .qa_helpers import GrantMixin, plugin_config, tracked
from .test_free_text_search import _make_events, at

TIMELINE = "plugins:netbox_ip_history:timeline"
EVENTS = "plugins:netbox_ip_history:historicalipevent_list"
SETTINGS = (True, False)


class TimelineSearchTests(GrantMixin, NetBoxTestCase):
    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})

    def get(self, **params):
        return self.client.get(reverse(TIMELINE), params)

    def test_search_without_an_ip_is_paginated_and_restricted(self):
        response = self.get(q="match", per_page=10)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["searching"])
        self.assertEqual(response.context["total"], 30)  # hidden source excluded
        self.assertEqual(len(response.context["events"]), 10)
        self.assertNotContains(response, "match-hidden")
        self.assertContains(response, "198.51.100.")  # IP column shown for multi-address results

    def test_query_syntax_matches_the_event_list(self):
        for query, expected in (
            ("198.51.100.0/28", 16),
            ("198.51.100.1", 1),
            ("198.51.100.2", 1),  # a full address matches exactly
            ("198.51.100", 31),  # partial address
            ('"match-2"', 11),
            ("match -match-1", 19),
            ("host:unrelated", 1),
            ("after:2000-01-01 ip:198.51.100.0/30", 4),
        ):
            with self.subTest(query=query):
                timeline = self.get(q=query, per_page=100).context["total"]
                events = self.client.get(reverse(EVENTS), {"q": query, "per_page": 100}).context["table"]
                self.assertEqual(timeline, expected)
                self.assertEqual(timeline, events.page.paginator.count)

    def test_structured_filters_combine_with_the_query(self):
        HistoricalIPEvent.objects.filter(ip_address="198.51.100.3").update(event_type="deleted")
        self.assertEqual(self.get(q="198.51.100.0/28", event_type="deleted").context["total"], 1)
        self.assertEqual(self.get(q="198.51.100.0/28", owner="match-1").context["total"], 7)  # match-1, -10..-15
        self.assertEqual(self.get(q="match", ip="198.51.100.4").context["total"], 1)
        self.assertEqual(self.get(q="match", date_to="1999-01-01").context["total"], 0)

    def test_structured_filters_without_ip_or_query_search_all_addresses(self):
        response = self.get(owner="unrelated")
        self.assertTrue(response.context["searching"])
        self.assertEqual(response.context["total"], 1)

    def test_oldest_first_orders_search_results(self):
        HistoricalIPEvent.objects.filter(ip_address="198.51.100.5").update(timestamp=at(1, hour=0))
        newest = self.get(q="match", per_page=100).context["events"]
        oldest = self.get(q="match", per_page=100, oldest_first="on").context["events"]
        self.assertEqual(oldest[0]["ip_address"], "198.51.100.5")
        self.assertEqual(newest[-1]["ip_address"], "198.51.100.5")

    def test_invalid_query_shows_an_error(self):
        response = self.get(q='"open')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["searching"])
        self.assertContains(response, "Unbalanced quotes")

    def test_pagination_and_filters_keep_the_query(self):
        response = self.get(q="match", per_page=10, event_type="created")
        self.assertContains(response, "q=match")  # paginator links
        # One shared form: the query input carries it with the filters; Reset filters keeps it.
        self.assertContains(response, 'name="q" id="ip-history-q" class="form-control" value="match"')
        self.assertEqual(response.context["search_reset_url"], f"{reverse(TIMELINE)}?q=match")
        clear = parse_qs(urlsplit(response.context["search_clear_url"]).query)
        self.assertEqual(clear, {"per_page": ["10"], "event_type": ["created"]})

    def test_exports_contain_every_match_not_just_the_page(self):
        csv_rows = list(csv.DictReader(io.StringIO(b"".join(
            self.get(q="match -match-1", per_page=5, export="csv").streaming_content
        ).decode())))
        self.assertEqual(len(csv_rows), 19)
        self.assertNotIn("match-hidden", "".join(row["hostname"] for row in csv_rows))
        rows = json.loads(b"".join(self.get(q="match -match-1", export="json").streaming_content))
        self.assertEqual({row["ip_address"] for row in rows}, {row["ip_address"] for row in csv_rows})

    def test_results_are_identical_with_global_search_on_and_off(self):
        results = {}
        for enabled in SETTINGS:
            with override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=enabled)):
                context = self.get(q="match -match-1 198.51.100.0/27", per_page=5).context
                results[enabled] = (context["total"], [e["pk"] for e in context["events"]])
        self.assertEqual(results[True][0], 19)
        self.assertEqual(results[True], results[False])

    def test_ip_timeline_without_query_keeps_merged_mode(self):
        response = self.get(ip="198.51.100.4")
        self.assertFalse(response.context["searching"])
        self.assertEqual(response.context["total"], 1)


class TimelineSearchCompletenessTests(GrantMixin, NetBoxTestCase):
    """Changelog entries not yet recorded as events are reported, and found once backfilled."""

    def setUp(self):
        super().setUp()
        self.grant("historicalipevent", ["view"])
        self.grant("ipaddress", ["view"], app_label="ipam")
        self.grant("objectchange", ["view"], app_label="core")
        with override_settings(PLUGINS_CONFIG=plugin_config(enable_native_event_tracking=False)):
            tracked(lambda: IPAddress.objects.create(address="192.0.2.77/24", dns_name="legacy-host.example.com"))

    def test_unrecorded_changelog_entries_are_reported_then_found_after_backfill(self):
        response = self.client.get(reverse(TIMELINE), {"q": "legacy-host"})
        self.assertEqual(response.context["total"], 0)
        self.assertEqual(response.context["pending_native"], 1)
        self.assertContains(response, 'id="ip-history-pending-native"')

        backfill_native_events()

        response = self.client.get(reverse(TIMELINE), {"q": "legacy-host"})
        self.assertEqual(response.context["total"], 1)
        self.assertEqual(response.context["pending_native"], 0)
        self.assertNotContains(response, 'id="ip-history-pending-native"')
        event = response.context["events"][0]
        self.assertTrue(event["native"])
        self.assertEqual(event["ip_address"], "192.0.2.77")

    def test_ip_timeline_still_merges_unrecorded_changelog_entries(self):
        response = self.client.get(reverse(TIMELINE), {"ip": "192.0.2.77"})
        self.assertEqual(response.context["total"], 1)
        self.assertEqual(response.context["events"][0]["kind"], "objectchange")

    def test_no_notice_for_users_who_cannot_view_the_changelog(self):
        self.user.object_permissions.filter(object_types__model="objectchange").delete()
        response = self.client.get(reverse(TIMELINE), {"q": "legacy-host"})
        self.assertEqual(response.context["pending_native"], 0)


class SimplifiedSearchBarTests(GrantMixin, NetBoxTestCase):
    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})

    def test_event_list_has_one_compact_search_field(self):
        html = self.client.get(reverse(EVENTS)).content.decode()
        # One search field: NetBox's own quick search (the header search and Filters tab are text inputs).
        self.assertEqual(html.count('type="search"'), 1)
        self.assertIn('id="quicksearch"', html)
        self.assertNotIn('id="ip-history-search"', html)  # the plugin no longer replaces NetBox's list template
        self.assertNotIn("Free Text Search", html)
        self.assertNotIn("Search historical IP events", html)
        for marker in ('id="ip-history-search-help-toggle"', 'id="search-syntax-help"',
                       'id="object-list-tab"', 'id="filters-form-tab"', "ObjectTable_config", 'id="object_list"'):
            self.assertIn(marker, html)
        self.assertLess(html.index('id="search-syntax-help"'), html.index('id="object-list"'))

    def test_timeline_uses_the_same_search_bar_above_the_filters(self):
        html = self.client.get(reverse(TIMELINE)).content.decode()
        self.assertIn('id="ip-history-search"', html)
        self.assertIn("Search IP, hostname, MAC, VRF, tenant...", html)
        self.assertLess(html.index('id="ip-history-search"'), html.index('id="timeline-filters"'))
        self.assertIn('name="oldest_first"', html)
