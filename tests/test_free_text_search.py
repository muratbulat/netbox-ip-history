"""Free text search (``q``) for historical IP events: parser, ORM filter, UI list and REST API."""

import csv
import io
from datetime import UTC, datetime
from urllib.parse import urlencode

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from ipam.models import VRF
from utilities.testing import APITestCase
from utilities.testing import TestCase as NetBoxTestCase

from netbox_ip_history.filtersets import HistoricalIPEventFilterSet
from netbox_ip_history.models import HistoricalIPEvent, ImportSource
from netbox_ip_history.services.query import MAX_LENGTH, MAX_TERMS, QuerySyntaxError, Term, parse, search

from .qa_helpers import GrantMixin, plugin_config


def at(day, hour=12, minute=0):
    return datetime(2026, 1, day, hour, minute, tzinfo=UTC)


class ParserTests(SimpleTestCase):
    def test_empty_query_has_no_terms(self):
        self.assertEqual(parse(""), [])
        self.assertEqual(parse("   \t "), [])
        self.assertEqual(parse(None), [])

    def test_whitespace_separated_terms(self):
        self.assertEqual(parse("web  prod"), [Term("web"), Term("prod")])

    def test_phrase_and_negation(self):
        self.assertEqual(
            parse('"core switch" -"old rack" -lab'),
            [Term("core switch", phrase=True), Term("old rack", negated=True, phrase=True), Term("lab", negated=True)],
        )

    def test_qualifier_is_case_insensitive_and_supports_phrases_and_negation(self):
        self.assertEqual(
            parse('HOST:web -vrf:"blue net" hostname:db'),
            [
                Term("web", field="hostname"),
                Term("blue net", negated=True, field="vrf", phrase=True),
                Term("db", field="hostname"),
            ],
        )

    def test_unknown_field_is_a_plain_term(self):
        self.assertEqual(parse("raw_data:x"), [Term("raw_data:x")])
        self.assertEqual(parse("fingerprint:abc"), [Term("fingerprint:abc")])
        self.assertEqual(parse("custom_fields_snapshot:a"), [Term("custom_fields_snapshot:a")])

    def test_ipv6_and_mac_are_never_qualifiers(self):
        for token in ("2001:db8::1", "2001:db8::/32", "fe80::1", "aa:bb:cc:dd:ee:ff", "::1", "dead:beef::1"):
            with self.subTest(token=token):
                self.assertEqual(parse(token), [Term(token)])

    def test_ip_like_token_starting_with_allowlisted_word_is_an_ip(self):
        # A token that parses as an IPv6 address is never split into field:value, whatever its first hextet.
        self.assertEqual(parse("abcd::1"), [Term("abcd::1")])

    def test_errors(self):
        cases = [
            '"unbalanced',
            'host:"open',
            "host:",
            'host:""',
            "ip:10.0.0.0/33",
            "10.0.0.0/33",
            "ip:not-an-ip",
            "after:2026-13-01",
            "before:yesterday",
            "-",
            '-""',
            "x" * (MAX_LENGTH + 1),
            " ".join(f"t{i}" for i in range(MAX_TERMS + 1)),
        ]
        for text in cases:
            with self.subTest(text=text[:40]), self.assertRaises(QuerySyntaxError) as ctx:
                parse(text)
            self.assertTrue(ctx.exception.messages[0])

    def test_ipv6_zone_ids_are_rejected(self):
        for text in ("fe80::1%eth0", "fe80::%eth0/64", "ip:fe80::1%eth0", "-fe80::1%25"):
            with self.subTest(text=text), self.assertRaises(QuerySyntaxError):
                parse(text)
        self.assertEqual(parse("50%"), [Term("50%")])
        self.assertEqual(parse("foo:bar%x"), [Term("foo:bar%x")])

    def test_phrase_with_whitespace_is_not_an_ip(self):
        self.assertEqual(parse('"10.0.0.0/8 x"'), [Term("10.0.0.0/8 x", phrase=True)])
        self.assertEqual(parse('"10.0.0.0/33 x"'), [Term("10.0.0.0/33 x", phrase=True)])

    def test_limits_are_inclusive(self):
        self.assertEqual(len(parse(" ".join(f"t{i}" for i in range(MAX_TERMS)))), MAX_TERMS)
        self.assertEqual(len(parse("x" * MAX_LENGTH)), 1)

    def test_error_is_a_validation_error(self):
        from django.core.exceptions import ValidationError

        self.assertTrue(issubclass(QuerySyntaxError, ValidationError))


class SearchQuerysetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.csv = ImportSource.objects.create(name="CSV One", slug="csv-one", source_type="generic_csv")
        cls.php = ImportSource.objects.create(name="Corp phpIPAM", slug="corp-ipam", source_type="phpipam")
        cls.vrf = VRF.objects.create(name="LINKED", rd="65000:99")
        specs = {
            "web": {
                "source": cls.csv, "ip_address": "192.168.10.5", "hostname": "web-01", "dns_name": "web01.example.com",
                "description": "core switch uplink", "owner_name": "Alice Ops", "mac_address": "aa:bb:cc:dd:ee:01",
                "vrf_name": "BLUE", "vrf_rd": "65000:1", "tenant_name": "Acme", "site": "IST-1", "location": "Hall A",
                "role": "loopback", "device_name": "sw-core-1", "interface_name": "Gi0/1", "status": "active",
                "source_username": "alice", "source_scope_identifier": "sect-7", "event_type": "created",
                "timestamp": at(1),
            },
            "db": {
                "source": cls.csv, "ip_address": "192.168.11.7", "hostname": "db-01", "description": "old rack",
                "vrf_name": "RED", "tenant_name": "Globex", "site": "ANK-2", "virtual_machine_name": "vm-db",
                "status": "reserved", "source_username": "bob", "event_type": "hostname_changed", "timestamp": at(2),
            },
            "v6": {
                "source": cls.php, "ip_address": "2001:db8::10", "hostname": "v6-host", "description": "core router",
                "event_type": "deleted", "timestamp": at(3, 23, 30),
            },
            "other6": {
                "source": cls.php, "ip_address": "2001:db9::1", "hostname": "web-02", "event_type": "imported",
                "timestamp": at(4),
            },
            "linked": {
                "source": cls.php, "ip_address": "10.1.2.3", "vrf": cls.vrf, "hostname": "lnk", "event_type": "updated",
                "timestamp": at(5),
            },
        }
        cls.rows = {
            key: HistoricalIPEvent.objects.create(fingerprint=f"fts-{key}", **spec) for key, spec in specs.items()
        }

    def keys(self, text, queryset=None):
        qs = search(queryset if queryset is not None else HistoricalIPEvent.objects.all(), text)
        by_pk = {e.pk: k for k, e in self.rows.items()}
        return {by_pk[pk] for pk in qs.values_list("pk", flat=True)}

    def fs_keys(self, **params):
        qs = HistoricalIPEventFilterSet(QueryDict(urlencode(params, doseq=True)), HistoricalIPEvent.objects.all()).qs
        by_pk = {e.pk: k for k, e in self.rows.items()}
        return {by_pk[pk] for pk in qs.values_list("pk", flat=True)}

    def test_empty_query_returns_everything(self):
        self.assertEqual(self.keys(""), set(self.rows))
        self.assertEqual(self.keys("   "), set(self.rows))

    def test_single_plain_term_matches_text_fields_case_insensitively(self):
        cases = {
            "WEB-01": {"web"}, "web01.example": {"web"}, "uplink": {"web"}, "alice": {"web"},
            "dd:ee:01": {"web"}, "blue": {"web"}, "65000:1": {"web"}, "acme": {"web"}, "ist-1": {"web"},
            "sw-core": {"web"}, "vm-db": {"db"}, "gi0/1": {"web"}, "sect-7": {"web"}, "hostname_ch": {"db"},
            "corp phpipam": {"v6", "other6", "linked"}, "phpIPAM": {"v6", "other6", "linked"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.keys(text if " " not in text else f'"{text}"'), expected)

    def test_multi_token_and(self):
        self.assertEqual(self.keys("core"), {"web", "v6"})
        self.assertEqual(self.keys("core switch"), {"web"})
        self.assertEqual(self.keys("core switch v6"), set())

    def test_phrase_matches_whole_text(self):
        self.assertEqual(self.keys('"core switch"'), {"web"})
        self.assertEqual(self.keys('"switch core"'), set())

    def test_negation(self):
        self.assertEqual(self.keys("core -router"), {"web"})
        self.assertEqual(self.keys('-"old rack" -core'), {"other6", "linked"})
        self.assertEqual(self.keys("-host:web"), {"db", "v6", "linked"})

    def test_every_qualifier(self):
        cases = {
            "ip:192.168.10.5": {"web"}, "vrf:blue": {"web"}, "vrf:65000:1": {"web"}, "rd:65000": {"web"},
            "tenant:glob": {"db"}, "site:ank": {"db"}, "location:hall": {"web"}, "role:loop": {"web"},
            "host:db": {"db"}, "hostname:v6": {"v6"}, "dns:example": {"web"}, "mac:AA:BB": {"web"},
            "owner:alice": {"web"}, "device:sw-": {"web"}, "vm:vm-": {"db"}, "interface:gi0": {"web"},
            "status:reserv": {"db"}, "desc:rack": {"db"}, "description:router": {"v6"}, "user:bob": {"db"},
            "event:deleted": {"v6"}, "event:hostname": {"db"}, '"event:Hostname changed"': set(),
            'event:"hostname changed"': {"db"}, "source:csv": {"web", "db"},
            "source:corp-ipam": {"v6", "other6", "linked"},
            "source:phpipam": {"v6", "other6", "linked"}, "scope:sect": {"web"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.keys(text), expected)

    def test_vrf_global_uses_global_scope(self):
        self.assertEqual(self.keys("vrf:global"), {"v6", "other6"})
        self.assertEqual(self.keys("-vrf:global"), {"web", "db", "linked"})

    def test_full_ip_exact_including_noncanonical_ipv6(self):
        self.assertEqual(self.keys("2001:0DB8:0::10"), {"v6"})
        self.assertEqual(self.keys("192.168.10.5"), {"web"})

    def test_partial_ip_prefix(self):
        self.assertEqual(self.keys("192.168.1"), {"web", "db"})
        self.assertEqual(self.keys("192.168.10"), {"web"})
        self.assertEqual(self.keys("2001:db8"), {"v6"})
        self.assertEqual(self.keys("ip:192.168.11"), {"db"})

    def test_cidr_containment(self):
        self.assertEqual(self.keys("192.168.10.0/24"), {"web"})
        self.assertEqual(self.keys("192.168.0.0/16"), {"web", "db"})
        self.assertEqual(self.keys("ip:192.168.10.9/23"), {"web", "db"})
        self.assertEqual(self.keys("2001:db8::/32"), {"v6"})
        self.assertEqual(self.keys("2001:db8::/31"), {"v6", "other6"})
        self.assertEqual(self.keys("-10.0.0.0/8"), {"web", "db", "v6", "other6"})

    def test_cidr_with_quotes_in_value_is_parameterised(self):
        with self.assertRaises(QuerySyntaxError):
            parse("ip:\"10.0.0.0/8'; drop table x; --\"")
        for text, param in (("10.0.0.0/8", "10.0.0.0/8"), ("x'y", "%x'y%"), ("192.168.1", "192.168.1%")):
            with self.subTest(text=text):
                sql, params = search(HistoricalIPEvent.objects.all(), text).query.sql_with_params()
                self.assertIn(param, [str(p) for p in params])
                self.assertNotIn(text, sql)

    def test_phrase_with_ip_and_text_searches_text(self):
        self.assertEqual(self.keys('"10.0.0.0/8 x"'), set())
        self.assertEqual(self.keys('"core switch"'), {"web"})

    def test_partial_ipv6_with_leading_or_zero_hextets(self):
        self.assertEqual(self.keys("2001:0db8"), {"v6"})
        self.assertEqual(self.keys("2001:db8:0:0"), {"v6"})
        self.assertEqual(self.keys("2001:0DB8:0000"), {"v6"})
        self.assertEqual(self.keys("ip:2001:db8:0"), {"v6"})

    def test_behaviour_changes_from_previous_search(self):
        # An address with a prefix length is a network filter, not an exact host match.
        self.assertEqual(self.keys("10.1.2.9/24"), {"linked"})
        self.assertEqual(self.keys("10.1.2.3/24"), {"linked"})
        # Integer-encoded addresses (167838211 == 10.1.2.3) are not read as IPs in q.
        self.assertEqual(self.keys("167838211"), set())

    @timezone.override("UTC")
    def test_date_boundaries(self):
        self.assertEqual(self.keys("after:2026-01-03"), {"v6", "other6", "linked"})
        self.assertEqual(self.keys("before:2026-01-03"), {"web", "db"})
        self.assertEqual(self.keys("after:2026-01-02 before:2026-01-04"), {"db", "v6"})
        self.assertEqual(self.keys("after:2026-01-03T23:30:00Z"), {"v6", "other6", "linked"})
        self.assertEqual(self.keys("before:2026-01-03T23:30:00+00:00"), {"web", "db"})

    def test_naive_dates_use_current_time_zone(self):
        # v6 is at 2026-01-03 23:30 UTC = 2026-01-04 02:30 Istanbul (UTC+3).
        with timezone.override("Europe/Istanbul"):
            self.assertEqual(self.keys("after:2026-01-04 before:2026-01-04T03:00"), {"v6"})
            self.assertNotIn("v6", self.keys("before:2026-01-04"))
        with timezone.override("UTC"):
            self.assertIn("v6", self.keys("before:2026-01-04"))

    def test_filterset_q_combines_with_structured_filters(self):
        self.assertEqual(self.fs_keys(q="core"), {"web", "v6"})
        self.assertEqual(self.fs_keys(q="core", event_type="deleted"), {"v6"})
        self.assertEqual(self.fs_keys(q="host:web", source_id=self.php.pk), {"other6"})

    def test_filterset_invalid_q_matches_nothing(self):
        filterset = HistoricalIPEventFilterSet(QueryDict("q=%22open"), HistoricalIPEvent.objects.all())
        self.assertFalse(filterset.is_valid())
        self.assertIn("q", filterset.errors)
        self.assertFalse(filterset.qs.exists())


def _make_events():
    allowed = ImportSource.objects.create(name="allowed", slug="allowed", source_type="generic_csv")
    hidden = ImportSource.objects.create(name="hidden", slug="hidden", source_type="generic_csv")
    for i in range(30):
        HistoricalIPEvent.objects.create(
            source=allowed, ip_address=f"198.51.100.{i}", hostname=f"match-{i}", event_type="created",
            timestamp=at(1), fingerprint=f"ok-{i}",
        )
    HistoricalIPEvent.objects.create(
        source=allowed, ip_address="198.51.100.200", hostname="unrelated", event_type="created",
        timestamp=at(1), fingerprint="ok-x",
    )
    for i in range(5):
        HistoricalIPEvent.objects.create(
            source=hidden, ip_address=f"203.0.113.{i}", hostname=f"match-hidden-{i}", event_type="created",
            timestamp=at(1), fingerprint=f"hid-{i}",
        )


class SearchUITests(GrantMixin, NetBoxTestCase):
    url = "plugins:netbox_ip_history:historicalipevent_list"

    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})

    def get(self, **params):
        return self.client.get(reverse(self.url), params)

    def test_restricted_user_sees_only_permitted_matches(self):
        response = self.get(q="match", per_page=100)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["table"].page.paginator.count, 30)
        self.assertNotContains(response, "match-hidden")

    def test_source_qualifier_cannot_reveal_hidden_source(self):
        response = self.get(q="source:hidden", per_page=100)
        self.assertEqual(response.context["table"].page.paginator.count, 0)

    def test_ipv6_zone_id_is_an_error_not_a_500(self):
        for text in ("fe80::%eth0/64", "fe80::1%eth0"):
            with self.subTest(text=text):
                response = self.get(q=text)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["table"].page.paginator.count, 0)

    def test_pagination_keeps_q(self):
        response = self.get(q="match", per_page=10)
        self.assertEqual(response.context["table"].page.paginator.count, 30)
        self.assertContains(response, "q=match")
        page2 = self.get(q="match", per_page=10, page=3)
        self.assertEqual(len(page2.context["table"].page.object_list), 10)

    def test_invalid_query_shows_error_and_no_rows(self):
        response = self.get(q='"open')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["table"].page.paginator.count, 0)
        self.assertContains(response, "Unbalanced quotes")
        partial = self.client.get(reverse(self.url), {"q": '"open'}, HTTP_HX_REQUEST="true")
        self.assertEqual(partial.status_code, 200)
        self.assertContains(partial, "Unbalanced quotes")

    def test_csv_export_with_q_equals_filtered_set(self):
        response = self.get(q="match -match-1", export="table")
        rows = list(csv.reader(io.StringIO(response.content.decode())))[1:]
        expected = HistoricalIPEvent.objects.filter(source__slug="allowed", hostname__startswith="match-").exclude(
            hostname__contains="match-1"
        )
        self.assertEqual(len(rows), expected.count())
        self.assertEqual(len(rows), 19)

    def test_syntax_help_is_shown(self):
        response = self.get()
        self.assertContains(response, "Search syntax")
        self.assertContains(response, "after:2026-01-01")

    @override_settings(PLUGINS_CONFIG=plugin_config(enable_global_search=False))
    def test_works_with_global_search_disabled(self):
        response = self.get(q="ip:198.51.100.0/30", per_page=100)
        self.assertEqual(response.context["table"].page.paginator.count, 4)


class SearchAPITests(GrantMixin, APITestCase):
    def setUp(self):
        super().setUp()
        _make_events()
        self.grant("historicalipevent", ["view"], {"source__slug": "allowed"})
        self.url = reverse("plugins-api:netbox_ip_history-api:historicalipevent-list")

    def test_restricted_count(self):
        response = self.client.get(self.url, {"q": "match", "limit": 100}, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 30)

    def test_query_with_structured_filter(self):
        response = self.client.get(self.url, {"q": "198.51.100.0/28 -match-1", "event_type": "created"}, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 9)

    def test_source_qualifier_cannot_reveal_hidden_source(self):
        response = self.client.get(self.url, {"q": "source:hidden"}, **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 0)

    def test_ipv6_zone_id_is_400(self):
        for text in ("fe80::%eth0/64", "fe80::1%eth0"):
            with self.subTest(text=text):
                response = self.client.get(self.url, {"q": text}, **self.header)
                self.assertEqual(response.status_code, 400)
                self.assertIn("q", response.json())

    def test_invalid_query_is_400_with_message(self):
        response = self.client.get(self.url, {"q": "after:notadate"}, **self.header)
        self.assertEqual(response.status_code, 400)
        self.assertIn("q", response.json())
        self.assertIn("date", response.json()["q"][0].lower())
