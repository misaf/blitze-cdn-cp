"""Exercise the existing HTTP/1.1 WebSocket proxy with a real echo origin."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import signal
import ssl
from contextlib import AsyncExitStack, suppress
from http import HTTPStatus
from pathlib import Path

from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Request, Response

ORIGIN = "https://application.test"
SUBPROTOCOL = "blitzecdn-echo"
RESPONSE = "ordinary HTTP response"
TIMEOUT = 5
ORIGIN_NAME = "ws-origin.test"
TLS_CASES = {
    443: "verified",
    2053: "wrong-name",
    2083: "untrusted",
    2087: "missing-intermediate",
}


async def ordinary_http(
    connection: ServerConnection, request: Request
) -> Response | None:
    if request.headers.get("Upgrade") is not None:
        return None
    if request.path == "/slow-http":
        # A normal response can wait longer than the site's WebSocket timeout.
        await asyncio.sleep(3)
    response = connection.respond(HTTPStatus.OK, RESPONSE)
    response.headers["Cache-Control"] = "public, max-age=60"
    return response


async def echo(connection: ServerConnection) -> None:
    assert connection.request is not None
    await connection.send(connection.request.path)
    async for message in connection:
        await connection.send(message)


def listener(port: int, tls: ssl.SSLContext | None = None, *, handler=echo):
    return serve(
        handler,
        "0.0.0.0",  # noqa: S104 - the disposable origin is on the Docker test network
        port,
        origins=[ORIGIN],
        subprotocols=[SUBPROTOCOL],
        process_request=ordinary_http,
        open_timeout=TIMEOUT,
        close_timeout=TIMEOUT,
        ping_interval=None,
        ssl=tls,
    )


def require_sni(_socket, name: str | None, _context) -> int | None:
    return None if name == ORIGIN_NAME else ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME


async def origin(port: int, certificates: Path) -> None:
    async with AsyncExitStack() as listeners:
        await listeners.enter_async_context(listener(port))
        for tls_port, case in TLS_CASES.items():
            key = "verified" if case == "missing-intermediate" else case
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(
                certificates / f"{case}.pem", certificates / f"{key}.key"
            )
            tls.sni_callback = require_sni
            await listeners.enter_async_context(listener(tls_port, tls))
        await asyncio.Future()


async def pool_origin(port: int, member: str) -> None:
    # Keep the container and its DNS address alive when the echo listener
    # fails. Handshakes can then hit the same peer and get connection refused.
    stop, restart = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGUSR1, stop.set)
    loop.add_signal_handler(signal.SIGUSR2, restart.set)

    async def identified_echo(connection: ServerConnection) -> None:
        assert connection.request is not None
        path = connection.request.path
        print(f"Accepted {path}", flush=True)
        with suppress(ConnectionClosedError):
            await connection.send(path)
            await connection.send(member)
            async for message in connection:
                await connection.send(message)

    while True:
        async with listener(port, handler=identified_echo) as server:
            print(f"Pool {member} listening", flush=True)
            await stop.wait()
            stop.clear()
            server.close(close_connections=False)
            for connection in server.connections:
                connection.transport.abort()
        await restart.wait()
        restart.clear()


async def session(
    uri: str,
    path: str,
    cache: str | None = None,
    *,
    address: str = "127.0.0.1",
    tls: ssl.SSLContext | None = None,
    compression: str | None = "deflate",
) -> None:
    print(f"Connecting to {uri}", flush=True)
    async with connect(
        uri,
        host=address,
        ssl=tls,
        proxy=None,
        origin=ORIGIN,
        subprotocols=[SUBPROTOCOL],
        compression=compression,
        open_timeout=TIMEOUT,
        close_timeout=TIMEOUT,
        ping_interval=None,
    ) as connection:
        assert connection.response is not None
        assert connection.response.status_code == HTTPStatus.SWITCHING_PROTOCOLS
        assert connection.response.headers.get("X-Cache-Status") == cache
        assert connection.subprotocol == SUBPROTOCOL
        extension = connection.response.headers.get("Sec-WebSocket-Extensions", "")
        assert ("permessage-deflate" in extension) == (compression == "deflate")
        async with asyncio.timeout(TIMEOUT):
            assert await connection.recv() == path
            for message in ("visitor → origin → visitor", bytes(range(256)) * 32):
                await connection.send(message)
                assert await connection.recv() == message
            pong = await connection.ping(b"ping")
            await pong
        await connection.close(1000, "probe complete")
        assert (connection.close_code, connection.close_reason) == (
            1000,
            "probe complete",
        )


def cached_http(address: str, host: str, path: str, expected: str | None) -> None:
    connection = http.client.HTTPConnection(address, timeout=TIMEOUT)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        assert response.status == HTTPStatus.OK, response.status
        assert response.getheader("X-Cache-Status") == expected, response.getheaders()
        assert response.read().decode() == RESPONSE
    finally:
        connection.close()


async def rejected(
    uri: str,
    address: str,
    origin_header: str,
    expected: HTTPStatus,
    *,
    tls: ssl.SSLContext | None = None,
) -> None:
    try:
        async with connect(
            uri,
            host=address,
            ssl=tls,
            proxy=None,
            origin=origin_header,
            subprotocols=[SUBPROTOCOL],
            open_timeout=TIMEOUT,
            close_timeout=TIMEOUT,
        ):
            raise AssertionError(f"{uri}: expected HTTP {expected}, received 101")
    except InvalidStatus as error:
        assert error.response.status_code == expected, (uri, error.response.status_code)


async def probe(address: str, certificate: str) -> None:
    tls = ssl.create_default_context(cafile=certificate)
    tls.set_alpn_protocols(["http/1.1"])
    path = "/socket/custom?channel=probe"
    await session(f"ws://127.0.0.1{path}", path)
    await session(f"ws://ws-direct.test{path}", path, address=address)
    await session(
        f"wss://ws-direct.test{path}", path, address=address, tls=tls, compression=None
    )

    host = "ws-hop.test"
    await asyncio.to_thread(cached_http, address, host, path, "MISS")
    await asyncio.to_thread(cached_http, address, host, path, "HIT")
    await session(f"ws://{host}{path}", path, "BYPASS", address=address)
    await asyncio.to_thread(cached_http, address, host, path, "HIT")
    await session(f"wss://{host}{path}", path, "BYPASS", address=address, tls=tls)

    uncached = "/uncached/socket?channel=probe"
    await session(
        f"wss://{host}{uncached}", uncached, address=address, tls=tls, compression=None
    )
    blocked = "/blocked/socket"
    await session(f"ws://127.0.0.1{blocked}", blocked)
    await rejected(
        f"ws://ws-direct.test{blocked}", address, ORIGIN, HTTPStatus.FORBIDDEN
    )
    await rejected(
        f"ws://{host}{path}", address, "https://foreign.test", HTTPStatus.FORBIDDEN
    )


async def idle_session(uri: str, address: str, path: str) -> None:
    async with connect(
        uri,
        host=address,
        proxy=None,
        origin=ORIGIN,
        subprotocols=[SUBPROTOCOL],
        open_timeout=TIMEOUT,
        close_timeout=TIMEOUT,
        ping_interval=None,
    ) as connection:
        async with asyncio.timeout(TIMEOUT):
            assert await connection.recv() == path
            try:
                await connection.recv()
            except ConnectionClosedError:
                assert connection.close_code == 1006
            else:
                raise AssertionError(f"{uri}: expected the idle session to close")


async def probe_policy(address: str) -> None:
    path = "/idle/socket"
    for host, cache in (("ws-direct.test", None), ("ws-hop.test", "MISS")):
        await asyncio.gather(
            idle_session(f"ws://{host}{path}", address, path),
            asyncio.to_thread(cached_http, address, host, "/slow-http", cache),
        )
    host = "ws-disabled.test"
    await rejected(f"ws://{host}{path}", address, ORIGIN, HTTPStatus.FORBIDDEN)
    await asyncio.to_thread(cached_http, address, host, path, None)


async def probe_tls(address: str, edge_certificate: str, origin_root: str) -> None:
    tls = ssl.create_default_context(cafile=edge_certificate)
    tls.set_alpn_protocols(["http/1.1"])
    origin_tls = ssl.create_default_context(cafile=origin_root)
    path = "/upstream-tls/verified"
    await session(f"wss://{ORIGIN_NAME}{path}", path, tls=origin_tls)
    for hostname, cache in (
        ("ws-strict-direct.test", None),
        ("ws-strict-hop.test", "BYPASS"),
    ):
        await session(f"wss://{hostname}{path}", path, cache, address=address, tls=tls)
        for port, case in TLS_CASES.items():
            if case != "verified":
                await rejected(
                    f"wss://{hostname}:{port}/upstream-tls/{case}",
                    address,
                    ORIGIN,
                    HTTPStatus.BAD_GATEWAY,
                    tls=tls,
                )


async def hold_connection(
    connections: AsyncExitStack,
    address: str,
    host: str,
    *,
    tls: ssl.SSLContext | None = None,
    path: str = "/capacity/socket",
) -> ClientConnection:
    scheme = "wss" if tls else "ws"
    connection = await connections.enter_async_context(
        connect(
            f"{scheme}://{host}{path}",
            host=address,
            ssl=tls,
            proxy=None,
            origin=ORIGIN,
            subprotocols=[SUBPROTOCOL],
            open_timeout=TIMEOUT,
            close_timeout=TIMEOUT,
            ping_interval=0.25,
        )
    )
    assert await asyncio.wait_for(connection.recv(), TIMEOUT) == path
    return connection


async def probe_limits(address: str, certificate: str) -> None:
    direct, alias, hopped = "ws-direct.test", "ws-direct-alias.test", "ws-hop.test"
    independent = "ws-strict-direct.test"
    tls = ssl.create_default_context(cafile=certificate)
    tls.set_alpn_protocols(["http/1.1"])
    async with AsyncExitStack() as connections:
        first = await hold_connection(connections, address, direct)
        await hold_connection(connections, address, alias, tls=tls)
        await rejected(
            f"ws://{direct}/capacity/site-limit",
            address,
            ORIGIN,
            HTTPStatus.TOO_MANY_REQUESTS,
        )
        await rejected(
            f"ws://{hopped}/capacity/zone-limit",
            address,
            ORIGIN,
            HTTPStatus.TOO_MANY_REQUESTS,
        )
        await hold_connection(connections, address, independent)
        await rejected(
            f"ws://{independent}/capacity/edge-limit",
            address,
            ORIGIN,
            HTTPStatus.TOO_MANY_REQUESTS,
        )
        await asyncio.to_thread(cached_http, address, direct, "/capacity/http", None)
        await asyncio.to_thread(cached_http, address, hopped, "/capacity/http", "MISS")
        # Closing the direct session frees a zone slot for the internal-hop site.
        await first.close()
        await hold_connection(connections, address, hopped)

    # Origin-rejected handshakes leave no long-lived socket. A burst can still
    # hit the handshake budget as the tests verify in the edge error log.
    for attempt in range(32):
        try:
            async with connect(
                f"ws://{hopped}/capacity/handshake-rate",
                host=address,
                proxy=None,
                origin="https://foreign.test",
                subprotocols=[SUBPROTOCOL],
                additional_headers={"X-Forwarded-For": f"198.51.100.{attempt + 1}"},
                open_timeout=TIMEOUT,
                close_timeout=TIMEOUT,
            ):
                raise AssertionError("the origin accepted a foreign Origin")
        except InvalidStatus as error:
            if error.response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                break
            assert error.response.status_code == HTTPStatus.FORBIDDEN
    else:
        raise AssertionError("no handshake was rate-limited")
    async with AsyncExitStack() as connections:
        await hold_connection(connections, address, independent)


async def probe_failover(address: str, certificate: str, route: str) -> None:
    host = f"ws-pool-{route}.test"
    tls = ssl.create_default_context(cafile=certificate) if route == "hop" else None
    if tls is not None:
        tls.set_alpn_protocols(["http/1.1"])

    async with AsyncExitStack() as held:
        members: dict[str, tuple[ClientConnection, str]] = {}
        for attempt in range(8):
            path = f"/failover/{route}/held-{attempt}"
            async with AsyncExitStack() as candidate:
                connection = await hold_connection(
                    candidate, address, host, tls=tls, path=path
                )
                member = await asyncio.wait_for(connection.recv(), TIMEOUT)
                assert member in ("a", "b"), member
                if member not in members:
                    members[member] = (connection, path)
                    await held.enter_async_context(candidate.pop_all())
            if len(members) == 2:
                break
        assert set(members) == {"a", "b"}, members.keys()
        for connection, path in members.values():
            await connection.send(path)
            assert await asyncio.wait_for(connection.recv(), TIMEOUT) == path

        failed, old_path = members["a"]
        survivor, _ = members["b"]
        print(f"Pool sessions ready {old_path}", flush=True)
        await asyncio.wait_for(failed.wait_closed(), TIMEOUT * 3)
        assert failed.close_code == 1006, failed.close_code
        await survivor.send("survived origin failure")
        assert (
            await asyncio.wait_for(survivor.recv(), TIMEOUT)
            == "survived origin failure"
        )

        # A fresh upgrade can retry a refused peer before returning 101.
        # The edge logs must show at least one such refusal during these opens.
        for attempt in range(4):
            async with AsyncExitStack() as reconnect:
                connection = await hold_connection(
                    reconnect,
                    address,
                    host,
                    tls=tls,
                    path=f"/failover/{route}/reconnect-{attempt}",
                )
                assert await asyncio.wait_for(connection.recv(), TIMEOUT) == "b"


async def wait_for_reloaded_worker(
    connections: AsyncExitStack, address: str, tls: ssl.SSLContext
) -> ClientConnection:
    # The config rollout enables HSTS. A 101 with that header identifies the
    # new worker generation even while old workers still proxy their sockets.
    # Probe a separate zone so the two draining sessions can keep their slots.
    async with asyncio.timeout(180):
        while True:
            async with AsyncExitStack() as attempt:
                candidate = await hold_connection(
                    attempt,
                    address,
                    "ws-strict-direct.test",
                    tls=tls,
                    path="/drain/new",
                )
                assert candidate.response is not None
                if "Strict-Transport-Security" in candidate.response.headers:
                    await connections.enter_async_context(attempt.pop_all())
                    return candidate
            await asyncio.sleep(1)


async def wait_for_listener_to_stop(address: str) -> None:
    async with asyncio.timeout(180):
        while True:
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(address, 80), TIMEOUT
                )
            except ConnectionRefusedError:
                return
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0.25)


async def probe_drain(address: str, certificate: str, transition: str) -> None:
    tls = ssl.create_default_context(cafile=certificate)
    tls.set_alpn_protocols(["http/1.1"])
    # The Strict sites inherit the HTTP timeout. Exercise their active-session
    # accounting during replacement and keep the short-timeout sites for reload.
    prefix = "ws-strict-" if transition == "stop" else "ws-"
    async with AsyncExitStack() as connections:
        direct = await hold_connection(
            connections, address, f"{prefix}direct.test", path="/drain/direct"
        )
        hopped = await hold_connection(
            connections, address, f"{prefix}hop.test", tls=tls, path="/drain/hop"
        )
        print("Drain sessions ready", flush=True)
        if transition == "reload":
            new = await wait_for_reloaded_worker(connections, address, tls)
        else:
            await wait_for_listener_to_stop(address)
            new = None

        # The origin echoes after the transition, proving the old tunnels
        # are still live. The 250 ms pings keep both hops above their idle
        # deadline, so inactivity cannot explain the eventual closure.
        async with asyncio.timeout(26):
            await asyncio.sleep(2)
            for connection in (direct, hopped):
                await connection.send("draining")
                assert await asyncio.wait_for(connection.recv(), TIMEOUT) == "draining"
            await asyncio.gather(direct.wait_closed(), hopped.wait_closed())

        if new is not None:
            message = "new worker still serving"
            await new.send(message)
            assert await asyncio.wait_for(new.recv(), TIMEOUT) == message
            # The two retired connections released their slots in the shared
            # budget, so a client can reconnect through the same origin hop.
            await hold_connection(
                connections, address, "ws-hop.test", tls=tls, path="/drain/reconnect"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    origin_command = commands.add_parser("origin")
    origin_command.add_argument("--port", type=int, default=80)
    origin_command.add_argument("--tls-dir", required=True, type=Path)
    pool_command = commands.add_parser("pool-origin")
    pool_command.add_argument("--port", type=int, required=True)
    pool_command.add_argument("member", choices=("a", "b"))
    probe_command = commands.add_parser("probe")
    probe_command.add_argument("edge_address")
    probe_command.add_argument("certificate")
    policy_command = commands.add_parser("policy")
    policy_command.add_argument("edge_address")
    tls_command = commands.add_parser("tls")
    tls_command.add_argument("edge_address")
    tls_command.add_argument("edge_certificate")
    tls_command.add_argument("origin_root")
    limits_command = commands.add_parser("limits")
    limits_command.add_argument("edge_address")
    limits_command.add_argument("certificate")
    drain_command = commands.add_parser("drain")
    drain_command.add_argument("edge_address")
    drain_command.add_argument("certificate")
    drain_command.add_argument("transition", choices=("reload", "stop"))
    failover_command = commands.add_parser("failover")
    failover_command.add_argument("edge_address")
    failover_command.add_argument("certificate")
    failover_command.add_argument("route", choices=("direct", "hop"))
    args = parser.parse_args()
    if args.command == "origin":
        asyncio.run(origin(args.port, args.tls_dir))
    elif args.command == "pool-origin":
        asyncio.run(pool_origin(args.port, args.member))
    elif args.command == "probe":
        asyncio.run(probe(args.edge_address, args.certificate))
    elif args.command == "policy":
        asyncio.run(probe_policy(args.edge_address))
    elif args.command == "tls":
        asyncio.run(
            probe_tls(args.edge_address, args.edge_certificate, args.origin_root)
        )
    elif args.command == "limits":
        asyncio.run(probe_limits(args.edge_address, args.certificate))
    elif args.command == "drain":
        asyncio.run(probe_drain(args.edge_address, args.certificate, args.transition))
    else:
        asyncio.run(probe_failover(args.edge_address, args.certificate, args.route))
