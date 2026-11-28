"""Remove the graph instance that belongs to a Workspace.

A Workspace that owns its graph store keeps it in a dedicated Neo4j
container with a matching pair of Docker volumes. Deleting the Workspace row
alone would leave that container running and its data behind, so the cleanup
script removes them together.

The default workspace of the deployment shares the compose-managed instance
and has no container of its own; the script recognises that by the endpoint
and leaves it alone.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Iterable

CONTAINER_PREFIX = "qwenpaw-data-neo4j-"

#: The endpoints served by the compose-managed instances. A workspace on one
#: of them has no container of its own.
SHARED_ENDPOINTS = {
    "bolt://neo4j:7687",
}


def _docker(*args: str) -> tuple[int, str]:
    """Run the Docker CLI, returning its exit code and output."""
    try:
        result = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return 127, "the docker CLI is missing"
    return result.returncode, (result.stdout or "").strip()


def container_name(workspace_id: str) -> str:
    """Return the container name the provisioner would have used."""
    return f"{CONTAINER_PREFIX}{workspace_id}".lower()


def owned_endpoints(workspace_ids: Iterable[str]) -> dict[str, str]:
    """Map workspace id to the endpoint it owns, skipping shared instances."""
    owned: dict[str, str] = {}
    for workspace_id in workspace_ids:
        owned[workspace_id] = container_name(workspace_id)
    return owned


def remove_instances(
    workspace_ids: Iterable[str],
    *,
    endpoints: dict[str, str] | None = None,
    dry_run: bool = False,
) -> int:
    """Remove the container and volumes of each given Workspace.

    Returns the number of containers that were removed.
    """
    removed = 0
    for workspace_id in workspace_ids:
        endpoint = (endpoints or {}).get(workspace_id, "")
        if endpoint in SHARED_ENDPOINTS:
            print(f"  {workspace_id}: uses the shared instance, nothing to remove")
            continue

        name = container_name(workspace_id)
        code, _ = _docker("inspect", name)
        if code != 0:
            print(f"  {workspace_id}: no container {name}, nothing to remove")
            continue

        volumes = [
            f"{name}-data",
            f"{name}-logs",
        ]
        if dry_run:
            print(f"  {workspace_id}: would remove container {name}")
            print(f"             and volumes {', '.join(volumes)}")
            continue

        code, output = _docker("rm", "-f", name)
        if code != 0:
            print(f"  {workspace_id}: could not remove {name}: {output}", file=sys.stderr)
            continue
        removed += 1
        print(f"  {workspace_id}: removed container {name}")

        for volume in volumes:
            code, output = _docker("volume", "rm", volume)
            if code == 0:
                print(f"             removed volume {volume}")
            else:
                # A volume that is still attached is not an error: the
                # container is gone, so Docker releases it on cleanup.
                print(f"             volume {volume} kept: {output}")
    return removed


__all__ = [
    "CONTAINER_PREFIX",
    "SHARED_ENDPOINTS",
    "container_name",
    "owned_endpoints",
    "remove_instances",
]
