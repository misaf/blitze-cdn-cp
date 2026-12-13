"""Measure WebSocket load and concurrent HTTP on a disposable or staging edge."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import ssl
import sys
import time
from collections import Counter
from collections.abc import Awaitable
from contextlib import suppress
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.http11 import Request, Response

PROBE = b"blitzecdn-capacity"
SLOW_FRAME = bytes(64 * 1024)
SLOW_FRAMES = 128
PEER_ERRORS = (OSError, TimeoutError, InvalidHandshake, ConnectionClosed, ValueError)


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def outcome(error: Exception) -> str:
    if isinstance(error, InvalidStatus):
        return f"http_{error.response.status_code}"
    return type(error).__name__


async def exchange(connection: ClientConnection, deadline_seconds: float) -> None:
    async with asyncio.timeout(deadline_seconds):
        await connection.send(PROBE)
        if await connection.recv() != PROBE:
            raise ValueError("unexpected echo response")


class Benchmark:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.tls = ssl.create_default_context(cafile=args.ca_file)
        self.duration: float = args.duration
        self.timeout: float = args.timeout
        self.rate: float = args.handshakes_per_second
        self.errors: Counter[str] = Counter()

    def peer(self) -> connect:
        return connect(
            self.args.ws_url,
            ssl=self.tls if urlsplit(self.args.ws_url).scheme == "wss" else None,
            proxy=None,
            origin=self.args.origin_header,
            compression=None,
            open_timeout=self.timeout,
            close_timeout=self.timeout,
            ping_interval=None,
            max_queue=1,
        )

    async def hold(self, connection: ClientConnection, deadline: float) -> None:
        while deadline - time.monotonic() > self.args.heartbeat:
            await asyncio.sleep(self.args.heartbeat)
            await exchange(connection, self.timeout)
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        await exchange(connection, self.timeout)

    async def sustain(self) -> dict[str, int | float | str]:
        arrivals: asyncio.Queue[None] = asyncio.Queue()
        start = asyncio.Event()
        active = 0
        deadline = 0.0
        ramp_started = time.monotonic()

        async def open_and_hold(index: int) -> bool:
            nonlocal active
            await asyncio.sleep(
                max(0, ramp_started + index / self.rate - time.monotonic())
            )
            ready = False
            try:
                async with self.peer() as connection:
                    await exchange(connection, self.timeout)
                    ready = True
                    active += 1
                    arrivals.put_nowait(None)
                    while not start.is_set():
                        try:
                            await asyncio.wait_for(start.wait(), self.args.heartbeat)
                        except TimeoutError:
                            await exchange(connection, self.timeout)
                    await self.hold(connection, deadline)
                return True
            except PEER_ERRORS as error:
                self.errors[outcome(error)] += 1
                return False
            finally:
                if ready:
                    active -= 1
                else:
                    arrivals.put_nowait(None)

        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(open_and_hold(index))
                for index in range(self.args.sessions)
            ]
            for _ in tasks:
                await arrivals.get()
            ready_count = active
            started = timestamp()
            deadline = time.monotonic() + self.duration
            start.set()
        return {
            "target": self.args.sessions,
            "verified_at_start": ready_count,
            "verified_at_end": sum(task.result() for task in tasks),
            "hold_start_utc": started,
            "target_hold_seconds": self.duration,
        }

    async def churn(self) -> dict[str, int | float]:
        in_flight = asyncio.Semaphore(self.args.sessions)
        completed = 0

        async def short_session() -> None:
            nonlocal completed
            async with in_flight:
                try:
                    async with self.peer() as connection:
                        await exchange(connection, self.timeout)
                        await connection.close()
                        if connection.close_code != 1000:
                            raise ValueError("churn session did not close normally")
                    completed += 1
                except PEER_ERRORS as error:
                    self.errors[outcome(error)] += 1

        started = time.monotonic()
        scheduled = math.ceil(self.duration * self.rate)
        async with asyncio.TaskGroup() as group:
            for index in range(scheduled):
                slot = started + index / self.rate
                await asyncio.sleep(max(0, slot - time.monotonic()))
                if in_flight.locked() or time.monotonic() >= slot + 1 / self.rate:
                    self.errors["churn_slot_missed"] += 1
                    continue
                group.create_task(short_session())
            await asyncio.sleep(max(0, started + self.duration - time.monotonic()))
        elapsed = time.monotonic() - started
        return {
            "scheduled": scheduled,
            "completed": completed,
            "completed_per_second": round(completed / elapsed, 3),
        }

    async def slow_reader(self) -> dict[str, int | bool]:
        sent = 0
        stalled = False
        aborted = False
        try:
            async with self.peer() as connection:
                await exchange(connection, self.timeout)
                connection.transport.pause_reading()
                started = time.monotonic()
                # Bound offered data even when the network can absorb the whole burst.
                try:
                    async with asyncio.timeout(min(self.timeout, self.duration)):
                        for _ in range(SLOW_FRAMES):
                            await connection.send(SLOW_FRAME)
                            sent += len(SLOW_FRAME)
                except TimeoutError:
                    stalled = True
                finally:
                    try:
                        await asyncio.sleep(
                            max(0, started + self.duration - time.monotonic())
                        )
                    finally:
                        connection.transport.abort()
                        aborted = True
        except PEER_ERRORS as error:
            self.errors[outcome(error)] += 1
        return {
            "payload_bytes_sent": sent,
            "send_stalled": stalled,
            "transport_aborted": aborted,
        }

    async def http_sample(
        self, client: httpx2.AsyncClient, stop: asyncio.Future[float]
    ) -> dict[str, object]:
        interval = 1 / self.args.http_per_second
        slot = time.monotonic()
        timings: list[float] = []
        errors: Counter[str] = Counter()
        missed = 0
        while not stop.done():
            started = time.monotonic()
            try:
                async with (
                    asyncio.timeout(self.timeout),
                    client.stream("GET", self.args.http_url) as response,
                ):
                    if response.status_code == HTTPStatus.OK:
                        async for _ in response.aiter_raw():
                            pass
                        timings.append((time.monotonic() - started) * 1000)
                    else:
                        errors[f"http_{response.status_code}"] += 1
            except (TimeoutError, httpx2.HTTPError) as error:
                errors[outcome(error)] += 1
            slot += interval
            before = stop.result() if stop.done() else time.monotonic()
            late = max(0, math.ceil((before - slot) / interval))
            missed += late
            slot += late * interval
            await asyncio.wait((stop,), timeout=max(0, slot - time.monotonic()))
        timings.sort()
        return {
            "ok": len(timings),
            "errors": dict(errors),
            "missed_slots": missed,
            "p50_ms": percentile(timings, 0.50),
            "p95_ms": percentile(timings, 0.95),
            "p99_ms": percentile(timings, 0.99),
        }

    async def phase(
        self, client: httpx2.AsyncClient, name: str, workload: Awaitable[object]
    ) -> dict[str, object]:
        print(f"Starting {name}", file=sys.stderr, flush=True)
        started = timestamp()
        stop: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self.errors.clear()
        async with asyncio.TaskGroup() as group:
            http = group.create_task(self.http_sample(client, stop))
            try:
                result = await workload
            finally:
                ended = timestamp()
                stop.set_result(time.monotonic())
        sample = http.result()
        return {
            "name": name,
            "start_utc": started,
            "end_utc": ended,
            "http": sample,
            "websocket": result,
            "websocket_errors": dict(self.errors),
            "ok": bool(sample["ok"])
            and not (self.errors or sample["errors"] or sample["missed_slots"]),
        }

    async def run(self) -> dict[str, object]:
        async with httpx2.AsyncClient(verify=self.tls, trust_env=False) as client:
            phases = [
                await self.phase(client, "http_baseline", asyncio.sleep(self.duration)),
                await self.phase(client, "sustained", self.sustain()),
                await self.phase(client, "churn", self.churn()),
                await self.phase(client, "slow_reader", self.slow_reader()),
                await self.phase(client, "recovery", asyncio.sleep(self.duration)),
            ]
        return {
            "workload": {
                "ws_url": urlsplit(self.args.ws_url)
                ._replace(query="", fragment="")
                .geturl(),
                "http_url": urlsplit(self.args.http_url)
                ._replace(query="", fragment="")
                .geturl(),
                "sessions": self.args.sessions,
                "duration": self.duration,
                "handshakes_per_second": self.rate,
                "http_per_second": self.args.http_per_second,
                "heartbeat": self.args.heartbeat,
                "timeout": self.timeout,
            },
            "phases": phases,
            "ok": all(phase["ok"] for phase in phases),
        }


def percentile(values: list[float], quantile: float) -> float | None:
    return round(values[math.ceil(quantile * len(values)) - 1], 3) if values else None


async def fixture_request(
    connection: ServerConnection, request: Request
) -> Response | None:
    path = urlsplit(request.path).path
    if path == "/websocket":
        return None
    status = HTTPStatus.OK if path == "/http" else HTTPStatus.NOT_FOUND
    response = connection.respond(status, "capacity probe\n")
    response.headers["Cache-Control"] = "no-store"
    return response


async def fixture_echo(connection: ServerConnection) -> None:
    # Abrupt closes are part of the workload. Keep the queue bounded during stalls.
    with suppress(ConnectionClosed):
        async for message in connection:
            await connection.send(message)


async def origin(args: argparse.Namespace) -> None:
    async with serve(
        fixture_echo,
        args.bind,
        args.port,
        process_request=fixture_request,
        compression=None,
        ping_interval=None,
        max_queue=1,
    ):
        print(f"Origin listening on {args.bind}:{args.port}", flush=True)
        await asyncio.Future()


def positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return number


def target_url(value: str, schemes: tuple[str, ...]) -> str:
    url = urlsplit(value)
    if url.scheme not in schemes or not url.hostname or url.username is not None:
        raise argparse.ArgumentTypeError(f"expected a {'/'.join(schemes)} URL")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fixture = commands.add_parser("origin", help="serve the staging echo fixture")
    fixture.add_argument("--bind", default="127.0.0.1")
    fixture.add_argument("--port", type=int, default=8765)
    run = commands.add_parser("run", help="run HTTP and WebSocket probes")
    run.add_argument(
        "--ws-url", type=lambda url: target_url(url, ("ws", "wss")), required=True
    )
    run.add_argument(
        "--http-url", type=lambda url: target_url(url, ("http", "https")), required=True
    )
    run.add_argument("--ca-file", type=Path)
    run.add_argument("--origin-header")
    run.add_argument("--sessions", type=int, default=32)
    run.add_argument("--duration", type=positive, default=30)
    run.add_argument("--handshakes-per-second", type=positive, default=4)
    run.add_argument("--http-per-second", type=positive, default=5)
    run.add_argument("--heartbeat", type=positive, default=5)
    run.add_argument("--timeout", type=positive, default=5)
    args = parser.parse_args()
    if args.command == "origin":
        asyncio.run(origin(args))
        return 0
    if args.sessions < 1:
        run.error("--sessions must be greater than zero")
    report = asyncio.run(Benchmark(args).run())
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
