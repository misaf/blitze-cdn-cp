"""WebSocket policy for a zone or one of its hostnames."""

from typing import Annotated

from pydantic import ConfigDict, Field

from blitzecdn.core.domain.policy import CapabilityPolicy

MAX_IDLE_TIMEOUT_SECONDS = 86400
type IdleTimeoutSeconds = Annotated[
    int, Field(strict=True, ge=1, le=MAX_IDLE_TIMEOUT_SECONDS)
]


class WebSocketPolicy(CapabilityPolicy):
    """Whether WebSocket handshakes can reach an origin and how long reads wait."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    websocket_enabled: bool = Field(
        default=True, description="Allow HTTP/1.1 WebSocket upgrades at the edge."
    )
    websocket_idle_timeout_seconds: IdleTimeoutSeconds | None = Field(
        default=None,
        description=(
            "Maximum interval between upstream reads for a WebSocket request, "
            "in seconds. Null inherits the fleet default."
        ),
    )
