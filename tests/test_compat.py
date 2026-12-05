"""The declared NetBox version window, checked with NetBox's own plugin validation."""

import os
import unittest

from core.exceptions import IncompatiblePluginError
from django.test import SimpleTestCase

from netbox_ip_history import NetBoxIPHistoryConfig

CEILING_LIFTED = bool(os.environ.get("NBIH_CEILING_LIFTED"))
LIFTED_REASON = "CI experimental lane lifts max_version on purpose (NBIH_CEILING_LIFTED)"


class NetBoxVersionWindowTests(SimpleTestCase):
    """``PluginConfig.validate`` is what ``settings.py`` calls with ``RELEASE.version``.

    It compares with ``packaging.version`` and rejects only ``current > max_version``, so a
    bare ``"4.7"`` ceiling would wrongly reject 4.7.1+ (``4.7.1 > 4.7``). The ceiling must
    therefore be a patch value above any 4.7.x release.
    """

    def validate(self, netbox_version):
        NetBoxIPHistoryConfig.validate({}, netbox_version)

    @unittest.skipIf(CEILING_LIFTED, LIFTED_REASON)
    def test_declared_window(self):
        self.assertEqual(NetBoxIPHistoryConfig.min_version, "4.7.0")
        self.assertEqual(NetBoxIPHistoryConfig.max_version, "4.7.99")

    def test_all_47x_patch_releases_accepted(self):
        for v in ("4.7.0", "4.7.1", "4.7.3", "4.7.6", "4.7.10", "4.7.99"):
            with self.subTest(version=v):
                self.validate(v)

    def test_47_dev_and_prerelease_of_later_patch_accepted(self):
        for v in ("4.7.7-dev", "4.7.1-beta1"):
            with self.subTest(version=v):
                self.validate(v)

    @unittest.skipIf(CEILING_LIFTED, LIFTED_REASON)
    def test_48_and_later_rejected(self):
        for v in ("4.8.0", "4.8.0-beta1", "4.8.0-dev", "4.8.1", "5.0.0"):
            with self.subTest(version=v), self.assertRaises(IncompatiblePluginError):
                self.validate(v)

    def test_older_than_minimum_rejected(self):
        for v in ("4.6.9", "4.7.0-beta1", "4.7.0-dev"):
            with self.subTest(version=v), self.assertRaises(IncompatiblePluginError):
                self.validate(v)
