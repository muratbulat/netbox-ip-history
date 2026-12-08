import gettext
import re
from pathlib import Path

from django.test import SimpleTestCase
from django.utils import translation

import netbox_ip_history
from netbox_ip_history.forms import HistoricalIPEventFilterForm
from netbox_ip_history.models import HistoricalAsset, HistoricalIPEvent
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
        for language, expected in (("en", "Unbalanced quotes"), ("tr", "tırnak işaretleri eşleşmiyor")):
            with translation.override(language):
                with self.assertRaises(QuerySyntaxError) as raised:
                    parse('"web')
                # Messages are lazy: render them while the language is active.
                self.assertIn(expected, " ".join(str(m) for m in raised.exception.messages))

    def test_navigation_and_model_labels_are_translated(self):
        with translation.override("tr"):
            self.assertEqual(translation.gettext("IP History"), "IP Geçmişi")
            self.assertEqual(translation.gettext("Search syntax"), "Arama söz dizimi")
            self.assertEqual(
                translation.gettext("Search IP, hostname, MAC, VRF, tenant..."),
                "IP, ana bilgisayar adı, MAC, VRF, kiracı ara...",
            )
            self.assertEqual(str(HistoricalIPEvent._meta.verbose_name_plural), "IP geçmişi kayıtları")
            self.assertEqual(str(HistoricalAsset._meta.verbose_name), "geçmiş cihaz/VM kaydı")
            # docs/localization/tr-glossary.md: the agreed terms for the main concepts.
            for english, turkish in (
                ("Events", "Değişiklik Kayıtları"),
                ("Assets", "Cihazlar ve VM'ler"),
                ("Import Jobs", "İçe Aktarma İşlemleri"),
                ("Recovery lookup", "Geçmiş IP/cihaz sorgulama"),
                ("Confidence", "Güven düzeyi"),
                ("Data completeness", "Geçmiş kayıt kapsamı"),
                ("Ownership period", "IP kullanım dönemi"),
                ("Current ownership", "Güncel IP ataması"),
                ("Undated", "Tarih bilgisi yok"),
                ("Rollback", "Geri alma"),
            ):
                self.assertEqual(translation.gettext(english), turkish, english)
            self.assertEqual(translation.gettext("Owner changed"), "IP ataması değişti")
            # Users type the literal "Global" in the VRF filter and vrf:global, so the label stays "Global".
            self.assertEqual(translation.pgettext("ip history", "Global"), "Global")
            self.assertEqual(translation.pgettext("ip history", "Timeline"), "IP Geçmişi")
            # One English word, two UI roles: the contexts keep the right Turkish form for each.
            self.assertEqual(translation.pgettext("ip history", "Deleted"), "Silindi")
            self.assertEqual(translation.pgettext("asset filter", "Deleted"), "Silinmiş")
            self.assertEqual(translation.pgettext("filter fieldset", "Event"), "Kayıt")
            self.assertEqual(translation.pgettext("ip history", "Event"), "Kayıt türü")

    def test_evidence_levels_never_read_as_more_certain_than_the_source(self):
        """Inferred, uncertain and ambiguous evidence must not share a label with confirmed evidence."""
        with translation.override("tr"):
            levels = ("Confirmed", "Observed", "Inferred", "Ambiguous", "Uncertain")
            labels = {level: translation.gettext(level) for level in levels}
        self.assertEqual(len(set(labels.values())), len(labels), labels)
        for weaker in ("Inferred", "Ambiguous", "Uncertain"):
            self.assertNotIn("Doğrulanmış", labels[weaker].replace("Doğrulanmamış", ""))

    def test_netbox_core_translations_do_not_override_the_plugin(self):
        """Django prefers the catalogs of apps listed first, so NetBox's core catalog wins for any msgid it shares
        with the plugin. Plugin strings that NetBox also translates need a context (pgettext "ip history")."""
        with (LOCALE / "tr" / "LC_MESSAGES" / "django.mo").open("rb") as mo:
            catalog = gettext.GNUTranslations(mo)._catalog
        overridden = []
        with translation.override("tr"):
            for key, expected in catalog.items():
                if key == "" or isinstance(key, tuple):
                    continue
                context, _, msgid = key.rpartition("\x04")
                shown = translation.pgettext(context, msgid) if context else translation.gettext(msgid)
                if shown != expected:
                    overridden.append((key.replace("\x04", " | "), expected, shown))
        self.assertEqual(overridden, [])

    def test_every_entry_is_translated_and_keeps_its_placeholders_and_markup(self):
        po = (LOCALE / "tr" / "LC_MESSAGES" / "django.po").read_text(encoding="utf-8")
        self.assertNotRegex(po, r"(?m)^#, .*\bfuzzy\b", "fuzzy entries are not used at run time")
        with (LOCALE / "tr" / "LC_MESSAGES" / "django.mo").open("rb") as mo:
            catalog = gettext.GNUTranslations(mo)._catalog
        tokens = re.compile(r"%\(\w+\)[sd]|%[sd]|\{\w*(?:![rs])?\}|</?\w+>")
        entries = {}
        for key, translated in catalog.items():
            if key == "":
                continue
            msgid = (key[0] if isinstance(key, tuple) else key).split("\x04")[-1]
            entries.setdefault(msgid, []).append(translated)
        self.assertGreater(len(entries), 400)
        for msgid, translations in entries.items():
            for translated in translations:
                with self.subTest(msgid=msgid):
                    self.assertTrue(translated.strip(), "untranslated")
                    self.assertEqual(sorted(tokens.findall(msgid)), sorted(tokens.findall(translated)))
