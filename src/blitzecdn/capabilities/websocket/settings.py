"""The fleet defaults for WebSocket timeouts and edge resource limits."""

from pydantic import Field

from blitzecdn.capabilities.websocket.contract import MAX_IDLE_TIMEOUT_SECONDS
from blitzecdn.core.features import ConfigurationModel


class WebSocketConfig(ConfigurationModel):
    idle_timeout_seconds: int = Field(
        default=0,
        alias="BLITZE_WEBSOCKET_DEFAULT_IDLE_TIMEOUT_SECONDS",
        ge=0,
        le=MAX_IDLE_TIMEOUT_SECONDS,
        description=(
            "Fleet default between upstream reads for WebSocket requests. "
            "Zero inherits the ordinary HTTP upstream read timeout."
        ),
    )
    edge_max_connections: int = Field(
        default=1024,
        alias="BLITZE_WEBSOCKET_EDGE_MAX_CONNECTIONS",
        ge=0,
        le=65535,
        description="Concurrent WebSocket requests per edge. Zero disables this limit.",
    )
    site_max_connections: int = Field(
        default=256,
        alias="BLITZE_WEBSOCKET_SITE_MAX_CONNECTIONS",
        ge=0,
        le=65535,
        description=(
            "Concurrent WebSocket requests per derived site on each edge. "
            "Zero disables this limit."
        ),
    )
    zone_max_connections: int = Field(
        default=512,
        alias="BLITZE_WEBSOCKET_ZONE_MAX_CONNECTIONS",
        ge=0,
        le=65535,
        description=(
            "Concurrent WebSocket requests across a DNS zone's sites on each edge. "
            "Zero disables this limit."
        ),
    )
    handshakes_per_minute: int = Field(
        default=600,
        alias="BLITZE_WEBSOCKET_HANDSHAKES_PER_MINUTE",
        ge=0,
        le=60000,
        description=(
            "WebSocket upgrade requests per minute, per client address and site "
            "on each edge. Zero disables the rate limit."
        ),
    )


CONFIGURATION = WebSocketConfig.configuration("websocket")
