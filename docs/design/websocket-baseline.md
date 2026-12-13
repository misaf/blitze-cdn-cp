# WebSocket proxying on 7.x

The edge already proxies RFC 6455 WebSocket sessions through an HTTP/1.1
upgrade. A visitor can use `ws://` or `wss://` on an eligible proxied route.
The application's endpoint can sit under a path rule. HTTP/2 and HTTP/3
extended CONNECT are outside this baseline.

## Configure a zone or hostname

`websocket_enabled` defaults to `true`. A disabled hostname refuses WebSocket
handshakes with HTTP 403. `websocket_idle_timeout_seconds` accepts whole seconds
from 1 through 86400. Omit it on a new zone or send `null` to inherit the fleet
default. Set the fleet default using `BLITZE_WEBSOCKET_DEFAULT_IDLE_TIMEOUT_SECONDS`
or `websocket_default_idle_timeout_seconds` in the `[blitzecdn]` table of
`blitzecdn.toml`. Its default of `0` inherits the ordinary HTTP read timeout,
which defaults to 30 seconds. Existing zones without either setting retain
their upgrade behavior.

```sh
blitzecdn domain websocket example.com --on --idle-timeout 90
blitzecdn domain websocket example.com --inherit-idle-timeout
blitzecdn domain websocket example.com --off
```

Through the API, use `PATCH /v3/domains/{domain}` with the same two fields.
The first matching hostname rule can override either field through
`blitzecdn rule add` or `POST /v3/domains/{domain}/rules`. A rule timeout
set to `null` selects the fleet default even when the zone sets an explicit
timeout. All proxied paths on a hostname use its effective WebSocket policy.
Path rules can still control cache and routing behavior within their existing
scope. Changes take effect when the next release is deployed.

## Current routing and limits

- The visitor proxy and optional [internal origin hop](origin-connections.md#the-origin-hop)
  both use HTTP/1.1 upstream and forward `Upgrade` and `Connection`. Requests
  without an `Upgrade` header omit `Connection` upstream, allowing HTTP
  keepalive. The cache uses the incoming `Upgrade` header to bypass both
  reads and writes for upgrade requests.
- Nginx sets the read timeout per location. A hostname with an explicit or
  fleet WebSocket timeout sends upgrade requests through dedicated named proxy
  locations at the visitor and internal origin hops. Each hop measures the
  interval between reads from its upstream. Origin heartbeats and replies
  such as pong frames can reset the timer. Ordinary HTTP keeps
  `blitzecdn_nginx_proxy_read_timeout`. [Nginx WebSocket proxying](https://nginx.org/en/docs/http/websocket.html)
- `wss://` secures the visitor-to-edge connection. Origin encryption follows
  the site's SSL mode and listener. Flexible mode on 443 uses HTTP at the
  origin. The `full_strict` origin route enables certificate verification,
  uses the system trust bundle and sets the upstream server name from the
  site's origin settings. See [Origin connections](origin-connections.md).
- The handshake goes through the route's HTTP controls before tunneling.
  After the `101`, Nginx forwards frames as bytes. The origin remains
  responsible for authenticating the application session, validating
  `Origin` and enforcing application-level authorization. Existing edge
  visitor limits are keyed by client address and cover ordinary HTTP too.
  The internal loopback hop runs the connection limit in dry-run mode.
  WebSocket-specific budgets count attempts and sessions at visitor ingress.
  See [WebSocket budgets](../edge-capacity.md#websocket-budgets).
- The visitor access log records the handshake status and downstream byte
  counters when the request completes. The loopback hop has access logging
  disabled. The collector aggregates the visitor record with other HTTP
  requests in the completion hour. The schema has no active-session gauge,
  WebSocket-specific outcomes or client-to-edge byte counter. See
  [Traffic accounting](../traffic-accounting.md).

## Reproduce the baseline

From a checkout with `uv` and Docker on a Linux host, run:

```sh
DIAGNOSTICS_DIR=.state/diagnostics bash tests/integration/http3-edge-integration.sh
```

The harness renders and deploys a release, runs an echo origin on its test
network, and compares a direct-origin `ws://` session with sessions through
the edge. It exercises WS and certificate-verified WSS on both the direct
origin route and the internal origin-hop route. The origin hop's test site
also exercises a cache-disabled path rule. The client checks text and binary
echoes, an origin-initiated message, ping/pong, clean close, subprotocol and
compression negotiation. An ordinary HTTP response is cached at the same
URL before and after the upgrade. The probe checks a denied edge path and an
application-level `Origin` rejection. The harness also looks for one visitor
log entry per completed upgrade and checks downstream byte counters and
hostname attribution. Policy checks exercise idle closure at the direct and
origin-hop routes, ordinary HTTP responses that take longer than the WebSocket
timeout, and HTTP 403 when a site disables upgrades.

Full Strict coverage exercises TLS from the edge to the WebSocket origin on
both routes. The origin requires the configured SNI name and serves an
intermediate signed by the test root in the edge image's system trust store.
Wrong certificate names, untrusted certificates, and omitted intermediates
produce HTTP 502 and certificate-specific errors on each route.

The budget probe holds sockets across aliases and sites, checks site, zone
and edge limits, and opens a connection on a sibling site after a slot is
released. A site in a different DNS zone has capacity while the first zone
is full.
It also checks handshake rate rejection and confirms ordinary HTTP still
works at capacity.

## Reloads and shutdowns

A configuration deployment or rollback that reloads Nginx starts new workers
for new connections. Old workers can continue proxying established sockets
for up to 20 seconds after they begin retiring. The same worker deadline
applies to a graceful edge shutdown, including when a deployment or rollback
replaces the runtime container. Replacement has a window with no listener on
that edge. The worker deadline also applies to ordinary HTTP requests still in
flight. Workers use the settings they started with, so the first reload from
a release without this deadline cannot bound workers from that older release.

A WebSocket still open when the worker deadline expires can drop without a
WebSocket Close frame. Clients should reconnect with jittered backoff and
resume application state as appropriate. Heartbeats keep a socket active
within its upstream idle timeout. They do not extend the worker deadline.

The Ubuntu edge integration holds active WS and WSS sessions across a
configuration reload and a Compose image replacement. It checks that old
sessions can still exchange frames during draining, that they close within
the deadline, and that new workers serve WebSockets during a reload.

## Troubleshooting

For troubleshooting, compare the status returned by the edge and origin for
the same URL and headers. A successful upgrade returns `101`. For a
connection that opens and then drops near the read timeout, check the
interval between frames sent by the origin. For a `502` on a secure origin
route, check the edge error log for upstream reachability, certificate chain
and name verification and compare the configured origin SNI with the
certificate.

## Traffic accounting

The visitor log produces one record per closed WebSocket session for both
origin routes. Hourly usage and site analytics expose completed sessions and
directional bytes. Active sessions and failed handshake reasons still need
separate operational signals. See [WebSocket usage](../traffic-accounting.md#websocket-usage).

## Origin failover

The Ubuntu edge integration uses two addresses for one origin hostname. It
holds a session on each peer, then stops one peer's listener and drops its
connections while both addresses remain in DNS. On both the direct WS route
and the WSS route through the internal hop, the survivor's session keeps
working and new handshakes succeed, including a handshake that first reaches
the refused address. The failed session closes abnormally and its handshake
is never replayed on the surviving peer. See [origin connections](origin-connections.md#dns-re-resolution).

## Production release criteria

Issue [#441](https://github.com/misaf/blitze-cdn-cp/issues/441) tracks the
remaining work for production support.

Production acceptance still requires:

- Legacy release upgrade and rollback validation on a staged deployment.
- IPv6, malformed handshakes, and reconnection through external chained proxies.
- Further abuse and slow-peer coverage.
- Observable active sessions and handshake outcomes with bounded cardinality,
  plus concurrency and churn measurements against documented thresholds.
- Compatibility probes for Socket.IO and Laravel Reverb and validation on a
  staged deployment before announcing production support.
