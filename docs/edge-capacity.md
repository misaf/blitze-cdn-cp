# Edge capacity and kernel settings

Edge capacity is controlled at several layers. The defaults are:

| Setting | Default | Scope |
| --- | --- | --- |
| `blitzecdn_edge_nofile` | 65536 | Soft and hard container limits, Nginx worker limit, and configuration-test container |
| `blitzecdn_nginx_worker_connections` | 8192 | Connections per worker, including connections to origins |
| `blitzecdn_nginx_listen_backlog` | 16384 | Public TCP listener backlog |
| `net.core.somaxconn` | 16384 | Host ceiling for the listener backlog |
| `net.ipv4.tcp_max_syn_backlog` | 16384 | Pending TCP handshakes |
| `net.core.netdev_max_backlog` | 16384 | Input packet backlog, when exposed by the host |
| `net.ipv4.ip_local_port_range` | 32768–65535 | Automatic outgoing source ports |

`worker_connections` must remain below `nofile`, leaving descriptors for logs,
cache files, and listeners. A proxied request can use both a visitor connection
and an origin connection. Raising a connection setting does not guarantee that
CPU, memory, network bandwidth, or origin capacity can sustain the resulting
traffic. Changing the container limit recreates the container on converge.

## Visitor limits

Every server on the edge inherits these from the `http` context, so they apply
before a request reaches the cache or an origin. Change them like any other
fleet setting (`blitzecdn config set <name> <value>`); they reach the edges with
the next deployment.

| Setting | Default | Effect |
| --- | --- | --- |
| `blitzecdn_nginx_client_header_timeout` | 10s | Longest pause while a visitor sends headers (slowloris) |
| `blitzecdn_nginx_client_body_timeout` | 10s | Longest pause between two reads of a request body (slow POST) |
| `blitzecdn_nginx_send_timeout` | 10s | Longest pause between two writes to a visitor that stopped reading |
| `blitzecdn_nginx_keepalive_timeout` | 65s | Idle visitor connection lifetime |
| `blitzecdn_nginx_keepalive_requests` | 1000 | Requests per visitor connection before it is closed |
| `blitzecdn_nginx_large_client_header_buffers` | `4 8k` | Request line and header buffers: count and size |
| `blitzecdn_nginx_limit_conn_per_ip` | 256 | Concurrent connections per client address; 0 disables |
| `blitzecdn_nginx_limit_conn_zone_size` | 20m | Shared memory tracking per-address connections |

The timeouts measure the gap between two reads or writes, not a whole transfer,
so a large upload or download that keeps moving is unaffected. Over HTTP/2 and
HTTP/3 the per-address limit counts each in-flight request; connections above
it are answered `429`. The ceiling is generous on purpose, because a corporate
or carrier-grade NAT puts many visitors behind one address. Under Attack Mode
remains the per-site, manual response to an attack these limits do not stop.

## WebSocket budgets

The controller applies these defaults independently on every edge. Set them in
`.env` using the environment names below, or in the `[blitzecdn]` table of
`blitzecdn.toml` using their lowercase names without `BLITZE_`. Deploy a new
release after changing them.

| Setting | Default | Scope |
| --- | ---: | --- |
| `BLITZE_WEBSOCKET_EDGE_MAX_CONNECTIONS` | 1024 | Concurrent WebSocket requests across the edge |
| `BLITZE_WEBSOCKET_ZONE_MAX_CONNECTIONS` | 512 | Concurrent WebSocket requests shared by every derived site of one DNS zone on the edge |
| `BLITZE_WEBSOCKET_SITE_MAX_CONNECTIONS` | 256 | Concurrent WebSocket requests for each derived site on the edge |
| `BLITZE_WEBSOCKET_HANDSHAKES_PER_MINUTE` | 600 | Upgrade attempts per client address and derived site on the edge, with a burst allowance of 20 |

Set a value to `0` to disable that limit. Each site has its own budget and
also shares its DNS zone's budget with sibling sites, including sites split
by hostname rules or origins. Aliases, listeners and proxied paths of the
same site share its counters. Workers share counters through Nginx shared
memory. Each edge enforces its own budgets. A legacy release without zone
identity continues to apply the limits defined in that release. Compile and
deploy a new release to apply the zone budget.

An upgrade counts from ingress through the end of the session. Ordinary HTTP
uses the original visitor limits. The internal origin hop consumes no extra
WebSocket slot. The rate key uses the client address seen by Nginx, so changing
a forwarded address header cannot reset the bucket. Existing site security
limits also apply to the handshake.

Rejections normally return HTTP 429. A site's explicit request-rate status
also applies to its WebSocket rate rejections. The edge error log identifies
the rejecting zone as `blitzecdn_ws_edge`, `blitzecdn_ws_zone`, `blitzecdn_ws_site`, or
`blitzecdn_ws_handshake`. These limits count requests that have supplied a
complete HTTP header, including upgrade attempts the origin later rejects.

Choose ceilings using the edge's worker and file descriptor capacity. An
origin-hop session uses additional connections inside the edge. Staging and
capacity measurements are tracked in [#441](https://github.com/misaf/blitze-cdn-cp/issues/441).

### WebSocket metrics

Scrape `http://127.0.0.1:8090/websocket_metrics` from the edge host. The path
uses the same loopback listener and access controls as `stub_status`.

| Metric | Meaning |
| --- | --- |
| `blitzecdn_websocket_active_sessions` | Sessions with a WebSocket 101 response still open on this edge |
| `blitzecdn_websocket_handshakes_total{outcome}` | Upgrade attempts at served visitor hosts, with outcomes `accepted`, `connection_limit`, `rate_limit`, and `failed` |

An accepted handshake contributes as soon as the edge sends the upgrade response.
Other outcomes contribute when the request ends. The limit outcomes include any
Nginx connection or request-rate limit that rejected the handshake. The edge error
log identifies the specific budget. `failed` covers other unsuccessful upgrade
attempts, including policy and origin responses. TCP and TLS failures before
Nginx recognizes the upgrade header are outside these counters.

Metrics have edge-wide scope and work with visitor access logging disabled.
Workers share counters across graceful reloads. If a worker exits without
finalizing its requests, its active-session contribution expires within 60
seconds. Replacing or restarting the Nginx process resets the counters. On
the first rollout, sessions already held by the previous configuration
contribute to completed-request accounting after they close.

The host must support the requested process limit through `fs.nr_open` and have
sufficient system-wide file capacity through `fs.file-max`. BlitzeCDN does not
replace these with fixed values that could lower a host's existing capacity.
Measure `fs.file-nr` and worker `/proc/<pid>/limits` on the actual Linux edge.

Some container network namespaces do not expose `net.core.netdev_max_backlog`.
The role reports and skips that setting when its `/proc/sys` entry is absent.
Other requested kernel settings still fail if unavailable or rejected.

The kernel role runs on the host; the serving container uses host networking.
Do not move these network sysctls into Compose. Linux also applies
`ip_local_reserved_ports` when selecting automatic source ports. When using
custom listeners or co-located services, review that reservation list and the
source-port range together.

## Overrides and BBR

`blitzecdn_kernel_sysctl` replaces the entire default dictionary. Restate the
settings you want to retain. TCP keepalive defaults remain 90 seconds idle,
30 seconds between probes, and five probes; sockets must enable TCP keepalive
for those defaults to matter.

BBR and `fq` are opt-in. For example, add these entries to the full dictionary:

```yaml
net.core.default_qdisc: fq
net.ipv4.tcp_congestion_control: bbr
```

The role checks registered congestion algorithms first. If BBR is requested but
absent, it attempts `modprobe tcp_bbr`, then checks registration again before
changing sysctls. Built-in or already loaded BBR needs no module-loading step.
An unsupported selection fails the converge. Check mode does not load modules:
load BBR before using check mode to validate that selection.

Changing `default_qdisc` does not replace an existing interface's queueing
discipline. Inspect `tc qdisc show` and verify the effective policy after a
reboot. Keep the distribution's `tcp_tw_reuse` and `tcp_fin_timeout` policies
unless measurements justify changing them. The latter controls orphaned
`FIN_WAIT_2` sockets, rather than `TIME_WAIT` duration.

## Withdrawing tuning

Before changing a key, the kernel role saves its current value in
`/etc/sysctl.d/60-blitzecdn.conf.baseline.json` (alongside a custom drop-in path
when configured). Removing that key from inventory restores its saved value
and removes its entry from the managed drop-in. An empty dictionary restores
all saved values. Once restored, the key is released from the baseline so a
later addition captures its then-current value.

The snapshot records values observed when this implementation first takes
ownership. On an existing edge, that can include tuning from an older release;
it cannot reconstruct values from before that installation. Existing stale
entries are pruned from the file, but values with no saved baseline cannot be
restored historically. Review migrated hosts explicitly.

Decommission restores the saved baseline before deleting the drop-in and its
snapshot. Retain the snapshot until tuning has been withdrawn. A reboot or
another sysctl manager may subsequently apply a different policy; the snapshot
is an observed baseline, not a distribution-default database.

Verify convergence twice, effective worker limits and listener queues, kernel
settings after reboot, and representative cache-hit and origin-heavy loads on
a supported Ubuntu edge before treating capacity as established.
