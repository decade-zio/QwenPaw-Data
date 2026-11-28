"""Self-built SQL executors for MySQL and ODPS.

The published package ships executors for PostgreSQL, SQLite and BigQuery.
These two complete the set so the profiling engine's structural guard is
satisfied for the dialects the adapters claim.

They are the fallback path: the online deployment injects the project's
executor (``profiling.sql_executor:execute_read``), which already routes
MySQL through ``pymysql_direct`` and ODPS through ``odps_akless``. These
implementations exist for standalone runs and for the guard's requirement
that every claimed dialect key has a self-built executor.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from typing import Any, Mapping, Sequence

import pandas as pd

from profiling.algo.sql import SqlExecutor


class MySQLExecutor(SqlExecutor):
    """MySQL / MariaDB via PyMySQL.

    Connection keys match the datasource configuration the Context service
    stores: ``host``, ``port``, ``database``, ``user``, ``password``.
    """

    dialect_keys = ("mysql", "mariadb")
    required_keys = ("host", "database", "user")
    optional_keys = ("port", "password", "charset", "connect_timeout")
    def __init__(
        self,
        connection: Mapping[str, Any] | None = None,
        *,
        max_rows_floor: int | None = None,
    ) -> None:
        super().__init__(connection, max_rows_floor=max_rows_floor)
        import pymysql

        self._pymysql = pymysql

    def fetch(
        self, sql: str, max_rows: int | None
    ) -> tuple[list[str], Sequence[Any]]:
        params = {
            "host": self.conn["host"],
            "port": int(self.conn.get("port") or 3306),
            "database": self.conn["database"],
            "user": self.conn["user"],
            "password": self.conn.get("password") or "",
            "charset": self.conn.get("charset") or "utf8mb4",
            "connect_timeout": int(self.conn.get("connect_timeout") or 10),
        }
        connection = self._pymysql.connect(**params)
        try:
            with closing(connection.cursor()) as cursor:
                cursor.execute(sql)
                columns = [d[0] for d in cursor.description or []]
                rows = cursor.fetchall() if max_rows is None else cursor.fetchmany(max_rows)
            return columns, rows
        finally:
            connection.close()


class OdpsExecutor(SqlExecutor):
    """ODPS (MaxCompute) via PyODPS.

    PyODPS submits a job and waits for it; the result is read through the
    job's instance reader.
    """

    dialect_keys = ("odps", "maxcompute")
    required_keys = ("project",)
    optional_keys = (
        "access_key_id",
        "access_key_secret",
        "sts_token",
        "endpoint",
    )

    def __init__(
        self,
        connection: Mapping[str, Any] | None = None,
        *,
        max_rows_floor: int | None = None,
    ) -> None:
        super().__init__(connection, max_rows_floor=max_rows_floor)

    def _client(self) -> Any:
        from odps import ODPS
        from odps.accounts import AliyunAccount, StsAccount

        endpoint = self.conn.get("endpoint") or "http://service.cn-hangzhou.maxcompute.aliyun.com/api"
        sts_token = self.conn.get("sts_token")
        if sts_token:
            account = StsAccount(
                self.conn.get("access_key_id") or "",
                self.conn.get("access_key_secret") or "",
                sts_token,
            )
        else:
            account = AliyunAccount(
                self.conn.get("access_key_id") or "",
                self.conn.get("access_key_secret") or "",
            )
        return ODPS(
            account=account,
            project=self.conn["project"],
            endpoint=endpoint,
        )

    def fetch(
        self, sql: str, max_rows: int | None
    ) -> tuple[list[str], Sequence[Any]]:
        instance = self._client().execute_sql(sql).open_reader()
        try:
            columns = list(instance.schema.names) if instance.schema else []
            rows = []
            for index, record in enumerate(instance):
                if max_rows is not None and index >= max_rows:
                    break
                rows.append(tuple(record.values))
            return columns, rows
        finally:
            instance.close()


__all__ = ["MySQLExecutor", "OdpsExecutor"]
