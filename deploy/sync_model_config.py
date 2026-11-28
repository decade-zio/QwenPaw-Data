#!/usr/bin/env python3
"""Align the stored model configuration with the environment.

The Context service treats its runtime model configuration as the authority
and the environment as a seed. A deployment that later edits `.env` therefore
keeps using the older values that were saved through the UI, which looks like
the environment being ignored.

This script copies the environment's model settings over the stored rows so
the two agree again:

    cm_user_model_config   per-user base URLs, model names and embedding size
    user_active_models     the selected default/light model
    user_provider_models   the extra-model override rows

It deliberately leaves `user_providers` alone: that table holds encrypted API
keys, and this deployment keeps the key in the environment instead.

Usage:

    python deploy/sync_model_config.py --dry-run
    python deploy/sync_model_config.py
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path


def control_plane_path() -> Path:
    dsn = os.environ.get("QWENPAW_DATA_DB_URL", "").strip()
    if not dsn:
        raise SystemExit("QWENPAW_DATA_DB_URL must be set")
    prefix = "sqlite:///"
    if not dsn.startswith(prefix):
        raise SystemExit(f"This script only supports SQLite, got: {dsn}")
    raw = dsn[len(prefix) :]
    return Path(raw if raw.startswith("/") else f"/{raw}")


def desired() -> dict[str, object]:
    """Read the model settings this deployment should use."""
    base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
    model = os.environ.get("LLM_MODEL", "").strip()
    embed_model = os.environ.get("EMBED_MODEL", "").strip()
    embed_dim = int(os.environ.get("EMBED_DIM", "1024"))
    embed_base_url = os.environ.get("EMBED_OPENAI_BASE_URL", "").strip() or base_url
    missing = [
        name
        for name, value in (
            ("OPENAI_BASE_URL", base_url),
            ("LLM_MODEL", model),
            ("EMBED_MODEL", embed_model),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"missing environment values: {', '.join(missing)}")
    return {
        "base_url": base_url,
        "model": model,
        "embed_model": embed_model,
        "embed_base_url": embed_base_url,
        "embed_dim": embed_dim,
    }


def row_dict(cursor: sqlite3.Cursor, query: str, args: tuple = ()) -> list[dict]:
    cursor.execute(query, args)
    return [dict(row) for row in cursor.fetchall()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    want = desired()
    path = control_plane_path()
    if not path.is_file():
        raise SystemExit(f"Control-plane database not found: {path}")

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        users = [row["user_id"] for row in row_dict(
            connection.cursor(),
            "SELECT user_id FROM cm_user_model_config",
        )] or [
            row["id"] for row in row_dict(
                connection.cursor(),
                "SELECT id FROM users WHERE status = 'active'",
            )
        ]
        if not users:
            raise SystemExit("no user found to configure")

        print("target:")
        for key, value in want.items():
            print(f"  {key} = {value}")
        print("users:", ", ".join(users))

        for user_id in users:
            before = row_dict(
                connection.cursor(),
                "SELECT llm_base_url, llm_model, embed_base_url, embed_model, embed_dim "
                "FROM cm_user_model_config WHERE user_id = ?",
                (user_id,),
            )
            print(f"\n[{user_id}] cm_user_model_config before: {before or '(none)'}")
            active = row_dict(
                connection.cursor(),
                "SELECT default_provider_id, default_model_id FROM user_active_models "
                "WHERE user_id = ?",
                (user_id,),
            )
            print(f"[{user_id}] user_active_models before: {active or '(none)'}")
            models = row_dict(
                connection.cursor(),
                "SELECT provider_id, model_id FROM user_provider_models WHERE user_id = ?",
                (user_id,),
            )
            print(f"[{user_id}] user_provider_models before: {models or '(none)'}")

            if args.dry_run:
                continue

            tenant_id = connection.execute(
                "SELECT tenant_id FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()["tenant_id"]

            # cm_user_model_config is keyed by (tenant_id, user_id).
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

            # user_active_models is keyed by user_id.
            updated = connection.execute(
                """
                UPDATE user_active_models
                SET default_provider_id = 'openai', default_model_id = ?,
                    light_provider_id = 'openai', light_model_id = ?,
                    updated_at = datetime('now')
                WHERE user_id = ?
                """,
                (want["model"], want["model"], user_id),
            )
            if updated.rowcount == 0:
                connection.execute(
                    """
                    INSERT INTO user_active_models
                        (user_id, default_provider_id, default_model_id,
                         light_provider_id, light_model_id, updated_at)
                    VALUES (?, 'openai', ?, 'openai', ?, datetime('now'))
                    """,
                    (user_id, want["model"], want["model"]),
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
                VALUES (?, 'openai', ?, 'extra', ?, 1000000, NULL, '{}',
                        datetime('now'))
                """,
                (user_id, want["model"], want["model"]),
            )
        if args.dry_run:
            connection.rollback()
            print("\nDry run: nothing was written.")
            return 0
        connection.commit()

        print("\nafter:")
        for user_id in users:
            print("  cm_user_model_config:", row_dict(
                connection.cursor(),
                "SELECT llm_base_url, llm_model, embed_base_url, embed_model, embed_dim "
                "FROM cm_user_model_config WHERE user_id = ?",
                (user_id,),
            ))
            print("  user_active_models:", row_dict(
                connection.cursor(),
                "SELECT default_model_id, light_model_id FROM user_active_models "
                "WHERE user_id = ?",
                (user_id,),
            ))
        print("\nRestart the app so in-memory model clients pick up the change.")
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())