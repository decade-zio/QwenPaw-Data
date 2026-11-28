#!/bin/sh
# QwenPaw-Data application entrypoint.
#
# One container runs the whole application: the Auth control plane, the
# Context (DataBridge) service, the Host runtime, the Console portal and
# nginx. They all share the loopback interface of this container, which is
# what the Console package requires of its peers: it refuses any non-loopback
# upstream and rejects any peer that is not on the loopback interface.
#
# nginx is the only listener that Docker publishes.

set -eu

DATA_HOME="${QWENPAW_DATA_HOME:-/data/qwenpaw-data}"
AUTH_PORT="${QWENPAW_DATA_AUTH_PORT:-8088}"
CONTEXT_PORT="${QWENPAW_DATA_CONTEXT_PORT:-8765}"
HOST_PORT="${QWENPAW_DATA_HOST_PORT:-8089}"
CONSOLE_PORT="${QWENPAW_DATA_CONSOLE_PORT:-8767}"

mkdir -p "${DATA_HOME}"

# The control plane database is shared by every service.
: "${QWENPAW_DATA_DB_URL:=sqlite:///${DATA_HOME}/control_plane.db}"
export QWENPAW_DATA_DB_URL

PIDS=""

shutdown() {
    trap - TERM INT EXIT
    for pid in ${PIDS}; do
        kill -TERM "${pid}" 2>/dev/null || true
    done
    for pid in ${PIDS}; do
        wait "${pid}" 2>/dev/null || true
    done
}
trap shutdown TERM INT EXIT

# --- Auth -------------------------------------------------------------------
# The control plane owns the shared database and every tenant, workspace and
# user record. It starts first: the other services validate their
# configuration against it on boot.
python -m uvicorn qwenpaw_data_auth.server:app \
    --host 127.0.0.1 --port "${AUTH_PORT}" \
    --proxy-headers --forwarded-allow-ips='*' &
PIDS="${PIDS} $!"

wait_for() {
    label="$1"
    url="$2"
    attempts=0
    while [ "${attempts}" -lt 120 ]; do
        if curl -fsS -o /dev/null "${url}" 2>/dev/null; then
            echo "ready: ${label}"
            return 0
        fi
        attempts=$((attempts + 1))
        sleep 1
    done
    echo "timed out waiting for ${label}" >&2
    return 1
}

# The console guards its portal endpoints with a header, so the probe sends
# it.
wait_for_console() {
    label="$1"
    url="$2"
    attempts=0
    while [ "${attempts}" -lt 120 ]; do
        if curl -fsS -o /dev/null -H 'x-qwenpaw-console: 1' "${url}" 2>/dev/null; then
            echo "ready: ${label}"
            return 0
        fi
        attempts=$((attempts + 1))
        sleep 1
    done
    echo "timed out waiting for ${label}" >&2
    return 1
}

wait_for "Auth API" "http://127.0.0.1:${AUTH_PORT}/api/health"

# --- Workspace provisioner --------------------------------------------------
# Starts one Neo4j container per queued Workspace, the way the upstream
# provisioner does. The container joins this deployment's Docker network and
# is addressed by container name — inside a container, loopback is the
# container itself, so the upstream "bolt://127.0.0.1:<port>" form does not
# apply here.
#
# A Workspace needs its own instance: node keys are derived from business
# identity and do not include `workspace_id`, and the uniqueness constraint
# sits on `key` alone, so two Workspaces in one database would generate the
# same key and collide on write.
python /usr/local/bin/qwenpaw-provisioner.py --dsn "${QWENPAW_DATA_DB_URL}" &
PIDS="${PIDS} $!"

# --- Host ------------------------------------------------------------------
# The Host creates its own tables in the shared control plane. The Context
# service validates those tables while it starts, so the Host comes first.
python -m uvicorn qwenpaw_data.host.core.api.app:app \
    --host 127.0.0.1 --port "${HOST_PORT}" \
    --proxy-headers --forwarded-allow-ips='*' &
PIDS="${PIDS} $!"

wait_for "Host API" "http://127.0.0.1:${HOST_PORT}/health"

# --- Context ---------------------------------------------------------------
python -m uvicorn context_manager.api.server:app \
    --host 127.0.0.1 --port "${CONTEXT_PORT}" \
    --proxy-headers --forwarded-allow-ips='*' &
PIDS="${PIDS} $!"

wait_for "Context API" "http://127.0.0.1:${CONTEXT_PORT}/api/health"

# --- Console ---------------------------------------------------------------
# The Console serves the packaged chat and DataBridge user interfaces.
#
# Its runtime configuration is rewritten by nginx: the published package
# marks the deployment as a local portal, which tells the browser that the
# console signs in on the user's behalf. This deployment runs the multi-user
# mode, where the browser signs in against the Auth service itself.
python -m qwenpaw_data.console \
    --host-url "http://127.0.0.1:${HOST_PORT}" \
    --bridge-url "http://127.0.0.1:${CONTEXT_PORT}" \
    --port "${CONSOLE_PORT}" &
PIDS="${PIDS} $!"

wait_for_console "Console" "http://127.0.0.1:${CONSOLE_PORT}/portal/config"

# --- nginx -----------------------------------------------------------------
# nginx runs in the foreground and is the only published listener.
nginx -g 'daemon off;' &
PIDS="${PIDS} $!"

echo "QwenPaw-Data is listening on port ${QWENPAW_DATA_PUBLIC_PORT:-8080}"

# Keep the container alive; the trap shuts every process down together.
wait
