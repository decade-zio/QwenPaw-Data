#!/usr/bin/env python3
"""Apply the environment's model configuration to the running deployment.

Changing `LLM_MODEL` or `OPENAI_BASE_URL` in `.env` is not enough on its
own. The stack resolves model settings in this order:

1. the Host Provider record (`user_providers`) — the credential and endpoint,
2. the Data Bridge selection (`cm_user_model_config` and friends) — which
   model and which Provider it points at,
3. the workspace embedding convention (`cm_workspace_embedding_space`) — the
   vector space the workspace is bound to.

The environment only seeds the defaults. So this script performs the whole
sequence the UI would otherwise do:

* it stores the API key and base URL as the `openai` Provider, encrypted the
  way the Host service does it,
* it points both channels (LLM and embedding) at that Provider and at the
  models named in the environment,
* it adopts the workspace embedding convention when the workspace has none.

The workspace embedding convention fixes the vector space of everything
already stored in the graph. By default this script keeps an existing
convention; `--override-space` replaces it, which is what a workspace
administrator can do through the UI. Replacing it invalidates the stored
vectors, so the index has to be rebuilt afterwards — run this script with
`--rebuild` after the application has restarted.

Usage:

    python deploy/sync_model_config.py --dry-run
    python deploy/sync_model_config.py
    python deploy/sync_model_config.py --override-space --rebuild
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_PROVIDER = "openai"


def control_plane_path() -> Path:
    dsn = os.environ.get("QWENPAW_DATA_DB_URL", "").strip()
    if not dsn:
        raise SystemExit("QWENPAW_DATA_DB_URL must be set")
    prefix = "sqlite:///"
    if not dsn.startswith(prefix):
        raise SystemExit(f"This script only supports SQLite, got: {dsn}")
    raw = dsn[len(prefix) :]
    return Path(raw if raw.startswith("/") else f"/{raw}")


def desired() -> dict[str, Any]:
    """Read the model settings this deployment should use."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
    model = os.environ.get("LLM_MODEL", "").strip()
    embed_model = os.environ.get("EMBED_MODEL", "").strip()
    embed_dim = int(os.environ.get("EMBED_DIM", "1024"))
    embed_base_url = os.environ.get("EMBED_OPENAI_BASE_URL", "").strip() or base_url
    missing = [
        name
        for name, value in (
            ("OPENAI_API_KEY", api_key),
            ("OPENAI_BASE_URL", base_url),
            ("LLM_MODEL", model),
            ("EMBED_MODEL", embed_model),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"missing environment values: {', '.join(missing)}")
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "embed_model": embed_model,
        "embed_base_url": embed_base_url,
        "embed_dim": embed_dim,
    }


def encrypt_api_key(plaintext: str) -> str:
    """Encrypt a credential the way the Host service stores it."""
    from qwenpaw_data.host.core.utils.secrets import encrypt_api_key as _encrypt

    return _encrypt(plaintext)


def rows(cursor: sqlite3.Cursor, query: str, args: tuple = ()) -> list[dict]:
    cursor.execute(query, args)
    return [dict(row) for row in cursor.fetchall()]


def provider_row(cursor: sqlite3.Cursor, user_id: str) -> dict | None:
    found = rows(
        cursor,
        "SELECT provider_id, base_url, substr(api_key_enc, 1, 16) AS key_head "
        "FROM user_providers WHERE user_id = ? AND provider_id = ?",
        (user_id, DEFAULT_PROVIDER),
    )
    return found[0] if found else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--override-space",
        action="store_true",
        help="Replace an existing workspace embedding convention",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild the embedding index after replacing the convention "
        "(the application must already be running with the new settings)",
    )
    args = parser.parse_args()

    want = desired()
    path = control_plane_path()
    if not path.is_file():
        raise SystemExit(f"Control-plane database not found: {path}")

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        users = rows(
            connection.cursor(),
            "SELECT id, tenant_id FROM users WHERE status = 'active' ORDER BY created_at",
        )
        if not users:
            raise SystemExit("no active user found to configure")

        print("target:")
        for key in ("base_url", "model", "embed_model", "embed_base_url", "embed_dim"):
            print(f"  {key} = {want[key]}")
        print(f"  provider = {DEFAULT_PROVIDER}")
        print("users:", ", ".join(user["id"] for user in users))

        for user in users:
            user_id, tenant_id = user["id"], user["tenant_id"]
            print(f"\n[{user_id}]")
            print("  user_providers:", provider_row(connection.cursor(), user_id) or "(none)")
            print(
                "  cm_user_model_config:",
                rows(
                    connection.cursor(),
                    "SELECT llm_base_url, llm_model, embed_base_url, embed_model, embed_dim "
                    "FROM cm_user_model_config WHERE tenant_id = ? AND user_id = ?",
                    (tenant_id, user_id),
                )
                or "(none)",
            )
            print(
                "  user_active_models:",
                rows(
                    connection.cursor(),
                    "SELECT default_model_id, light_model_id FROM user_active_models "
                    "WHERE user_id = ?",
                    (user_id,),
                )
                or "(none)",
            )
            print(
                "  cm_model_provider_refs:",
                rows(
                    connection.cursor(),
                    "SELECT channel, provider_id FROM cm_model_provider_refs "
                    "WHERE tenant_id = ? AND user_id = ?",
                    (tenant_id, user_id),
                )
                or "(none)",
            )

            workspaces = rows(
                connection.cursor(),
                "SELECT id FROM workspaces WHERE tenant_id = ? AND status = 'active'",
                (tenant_id,),
            )
            for workspace in workspaces:
                workspace_id = workspace["id"]
                current = rows(
                    connection.cursor(),
                    "SELECT embed_model, embed_base_url, embed_dim "
                    "FROM cm_workspace_embedding_space "
                    "WHERE tenant_id = ? AND workspace_id = ?",
                    (tenant_id, workspace_id),
                )
                print(f"  embedding space [{workspace_id}]:", current or "(none)")
                if current and current[0]["embed_model"] != want["embed_model"]:
                    action = (
                        "would be replaced"
                        if args.override_space
                        else "would be kept (use --override-space to replace)"
                    )
                    print(
                        f"    {current[0]['embed_model']} {action} -> "
                        f"{want['embed_model']}",
                    )

        if args.dry_run:
            connection.rollback()
            print("\nDry run: nothing was written.")
            return 0

        encrypted = encrypt_api_key(want["api_key"])
        overridden: list[tuple[str, str]] = []
        for user in users:
            user_id, tenant_id = user["id"], user["tenant_id"]

            # 1. The Host Provider credential and endpoint.
            connection.execute(
                """
                INSERT INTO user_providers
                    (user_id, provider_id, api_key_enc, base_url, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(user_id, provider_id) DO UPDATE SET
                    api_key_enc = excluded.api_key_enc,
                    base_url = excluded.base_url,
                    updated_at = excluded.updated_at
                """,
                (user_id, DEFAULT_PROVIDER, encrypted, want["base_url"]),
            )

            # 2. The Data Bridge selection for both channels.
            updated = connection.execute(
                """
                UPDATE cm_user_model_config
                SET llm_base_url = ?, llm_model = ?,
                    embed_base_url = ?, embed_model = ?, embed_dim = ?,
                    updated_at = datetime('now'), updated_by = ?
                WHERE tenant_id = ? AND user_id = ?
                """,
                (
                    want["base_url"],
                    want["model"],
                    want["embed_base_url"],
                    want["embed_model"],
                    want["embed_dim"],
                    user_id,
                    tenant_id,
                    user_id,
                ),
            )
            if updated.rowcount == 0:
                connection.execute(
                    """
                    INSERT INTO cm_user_model_config
                        (tenant_id, user_id, llm_base_url, llm_model,
                         embed_base_url, embed_model, embed_dim,
                         updated_at, updated_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)
                    """,
                    (
                        tenant_id,
                        user_id,
                        want["base_url"],
                        want["model"],
                        want["embed_base_url"],
                        want["embed_model"],
                        want["embed_dim"],
                        user_id,
                    ),
                )

            for channel in ("llm", "embedding"):
                connection.execute(
                    """
                    INSERT INTO cm_model_provider_refs
                        (tenant_id, user_id, channel, provider_id)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(tenant_id, user_id, channel) DO UPDATE SET
                        provider_id = excluded.provider_id
                    """,
                    (tenant_id, user_id, channel, DEFAULT_PROVIDER),
                )

            # 3. The Host's active model selection.
            updated = connection.execute(
                """
                UPDATE user_active_models
                SET default_provider_id = ?, default_model_id = ?,
                    light_provider_id = ?, light_model_id = ?,
                    updated_at = datetime('now')
                WHERE user_id = ?
                """,
                (
                    DEFAULT_PROVIDER,
                    want["model"],
                    DEFAULT_PROVIDER,
                    want["model"],
                    user_id,
                ),
            )
            if updated.rowcount == 0:
                connection.execute(
                    """
                    INSERT INTO user_active_models
                        (user_id, default_provider_id, default_model_id,
                         light_provider_id, light_model_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, datetime('now'))
                    """,
                    (
                        user_id,
                        DEFAULT_PROVIDER,
                        want["model"],
                        DEFAULT_PROVIDER,
                        want["model"],
                    ),
                )

            # user_provider_models carries model_id in its primary key, so the
            # stale rows are replaced rather than updated in place.
            connection.execute(
                "DELETE FROM user_provider_models WHERE user_id = ?",
                (user_id,),
            )
            connection.execute(
                """
                INSERT INTO user_provider_models
                    (user_id, provider_id, model_id, source, name,
                     context_size, thinking_enabled, generate_kwargs_json,
                     updated_at)
                VALUES (?, ?, ?, 'extra', ?, 1000000, NULL, '{}', datetime('now'))
                """,
                (user_id, DEFAULT_PROVIDER, want["model"], want["model"]),
            )

            # 4. The workspace embedding convention. It fixes the vector space
            #    of everything already in the graph, so an existing one is
            #    kept unless the caller asks for a replacement.
            for workspace in rows(
                connection.cursor(),
                "SELECT id FROM workspaces "
                "WHERE tenant_id = ? AND status = 'active'",
                (tenant_id,),
            ):
                workspace_id = workspace["id"]
                existing = rows(
                    connection.cursor(),
                    "SELECT embed_model, embed_base_url, embed_dim "
                    "FROM cm_workspace_embedding_space "
                    "WHERE tenant_id = ? AND workspace_id = ?",
                    (tenant_id, workspace_id),
                )
                if existing and not args.override_space:
                    print(
                        f"[{user_id}] workspace {workspace_id}: embedding convention "
                        f"kept at {existing[0]['embed_model']}",
                    )
                    continue
                if existing:
                    connection.execute(
                        """
                        UPDATE cm_workspace_embedding_space
                        SET embed_model = ?, embed_base_url = ?, embed_dim = ?
                        WHERE tenant_id = ? AND workspace_id = ?
                        """,
                        (
                            want["embed_model"],
                            want["embed_base_url"],
                            want["embed_dim"],
                            tenant_id,
                            workspace_id,
                        ),
                    )
                    print(
                        f"[{user_id}] workspace {workspace_id}: embedding convention "
                        f"replaced {existing[0]['embed_model']} -> {want['embed_model']}",
                    )
                    key = (tenant_id, workspace_id)
                    if key not in overridden:
                        overridden.append(key)
                    continue
                connection.execute(
                    """
                    INSERT INTO cm_workspace_embedding_space
                        (tenant_id, workspace_id, embed_model, embed_base_url, embed_dim)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        workspace_id,
                        want["embed_model"],
                        want["embed_base_url"],
                        want["embed_dim"],
                    ),
                )
                print(
                    f"[{user_id}] workspace {workspace_id}: embedding convention "
                    f"adopted {want['embed_model']}",
                )

        connection.commit()
        print("\nApplied. Restart the app so in-memory clients pick up the change.")

        if overridden:
            print(
                "\nThe embedding convention changed for "
                + ", ".join(workspace_id for _, workspace_id in overridden)
                + ". The stored vectors no longer match it.",
            )
            if args.rebuild:
                print("Starting the embedding index rebuild...")
                if rebuild_embeddings(overridden):
                    print("Rebuild finished.")
                else:
                    print(
                        "Rebuild did not finish; check "
                        "/api/system/model-config/embedding/jobs/latest",
                    )
            else:
                print(
                    "Run this script again with --rebuild after restarting the "
                    "application, or rebuild through the UI.",
                )
        return 0
    finally:
        connection.close()


def rebuild_embeddings(workspaces: list[tuple[str, str]]) -> bool:
    """Re-embed the stored vectors for the given workspaces.

    The rebuild worker reads the embedding model from the in-process model
    store, so the application must already be running with the new settings.
    """
    from context_manager.embedding_rebuild import (
        get_rebuild_store,
        start_rebuild,
    )
    from neo4j import GraphDatabase

    endpoint = os.environ.get("NEO4J_URI", "").strip()
    if not endpoint:
        print("NEO4J_URI is not configured", file=sys.stderr)
        return False

    secret = json.loads(os.environ.get("NEO4J_SECRET", "{}"))
    with GraphDatabase.driver(
        endpoint,
        auth=(secret.get("user"), secret.get("password")),
    ) as driver:
        store = get_rebuild_store()
        try:
            job = store.create_job(
                config_snapshot={
                    "model": os.environ.get("EMBED_MODEL", ""),
                    "base_url": os.environ.get("EMBED_OPENAI_BASE_URL")
                    or os.environ.get("OPENAI_BASE_URL", ""),
                    "dim": int(os.environ.get("EMBED_DIM", "1024")),
                },
            )
        except RuntimeError as exc:
            print(f"a rebuild is already active: {exc}", file=sys.stderr)
            return False
        start_rebuild(driver, job.job_id)
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            current = store.get_job(job.job_id)
            if current is not None and current.status in {"success", "failed"}:
                if current.status == "failed":
                    print(f"rebuild failed: {current.error}", file=sys.stderr)
                    return False
                return True
            time.sleep(5)
    print("rebuild timed out", file=sys.stderr)
    return False


if __name__ == "__main__":
    raise SystemExit(main())