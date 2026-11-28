#!/usr/bin/env python3
"""Finish provisioning for queued Workspaces, or refuse with a reason.

Tenant onboarding and Workspace creation only write queue state to the control
plane; they never touch infrastructure themselves. This worker claims those
rows.

This deployment has exactly one workspace and one Neo4j instance, so there is
nothing to allocate. What remains is the schema installation and the
activation, plus one rule this worker enforces:

**A Workspace needs its own Neo4j instance.** Node keys are derived from
business identity and do not include `workspace_id`, and the uniqueness
constraint sits on `key` alone, so two Workspaces sharing one database would
generate the same key and collide on write. A queued Workspace with no
registered endpoint therefore fails with an explanation instead of being
pointed at the instance that is already taken.

The claim is an atomic guarded UPDATE, so a restart resumes from the
control-plane state.

Usage (normally started by the container entrypoint):

    python deploy/workspace_provisioner.py --dsn "$QWENPAW_DATA_DB_URL"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from qwenpaw_data_auth.database import get_db, query_all, query_one

SECRET_ENV = "NEO4J_SECRET"

NEEDS_OWN_INSTANCE = (
    "This deployment serves one Workspace from a single Neo4j instance: node "
    "keys are not scoped by workspace, so a second Workspace in the same "
    "database would collide on write. Give this Workspace its own Neo4j "
    "instance and register the endpoint, or keep using the existing one."
)


def log(message: str) -> None:
    print(f"[provisioner] {message}", flush=True)


def secret_document() -> dict[str, Any]:
    """Read the shared credential document."""
    raw = os.environ.get(SECRET_ENV, "").strip()
    if not raw:
        raise RuntimeError(f"{SECRET_ENV} must hold the graph credential JSON")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise RuntimeError(f"{SECRET_ENV} must be a JSON object")
    for field in ("user", "password"):
        if not str(document.get(field) or "").strip():
            raise RuntimeError(f"{SECRET_ENV} is missing {field!r}")
    # Neo4j Community has a single logical database.
    document["database"] = str(document.get("database") or "neo4j").strip() or "neo4j"
    return document


def endpoints_in_use(dsn: str, workspace_id: str) -> list[str]:
    """Graph endpoints already registered by another Workspace."""
    with get_db(dsn) as conn:
        rows = query_all(
            conn,
            """
            SELECT endpoint_ref FROM workspaces
            WHERE id <> ? AND status <> 'archived'
              AND endpoint_ref IS NOT NULL AND endpoint_ref <> ''
            """,
            (workspace_id,),
        )
    return sorted({str(row["endpoint_ref"]).strip() for row in rows})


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


def process_one(dsn: str) -> bool:
    """Provision one queued Workspace. Returns False when the queue is empty."""
    workspace = claim_next(dsn)
    if workspace is None:
        return False

    workspace_id = workspace["id"]
    tenant_id = workspace["tenant_id"]
    log(f"provisioning workspace {workspace_id} (tenant {tenant_id})")
    try:
        secret = secret_document()

        # A Workspace that already names an instance only needs its schema.
        endpoint = str(workspace.get("endpoint_ref") or "").strip()
        reference = str(workspace.get("secret_ref") or "").strip()
        if endpoint:
            if not reference:
                raise RuntimeError("a registered workspace needs a secret reference")
            if reference.startswith("file://"):
                with open(reference.removeprefix("file://"), encoding="utf-8") as fh:
                    secret = json.load(fh)
            elif not (reference.startswith("env://") or reference.startswith("env:")):
                raise RuntimeError(f"unsupported secret reference: {reference}")
        else:
            taken = endpoints_in_use(dsn, workspace_id)
            if taken:
                raise RuntimeError(
                    f"{NEEDS_OWN_INSTANCE} Already in use: " + ", ".join(taken),
                )
            # No instance is taken yet, so this Workspace is the first one:
            # point it at the deployment's graph store.
            endpoint = os.environ.get("NEO4J_URI", "").strip()
            if not endpoint:
                raise RuntimeError("NEO4J_URI is not configured")
            reference = f"env://{SECRET_ENV}"

        prepare_graph(tenant_id, workspace_id, endpoint, secret)
        activate(dsn, workspace_id, tenant_id, endpoint, reference, "neo4j")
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

    log("workspace provisioner started (one workspace per graph instance)")
    while True:
        processed = process_one(args.dsn)
        if args.once:
            return 0
        if not processed:
            time.sleep(args.poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())