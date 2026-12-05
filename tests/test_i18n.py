from pathlib import Path

from django.test import SimpleTestCase
from django.utils import translation

import netbox_ip_history
from netbox_ip_history.forms import HistoricalIPEventFilterForm
from netbox_ip_history.models import HistoricalIPEvent
from netbox_ip_history.services.query import QuerySyntaxError, parse

LOCALE = Path(netbox_ip_history.__file__).resolve().parent / "locale"


class TurkishLocalizationTests(SimpleTestCase):
    """The plugin ships a compiled Turkish catalogue; English stays the source language."""

    def test_turkish_catalogue_is_compiled_and_packaged(self):
        self.assertTrue((LOCALE / "tr" / "LC_MESSAGES" / "django.po").is_file())
        self.assertTrue((LOCALE / "tr" / "LC_MESSAGES" / "django.mo").is_file())

    def test_search_help_text_follows_the_ui_language(self):
        help_text = HistoricalIPEventFilterForm.base_fields["q"].help_text
        with translation.override("en"):
            self.assertIn("Words must all match", str(help_text))
        with translation.override("tr"):
            self.assertIn("Tüm kelimeler eşleşmelidir", str(help_text))

    def test_search_syntax_errors_follow_the_ui_language(self):
        for language, expected in (("en", "Unbalanced quotes"), ("tr", "dengesiz tırnak")):
            with translation.override(language):
                with self.assertRaises(QuerySyntaxError) as raised:
                    parse('"web')
                # Messages are lazy: render them while the language is active.
                self.assertIn(expected, " ".join(str(m) for m in raised.exception.messages))

    def test_navigation_and_model_labels_are_translated(self):
        with translation.override("tr"):
            self.assertEqual(translation.gettext("IP History"), "IP Geçmişi")
            self.assertEqual(translation.gettext("Search syntax"), "Arama sözdizimi")
            self.assertEqual(
                translation.gettext("Search IP, hostname, MAC, VRF, tenant..."),
                "IP, ana bilgisayar adı, MAC, VRF, kiracı ara...",
            )
            self.assertEqual(
                str(HistoricalIPEvent._meta.verbose_name_plural), "geçmiş IP olayları"
            )
