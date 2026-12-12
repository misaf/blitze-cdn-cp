"""Exercise the existing HTTP/1.1 WebSocket proxy with a real echo origin."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import ssl
from contextlib import AsyncExitStack
from http import HTTPStatus
from pathlib import Path

from websockets.asyncio.client import connect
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


def listener(port: int, tls: ssl.SSLContext | None = None):
    return serve(
        echo,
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
            for message in ("visitor → origin → visitor", bytes(range(256))):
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
    await session(f"wss://ws-direct.test{path}", path, address=address, tls=tls)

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    origin_command = commands.add_parser("origin")
    origin_command.add_argument("--port", type=int, default=80)
    origin_command.add_argument("--tls-dir", required=True, type=Path)
    probe_command = commands.add_parser("probe")
    probe_command.add_argument("edge_address")
    probe_command.add_argument("certificate")
    policy_command = commands.add_parser("policy")
    policy_command.add_argument("edge_address")
    tls_command = commands.add_parser("tls")
    tls_command.add_argument("edge_address")
    tls_command.add_argument("edge_certificate")
    tls_command.add_argument("origin_root")
    args = parser.parse_args()
    if args.command == "origin":
        asyncio.run(origin(args.port, args.tls_dir))
    elif args.command == "probe":
        asyncio.run(probe(args.edge_address, args.certificate))
    elif args.command == "policy":
        asyncio.run(probe_policy(args.edge_address))
    else:
        asyncio.run(
            probe_tls(args.edge_address, args.edge_certificate, args.origin_root)
        )
