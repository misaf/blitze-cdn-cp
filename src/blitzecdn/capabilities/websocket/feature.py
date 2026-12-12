"""Register WebSocket policy and the Nginx implementation."""

from blitzecdn import __version__
from blitzecdn.capabilities.websocket import cli
from blitzecdn.capabilities.websocket.contract import WebSocketPolicy
from blitzecdn.capabilities.websocket.settings import CONFIGURATION
from blitzecdn.core.features import (
    CliCommandGroup,
    Feature,
    FeatureMetadata,
    NginxContribution,
    PolicyContribution,
)
from blitzecdn.core.runtime.resources import package_directory

FEATURES = (
    Feature(
        metadata=FeatureMetadata(
            name="websocket",
            version=__version__,
            summary="HTTP/1.1 WebSocket upgrades and upstream idle timeout policy.",
        ),
        configuration=(CONFIGURATION,),
        cli_commands=(
            CliCommandGroup(
                feature="websocket",
                name="domain",
                app=cli.domain_commands,
                extends=True,
            ),
        ),
        nginx=(
            NginxContribution(
                feature="websocket",
                templates_path=package_directory(
                    __name__,
                    resolves="Nginx templates are rendered from a filesystem path",
                )
                / "nginx",
                http_fragments=("websocket-http.conf.j2",),
                server_fragments=("websocket-server.conf.j2",),
                access_fragments=("websocket-access.conf.j2",),
                proxy_fragments=("websocket-proxy.conf.j2",),
                proxy_variant_fragments=("websocket-variant.j2",),
            ),
        ),
        site_policy=(
            PolicyContribution(
                feature="websocket", group="websocket", contract=WebSocketPolicy
            ),
        ),
    ),
)
