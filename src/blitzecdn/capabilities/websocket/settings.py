"""The fleet's default WebSocket read timeout."""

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


CONFIGURATION = WebSocketConfig.configuration("websocket")
