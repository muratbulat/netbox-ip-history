"""Real-time capture of NetBox Device and VirtualMachine changes into the asset lifecycle store."""

import logging

from django.db import transaction
from netbox.plugins import get_plugin_config

logger = logging.getLogger("netbox.plugins.netbox_ip_history")

__all__ = ("DISPATCH_UID", "asset_change_receiver", "connect")

DISPATCH_UID = "netbox_ip_history_asset_objectchange"


def asset_change_receiver(sender, instance, **kwargs):
    """Record a Device/VirtualMachine ObjectChange as asset lifecycle (post_save of core.ObjectChange)."""
    from .services.assets import apply_asset_changes, asset_change_type_ids

    if not get_plugin_config("netbox_ip_history", "enable_native_event_tracking"):
        return
    try:
        if instance.changed_object_type_id not in asset_change_type_ids():
            return
        # Savepoint: a failure here must never break the change being logged.
        with transaction.atomic():
            apply_asset_changes([instance], live=True)
    except Exception:
        logger.warning("Failed to record ObjectChange %s as asset history", instance.pk, exc_info=True)


def connect():
    from core.models import ObjectChange
    from django.db.models.signals import post_save

    post_save.connect(asset_change_receiver, sender=ObjectChange, dispatch_uid=DISPATCH_UID)
