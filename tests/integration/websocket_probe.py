"""Exercise the existing HTTP/1.1 WebSocket proxy with a real echo origin."""

from __future__ import annotations

import argparse
import http.client
import socket
import ssl
from http import HTTPStatus
from urllib.parse import urlsplit

from websockets.exceptions import InvalidStatus
from websockets.http11 import Request, Response
from websockets.sync.client import connect
from websockets.sync.server import ServerConnection, serve

ORIGIN = "https://application.test"
SUBPROTOCOL = "blitzecdn-echo"
RESPONSE = "ordinary HTTP response"
TIMEOUT = 5


def ordinary_http(connection: ServerConnection, request: Request) -> Response | None:
    if request.headers.get("Upgrade") is not None:
        return None
    response = connection.respond(HTTPStatus.OK, RESPONSE)
    response.headers["Cache-Control"] = "public, max-age=60"
    return response


def echo(connection: ServerConnection) -> None:
    assert connection.request is not None
    connection.send(connection.request.path)
    for message in connection:
        connection.send(message)


def origin(port: int) -> None:
    with serve(
        echo,
        "0.0.0.0",  # noqa: S104 - the disposable origin is on the Docker test network
        port,
        origins=[ORIGIN],
        subprotocols=[SUBPROTOCOL],
        process_request=ordinary_http,
        open_timeout=TIMEOUT,
        close_timeout=TIMEOUT,
        ping_interval=None,
    ) as server:
        server.serve_forever()


def transport(uri: str, address: str | None) -> socket.socket | None:
    if address is None:
        return None
    target = urlsplit(uri)
    port = target.port or (443 if target.scheme == "wss" else 80)
    return socket.create_connection((address, port), timeout=TIMEOUT)


def session(
    uri: str,
    path: str,
    cache: str | None = None,
    *,
    address: str | None = None,
    tls: ssl.SSLContext | None = None,
    compression: str | None = "deflate",
) -> None:
    print(f"Connecting to {uri}", flush=True)
    with connect(
        uri,
        sock=transport(uri, address),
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
        assert connection.recv(timeout=TIMEOUT) == path
        for message in ("visitor → origin → visitor", bytes(range(256))):
            connection.send(message)
            assert connection.recv(timeout=TIMEOUT) == message
        assert connection.ping(b"ping").wait(TIMEOUT), "pong timed out"
        connection.close(1000, "probe complete")
        assert (connection.close_code, connection.close_reason) == (
            1000,
            "probe complete",
        )


def cached_http(address: str, host: str, path: str, expected: str) -> None:
    connection = http.client.HTTPConnection(address, timeout=TIMEOUT)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        assert response.status == HTTPStatus.OK, response.status
        assert response.getheader("X-Cache-Status") == expected, response.getheaders()
        assert response.read().decode() == RESPONSE
    finally:
        connection.close()


def rejected(uri: str, address: str, origin_header: str, expected: HTTPStatus) -> None:
    try:
        with connect(
            uri,
            sock=transport(uri, address),
            proxy=None,
            origin=origin_header,
            subprotocols=[SUBPROTOCOL],
            open_timeout=TIMEOUT,
            close_timeout=TIMEOUT,
        ):
            raise AssertionError(f"{uri}: expected HTTP {expected}, received 101")
    except InvalidStatus as error:
        assert error.response.status_code == expected, error.response.status_code


def probe(address: str, certificate: str) -> None:
    tls = ssl.create_default_context(cafile=certificate)
    path = "/socket/custom?channel=probe"
    session(f"ws://127.0.0.1{path}", path)
    session(f"ws://ws-direct.test{path}", path, address=address)
    session(f"wss://ws-direct.test{path}", path, address=address, tls=tls)

    host = "ws-hop.test"
    cached_http(address, host, path, "MISS")
    cached_http(address, host, path, "HIT")
    session(f"ws://{host}{path}", path, "BYPASS", address=address)
    cached_http(address, host, path, "HIT")
    session(f"wss://{host}{path}", path, "BYPASS", address=address, tls=tls)

    uncached = "/uncached/socket?channel=probe"
    session(
        f"wss://{host}{uncached}", uncached, address=address, tls=tls, compression=None
    )
    blocked = "/blocked/socket"
    session(f"ws://127.0.0.1{blocked}", blocked)
    rejected(f"ws://ws-direct.test{blocked}", address, ORIGIN, HTTPStatus.FORBIDDEN)
    rejected(
        f"ws://{host}{path}", address, "https://foreign.test", HTTPStatus.FORBIDDEN
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    origin_command = commands.add_parser("origin")
    origin_command.add_argument("--port", type=int, default=80)
    probe_command = commands.add_parser("probe")
    probe_command.add_argument("edge_address")
    probe_command.add_argument("certificate")
    args = parser.parse_args()
    if args.command == "origin":
        origin(args.port)
    else:
        probe(args.edge_address, args.certificate)
