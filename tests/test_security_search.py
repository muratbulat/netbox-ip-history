"""Global search must not index current-inventory values of stored events (security review H1, search path)."""

from django.test import TestCase

from netbox_ip_history.choices import EventTypeChoices as E
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.search import HistoricalIPEventIndex
from netbox_ip_history.signals import get_native_source


def event(provenance, fingerprint):
    return HistoricalIPEvent.objects.create(
        timestamp="2026-01-01T00:00:00Z", ip_address="192.0.2.99", prefix_length=24, event_type=E.OBSERVED,
        source=get_native_source(), source_record_id="", owner_name="secret-dev", mac_address="00:00:5e:00:53:01",
        dns_name="www.example.com", identity_provenance=provenance, fingerprint=fingerprint,
    )


class SearchIndexTests(TestCase):
    def cached(self, instance):
        return {value.name: value.value for value in HistoricalIPEventIndex.to_cache(instance)}

    def test_current_provenance_names_are_not_indexed(self):
        values = self.cached(event("current", "obs-1"))
        self.assertNotIn("owner_name", values)
        self.assertNotIn("mac_address", values)
        self.assertEqual(values["dns_name"], "www.example.com")

    def test_historical_names_are_indexed(self):
        values = self.cached(event("changelog", "obs-2"))
        self.assertEqual(values["owner_name"], "secret-dev")
        self.assertEqual(values["mac_address"], "00:00:5e:00:53:01")
