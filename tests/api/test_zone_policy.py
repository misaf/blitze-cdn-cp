"""The zone's policy and its rules, over HTTP."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from support.control_plane import API_HEADERS, control_plane_app

from blitzecdn.capabilities.security.contract import SiteFirewall
from blitzecdn.capabilities.sites.api.models import Domain as DomainModel
from blitzecdn.capabilities.sites.api.models import DomainPatch as DomainPatchModel
from blitzecdn.core.domain.site_policy import SitePolicy


def test_the_api_carries_every_zone_field_the_zone_has():
    """A setting an operator can set but never see would fail nowhere else.

    The published zone is generated from the composed policy; this holds the
    generation to it on both bodies.
    """
    published = set(DomainModel.composed().model_fields)
    missing = (set(SitePolicy.setting_fields()) | {"name"}) - published
    assert not missing, f"the API does not expose {sorted(missing)}"

    patchable = set(DomainPatchModel.composed().model_fields)
    unpatchable = set(SitePolicy.setting_fields()) - patchable
    assert not unpatchable, f"the API cannot PATCH {sorted(unpatchable)}"


def test_a_zone_is_created_read_and_patched(settings):
    with TestClient(control_plane_app(settings)) as client:
        created = client.post(
            "/v3/domains",
            json={
                "name": "example.com",
                "cache_valid_success": "1h",
            },
            headers=API_HEADERS,
        )
        assert created.status_code == 201
        assert created.json()["cache_valid_success"] == "1h"

        patched = client.patch(
            "/v3/domains/example.com",
            json={"cache_valid_success": "5m"},
            headers=API_HEADERS,
        )
        assert patched.status_code == 200
        assert patched.json()["cache_valid_success"] == "5m"

        assert (
            client.get("/v3/domains/example.com", headers=API_HEADERS).json()[
                "cache_valid_success"
            ]
            == "5m"
        )


def test_a_zone_patch_that_breaks_a_cross_field_rule_is_refused(settings):
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        response = client.patch(
            "/v3/domains/example.com",
            json={"http3_enabled": True},
            headers=API_HEADERS,
        )
        assert response.status_code == 422
        assert "http3_enabled" in response.text


def test_websocket_policy_inherits_to_hostnames_and_rejects_path_overrides(settings):
    with TestClient(control_plane_app(settings)) as client:
        zone = "/v3/domains/example.com"
        created = client.post(
            "/v3/domains", json={"name": "example.com"}, headers=API_HEADERS
        )
        assert created.json()["websocket_enabled"] is True
        assert created.json()["websocket_idle_timeout_seconds"] is None
        assert (
            client.patch(
                zone, json={"websocket_idle_timeout_seconds": 0}, headers=API_HEADERS
            ).status_code
            == 422
        )
        patched = client.patch(
            zone,
            json={"websocket_enabled": False, "websocket_idle_timeout_seconds": 90},
            headers=API_HEADERS,
        )
        assert patched.status_code == 200, patched.text
        rule = {
            "name": "socket-host",
            "match": "socket.example.com",
            "overrides": {"websocket_enabled": True},
        }
        assert (
            client.post(f"{zone}/rules", json=rule, headers=API_HEADERS).status_code
            == 201
        )
        resolved = client.get(
            f"{zone}/resolve",
            params={"hostname": "socket.example.com"},
            headers=API_HEADERS,
        ).json()["policy"]
        assert resolved["websocket_enabled"] is True
        assert resolved["websocket_idle_timeout_seconds"] == 90
        path_rule = {**rule, "name": "socket-path", "path": "/ws/"}
        response = client.post(f"{zone}/rules", json=path_rule, headers=API_HEADERS)
        assert response.status_code == 422
        assert "websocket_enabled" in response.text
        restored = client.patch(
            zone, json={"websocket_idle_timeout_seconds": None}, headers=API_HEADERS
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["websocket_idle_timeout_seconds"] is None


def test_rules_are_written_listed_and_resolved(settings):
    with TestClient(control_plane_app(settings)) as client:
        client.post(
            "/v3/domains",
            json={"name": "example.com", "cache_valid_success": "10m"},
            headers=API_HEADERS,
        )
        assert (
            client.post(
                "/v3/domains/example.com/rules",
                json={
                    "name": "api",
                    "priority": 10,
                    "match": "api.example.com",
                    "overrides": {"cache_enabled": False},
                },
                headers=API_HEADERS,
            ).status_code
            == 201
        )
        client.post(
            "/v3/domains/example.com/rules",
            json={
                "name": "wide",
                "priority": 50,
                "match": "*",
                "overrides": {"cache_valid_success": "1h"},
            },
            headers=API_HEADERS,
        )

        listed = client.get(
            "/v3/domains/example.com/rules", headers=API_HEADERS
        ).json()["items"]
        assert [rule["name"] for rule in listed] == ["api", "wide"]

        resolved = client.get(
            "/v3/domains/example.com/resolve",
            params={"hostname": "api.example.com"},
            headers=API_HEADERS,
        ).json()
        assert resolved["rule"] == "api"
        assert resolved["policy"]["cache_enabled"] is False
        # `wide` matched as well and did not apply; first match wins whole.
        assert resolved["policy"]["cache_valid_success"] == "10m"

        fallback = client.get(
            "/v3/domains/example.com/resolve",
            params={"hostname": "www.example.com"},
            headers=API_HEADERS,
        ).json()
        assert fallback["rule"] == "wide"
        assert fallback["policy"]["cache_valid_success"] == "1h"


def test_an_override_the_zone_would_refuse_is_refused_on_the_rule(settings):
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        response = client.post(
            "/v3/domains/example.com/rules",
            json={"name": "r", "overrides": {"cache_enabled": "maybe"}},
            headers=API_HEADERS,
        )
        assert response.status_code == 422


#: Each acceptable to the rule one setting at a time, and refused by the zone
#: they land on: a contract's field validator, and a cross-contract rule.
_UNSERVABLE_OVERRIDES = pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"certificate_path": "relative/cert.pem"}, "certificate_path"),
        ({"http3_enabled": True}, "http3_enabled"),
    ],
    ids=["contract-field-validator", "cross-contract-rule"],
)


@_UNSERVABLE_OVERRIDES
def test_a_rule_its_zone_could_not_serve_is_refused_on_create(
    settings, overrides, field
):
    """The 422 a zone patch that breaks a cross-field rule gets."""
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        response = client.post(
            "/v3/domains/example.com/rules",
            json={"name": "r", "overrides": overrides},
            headers=API_HEADERS,
        )
        assert response.status_code == 422
        assert field in response.text
        listed = client.get("/v3/domains/example.com/rules", headers=API_HEADERS)
        assert listed.json()["items"] == []


@_UNSERVABLE_OVERRIDES
def test_a_rule_its_zone_could_not_serve_is_refused_on_patch(
    settings, overrides, field
):
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        client.post(
            "/v3/domains/example.com/rules",
            json={"name": "r", "overrides": {"cache_enabled": False}},
            headers=API_HEADERS,
        )
        response = client.patch(
            "/v3/domains/example.com/rules/r",
            json={"overrides": overrides},
            headers=API_HEADERS,
        )
        assert response.status_code == 422
        assert field in response.text
        stored = client.get("/v3/domains/example.com/rules/r", headers=API_HEADERS)
        # The published rule echoes every setting, an unset one as null.
        assert stored.json()["overrides"]["cache_enabled"] is False
        assert stored.json()["overrides"][field] is None


def test_a_zone_patch_that_would_break_a_stored_rule_is_a_conflict(settings):
    """The patch is valid alone; what it collides with is the rule, so 409."""
    with TestClient(control_plane_app(settings)) as client:
        client.post(
            "/v3/domains",
            json={
                "name": "example.com",
                "ssl_mode": "full",
                "certificate_mode": "existing",
                "certificate_path": "/etc/blitzecdn/tls/example.com/fullchain.pem",
                "certificate_key_path": "/etc/blitzecdn/tls/example.com/privkey.pem",
            },
            headers=API_HEADERS,
        )
        assert (
            client.post(
                "/v3/domains/example.com/rules",
                json={"name": "h3", "overrides": {"http3_enabled": True}},
                headers=API_HEADERS,
            ).status_code
            == 201
        )
        response = client.patch(
            "/v3/domains/example.com",
            json={"ssl_mode": "off"},
            headers=API_HEADERS,
        )
        assert response.status_code == 409
        assert "'h3'" in response.text


def test_a_rule_naming_a_hostname_outside_its_zone_is_refused(settings):
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        response = client.post(
            "/v3/domains/example.com/rules",
            json={
                "name": "r",
                "match": "api.other.net",
                "overrides": {"cache_enabled": False},
            },
            headers=API_HEADERS,
        )
        assert response.status_code == 422
        assert "not inside" in response.text


def test_the_two_surfaces_replace_different_things(settings):
    """The CLI replaces one rule list; PATCH replaces the whole block.

    `zone firewall` edits one rule at a time and keeps the lists it was not given;
    `PATCH` is a document update of the whole `firewall`. Asserted so the
    difference is deliberate.
    """
    seeded = SiteFirewall(deny_sources=("203.0.113.0/24",), denied_countries=("DE",))

    # The command line: name one list, keep the other.
    merged = seeded.replacing({"deny_sources": ["198.51.100.0/24"]})
    assert merged.deny_sources == ("198.51.100.0/24",)
    assert merged.denied_countries == ("DE",)

    # The API: the same edit as a PATCH body drops what it does not mention.
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        client.patch(
            "/v3/domains/example.com",
            json={"firewall": seeded.model_dump(mode="json")},
            headers=API_HEADERS,
        )
        response = client.patch(
            "/v3/domains/example.com",
            json={"firewall": {"deny_sources": ["198.51.100.0/24"]}},
            headers=API_HEADERS,
        )

    assert response.status_code == 200
    patched = response.json()["firewall"]
    assert patched["deny_sources"] == ["198.51.100.0/24"]
    assert patched.get("denied_countries", []) == [], (
        "PATCH replaces the whole block; a list it does not name is cleared"
    )


def test_path_rules_are_written_resolved_and_served_as_locations(settings):
    with TestClient(control_plane_app(settings)) as client:
        client.post("/v3/domains", json={"name": "example.com"}, headers=API_HEADERS)
        client.post(
            "/v3/domains/example.com/records",
            json={"name": "www", "value": "198.51.100.10"},
            headers=API_HEADERS,
        )
        assets = client.post(
            "/v3/domains/example.com/rules",
            json={
                "name": "assets",
                "priority": 10,
                "path": "/static/",
                "overrides": {"cache_valid_success": "7d"},
            },
            headers=API_HEADERS,
        )
        assert assets.status_code == 201, assets.text
        moved = client.post(
            "/v3/domains/example.com/rules",
            json={
                "name": "moved",
                "priority": 20,
                "path": "/old/",
                "redirect": {"target": "/new/$1", "status": 308},
            },
            headers=API_HEADERS,
        )
        assert moved.status_code == 201, moved.text
        assert moved.json()["redirect"]["target"] == "/new/$1"

        refused = client.post(
            "/v3/domains/example.com/rules",
            json={"name": "tls", "path": "/a/", "overrides": {"ssl_mode": "off"}},
            headers=API_HEADERS,
        )
        assert refused.status_code == 422
        assert "decided per hostname" in refused.text

        resolved = client.get(
            "/v3/domains/example.com/resolve",
            params={"hostname": "www.example.com", "path": "/static/a.css"},
            headers=API_HEADERS,
        ).json()
        assert resolved["path_rule"] == "assets"
        assert resolved["policy"]["cache_valid_success"] == "7d"

        redirected = client.get(
            "/v3/domains/example.com/resolve",
            params={"hostname": "www.example.com", "path": "/old/a"},
            headers=API_HEADERS,
        ).json()
        assert redirected["path_rule"] == "moved"
        assert redirected["redirect"]["status"] == 308

        host = client.get("/v3/sites/example-com", headers=API_HEADERS).json()
        assert [location["rule"] for location in host["locations"]] == [
            "assets",
            "moved",
        ]

        unpath = client.patch(
            "/v3/domains/example.com/rules/assets",
            json={"path": None},
            headers=API_HEADERS,
        )
        assert unpath.status_code == 200, unpath.text
        assert unpath.json()["path"] is None
