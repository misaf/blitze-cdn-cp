"""Place the resolved fleet settings in the content-addressed edge release."""

from blitzecdn.capabilities.websocket.settings import WebSocketConfig
from blitzecdn.core.domain.site import CdnSite
from blitzecdn.core.features import FeatureRendering, FleetStateContribution


def websocket_rendering(config: WebSocketConfig) -> FeatureRendering[CdnSite]:
    def fleet_state(_sites: tuple[CdnSite, ...]) -> FleetStateContribution:
        limits = {
            "blitzecdn_websocket_edge_max_connections": config.edge_max_connections,
            "blitzecdn_websocket_site_max_connections": config.site_max_connections,
            "blitzecdn_websocket_zone_max_connections": config.zone_max_connections,
            "blitzecdn_websocket_handshakes_per_minute": config.handshakes_per_minute,
        }
        if config.idle_timeout_seconds:
            limits["blitzecdn_websocket_default_idle_timeout_seconds"] = (
                config.idle_timeout_seconds
            )
        return FleetStateContribution(feature="websocket", variables=limits)

    return FeatureRendering(feature="websocket", fleet_state=fleet_state)
