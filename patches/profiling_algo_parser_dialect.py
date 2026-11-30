"""让 ``parser_dialect`` 跟着数据源类型走（部署侧补丁）。

为什么需要：``AlgoConfig`` 的 ``parser_dialect`` 是独立字段，默认
``"postgres"``；``profiling/algo_provider.py::_algo_config`` 构造配置时不传
它，于是 MySQL / ODPS 数据源的 SQL 也被当成 postgres 方言解析。MySQL 里
手写的反引号 SQL（```SELECT ... FROM `new-api`.`abilities```）在 postgres
方言下必然解析失败，探查会在 DATASET_FIELDS 阶段整批中断——``dataset.source``
本身是「库名.表名」的字面量，只有配上 mysql 方言才能按真名读回。

做法：包装 ``AlgoConfig.build``（``config.py`` 声明的唯一构造入口，未知字段
与类型校验都在它那里）。调用方没显式给 ``parser_dialect`` 时，按
``input_table_datasource_type or datasource_type``（与
``AlgoConfig.resolved_table_type()`` 同一口径）映射成 sqlglot 方言；显式给了
就原样透传，未知类型保持上游默认——即保持现状，不引入新的失败面。

安装方式见 ``patches/install_profiling_adapters.py``：拷到
``profiling/algo/parser_dialect_patch.py``，并由 ``profiling/algo/__init__.py``
在 import 时拉起。``profiling.algo`` 的任何使用者都晚于该 import，因此不需要
改动 ``algo_provider``。
"""

from __future__ import annotations

import logging
from typing import Any

from .config import AlgoConfig

logger = logging.getLogger(__name__)

#: 上游默认值。未知类型一律回落到它，行为与打补丁前一致。
DEFAULT_DIALECT = "postgres"

#: 数据源类型 -> sqlglot 方言。键取 ``AlgoConfig.resolved_table_type()`` 的
#: 口径（``str.strip().lower()``），与表层适配器 ``dialect_keys`` 同义。
DIALECTS: dict[str, str] = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "hologres": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "tidb": "mysql",
    "sqlite": "sqlite",
    "bigquery": "bigquery",
    "odps": "hive",
    "maxcompute": "hive",
    "starrocks": "starrocks",
    "doris": "doris",
    "duckdb": "duckdb",
}

#: 原 ``AlgoConfig.build`` 的未绑定函数，重复 import 时不叠加包装。
_ORIGINAL_ATTR = "_qwenpaw_original_build"


def dialect_for(datasource_type: object) -> str:
    """数据源类型 -> sqlglot 方言；未知类型回落 :data:`DEFAULT_DIALECT`。"""
    return DIALECTS.get(str(datasource_type or "").strip().lower(), DEFAULT_DIALECT)


#: 上游 ``build`` 的未绑定函数。必须在 ``apply()`` 之前取，否则拿到的是包装。
_ORIGINAL = getattr(AlgoConfig, _ORIGINAL_ATTR, None) or AlgoConfig.__dict__[
    "build"
].__func__
setattr(AlgoConfig, _ORIGINAL_ATTR, _ORIGINAL)


def build(cls: type[AlgoConfig], **fields: Any) -> AlgoConfig:
    """``AlgoConfig.build`` 的包装：仅在缺省时补 ``parser_dialect``。"""
    if not fields.get("parser_dialect"):
        fields["parser_dialect"] = dialect_for(
            fields.get("input_table_datasource_type") or fields.get("datasource_type")
        )
    return _ORIGINAL(cls, **fields)


def _current_build() -> Any:
    """类上此刻绑定的 ``build`` 函数（未包装时是上游实现）。"""
    return AlgoConfig.__dict__["build"].__func__


def apply() -> None:
    """幂等挂载。已被替换过就什么都不做。"""
    if _current_build() is build:
        return
    AlgoConfig.build = classmethod(build)  # type: ignore[method-assign]
    logger.debug("parser_dialect 已按数据源类型派生")


apply()


__all__ = ["DEFAULT_DIALECT", "DIALECTS", "apply", "build", "dialect_for"]
