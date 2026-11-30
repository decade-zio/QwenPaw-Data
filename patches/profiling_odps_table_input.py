"""ODPS (MaxCompute) 的物理表来源。

只提供 SQL 文本与引用规则；并发、预算、分区识别在
:class:`~.table_input_sql.SqlTableInput`。

ODPS 相对 PostgreSQL 的差异，都在本文件显式表达，不留给下游猜：

- **没有 schema 层**：ODPS 的 project 是最接近的对应物。表名按两段形态
  产出（``project.table``），与语义层自动探查的拼装口径一致
  （``semantic_config/services/autoexplore/scope_filter.py`` 的
  ``full_table_name``：ODPS 补 ``project.`` 前缀）。
- **元数据靠目录语句**：MaxCompute 没有 ``information_schema``，表清单走
  ``SHOW TABLES IN <project>``，列清单走 ``DESC <table>``。这两条语句都
  不是 ``SELECT``，SQL 准入层默认拒绝；放行它们的是同目录下的
  ``context_manager_sql_catalog.py`` 补丁（只在 metadata zone 放行）。
- **目录语句的产出在 pandas 里整形**：``SHOW TABLES`` 不能套进
  ``SELECT ... FROM ( ... ) t``（不是合法 SQL，sqlglot 也解析不了），
  所以别名、过滤、排序都在本文件里做，SQL 只负责取原始行。
- **没有主键、没有外键**：``DESC`` 不区分分区列，``is_primary`` 一律
  ``N``；分区键在语义层的 ``partition_keys`` 里单独维护。
- **分区是独立的列**：``DESC`` 把分区列与普通列并列，这里按输出原样取。

ODPS 的查询是真金白银的（按扫描量计费），因此枚举采样应当关闭 ——
上层 ``semantic_config`` 的 autoexplore 对 ODPS / BigQuery 就是这么判的
（``SAMPLING_OFF_TYPES``）。探查引擎侧的对应开关是
``input_table_enums_enabled``。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence

import pandas as pd

from ..snapshots.table import empty_column_meta
from .table_input_sql import SqlTableInput

logger = logging.getLogger(__name__)

#: ODPS 的系统表前缀。``SHOW TABLES`` 会列出它们，业务探查要排除。
ODPS_SYSTEM_TABLE_PREFIX: str = "ods_"

#: ``table_meta`` 的契约列（``object_type`` / ``view_definition`` 与 PG 版
#: 对齐，供 dataset 直通）。ODPS 没有视图，``object_type`` 恒为 TABLE。
_TABLE_CONTRACT: tuple[str, ...] = (
    "table_name",
    "table_comment",
    "object_type",
    "view_definition",
    "table_schema",
    "table_fullname",
)

#: ``column_meta`` 的契约列。
_COLUMN_CONTRACT: tuple[str, ...] = (
    "column_name",
    "data_type",
    "is_nullable",
    "is_primary",
    "column_comment",
)

#: ``SHOW TABLES`` / ``DESC`` 的列名到契约列名的映射。
_TABLE_RENAMES = {"comment": "table_comment"}
_COLUMN_RENAMES = {"col_name": "column_name", "type": "data_type", "comment": "column_comment"}

#: ``SHOW TABLES IN <project>``：原样取行，别名与过滤在 pandas 里做。
_SQL_TABLES = """
    SHOW TABLES IN {project}
"""

#: ``DESC <table>``。MaxCompute 的 ``DESC`` 返回 col_name / type / comment，
#: 与契约的列名不同，由 :func:`shape_columns` 统一改名。
_SQL_COLUMNS = """
    DESC {table_literal}
"""


def _like_regex(pattern: str) -> re.Pattern[str]:
    """把 SQL ``LIKE`` 模式翻译成正则（``%`` → ``.*``，``_`` → ``.``）。"""
    parts: list[str] = []
    for char in str(pattern):
        if char == "%":
            parts.append(".*")
        elif char == "_":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.compile("".join(parts), re.DOTALL)


def matches_like(value: str, pattern: str) -> bool:
    """``value`` 是否匹配 SQL ``LIKE pattern``（整串匹配，区分大小写）。"""
    return _like_regex(pattern).fullmatch(str(value)) is not None


def _as_flag(series: pd.Series) -> pd.Series:
    """把 ``is_dir`` 这类列统一成布尔：真实布尔或 ``"true"/"1"`` 都认。"""
    if series.dtype == bool:
        return series.fillna(False)
    return series.fillna(False).astype(str).str.strip().str.lower().isin(
        {"true", "1", "yes"}
    )


def _column_or(frame: pd.DataFrame, name: str, default: object) -> pd.Series:
    """取列；缺列时返回同索引的常量序列。"""
    if name in frame.columns:
        return frame[name]
    return pd.Series([default] * len(frame), index=frame.index)


def shape_tables(
    frame: pd.DataFrame | None,
    *,
    project: str,
    system_table_prefix: str = ODPS_SYSTEM_TABLE_PREFIX,
    exclude_patterns: "tuple[str, ...] | list[str]" = (),
) -> pd.DataFrame:
    """把 ``SHOW TABLES`` 的原始行整形成 ``table_meta`` 契约。

    过滤口径与旧版 SQL 一致：``is_dir`` 为真的行是目录不是表；系统表前缀
    （``ods_``）与用户配置的排除模式都按 SQL ``LIKE`` 语义排除。
    """
    if frame is None or len(frame) == 0:
        return pd.DataFrame(columns=list(_TABLE_CONTRACT))
    out = frame.copy()
    if "is_dir" in out.columns:
        out = out[~_as_flag(out["is_dir"])]
    names = _column_or(out, "table_name", "").astype(str)
    keep = pd.Series(True, index=out.index)
    if system_table_prefix:
        keep &= ~names.str.startswith(system_table_prefix)
    for pattern in exclude_patterns:
        keep &= ~names.map(lambda value: matches_like(value, pattern))
    out = out[keep].copy()
    out["table_name"] = names[keep]
    out = out.rename(columns={k: v for k, v in _TABLE_RENAMES.items() if k in out})
    out["table_comment"] = _column_or(out, "table_comment", None)
    out["object_type"] = "TABLE"
    out["view_definition"] = None
    out = out.sort_values("table_name", kind="mergesort")
    out["table_schema"] = project
    out["table_fullname"] = project + "." + out["table_name"].astype(str)
    return out[list(_TABLE_CONTRACT)].reset_index(drop=True)


def shape_columns(frame: pd.DataFrame | None) -> pd.DataFrame:
    """把 ``DESC`` 的原始行整形成 ``column_meta`` 契约。

    ``DESC`` 的分区信息会以 ``#`` 开头的小标题行夹在中间，那些行不是列；
    同名列（分区列与普通列重名）只保留第一条。
    """
    if frame is None or len(frame) == 0:
        return empty_column_meta()
    out = frame.rename(
        columns={k: v for k, v in _COLUMN_RENAMES.items() if k in frame.columns}
    )
    if "column_name" not in out.columns:
        return empty_column_meta()
    names = out["column_name"].astype(str).str.strip()
    keep = names.ne("") & ~names.str.startswith("#")
    out = out[keep].copy()
    if out.empty:
        return empty_column_meta()
    out["column_name"] = names[keep]
    out = out.drop_duplicates(subset=["column_name"], keep="first")
    out["data_type"] = _column_or(out, "data_type", "").astype(str)
    out["column_comment"] = _column_or(out, "column_comment", "").astype(str)
    # ODPS 的 ``DESC`` 不表达可空性与主键：不猜，按「可空、非主键」记录。
    out["is_nullable"] = "Y"
    out["is_primary"] = "N"
    return out[list(_COLUMN_CONTRACT)].reset_index(drop=True)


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
        frame = shape_tables(
            await self.sql(self.sql_tables()),
            project=project,
            system_table_prefix=ODPS_SYSTEM_TABLE_PREFIX,
            exclude_patterns=tuple(self.config.input_table_exclude_patterns),
        )
        self._table_references = {}
        if frame is None or frame.empty:
            return frame
        frame = frame.copy()
        # ``table_name`` 保持**短名**（与 PG 版一致）：下游的白名单匹配
        # （``dataset_derived_from_tables_include_patterns``）匹配的是不带
        # schema 的对象名，全名另放在 ``table_fullname``。
        self._table_references = {
            str(row.table_name): self.quote_ident(str(row.table_name))
            for row in frame.itertuples(index=False)
        }
        return frame

    async def fetch_column_meta(
        self,
        table_names: Sequence[str],
    ) -> dict[str, pd.DataFrame]:
        """``DESC`` 逐表拉列，形状在 :func:`shape_columns` 里统一。

        不能复用基类实现：那里假定 SQL 直接产出契约列名，而 ``DESC`` 的
        列名是 ``col_name`` / ``type`` / ``comment``，也没有可空性。
        """
        sem = asyncio.Semaphore(max(1, self.config.input_table_enums_workers))

        async def one(name: str) -> tuple[str, pd.DataFrame]:
            async with sem:
                try:
                    raw = await self.sql(self.sql_columns(name))
                except Exception as exc:  # noqa: BLE001 —— 单表失败只影响该表
                    logger.warning("ODPS 列结构拉取失败 %s: %s", name, exc)
                    return name, empty_column_meta()
                frame = shape_columns(raw)
                if frame.empty:
                    return name, empty_column_meta()
                frame = frame.copy()
                frame["table_name"] = str(name)
                return name, frame

        pairs = await asyncio.gather(*(one(n) for n in table_names))
        return {name: frame for name, frame in pairs if len(frame)}

    def sql_tables(self) -> str:
        """表清单只取 ``SHOW TABLES IN <project>`` 的原始行。

        旧版把它套进 ``SELECT ... FROM ( SHOW ... ) t`` —— 那不是合法 SQL，
        准入层的 sqlglot 解析会直接失败。别名与过滤改在 :func:`shape_tables`
        里做，语义与原来的 ``WHERE`` / ``ORDER BY`` 等价。
        """
        return _SQL_TABLES.format(project=self.quote_ident(self._project()))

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
        """枚举探查 SQL：只探最新分区，``LIMIT`` 兜住返回值。

        ODPS 按扫描量计费，``SELECT DISTINCT`` 必须读完所选列才能出结果，
        ``LIMIT`` 只在聚合之后截断返回值——所以分区裁剪是唯一能真正减少
        扫描量的手段，口径与 PostgreSQL 适配器一致。
        """
        source = self._table_references.get(str(table_name))
        if source is None:
            source = self.quote_ident(str(table_name).rpartition(".")[2])
        where = ""
        if partition:
            part = self.quote_ident(partition)
            where = f" WHERE {part} = (SELECT MAX({part}) FROM {source})"
        return (
            f"SELECT DISTINCT {self.quote_ident(column_name)} AS v "
            f"FROM {source}{where} LIMIT {self.config.input_table_enums_max_distinct}"
        )

    async def _probe_one(
        self,
        table: str,
        column: str,
        partition: str | None,
    ) -> tuple[list[str], int | None]:
        """分区裁剪失败就退回全列探查，不让枚举整列静默变空。

        ``MAX(part)`` 子查询在部分 MaxCompute 版本/项目上不被接受；那种
        情况退回不带分区的老口径（全列扫描，但结果正确），并留一条
        warning，免得「枚举全是空」无从解释。
        """
        values, count = await super()._probe_one(table, column, partition)
        if partition and count is None:
            logger.warning(
                "ODPS 分区裁剪失败，退回全列探查 %s.%s（分区键 %s）",
                table,
                column,
                partition,
            )
            values, count = await super()._probe_one(table, column, None)
        return values, count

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
    "matches_like",
    "shape_columns",
    "shape_tables",
]
