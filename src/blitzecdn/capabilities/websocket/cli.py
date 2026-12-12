"""Edit a zone's WebSocket policy."""

from typing import Annotated

import typer

from blitzecdn.capabilities.sites import DomainPatch
from blitzecdn.delivery.cli import common
from blitzecdn.delivery.cli.domain_editing import Sites, report, update

domain_commands = typer.Typer()


@domain_commands.command("websocket")
@common.inject
def domain_websocket(
    sites: Sites,
    name: Annotated[str, typer.Argument(help="Zone, e.g. example.com.")],
    enabled: Annotated[
        bool | None,
        typer.Option("--on/--off", help="Allow or refuse WebSocket upgrades."),
    ] = None,
    idle_timeout: Annotated[
        int | None,
        typer.Option("--idle-timeout", help="Upstream read timeout in seconds."),
    ] = None,
    inherit: Annotated[
        bool, typer.Option("--inherit-idle-timeout", help="Use the fleet timeout.")
    ] = False,
    json_output: common.JsonOutput = False,
) -> None:
    """Set WebSocket policy. Omitted options keep their existing values."""
    if inherit and idle_timeout is not None:
        raise typer.BadParameter("choose an idle timeout or inherit the fleet default")
    changes: dict[str, bool | int | None] = {}
    if enabled is not None:
        changes["websocket_enabled"] = enabled
    if inherit or idle_timeout is not None:
        changes["websocket_idle_timeout_seconds"] = idle_timeout
    if not changes:
        raise typer.BadParameter(
            "give --on, --off, --idle-timeout or --inherit-idle-timeout"
        )
    zone = update(sites, name, DomainPatch.model_validate(changes))
    report(
        sites,
        zone,
        f"Updated WebSocket policy for {zone.name}.",
        json_output=json_output,
    )
