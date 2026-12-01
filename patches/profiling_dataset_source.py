"""把物理 dataset source 当名字解析，而不是当 SQL 解析。

Dataset 的直通 source 是表元数据**原样写出**的全名（``dataset.py`` 取
``table_fullname``，缺省时用 ``schema.table``）。MySQL 的库名允许 ``-``：
``new-api.abilities`` 是合法全名，却不是合法 SQL。上游
``dataset_source_columns`` 把它交给 sqlglot，抛 ``ParseError``，整批
DATASET_FIELDS 探查随之失败——一个带连字符的库名就能让所有数据集都探不出列。

补丁不改上游实现，只在入口处把**解析不了的全名**换成等价的带引号引用
（``"new-api"."abilities"``，引号由 sqlglot 按方言生成），其余输入原样透传：

* 本来就能解析的物理表和 SQL source 走同一条老路径，行为不变；
* 快照里不存在的名字仍然报「找不到物理表」，不会静默成功；
* 不可移植的名字（超过 3 段、含空段）不猜，交给上游原样失败。

安装位置 ``profiling/algo/handlers/dataset_source_patch.py``，由
``handlers/__init__.py`` 在 import 时加载，因此 ``algo_provider`` 里那句
``from .handlers.dataset_fields import dataset_source_columns`` 拿到的是打好
补丁的函数（见 ``install_profiling_adapters.py``）。
"""

from __future__ import annotations

import logging
from dataclasses import replace

import pandas as pd
import sqlglot
from sqlglot import exp

try:  # 镜像内：作为 profiling.algo.handlers 的子模块加载
    from . import dataset_fields as _target
except ImportError:  # 仓库内测试直接从 patches/ 加载本文件，没有包上下文
    from profiling.algo.handlers import dataset_fields as _target

logger = logging.getLogger(__name__)

#: SQL source 最多 3 段（catalog.schema.table），再长就不是表名了。
_MAX_PARTS = 3


def _text(value) -> str | None:
    return None if value is None or pd.isna(value) else str(value).strip() or None


def _parses_as_table(text: str, dialect: str) -> bool:
    """这个字符串能不能当表引用解析；解析不了才是「名字」。

    注意不能用 ``sqlglot.parse``：``new-api.abilities`` 在那里是合法的减法
    表达式，只有在 ``into=exp.Table`` 的形状下才会暴露成 ParseError——而
    上游恰恰是按这个形状解析的。
    """
    try:
        sqlglot.parse_one(text, read=dialect, into=exp.Table)
    except sqlglot.errors.SqlglotError:
        return False
    return True


#: 名字里不可能出现的字符：出现一个就说明这串是 SQL，不是表名。
_NOT_A_NAME = frozenset(" \t\r\n()\"',;=")


def _quoted(text: str, dialect: str) -> str | None:
    """把全名写成等价的带引号引用；写不成表名时返回 ``None``。"""
    parts = text.split(".")
    if not 1 <= len(parts) <= _MAX_PARTS:
        return None
    if any(not part or part != part.strip() or _NOT_A_NAME & set(part) for part in parts):
        return None
    return ".".join(
        exp.to_identifier(part, quoted=True).sql(dialect=dialect) for part in parts
    )


def _pointer(fullname: str, schema: str | None) -> str:
    """``dataset.py`` 写进 ``dataset.source`` 的那种全名。"""
    if "." in fullname or not schema:
        return fullname
    return f"{schema}.{fullname}"


def _escaped(
    table_meta: pd.DataFrame, dialect: str
) -> tuple[pd.DataFrame, dict[str, str]]:
    """返回（转义后的 table_meta，原全名 → 带引号引用）。

    元数据里的 ``table_fullname`` 也要转义：上游构造目录时同样把它当 SQL
    解析，``_SourceTables.__init__`` 是这条调用链上最早崩的地方。
    """
    pointers: dict[str, str] = {}
    escaped_rows: dict[int, str] = {}
    for index, row in enumerate(table_meta.to_dict("records")):
        name = str(row["table_name"])
        fullname = _text(row.get("table_fullname")) or name
        pointer = _pointer(fullname, _text(row.get("table_schema")))
        for text in {fullname, pointer}:
            if _parses_as_table(text, dialect):
                continue
            quoted = _quoted(text, dialect)
            if quoted is not None:
                pointers[text] = quoted
        if fullname in pointers:
            escaped_rows[index] = pointers[fullname]
    if not escaped_rows:
        return table_meta, pointers
    rewritten = table_meta.copy()
    if "table_fullname" not in rewritten.columns:
        rewritten["table_fullname"] = None
    column = rewritten.columns.get_loc("table_fullname")
    for index, value in escaped_rows.items():
        rewritten.iloc[index, column] = value
    return rewritten, pointers


def _escape_source(source: str, pointers: dict[str, str], dialect: str) -> str:
    """把 Dataset source 换成可以解析的名字；真 SQL 一律原样返回。"""
    if not isinstance(source, str):
        return source
    text = source.strip()
    if text in pointers:
        return pointers[text]
    try:
        statements = [
            item for item in sqlglot.parse(text, read=dialect) if item is not None
        ]
    except sqlglot.errors.SqlglotError:
        statements = None
    if statements is not None:
        if len(statements) == 1 and isinstance(statements[0], exp.Query):
            return source  # 真 SQL，交给上游
        if _parses_as_table(text, dialect):
            return source  # 本来就是合法表引用
    return _quoted(text, dialect) or source


#: 上游在「表在快照里、但列元数据是空的」时给的错误前缀。
_MISSING_COLUMNS = "物理表缺少列元数据"

#: 上游 ``dataset_source_columns`` 的输出列；跳过时保留同样的空表。
_FIELD_COLUMNS = ("column_name", "data_type", "column_comment", "is_primary", "is_nullable")


def _resolve(source: str, tables, dialect: str) -> pd.DataFrame:
    table_meta, pointers = _escaped(tables.table_meta, dialect)
    escaped = _escape_source(source, pointers, dialect)
    if table_meta is tables.table_meta and escaped == source:
        return _ORIGINAL(source, tables, dialect=dialect)
    if table_meta is tables.table_meta:
        return _ORIGINAL(escaped, tables, dialect=dialect)
    return _ORIGINAL(escaped, replace(tables, table_meta=table_meta), dialect=dialect)


def dataset_source_columns(
    source: str,
    tables,
    *,
    dialect: str = "postgres",
) -> pd.DataFrame:
    """``profiling.algo.handlers.dataset_fields.dataset_source_columns`` 的补丁版。

    除名字转义之外只多做一件事：物理表**在**快照里、列元数据却是空的（表结构
    没拉到，例如 ODPS 的 ``DESC`` 失败）时，返回空的字段表并告警，而不是让
    这一条 Dataset 把整批 ``DATASET_FIELDS`` 拖垮——那时一行失败会让其余几十个
    dataset 的候选全部丢掉。
    """
    try:
        return _resolve(source, tables, dialect)
    except ValueError as exc:
        if _MISSING_COLUMNS not in str(exc):
            raise
        logger.warning(
            "Dataset source %r 的表在快照里但没有列元数据，本次跳过它的 "
            "dataset_field（表结构没拉到，先看探查日志里的表结构告警）",
            source,
        )
        return pd.DataFrame(columns=list(_FIELD_COLUMNS))


#: 打补丁前的原函数；重复 import 本模块时保持指向同一个上游实现。
_ORIGINAL = getattr(
    _target, "_qwenpaw_original_dataset_source_columns", None
) or _target.dataset_source_columns
_target._qwenpaw_original_dataset_source_columns = _ORIGINAL


def apply() -> None:
    """把补丁挂到 ``dataset_fields`` 模块上（幂等）。"""
    _target.dataset_source_columns = dataset_source_columns


apply()
