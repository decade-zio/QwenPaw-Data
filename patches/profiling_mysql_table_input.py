"""MySQL 的物理表来源。

只提供 SQL 文本与引用规则；并发、预算、分区识别在
:class:`~.table_input_sql.SqlTableInput`。

MySQL 相对 PostgreSQL 的三个差异，都在本文件显式表达，不留给下游猜：

- **没有 schema 层**：MySQL 的 database 既是库也是 schema。本部署里
  「表名」按 PG 的两段形态产出（``database.table``），让下游的表名判定、
  dataset 直通和血缘解析保持同一套假设。
- **注释存在但类型不同**：MySQL 的注释是 ``LONGTEXT``，可能为空串，
  按 PG 的口径统一交给 NULL。
- **主键要单独查**：``information_schema.columns`` 不带主键标记，
  主键成员在 ``information_schema.key_column_usage`` 里。

分区：MySQL 有分区表，但分区键的语义与 PG 的声明式分区不同，本实现
**不做分区裁剪**（枚举探查走全表），也不做「日期后缀表归并」——后者会把
``xxx_20260101`` 归并成库中并不存在的基表名。
"""

from __future__ import annotations

import pandas as pd

from .table_input_sql import quote_literal, quote_literal_list
from .table_input_sql import SqlTableInput

#: MySQL 的系统库。探查时一律排除 —— 这些是引擎自带的，不是业务数据。
#: 方言规则，不是用户配置。
MYSQL_SYSTEM_SCHEMAS: tuple[str, ...] = (
    "information_schema",
    "mysql",
    "performance_schema",
    "sys",
)

#: ``object_type`` / ``view_definition`` 与 PG 版对齐，供 dataset 直通。
#: MySQL 的 VIEW 与 TABLE 同在 ``information_schema.tables``，
#: 视图定义从 ``information_schema.views`` 取。
_SQL_TABLES = """
    SELECT t.TABLE_SCHEMA AS table_schema,
           t.TABLE_NAME AS table_name,
           t.TABLE_COMMENT AS table_comment,
           CASE t.TABLE_TYPE WHEN 'VIEW' THEN 'VIEW' ELSE 'TABLE' END AS object_type,
           v.VIEW_DEFINITION AS view_definition
    FROM information_schema.TABLES t
    LEFT JOIN information_schema.VIEWS v
           ON v.TABLE_SCHEMA = t.TABLE_SCHEMA AND v.TABLE_NAME = t.TABLE_NAME
    WHERE t.TABLE_SCHEMA NOT IN ({system_schemas})
      AND t.TABLE_TYPE IN ('BASE TABLE', 'VIEW')
      {exclude_tables}
    ORDER BY t.TABLE_SCHEMA, t.TABLE_NAME
"""

#: **SQL 直接产出契约要求的列名与取值**，不靠事后改名（同 PG 版）。
#:
#: 主键成员靠 ``key_column_usage`` 判定：``CONSTRAINT_NAME = 'PRIMARY'``
#: 即主键约束。MySQL 没有 PG 的 ``attnum``，用
#: ``ORDINAL_POSITION`` 排序。
_SQL_COLUMNS = """
    SELECT c.COLUMN_NAME AS column_name,
           c.DATA_TYPE AS data_type,
           CASE WHEN c.IS_NULLABLE = 'NO' THEN 'N' ELSE 'Y' END AS is_nullable,
           c.COLUMN_COMMENT AS column_comment,
           NULL AS column_name_cn,
           CASE WHEN k.COLUMN_NAME IS NULL THEN 'N' ELSE 'Y' END AS is_primary,
           c.ORDINAL_POSITION AS ordinal_position
    FROM information_schema.COLUMNS c
    LEFT JOIN information_schema.KEY_COLUMN_USAGE k
           ON k.TABLE_SCHEMA = c.TABLE_SCHEMA
          AND k.TABLE_NAME = c.TABLE_NAME
          AND k.COLUMN_NAME = c.COLUMN_NAME
          AND k.CONSTRAINT_NAME = 'PRIMARY'
    WHERE c.TABLE_SCHEMA = {schema_literal}
      AND c.TABLE_NAME = {table_literal}
    ORDER BY c.ORDINAL_POSITION
"""


class MySQLSourceTableInput(SqlTableInput):
    """MySQL 物理表 + 视图。

    ``table_schema`` / ``ordinal_position`` / ``object_type`` /
    ``view_definition`` 作为额外列保留，语义与 PG 版一致。后两个是
    dataset 直通的依据。

    「schema」列装的是 MySQL 的 **database**。MySQL 没有 PG 那样的
    schema 层，database 就是最接近的对应物；产出两段全名
    （``database.table``）让下游保持同一套假设。
    """

    dialect_keys = ("mysql", "mariadb")
    dialect = "mysql"

    def __init__(self, config) -> None:
        super().__init__(config)
        self._table_references: dict[str, str] = {}
        self._table_schemas: dict[str, str] = {}

    async def fetch_table_meta(self) -> pd.DataFrame:
        frame = await self.sql(self.sql_tables())
        self._table_references = {}
        self._table_schemas = {}
        if frame is None or frame.empty:
            return frame
        frame = frame.copy()
        frame["table_fullname"] = frame["table_schema"] + "." + frame["table_name"]
        for row in frame.itertuples(index=False):
            self._table_references[row.table_fullname] = (
                f"{self.quote_ident(row.table_schema)}.{self.quote_ident(row.table_name)}"
            )
            self._table_schemas[row.table_fullname] = str(row.table_schema)
        # MySQL 的分区表语义与 PG 不同，不做「日期后缀表归并」——
        # 归并出的基表名在库里并不存在，后续查询会整体扑空。
        frame["table_name"] = frame["table_fullname"]
        return frame

    def sql_tables(self) -> str:
        """系统库由 :data:`MYSQL_SYSTEM_SCHEMAS` 直接排除（方言规则）；
        表名排除模式来自 ``config.input_table_exclude_patterns``（用户配置）。
        """
        exclude_tables = "\n      ".join(
            f"AND t.TABLE_NAME NOT LIKE {quote_literal(p)}"
            for p in self.config.input_table_exclude_patterns
        )
        return _SQL_TABLES.format(
            system_schemas=quote_literal_list(MYSQL_SYSTEM_SCHEMAS),
            exclude_tables=exclude_tables,
        )

    def sql_columns(self, table_name: str) -> str:
        reference = self._table_references.get(table_name)
        if reference is None:
            # 表名带 database 前缀时拆开；裸表名回落空 schema。
            schema, _, bare = str(table_name).rpartition(".")
            if not bare:
                schema, bare = "", str(table_name)
            reference = (
                f"{self.quote_ident(schema)}.{self.quote_ident(bare)}"
                if schema
                else self.quote_ident(bare)
            )
        schema_literal = quote_literal(self._schema_of(table_name))
        return _SQL_COLUMNS.format(
            schema_literal=schema_literal,
            table_literal=quote_literal(self._bare_of(table_name)),
        )

    def _schema_of(self, table_name: str) -> str:
        """取表所在的 database。"""
        reference = self._table_references.get(table_name)
        if reference is not None:
            schema, _, _ = str(table_name).rpartition(".")
            return schema or ""
        schema, _, bare = str(table_name).rpartition(".")
        return schema if bare else ""

    def _bare_of(self, table_name: str) -> str:
        """取不含 database 前缀的表名。"""
        _, _, bare = str(table_name).rpartition(".")
        return bare if bare else str(table_name)

    def sql_distinct(
        self,
        table_name: str,
        column_name: str,
        partition: str | None,
    ) -> str:
        source = self._table_references.get(table_name)
        if source is None:
            source = self.sql_columns(table_name) and self.quote_ident(
                self._bare_of(table_name)
            )
        # MySQL 的分区裁剪需要分区键名，普通表没有分区键，因此不做裁剪。
        return (
            f"SELECT DISTINCT {self.quote_ident(column_name)} AS v "
            f"FROM {source} LIMIT {self.config.input_table_enums_max_distinct}"
        )

    def quote_ident(self, name: str) -> str:
        """MySQL 用反引号。名字里的反引号要加倍。"""
        return "`" + str(name).replace("`", "``") + "`"

    def merge_partitioned(self, frame: pd.DataFrame) -> pd.DataFrame:
        """原样返回。MySQL 的分区表按分区键裁剪，不按表名后缀归并——
        ``xxx_20260101`` 若真出现也是一张独立物理表。
        """
        return frame


__all__ = [
    "MYSQL_SYSTEM_SCHEMAS",
    "MySQLSourceTableInput",
]
