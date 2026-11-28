#!/usr/bin/env python3
"""Consume the Workspace provisioning queue and create a graph instance.

Tenant onboarding and tenant-admin Workspace creation only write queue state
to the control plane; they never touch Docker themselves. This worker claims
those rows and gives each Workspace its own Neo4j instance.

**A Workspace needs its own Neo4j instance.** Node keys are derived from
business identity and do not include `workspace_id`, and the uniqueness
constraint sits on `key` alone, so two Workspaces sharing one database would
generate the same key and collide on write.

The instance is created through the Docker daemon, the way the upstream
provisioner does it, with two differences that a container deployment forces:

* The new container joins this container's Docker network and is addressed by
  its container name. The upstream tool publishes a host port and reaches the
  instance through ``127.0.0.1``, which a container cannot do — inside a
  container, loopback is the container itself.
* Its data lives in a named Docker volume, so no host path has to be shared
  with the application container.

The claim is an atomic guarded UPDATE, so several workers can share the
queue, and a restart resumes from the control-plane state.

Usage (normally started by the container entrypoint):

    python deploy/workspace_provisioner.py --dsn "$QWENPAW_DATA_DB_URL"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from qwenpaw_data_auth.database import get_db, query_one

DEFAULT_IMAGE = "neo4j:5.20-community"
#: Container and volume prefix. Matches the compose services of this
#: deployment, so every container it owns is named alike.
CONTAINER_PREFIX = "qwenpaw-data-neo4j-"
NEO4J_PORT = 7687
NETWORK_ENV = "QWENPAW_DATA_DOCKER_NETWORK"


def log(message: str) -> None:
    print(f"[provisioner] {message}", flush=True)


class ProvisionError(RuntimeError):
    """A provisioning step failed; the message is shown to the operator."""


# --------------------------------------------------------------------------- #
#  Docker
# --------------------------------------------------------------------------- #


def run(*args: str, capture: bool = False) -> str:
    """Run the Docker CLI, raising with its stderr on failure."""
    try:
        result = subprocess.run(
            args,
            check=True,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise ProvisionError(
            "the docker CLI is missing from this image",
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or f"exit {exc.returncode}"
        raise ProvisionError(f"{' '.join(args[:2])} failed: {detail}") from exc
    return (result.stdout or "").strip() if capture else ""


def docker_available() -> bool:
    """Whether the Docker daemon answers from this container."""
    try:
        run("docker", "version", "--format", "{{.Server.Version}}", capture=True)
    except ProvisionError:
        return False
    return True


def detect_network() -> str:
    """Return the Docker network this container is attached to.

    A container that starts another one must put it on the same network, or
    the application cannot resolve the new container's name.
    """
    configured = os.environ.get(NETWORK_ENV, "").strip()
    if configured:
        return configured
    listed = run(
        "docker",
        "inspect",
        "-f",
        "{{range $name, $value := .NetworkSettings.Networks}}{{$name}} {{end}}",
        socket.gethostname(),
        capture=True,
    )
    networks = [name for name in listed.split() if name]
    if not networks:
        raise ProvisionError(
            f"cannot detect this container's Docker network; set {NETWORK_ENV}",
        )
    for name in networks:
        if "qwenpaw" in name:
            return name
    return networks[0]


def ensure_image(image: str) -> None:
    """Pull the Neo4j image only when it is not present yet."""
    try:
        run("docker", "image", "inspect", image, capture=True)
        return
    except ProvisionError:
        log(f"pulling {image}")
    try:
        run("docker", "pull", image)
    except ProvisionError as exc:
        raise ProvisionError(
            f"cannot pull {image}: {exc}. Pre-pull it on the host, or point "
            "NEO4J_COMMUNITY_IMAGE at an image that is already available.",
        ) from exc


def container_exists(name: str) -> bool:
    return (
        subprocess.run(
            ["docker", "inspect", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def safe_name(value: str) -> str:
    """Return a container/volume-safe slug."""
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-.").lower()
    if not slug:
        raise ProvisionError(f"cannot derive a container name from {value!r}")
    return slug[:48]


# --------------------------------------------------------------------------- #
#  Credentials and graph schema
# --------------------------------------------------------------------------- #


def secret_document() -> dict[str, Any]:
    """Read the shared credential document.

    Every instance is created with the same credentials, so one document
    serves them all.
    """
    raw = os.environ.get("NEO4J_SECRET", "").strip()
    if not raw:
        raise RuntimeError("NEO4J_SECRET must hold the graph credential JSON")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise RuntimeError("NEO4J_SECRET must be a JSON object")
    for field in ("user", "password"):
        if not str(document.get(field) or "").strip():
            raise RuntimeError(f"NEO4J_SECRET is missing {field!r}")
    # Neo4j Community has a single logical database.
    document["database"] = str(document.get("database") or "neo4j").strip() or "neo4j"
    return document


def wait_until_ready(
    endpoint: str,
    user: str,
    password: str,
    timeout: int,
) -> None:
    """Poll Bolt until the instance answers."""
    from neo4j import GraphDatabase
    from neo4j.exceptions import Neo4jError, ServiceUnavailable

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with GraphDatabase.driver(
                endpoint,
                auth=(user, password),
                connection_timeout=5,
            ) as driver:
                driver.verify_connectivity()
            return
        except (ServiceUnavailable, OSError, Neo4jError) as exc:
            last_error = exc
            time.sleep(2)
    raise ProvisionError(
        f"Neo4j did not become ready at {endpoint} within {timeout}s: {last_error}",
    )


def prepare_graph(
    tenant_id: str,
    workspace_id: str,
    endpoint: str,
    secret: dict[str, Any],
) -> None:
    """Install the graph schema for one Workspace scope."""
    from context_manager.store.neo4j import GraphTarget, Neo4jRuntime
    from context_manager.store.neo4j.physical_schema import ensure_schema
    from neo4j import GraphDatabase

    target = GraphTarget(tenant_id, workspace_id, database=secret["database"])
    with GraphDatabase.driver(
        endpoint,
        auth=(secret["user"], secret["password"]),
    ) as driver:
        ensure_schema(Neo4jRuntime(driver, target))


def activate(
    dsn: str,
    workspace_id: str,
    tenant_id: str,
    endpoint: str,
    secret_ref: str,
    instance_version: str,
) -> None:
    """Flip the Workspace, its tenant and its pending users to active."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with get_db(dsn) as conn:
        # SQLite needs IMMEDIATE to serialize writers. PostgreSQL rejects it.
        if conn._c.dialect.name == "sqlite":
            conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            """
            UPDATE workspaces
            SET endpoint_ref = ?, secret_ref = ?, instance_status = 'ready',
                instance_version = ?, status = 'active'
            WHERE id = ? AND instance_status = 'provisioning'
              AND status = 'provisioning'
            """,
            (endpoint, secret_ref, instance_version, workspace_id),
        )
        if updated.rowcount != 1:
            conn.rollback()
            raise RuntimeError("workspace is no longer provisioning")
        conn.execute(
            """
            UPDATE tenants
            SET status = 'active', onboarding_state = 'ready',
                onboarding_error = NULL
            WHERE id = ? AND status = 'provisioning'
              AND onboarding_state = 'pending'
            """,
            (tenant_id,),
        )
        conn.execute(
            """
            UPDATE users
            SET status = 'active', token_revoked_before = ?
            WHERE tenant_id = ? AND status = 'pending'
            """,
            (now, tenant_id),
        )
        conn.commit()


# --------------------------------------------------------------------------- #
#  Instance creation
# --------------------------------------------------------------------------- #


def create_instance(
    dsn: str,
    workspace: dict[str, Any],
    *,
    image: str,
    timeout: int,
) -> str:
    """Create and register a dedicated Neo4j container for the Workspace."""
    workspace_id = str(workspace["id"])
    tenant_id = str(workspace["tenant_id"])

    if not docker_available():
        raise ProvisionError(
            "the Docker daemon is unreachable from this container. Mount "
            "/var/run/docker.sock into it, or pre-register an instance with "
            "deploy/bootstrap_tenant.py and point the Workspace at it.",
        )

    slug = safe_name(workspace_id)
    container = f"{CONTAINER_PREFIX}{slug}"
    if container_exists(container):
        raise ProvisionError(
            f"container {container} already exists; refusing to rotate its "
            "credential implicitly",
        )

    network = detect_network()
    ensure_image(image)

    # Every instance uses the deployment's shared credential, so one
    # NEO4J_SECRET document serves them all. The upstream provisioner
    # generates a random password per container and stores it in a
    # per-workspace secret file; a single shared document is simpler here
    # because the instances never leave this deployment's network.
    secret = secret_document()
    user = secret["user"]
    password = secret["password"]
    log(f"starting {container} on network {network}")
    run(
        "docker",
        "run",
        "-d",
        "--name",
        container,
        "--hostname",
        slug,
        "--restart",
        "unless-stopped",
        "--network",
        network,
        "--label",
        f"dataaxon.workspace={workspace_id}",
        "-v",
        f"{container}-data:/data",
        "-v",
        f"{container}-logs:/logs",
        "-e",
        f"NEO4J_AUTH={user}/{password}",
        "-e",
        "NEO4J_server_http_enabled=false",
        "-e",
        "NEO4J_dbms_usage__report_enabled=false",
        "-e",
        'NEO4J_PLUGINS=["apoc"]',
        "-e",
        "NEO4J_dbms_security_procedures_unrestricted=apoc.*",
        image,
    )

    endpoint = f"bolt://{container}:{NEO4J_PORT}"
    try:
        wait_until_ready(endpoint, user, password, timeout)
        log(f"{container} answers on {endpoint}")

        prepare_graph(tenant_id, workspace_id, endpoint, secret)
        activate(dsn, workspace_id, tenant_id, endpoint, "env://NEO4J_SECRET", image)
    except Exception:
        # Never leave a half-provisioned instance behind: the next attempt
        # would refuse to reuse it and the Workspace would stay stuck.
        log(f"rolling back {container}")
        subprocess.run(
            ["docker", "rm", "-f", container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raise
    return endpoint


# --------------------------------------------------------------------------- #
#  Queue
# --------------------------------------------------------------------------- #


def claim_next(dsn: str) -> dict[str, Any] | None:
    """Atomically claim one queued Workspace.

    The guarded UPDATE is the claim: a competing worker that grabbed the same
    row first flips it out of `queued`, so this UPDATE affects zero rows.
    """
    with get_db(dsn) as conn:
        workspace = query_one(
            conn,
            """
            SELECT w.id AS id, w.tenant_id AS tenant_id,
                   w.instance_version AS instance_version,
                   w.endpoint_ref AS endpoint_ref,
                   w.secret_ref AS secret_ref
            FROM workspaces w
            JOIN tenants t ON t.id = w.tenant_id
            WHERE w.instance_status = 'queued'
              AND w.status = 'provisioning'
              AND t.status IN ('active', 'provisioning')
            ORDER BY w.created_at
            LIMIT 1
            """,
        )
        if not workspace:
            conn.rollback()
            return None
        updated = conn.execute(
            """
            UPDATE workspaces
            SET instance_status = 'provisioning'
            WHERE id = ? AND instance_status = 'queued' AND status = 'provisioning'
            """,
            (workspace["id"],),
        )
        if updated.rowcount != 1:
            conn.rollback()
            return None
        conn.commit()
        return dict(workspace)


def mark_failed(dsn: str, workspace: dict[str, Any], error: str) -> None:
    """Record the failure without knocking an active tenant offline."""
    detail = error.strip()[-2000:] or "Workspace provisioning failed"
    with get_db(dsn) as conn:
        conn.execute(
            """
            UPDATE workspaces
            SET instance_status = 'failed', status = 'provisioning'
            WHERE id = ? AND instance_status = 'provisioning'
            """,
            (workspace["id"],),
        )
        # Only demote the tenant while it is still onboarding. A failed extra
        # Workspace of an already-active tenant must keep that tenant online.
        conn.execute(
            """
            UPDATE tenants
            SET onboarding_state = 'failed', onboarding_error = ?
            WHERE id = ? AND status = 'provisioning' AND onboarding_state = 'pending'
            """,
            (detail, workspace["tenant_id"]),
        )
        conn.commit()
    log(f"workspace {workspace['id']} failed: {detail}")


def process_one(dsn: str, *, image: str, timeout: int) -> bool:
    """Provision one queued Workspace. Returns False when the queue is empty."""
    workspace = claim_next(dsn)
    if workspace is None:
        return False

    workspace_id = workspace["id"]
    tenant_id = workspace["tenant_id"]
    log(f"provisioning workspace {workspace_id} (tenant {tenant_id})")
    try:
        registered = str(workspace.get("endpoint_ref") or "").strip()
        if registered:
            # Already has an instance: only the schema and the activation
            # remain. The deployment's first workspace uses the shared one.
            secret = secret_document()
            prepare_graph(tenant_id, workspace_id, registered, secret)
            activate(
                dsn,
                workspace_id,
                tenant_id,
                registered,
                "env://NEO4J_SECRET",
                "neo4j",
            )
            log(f"workspace {workspace_id} activated on {registered}")
        else:
            endpoint = create_instance(
                dsn,
                workspace,
                image=image,
                timeout=timeout,
            )
            log(f"workspace {workspace_id} ready on {endpoint}")
    except Exception as exc:  # noqa: BLE001 - one bad row must not stop the loop
        mark_failed(dsn, workspace, f"{type(exc).__name__}: {exc}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dsn",
        default=os.environ.get("QWENPAW_DATA_DB_URL", ""),
        help="Control-plane DSN (default: QWENPAW_DATA_DB_URL)",
    )
    parser.add_argument(
        "--image",
        default=os.environ.get("NEO4J_COMMUNITY_IMAGE", DEFAULT_IMAGE),
    )
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument(
        "--once",
        action="store_true",
        help="Drain the current queue and exit",
    )
    args = parser.parse_args()

    if not args.dsn:
        print("--dsn or QWENPAW_DATA_DB_URL is required", file=sys.stderr)
        return 2

    log(f"workspace provisioner: image={args.image}")
    while True:
        processed = process_one(args.dsn, image=args.image, timeout=args.timeout)
        if args.once:
            return 0
        if not processed:
            time.sleep(args.poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())
