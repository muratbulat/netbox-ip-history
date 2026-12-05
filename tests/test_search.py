"""
Tests for the ``enable_global_search`` setting and NetBox's global search.

Bug: with the setting off, the plugin's search indexes were not registered, but its rows in
NetBox's search cache stayed (or were written again later by processes still running with the
setting on). NetBox renders every search result through the result model's registered index, so
any such row made the whole global search page fail.

Each test simulates a NetBox process started with a given setting: the setting itself, the
indexes the plugin registers through its ``search.indexes`` resource in that process, and the
signal hooks it connects. Rows written by a process still running with the setting on (an RQ
worker, an un-restarted web worker, a deferred indexing batch) are simulated with
``write_as_enabled_process``. Nothing depends on how the host NetBox is configured.
"""

import importlib
import io
from unittest import mock

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.core.signals import request_started
from django.test import override_settings
from django.urls import reverse
from extras.models import CachedValue
from ipam.models import IPAddress
from netbox.registry import registry
from netbox.search.backends import search_backend
from tenancy.models import Tenant
from utilities.testing import TestCase

from netbox_ip_history import search, signals
from netbox_ip_history.models import HistoricalIPEvent, ImportSource
from netbox_ip_history.services import import_service

from .helpers import ip_change

PLUGIN_PREFIX = "netbox_ip_history."


def plugin_config(enabled):
    config = {**settings.PLUGINS_CONFIG.get("netbox_ip_history", {}), "enable_global_search": enabled}
    return {**settings.PLUGINS_CONFIG, "netbox_ip_history": config}


def label(model):
    return f"{model._meta.app_label}.{model._meta.model_name}"


def enabled_indexes():
    """The indexes a process started with global search enabled registers."""
    return {label(idx.model): idx for idx in (search.HistoricalIPEventIndex, search.ImportSourceIndex)}


def registered_indexes(enabled):
    """The indexes NetBox registers from the plugin's ``search.indexes`` resource in a process with this setting."""
    with override_settings(PLUGINS_CONFIG=plugin_config(enabled)):
        module = importlib.reload(search)
    return {label(idx.model): idx for idx in module.indexes}


def purge_hook_connected():
    return any(lookup[0] == signals._SEARCH_PURGE_UID for lookup, *_ in request_started.receivers)


class GlobalSearchTestBase(TestCase):
    def setUp(self):
        super().setUp()
        self.user.is_superuser = True
        self.user.save()
        self.addCleanup(importlib.reload, search)  # Back to the module as the host's setting defines it.
        self.addCleanup(signals.schedule_search_cache_purge)  # Back to the host's own hooks.
        self.start_process(enabled=True)

        self.ip = IPAddress.objects.create(address="192.0.2.70/24")
        ip_change("192.0.2.70/24")
        self.event = HistoricalIPEvent.objects.get(ip_address="192.0.2.70")
        # NetBox defers indexing past the response; cache synchronously for deterministic tests.
        search_backend.cache(self.ip)
        self.write_as_enabled_process(self.event)

    def start_process(self, enabled):
        """Switch to the state of a NetBox process started with this setting."""
        self.enterContext(override_settings(PLUGINS_CONFIG=plugin_config(enabled)))
        core = {k: v for k, v in registry["search"].items() if not k.startswith(PLUGIN_PREFIX)}
        self.patch_registry({**core, **registered_indexes(enabled)})
        signals.schedule_search_cache_purge()  # What importing signals does at start-up.

    def write_as_enabled_process(self, *objs):
        """Cache objects as a process still running with global search enabled would (RQ worker, old web worker)."""
        with (
            override_settings(PLUGINS_CONFIG=plugin_config(True)),
            mock.patch.dict(registry["search"], enabled_indexes()),
        ):
            for obj in objs:
                search_backend.cache([obj])

    def patch_registry(self, indexes):
        patcher = mock.patch.dict(registry["search"], indexes, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plugin_cache_rows(self):
        object_types = ContentType.objects.get_for_models(HistoricalIPEvent, ImportSource).values()
        return CachedValue.objects.filter(object_type__in=list(object_types))

    def other_cache_rows(self):
        object_types = ContentType.objects.get_for_models(HistoricalIPEvent, ImportSource).values()
        return CachedValue.objects.exclude(object_type__in=list(object_types))

    def global_search(self, q="192.0.2.70"):
        return self.client.get(reverse("search"), {"q": q})

    def as_regular_user(self, *permissions):
        self.user.is_superuser = False
        self.user.save()
        self.add_permissions(*permissions)


class GlobalSearchEnabledTests(GlobalSearchTestBase):
    """enable_global_search=True: plugin search keeps working exactly as before."""

    def test_indexes_are_registered(self):
        self.assertEqual({idx.model for idx in registered_indexes(True).values()}, {HistoricalIPEvent, ImportSource})

    def test_indexes_cache_their_fields(self):
        values = {field.name: field.value for field in search.HistoricalIPEventIndex.to_cache(self.event)}
        self.assertEqual(values["ip_address"], "192.0.2.70")

    def test_search_form_offers_plugin_object_types(self):
        with mock.patch.object(search_backend, "_object_types", None):
            self.assertContains(self.client.get(reverse("search")), label(HistoricalIPEvent))

    def test_no_cache_purge_is_scheduled(self):
        self.assertFalse(signals.schedule_search_cache_purge())
        self.assertFalse(purge_hook_connected())

    def test_global_search_returns_native_and_plugin_results(self):
        response = self.global_search()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertContains(response, self.event.get_absolute_url())
        self.assertTrue(self.plugin_cache_rows().exists())

    def test_new_events_are_indexed(self):
        with self.captureOnCommitCallbacks(execute=True):
            ip_change("192.0.2.71/24")
        event = HistoricalIPEvent.objects.get(ip_address="192.0.2.71")
        self.assertTrue(self.plugin_cache_rows().filter(object_id=event.pk).exists())

    def test_imported_events_are_indexed(self):
        CachedValue.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            import_service._index_for_search([self.event])
        self.assertTrue(self.plugin_cache_rows().filter(object_id=self.event.pk).exists())

    def test_search_results_respect_object_permissions(self):
        self.as_regular_user("ipam.view_ipaddress")
        response = self.global_search()
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertNotContains(response, self.event.get_absolute_url())

        self.add_permissions("netbox_ip_history.view_historicalipevent")
        self.assertContains(self.global_search(), self.event.get_absolute_url())

    def test_indexing_failure_does_not_break_the_ip_change(self):
        with (
            mock.patch.object(search_backend, "cache", side_effect=RuntimeError("search backend down")),
            self.assertLogs("netbox.plugins.netbox_ip_history", "WARNING"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            ip_change("192.0.2.71/24")
        self.assertTrue(HistoricalIPEvent.objects.filter(ip_address="192.0.2.71").exists())

    def test_import_indexing_failure_does_not_break_the_import(self):
        with (
            mock.patch.object(search_backend, "cache", side_effect=RuntimeError("search backend down")),
            self.assertLogs("netbox.plugins.netbox_ip_history", "WARNING"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            import_service._index_for_search([self.event])


class GlobalSearchDisabledTests(GlobalSearchTestBase):
    """enable_global_search=False: only this plugin's search is disabled; NetBox's own search works."""

    def setUp(self):
        super().setUp()  # Cache rows written while search was enabled, as on an upgraded system.
        self.start_process(enabled=False)

    def test_no_indexes_are_registered(self):
        self.assertEqual(registered_indexes(False), {})

    def test_search_form_offers_no_plugin_object_types(self):
        with mock.patch.object(search_backend, "_object_types", None):  # NetBox caches the choices per process.
            response = self.client.get(reverse("search"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, label(HistoricalIPEvent))
        self.assertNotContains(response, label(ImportSource))

    def test_lazy_reindex_skips_the_plugin(self):
        """`reindex --lazy` (run by NetBox's upgrade.sh) must not walk the event table."""
        search.purge_search_cache()
        out = io.StringIO()
        call_command("reindex", lazy=True, stdout=out)
        self.assertIn("ipam.ipaddress", out.getvalue())
        self.assertNotIn(PLUGIN_PREFIX, out.getvalue())
        self.assertFalse(self.plugin_cache_rows().exists())

    def test_cache_purge_is_scheduled(self):
        self.assertTrue(signals.schedule_search_cache_purge())
        self.assertTrue(purge_hook_connected())

    def test_first_request_purges_plugin_cache_and_native_search_works(self):
        response = self.global_search()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertNotContains(response, self.event.get_absolute_url())
        self.assertFalse(self.plugin_cache_rows().exists())
        self.assertFalse(purge_hook_connected(), "the purge runs once per process")

    def test_stale_rows_are_hidden_even_without_a_purge(self):
        """E.g. the purge failed, or the rows are in a schema the purge does not reach."""
        request_started.disconnect(dispatch_uid=signals._SEARCH_PURGE_UID)

        response = self.global_search()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertNotContains(response, self.event.get_absolute_url())

    def test_native_search_survives_rows_written_after_purge(self):
        self.assertEqual(self.global_search().status_code, 200)  # The one-time purge has run.
        self.assertFalse(self.plugin_cache_rows().exists())
        self.write_as_enabled_process(self.event)  # An RQ worker / old web worker still indexing.

        response = self.global_search()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertNotContains(response, self.event.get_absolute_url())

    def test_stale_importsource_row_is_hidden(self):
        self.assertEqual(self.global_search().status_code, 200)  # The one-time purge has run.
        self.write_as_enabled_process(self.event.source)  # The native source is named "NetBox".

        response = self.global_search("NetBox")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.event.source.get_absolute_url())

    def test_stale_rows_seen_by_a_search_are_purged_on_the_next_request(self):
        self.global_search()
        self.write_as_enabled_process(self.event)
        self.assertFalse(purge_hook_connected())

        self.global_search()  # Hides the late row and schedules another purge.
        self.assertTrue(purge_hook_connected())
        self.assertTrue(self.plugin_cache_rows().exists())

        self.global_search()
        self.assertFalse(self.plugin_cache_rows().exists())
        self.assertFalse(purge_hook_connected())

    def test_cleanup_never_deletes_unrelated_rows(self):
        tenant = Tenant.objects.create(name="tenant 192.0.2.70", slug="tenant-192-0-2-70")
        search_backend.cache(tenant)
        before = set(self.other_cache_rows().values_list("pk", flat=True))
        self.assertTrue(before)

        self.global_search()
        self.write_as_enabled_process(self.event, self.event.source)
        self.global_search()
        self.global_search()
        self.write_as_enabled_process(self.event)
        self.global_search()
        self.global_search()

        self.assertFalse(self.plugin_cache_rows().exists())
        self.assertEqual(set(self.other_cache_rows().values_list("pk", flat=True)), before)

    def test_reindexing_the_plugin_fails_cleanly(self):
        """No traceback: NetBox's own CommandError, which manage.py prints as a one-line message."""
        rows = self.plugin_cache_rows().count()
        with self.assertRaisesMessage(CommandError, "No indexers found"):
            call_command("reindex", "netbox_ip_history", stdout=io.StringIO())
        self.assertEqual(self.plugin_cache_rows().count(), rows)

    def test_a_worker_draining_a_deferred_batch_drops_stale_rows(self):
        """A batch queued by a process with search enabled, drained by a worker with it disabled."""
        source = self.event.source
        self.write_as_enabled_process(source)
        others = self.other_cache_rows().count()
        object_type = ContentType.objects.get_for_model(ImportSource)

        search_backend._apply_deferred_updates(cache_groups={object_type.pk: [source.pk]})

        self.assertFalse(self.plugin_cache_rows().filter(object_type=object_type, object_id=source.pk).exists())
        self.assertEqual(self.other_cache_rows().count(), others)

    def test_stale_rows_never_reach_the_missing_index(self):
        """The crash NetBox core has (NetBoxCoreRootCauseTests) cannot happen with the plugin's hook."""
        request_started.disconnect(dispatch_uid=signals._SEARCH_PURGE_UID)
        self.write_as_enabled_process(self.event, self.event.source)
        self.assertNotIn(label(HistoricalIPEvent), registry["search"])
        for q in ("192.0.2.70", "NetBox"):
            self.assertEqual(self.global_search(q).status_code, 200)

    def test_purge_keeps_other_cache_entries(self):
        ip_type = ContentType.objects.get_for_model(IPAddress)
        before = CachedValue.objects.filter(object_type=ip_type).count()
        self.assertGreater(search.purge_search_cache(), 0)
        self.assertEqual(CachedValue.objects.filter(object_type=ip_type).count(), before)

    def test_plugin_writes_no_new_cache_entries(self):
        search.purge_search_cache()
        with self.captureOnCommitCallbacks(execute=True):
            ip_change("192.0.2.71/24")
        self.assertFalse(self.plugin_cache_rows().exists())

    def test_plugin_does_not_call_the_search_backend(self):
        with mock.patch.object(search_backend, "cache") as cache, self.captureOnCommitCallbacks(execute=True):
            ip_change("192.0.2.71/24")
            import_service._index_for_search([self.event])
        cached = [obj for call in cache.call_args_list for obj in call.args[0]]
        self.assertFalse([obj for obj in cached if isinstance(obj, HistoricalIPEvent)])

    def test_permitted_users_do_not_see_plugin_results(self):
        self.as_regular_user("ipam.view_ipaddress", "netbox_ip_history.view_historicalipevent")
        request_started.disconnect(dispatch_uid=signals._SEARCH_PURGE_UID)

        response = self.global_search()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertNotContains(response, self.event.get_absolute_url())

    def test_users_without_permission_still_see_native_results(self):
        self.as_regular_user("ipam.view_ipaddress")
        response = self.global_search()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())


class GlobalSearchTransitionTests(GlobalSearchTestBase):
    """Toggling the setting (each step is a restart with the new value)."""

    def test_enabled_disabled_enabled(self):
        self.assertContains(self.global_search(), self.event.get_absolute_url())

        self.start_process(enabled=False)
        self.assertNotContains(self.global_search(), self.event.get_absolute_url())
        self.write_as_enabled_process(self.event)  # A worker not restarted yet.
        response = self.global_search()
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.event.get_absolute_url())
        with self.captureOnCommitCallbacks(execute=True):
            IPAddress.objects.create(address="192.0.2.72/24")
            ip_change("192.0.2.72/24")
        later = HistoricalIPEvent.objects.get(ip_address="192.0.2.72")

        self.start_process(enabled=True)
        self.assertFalse(purge_hook_connected())
        call_command("reindex", "netbox_ip_history", stdout=io.StringIO())  # Documented step after enabling.
        response = self.global_search("192.0.2.7")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ip.get_absolute_url())
        self.assertContains(response, self.event.get_absolute_url())
        self.assertContains(response, later.get_absolute_url())


class NetBoxCoreRootCauseTests(GlobalSearchTestBase):
    """
    NetBox 4.7 itself fails on a cached value whose model has no registered index (see
    docs/development/upstream/netbox-cachedvalue-display-attrs.md). If this starts failing,
    NetBox has fixed it upstream and the plugin's safeguards can be simplified.
    """

    def test_unregistered_index_with_cached_rows_breaks_the_search_page(self):
        self.patch_registry({k: v for k, v in registry["search"].items() if not k.startswith(PLUGIN_PREFIX)})
        with self.assertRaises(AttributeError):
            self.global_search()
