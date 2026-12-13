"""Every edge-visible setting has exactly one owning capability.

Checked on the document handed to Ansible and the template that renders it:
no field declared twice, none undeclared, and none that reaches desired state
and is never rendered. The last is the quiet failure: the edge behaves as it
did before.
"""

from __future__ import annotations

import re

from support.paths import CORE_ANSIBLE, SOURCE

from blitzecdn.capabilities.cache.contract import CachePolicy
from blitzecdn.capabilities.compression.contract import CompressionPolicy
from blitzecdn.capabilities.error_pages.contract import ErrorPagesPolicy
from blitzecdn.capabilities.http.contract import (
    HeaderPolicy,
    ProtocolPolicy,
    SiteVisitorHeaders,
)
from blitzecdn.capabilities.origins.contract import OriginPolicy
from blitzecdn.capabilities.security.contract import SecurityPolicy, SiteFirewall
from blitzecdn.capabilities.sites.adapters.ansible import site_to_ansible
from blitzecdn.capabilities.tls.contract import TlsPolicy
from blitzecdn.capabilities.websocket.contract import WebSocketPolicy
from blitzecdn.core.domain.site import CdnSite
from blitzecdn.core.domain.site_policy import SitePolicy

_ROLE = CORE_ANSIBLE / "roles/blitzecdn_nginx"
_TEMPLATE = (_ROLE / "templates/site.conf.j2").read_text(encoding="utf-8")
#: The whole role. A setting reaches the edge through the template or through
#: tasks: `certificate_mode` selects which material `main.yml` copies and what
#: `validate.yml` insists on, and never appears in a directive.
_ROLE_TEXT = "".join(
    path.read_text(encoding="utf-8")
    for path in sorted(_ROLE.rglob("*"))
    if path.is_file()
)
_PACKAGE_NGINX_TEXT = "".join(
    path.read_text(encoding="utf-8") for path in sorted(SOURCE.rglob("nginx/*.j2"))
)
#: The controller renderer reads a site's switches too — whether it is linked
#: into `sites-enabled` is decided there, not in a template.
_RENDERER_TEXT = (SOURCE / "core/ansible/rendering.py").read_text(encoding="utf-8")
_NGINX_IMPLEMENTATION_TEXT = _ROLE_TEXT + _PACKAGE_NGINX_TEXT

#: Which capability's policy class declares which slice of the flat site
#: document. Fields come from the model, so a new setting must land here.
_CAPABILITY_POLICIES = {
    "cache": CachePolicy,
    "compression": CompressionPolicy,
    "error_pages": ErrorPagesPolicy,
    "http": (ProtocolPolicy, HeaderPolicy),
    "security": SecurityPolicy,
    "tls": TlsPolicy,
    "origins": OriginPolicy,
    "websocket": WebSocketPolicy,
}

#: Fields on the site model that belong to no capability policy because they
#: are the site's *identity* rather than its configuration.
_SITE_IDENTITY = {
    "name",
    "zone_name",
    "server_names",
    "origin_host",
    "enabled",
    "locations",
}


def _owned_fields() -> dict[str, str]:
    """Every policy field, mapped to the capability that declares it."""
    owners: dict[str, str] = {}
    for capability, policies in _CAPABILITY_POLICIES.items():
        classes = policies if isinstance(policies, tuple) else (policies,)
        for policy in classes:
            for field in policy.model_fields:
                assert field not in owners, (
                    f"{field} is declared by both {owners.get(field)} and {capability}"
                )
                owners[field] = capability
    return owners


def test_every_site_policy_field_has_exactly_one_owning_capability():
    owners = _owned_fields()

    assert set(SitePolicy.setting_fields()) - _SITE_IDENTITY == set(owners)
    assert CdnSite.model_fields["policy"].annotation is SitePolicy


def test_the_capability_owning_each_field_is_the_one_it_reads_like():
    """Spot-checked by hand, so a silent re-parenting fails rather than passes."""
    owners = _owned_fields()

    assert owners["compression"] == "compression"
    assert owners["http3_enabled"] == "http"
    assert owners["max_upload_size"] == "http"
    assert owners["under_attack_mode"] == "security"
    assert owners["firewall"] == "security"
    assert owners["ssl_mode"] == "tls"
    assert owners["minimum_tls_version"] == "tls"
    assert owners["certificate_mode"] == "tls"
    assert owners["always_use_https"] == "tls"
    assert owners["cache_enabled"] == "cache"
    assert owners["visitor_headers"] == "http"
    assert owners["origin_sni"] == "origins"
    assert owners["websocket_enabled"] == "websocket"
    assert owners["websocket_idle_timeout_seconds"] == "websocket"


def test_the_nginx_template_reads_only_fields_a_capability_owns():
    """`item.<x>` in the template is a setting somebody had better own."""
    referenced = set(re.findall(r"item\.([a-z_0-9]+)", _TEMPLATE))
    known = set(_owned_fields()) | _SITE_IDENTITY

    assert referenced <= known, referenced - known


def test_every_edge_visible_setting_reaches_the_nginx_template():
    """A switch the desired state carries and the template never reads is inert.

    The controller acts on two and the edge sees only the result:
    `ssl_automatic_mode` becomes an `ssl_mode`, and `allow_private_origin`
    decides whether a host is served at all.
    """
    site = CdnSite(
        name="alpha",
        zone_name="example.com",
        server_names=("alpha.example.com",),
        origin_host="198.51.100.10",
    )
    document = set(site_to_ansible(site)) | {"firewall"}
    referenced = set(
        re.findall(r"(?:item|site)\.([a-z_0-9]+)", _NGINX_IMPLEMENTATION_TEXT)
    ) | set(re.findall(r"site\.get\(\"([a-z_0-9]+)\"", _RENDERER_TEXT))

    assert document - referenced == {"ssl_automatic_mode", "allow_private_origin"}


def test_the_nested_blocks_are_read_through_their_owning_capability():
    """`firewall` and `visitor_headers` are replaced wholesale, so are nested."""
    firewall = set(re.findall(r"firewall\.([a-z_0-9]+)", _PACKAGE_NGINX_TEXT))
    headers = set(
        re.findall(r"visitor_headers\.([a-z_0-9]+)", _NGINX_IMPLEMENTATION_TEXT)
    )

    assert firewall == set(SiteFirewall.model_fields)
    assert headers == set(SiteVisitorHeaders.model_fields)
