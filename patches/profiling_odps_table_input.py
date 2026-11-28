"""ODPS (MaxCompute) 的物理表来源。

只提供 SQL 文本与引用规则；并发、预算、分区识别在
:class:`~.table_input_sql.SqlTableInput`。

ODPS 相对 PostgreSQL 的差异，都在本文件显式表达，不留给下游猜：

- **没有 schema 层**：ODPS 的 project 是最接近的对应物。表名按两段形态
  产出（``project.table``），与语义层自动探查的拼装口径一致
  （``semantic_config/services/autoexplore/scope_filter.py`` 的
  ``full_table_name``：ODPS 补 ``project.`` 前缀）。
- **元数据靠 ``DESC`` 而不是 information_schema**：MaxCompute 没有
  ``information_schema``，表清单走 ``SHOW TABLES``，列清单走
  ``DESC <table>``。
- **没有主键、没有外键**：分区列才是 ODPS 的「主键」等价物，标为
  ``is_primary``。
- **分区是独立的列**：`DESC`` 的输出把分区列与普通列并列，但分区列
  在 ``odps.Schema`` 里是另一组。这里按 ``DESC`` 的输出原样取，不额外
  区分。

ODPS 的查询是真金白银的（按扫描量计费），因此枚举采样应当关闭 ——
上层 ``semantic_config`` 的 autoexplore 对 ODPS / BigQuery 就是这么判的
（``SAMPLING_OFF_TYPES``）。探查引擎侧的对应开关是
``input_table_enums_enabled``。
"""

from __future__ import annotations

import pandas as pd

from .table_input_sql import quote_literal, quote_literal_list
from .table_input_sql import SqlTableInput

#: ODPS 的系统表前缀。``SHOW TABLES`` 会列出它们，业务探查要排除。
ODPS_SYSTEM_TABLE_PREFIX: str = "ods_"

#: ``object_type`` / ``view_definition`` 与 PG 版对齐，供 dataset 直通。
#: ODPS 没有视图，``object_type`` 恒为 TABLE；``view_definition`` 为 NULL。
#:
#: ``SHOW TABLES IN <project>`` 产出的列名是 ``table_name`` / ``comment`` /
#: ``is_dir`` / ``owner`` / ``creation_time`` / ``last_modified_time`` /
#: ``comment``，其中 ``table_name`` 与 ``comment`` 正是契约要的两列。
#: ``is_dir = true`` 的是目录（分区目录），不是表，要排除。
_SQL_TABLES = """
    SELECT t.table_name AS table_name,
           t.comment AS table_comment,
           'TABLE' AS object_type,
           NULL AS view_definition
    FROM (
        SHOW TABLES IN {project}
    ) t
    WHERE (t.is_dir IS NULL OR t.is_dir = false)
      AND t.table_name NOT LIKE {system_prefix}
      {exclude_tables}
    ORDER BY t.table_name
"""

#: ``DESC`` 的输出列名随版本略有差异，因此按位置取值而不是按列名。
#: MaxCompute 的 ``DESC <table>`` 返回：col_name, type, comment。
_SQL_COLUMNS = """
    DESC {table_literal}
"""


class OdpsSourceTableInput(SqlTableInput):
    """ODPS (MaxCompute) 物理表。

    ``table_schema`` 装的是 ODPS 的 **project**，产出两段全名
    （``project.table``），与语义层自动探查的拼装口径一致。
    """

    dialect_keys = ("odps", "maxcompute")
    dialect = "hive"

    def __init__(self, config) -> None:
        super().__init__(config)
        self._table_references: dict[str, str] = {}

    def _project(self) -> str:
        """取 ODPS project 名。

        来源优先级：连接配置里的 ``project`` → ``db_id``。与语义层
        ``full_table_name`` 的回落顺序一致（先 project，后 db_id）。
        """
        connection = dict(self.config.datasource_connection or {})
        project = str(connection.get("project") or "").strip()
        if project:
            return project
        # db_id 在 ODPS 场景就是 project 名（ingest_odps 的先例）。
        for key in ("db_id", "datasource_id"):
            value = str(connection.get(key) or "").strip()
            if value:
                return value
        return ""

    async def fetch_table_meta(self) -> pd.DataFrame:
        project = self._project()
        frame = await self.sql(self.sql_tables())
        self._table_references = {}
        if frame is None or frame.empty:
            return frame
        frame = frame.copy()
        frame["table_schema"] = project
        # ``table_name`` 保持**短名**（与 PG 版一致）：下游的白名单匹配
        # （``dataset_derived_from_tables_include_patterns``）匹配的是不带
        # schema 的对象名，全名另放在 ``table_fullname``。
        frame["table_fullname"] = project + "." + frame["table_name"].astype(str)
        self._table_references = {
            str(row.table_name): self.quote_ident(str(row.table_name))
            for row in frame.itertuples(index=False)
        }
        return frame

    def sql_tables(self) -> str:
        """``SHOW TABLES IN <project>`` 的输出按别名取列。
        表名排除模式来自 ``config.input_table_exclude_patterns``（用户配置）。
        """
        exclude_tables = "\n      ".join(
            f"AND t.table_name NOT LIKE {quote_literal(p)}"
            for p in self.config.input_table_exclude_patterns
        )
        return _SQL_TABLES.format(
            project=self.quote_ident(self._project()),
            system_prefix=quote_literal(ODPS_SYSTEM_TABLE_PREFIX + "%"),
            exclude_tables=exclude_tables,
        )

    def sql_columns(self, table_name: str) -> str:
        """``DESC <table>``。ODPS 的 ``DESC`` 不接受带 project 的两段名，
        这里只取裸表名。
        """
        bare = str(table_name).rpartition(".")[2] or str(table_name)
        return _SQL_COLUMNS.format(table_literal=self.quote_ident(bare))

    def sql_distinct(
        self,
        table_name: str,
        column_name: str,
        partition: str | None,
    ) -> str:
        source = self._table_references.get(str(table_name))
        if source is None:
            source = self.quote_ident(str(table_name).rpartition(".")[2])
        # ODPS 的分区裁剪需要分区键名，普通表没有分区键，因此不做裁剪。
        return (
            f"SELECT DISTINCT {self.quote_ident(column_name)} AS v "
            f"FROM {source} LIMIT {self.config.input_table_enums_max_distinct}"
        )
    def quote_ident(self, name: str) -> str:
        """ODPS 用反引号。名字里的反引号要加倍。"""
        return "`" + str(name).replace("`", "``") + "`"

    def merge_partitioned(self, frame: pd.DataFrame) -> pd.DataFrame:
        """原样返回。ODPS 的分区表按分区键裁剪，不按表名后缀归并——
        ``xxx_20260101`` 若真出现也是一张独立物理表。
        """
        return frame


__all__ = [
    "ODPS_SYSTEM_TABLE_PREFIX",
    "OdpsSourceTableInput",
]
