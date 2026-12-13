#!/usr/bin/env bash
# Provision and probe a complete containerised BlitzeCDN edge.
#
# The edge host is a privileged Ubuntu 26.04 container running systemd, with a
# real Docker Engine installed inside it by the roles. The edge container uses
# host networking, so the origin and the HTTP/3 client reach it on the outer
# Docker network as visitors would reach a real edge.
#
# The edge is converged by the shipped edge play, from a release: the desired
# state in tests/integration/http3-edge/ is rendered on this host by the control
# plane's own renderer (tests/support/http3_release.py), and the play stages, seals,
# activates and commits it as a rollout does, with the served release checked in
# between. A copy of the play would pass while the real one drifted.
#
# Proves: a fresh install converges and is idempotent; every listener answers
# over HTTP/1.1, HTTP/2 and HTTP/3; WS/WSS works on both origin routes;
# GeoIP2, Brotli and Under Attack Mode work; a
# path-rule redirect answers only after the firewall, the rate limit, Under
# Attack Mode and maintenance mode have; a
# site change reloads without replacing the container; an image upgrade replaces
# it and keeps cache and TLS material; a broken image is rolled back; the stack
# returns after an engine restart; and teardown distinguishes removing the
# runtime from destroying its data.
set -Eeuo pipefail

readonly HOST_IMAGE=ubuntu:26.04
readonly CLIENT_IMAGE='ghcr.io/macbre/curl-http3@sha256:69405c4626512bb553ee426edd7a188c59d93344164516c67822a2ae1f26c444'
readonly MMDB_COMMIT=7e629ca2b7c21ea4f414510caed564c42e2a8d93
readonly MMDB_SHA256=b37601903448683d241af52893c8cbf0fed461e0cdebe0bfaca01891fdeb6db9
readonly EDGE_TAG=blitzecdn-edge:integration
readonly EDGE_TAG_BASE=blitzecdn-edge:integration-base
readonly EDGE_TAG_NEXT=blitzecdn-edge:integration-next
readonly EDGE_TAG_BROKEN=blitzecdn-edge:integration-broken
# Where the `blitzecdn_geoip` role reads its database: the runtime contract's
# capability data directory, which core creates and mounts.
readonly GEOIP_DIR=/var/lib/blitzecdn/edge-data/geoip
readonly GEOIP_DB="${GEOIP_DIR}/GeoIP2-Country-Test.mmdb"

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
suffix=$$
network="blitzecdn-http3-${suffix}"
edge="blitzecdn-http3-edge-${suffix}"
origin="blitzecdn-http3-origin-${suffix}"
websocket_origin="blitzecdn-websocket-origin-${suffix}"
websocket_pool_a="blitzecdn-websocket-pool-a-${suffix}"
websocket_pool_b="blitzecdn-websocket-pool-b-${suffix}"
workdir=$(mktemp -d)

cleanup() {
  local status=$?
  # DIAGNOSTICS_DIR collects the edge host's journal and container logs, and
  # the origins', from a failed run before they go; CI keeps them as an
  # artifact.
  if [[ ${status} != 0 && -n ${DIAGNOSTICS_DIR:-} ]]; then
    bash "${project_dir}/scripts/collect-diagnostics.sh" "${DIAGNOSTICS_DIR}" \
      "${edge}" "${origin}" "${websocket_origin}" "${websocket_pool_a}" "${websocket_pool_b}"
  fi
  # `-v`: the edge host's anonymous volumes go with it. They hold a whole
  # container engine's images, and a runner that keeps them keeps gigabytes.
  docker rm -f -v "${edge}" "${origin}" "${websocket_origin}" \
    "${websocket_pool_a}" "${websocket_pool_b}" >/dev/null 2>&1 || true
  docker network rm "${network}" >/dev/null 2>&1 || true
  rm -rf -- "${workdir}"
}
trap cleanup EXIT

say() { printf '\n=== %s ===\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
in_edge() { docker exec "${edge}" bash -lc "$1"; }
readonly EDGE_PLAYBOOK=src/blitzecdn/assets/ansible/playbooks/edge.yml
readonly EDGE_INVENTORY=tests/integration/edges-local.ini
readonly RELEASE_STATE=tests/integration/http3-edge/release.yml
readonly RELEASE_RUNNER=tests/integration/http3-edge/runner.yml
# Zones whose path rules redirect, compiled into sites by the control plane.
readonly RELEASE_ZONES=tests/integration/http3-edge/redirects.yml
# Where the rendered release lands on this host, and where the edge host sees it.
release_dir="${workdir}/release"
readonly EDGE_RELEASE_DIR=/harness/release
# The active release's own nginx.conf: the container serves from it, and a bare
# `nginx -t` would test the image's default configuration instead.
readonly ACTIVE_CONF=/etc/blitzecdn/releases/current/nginx.conf

# Renders a release from the desired state, with NAME=VALUE overrides, and
# leaves it where `converge` reads it. Prints the release digest.
render_release() {
  uv run --project "${project_dir}" --no-sync python "${project_dir}/tests/support/http3_release.py" \
    --zones "${project_dir}/${RELEASE_ZONES}" \
    "${project_dir}/${RELEASE_STATE}" "${project_dir}/${RELEASE_RUNNER}" \
    "${release_dir}" "${EDGE_RELEASE_DIR}" "$@"
}

# What the control plane generates once and keeps under its state directory:
# the edge answers /.blitzecdn/release only to a request carrying it.
probe_token=$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')
readonly probe_token

# The shipped edge play against the rendered release; extra arguments go to
# ansible-playbook. Variables in the order a control plane layers them: the
# capability contributions, the runner's, then the execution document.
converge() {
  in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} \
    BLITZE_RELEASE_PROBE_TOKEN=${probe_token} ansible-playbook \
    -i ${EDGE_INVENTORY} ${EDGE_PLAYBOOK} \
    -e @${EDGE_RELEASE_DIR}/contributions.yml -e @${RELEASE_RUNNER} \
    -e @${EDGE_RELEASE_DIR}/release.yml $*"
}

# The X-BlitzeCDN-Probe value the control plane would send for a hostname,
# from the control plane's own code; an optional second argument backdates it.
probe_signature() {
  uv run --project "${project_dir}" --no-sync python -c '
import sys, time
from blitzecdn.core.ansible.probe import release_probe_signature
print(release_probe_signature(sys.argv[1], sys.argv[2], now=time.time() - float(sys.argv[3])))
' "${probe_token}" "$1" "${2:-0}"
}

# A rollout of one release to the one edge: stage and activate, ask the edge
# over HTTPS which release it serves, and commit only if it is this one. Every
# step returns explicitly, because callers capture a failure with `|| true` and
# `set -e` does not apply inside a function called that way.
deploy() {
  local digest served hidden refused signature
  digest=$(render_release "$@") || return
  converge || return
  signature=$(probe_signature site-one.test) || return
  served=$("${client[@]}" -H "X-BlitzeCDN-Probe: ${signature}" \
    https://site-one.test/.blitzecdn/release) || return
  if [[ ${served} != "${digest}" ]]; then
    printf 'FAIL: the edge serves release %s, not %s\n' "${served}" "${digest}" >&2
    return 1
  fi
  # Anyone without the token must not learn which release this edge runs.
  # The client fails on 404, which is the expected answer; the code decides.
  hidden=$("${client[@]}" -o /dev/null -w '%{http_code}' \
    https://site-one.test/.blitzecdn/release) || true
  if [[ ${hidden} != 404 ]]; then
    printf 'FAIL: the release marker answered %s without the probe token\n' "${hidden}" >&2
    return 1
  fi
  # Neither does someone who captured a signature: not under another
  # hostname, not once it has expired, and the bare token is no signature.
  for refused in \
    "$(probe_signature site-alias.test)" \
    "$(probe_signature site-one.test 3600)" \
    "${probe_token}"; do
    hidden=$("${client[@]}" -o /dev/null -w '%{http_code}' \
      -H "X-BlitzeCDN-Probe: ${refused}" \
      https://site-one.test/.blitzecdn/release) || true
    if [[ ${hidden} != 404 ]]; then
      printf 'FAIL: the release marker answered %s to a replayed probe\n' "${hidden}" >&2
      return 1
    fi
  done
  converge --tags commit
}

# The module set comes from `blitzecdn edge image spec`, the same command the
# publishing workflow builds from, so the image probed here is the one operators
# get. Resolved here so the script runs by hand on any host with Docker.
say "Resolving the modules the installed capabilities declare"
command -v uv >/dev/null 2>&1 ||
  fail "uv is not on PATH, and the edge image's module set is resolved with it"
uv sync --frozen --project "${project_dir}" >/dev/null
module_args=()
while IFS= read -r argument; do
  if [[ -n ${argument} ]]; then
    module_args+=(--build-arg "${argument}")
  fi
done < <(uv run --project "${project_dir}" --no-sync blitzecdn edge image spec)
# An empty spec would build an image with no modules and fail much later.
[[ ${#module_args[@]} -gt 0 ]] ||
  fail "blitzecdn edge image spec named no build arguments"
printf '  %s\n' "${module_args[@]}"

# Core's roles, then each capability's: the search path the control plane
# composes at run time, from the same function, as the edge host sees the
# checkout. Not a literal, which would drift.
roles_path=$(uv run --project "${project_dir}" --no-sync blitzecdn ansible roles-path)
ROLES_PATH=${roles_path//"${project_dir}"//workspace}
[[ ${ROLES_PATH} == /workspace/* && ${ROLES_PATH} != *"${project_dir}"* ]] ||
  fail "the role search path is not inside the checkout: ${roles_path}"
readonly ROLES_PATH

say "Building the BlitzeCDN edge image"
docker build "${module_args[@]}" --tag "${EDGE_TAG_BASE}" \
  "${project_dir}/src/blitzecdn/assets/docker/edge"

# Add a disposable origin CA to the image's ordinary system trust store.
# Only the public root goes into the build context. The origin serves the
# intermediate so Nginx has to build and verify the chain it receives.
uv run --project "${project_dir}" --no-sync python \
  "${project_dir}/tests/integration/websocket_certificates.py" \
  "${workdir}/origin-tls" "${workdir}/edge-trust"
printf 'FROM %s\nCOPY origin-root.crt /usr/local/share/ca-certificates/\nRUN update-ca-certificates\n' \
  "${EDGE_TAG_BASE}" > "${workdir}/edge-trust/Dockerfile"
docker build --tag "${EDGE_TAG}" "${workdir}/edge-trust"

# The image an upgrade moves to: one label on top, so new bytes with the same
# Nginx. blitzecdn_edge_stack pins a digest, so a mere retag would recreate
# nothing.
say "Building the image the upgrade moves to"
printf 'FROM %s\nLABEL org.opencontainers.image.revision=integration-next\n' \
  "${EDGE_TAG}" > "${workdir}/edge-trust/Dockerfile.next"
docker build --tag "${EDGE_TAG_NEXT}" --file "${workdir}/edge-trust/Dockerfile.next" "${workdir}/edge-trust"

# One that cannot serve: a file the release's configuration includes from the
# image is broken, which the configuration test must catch before the running
# container is replaced. Not the image's nginx.conf, which a release never
# loads: the container runs the release's own.
say "Building a deliberately broken edge image"
printf 'FROM %s\nRUN printf "this is not nginx configuration\\n" > /etc/nginx/mime.types\n' \
  "${EDGE_TAG}" > "${workdir}/edge-trust/Dockerfile.broken"
docker build --tag "${EDGE_TAG_BROKEN}" --file "${workdir}/edge-trust/Dockerfile.broken" "${workdir}/edge-trust"

say "Exporting the images for the edge host's own engine"
docker save "${EDGE_TAG}" "${EDGE_TAG_NEXT}" "${EDGE_TAG_BROKEN}" -o "${workdir}/edge-images.tar"

docker network create "${network}" >/dev/null

say "Starting a compressible origin response"
docker run -d --name "${origin}" --network "${network}" \
  --network-alias blitzecdn-http3-origin python:3.14-alpine \
  sh -c 'mkdir -p /srv && head -c 8192 /dev/zero | tr "\0" x > /srv/index.html && exec python -m http.server 80 -d /srv' \
  >/dev/null

say "Starting the WebSocket echo origin and two pooled origins"
# Share the pure Python part of the checkout's locked WebSocket library with
# the Linux fixture. This also works when uv synced on macOS, with no second
# dependency install inside Docker.
uv run --project "${project_dir}" --no-sync python -c '
import shutil, sys, websockets
from pathlib import Path
shutil.copytree(Path(websockets.__file__).parent, Path(sys.argv[1]) / "websockets",
                ignore=shutil.ignore_patterns("__pycache__", "*.so", "*.pyd"))
' "${workdir}/websocket-deps"
docker run -d --name "${websocket_origin}" --network "${network}" \
  --network-alias blitzecdn-websocket-origin \
  --mount "type=bind,source=${workdir},target=/harness,readonly" \
  --mount "type=bind,source=${project_dir}/tests/integration/websocket_probe.py,target=/probe.py,readonly" \
  -e PYTHONPATH=/harness/websocket-deps python:3.14-alpine \
  python /probe.py origin --port 80 --tls-dir /harness/origin-tls >/dev/null

for member in a b; do
  docker run -d --name "blitzecdn-websocket-pool-${member}-${suffix}" --network "${network}" \
    --network-alias blitzecdn-websocket-pool \
    --mount "type=bind,source=${workdir},target=/harness,readonly" \
    --mount "type=bind,source=${project_dir}/tests/integration/websocket_probe.py,target=/probe.py,readonly" \
    -e PYTHONPATH=/harness/websocket-deps python:3.14-alpine \
    python /probe.py pool-origin --port 80 "${member}" >/dev/null
done

wait_for_pool_listener() {
  local container=$1 member=$2 expected=$3 ready_count
  for _ in $(seq 40); do
    ready_count=$(docker logs "${container}" 2>&1 | grep -cFx "Pool ${member} listening" || true)
    [[ ${ready_count} == "${expected}" ]] && return
    sleep 0.25
  done
  fail "WebSocket pool member ${member} did not start listening"
}

wait_for_pool_listener "${websocket_pool_a}" a 1
wait_for_pool_listener "${websocket_pool_b}" b 1

say "Starting a clean Ubuntu 26.04 edge host"
# Anonymous volumes for /var/lib/docker and /var/lib/containerd: the nested
# engine's overlay mounts cannot sit on the outer container's overlay rootfs
# (they fail with a bare `invalid argument`), as with `docker:dind`.
docker run -d --name "${edge}" --hostname blitzecdn-http3-edge \
  --network "${network}" --privileged --cgroupns=host \
  -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  --tmpfs /run --tmpfs /run/lock \
  -v /var/lib/docker -v /var/lib/containerd \
  -v "${project_dir}:/workspace:ro" \
  -v "${workdir}:/harness:ro" \
  "${HOST_IMAGE}" \
  bash -c 'apt-get update -qq && apt-get install -y -qq systemd systemd-sysv >/dev/null && exec /sbin/init' \
  >/dev/null

state=starting
for _ in $(seq 60); do
  state=$(in_edge 'systemctl is-system-running' 2>/dev/null || true)
  [[ ${state} == running || ${state} == degraded ]] && break
  sleep 2
done
[[ ${state} == running || ${state} == degraded ]] ||
  fail "systemd did not start (last state: ${state})"

# A visitor on the outer network, as the rollout's own verification is one.
edge_ip=$(docker inspect -f "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}" "${edge}")
client=(docker run --rm --network "${network}" "${CLIENT_IMAGE}" curl -kfsS --resolve "site-one.test:443:${edge_ip}")
challenge_client=(docker run --rm --network "${network}" "${CLIENT_IMAGE}" curl -ksS --resolve "site-two.test:443:${edge_ip}")

say "Installing the minimal Ansible test runner"
in_edge 'DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ansible-core openssl curl ca-certificates iproute2 >/dev/null'
in_edge 'ansible-galaxy collection install -r /workspace/src/blitzecdn/assets/ansible/requirements.yml >/dev/null'
# Placed by hand under the capability data directory, since this runner has no
# MaxMind credentials; that is also the air-gapped path.
in_edge "install -d -m 0755 ${GEOIP_DIR} && curl -fsSL --proto '=https' --tlsv1.2 'https://raw.githubusercontent.com/maxmind/MaxMind-DB/${MMDB_COMMIT}/test-data/GeoIP2-Country-Test.mmdb' -o ${GEOIP_DB} && echo '${MMDB_SHA256}  ${GEOIP_DB}' | sha256sum -c -"
in_edge "install -d -m 0700 /etc/blitzecdn/tls && openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=site-one.test' -addext 'subjectAltName=DNS:site-one.test,DNS:site-two.test,DNS:ws-direct.test,DNS:ws-direct-alias.test,DNS:ws-hop.test,DNS:ws-strict-direct.test,DNS:ws-strict-hop.test,DNS:ws-pool-direct.test,DNS:ws-pool-hop.test' -keyout /etc/blitzecdn/tls/integration.key -out /etc/blitzecdn/tls/integration.pem >/dev/null 2>&1 && chmod 0600 /etc/blitzecdn/tls/integration.key"
docker cp "${edge}:/etc/blitzecdn/tls/integration.pem" "${workdir}/websocket-edge.pem"
in_edge "openssl rand -base64 48 > /run/blitzecdn-under-attack-secret && chmod 0600 /run/blitzecdn-under-attack-secret"

# The images must reach this host's own engine (the playbook does not pull), and
# `docker load` needs the engine first, so it is installed on its own.
say "Installing the container engine and loading the edge runtime images"
in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} ansible-playbook -i localhost, tests/integration/docker-engine.yml"
in_edge 'docker load -i /harness/edge-images.tar'
for tag in "${EDGE_TAG}" "${EDGE_TAG_NEXT}" "${EDGE_TAG_BROKEN}"; do
  in_edge "docker image inspect ${tag} >/dev/null" ||
    fail "${tag} did not reach the edge host's engine"
done

# --------------------------------------------------------------------------
# Fresh installation
# --------------------------------------------------------------------------
say "Converging a fresh Docker edge"
deploy

say "Proving the host runs no traffic-serving BlitzeCDN packages"
in_edge '! command -v nginx' || fail "nginx was installed on the edge host"
in_edge '! command -v geoipupdate' || fail "geoipupdate was installed on the edge host"
in_edge 'dpkg-query -W nginx 2>/dev/null && exit 1; exit 0' ||
  fail "the nginx package is installed on the edge host"

say "Proving the runtime is a Compose project"
in_edge 'docker compose --file /etc/blitzecdn/compose.yml ps --format "{{.Service}} {{.State}}"'
in_edge 'docker inspect -f "{{.State.Health.Status}}" blitzecdn-edge | grep -qx healthy'
in_edge 'docker inspect -f "{{.HostConfig.NetworkMode}}" blitzecdn-edge | grep -qx host'
in_edge "docker exec blitzecdn-edge nginx -t -c ${ACTIVE_CONF}"
in_edge 'docker exec blitzecdn-edge nginx -V 2>&1 | grep -q -- --with-http_v3_module'
in_edge "docker exec blitzecdn-edge nginx -T -c ${ACTIVE_CONF} 2>&1 | grep -q 'geoip2 ${GEOIP_DB}'"

say "Checking every supported public listener"
for port in 80 8080 8880 2052 2082 2086 2095 443 2053 2083 2087 2096 8443; do
  in_edge "ss -H -lnt | grep -q ':${port} '" || fail "nothing is listening on TCP/${port}"
done
in_edge "ss -H -lnu | grep -q ':443 '" || fail "nothing is listening on UDP/443"
in_edge "grep -qx 'tcp|443|any' /etc/blitzecdn/firewall-rules"
in_edge "grep -qx 'udp|443|any' /etc/blitzecdn/firewall-rules"

# In check mode, which is how the control plane detects drift: activating a
# release is a transaction that always runs, so a repeated real converge always
# reports it. A check run of an edge already serving its release reports
# nothing. `--diff` so it prints exactly what failed to settle. Safe: the task
# rendering the fleet secret is `no_log: true`.
say "Checking provisioning convergence"
converged=$(converge --check --diff)
printf '%s\n' "${converged}"
grep -Eq 'changed=0[[:space:]]' <<<"${converged}" ||
  fail "a repeated converge reported changes"

container_id=$(in_edge 'docker inspect -f "{{.Id}}" blitzecdn-edge')

# --------------------------------------------------------------------------
# Traffic
# --------------------------------------------------------------------------
say "HTTP/1.1 WebSocket sessions through the direct route and internal origin hop"
in_edge '! grep -q "proxy_pass http://blitzecdn_origin_hop;" /etc/blitzecdn/releases/current/nginx/sites-available/ws-direct-test.conf'
in_edge 'grep -q "proxy_pass http://blitzecdn_origin_hop;" /etc/blitzecdn/releases/current/nginx/sites-available/ws-hop-test.conf'
docker exec "${websocket_origin}" python /probe.py probe "${edge_ip}" /harness/websocket-edge.pem

say "Under Attack Mode intercept before origin processing"
challenge=$("${challenge_client[@]}" --http2 -D - -o /dev/null https://site-two.test/private)
printf '%s\n' "${challenge}"
if ! grep -q 'HTTP/2 302' <<<"${challenge}"; then
  in_edge 'docker logs --tail 50 blitzecdn-edge' || true
fi
grep -q 'HTTP/2 302' <<<"${challenge}"
grep -qi '^x-blitzecdn-mitigation: challenge' <<<"${challenge}"
grep -Eqi '^location: (https://site-two\.test)?/\.blitzecdn/challenge\?token=' <<<"${challenge}"
if grep -qi '^x-cache-status:' <<<"${challenge}"; then
  fail "Under Attack Mode challenge entered the CDN cache flow"
fi

say "HTTP/1.1 request"
http1=$("${client[@]}" --http1.1 -o /dev/null -w 'protocol=%{http_version} code=%{http_code}\n' https://site-one.test/)
printf '%s' "${http1}"
grep -q 'protocol=1.1 code=200' <<<"${http1}"

say "HTTP/2 request"
http2=$("${client[@]}" --http2 -o /dev/null -w 'protocol=%{http_version} code=%{http_code}\n' https://site-one.test/)
printf '%s' "${http2}"
grep -q 'protocol=2 code=200' <<<"${http2}"

say "Edge-wide visitor limits do not throttle ordinary traffic"
in_edge "docker exec blitzecdn-edge nginx -T -c ${ACTIVE_CONF} 2>&1 | grep -q 'limit_conn blitzecdn_conn_per_ip'"
in_edge "docker exec blitzecdn-edge nginx -T -c ${ACTIVE_CONF} 2>&1 | grep -q 'client_body_timeout 10s'"
# A page load's worth of parallel requests from one address, well under the
# per-address ceiling: every one must be served, none refused with 429.
# Bodies go to throwaway files in the --rm client container: one `-o` covers
# only the first URL of a glob, `#1` names one file per request.
burst=$("${client[@]}" --http1.1 --parallel --parallel-max 40 -o '/tmp/burst-#1' -w '%{http_code}\n' 'https://site-one.test/?burst=[1-80]' || true)
if grep -vqx 200 <<<"${burst}"; then
  printf '%s\n' "${burst}" | sort | uniq -c
  fail "ordinary parallel traffic was not all served 200"
fi

say "HTTP/3 request over UDP/443"
http3=$("${client[@]}" --http3-only -D - -o /dev/null -w 'protocol=%{http_version} code=%{http_code}\n' https://site-one.test/)
printf '%s' "${http3}"
grep -q 'protocol=3 code=200' <<<"${http3}"
grep -qi 'alt-svc: h3=":443"; ma=86400' <<<"${http3}"

say "Brotli filter response"
brotli=$("${client[@]}" --http2 -H 'Accept-Encoding: br' -D - -o /dev/null https://site-one.test/)
printf '%s' "${brotli}"
grep -qi 'content-encoding: br' <<<"${brotli}"

say "Hostname access/error isolation and log rotation"
alias_client=(docker run --rm --network "${network}" "${CLIENT_IMAGE}" curl -ksS)
"${alias_client[@]}" --resolve "site-alias.test:443:${edge_ip}" \
  -A 'quoted" backslash\ client' -e 'https://site-alias.test/from?reset=probe-secret' \
  -o /dev/null 'https://site-alias.test/hostname-access-probe?token=probe-secret'
# Flexible mode uses TLS to the origin on alternate HTTPS ports. The test
# origin has no listener on 2053, so this deliberately produces an upstream
# failure in the alias's server block without changing the running edge.
alias_error=$("${alias_client[@]}" --resolve "site-alias.test:2053:${edge_ip}" \
  -o /dev/null -w '%{http_code}' https://site-alias.test:2053/hostname-error-probe)
[[ "${alias_error}" == 502 ]] || fail "the alias did not produce the expected upstream failure"
in_edge "grep -q 'hostname-access-probe' /var/log/nginx/domains/site-alias.test.access.log"
in_edge "! grep -q 'hostname-access-probe' /var/log/nginx/domains/site-one.test.access.log"
in_edge "grep -q 'hostname-error-probe' /var/log/nginx/domains/site-alias.test.error.log"
in_edge "! grep -q 'hostname-error-probe' /var/log/nginx/domains/site-one.test.error.log"
log_identity=$(in_edge 'stat -c "%u:%g:%a" /var/log/nginx/domains/site-alias.test.access.log')
in_edge 'logrotate --force --state /tmp/blitzecdn-logrotate.state /etc/logrotate.d/blitzecdn-nginx'
[[ "$(in_edge 'stat -c "%u:%g:%a" /var/log/nginx/domains/site-alias.test.access.log')" == "${log_identity}" ]] ||
  fail "rotation changed hostname log ownership or permissions"
# Reopening happens asynchronously in the workers after the master is signalled.
for _attempt in {1..10}; do
  "${alias_client[@]}" --resolve "site-alias.test:443:${edge_ip}" \
    -o /dev/null https://site-alias.test/hostname-after-rotation
  if in_edge "grep -q 'hostname-after-rotation' /var/log/nginx/domains/site-alias.test.access.log"; then
    break
  fi
  sleep 1
done
in_edge "grep -q 'hostname-access-probe' /var/log/nginx/domains/site-alias.test.access.log.1"
in_edge "grep -q 'hostname-after-rotation' /var/log/nginx/domains/site-alias.test.access.log"
in_edge 'test -s /var/log/nginx/domains/site-alias.test.error.log.1'

say "Visitor logs and the traffic collector count WebSocket sessions and bytes once"
docker exec -i "${edge}" python3 - <<'PY'
import json
import runpy
from collections import Counter
from datetime import datetime
from pathlib import Path

root = Path('/var/log/nginx/domains')
for hostname in ('site-one.test', 'site-alias.test'):
    records = [
        json.loads(line)
        for path in root.glob(hostname + '.access.log*')
        for line in path.read_text().splitlines()
    ]
    assert records, hostname
    for record in records:
        assert record['schema_version'] == 1
        assert record['hostname'] == hostname
        assert datetime.fromisoformat(record['timestamp']).tzinfo is not None
        for key in ('bytes_sent', 'body_bytes_sent'):
            assert type(record[key]) is int and record[key] >= 0
        assert type(record['status']) is int
        assert record['websocket'] is False
        assert record['websocket_upstream_bytes'] is None
    assert sum(record['bytes_sent'] for record in records) > 0
    if hostname == 'site-alias.test':
        probe = next(r for r in records if '/hostname-access-probe ' in r['request'])
        assert probe['user_agent'] == 'quoted" backslash\\ client'
        # Default privacy settings: no query strings and a truncated address.
        assert probe['request'].startswith('GET /hostname-access-probe HTTP/')
        assert probe['referer'] == 'https://site-alias.test/from'
        assert probe['client_ip'].endswith(('.0', '::')), probe['client_ip']
collector = runpy.run_path(
    '/workspace/src/blitzecdn/capabilities/traffic/ansible/roles/'
    'blitzecdn_traffic_collect/files/collect_traffic.py'
)['collect']
result = collector({'log_directory': str(root)})
assert not result['errors'], result['errors']
for hostname, expected in (
    ('ws-direct.test', {'': 2}),
    ('ws-hop.test', {'BYPASS': 2, '': 1}),
):
    records = [
        record
        for path in root.glob(hostname + '.access.log*')
        for record in map(json.loads, path.read_text().splitlines())
    ]
    sessions = [record for record in records if record['status'] == 101]
    assert Counter(record['cache_status'] for record in sessions) == expected, sessions
    assert len({record['request_id'] for record in sessions}) == len(sessions)
    for session in sessions:
        assert session['hostname'] == hostname, session
        assert session['websocket'] is True, session
        assert type(session['websocket_upstream_bytes']) is int, session
        # A session contributes tunnel bytes alongside the response headers.
        assert session['bytes_sent'] > session['body_bytes_sent'] > 0, session
    # Each route has an uncompressed 8 KiB echo. The first-hop request
    # includes frames and handshake bytes but no second copy for the hop.
    assert 8192 < max(s['websocket_upstream_bytes'] for s in sessions) < 12000, sessions
    assert 8192 < max(s['body_bytes_sent'] for s in sessions) < 12000, sessions
    assert all(r['websocket'] is False for r in records if r['status'] != 101)
    buckets = [
        bucket for batch in result['batches'] for bucket in batch['buckets']
        if bucket['hostname'] == hostname
    ]
    assert sum(b['websocket_sessions'] for b in buckets) == len(sessions)
    assert sum(b['websocket_upstream_bytes'] for b in buckets) == sum(
        s['websocket_upstream_bytes'] for s in sessions
    )
    assert sum(b['websocket_downstream_bytes'] for b in buckets) == sum(
        s['bytes_sent'] for s in sessions
    )
for path in root.glob('*.access.log*'):
    assert b'probe-secret' not in path.read_bytes(), path
PY

say "WebSocket idle timeout and disabled handshakes preserve ordinary HTTP"
docker exec "${websocket_origin}" python /probe.py policy "${edge_ip}"

say "Full Strict verifies upstream WebSocket TLS on both origin routes"
in_edge '! grep -q "proxy_pass http://blitzecdn_origin_hop;" /etc/blitzecdn/releases/current/nginx/sites-available/ws-strict-direct-test.conf'
in_edge 'grep -q "proxy_pass http://blitzecdn_origin_hop;" /etc/blitzecdn/releases/current/nginx/sites-available/ws-strict-hop-test.conf'
docker exec "${websocket_origin}" python /probe.py tls "${edge_ip}" \
  /harness/websocket-edge.pem /harness/edge-trust/origin-root.crt

# A 502 could also be a dead listener. Match the TLS failure on each route.
for log in /var/log/nginx/domains/ws-strict-direct.test.error.log /var/log/nginx/error.log; do
  in_edge "grep -F 'upstream SSL certificate does not match' ${log} | grep -qF '/upstream-tls/wrong-name'"
  for reason in untrusted missing-intermediate; do
    in_edge "grep -F 'upstream SSL certificate verify error' ${log} | grep -qF '/upstream-tls/${reason}'"
  done
done

websocket_metrics() {
  in_edge 'curl --fail --silent --show-error http://127.0.0.1:8090/websocket_metrics'
}

websocket_sample() {
  awk -v "metric=$1" '$1 == metric {print $2; found = 1} END {if (!found) exit 1}' <<<"$2"
}

say "WebSocket budgets isolate zones and account for each visitor connection once"
websocket_before=$(websocket_metrics)
docker exec "${websocket_origin}" python /probe.py limits "${edge_ip}" /harness/websocket-edge.pem
in_edge 'grep -F "blitzecdn_ws_site" /var/log/nginx/domains/ws-direct.test.error.log | grep -qF "/capacity/site-limit"'
in_edge 'grep -F "blitzecdn_ws_zone" /var/log/nginx/domains/ws-hop.test.error.log | grep -qF "/capacity/zone-limit"'
in_edge 'grep -F "blitzecdn_ws_edge" /var/log/nginx/domains/ws-strict-direct.test.error.log | grep -qF "/capacity/edge-limit"'
in_edge 'grep -F "blitzecdn_ws_handshake" /var/log/nginx/domains/ws-hop.test.error.log | grep -qF "/capacity/handshake-rate"'
websocket_after=$(websocket_metrics)
[[ $(websocket_sample blitzecdn_websocket_active_sessions "${websocket_after}") == 0 ]] ||
  fail "a closed WebSocket still contributed to the active-session gauge"
for expectation in accepted:5 connection_limit:3 rate_limit:1; do
  outcome=${expectation%:*}
  sample="blitzecdn_websocket_handshakes_total{outcome=\"${outcome}\"}"
  before=$(websocket_sample "${sample}" "${websocket_before}")
  after=$(websocket_sample "${sample}" "${websocket_after}")
  ((after - before == ${expectation#*:})) ||
    fail "WebSocket metrics counted $((after - before)) handshakes with outcome ${outcome}"
done
[[ $(websocket_sample 'blitzecdn_websocket_handshakes_total{outcome="failed"}' "${websocket_before}") -gt 0 ]] ||
  fail "origin or policy failures were absent from the WebSocket handshake counter"
if in_edge "curl --fail --silent --max-time 2 http://${edge_ip}:8090/websocket_metrics"; then
  fail "the WebSocket metrics listener was reachable from the edge network"
fi

say "WebSocket reconnections survive origin loss on both proxy routes"
exercise_websocket_failover() {
  local route=$1 error_log=$2 log="${workdir}/websocket-failover-$1.log"
  local probe_pid failed_path=''
  docker exec "${websocket_origin}" python /probe.py failover "${edge_ip}" \
    /harness/websocket-edge.pem "${route}" >"${log}" 2>&1 &
  probe_pid=$!
  for _ in $(seq 40); do
    failed_path=$(sed -n 's/^Pool sessions ready //p' "${log}")
    [[ -n ${failed_path} ]] && break
    kill -0 "${probe_pid}" 2>/dev/null || break
    sleep 0.25
  done
  if [[ -z ${failed_path} ]]; then
    cat "${log}"
    fail "the ${route} WebSocket probe did not connect to both origins"
  fi
  docker kill --signal USR1 "${websocket_pool_a}" >/dev/null
  if ! wait "${probe_pid}"; then
    cat "${log}"
    fail "the ${route} WebSocket reconnection probe failed"
  fi
  # A reconnect must reach the survivor even when the handshake first tries
  # the dead address. The internal hop's errors are in the shared error log.
  in_edge "grep -F '/failover/${route}/reconnect-' ${error_log} | grep -qF 'Connection refused'" ||
    fail "the ${route} probe did not exercise a refused upstream handshake"
  if docker logs "${websocket_pool_b}" 2>&1 | grep -Fx "Accepted ${failed_path}"; then
    fail "the failed session's handshake was replayed on the surviving origin"
  fi
}
exercise_websocket_failover direct /var/log/nginx/domains/ws-pool-direct.test.error.log
docker kill --signal USR2 "${websocket_pool_a}" >/dev/null
wait_for_pool_listener "${websocket_pool_a}" a 2
exercise_websocket_failover hop /var/log/nginx/error.log

# --------------------------------------------------------------------------
# Path-rule redirects
# --------------------------------------------------------------------------
# A redirect's `return` runs in nginx's rewrite phase, so the locations put it
# two named hops behind the host's fragments (docs/design/path-rules.md). The
# rendered configuration says where each directive sits; only a request says
# that limit_req, allow/deny and auth_request answer before the redirect does.
redirect_hosts=(redirect-plain redirect-country redirect-sources redirect-rate
  redirect-attack redirect-maintenance)

# What a failed redirect check needs: the rendered servers, and what each
# host logged.
redirect_diagnostics() {
  local name
  for name in "${redirect_hosts[@]}"; do
    printf -- '--- %s: rendered server\n' "${name}"
    in_edge "cat /etc/blitzecdn/releases/current/nginx/sites-available/${name}-test.conf" || true
    printf -- '--- %s: access and error logs\n' "${name}"
    in_edge "tail -n 20 /var/log/nginx/domains/www.${name}.test.access.log /var/log/nginx/domains/www.${name}.test.error.log" || true
  done
  in_edge 'docker logs --tail 50 blitzecdn-edge' || true
}

# A request from the edge host itself: its source is the loopback, which the
# visitors' network can never be.
from_loopback() {
  in_edge "curl -sS -o /dev/null -D - -A blitzecdn-redirect-probe/1 -H 'Host: $1' 'http://127.0.0.1$2'"
}

# The status line and Location of a response, or a failure naming both.
# absolute_redirect is on, so Nginx answers a relative target as
# http://HOST/...; the path alone is accepted too, and no other host.
expect_redirect() {
  local response=$1 host=$2 status=$3 location=$4 what=$5 answered
  printf '%s\n' "${response}"
  answered=$(sed -n 's/^[Ll]ocation: \(.*\)\r$/\1/p' <<<"${response}")
  answered=${answered#"http://${host}"}
  if ! grep -q "^HTTP/1.1 ${status} " <<<"${response}" ||
    [[ ${answered} != "${location}" ]]; then
    redirect_diagnostics
    fail "${what}: expected ${status} to ${location}"
  fi
}

say "A redirect answers only after the host's access control"
# Every request the probe makes is a visitor's, from the outer network.
if ! docker run --rm --network "${network}" -v "${project_dir}:/workspace:ro" \
  python:3.14-alpine python -I /workspace/tests/integration/redirect_probe.py "${edge_ip}"; then
  redirect_diagnostics
  fail "a path-rule redirect answered before the host's access control"
fi

say "The exempt and the undenied are still redirected"
# The same rules refuse a source, not the path: the loopback is not denied,
# and it is the maintenance host's allow_sources exemption.
expect_redirect "$(from_loopback www.redirect-sources.test /old/a?x=1)" \
  www.redirect-sources.test 301 '/new/a?x=1' "a source the firewall does not deny"
expect_redirect "$(from_loopback www.redirect-maintenance.test /old/a)" \
  www.redirect-maintenance.test 301 /new/a "a source exempt from maintenance"

# --------------------------------------------------------------------------
# HTTP-01
# --------------------------------------------------------------------------
# The one flow where the controller writes on the host and the runtime reads
# through a bind mount, as the image's uid. Driven through the shipped playbook,
# since the writer and server agreeing is the property.
say "Serving an HTTP-01 challenge the way ACME asks for one"
readonly ACME_TOKEN=blitzecdn-integration-token
readonly ACME_VALIDATION=blitzecdn-integration-token.EhSCDKFbQfBRXBcJ2Vd0
readonly ACME_PLAYBOOK=src/blitzecdn/capabilities/tls/ansible/playbooks/acme-challenge.yml
readonly ACME_URL="http://site-one.test/.well-known/acme-challenge/${ACME_TOKEN}"
# Port 80 and no -f: the code is the assertion, and a CA does not follow
# redirects either.
acme_client=(docker run --rm --network "${network}" "${CLIENT_IMAGE}" curl -sS --resolve "site-one.test:80:${edge_ip}")

publish_challenge() {
  in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} ansible-playbook \
    -i tests/integration/edges-local.ini ${ACME_PLAYBOOK} \
    -e blitzecdn_acme_action=$1 \
    -e blitzecdn_acme_domain=site-one.test \
    -e blitzecdn_acme_token=${ACME_TOKEN} \
    -e blitzecdn_acme_validation=${ACME_VALIDATION}"
}

publish_challenge present || fail "the ACME challenge playbook could not publish a token"

served=$("${acme_client[@]}" -o /dev/null -w '%{http_code}' "${ACME_URL}")
if [[ ${served} != 200 ]]; then
  # Numeric ownership: only the uid crosses the mount.
  in_edge 'ls -lna /var/lib/blitzecdn/acme/.well-known/acme-challenge' || true
  in_edge 'docker exec blitzecdn-edge id' || true
  in_edge 'docker logs --tail 20 blitzecdn-edge' || true
  fail "the edge answered ${served} for a challenge that is on its own disk"
fi

body=$("${acme_client[@]}" "${ACME_URL}")
[[ ${body} == "${ACME_VALIDATION}" ]] ||
  fail "the edge served '${body}' rather than the validation value"

# A token outliving its order could answer the next validation wrongly.
publish_challenge absent || fail "the ACME challenge playbook could not withdraw a token"
withdrawn=$("${acme_client[@]}" -o /dev/null -w '%{http_code}' "${ACME_URL}")
[[ ${withdrawn} == 404 ]] ||
  fail "the withdrawn challenge is still served (${withdrawn})"

# --------------------------------------------------------------------------
# Configuration deployment is a reload, never a replacement
# --------------------------------------------------------------------------
start_websocket_drain() {
  local transition=$1
  drain_log="${workdir}/websocket-drain-${transition}.log"
  docker exec "${websocket_origin}" python /probe.py drain "${edge_ip}" \
    /harness/websocket-edge.pem "${transition}" >"${drain_log}" 2>&1 &
  drain_pid=$!
  for _ in $(seq 40); do
    if grep -qx 'Drain sessions ready' "${drain_log}"; then
      return
    fi
    kill -0 "${drain_pid}" 2>/dev/null || break
    sleep 0.25
  done
  cat "${drain_log}"
  fail "the WebSocket drain probe did not open its sessions"
}

finish_websocket_drain() {
  if ! wait "${drain_pid}"; then
    cat "${drain_log}"
    fail "the WebSocket drain probe failed"
  fi
}

say "A configuration change reloads rather than recreates the container"
in_edge 'install -d -m 0755 /var/cache/nginx/blitzecdn/keep && touch /var/cache/nginx/blitzecdn/keep/marker'
start_websocket_drain reload
deploy blitzecdn_nginx_hsts_enabled=true blitzecdn_nginx_access_log_enabled=false
finish_websocket_drain
websocket_reloaded=$(websocket_metrics)
[[ $(websocket_sample blitzecdn_websocket_active_sessions "${websocket_reloaded}") == 0 ]] ||
  fail "a completed WebSocket remained active after reloading with access logs disabled"
in_edge "docker inspect -f '{{.Id}}' blitzecdn-edge | grep -qx '${container_id}'" ||
  fail "a configuration change replaced the edge container"
hsts=$("${client[@]}" --http2 -D - -o /dev/null https://site-one.test/)
grep -qi '^strict-transport-security:' <<<"${hsts}" ||
  fail "the reloaded configuration is not in force"

say "An invalid configuration is refused and rolled back"
conf_d=/etc/blitzecdn/releases/current/nginx/conf.d
broken=$(in_edge "printf 'this is not nginx configuration\n' > ${conf_d}/zz-broken.conf; docker exec blitzecdn-edge nginx -t -c ${ACTIVE_CONF} 2>&1; rm -f ${conf_d}/zz-broken.conf" || true)
grep -qi 'emerg' <<<"${broken}" ||
  fail "the containerised nginx accepted a broken configuration"
in_edge "docker exec blitzecdn-edge nginx -t -c ${ACTIVE_CONF}"

# --------------------------------------------------------------------------
# Image upgrade
# --------------------------------------------------------------------------
say "Upgrading the edge runtime image"
start_websocket_drain stop
websocket_open=$(websocket_metrics)
[[ $(websocket_sample blitzecdn_websocket_active_sessions "${websocket_open}") == 2 ]] ||
  fail "the active-session gauge did not count both direct and origin-hop sockets"
deploy blitzecdn_edge_image="${EDGE_TAG_NEXT}"
finish_websocket_drain
websocket_replaced=$(websocket_metrics)
[[ $(websocket_sample blitzecdn_websocket_active_sessions "${websocket_replaced}") == 0 ]] ||
  fail "the replacement edge reported sockets from the old process"
in_edge "docker inspect -f '{{.Id}}' blitzecdn-edge | grep -qx '${container_id}'" &&
  fail "an image upgrade did not replace the edge container"
in_edge 'docker inspect -f "{{.Config.Image}}" blitzecdn-edge'
in_edge 'test -f /var/cache/nginx/blitzecdn/keep/marker' ||
  fail "the upgrade destroyed the cache"
in_edge 'test -s /etc/blitzecdn/tls/integration.key' ||
  fail "the upgrade destroyed the TLS material"
in_edge 'docker inspect -f "{{.State.Health.Status}}" blitzecdn-edge | grep -qx healthy'
upgraded_id=$(in_edge 'docker inspect -f "{{.Id}}" blitzecdn-edge')

say "Traffic survived the upgrade"
"${client[@]}" --http3-only -o /dev/null -w 'protocol=%{http_version} code=%{http_code}\n' https://site-one.test/ |
  grep -q 'protocol=3 code=200'

# --------------------------------------------------------------------------
# Rollback
# --------------------------------------------------------------------------
say "A broken image is refused and the previous one restored"
rollback=$(deploy blitzecdn_edge_image="${EDGE_TAG_BROKEN}" 2>&1 || true)
printf '%s\n' "${rollback}"
grep -q 'failed=1' <<<"${rollback}" ||
  fail "converging a broken edge image reported success"
in_edge 'docker inspect -f "{{.State.Health.Status}}" blitzecdn-edge | grep -qx healthy' ||
  fail "the edge did not come back after a failed image upgrade"
"${client[@]}" --http2 -o /dev/null -w 'code=%{http_code}\n' https://site-one.test/ | grep -q 'code=200'
in_edge "grep -q '${EDGE_TAG_NEXT}' /var/lib/blitzecdn/edge/image" ||
  fail "the recorded image is not the one that was rolled back to"

# --------------------------------------------------------------------------
# Restart
# --------------------------------------------------------------------------
say "The stack returns after the engine restarts"
in_edge 'systemctl restart docker'
for _ in $(seq 30); do
  in_edge 'docker inspect -f "{{.State.Health.Status}}" blitzecdn-edge 2>/dev/null | grep -qx healthy' && break
  sleep 2
done
in_edge 'docker inspect -f "{{.State.Health.Status}}" blitzecdn-edge | grep -qx healthy' ||
  fail "the edge did not return after the engine restarted"
"${client[@]}" --http2 -o /dev/null -w 'code=%{http_code}\n' https://site-one.test/ | grep -q 'code=200'
[[ ${upgraded_id} != "" ]]

# --------------------------------------------------------------------------
# Firewall and HTTP/3 stay in step
# --------------------------------------------------------------------------
say "Withdrawing stale UDP/443 firewall state"
in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} ansible-playbook -i localhost, tests/integration/http3-firewall-disabled.yml"
in_edge "grep -qx 'tcp|443|any' /etc/blitzecdn/firewall-rules"
in_edge "! grep -q '^udp|443|any$' /etc/blitzecdn/firewall-rules"

# --------------------------------------------------------------------------
# Teardown, both kinds
# --------------------------------------------------------------------------
say "Removing the runtime without destroying what it served"
in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} ansible-playbook -i localhost, tests/integration/edge-teardown.yml -e blitzecdn_edge_teardown_remove_data=false"
in_edge 'docker ps -a --format "{{.Names}}" | grep -qx blitzecdn-edge' &&
  fail "the edge container survived a runtime teardown"
in_edge 'test -s /etc/blitzecdn/tls/integration.key' ||
  fail "a runtime teardown destroyed the TLS material"
in_edge 'test -d /var/cache/nginx/blitzecdn' ||
  fail "a runtime teardown destroyed the cache"
in_edge 'test -s /var/log/nginx/domains/site-alias.test.access.log.1' ||
  fail "a runtime teardown destroyed retained hostname logs"
in_edge '! test -e /etc/logrotate.d/blitzecdn-nginx' ||
  fail "a runtime teardown left the log rotation policy"

say "Destroying the persistent state on request"
in_edge "cd /workspace && ANSIBLE_ROLES_PATH=${ROLES_PATH} ansible-playbook -i localhost, tests/integration/edge-teardown.yml"
in_edge '! test -e /etc/blitzecdn' || fail "the state tree survived a destructive teardown"
in_edge '! test -e /var/cache/nginx/blitzecdn' || fail "the cache survived a destructive teardown"
in_edge '! test -e /var/lib/blitzecdn/acme' || fail "the ACME state survived a destructive teardown"

say "Docker edge integration passed"
