"""
Declarative UI building blocks (NetBox ``netbox.ui`` panels and layouts) shared by several pages.

The investigation of one address appears on the Timeline (IP mode) and on the IP address "IP History" tab; both
render the same layout from the same context (``views.investigation_context``). Panels only present that
context: ownership inference and coverage are computed by the services, with the user's restrictions.

Panels whose content is a table use NetBox's ``ContextTablePanel`` with a ``tables_context`` table built in the
view. Panels with mixed content use ``TemplatePanel`` subclasses whose templates extend ``ui/panels/_base.html``
so the card markup (header, actions) is NetBox's own.
"""

from urllib.parse import urlencode

from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from netbox.ui import actions, layout, panels

__all__ = (
    "AddressTimelinePanel",
    "ContextLinkAction",
    "ContextTemplatePanel",
    "investigation_layout",
    "ip_tab_layout",
)

PLUGIN = "netbox_ip_history"


class ContextLinkAction(actions.LinkAction):
    """
    ``LinkAction`` whose URL parameters come from the context, without NetBox's automatic ``return_url`` (these
    links open another read-only page, not a form that returns).
    """

    def get_url(self, context):
        url = reverse(self.view_name, kwargs=self.view_kwargs)
        params = {}
        for key, value in self.url_params.items():
            value = value(context) if callable(value) else value
            if value not in (None, ""):
                params[key] = value
        return f"{url}?{urlencode(params)}" if params else url


class ContextTemplatePanel(panels.TemplatePanel):
    """A ``TemplatePanel`` shown only when ``context[require]`` is truthy (e.g. conflicts exist)."""

    def __init__(self, template_name, require=None, **kwargs):
        super().__init__(template_name, **kwargs)
        self.require = require

    def should_render(self, context):
        return not self.require or bool(context.get(self.require))


class AddressTimelinePanel(panels.ContextTablePanel):
    """The address timeline on the IP address tab; its title names the address's VRF (the history is scoped to it)."""

    def get_context(self, context):
        ctx = super().get_context(context)
        obj = ctx.get("object")
        if obj is not None:
            vrf = obj.vrf
            # As NetBox names the VRF on the address page itself (its breadcrumb): "name (RD)".
            label = str(vrf) if vrf is not None else pgettext_lazy("ip history", "Global")
            ctx["title"] = _("Timeline ({vrf})").format(vrf=label)
        return ctx


def _ip(context):
    return context.get("inv_ip")


def _vrf_id(context):
    return context.get("inv_vrf_id")


def _object_ip(context):
    obj = context.get("object")
    return str(obj.address.ip) if obj is not None else None


def _object_vrf_id(context):
    obj = context.get("object")
    return obj.vrf_id if obj is not None else None


def investigation_panels(compare_action=False):
    """
    The investigation panels of one address, as layout rows (``inv_*`` context of views.investigation_context).
    ``compare_action`` adds a "Compare sources" action to the ownership panel, for pages without that button in
    their header (the IP address tab).
    """
    compare = [
        ContextLinkAction(
            f"plugins:{PLUGIN}:compare", url_params={"ip": _ip, "vrf_id": _vrf_id},
            label=_("Compare sources"), button_icon="compare-horizontal",
            permissions=[f"{PLUGIN}.view_historicalipevent"],
        ),
    ]
    return (
        layout.Row(
            layout.Column(
                panels.TemplatePanel(
                    "netbox_ip_history/panels/ownership.html",
                    title=_("Current ownership"),
                    actions=compare if compare_action else [],
                ),
                ContextTemplatePanel(
                    "netbox_ip_history/panels/conflicts.html", require="inv_flags", title=_("Conflicts and hints"),
                ),
            ),
            layout.Column(
                panels.TemplatePanel("netbox_ip_history/panels/owner_at.html", title=_("Owner at a specific date")),
                panels.TemplatePanel("netbox_ip_history/panels/completeness.html", title=_("Data completeness")),
            ),
        ),
    )


def investigation_tables():
    return (
        layout.Row(
            layout.Column(panels.ContextTablePanel("inv_owner_table", title=_("Previous and current owners"))),
            layout.Column(panels.ContextTablePanel("inv_period_table", title=_("Ownership periods"))),
        ),
    )


def investigation_layout():
    """Timeline (IP mode): the investigation under its collapsible summary."""
    return (*investigation_panels(), *investigation_tables())


def ip_tab_layout():
    """IP address "IP History" tab: investigation, the address timeline, then owners and periods."""
    return layout.Layout(
        *investigation_panels(compare_action=True),
        layout.Row(
            layout.Column(
                # A ContextTablePanel's actions see only request/object/perms: parameters come from the IP address.
                AddressTimelinePanel(
                    "timeline_table",
                    title=pgettext_lazy("ip history", "Timeline"),
                    actions=[
                        ContextLinkAction(
                            f"plugins:{PLUGIN}:timeline",
                            url_params={"ip": _object_ip, "vrf_id": _object_vrf_id},
                            label=_("Filter & export"), button_icon="filter-variant",
                        ),
                    ],
                ),
            ),
        ),
        *investigation_tables(),
    )
