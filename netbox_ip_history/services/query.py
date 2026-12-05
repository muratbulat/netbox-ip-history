"""
Free text search for historical IP events: a small query language on top of NetBox's ``q``.

Syntax (terms are separated by whitespace and combined with AND):

- ``word``             case-insensitive substring match across the event's text fields
- ``"two words"``      a phrase; matched as one substring
- ``-word``            excludes matches (also ``-"phrase"`` and ``-field:value``)
- ``field:value``      matches one field; ``field`` must be in ``FIELDS`` (case-insensitive),
                       otherwise the token is a plain term, so ``2001:db8::1`` or a MAC is never a field
- ``host:``/``hostname:``  match the hostname or the asset name (owner, device or virtual machine);
                       ``dns:`` matches the DNS name only
- IP terms             a full address matches exactly (any spelling); a partial address such as
                       ``192.168.10`` or ``2001:db8`` matches addresses starting with it; a CIDR such as
                       ``10.0.0.0/8`` matches addresses inside the network
- ``after:``/``before:``  ``YYYY-MM-DD`` or an ISO 8601 date and time. Values without an offset are
                       interpreted in NetBox's current time zone. ``after:D`` means timestamp >= start
                       of day D; ``before:D`` means timestamp < start of day D (exclusive). Date and time
                       values are exact instants (after inclusive, before exclusive).

Everything runs in the database. Values are always query parameters; only allowlisted model
fields are reachable (never JSON snapshots, raw source data or arbitrary lookup paths).

With a ``user``, names taken from the live inventory that the user may not see (services.visibility)
never match: a hidden value behaves as if it were blank, so a search cannot test whether it exists.
"""

import ipaddress
import re
from dataclasses import dataclass
from datetime import date, datetime, time

from django.core.exceptions import ValidationError
from django.db.models import CharField, F, Func, Lookup, Q, Value
from django.db.models.lookups import IStartsWith
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _

from ..choices import EventTypeChoices

__all__ = ("FIELDS", "MAX_LENGTH", "MAX_TERMS", "QuerySyntaxError", "Term", "build_q", "parse", "search")

MAX_LENGTH = 512
MAX_TERMS = 16

# ``host:``/``hostname:`` name the asset: the source's hostname or the recorded owner / device / VM name.
# Native events record no hostname (NetBox has none); their asset name is in owner_name. DNS names
# are matched by ``dns:`` only.
_HOST_FIELDS = ("hostname", "owner_name", "device_name", "virtual_machine_name")

# Qualifier -> model fields matched with icontains (special qualifiers have an empty tuple).
FIELDS = {
    "ip": (),
    "vrf": (),
    "rd": ("vrf_rd",),
    "tenant": ("tenant_name",),
    "site": ("site",),
    "location": ("location",),
    "role": ("role",),
    "host": _HOST_FIELDS,
    "hostname": _HOST_FIELDS,
    "dns": ("dns_name",),
    "mac": ("mac_address",),
    "owner": ("owner_name",),
    "device": ("device_name",),
    "vm": ("virtual_machine_name",),
    "interface": ("interface_name",),
    "status": ("status",),
    "desc": ("description",),
    "description": ("description",),
    "user": ("source_username",),
    "event": (),
    "source": ("source__name", "source__slug", "source__source_type"),
    "scope": ("source_scope_identifier",),
    "after": (),
    "before": (),
}
_ALIASES = {"host": "hostname", "desc": "description"}

# Fields a plain term is matched against (icontains, OR).
TEXT_FIELDS = (
    "hostname",
    "dns_name",
    "description",
    "owner_name",
    "mac_address",
    "vrf_name",
    "vrf_rd",
    "tenant_name",
    "site",
    "source_username",
    "device_name",
    "virtual_machine_name",
    "interface_name",
    "source_scope_identifier",
    "event_type",
    "source__name",
)

_QUALIFIER = re.compile(r"^([A-Za-z]+):(.*)$", re.DOTALL)
_PARTIAL_V4 = re.compile(r"^\d{1,3}(\.\d{1,3}){1,3}\.?$")
_PARTIAL_V6 = re.compile(r"^[0-9A-Fa-f]{0,4}(:[0-9A-Fa-f]{0,4}){1,7}$")


class QuerySyntaxError(ValidationError):
    """The search text is not valid; ``messages`` holds a translated explanation."""


@dataclass(frozen=True)
class Term:
    value: str
    negated: bool = False
    field: str | None = None
    phrase: bool = False


#
# Parsing
#

def _tokenize(text: str) -> list[str]:
    """Split on whitespace outside double quotes; quotes stay in the raw tokens."""
    tokens, current, quoted = [], [], False
    for char in text:
        if char == '"':
            quoted = not quoted
            current.append(char)
        elif char.isspace() and not quoted:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(char)
    if quoted:
        raise QuerySyntaxError(_("Unbalanced quotes in the search query."), code="unbalanced_quotes")
    if current:
        tokens.append("".join(current))
    return tokens


def _parse_ip(value: str):
    """ipaddress parse of ``value`` (a network when it has "/"), zone IDs included; None if no address."""
    try:
        if "/" in value:
            return ipaddress.ip_network(value, strict=False)
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _as_ip(value: str):
    """
    An ip_address, an ip_network (for values with "/") or None when the value is no usable address.

    Values with whitespace (phrases) or an IPv6 zone ID ("%eth0", which PostgreSQL inet rejects)
    are never addresses here; _validate() reports zone IDs as errors.
    """
    if "%" in value or any(char.isspace() for char in value):
        return None
    return _parse_ip(value)


def _is_partial_ip(value: str) -> bool:
    return bool(_PARTIAL_V4.match(value)) or (":" in value and bool(_PARTIAL_V6.match(value)))


def _check_zone_id(value: str) -> None:
    """IPv6 zone IDs (fe80::1%eth0, fe80::%eth0/64) are not stored in inet and cannot be searched."""
    if "%" not in value or any(char.isspace() for char in value):
        return
    address = value.partition("/")[0]
    candidates = (value, address, address.partition("%")[0])
    if any(_parse_ip(candidate) is not None for candidate in candidates):
        raise QuerySyntaxError(
            _("IPv6 zone IDs are not supported in search: %(value)s"), code="zone_id", params={"value": value}
        )


def _check_cidr(value: str) -> None:
    """A value whose address part is an IP but whose prefix is invalid is an error, not text."""
    if any(char.isspace() for char in value):
        return
    address, _sep, _prefix = value.partition("/")
    if _sep and _as_ip(address) is not None and _as_ip(value) is None:
        raise QuerySyntaxError(
            _("Invalid CIDR network: %(value)s"), code="invalid_cidr", params={"value": value}
        )


def _parse_instant(value: str) -> tuple[datetime, bool]:
    """(aware datetime, is_date_only) for YYYY-MM-DD or ISO 8601; naive values use the current zone."""
    try:
        if len(value) == 10:
            return timezone.make_aware(datetime.combine(date.fromisoformat(value), time.min)), True
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise QuerySyntaxError(
            _("Invalid date: %(value)s. Use YYYY-MM-DD or an ISO 8601 date and time."),
            code="invalid_date",
            params={"value": value},
        ) from None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed, False


def _validate(term: Term) -> None:
    if term.field is None:
        _check_zone_id(term.value)
        _check_cidr(term.value)
    elif term.field == "ip":
        _check_zone_id(term.value)
        _check_cidr(term.value)
        if _as_ip(term.value) is None and not _is_partial_ip(term.value):
            raise QuerySyntaxError(
                _("Invalid IP address or network: %(value)s"), code="invalid_ip", params={"value": term.value}
            )
    elif term.field in ("after", "before"):
        _parse_instant(term.value)


def parse(text) -> list[Term]:
    """Parse search text into terms; raises QuerySyntaxError. Empty text gives no terms."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) > MAX_LENGTH:
        raise QuerySyntaxError(
            _("The search query is too long (at most %(max)d characters)."),
            code="too_long",
            params={"max": MAX_LENGTH},
        )
    terms = []
    for token in _tokenize(text):
        negated = token.startswith("-")
        body = token[1:] if negated else token
        field = None
        match = _QUALIFIER.match(body)
        if match and match.group(1).lower() in FIELDS and _as_ip(body) is None:
            field, body = match.group(1).lower(), match.group(2)
            field = _ALIASES.get(field, field)
        phrase = '"' in body
        value = body.replace('"', "").strip()
        if not value:
            if field:
                raise QuerySyntaxError(
                    _("The search field %(field)s needs a value."), code="empty_value", params={"field": field}
                )
            if negated:
                raise QuerySyntaxError(_("A minus sign must be followed by a search term."), code="empty_negation")
            continue
        term = Term(value, negated=negated, field=field, phrase=phrase)
        _validate(term)
        terms.append(term)
    if len(terms) > MAX_TERMS:
        raise QuerySyntaxError(
            _("The search query has too many terms (at most %(max)d)."),
            code="too_many_terms",
            params={"max": MAX_TERMS},
        )
    return terms


#
# ORM
#

class _Host(Func):
    """PostgreSQL host(inet): the address as text without the prefix length."""

    function = "HOST"
    output_field = CharField()


class _ContainedOrEqual(Lookup):
    """``inet <<= network`` with the network passed as a query parameter; used as an expression only."""

    lookup_name = "nih_contained_or_equal"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        return f"{lhs} <<= ({rhs})::inet", (*lhs_params, *rhs_params)


def _icontains_any(fields, value, guards=None) -> Q:
    query = Q()
    for field in fields:
        match = Q(**{f"{field}__icontains": value})
        if guards and (guard := guards.get(field)) is not None:
            match &= guard
        query |= match
    return query


def _ip_q(value: str) -> Q | None:
    ip = _as_ip(value)
    if isinstance(ip, ipaddress.IPv4Network | ipaddress.IPv6Network):
        return Q(_ContainedOrEqual(F("ip_address"), Value(ip.with_prefixlen, output_field=CharField())))
    if ip is not None:
        return Q(ip_address=ip.compressed)
    if _PARTIAL_V4.match(value):
        return Q(IStartsWith(_Host(F("ip_address")), value))
    if ":" in value and _PARTIAL_V6.match(value):
        return _partial_v6_q(value)
    return None


def _partial_v6_q(value: str) -> Q:
    """
    Partial IPv6 such as ``2001:0db8`` or ``2001:db8:0:0``: HOST() text is compressed, so leading
    zeros are stripped per hextet for the text prefix match; when the value is whole hextets
    without "::" it also matches the network those hextets span (e.g. 2001:db8:0:0 -> 2001:db8::/64),
    which covers zero hextets that the compressed text writes as "::".
    """
    hextets = value.lower().split(":")
    text = ":".join(h.lstrip("0") or ("0" if h else "") for h in hextets)
    query = Q(IStartsWith(_Host(F("ip_address")), text))
    if "::" not in value and all(hextets) and 2 <= len(hextets) < 8:
        network = ipaddress.IPv6Network(
            (int("".join(h.zfill(4) for h in hextets).ljust(32, "0"), 16), 16 * len(hextets))
        )
        query |= Q(_ContainedOrEqual(F("ip_address"), Value(network.with_prefixlen, output_field=CharField())))
    return query


def _event_q(text: str) -> Q:
    needle = text.lower()
    with translation.override("en"):
        matches = [
            value for value, label, *_color in EventTypeChoices.CHOICES
            if needle in value or needle in str(label).lower()
        ]
    return Q(event_type__in=matches)


def _term_q(term: Term, guards=None) -> Q:
    from .timeline import global_scope_q

    value, field = term.value, term.field
    if field is None:
        query = _icontains_any(TEXT_FIELDS, value, guards)
        ip_query = _ip_q(value)
        if ip_query is not None:
            # A CIDR is a network filter only; other IP-like terms also match the text fields.
            query = ip_query if "/" in value and _as_ip(value) is not None else query | ip_query
        return query
    if field == "ip":
        return _ip_q(value)
    if field == "vrf":
        if value.lower() == "global":
            return global_scope_q()
        return _icontains_any(("vrf_name", "vrf_rd"), value)
    if field == "event":
        return _event_q(value)
    if field in ("after", "before"):
        instant, _date_only = _parse_instant(value)
        return Q(timestamp__gte=instant) if field == "after" else Q(timestamp__lt=instant)
    return _icontains_any(FIELDS[field], value, guards)


def build_q(terms, user=None) -> Q:
    """
    The filter for ``terms``. With ``user``, identity names hidden from that user never match (a negated
    term therefore keeps rows whose hidden value would match, exactly as for a blank value).
    """
    from .visibility import event_field_guards

    guards = event_field_guards(user) if user is not None else {}
    query = Q()
    for term in terms:
        term_q = _term_q(term, guards)
        query &= ~term_q if term.negated else term_q
    return query


def search(queryset, text, user=None):
    """
    Filter ``queryset`` by search text (raises QuerySyntaxError); empty text leaves it unchanged. Pass the
    requesting ``user`` so that names it may not see are not matched.
    """
    terms = parse(text)
    if not terms:
        return queryset
    return queryset.filter(build_q(terms, user=user))
