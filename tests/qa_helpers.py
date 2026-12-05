"""Shared helpers for the cross-component QA tests (P1-09). Synthetic data only (RFC 5737 / RFC 3849)."""

import uuid

from core.models import ObjectType
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from netbox.context_managers import event_tracking
from users.models import ObjectPermission

from netbox_ip_history.services.import_service import build_importer, run_import

from .helpers import make_source

__all__ = ("GrantMixin", "plugin_config", "run_csv", "tracked")


def plugin_config(**overrides):
    """A PLUGINS_CONFIG value with this plugin's settings overridden (use with override_settings)."""
    config = {**settings.PLUGINS_CONFIG.get("netbox_ip_history", {}), **overrides}
    return {**settings.PLUGINS_CONFIG, "netbox_ip_history": config}


def tracked(fn, username="operator"):
    """Run ``fn`` inside NetBox event tracking so IPAddress changes produce ObjectChanges."""
    request = RequestFactory().get("/")
    request.id = uuid.uuid4()
    request.user, _ = get_user_model().objects.get_or_create(username=username)
    with event_tracking(request):
        return fn()


def run_csv(data, source=None, **kwargs):
    """Live-import CSV bytes into ``source`` (a UTC generic CSV source by default)."""
    source = source or make_source("qa-csv", source_timezone="UTC")
    return run_import(source, build_importer(source, data), data=data, **kwargs)


class GrantMixin:
    """Grant ``self.user`` an ObjectPermission on a plugin (or other) model."""

    def grant(self, model, actions, constraints=None, app_label="netbox_ip_history"):
        permission = ObjectPermission.objects.create(
            name=f"qa-{app_label}-{model}-{'-'.join(actions)}-{uuid.uuid4().hex[:6]}",
            actions=list(actions),
            constraints=constraints,
        )
        permission.object_types.add(ObjectType.objects.get(app_label=app_label, model=model))
        permission.users.add(self.user)
        return permission
