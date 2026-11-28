#!/usr/bin/env python3
"""Remove a tenant or a workspace from the control plane and its graph store.

The published Auth service exposes an archive endpoint for workspaces, but
the tenant endpoint is a stub in the open-source distribution: it always
answers 403 with "Tenant suspension requires platform control plane". An
archived workspace also stays in the control plane forever.

This script performs the cleanup directly against the control-plane
database, in dependency order. It refuses to remove the last remaining
tenant, so a deployment can never end up without one.

A workspace that owns its own graph store keeps it in a dedicated Neo4j
container with a matching pair of Docker volumes. The script removes those
too, so removing a workspace does not leave a container running. The
deployment's shared instance is recognised by its endpoint and left alone.

Usage:

    python deploy/cleanup_tenant.py --tenant-name "admin" --keep "Default Tenant"
    python deploy/cleanup_tenant.py --workspace-id <id>
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The graph-instance helper lives next to this script.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Rows that reference a tenant or its users, ordered child first.
TENANT_CHILD_TABLES = (
    ("access_requests", "user_id"),
    ("authorization_codes", "user_id"),
    ("refresh_tokens", "user_id"),
    ("role_bindings", "user_id"),
    ("workspaces", "tenant_id"),
    ("users", "tenant_id"),
)

# Rows that reference a workspace.
WORKSPACE_CHILD_TABLES = (
    ("access_requests", "workspace_id"),
    ("authorization_codes", "workspace_id"),
    ("refresh_tokens", "workspace_id"),
)


def load_env_file() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def control_plane_path() -> Path:
    dsn = os.environ.get("QWENPAW_DATA_DB_URL", "").strip()
    if not dsn:
        raise SystemExit("QWENPAW_DATA_DB_URL must be set")
    prefix = "sqlite:///"
    if not dsn.startswith(prefix):
        raise SystemExit(
            "This script only supports a SQLite control plane, got: " + dsn,
        )
    raw = dsn[len(prefix) :]
    # An absolute path keeps its leading slash: sqlite:////data/... -> /data/...
    return Path(raw if raw.startswith("/") else f"/{raw}")


def _delete_by(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    values: list[str],
) -> int:
    """Delete the rows of one table that reference the given values."""
    if not values:
        return 0
    placeholders = ",".join("?" for _ in values)
    try:
        cursor = connection.execute(
            f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
            values,
        )
    except sqlite3.OperationalError:
        # The table does not carry that column in this release.
        return 0
    if cursor.rowcount:
        print(f"  deleted {cursor.rowcount} row(s) from {table}")
    return cursor.rowcount


def _report_instances(
    workspace_ids: list[str],
    endpoints: dict[str, str],
    *,
    dry_run: bool,
) -> None:
    """Remove the graph instances of the given workspaces."""
    try:
        from graph_instances import remove_instances
    except ImportError:
        # The helper lives next to this script; when it is missing the
        # control-plane cleanup still succeeds, only the container stays.
        print(
            "  graph_instances.py not found; the graph container was left running",
            file=sys.stderr,
        )
        return
    remove_instances(workspace_ids, endpoints=endpoints, dry_run=dry_run)


def remove_workspace(
    connection: sqlite3.Connection,
    workspace_id: str,
    dry_run: bool,
) -> int:
    """Remove one workspace and the rows that reference it."""
    workspace = connection.execute(
        "SELECT id, tenant_id, name, endpoint_ref FROM workspaces WHERE id = ?",
        (workspace_id,),
    ).fetchone()
    if not workspace:
        print(f"No workspace with id {workspace_id!r}.", file=sys.stderr)
        return 1

    print(f"workspace {workspace['id']}  {workspace['name']}")
    endpoint = str(workspace["endpoint_ref"] or "")
    if dry_run:
        print(f"  endpoint: {endpoint or '(none)'}")
        print("\nDry run: nothing was deleted.")
        _report_instances([workspace_id], {workspace_id: endpoint}, dry_run=True)
        return 0

    deleted = 0
    for table, column in WORKSPACE_CHILD_TABLES:
        deleted += _delete_by(connection, table, column, [workspace_id])

    cursor = connection.execute(
        "DELETE FROM workspaces WHERE id = ?",
        (workspace_id,),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        print(
            "The workspace was not removed; the change was rolled back.",
            file=sys.stderr,
        )
        return 1
    connection.commit()
    print(f"\nRemoved workspace {workspace_id!r} ({deleted} dependent rows).")

    # The graph instance outlives the row: a Workspace that owns its own
    # Neo4j keeps that container and its volumes.
    print("\nGraph instance:")
    _report_instances([workspace_id], {workspace_id: endpoint}, dry_run=False)
    return 0


def remove_tenant(
    connection: sqlite3.Connection,
    tenant_name: str,
    keep: str,
    dry_run: bool,
) -> int:
    """Remove one tenant together with its workspaces and users."""
    rows = connection.execute(
        "SELECT id, name, status FROM tenants WHERE name = ?",
        (tenant_name,),
    ).fetchall()
    if not rows:
        print(f"No tenant named {tenant_name!r}.", file=sys.stderr)
        return 1
    if len(rows) > 1:
        print(
            f"More than one tenant is named {tenant_name!r}; "
            "remove the duplicates by id instead.",
            file=sys.stderr,
        )
        return 1
    tenant = rows[0]
    tenant_id = tenant["id"]

    if keep and keep == tenant_name:
        print(
            f"Refusing to remove {tenant_name!r}: it is the tenant that must survive.",
            file=sys.stderr,
        )
        return 1

    remaining = connection.execute(
        "SELECT count(*) AS n FROM tenants WHERE id <> ?",
        (tenant_id,),
    ).fetchone()["n"]
    if remaining < 1:
        print("Refusing to remove the last remaining tenant.", file=sys.stderr)
        return 1

    workspaces = connection.execute(
        "SELECT id, name, endpoint_ref FROM workspaces WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()
    users = connection.execute(
        "SELECT id, username FROM users WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()

    print(f"tenant    {tenant_id}  {tenant_name}")
    for workspace in workspaces:
        print(
            f"  workspace {workspace['id']}  {workspace['name']}"
            f"  endpoint={workspace['endpoint_ref'] or '(none)'}"
        )
    for user in users:
        print(f"  user      {user['id']}  {user['username']}")

    if dry_run:
        print("\nDry run: nothing was deleted.")
        _report_instances(
            [workspace["id"] for workspace in workspaces],
            {
                workspace["id"]: str(workspace["endpoint_ref"] or "")
                for workspace in workspaces
            },
            dry_run=True,
        )
        return 0

    user_ids = [user["id"] for user in users]
    workspace_ids = [workspace["id"] for workspace in workspaces]
    endpoints = {
        workspace["id"]: str(workspace["endpoint_ref"] or "")
        for workspace in workspaces
    }
    deleted = 0
    for table, column in TENANT_CHILD_TABLES:
        if column == "user_id":
            deleted += _delete_by(connection, table, column, user_ids)
        else:
            deleted += _delete_by(connection, table, column, [tenant_id])
    deleted += _delete_by(
        connection,
        "access_requests",
        "workspace_id",
        workspace_ids,
    )

    cursor = connection.execute(
        "DELETE FROM tenants WHERE id = ?",
        (tenant_id,),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        print(
            "The tenant was not removed; the change was rolled back.",
            file=sys.stderr,
        )
        return 1
    connection.commit()
    print(f"\nRemoved tenant {tenant_name!r} ({deleted} dependent rows).")

    # The graph instances outlive the rows.
    print("\nGraph instances:")
    _report_instances(workspace_ids, endpoints, dry_run=False)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-name", help="Tenant to remove")
    parser.add_argument(
        "--keep",
        default="",
        help="Tenant name that must survive; the script refuses to remove it",
    )
    parser.add_argument(
        "--workspace-id",
        help="Remove one workspace (and its dependent rows) instead of a tenant",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be deleted without changing anything",
    )
    args = parser.parse_args()

    if bool(args.tenant_name) == bool(args.workspace_id):
        raise SystemExit("Give exactly one of --tenant-name or --workspace-id")

    load_env_file()
    path = control_plane_path()
    if not path.exists():
        raise SystemExit(f"Control-plane database not found: {path}")

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if args.workspace_id:
            return remove_workspace(connection, args.workspace_id, args.dry_run)
        return remove_tenant(
            connection,
            args.tenant_name,
            args.keep,
            args.dry_run,
        )
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
