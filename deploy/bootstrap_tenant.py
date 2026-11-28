#!/usr/bin/env python3
"""Bootstrap the single tenant of a QwenPaw-Data deployment.

The application is a multi-tenant platform, but a deployment that serves one
organisation only needs one tenant. This script performs that creation once,
against a running Auth service:

1. Creates the platform administrator with the bootstrap token.
2. Creates the tenant, its default workspace and its first tenant admin.
3. Points the workspace at the shared Neo4j instance and marks the tenant
   ready, so no per-workspace container has to be provisioned.

It is idempotent: re-running it reports the existing state instead of
creating a second tenant. A tenant whose workspace went missing is
repaired rather than reported as a failure.

Usage, from the repository root:

    python deploy/bootstrap_tenant.py

The script talks to the Auth service over the compose network by default and
reads every credential and endpoint from the repository `.env` file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_env_file() -> None:
    """Populate os.environ from the repository .env without overriding it."""
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


class AuthClient:
    """Minimal HTTP client for the Auth control-plane API."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.cookie: str | None = None

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        payload = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=payload, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        if self.cookie:
            request.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                self._capture_cookie(response)
                return response.status, self._decode(response)
        except urllib.error.HTTPError as error:
            self._capture_cookie(error)
            return error.code, self._decode(error)

    def _capture_cookie(self, response) -> None:
        raw = response.headers.get("Set-Cookie", "")
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name in ("qwenpaw_data_platform_access", "qwenpaw_data_access"):
                self.cookie = f"{name}={value}"

    @staticmethod
    def _decode(response) -> dict:
        body = response.read()
        if not body:
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"detail": body.decode("utf-8", "replace")}


def require(env_name: str) -> str:
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise SystemExit(f"{env_name} must be set (in .env or the environment)")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--auth-url",
        default=os.environ.get("QWENPAW_DATA_AUTH_URL", "http://auth:8088"),
        help="Base URL of the running Auth service",
    )
    parser.add_argument(
        "--neo4j-uri",
        default=os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
        help="Bolt URI of the Neo4j instance backing the workspace",
    )
    parser.add_argument(
        "--neo4j-database",
        default=os.environ.get("NEO4J_DATABASE", "neo4j"),
        help="Neo4j logical database for the workspace",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be done without calling the Auth service",
    )
    args = parser.parse_args()

    load_env_file()

    bootstrap_token = require("QWENPAW_DATA_PLATFORM_BOOTSTRAP_TOKEN")
    platform_username = require("QWENPAW_DATA_PLATFORM_ADMIN_USERNAME")
    platform_password = require("QWENPAW_DATA_PLATFORM_ADMIN_PASSWORD")
    tenant_name = os.environ.get("QWENPAW_DATA_TENANT_NAME", "Default Tenant").strip()
    tenant_username = require("QWENPAW_DATA_TENANT_ADMIN_USERNAME")
    tenant_password = require("QWENPAW_DATA_TENANT_ADMIN_PASSWORD")
    workspace_name = os.environ.get(
        "QWENPAW_DATA_WORKSPACE_NAME", "Default Workspace"
    ).strip()

    print(f"Auth service: {args.auth_url}")
    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "platform_admin": platform_username,
                    "tenant": tenant_name,
                    "tenant_admin": tenant_username,
                    "workspace": workspace_name,
                    "neo4j_uri": args.neo4j_uri,
                },
                indent=2,
            )
        )
        return 0

    client = AuthClient(args.auth_url)

    # 1. Platform administrator. The endpoint is closed once an administrator
    #    exists, so a 403 here means the deployment is already bootstrapped.
    status, body = client.request(
        "POST",
        "/api/platform/bootstrap",
        {
            "username": platform_username,
            "password": platform_password,
        },
        {"X-QwenPaw-Data-Bootstrap-Token": bootstrap_token},
    )
    if status == 201:
        print(f"Platform administrator created: {platform_username}")
    elif status == 403 and "closed" in str(body.get("detail", "")).lower():
        print("Platform administrator already exists; signing in instead.")
        status, body = client.request(
            "POST",
            "/api/platform/login",
            {"username": platform_username, "password": platform_password},
        )
        if status != 200:
            print(f"Platform login failed: {body}", file=sys.stderr)
            return 1
        print(f"Platform administrator signed in: {platform_username}")
    else:
        print(f"Platform bootstrap failed ({status}): {body}", file=sys.stderr)
        return 1

    # 2. The single tenant. A name conflict means the tenant already exists.
    status, body = client.request(
        "POST",
        "/api/platform/tenants",
        {
            "name": tenant_name,
            "admin_username": tenant_username,
            "admin_password": tenant_password,
            "workspace_name": workspace_name,
            "neo4j_database": args.neo4j_database,
        },
    )
    if status == 201:
        tenant_id = body["tenant_id"]
        workspace_id = body["default_workspace_id"]
        print(f"Tenant created: {tenant_name} ({tenant_id})")
    elif status == 409:
        print("Tenant already exists; looking it up.")
        status, listing = client.request("GET", "/api/platform/tenants")
        if status != 200:
            print(f"Could not list tenants: {listing}", file=sys.stderr)
            return 1
        match = next(
            (
                item
                for item in listing.get("tenants", [])
                if item.get("name") == tenant_name
            ),
            None,
        )
        if match is None:
            print(
                f"Tenant {tenant_name!r} not found after a name conflict.",
                file=sys.stderr,
            )
            return 1
        tenant_id = match["id"]
        workspace_id = match.get("workspace_id") or ""
        print(f"Tenant found: {tenant_name} ({tenant_id})")
    else:
        print(f"Tenant creation failed ({status}): {body}", file=sys.stderr)
        return 1

    # 3. Point the workspace at the shared Neo4j and activate the tenant.
    #    The reference holds no credentials; the secret travels separately.
    status, body = client.request(
        "POST",
        f"/api/platform/tenants/{tenant_id}/resume",
        {
            "endpoint_ref": args.neo4j_uri,
            "secret_ref": "env://NEO4J_SECRET",
            "instance_version": "neo4j",
        },
    )
    if status == 409 and body.get("detail") == "Workspace missing":
        # The tenant survived but its default workspace did not (it was
        # deleted, or the tenant was created by other means). Recreate it
        # rather than reporting a failure: the point of this script is that
        # the deployment ends up with a working tenant.
        print("Tenant has no workspace; recreating it.")
        tenant_client = AuthClient(args.auth_url)
        status, body = tenant_client.request(
            "POST",
            "/api/auth/login",
            {"username": tenant_username, "password": tenant_password},
        )
        if status != 200:
            print(f"Tenant login failed: {body}", file=sys.stderr)
            return 1
        status, body = tenant_client.request(
            "POST",
            "/api/workspaces",
            {"name": workspace_name},
        )
        if status != 201:
            print(f"Workspace creation failed ({status}): {body}", file=sys.stderr)
            return 1
        workspace_id = body["workspace"]["id"]
        print(f"Workspace recreated: {workspace_name} ({workspace_id})")
        status, body = client.request(
            "POST",
            f"/api/platform/tenants/{tenant_id}/resume",
            {
                "endpoint_ref": args.neo4j_uri,
                "secret_ref": "env://NEO4J_SECRET",
                "instance_version": "neo4j",
            },
        )
    if status == 200:
        print(f"Tenant activated: {body.get('onboarding_state')}")
    elif status == 400:
        print(f"Tenant activation rejected: {body}", file=sys.stderr)
        return 1
    else:
        print(f"Tenant activation failed ({status}): {body}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "tenant_admin": tenant_username,
                "platform_admin": platform_username,
                "auth_url": args.auth_url,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
