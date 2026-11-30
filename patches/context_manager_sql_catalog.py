"""让 ODPS 的目录语句（``SHOW`` / ``DESC``）在元数据 zone 里执行。

准入层只放行单条 ``exp.Query``：``SHOW TABLES IN <project>`` 被 sqlglot
解析成 ``exp.Command``、``DESC <table>`` 解析成 ``exp.Describe``，两者都
不是 Query，于是 profiling 的 ODPS 表适配器在 BIZ_DOMAIN 探查里必然失败
（``SqlAdmissionError: SQL could not be parsed`` 或
``Only read-only query statements are allowed``）。

补丁只放开 **ODPS 后端的目录语句**，且只当调用方已持有 metadata zone 的
读授权（``scope.zone == "metadata"``——profiling 的元数据读取正是在这个
zone 里发起）。其余输入一律走原实现：

* 仍然必须恰好一条语句（sqlglot 切分后恰好一个节点），``SHOW ...; DROP``
  这类多语句继续被拒；
* 只认 ``SHOW`` / ``DESC`` / ``DESCRIBE`` 三个关键字，其余后端（MySQL 需要
  注入查询超时、写语句本来就禁）保持原策略；
* 名字解析失败（例如 ``SHOW`` 后面跟了无法识别的尾巴）不猜，交回原实现。

安装位置 ``context_manager/sql/catalog_statements.py``，由
``context_manager/sql/__init__.py`` 在 import 时加载（见
``install_profiling_adapters.py``）。
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .config import RdbBackend
from .query import SqlQueryService

#: 目录语句只在这个 zone 放行：这是 profiling 元数据读取使用的 zone。
_METADATA_ZONE = "metadata"

#: 只放开 ODPS。其余后端要么没有目录语句（PG 走 information_schema），
#: 要么执行前需要表达式（MySQL 注入 MAX_EXECUTION_TIME）。
_ALLOWED_BACKENDS = frozenset({RdbBackend.ODPS})

#: 只读的目录语句关键字。
_ALLOWED_KEYWORDS = frozenset({"SHOW", "DESC", "DESCRIBE"})

#: 准入层自己的方言映射（``_DIALECTS`` 是模块私有的，这里只取需要的一项）。
_DIALECTS = {RdbBackend.ODPS: "hive"}


def _leading_word(text: str) -> str:
    """取首个词的大写形式；空串返回空串。"""
    head = str(text or "").split(None, 1)
    return head[0].upper() if head else ""


def catalog_keyword(statement: str, dialect: str) -> str | None:
    """这条语句是不是放行的目录语句；是则返回关键字，否则 ``None``。

    单条语句由 ``len(expressions) != 1`` 保证：``SHOW TABLES; DROP ...``
    切分后是两条，直接回退到原实现的拒绝路径。
    """
    try:
        expressions = [
            item
            for item in sqlglot.parse(
                statement, read=dialect, error_level=sqlglot.ErrorLevel.IGNORE
            )
            if item is not None
        ]
    except SqlglotError:
        return None
    if len(expressions) != 1:
        return None
    node = expressions[0]
    if isinstance(node, exp.Describe):
        return "DESC"
    if isinstance(node, exp.Command):
        keyword = _leading_word(node.this)
        return keyword if keyword in _ALLOWED_KEYWORDS else None
    return None


#: 打补丁前的原方法；重复 import 本模块时保持指向同一个上游实现。
_ORIGINAL = (
    getattr(SqlQueryService, "_qwenpaw_original_prepare", None)
    or SqlQueryService._prepare
)
SqlQueryService._qwenpaw_original_prepare = _ORIGINAL


def _prepare(
    self: SqlQueryService,
    datasource_id: str,
    sql: str,
    max_rows: int,
    timeout_ms: int,
    scope,
    *,
    odps_execution_project: str | None = None,
):
    """原本解析 SQL 的地方，先给元数据 zone 的目录语句让一条路。"""
    statement = self._validate_statement(sql)
    if (
        getattr(scope, "zone", None) == _METADATA_ZONE
        and _leading_word(statement) in _ALLOWED_KEYWORDS
    ):
        self._bounds(max_rows, timeout_ms)
        datasource = self.get_datasource(datasource_id, scope=scope)
        if datasource.backend in _ALLOWED_BACKENDS:
            dialect = _DIALECTS[datasource.backend]
            if catalog_keyword(statement, dialect) is not None:
                project = SqlQueryService._execution_project(
                    datasource, odps_execution_project
                )
                target = datasource.to_rdb_target(
                    user_id=scope.user_id, runtime_project=project
                )
                # 目录语句原样下发：ODPS 连接器自己 run_sql，没有可改写的表达式。
                return target, statement
    return _ORIGINAL(
        self,
        datasource_id,
        sql,
        max_rows,
        timeout_ms,
        scope,
        odps_execution_project=odps_execution_project,
    )


def apply() -> None:
    """把补丁挂到 ``SqlQueryService`` 上（幂等）。"""
    SqlQueryService._prepare = _prepare


apply()
