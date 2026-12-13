"""What a prepared release renders to, and that it is kept as it was rendered.

The controller is the only renderer of edge configuration. These hold that
preparation records the rendering, that the record is the rendering, and the
properties of the tree each kind of configuration produces.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support.certificates import certificate_control_plane
from support.control_plane import (
    ControlPlane,
    build_application,
    seed_site,
    with_capability_settings,
)
from support.stores import Stores

from blitzecdn.capabilities.sites.domain import DomainPatch, PatchPolicy
from blitzecdn.core.domain.configuration import ConfigurationBundle

_SECRET = "parity-test-signing-key-" + "x" * 32


def _assert_parity(control: ControlPlane, tmp_path: Path) -> ConfigurationBundle:
    """Prepare a release; its stored configuration is its rendering."""
    release = control.releases.prepare()
    assert release.servable, release.findings
    stored = control.releases.configuration(release.id)

    assert stored == control.releases.renderer.render(release.execution_document())
    assert ConfigurationBundle.decode(stored.encode()) == stored
    assert release.digest in stored.files["nginx.conf"].decode()
    return stored


def test_a_plain_and_a_disabled_tls_site_are_rendered_and_kept(settings, tmp_path):
    repository = Stores(settings.database_path)
    control = build_application(settings=settings, repository=repository)
    seed_site(control, origin_request_host="origin.example.com", ssl_mode="off")
    seed_site(
        control,
        name="static-example-com",
        record="static",
        enabled=False,
        cache_enabled=False,
        ssl_mode="flexible",
        certificate_mode="existing",
        certificate_path="/etc/ssl/plain/fullchain.pem",
        certificate_key_path="/etc/ssl/plain/privkey.pem",
        firewall={
            "allow_sources": ["203.0.113.9"],
            "deny_sources": ["203.0.113.0/24", "2001:db8::/32"],
            "denied_methods": ["DELETE", "TRACE"],
            "denied_paths": ["/admin", "/.git"],
        },
    )

    bundle = _assert_parity(control, tmp_path)

    disabled = [
        site.name for site in control.sites.list_sites() if not site.policy.enabled
    ]
    assert disabled
    for name in disabled:
        assert f"nginx/sites-available/{name}.conf" in bundle.files
        assert f"nginx/sites-enabled/{name}.conf" not in bundle.links


def test_an_uploaded_certificate_is_rendered_and_kept(
    settings, tmp_path, certificate_pair
):
    control = certificate_control_plane(settings)
    site = seed_site(control)
    certificate, key = certificate_pair()
    control.certificates.upload_certificate(site.name, certificate, key, "alice")
    control.dns.update_domain(
        "example.com",
        PatchPolicy.from_patch(DomainPatch(ssl_mode="full", always_use_https=True)),
        "alice",
    )

    bundle = _assert_parity(control, tmp_path)

    rendered = bundle.files["nginx/sites-available/example-com.conf"].decode()
    assert "ssl_certificate " in rendered


def test_fleet_settings_and_under_attack_are_rendered_and_kept(settings, tmp_path):
    configured = with_capability_settings(settings, under_attack_secret=_SECRET)
    repository = Stores(configured.database_path)
    control = build_application(settings=configured, repository=repository)
    for name, value in {
        "blitzecdn_security_under_attack_enabled": True,
        "blitzecdn_nginx_hsts_enabled": True,
        "blitzecdn_nginx_ssl_stapling": True,
        "blitzecdn_nginx_proxy_read_timeout": "45s",
        "blitzecdn_nginx_default_server": False,
    }.items():
        repository.ansible_settings.set_setting(name, value)
    seed_site(control, under_attack_mode=True, http3_enabled=False)
    seed_site(
        control,
        name="example-org",
        domain="example.org",
        record="api",
        ssl_mode="flexible",
        certificate_mode="existing",
        certificate_path="/etc/ssl/plain/fullchain.pem",
        certificate_key_path="/etc/ssl/plain/privkey.pem",
        http3_enabled=True,
    )

    bundle = _assert_parity(control, tmp_path)

    module = bundle.files["njs/under-attack.js"].decode()
    assert _SECRET not in module
    assert all(_SECRET not in content.decode() for content in bundle.files.values())
    assert "nginx/sites-available/blitzecdn-default.conf" not in bundle.files


@pytest.mark.parametrize("default_timeout", [0, 45])
def test_websocket_timeout_is_compiled_for_both_hops_without_changing_http(
    settings, tmp_path, default_timeout
):
    configured = with_capability_settings(
        settings, websocket_default_idle_timeout_seconds=default_timeout
    )
    control = build_application(
        settings=configured, repository=Stores(configured.database_path)
    )
    seed_site(
        control,
        ssl_mode="off",
        cache_enabled=True,
        cache_ttl_overrides={"text/plain": "1m"},
    )
    seed_site(
        control,
        domain="example.org",
        name="example-org",
        ssl_mode="off",
        websocket_idle_timeout_seconds=70,
    )

    bundle = _assert_parity(control, tmp_path)
    hop = bundle.files["nginx/sites-available/example-com.conf"].decode()
    direct = bundle.files["nginx/sites-available/example-org.conf"].decode()
    for location in ("origin_proxy", "upstream"):
        ordinary = hop.split(f"location @blitzecdn_{location} {{", 1)[1].split(
            "\n    }", 1
        )[0]
        alternate = hop.split(f"location @blitzecdn_alternate_{location} {{", 1)[
            1
        ].split("\n    }", 1)[0]
        assert "proxy_read_timeout 30s;" in ordinary
        assert f"proxy_read_timeout {default_timeout or 30}s;" in alternate
        hook = "js_header_filter blitzecdn_websocket_observe.accept;"
        assert hook not in ordinary
        assert (hook in alternate) == (location == "upstream")
    assert "proxy_read_timeout 70s;" in direct
    assert "proxy_read_timeout 45s;" not in direct


@pytest.mark.parametrize("zone_limit", [0, 5])
def test_websocket_budgets_are_bound_at_ingress_and_share_the_security_rate_phase(
    settings, tmp_path, zone_limit
):
    configured = with_capability_settings(
        settings,
        websocket_edge_max_connections=12,
        websocket_site_max_connections=3,
        websocket_zone_max_connections=zone_limit,
        websocket_handshakes_per_minute=90,
    )
    control = build_application(
        settings=configured, repository=Stores(configured.database_path)
    )
    seed_site(
        control,
        ssl_mode="off",
        cache_enabled=True,
        cache_ttl_overrides={"text/plain": "1m"},
        rate_limit={"rate": "30r/m", "status": 503},
    )
    sibling = seed_site(control, name="example-com--api", record="api", ssl_mode="off")
    other = seed_site(control, name="example-org", domain="example.org", ssl_mode="off")

    bundle = _assert_parity(control, tmp_path)
    limits = bundle.files["nginx/conf.d/blitzecdn-feature-websocket-http.conf"].decode()
    assert "limit_conn blitzecdn_ws_edge 12;" in limits
    assert "limit_conn blitzecdn_ws_site 3;" in limits
    assert "zone=blitzecdn_ws_handshake:10m rate=90r/m;" in limits
    site = bundle.files["nginx/sites-available/example-com.conf"].decode()
    # The origin hop has no site key, so it never consumes another slot.
    hop, visitor = site.split("    server_name cdn.example.com;", 1)
    assert "set $blitzecdn_websocket_site" not in hop
    assert "set $blitzecdn_websocket_site example-com;" in visitor
    assert "set $blitzecdn_websocket_zone" not in hop
    sibling_text = bundle.files[f"nginx/sites-available/{sibling.name}.conf"].decode()
    other_text = bundle.files[f"nginx/sites-available/{other.name}.conf"].decode()
    if zone_limit:
        assert "limit_conn blitzecdn_ws_zone 5;" in limits
        assert "set $blitzecdn_websocket_zone example.com;" in visitor
        assert "set $blitzecdn_websocket_zone example.com;" in sibling_text
        assert "set $blitzecdn_websocket_zone example.org;" in other_text
    else:
        assert "blitzecdn_ws_zone" not in limits
        for site_text in (visitor, sibling_text, other_text):
            assert "set $blitzecdn_websocket_zone" not in site_text
    block = visitor.split("    location / {", 1)[1].split("\n    }", 1)[0]
    assert "limit_req zone=blitzecdn_ws_handshake " in block
    assert "limit_req zone=blitzecdn_rate_30rm " in block
    assert "limit_req_status 503;" in block
