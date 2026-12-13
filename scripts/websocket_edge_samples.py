"""Write Linux Nginx, interface and WebSocket metrics samples as JSON lines."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class Sample:
    monotonic: float
    cpu_ticks: dict[int, tuple[int, int]]
    rss_bytes: int
    process_open_fds: dict[int, int]
    rx_bytes: int
    tx_bytes: int
    websocket_metrics: dict[str, int]


def websocket_metrics() -> dict[str, int]:
    connection = http.client.HTTPConnection("127.0.0.1", 8090, timeout=2)
    try:
        connection.request("GET", "/websocket_metrics")
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"WebSocket metrics returned HTTP {response.status}")
        metrics = {}
        for line in response.read().decode().splitlines():
            if line.startswith("blitzecdn_websocket_"):
                name, value = line.split()
                metrics[name] = int(value)
        if "blitzecdn_websocket_active_sessions" not in metrics:
            raise OSError("the WebSocket active-session gauge is missing")
        return metrics
    finally:
        connection.close()


def nginx_processes(master: int) -> list[int]:
    pid_dir = Path("/proc") / str(master)
    children = (pid_dir / "task" / str(master) / "children").read_text().split()
    return [master, *(int(pid) for pid in children)]


def sample(master: int, interface: str) -> Sample:
    cpu_ticks = {}
    process_open_fds = {}
    rss = 0
    for pid in nginx_processes(master):
        process = Path("/proc") / str(pid)
        try:
            # The command name may contain spaces. Fields after its last ')' are
            # indexed from stat's third field (state), including utime and stime.
            stat = (process / "stat").read_text().rsplit(")", 1)[1].split()
            open_fds = len(list((process / "fd").iterdir()))
        except FileNotFoundError:
            if pid == master:
                raise
            continue
        cpu_ticks[pid] = (int(stat[19]), int(stat[11]) + int(stat[12]))
        rss += int(stat[21])
        process_open_fds[pid] = open_fds
    # /proc/net/dev shows the caller's network namespace, including when
    # sampling in a sidecar joined to the edge network namespace.
    for line in Path("/proc/net/dev").read_text().splitlines():
        name, _, counters = line.partition(":")
        if name.strip() == interface:
            values = counters.split()
            return Sample(
                time.monotonic(),
                cpu_ticks,
                rss * os.sysconf("SC_PAGE_SIZE"),
                process_open_fds,
                int(values[0]),
                int(values[8]),
                websocket_metrics(),
            )
    raise OSError(f"interface {interface!r} is missing from /proc/net/dev")


def rates(previous: Sample, current: Sample) -> dict[str, float | None]:
    elapsed = current.monotonic - previous.monotonic
    old = previous.cpu_ticks
    new = current.cpu_ticks
    cpu = None
    if old.keys() == new.keys() and all(old[pid][0] == new[pid][0] for pid in new):
        ticks = sum(new[pid][1] - old[pid][1] for pid in new)
        cpu = ticks / os.sysconf("SC_CLK_TCK") / elapsed * 100
    rx = current.rx_bytes - previous.rx_bytes
    tx = current.tx_bytes - previous.tx_bytes
    return {
        "nginx_cpu_percent": cpu,
        "rx_bits_per_second": rx * 8 / elapsed if rx >= 0 else None,
        "tx_bits_per_second": tx * 8 / elapsed if tx >= 0 else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx-pid", type=int, required=True)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--interval", type=float, default=1)
    args = parser.parse_args()
    if args.nginx_pid < 1 or not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("PID and interval must be positive, and interval must be finite")
    previous = None
    try:
        while True:
            timestamp = datetime.now(UTC).isoformat()
            current = sample(args.nginx_pid, args.interface)
            print(
                json.dumps(
                    {
                        "utc": timestamp,
                        "interface": args.interface,
                        "nginx_rss_bytes": current.rss_bytes,
                        "nginx_open_fds": sum(current.process_open_fds.values()),
                        "nginx_process_open_fds": current.process_open_fds,
                        "rx_bytes": current.rx_bytes,
                        "tx_bytes": current.tx_bytes,
                        "websocket_metrics": current.websocket_metrics,
                        **(rates(previous, current) if previous is not None else {}),
                    }
                ),
                flush=True,
            )
            previous = current
            time.sleep(max(0, current.monotonic + args.interval - time.monotonic()))
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        parser.exit(1, f"Sampling failed: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
