"""Place the resolved fleet setting in the content-addressed edge release."""

from blitzecdn.capabilities.websocket.settings import WebSocketConfig
from blitzecdn.core.domain.site import CdnSite
from blitzecdn.core.features import FeatureRendering, FleetStateContribution


def websocket_rendering(config: WebSocketConfig) -> FeatureRendering[CdnSite]:
    def fleet_state(_sites: tuple[CdnSite, ...]) -> FleetStateContribution | None:
        if not config.idle_timeout_seconds:
            return None
        return FleetStateContribution(
            feature="websocket",
            variables={
                "blitzecdn_websocket_default_idle_timeout_seconds": (
                    config.idle_timeout_seconds
                )
            },
        )

    return FeatureRendering(feature="websocket", fleet_state=fleet_state)
