"""
Native NetBox UI (1.3): tables over prepared rows, panels and layouts, applied filters, navigation groups.
Behaviour and security of the presentation layer only; synthetic data (RFC 5737 / RFC 3849, example names).
"""

from datetime import UTC, datetime
from unittest import mock

from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation
from ipam.models import VRF, IPAddress
from utilities.testing import TestCase

from netbox_ip_history import tables_context, ui
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.navigation import menu

from .helpers import make_source
from .qa_helpers import GrantMixin
from .test_w2_assets_ui import make_asset

T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
XSS = '<script>alert("x")</script>'
TIMELINE = reverse("plugins:netbox_ip_history:timeline")
EVENTS = reverse("plugins:netbox_ip_history:historicalipevent_list")


class EnglishMixin:
    """Pin English: an earlier test's request may leave another language active in this thread."""

    def setUp(self):
        super().setUp()
        translation.activate("en")
        self.addCleanup(translation.deactivate)


def timeline_row(**fields):
    row = {
        "timestamp": T0, "ip_address": "192.0.2.10", "event_type": "assigned", "event_type_display": "Assigned",
        "color": "green", "source": "lab", "native": False, "vrf": "Global", "owner_name": "web-01",
        "interface_name": "eth0", "dns_name": "web-01.example.com", "username": "alice", "description": "",
        "url": "/plugins/ip-history/events/1/", "undated": False, "provenance": "", "evidence": "",
    }
    row.update(fields)
    return row


class ContextTableTests(EnglishMixin, SimpleTestCase):
    def render(self, table):
        from django.template import Context, Template

        return Template("{% load render_table from django_tables2 %}{% render_table t 'inc/table.html' %}").render(
            Context({"t": table})
        )

    def test_tables_use_netbox_markup_and_are_not_orderable(self):
        html = self.render(tables_context.TimelineTable([timeline_row()]))
        self.assertIn('<table class="table table-hover object-list" id="timeline-table">', html)
        self.assertNotIn("?sort=", html)
        self.assertNotIn(">IP address</th>", html)  # only in search mode
        html = self.render(tables_context.TimelineTable([timeline_row()], show_ip=True))
        self.assertIn(">IP address</th>", html)

    def test_untrusted_values_are_escaped_in_every_table(self):
        tables = [
            tables_context.TimelineTable([timeline_row(owner_name=XSS, description=XSS, vrf=XSS, provenance="current")],
                                         show_ip=True),
            tables_context.SourceComparisonTable([{
                "source": XSS, "native": False, "hostname": XSS, "owner": XSS, "dns_name": XSS, "mac_address": XSS,
                "vrf": XSS, "status": XSS, "event_type": "assigned", "event_type_display": XSS, "color": "green",
                "last_seen": T0,
            }]),
            tables_context.OwnerTable([{"name": XSS, "type": XSS, "original_name": XSS, "aliases": [XSS], "open": True,
                                        "url": ""}]),
            tables_context.AssetNameTable([{"name": XSS, "first_seen": T0, "last_seen": T0, "evidence": XSS}]),
            tables_context.AssetIdentifierTable([{"key": XSS, "value": XSS, "provider": XSS}]),
        ]
        for table in tables:
            with self.subTest(table=type(table).__name__):
                html = self.render(table)
                self.assertNotIn("<script>", html)
                self.assertIn("&lt;script&gt;", html)

    def test_empty_state_is_netbox_markup_with_the_given_text(self):
        html = self.render(tables_context.TimelineTable([], empty_text="No history recorded for this address."))
        self.assertIn("&mdash; No history recorded for this address. &mdash;", html)

    def test_state_badges_carry_text_and_use_contrast_safe_markup(self):
        badge = tables_context.state_badge("Strong", "green", "Confidence")
        self.assertIn("bg-transparent text-body border border-2 border-success", badge)
        self.assertIn(">Strong</span>", badge)
        self.assertIn('title="Confidence"', badge)
        self.assertIn("border-secondary", tables_context.state_badge("x", "unknown-tone"))
        self.assertNotIn("<script>", tables_context.state_badge(XSS))

    def test_boundary_times_are_marked_and_explained(self):
        html = self.render(tables_context.OwnershipPeriodTable([{
            "owner_name": "vm-a", "interface": "eth0", "start": T0, "start_exact": False, "end": None,
            "end_reason_label": "", "confidence_label": "Weak", "confidence_color": "warning",
        }]))
        self.assertIn("≤ 2026-03-01 10:00", html)
        self.assertIn('title="The assignment began at or before this time."', html)
        self.assertIn("ongoing", html)

    def test_recovery_rows_label_facts_and_never_claim_a_backup(self):
        row = {
            "n": 1, "ip_address": "192.0.2.10", "name": "web-01", "type_label": "Virtual machine", "vrf": "",
            "cluster": "", "timeline_url": "/t/", "asset_url": "", "present": False, "deleted": None,
            "ownership_label": "Inferred", "ownership_color": "warning", "confidence_label": "Low",
            "confidence_color": "secondary", "held_at": None,
        }
        html = self.render(tables_context.RecoveryTable([row]))
        self.assertIn("Global", html)
        self.assertIn("Inferred", html)
        self.assertIn("no release recorded", html)  # no end and not present: not "ongoing"
        self.assertIn(">Unknown</span>", html)  # neither present nor recorded as deleted
        self.assertNotIn("backup", html.lower())
        self.assertIn('data-clipboard-target="#lookup-name-1"', html)


class TranslationTests(SimpleTestCase):
    def test_new_labels_are_translated(self):
        with translation.override("tr"):
            for text in ("Current ownership", "Owner at a specific date", "Data completeness", "Conflicts and hints",
                         "Previous and current owners", "Ownership periods", "Associated IP addresses",
                         "Investigation", "Evidence details", "Name history", "Historical identity"):
                with self.subTest(text=text):
                    self.assertNotEqual(translation.gettext(text), text)


class NavigationGroupTests(EnglishMixin, SimpleTestCase):
    def test_menu_groups_and_unchanged_urls(self):
        groups = {str(label): [item.link for item in group.items] for label, group in
                  ((group.label, group) for group in menu.groups)}
        self.assertEqual(list(groups), ["Investigation", "History", "Import"])
        self.assertEqual(groups["Investigation"], ["plugins:netbox_ip_history:timeline",
                                                   "plugins:netbox_ip_history:compare"])
        self.assertEqual(groups["History"], ["plugins:netbox_ip_history:historicalipevent_list",
                                             "plugins:netbox_ip_history:historicalasset_list"])
        self.assertEqual(reverse("plugins:netbox_ip_history:timeline"), "/plugins/ip-history/timeline/")
        self.assertEqual(reverse("plugins:netbox_ip_history:compare"), "/plugins/ip-history/compare/")
        for group in menu.groups:
            for item in group.items:
                with self.subTest(item=item.link):
                    self.assertTrue(item.permissions)


class LayoutTests(EnglishMixin, SimpleTestCase):
    def test_ip_tab_layout_is_declarative(self):
        layout = ui.ip_tab_layout()
        panels = [panel for row in layout for column in row for panel in column]
        titles = [str(panel.title) for panel in panels]
        for title in ("Current ownership", "Owner at a specific date", "Data completeness", "Timeline",
                      "Previous and current owners", "Ownership periods"):
            self.assertIn(title, titles)
        self.assertTrue(any(isinstance(panel, ui.panels.ContextTablePanel) for panel in panels))

    def test_context_link_has_no_return_url(self):
        action = ui.ContextLinkAction("plugins:netbox_ip_history:compare",
                                      url_params={"ip": lambda ctx: ctx["inv_ip"], "vrf_id": lambda ctx: None},
                                      label="Compare")
        self.assertEqual(action.get_url({"inv_ip": "192.0.2.10", "object": object()}),
                         "/plugins/ip-history/compare/?ip=192.0.2.10")


class TimelinePageTests(GrantMixin, TestCase):
    user_permissions = ["netbox_ip_history.view_historicalipevent"]

    def setUp(self):
        super().setUp()
        source = make_source()
        for index in range(3):
            HistoricalIPEvent.objects.create(
                source=source, ip_address="192.0.2.30", event_type="assigned", timestamp=T0, owner_name="web-30",
                fingerprint=f"native-ui-{index}", source_record_id=str(index),
            )

    def test_structured_filters_are_netbox_applied_filter_badges(self):
        response = self.client.get(TIMELINE, {"q": "web", "event_type": "assigned", "owner": "web-30"})
        html = response.content.decode()
        applied = response.context["applied_filters"]
        self.assertEqual([item["link_text"] for item in applied], ["Event type: Assigned", "Owner / host: web-30"])
        # Each badge drops only its own filter and returns to page one.
        self.assertIn("q=web", applied[0]["link_url"])
        self.assertNotIn("event_type", applied[0]["link_url"])
        self.assertIn("owner=web-30", applied[0]["link_url"])
        self.assertIn("badge rounded-pill text-bg-primary", html)  # NetBox's applied-filter badge markup
        # "Clear all" drops every filter but keeps the subject of the page (NetBox's own links to "?").
        self.assertEqual(response.context["applied_filters_clear_url"], f"{TIMELINE}?q=web")
        self.assertIn(f'href="{TIMELINE}?q=web"', html)

    def test_results_follow_the_search_form_and_export_is_the_native_dropdown(self):
        html = self.client.get(TIMELINE, {"ip": "192.0.2.30"}).content.decode()
        self.assertIn('id="timeline-export"', html)
        self.assertIn("btn btn-purple dropdown-toggle", html)
        self.assertIn("export=csv", html)
        self.assertIn("export=json", html)
        self.assertLess(html.index('id="ip-history-search"'), html.index('id="timeline-results"'))
        # The investigation summary is a single card header; its panels are collapsed (not above the results).
        self.assertLess(html.index('id="investigation-summary"'), html.index('id="timeline-results"'))
        self.assertIn('<div class="collapse" id="investigation-details">', html)

    def test_invalid_query_is_presented_as_on_the_events_list(self):
        response = self.client.get(TIMELINE, {"q": '"unclosed'})
        messages = [str(m) for m in response.context["messages"]]
        self.assertEqual(len(messages), 1)  # NetBox's message (toast)
        self.assertTrue(messages[0].startswith("Invalid search query"))
        # ... and the reason in the empty results table, not a page-specific alert.
        self.assertNotContains(response, 'id="timeline-search-error"')
        self.assertNotContains(response, 'id="timeline-empty"')
        table = response.context["timeline_table"]
        self.assertEqual((len(table.rows), table.empty_text), (0, messages[0]))
        self.assertContains(response, 'id="timeline-results"')

    def test_landing_page_has_an_empty_state(self):
        self.assertContains(self.client.get(TIMELINE), 'id="timeline-empty"')

    def test_query_count_does_not_depend_on_page_size(self):
        counts = []
        for per_page in (1, 3):
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(TIMELINE, {"q": "web", "per_page": per_page})
            counts.append(len(ctx.captured_queries))
        self.assertEqual(counts[0], counts[1])


class EventListTests(TestCase):
    user_permissions = ["netbox_ip_history.view_historicalipevent"]

    def test_uses_netbox_list_template_with_syntax_help(self):
        response = self.client.get(EVENTS)
        self.assertEqual(response.status_code, 200)
        names = [template.name for template in response.templates]
        self.assertIn("generic/object_list.html", names)
        self.assertIn("inc/table_controls_htmx.html", names)  # NetBox's own table controls, not a copy
        self.assertContains(response, 'id="quicksearch"')
        self.assertContains(response, 'id="search-syntax-help"')

    def test_invalid_query_explains_itself_in_the_table(self):
        response = self.client.get(EVENTS, {"q": '"unclosed'}, headers={"HX-Request": "true"})
        self.assertContains(response, "Invalid search query")  # quick search (HTMX): the table says why
        response = self.client.get(EVENTS, {"q": '"unclosed'})
        messages = [str(m) for m in response.context["messages"]]
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("Invalid search query"))
        self.assertEqual(response.context["table"].empty_text, messages[0])


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class IPAddressTabTests(GrantMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.vrf = VRF.objects.create(name="prod", rd="65000:1")
        self.ip = IPAddress.objects.create(address="192.0.2.40/24", vrf=self.vrf)
        self.url = reverse("ipam:ipaddress_ip_history", args=[self.ip.pk])
        self.grant("ipaddress", ["view"], app_label="ipam")

    def test_tab_and_url_need_the_plugin_permission(self):
        self.assertEqual(self.client.get(self.url).status_code, 403)
        detail = self.client.get(self.ip.get_absolute_url()).content.decode()
        self.assertNotIn(self.url, detail)

    def test_tab_renders_the_layout_without_a_count_badge(self):
        self.grant("historicalipevent", ["view"])
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for marker in ('id="investigation-ownership"', 'id="timeline-table"', 'id="investigation-owners"',
                       'id="investigation-periods"', 'id="investigation-at-form"'):
            self.assertIn(marker, html)
        # The tab label carries no count (nothing is computed or revealed by the tab itself).
        tab = html[html.index(self.url):].split("</a>", 1)[0]
        self.assertNotIn("badge", tab)
        # The panel actions get only request/object/perms: their links are built from the IP address itself.
        self.assertIn(f'href="{TIMELINE}?ip=192.0.2.40&amp;vrf_id={self.vrf.pk}"', html)
        # The VRF the address history is scoped to, named as on NetBox's own breadcrumb for the address.
        self.assertIn("Timeline (prod (65000:1))", html)
        self.assertIn(f"/plugins/ip-history/compare/?ip=192.0.2.40&amp;vrf_id={self.vrf.pk}", html)

    def test_timeline_title_of_an_address_without_vrf(self):
        self.grant("historicalipevent", ["view"])
        unscoped = IPAddress.objects.create(address="192.0.2.41/24")
        url = reverse("ipam:ipaddress_ip_history", args=[unscoped.pk])
        self.assertContains(self.client.get(url), "Timeline (Global)")


@override_settings(LOGIN_REQUIRED=True, EXEMPT_VIEW_PERMISSIONS=[])
class AssetAddressesTests(GrantMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.grant("historicalasset", ["view"])
        self.asset = make_asset("vm-gone", 4242, deleted_time=T0)
        self.url = reverse("plugins:netbox_ip_history:historicalasset", args=[self.asset.pk])

    def service(self, rows, truncated=False):
        service = mock.Mock()
        service.asset_addresses.return_value = {"rows": rows, "truncated": truncated}
        return mock.patch("netbox_ip_history.views.recovery_service", return_value=service), service

    def test_addresses_come_from_the_identity_scoped_service(self):
        self.grant("historicalipevent", ["view"])
        patcher, service = self.service(
            [{"asset_pk": self.asset.pk, "ip_address": "192.0.2.50", "vrf_id": None, "vrf": "", "present": False}]
        )
        with patcher:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        (asset, user), _ = service.asset_addresses.call_args
        self.assertEqual((asset.pk, user), (self.asset.pk, self.user))
        service.recovery_lookup.assert_not_called()  # never a name lookup
        self.assertContains(response, "192.0.2.50")
        self.assertContains(response, "Associated IP addresses")
        self.assertContains(response, f'href="{TIMELINE}?mode=recovery&amp;q=vm-gone"')
        self.assertNotContains(response, 'id="asset-addresses-truncated"')
        for marker in ('id="asset-names"', 'id="asset-statuses"', 'id="asset-identifiers"'):
            self.assertContains(response, marker)

    def test_a_partial_list_says_so(self):
        patcher, _service = self.service(
            [{"asset_pk": self.asset.pk, "ip_address": "192.0.2.51", "vrf_id": None, "vrf": "", "present": False}],
            truncated=True,
        )
        with patcher:
            response = self.client.get(self.url)
        self.assertContains(response, 'id="asset-addresses-truncated"')
        self.assertContains(response, "the first 50 in address order are shown")

    def test_no_history_has_an_empty_state(self):
        self.grant("historicalipevent", ["view"])
        patcher, _service = self.service([])
        with patcher:
            response = self.client.get(self.url)
        self.assertContains(response, "No address recorded for this asset.")
        self.assertNotContains(response, 'id="asset-addresses-truncated"')

    def test_without_the_event_permission_the_empty_state_says_why(self):
        patcher, _service = self.service([])
        with patcher:
            response = self.client.get(self.url)
        self.assertNotContains(response, "No address recorded for this asset.")  # never a false "no address"
        self.assertContains(response, "Viewing the addresses requires permission to view IP history events.")

    def test_recovery_action_needs_the_event_permission(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, "?mode=recovery&amp;q=vm-gone")

    def test_a_hidden_name_still_lists_addresses_by_identity(self):
        self.grant("historicalipevent", ["view"])
        patcher, service = self.service([])
        with patcher, mock.patch("netbox_ip_history.views.redact_assets",
                                 side_effect=lambda assets, user: [setattr(a, "name", "") for a in assets]):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        service.asset_addresses.assert_called_once()
        self.assertNotContains(response, "q=vm-gone")  # the panel's link does not reveal the redacted name
