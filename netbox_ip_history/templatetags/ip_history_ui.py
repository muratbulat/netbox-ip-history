"""Template tags of NetBox IP History (presentation only)."""

from django import template

from ..tables_context import copy_button as _copy_button
from ..tables_context import state_badge as _state_badge

register = template.Library()


@register.simple_tag
def state_badge(label, tone="secondary", title=""):
    """``{% state_badge label tone title %}``: an outline state badge (tables_context.state_badge)."""
    return _state_badge(label, tone, title)


@register.simple_tag
def copy_button(target_id):
    """``{% copy_button "element-id" %}``: NetBox's clipboard button with a translated accessible name."""
    return _copy_button(target_id)
