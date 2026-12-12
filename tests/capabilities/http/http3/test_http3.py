"""The HTTP/3 capability: its metadata, and the fleet state it derives.

The switch and the baseline listener stance are tested in
`tests/capabilities/http/`.
"""

import pytest
from support.control_plane import build_application
from support.policy import TEST_CERTIFICATE_VERSION

from blitzecdn.capabilities.http.http3 import __version__
from blitzecdn.capabilities.http.http3.feature import FEATURES
from blitzecdn.capabilities.http.http3.wiring import QUIC_FLEET_VARIABLES, quic_listener
from blitzecdn.capabilities.http.wiring import baseline_listeners
from blitzecdn.capabilities.tls.contract import managed_certificate_paths
from blitzecdn.composition import BUILTIN_REGISTRY
from blitzecdn.core.domain.site import CdnSite
from blitzecdn.core.domain.site_policy import SitePolicy
from blitzecdn.core.features import FeatureMetadata, merge_variables

(FEATURE,) = FEATURES


def _site(name: str, *, enabled: bool = True, http3: bool = True) -> CdnSite:
    chain, key = managed_certificate_paths(name, TEST_CERTIFICATE_VERSION)
    return CdnSite(
        name=name,
        server_names=(f"{name}.example.com",),
        origin_host="198.51.100.10",
        policy=SitePolicy.from_settings(
            {
                "enabled": enabled,
                "ssl_mode": "full",
                "certificate_mode": "requested",
                "certificate_path": chain,
                "certificate_key_path": key,
                "http3_enabled": http3,
            }
        ),
    )


def _merged(*sites: CdnSite) -> dict[str, object]:
    """The fleet document as a real deployment would merge it.

    Through `merge_variables`, the only place the `overrides` claim is honoured.
    """
    return merge_variables(
        [
            baseline_listeners(sites),
            quic_listener(sites),
        ],
        subject="fleet desired state",
    )


# --- registration -----------------------------------------------------------


def test_feature_provides_http3_as_a_required_provider() -> None:
    metadata = FEATURE.metadata

    assert isinstance(metadata, FeatureMetadata)
    assert metadata.name == "http3"
    assert metadata.capabilities == frozenset({"http3"})
    assert metadata.version == __version__


def test_the_capability_token_matches_what_the_site_contract_asks_for() -> None:
    """The two halves of "requested but absent" have to name the same token."""
    requested = _site("alpha").policy.required_capabilities

    assert "http3" in requested
    assert requested & FEATURE.metadata.capabilities == frozenset({"http3"})


# --- the fleet derivation ---------------------------------------------------


def test_http3_projects_the_quic_fleet_requirement_and_exactly_one_owner() -> None:
    contribution = quic_listener(
        (_site("bravo"), _site("alpha"), _site("disabled", enabled=False))
    )

    assert contribution.feature == "http3"
    assert contribution.variables == {
        "blitzecdn_edge_http3_enabled": True,
        "blitzecdn_nginx_http3_listener_owner": "alpha",
    }


def test_a_fleet_with_no_http3_site_opens_no_quic_listener() -> None:
    contribution = quic_listener((_site("alpha", http3=False),))

    assert contribution.variables == {
        "blitzecdn_edge_http3_enabled": False,
        "blitzecdn_nginx_http3_listener_owner": "",
    }


def test_a_disabled_site_neither_owns_the_listener_nor_opens_it() -> None:
    """A disabled site converges no server block, so it cannot carry reuseport."""
    contribution = quic_listener((_site("alpha", enabled=False),))

    assert contribution.variables == {
        "blitzecdn_edge_http3_enabled": False,
        "blitzecdn_nginx_http3_listener_owner": "",
    }


def test_the_owner_is_the_first_site_by_name_whatever_order_they_arrive_in() -> None:
    """Deterministic, so two runs of one fleet render a byte-identical document."""
    sites = (_site("charlie"), _site("alpha"), _site("bravo"))
    forward = quic_listener(sites)
    reversed_ = quic_listener(tuple(reversed(sites)))

    assert forward.variables == reversed_.variables
    assert forward.variables["blitzecdn_nginx_http3_listener_owner"] == "alpha"


# --- merging against the baseline core writes -------------------------------


def test_installed_http3_overrides_the_baseline_core_contributes() -> None:
    """The whole difference installing this package makes to a deployment."""
    assert quic_listener(()).overrides == QUIC_FLEET_VARIABLES
    assert _merged(_site("bravo"), _site("alpha")) == {
        "blitzecdn_edge_http3_enabled": True,
        "blitzecdn_nginx_http3_listener_owner": "alpha",
    }


def test_the_two_features_agree_when_no_site_asks_for_http3() -> None:
    """Attached-but-unused converges exactly what detached converges."""
    sites = (_site("alpha", http3=False),)

    assert _merged(*sites) == baseline_listeners(sites).variables


def test_the_two_features_never_collide_on_the_variables_they_share() -> None:
    """Without the `overrides` claim this raises, which is the point of it."""
    document = _merged(_site("alpha"))

    assert set(document) == QUIC_FLEET_VARIABLES


def test_claiming_the_override_twice_is_refused() -> None:
    """Two features deriving the QUIC listener is a conflict, not a last-wins."""
    contribution = quic_listener((_site("alpha"),))

    with pytest.raises(Exception, match="each claim to override"):
        merge_variables([contribution, contribution], subject="fleet desired state")


# --- through the real registry ----------------------------------------------


def test_the_composed_rendering_derives_the_fleet_state_end_to_end(settings) -> None:
    """The bound rendering, merged as the release compiler merges it.

    Fails if the composition root stops binding this provider's rendering or the
    `overrides` claim stops resolving against the HTTP baseline.
    """
    control = build_application(settings=settings)
    try:
        assert "http3" in control.features.capabilities
        enabled = control.rendering.fleet_variables((_site("bravo"), _site("alpha")))
        assert {name: enabled[name] for name in QUIC_FLEET_VARIABLES} == {
            "blitzecdn_edge_http3_enabled": True,
            "blitzecdn_nginx_http3_listener_owner": "alpha",
        }
        disabled = control.rendering.fleet_variables((_site("alpha", http3=False),))
        assert {name: disabled[name] for name in QUIC_FLEET_VARIABLES} == {
            "blitzecdn_edge_http3_enabled": False,
            "blitzecdn_nginx_http3_listener_owner": "",
        }
    finally:
        control.close()


def test_an_installed_http3_capability_clears_the_site_validation() -> None:
    """The mirror of core's "requested but absent" test: same site, same token,
    opposite answer.
    """
    registry = BUILTIN_REGISTRY

    assert registry.missing(_site("alpha").policy.required_capabilities) == ()
