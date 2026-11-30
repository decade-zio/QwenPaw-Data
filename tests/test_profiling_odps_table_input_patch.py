"""ODPS 表适配器补丁的回归测试。

补丁文件是 ``patches/profiling_odps_table_input.py``，镜像构建时装成
``profiling.algo.inputs.table_input_odps``。这里按安装后的模块名加载它，
测的是「目录语句只取原始行、整形在 pandas 里做」这条路径。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PATCH_FILE = REPO_ROOT / "patches" / "profiling_odps_table_input.py"
MODULE = "profiling.algo.inputs.table_input_odps"

# 安装后这个模块就在包里，相对 import（``..snapshots``、``.table_input_sql``）
# 按父包的路径解析，所以必须先让真实包可 import。
sys.path.insert(0, str(REPO_ROOT / "packages" / "qwenpaw-data-context" / "src"))


@pytest.fixture(scope="module")
def odps():
    spec = importlib.util.spec_from_file_location(MODULE, PATCH_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE] = module
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        sys.modules.pop(MODULE, None)
        from profiling.algo.inputs.table_input_base import TableInput

        for key in ("odps", "maxcompute"):
            TableInput._registry.pop(key, None)


def make_input(odps, *, project="cw_manage", exclude=(), tables=None, columns=None):
    """构造一个只依赖 ``sql`` 的适配器实例，绕过执行器配置。"""
    instance = object.__new__(odps.OdpsSourceTableInput)
    instance.config = SimpleNamespace(
        datasource_connection={"project": project} if project else {},
        input_table_exclude_patterns=list(exclude),
        input_table_enums_workers=4,
        input_table_enums_max_distinct=100,
    )
    instance._table_references = {}
    instance._prefixes = {}
    tables = tables if tables is not None else pd.DataFrame([{"table_name": "orders"}])
    columns = columns or {}

    async def fake_sql(statement: str) -> pd.DataFrame:
        if "SHOW TABLES" in statement.upper():
            return tables
        for name, frame in columns.items():
            if f"`{name}`" in statement:
                return frame
        return pd.DataFrame()

    instance.sql = fake_sql
    return instance


def desc_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"col_name": "id", "type": "bigint", "comment": "主键"},
            {"col_name": "# Partition Information", "type": "", "comment": ""},
            {"col_name": "dt", "type": "string", "comment": "分区键"},
            {"col_name": "# col_name", "type": "data_type", "comment": ""},
        ]
    )


def test_table_discovery_is_a_single_catalog_statement(odps):
    instance = make_input(odps)
    statement = " ".join(instance.sql_tables().split())
    assert statement == "SHOW TABLES IN `cw_manage`"
    # 旧版套了一层 ``SELECT ... FROM ( SHOW ... ) t``，那不是合法 SQL。
    assert "FROM (" not in instance.sql_tables().upper()


def test_column_discovery_uses_bare_table_name(odps):
    instance = make_input(odps)
    assert "`orders`" in instance.sql_columns("orders")
    assert "`orders`" in instance.sql_columns("cw_manage.orders")


def test_shape_tables_filters_and_fills_the_contract(odps):
    raw = pd.DataFrame(
        [
            {"table_name": "orders", "comment": "订单", "is_dir": "false"},
            {"table_name": "users", "comment": "用户", "is_dir": "false"},
            {"table_name": "ods_raw", "comment": "系统表", "is_dir": "false"},
            {"table_name": "sub", "comment": "", "is_dir": "true"},
            {"table_name": "tmp_1", "comment": "", "is_dir": "false"},
        ]
    )
    shaped = odps.shape_tables(raw, project="cw_manage", exclude_patterns=["tmp_%"])
    assert shaped["table_name"].tolist() == ["orders", "users"]
    assert shaped["table_comment"].tolist() == ["订单", "用户"]
    assert shaped["object_type"].tolist() == ["TABLE", "TABLE"]
    assert shaped["view_definition"].isna().all()
    assert shaped["table_schema"].tolist() == ["cw_manage", "cw_manage"]
    assert shaped["table_fullname"].tolist() == [
        "cw_manage.orders",
        "cw_manage.users",
    ]
    assert list(shaped.columns) == list(odps._TABLE_CONTRACT)


def test_shape_tables_accepts_real_booleans(odps):
    raw = pd.DataFrame(
        [
            {"table_name": "orders", "comment": "", "is_dir": False},
            {"table_name": "sub", "comment": "", "is_dir": True},
        ]
    )
    shaped = odps.shape_tables(raw, project="p")
    assert shaped["table_name"].tolist() == ["orders"]


def test_matches_like_follows_sql_semantics(odps):
    assert odps.matches_like("tmp_1", "tmp_%")
    # ``_`` 在 SQL LIKE 里是「任意一个字符」，不是字面下划线。
    assert odps.matches_like("tmp1", "tmp_%")
    assert not odps.matches_like("tmp", "tmp_%")
    assert odps.matches_like("a1", "a_")
    assert not odps.matches_like("a12", "a_")
    # 正则元字符按字面匹配，不能被当成模式。
    assert odps.matches_like("a.b", "a.b")
    assert not odps.matches_like("axb", "a.b")


def test_fetch_table_meta_keeps_short_names(odps):
    raw = pd.DataFrame(
        [{"table_name": "orders", "comment": "订单", "is_dir": "false"}]
    )
    instance = make_input(odps, tables=raw)
    frame = asyncio.run(instance.fetch_table_meta())
    assert frame["table_name"].tolist() == ["orders"]
    assert frame["table_fullname"].tolist() == ["cw_manage.orders"]
    # 下游白名单匹配的是短名，引用时再补反引号。
    assert instance._table_references == {"orders": "`orders`"}


def test_shape_columns_maps_desc_output(odps):
    shaped = odps.shape_columns(desc_frame())
    assert shaped["column_name"].tolist() == ["id", "dt"]
    assert shaped["data_type"].tolist() == ["bigint", "string"]
    assert shaped["column_comment"].tolist() == ["主键", "分区键"]
    assert shaped["is_nullable"].tolist() == ["Y", "Y"]
    assert shaped["is_primary"].tolist() == ["N", "N"]
    assert list(shaped.columns) == list(odps._COLUMN_CONTRACT)


def test_fetch_column_meta_attaches_the_table_name(odps):
    instance = make_input(odps, columns={"orders": desc_frame()})
    meta = asyncio.run(instance.fetch_column_meta(["orders"]))
    assert list(meta) == ["orders"]
    assert meta["orders"]["table_name"].tolist() == ["orders", "orders"]
    assert meta["orders"]["column_name"].tolist() == ["id", "dt"]


def test_fetch_column_meta_skips_a_table_that_cannot_be_described(odps):
    instance = make_input(odps, columns={"orders": desc_frame()})

    async def fake_sql(statement: str) -> pd.DataFrame:
        if "`missing`" in statement:
            raise RuntimeError("table not found")
        return desc_frame()

    instance.sql = fake_sql
    meta = asyncio.run(instance.fetch_column_meta(["orders", "missing"]))
    assert list(meta) == ["orders"]


def test_project_falls_back_to_the_connection_db_id(odps):
    instance = object.__new__(odps.OdpsSourceTableInput)
    instance.config = SimpleNamespace(datasource_connection={"db_id": "maxcompute_proj"})
    assert instance._project() == "maxcompute_proj"


def test_quote_ident_doubles_backticks(odps):
    instance = make_input(odps)
    assert instance.quote_ident("a`b") == "`a``b`"


def test_enum_probe_reads_the_latest_partition(odps):
    """ODPS 按扫描量计费，枚举探查必须裁到最新分区。"""
    instance = make_input(odps)
    instance._table_references = {"orders": "`cw_manage`.`orders`"}
    sql = instance.sql_distinct("orders", "city", "dt")
    assert "WHERE `dt` = (SELECT MAX(`dt`) FROM `cw_manage`.`orders`)" in sql
    assert sql.endswith("LIMIT 100")


def test_enum_probe_without_a_partition_key_scans_the_column(odps):
    instance = make_input(odps)
    instance._table_references = {"orders": "`cw_manage`.`orders`"}
    sql = instance.sql_distinct("orders", "city", None)
    assert "WHERE" not in sql
    assert sql == (
        "SELECT DISTINCT `city` AS v FROM `cw_manage`.`orders` LIMIT 100"
    )


def test_enum_probe_falls_back_when_pruning_is_rejected(odps, caplog):
    """``MAX(part)`` 子查询不被接受时退回全列，枚举不能静默变空。"""
    seen: list[str] = []
    instance = make_input(odps)

    async def fake_sql(statement: str) -> pd.DataFrame:
        seen.append(statement)
        if "MAX(" in statement:
            raise RuntimeError("The subquery is not supported")
        return pd.DataFrame({"v": ["北京", "上海"]})

    instance.sql = fake_sql
    with caplog.at_level("WARNING"):
        values, count = asyncio.run(instance._probe_one("orders", "city", "dt"))

    assert values == ["北京", "上海"]
    assert count == 2
    assert len(seen) == 2
    assert "MAX(" in seen[0]
    assert "分区裁剪失败" in caplog.text


# ===========================================================================
# 目录语句的列名：服务端说了算
# ===========================================================================


def test_shape_tables_reads_a_single_unnamed_column(odps):
    """``SHOW TABLES`` 只回一列且没有列名时，那一列就是表名。

    连接层会把无名列落成 ``column_1``；旧版按 ``table_name`` 取列，取不到
    就整列填空串，最后拿空名去 ``DESC ``` ``，服务端回
    ``empty identifier is not allowed``，一趟探查 0 表 0 候选。
    """
    raw = pd.DataFrame({"column_1": ["orders", "users"]})
    shaped = odps.shape_tables(raw, project="cw_manage")
    assert shaped["table_name"].tolist() == ["orders", "users"]
    assert shaped["table_fullname"].tolist() == [
        "cw_manage.orders",
        "cw_manage.users",
    ]
    assert list(shaped.columns) == list(odps._TABLE_CONTRACT)


def test_shape_tables_matches_column_names_case_insensitively(odps):
    raw = pd.DataFrame(
        [
            {"TABLE_NAME": "orders", "COMMENT": "订单", "IS_DIR": "false"},
            {"TABLE_NAME": "sub", "COMMENT": "", "IS_DIR": "true"},
        ]
    )
    shaped = odps.shape_tables(raw, project="p")
    assert shaped["table_name"].tolist() == ["orders"]
    assert shaped["table_comment"].tolist() == ["订单"]


def test_shape_tables_drops_rows_without_a_name(odps):
    raw = pd.DataFrame(
        [
            {"table_name": "orders", "comment": ""},
            {"table_name": "   ", "comment": ""},
            {"table_name": None, "comment": ""},
        ]
    )
    shaped = odps.shape_tables(raw, project="p")
    assert shaped["table_name"].tolist() == ["orders"]


def test_shape_tables_without_a_name_column_warns_and_stays_empty(odps, caplog):
    raw = pd.DataFrame([{"foo": "orders", "bar": "x"}])
    with caplog.at_level("WARNING"):
        shaped = odps.shape_tables(raw, project="p")
    assert shaped.empty
    assert list(shaped.columns) == list(odps._TABLE_CONTRACT)
    assert "找不到表名列" in caplog.text
    # 诊断信息里要带服务端真实列名，否则没法判断该认哪一列。
    assert "foo" in caplog.text


def test_shape_columns_reads_upper_case_desc_columns(odps):
    raw = pd.DataFrame(
        [
            {"COL_NAME": "id", "TYPE": "bigint", "COMMENT": "主键"},
            {"COL_NAME": "dt", "TYPE": "string", "COMMENT": "分区键"},
        ]
    )
    shaped = odps.shape_columns(raw)
    assert shaped["column_name"].tolist() == ["id", "dt"]
    assert shaped["data_type"].tolist() == ["bigint", "string"]
    assert shaped["column_comment"].tolist() == ["主键", "分区键"]


def test_shape_columns_reads_a_single_unnamed_column(odps):
    shaped = odps.shape_columns(pd.DataFrame({"column_1": ["id", "dt"]}))
    assert shaped["column_name"].tolist() == ["id", "dt"]
    assert shaped["data_type"].tolist() == ["", ""]


def test_fetch_column_meta_never_describes_an_empty_name(odps, caplog):
    """空表名必须在发 SQL 之前剔除，不能让 ``DESC ``` `` 打到服务端。"""
    seen: list[str] = []
    instance = make_input(odps, columns={"orders": desc_frame()})

    async def fake_sql(statement: str) -> pd.DataFrame:
        seen.append(statement)
        return desc_frame()

    instance.sql = fake_sql
    with caplog.at_level("WARNING"):
        meta = asyncio.run(instance.fetch_column_meta(["orders", "", "  "]))

    assert list(meta) == ["orders"]
    assert all("``" not in statement for statement in seen)
    assert "空表名" in caplog.text


def test_sql_columns_rejects_an_empty_table_name(odps):
    instance = make_input(odps)
    with pytest.raises(ValueError, match="空名字"):
        instance.sql_columns("")
    with pytest.raises(ValueError, match="空名字"):
        instance.sql_columns("cw_manage.")


def test_an_unnamed_catalog_column_still_yields_describable_tables(odps):
    """端到端复现现场：``SHOW TABLES`` 只回一列无名数据 → 仍能 ``DESC``。"""
    instance = make_input(
        odps,
        tables=pd.DataFrame({"column_1": ["orders", "users"]}),
        columns={"orders": desc_frame(), "users": desc_frame()},
    )
    frame = asyncio.run(instance.fetch_table_meta())
    assert frame["table_name"].tolist() == ["orders", "users"]
    meta = asyncio.run(instance.fetch_column_meta(frame["table_name"].tolist()))
    assert sorted(meta) == ["orders", "users"]
    assert meta["orders"]["column_name"].tolist() == ["id", "dt"]


def test_shape_tables_strips_a_prefixed_name_and_keeps_one_row_per_table(odps):
    """现场形态：``SHOW TABLES`` 把前缀和表名拼成 ``<前缀>:<表名>``。"""
    raw = pd.DataFrame(
        [
            {"table_name": "p4_1:orders", "comment": "订单"},
            {"table_name": "p4_2:orders", "comment": "订单"},
            {"table_name": "p4_1:users", "comment": "用户"},
        ]
    )
    shaped = odps.shape_tables(raw, project="cw_manage")
    assert shaped["table_name"].tolist() == ["orders", "users"]
    assert shaped["table_fullname"].tolist() == [
        "cw_manage.orders",
        "cw_manage.users",
    ]


def test_exclusions_apply_to_the_bare_name(odps):
    raw = pd.DataFrame([{"table_name": "p4_1:tmp_orders"}])
    shaped = odps.shape_tables(raw, project="p", exclude_patterns=["tmp_%"])
    assert shaped.empty


def test_a_prefixed_catalog_name_is_describable(odps):
    instance = make_input(
        odps,
        tables=pd.DataFrame({"column_1": ["p4_269925329097147193:orders"]}),
        columns={"orders": desc_frame()},
    )
    frame = asyncio.run(instance.fetch_table_meta())
    assert frame["table_name"].tolist() == ["orders"]
    assert instance._table_references == {"orders": "`orders`"}
    meta = asyncio.run(instance.fetch_column_meta(["orders"]))
    assert meta["orders"]["column_name"].tolist() == ["id", "dt"]


def test_column_failure_logs_the_statement_and_the_cause_chain(odps, caplog):
    """``SqlExecutionError`` 会吞掉不认识的驱动异常，日志得自己走异常链。"""
    instance = make_input(odps)

    async def fake_sql(statement: str) -> pd.DataFrame:
        cause = ValueError("ODPS-0130131:[1,6] Table not found - table cw_manage.`d`")
        raise RuntimeError("Relational SQL execution failed") from cause

    instance.sql = fake_sql
    with caplog.at_level("WARNING"):
        meta = asyncio.run(instance.fetch_column_meta(["d"]))

    assert meta == {}
    assert "ODPS-0130131" in caplog.text
    assert "DESC `d`" in caplog.text


def test_prefixed_name_is_retried_as_a_project_qualified_reference(odps, caplog, monkeypatch):
    """``proj:tbl`` 里的前缀可能真是 project，裸名失败后按两段名再试一次。"""
    instance = make_input(
        odps,
        tables=pd.DataFrame([{"table_name": "p4_1:orders", "is_dir": None}]),
        columns={"orders": desc_frame()},
    )
    issued: list[str] = []

    async def fake_sql(statement: str) -> pd.DataFrame:
        issued.append(statement)
        if "SHOW TABLES" in statement.upper():
            return pd.DataFrame([{"table_name": "p4_1:orders", "is_dir": None}])
        if statement == "DESC `p4_1`.`orders`":
            return desc_frame()
        raise ValueError("ODPS-0130131:[1,6] Table not found")

    instance.sql = fake_sql
    monkeypatch.setattr(odps, "_RETRY_PAUSE_SECONDS", 0)
    tables = asyncio.run(instance.fetch_table_meta())
    assert list(tables["table_name"]) == ["orders"]
    assert instance._prefixes == {"orders": "p4_1"}

    with caplog.at_level("WARNING"):
        meta = asyncio.run(instance.fetch_column_meta(["orders"]))

    assert list(meta["orders"]["column_name"]) == ["id", "dt"]
    assert "DESC `p4_1`.`orders`" in issued
    assert instance._table_references["orders"] == "`p4_1`.`orders`"
    assert "列结构拉取失败" not in caplog.text


def test_both_attempts_are_reported_when_the_qualified_retry_fails(odps, caplog, monkeypatch):
    instance = make_input(odps)
    instance._prefixes = {"orders": "p4_1"}

    async def fake_sql(statement: str) -> pd.DataFrame:
        if "SHOW TABLES" in statement.upper():
            return pd.DataFrame([{"table_name": "orders"}])
        raise ValueError("ODPS-0130131:[1,6] Table not found")

    instance.sql = fake_sql
    monkeypatch.setattr(odps, "_RETRY_PAUSE_SECONDS", 0)
    with caplog.at_level("WARNING"):
        meta = asyncio.run(instance.fetch_column_meta(["orders"]))

    assert meta == {}
    assert "DESC `orders`" in caplog.text
    assert "DESC `p4_1`.`orders`" in caplog.text
    assert "ODPS-0130131" in caplog.text


def test_a_transient_desc_failure_is_retried_once(odps, caplog, monkeypatch):
    """``DESC`` 失败过一次不代表表有问题：第二轮回退能救回来。"""
    instance = make_input(odps)
    calls = {"count": 0}

    async def fake_sql(statement: str) -> pd.DataFrame:
        if "SHOW TABLES" in statement.upper():
            return pd.DataFrame([{"table_name": "orders"}])
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("Relational SQL execution failed")
        return desc_frame()

    instance.sql = fake_sql
    monkeypatch.setattr(odps, "_RETRY_PAUSE_SECONDS", 0)
    with caplog.at_level("WARNING"):
        meta = asyncio.run(instance.fetch_column_meta(["orders"]))

    assert list(meta["orders"]["column_name"]) == ["id", "dt"]
    assert calls["count"] == 2
    assert "列结构不可用" not in caplog.text
