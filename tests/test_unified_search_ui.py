"""
Unified search form of the Timeline page (Timeline | Recovery lookup in one input), the collapsed filters,
the compact statistics line, the recovery results table and the Events list search form.

Recovery results are mocked with contract-shaped rows (services/recovery.py is tested on its own); the view looks
the service up through ``views.recovery_service``. Synthetic RFC 5737 data only.
"""

from datetime import UTC, datetime
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from utilities.testing import TestCase

from netbox_ip_history.models import HistoricalIPEvent

from .helpers import make_source
from .qa_helpers import GrantMixin

TIMELINE = reverse("plugins:netbox_ip_history:timeline")
EVENTS = reverse("plugins:netbox_ip_history:historicalipevent_list")
VIEW = "netbox_ip_history.view_historicalipevent"
TL_PLACEHOLDER = "Search IP, hostname, MAC, VRF, tenant..."
RC_PLACEHOLDER = "IP address, VM name, device name, UUID, serial..."
T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 3, 5, 12, 30, tzinfo=UTC)


def make_row(**fields):
    row = {
        "ip_address": "192.0.2.10", "vrf_id": None, "vrf": "", "rd": "", "name": "web-01",
        "names": [{"name": "web-00", "first_seen": "2026-01-01T00:00:00", "last_seen": "2026-02-01T00:00:00",
                   "evidence": "change"}],
        "asset_type": "virtual_machine", "object_type": "virtualization.virtualmachine", "object_id": 7,
        "asset_pk": None, "cluster": "cluster-a", "site": "site-a", "tenant": "tenant-a",
        "interfaces": ["eth0"], "mac_addresses": ["00:00:5e:00:53:01"],
        "identifiers": [{"key": "vm_uuid", "value": "11111111-2222-4333-8444-555555555555", "provider": "hypervisor"}],
        "periods": [], "first_seen": T0, "last_seen": T1, "last_confirmed": T1, "assigned_at": T0,
        "released_at": None, "ended_at": None, "end_exact": True, "present": True, "deleted": None,
        "ownership": "confirmed", "confidence": "strong",
        "held_at": None,
    }
    row.update(fields)
    return row


def make_result(rows, kind="ip", **fields):
    result = {
        "query": "192.0.2.10", "kind": kind, "error": "", "at": None, "truncated": False, "rows": rows,
        "ip_address": "192.0.2.10", "vrfs": [], "scope_vrf_id": None,
    }
    result.update(fields)
    return result


class FakeRecovery:
    """Stands in for services.recovery: records the calls and returns a prepared result."""

    def __init__(self, result=None, kind="ip", message=""):
        self.result = result
        self.kind = kind
        self.message = message
        self.calls = []

    def classify_recovery_query(self, text):
        text = (text or "").strip()
        if not text:
            return "empty", ""
        return (self.kind, self.message or text)

    def recovery_lookup(self, text, user, at=None, vrf_id=None):
        self.calls.append({"text": text, "at": at, "vrf_id": vrf_id, "user": user})
        return self.result


def patched(fake):
    return mock.patch("netbox_ip_history.views.recovery_service", return_value=fake)


class UITestCase(TestCase):
    user_permissions = [VIEW]

    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()

    def recovery(self, fake, **params):
        with patched(fake):
            return self.client.get(TIMELINE, {"mode": "recovery", **params})


class SearchFormTests(UITestCase):
    def test_default_is_timeline_mode_with_one_shared_input(self):
        response = self.client.get(TIMELINE)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(response.context["search_mode"], "timeline")
        form = html[html.index('id="ip-history-search"'):html.index("</form>", html.index('id="ip-history-search"'))]
        self.assertEqual(form.count('name="q"'), 1)
        self.assertEqual(html.count('type="search"'), 1)
        self.assertIn(f'placeholder="{TL_PLACEHOLDER}"', html)
        self.assertIn('id="ip-history-mode-timeline" value="timeline" autocomplete="off" checked', html)
        self.assertNotIn("Free text search", html)
        self.assertNotIn("Free Text Search", html)
        self.assertNotIn('id="asset-lookup-form"', html)
        for marker in ('id="ip-history-clear"', 'id="ip-history-search-help-toggle"', 'id="search-syntax-help"',
                       'id="ip-history-filters-toggle"'):
            self.assertIn(marker, html)

    def test_at_field_exists_only_for_recovery_mode_and_never_defaults_to_now(self):
        html = self.client.get(TIMELINE).content.decode()
        tag = html[html.index('id="ip-history-at"'):].split(">", 1)[0]
        self.assertIn("d-none", tag)
        self.assertIn("disabled", tag)  # not submitted in timeline mode
        self.assertIn('value=""', tag)
        response = self.recovery(FakeRecovery(make_result([])))
        html = response.content.decode()
        tag = html[html.index('id="ip-history-at"'):].split(">", 1)[0]
        self.assertNotIn("d-none", tag)
        self.assertNotIn("disabled", tag)
        self.assertIn('value=""', tag)
        self.assertEqual(response.context["search_at_form"]["at"].value() or "", "")

    def test_recovery_mode_placeholder_and_help(self):
        response = self.recovery(FakeRecovery(make_result([])))
        html = response.content.decode()
        self.assertEqual(response.context["search_mode"], "recovery")
        self.assertIn(f'placeholder="{RC_PLACEHOLDER}"', html)
        self.assertIn('id="ip-history-mode-recovery" value="recovery" autocomplete="off" checked', html)
        self.assertIn('id="search-help-recovery"', html)
        self.assertNotIn('id="ip-history-filters-toggle"', html)
        self.assertNotIn('id="timeline-filters"', html)

    def test_the_script_is_plugin_scoped_and_the_page_has_no_custom_css(self):
        html = self.client.get(TIMELINE).content.decode()
        self.assertIn("netbox_ip_history/search_form.js", html)
        self.assertNotIn("<style", html)
        self.assertNotIn("style=", html[html.index('id="ip-history-search"'):html.index("</form>")])

    def test_mode_switch_keeps_the_query_and_drops_recovery_only_parameters(self):
        response = self.client.get(TIMELINE, {"q": "host:web"})
        self.assertContains(response, 'value="host:web"')
        response = self.recovery(FakeRecovery(make_result([])), q="host:web")
        self.assertContains(response, 'value="host:web"')
        # Back in timeline mode: mode and at are not applied or kept.
        response = self.client.get(TIMELINE, {"mode": "timeline", "q": "host:web", "at": "2026-03-01T10:00"})
        self.assertEqual(response.context["search_mode"], "timeline")
        self.assertNotContains(response, "2026-03-01T10:00")
        clear = parse_qs(urlsplit(response.context["search_clear_url"]).query)
        self.assertEqual(clear, {})

    def test_enter_submits_one_get_form(self):
        html = self.client.get(TIMELINE).content.decode()
        self.assertIn('<form method="get" action="/plugins/ip-history/timeline/" role="search"', html)
        self.assertIn('type="submit" class="btn btn-primary"', html[html.index('id="ip-history-search"'):])


class FilterTests(UITestCase):
    def setUp(self):
        super().setUp()
        source = make_source()
        for index, (ip, event_type) in enumerate((("198.51.100.5", "assigned"), ("198.51.100.6", "released"))):
            HistoricalIPEvent.objects.create(
                source=source, ip_address=ip, event_type=event_type, timestamp=T0, owner_name=f"host-{index}",
                fingerprint=f"ui-{index}",
            )

    def test_filters_are_collapsed_by_default_and_when_active(self):
        for params in ({}, {"event_type": "assigned", "owner": "host-0"}):
            html = self.client.get(TIMELINE, params).content.decode()
            self.assertIn('<div class="collapse" id="timeline-filters">', html)
            self.assertIn('aria-expanded="false" aria-controls="timeline-filters"', html)

    def test_active_filter_count_is_shown_on_the_button(self):
        response = self.client.get(TIMELINE, {"event_type": "assigned", "owner": "host-0", "q": "host"})
        self.assertEqual(response.context["filter_count"], 2)  # q is not a filter
        html = response.content.decode()
        self.assertIn('id="ip-history-filter-count">2</span>', html)
        self.assertNotIn('id="ip-history-filter-count"', self.client.get(TIMELINE).content.decode())

    def test_filter_values_persist_in_the_panel(self):
        response = self.client.get(TIMELINE, {"owner": "host-0", "oldest_first": "on", "source": "lab-csv"})
        html = response.content.decode()
        panel = html[html.index('id="timeline-filters"'):]
        self.assertIn('value="host-0"', panel)
        self.assertIn('value="lab-csv"', panel)
        self.assertRegex(panel, r'name="oldest_first"[^>]*checked')
        self.assertEqual(response.context["total"], 1)

    def test_apply_and_reset_are_inside_the_panel(self):
        html = self.client.get(TIMELINE).content.decode()
        panel = html[html.index('id="timeline-filters"'):]
        self.assertIn('id="timeline-filters-apply"', panel)
        self.assertIn('id="timeline-filters-reset"', panel)

    def test_clear_keeps_filters_and_reset_keeps_the_query(self):
        response = self.client.get(TIMELINE, {"q": "host", "event_type": "assigned", "per_page": "25"})
        clear = parse_qs(urlsplit(response.context["search_clear_url"]).query)
        self.assertEqual(clear, {"event_type": ["assigned"], "per_page": ["25"]})
        self.assertEqual(response.context["search_reset_url"], f"{TIMELINE}?q=host")
        reset = f'href="{TIMELINE}?q=host" class="btn btn-outline-secondary" id="timeline-filters-reset"'
        self.assertContains(response, reset)

    def test_filters_are_not_applied_in_recovery_mode_and_the_page_says_so(self):
        fake = FakeRecovery(make_result([]))
        response = self.recovery(fake, q="192.0.2.10", owner="host-0", page="2")
        self.assertContains(response, 'id="recovery-ignored-note"')
        self.assertContains(response, "are not applied in recovery lookup")
        self.assertEqual(len(fake.calls), 1)
        self.assertNotContains(self.recovery(FakeRecovery(make_result([])), q="192.0.2.10"), "recovery-ignored-note")

    def test_vrf_scope_badge_and_exports_still_work(self):
        response = self.client.get(TIMELINE, {"ip": "198.51.100.5", "vrf_id": "999999"})
        self.assertContains(response, "VRF scope: unavailable")
        response = self.client.get(TIMELINE, {"ip": "198.51.100.5"})
        self.assertContains(response, "export=csv")
        self.assertContains(response, "export=json")
        self.assertContains(response, "Compare sources")
        self.assertEqual(self.client.get(TIMELINE, {"ip": "198.51.100.5", "export": "csv"}).status_code, 200)

    def test_pagination_is_preserved_in_search_results(self):
        response = self.client.get(TIMELINE, {"q": "host", "per_page": "1"})
        self.assertContains(response, "q=host")
        self.assertEqual(response.context["total"], 2)


class StatsTests(UITestCase):
    def setUp(self):
        super().setUp()
        source = make_source()
        for index, stamp in enumerate((T0, T1)):
            HistoricalIPEvent.objects.create(
                source=source, ip_address="198.51.100.20", event_type="assigned", timestamp=stamp,
                owner_name="host", fingerprint=f"stats-{index}",
            )

    def test_one_compact_line_with_full_timestamps_in_titles(self):
        response = self.client.get(TIMELINE, {"ip": "198.51.100.20"})
        html = response.content.decode()
        header = html[html.index('id="timeline-results"'):].split("</h2>", 1)[0]
        self.assertIn('id="timeline-total">2</span>', header)
        line = header[header.index('id="timeline-stats"'):]
        for text in ("Sources", "First seen", "Last seen", "2026-03-01 10:00", "2026-03-05 12:30"):
            self.assertIn(text, line)
        self.assertIn('title="2026-03-01 10:00:00', line)
        self.assertNotIn("h2 mb-0", html)  # the four statistic cards are gone
        self.assertNotIn("card card-body", html)
        # The statistics are part of the results card header (NetBox card markup), not cards of their own.
        self.assertEqual(html.count('id="timeline-stats"'), 1)

    def test_search_results_show_the_same_line(self):
        response = self.client.get(TIMELINE, {"q": "host"})
        self.assertContains(response, 'id="timeline-stats"')
        self.assertContains(response, 'id="timeline-results"')

    def test_no_stats_in_recovery_mode_or_without_a_query(self):
        self.assertNotContains(self.client.get(TIMELINE), 'id="timeline-stats"')
        self.assertNotContains(self.recovery(FakeRecovery(make_result([])), q="192.0.2.10"), 'id="timeline-stats"')


class InvestigationCompactTests(UITestCase):
    def test_summary_line_and_details_collapse(self):
        source = make_source()
        HistoricalIPEvent.objects.create(
            source=source, ip_address="198.51.100.30", event_type="assigned", timestamp=T0, owner_name="host-30",
            fingerprint="inv-0",
        )
        html = self.client.get(TIMELINE, {"ip": "198.51.100.30"}).content.decode()
        self.assertIn('id="investigation-summary"', html)
        self.assertIn("1 historical owner", html)
        self.assertIn('<div class="collapse" id="investigation-details">', html)
        for marker in ('id="investigation-at-form"', 'id="investigation-coverage"', 'id="investigation-owners"'):
            self.assertIn(marker, html)
        self.assertLess(html.index('id="investigation-summary"'), html.index('id="investigation-details"'))

    def test_point_in_time_result_expands_the_details(self):
        html = self.client.get(TIMELINE, {"ip": "198.51.100.30", "at": "2026-03-02T00:00"}).content.decode()
        self.assertIn('class="collapse show" id="investigation-details"', html)


class RecoveryResultTests(UITestCase):
    def test_unknown_vrf_still_reports_invalid_syntax(self):
        # Review F3: a hidden or unknown VRF must not swallow the syntax error (real service).
        response = self.client.get(TIMELINE, {"mode": "recovery", "q": "host:web", "vrf_id": "999999"})
        self.assertContains(response, 'id="recovery-error"')
        response = self.client.get(TIMELINE, {"mode": "recovery", "q": "web-01", "vrf_id": "999999"})
        self.assertEqual(response.context["lookup"]["kind"], "asset")

    def test_ongoing_only_for_a_period_without_an_end(self):
        # Review F2: an inexactly ended period of a present asset is not "ongoing".
        ended = make_row(name="ended-01", released_at=None, ended_at=T1, end_exact=False, present=True)
        response = self.recovery(FakeRecovery(make_result([ended])), q="192.0.2.10")
        self.assertNotContains(response, "ongoing")
        self.assertContains(response, "≤ ")
        open_row = make_row(name="open-01", released_at=None, ended_at=None, present=True)
        self.assertContains(self.recovery(FakeRecovery(make_result([open_row])), q="192.0.2.10"), "ongoing")
        gone = make_row(name="gone-01", released_at=None, ended_at=None, present=False)
        response = self.recovery(FakeRecovery(make_result([gone])), q="192.0.2.10")
        self.assertNotContains(response, "ongoing")
        self.assertContains(response, "no release recorded")

    def test_empty_query_shows_no_results(self):
        fake = FakeRecovery(make_result([]), kind="empty")
        response = self.recovery(fake)
        self.assertEqual(fake.calls, [])
        self.assertNotContains(response, 'id="asset-lookup-results"')

    def test_ip_query_renders_one_table_with_all_candidates(self):
        rows = [
            make_row(name="web-01", asset_pk=11, ownership="ambiguous", confidence="weak"),
            make_row(name="web-02", vrf_id=3, vrf="prod", rd="65000:3", asset_pk=None, ownership="inferred",
                     confidence="low", present=False,
                     deleted={"time": T1, "by": "alice", "change_id": 5}),
        ]
        fake = FakeRecovery(make_result(
            rows, vrfs=[{"vrf_id": None, "vrf": "", "rd": "", "candidates": 1},
                        {"vrf_id": 3, "vrf": "prod", "rd": "65000:3", "candidates": 1}],
        ))
        response = self.recovery(fake, q="192.0.2.10")
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fake.calls[0]["text"], "192.0.2.10")
        self.assertEqual(html.count('id="recovery-table"'), 1)
        # One NetBox table (BaseTable rendered with inc/table.html), not orderable.
        self.assertIn('<table class="table table-hover object-list" id="recovery-rows">', html)
        for header in ("IP address", "Asset name", "Type", "VRF", "Cluster", "Ownership period", "Inventory status",
                       "Evidence"):
            self.assertRegex(html, rf"<th[^>]*>{header}</th>")
        self.assertNotIn("?sort=", html)
        self.assertEqual(html.count('data-bs-target="#recovery-details-'), 4)  # row toggle + accordion, per row
        self.assertContains(response, "web-01")
        self.assertContains(response, "web-02")  # no candidate is hidden
        self.assertContains(response, "Ambiguous")
        self.assertContains(response, 'id="recovery-ambiguous"')
        self.assertContains(response, "Deleted")
        self.assertContains(response, "alice")
        self.assertContains(response, "Present")
        self.assertContains(response, "does not know whether a backup")
        self.assertEqual(html.count("data-recovery-row="), 2)

    def test_copy_buttons_use_the_native_pattern(self):
        response = self.recovery(FakeRecovery(make_result([make_row()])), q="192.0.2.10")
        for target in ("#lookup-name-1", "#lookup-ident-1-1", "#lookup-mac-1-1"):
            self.assertContains(response, f'data-clipboard-target="{target}"')
        self.assertContains(response, "copy-content")
        self.assertContains(response, "11111111-2222-4333-8444-555555555555")
        self.assertContains(response, "00:00:5e:00:53:01")

    def test_asset_link_only_with_asset_pk(self):
        asset_url = reverse("plugins:netbox_ip_history:historicalasset", args=[11])
        with_pk = self.recovery(FakeRecovery(make_result([make_row(asset_pk=11)])), q="192.0.2.10")
        self.assertContains(with_pk, f'href="{asset_url}"')
        without = self.recovery(FakeRecovery(make_result([make_row(asset_pk=None)])), q="192.0.2.10")
        self.assertNotContains(without, asset_url)
        timeline = f"{TIMELINE}?ip=192.0.2.10"
        self.assertContains(without, f'href="{timeline}"')

    def test_vrf_chips_narrow_by_vrf_id(self):
        fake = FakeRecovery(make_result(
            [make_row(vrf_id=3, vrf="prod")],
            vrfs=[{"vrf_id": 3, "vrf": "prod", "rd": "", "candidates": 1},
                  {"vrf_id": 4, "vrf": "lab", "rd": "", "candidates": 1}],
        ))
        response = self.recovery(fake, q="192.0.2.10")
        self.assertContains(response, 'id="recovery-vrf-contexts"')
        self.assertContains(response, "vrf_id=3")
        self.assertContains(response, "vrf_id=4")

    def test_unknown_vrf_id_gives_the_empty_state_without_a_lookup(self):
        fake = FakeRecovery(make_result([make_row()]))
        response = self.recovery(fake, q="192.0.2.10", vrf_id="999999")
        self.assertEqual(fake.calls, [])
        self.assertContains(response, "No history recorded for this address.")

    def test_valid_vrf_id_is_passed_to_the_service(self):
        from ipam.models import VRF

        vrf = VRF.objects.create(name="synthetic")
        fake = FakeRecovery(make_result([]))
        self.recovery(fake, q="192.0.2.10", vrf_id=str(vrf.pk))
        self.assertEqual(fake.calls[0]["vrf_id"], vrf.pk)

    def test_at_is_passed_in_the_active_time_zone_and_shows_held_rows(self):
        rows = [make_row(name="web-01", held_at=True), make_row(name="web-02", held_at=False)]
        fake = FakeRecovery(make_result(rows, at=T1))
        response = self.recovery(fake, q="192.0.2.10", at="2026-03-05T12:30")
        self.assertIsNotNone(fake.calls[0]["at"])
        self.assertContains(response, "Held at that time")
        self.assertContains(response, "Did not hold it then")
        self.assertContains(response, 'value="2026-03-05T12:30"')

    def test_several_holders_at_the_requested_time_are_candidates(self):
        rows = [make_row(name="web-01", held_at=True), make_row(name="web-02", held_at=True)]
        response = self.recovery(FakeRecovery(make_result(rows, at=T1)), q="192.0.2.10", at="2026-03-05T12:30")
        self.assertTrue(response.context["lookup_ambiguous"])
        self.assertContains(response, 'id="recovery-ambiguous"')

    def test_invalid_time_is_a_form_error_and_not_looked_up(self):
        fake = FakeRecovery(make_result([make_row()]))
        response = self.recovery(fake, q="192.0.2.10", at="not-a-date")
        self.assertEqual(fake.calls, [])
        self.assertContains(response, "Enter a valid date/time")

    def test_invalid_syntax_shows_the_service_message(self):
        fake = FakeRecovery(make_result([]), kind="invalid", message="Enter a plain name or a full address.")
        fake.result = make_result([], kind="invalid", error="Enter a plain name or a full address.")
        response = self.recovery(fake, q="192.0.2.999/99")
        self.assertContains(response, 'id="recovery-error"')
        self.assertContains(response, "Enter a plain name or a full address.")
        self.assertNotContains(response, 'id="recovery-table"')

    def test_no_match_has_a_native_empty_state(self):
        response = self.recovery(FakeRecovery(make_result([], kind="asset", query="nope")), q="nope")
        self.assertContains(response, "No matching asset found in the recorded history.")
        response = self.recovery(FakeRecovery(make_result([])), q="192.0.2.99")
        self.assertContains(response, "No history recorded for this address.")

    def test_truncated_result_is_flagged(self):
        response = self.recovery(FakeRecovery(make_result([make_row()], truncated=True)), q="192.0.2.10")
        self.assertContains(response, "The result is truncated; refine the search.")

    def test_details_list_aliases_with_evidence(self):
        response = self.recovery(FakeRecovery(make_result([make_row()])), q="192.0.2.10")
        self.assertContains(response, 'id="recovery-details-1"')
        self.assertContains(response, "web-00")
        self.assertContains(response, "Confirmed (change log)")
        self.assertContains(response, "cluster-a")

    def test_data_is_escaped(self):
        row = make_row(name="<script>alert(1)</script>")
        response = self.recovery(FakeRecovery(make_result([row])), q="192.0.2.10")
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_legacy_asset_parameter_opens_recovery_mode(self):
        fake = FakeRecovery(make_result([make_row()], kind="asset"), kind="asset")
        with patched(fake):
            response = self.client.get(TIMELINE, {"asset": "web-01", "at": "2026-03-05T12:30"})
        self.assertEqual(response.context["search_mode"], "recovery")
        self.assertEqual(fake.calls[0]["text"], "web-01")
        self.assertContains(response, 'value="web-01"')
        self.assertContains(response, 'id="recovery-table"')

    def test_legacy_parameter_with_the_real_service_and_no_match(self):
        # The real recovery service: no match is an empty state, never an error.
        response = self.client.get(TIMELINE, {"asset": "no-such-asset"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No matching asset found")


class TurkishTests(UITestCase):
    def get(self, params):
        return self.client.get(TIMELINE, params, headers={"accept-language": "tr"})

    def test_timeline_form_is_translated(self):
        response = self.get({})
        self.assertContains(response, "IP, ana bilgisayar adı, MAC, VRF, kiracı ara...")
        self.assertContains(response, "Filtreler")
        self.assertContains(response, "Filtreleri sıfırla")

    def test_recovery_form_and_table_are_translated(self):
        with patched(FakeRecovery(make_result([make_row()]))):
            response = self.client.get(TIMELINE, {"mode": "recovery", "q": "192.0.2.10"},
                                       headers={"accept-language": "tr"})
        self.assertContains(response, "IP adresi, VM adı, cihaz adı, UUID, seri no...")
        self.assertContains(response, "IP kullanım dönemi")
        self.assertContains(response, "Envanter durumu")
        self.assertNotRegex(response.content.decode(), r"<th[^>]*>Ownership period</th>")


class EventListTests(UITestCase):
    def test_event_list_uses_the_compact_form_without_a_mode_selector(self):
        html = self.client.get(EVENTS).content.decode()
        self.assertNotIn('id="ip-history-search"', html)  # NetBox's quick search is the search field
        self.assertEqual(html.count('type="search"'), 1)
        self.assertIn('id="quicksearch"', html)
        self.assertNotIn('id="ip-history-modes"', html)
        self.assertNotIn('id="ip-history-at"', html)
        self.assertNotIn('id="ip-history-filters-toggle"', html)  # the native Filters tab is used
        for marker in ('id="object-list-tab"', 'id="filters-form-tab"', "ObjectTable_config", 'id="object_list"'):
            self.assertIn(marker, html)

    def test_event_list_search_keeps_filters_and_the_table_state(self):
        source = make_source()
        HistoricalIPEvent.objects.create(
            source=source, ip_address="198.51.100.40", event_type="assigned", timestamp=T0, owner_name="host-40",
            fingerprint="ev-0",
        )
        response = self.client.get(EVENTS, {"q": "host-40", "event_type": "assigned", "per_page": "10"})
        # Both are applied filters of NetBox's list (removable badges); the filter form keeps the event type.
        self.assertIn("event_type", response.context["filter_form"].changed_data)
        self.assertIn("q", response.context["filter_form"].changed_data)
        clear = parse_qs(urlsplit(response.context["search_clear_url"]).query)
        self.assertEqual(clear, {"event_type": ["assigned"], "per_page": ["10"]})
        self.assertEqual(response.context["table"].page.paginator.count, 1)


class RestrictedUserTests(GrantMixin, TestCase):
    user_permissions = []

    def setUp(self):
        super().setUp()
        allowed, hidden = make_source("allowed"), make_source("hidden")
        for source, owner in ((allowed, "visible-host"), (hidden, "secret-host")):
            HistoricalIPEvent.objects.create(
                source=source, ip_address="198.51.100.50", event_type="assigned", timestamp=T0, owner_name=owner,
                fingerprint=f"restricted-{source.slug}",
            )
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})

    def test_new_templates_show_only_visible_events(self):
        for params in ({"ip": "198.51.100.50"}, {"q": "host"}, {}):
            response = self.client.get(TIMELINE, params)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "secret-host")
        stats = self.client.get(TIMELINE, {"ip": "198.51.100.50"})
        self.assertEqual(stats.context["total"], 1)
        self.assertContains(stats, "visible-host")

    def test_recovery_mode_requires_the_event_permission_and_passes_the_user(self):
        fake = FakeRecovery(make_result([]))
        response = self.recovery_get(fake, q="198.51.100.50")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fake.calls[0]["user"], self.user)

    def recovery_get(self, fake, **params):
        with patched(fake):
            return self.client.get(TIMELINE, {"mode": "recovery", **params})

    def test_without_permission_both_modes_are_denied(self):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user).delete()
        self.assertEqual(self.client.get(TIMELINE).status_code, 403)
        self.assertEqual(self.recovery_get(FakeRecovery(make_result([])), q="x").status_code, 403)
        self.assertEqual(self.client.get(TIMELINE, {"asset": "x"}).status_code, 403)

