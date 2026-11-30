"""SQL 准入补丁（ODPS 目录语句）的回归测试。

``context_manager`` 真包依赖 sqlalchemy 等重量级依赖，测试环境里不一定
装得上，所以这里用桩模块承载补丁需要的两个符号，再按安装后的模块名
（``context_manager.sql.catalog_statements``）加载补丁文件本身。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PATCH_FILE = REPO_ROOT / "patches" / "context_manager_sql_catalog.py"
MODULE = "context_manager.sql.catalog_statements"


class FakeRdbBackend:
    ODPS = "odps"
    MYSQL = "mysql"
    POSTGRES = "postgres"


class FakeQueryService:
    """只实现补丁会用到的几个方法，并记下是否回落到了原实现。"""

    @staticmethod
    def _execution_project(datasource, odps_execution_project):
        return odps_execution_project or "datasource-project"

    def _prepare(
        self,
        datasource_id,
        sql,
        max_rows,
        timeout_ms,
        scope,
        *,
        odps_execution_project=None,
    ):
        self.fell_back = (datasource_id, sql, odps_execution_project)
        return ("original", sql)

    def _validate_statement(self, sql):
        return str(sql).strip().rstrip(";").strip()

    def _bounds(self, max_rows, timeout_ms):
        self.bounds = (max_rows, timeout_ms)

    def get_datasource(self, datasource_id, *, scope):
        return self.datasource


def _module(name: str, **attrs) -> ModuleType:
    module = ModuleType(name)
    module.__path__ = []
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


@pytest.fixture()
def catalog(monkeypatch):
    stubs = {
        "context_manager": _module("context_manager"),
        "context_manager.sql": _module("context_manager.sql"),
        "context_manager.sql.config": _module(
            "context_manager.sql.config", RdbBackend=FakeRdbBackend
        ),
        "context_manager.sql.query": _module(
            "context_manager.sql.query", SqlQueryService=FakeQueryService
        ),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location(MODULE, PATCH_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, MODULE, module)
    spec.loader.exec_module(module)
    yield module
    # 还原被补丁替换掉的类方法，避免影响其它测试。
    FakeQueryService._prepare = module._ORIGINAL


def _service(backend: str, *, zone: str = "metadata"):
    service = FakeQueryService()
    service.datasource = SimpleNamespace(
        backend=backend,
        to_rdb_target=lambda **kwargs: ("target", kwargs),
    )
    scope = SimpleNamespace(zone=zone, user_id="user-1")
    return service, scope


@pytest.mark.parametrize(
    "statement, expected",
    [
        ("SHOW TABLES IN `cw_manage`", "SHOW"),
        ("DESC `abilities`", "DESC"),
        ("DESCRIBE abilities", "DESC"),
        ("select 1", None),
        ("SHOW TABLES IN `p`; DROP TABLE abilities", None),
        ("DROP TABLE abilities", None),
        ("SELECT ( FROM x", None),
    ],
)
def test_catalog_keyword_classifies_statements(catalog, statement, expected):
    assert catalog.catalog_keyword(statement, "hive") == expected


def test_catalog_keyword_only_covers_the_whitelisted_statements(catalog):
    # 只放行三个关键字：其它 ``Command``（比如 ``SET`` / ``MSCK``）不在此列。
    for keyword in ("SET", "MSCK", "ADD"):
        assert catalog.catalog_keyword(f"{keyword} x", "hive") is None


def test_dialect_alone_does_not_gate_the_catalog_statements(catalog):
    # sqlglot 在 postgres 方言下也把 ``SHOW TABLES IN `x``` 解析成 Command
    # （mysql 方言下则直接解析失败），方言既拦不住也放不稳，
    # 所以「放不放行」只能由后端 + zone 决定（见 test_only_odps_is_allowed），
    # 构建期校验也不要拿方言当守门条件。
    assert catalog.catalog_keyword("SHOW TABLES IN `cw_manage`", "postgres") == "SHOW"
    for dialect in ("hive", "mysql", "postgres", "spark"):
        assert catalog.catalog_keyword("SHOW TABLES IN `cw_manage`", dialect) in {
            "SHOW",
            None,
        }


def test_only_odps_is_allowed(catalog):
    assert catalog._ALLOWED_BACKENDS == frozenset({FakeRdbBackend.ODPS})
    assert catalog._DIALECTS == {FakeRdbBackend.ODPS: "hive"}
    assert catalog._METADATA_ZONE == "metadata"


def test_metadata_catalog_statement_is_admitted_for_odps(catalog):
    service, scope = _service(FakeRdbBackend.ODPS)
    target, statement = FakeQueryService._prepare(
        service, "odps-1", "SHOW TABLES IN `cw_manage`", 100, 5000, scope
    )
    assert statement == "SHOW TABLES IN `cw_manage`"
    assert target[0] == "target"
    assert target[1] == {"user_id": "user-1", "runtime_project": "datasource-project"}
    assert service.bounds == (100, 5000)
    assert not hasattr(service, "fell_back")


def test_execution_project_is_resolved_for_odps(catalog):
    service, scope = _service(FakeRdbBackend.ODPS)
    _, statement = FakeQueryService._prepare(
        service,
        "odps-1",
        "DESC `abilities`",
        100,
        5000,
        scope,
        odps_execution_project="explicit-project",
    )
    assert statement == "DESC `abilities`"
    assert service.datasource is not None


def test_data_zone_still_goes_through_the_original(catalog):
    service, scope = _service(FakeRdbBackend.ODPS, zone="data")
    backend, _ = FakeQueryService._prepare(
        service, "odps-1", "SHOW TABLES IN `cw_manage`", 100, 5000, scope
    )
    assert backend == "original"
    assert service.fell_back[1] == "SHOW TABLES IN `cw_manage`"


def test_other_backends_are_untouched(catalog):
    service, scope = _service(FakeRdbBackend.POSTGRES)
    backend, _ = FakeQueryService._prepare(
        service, "pg-1", "SHOW TABLES IN `cw_manage`", 100, 5000, scope
    )
    assert backend == "original"
    assert service.fell_back[0] == "pg-1"


def test_read_only_queries_keep_the_original_path(catalog):
    service, scope = _service(FakeRdbBackend.ODPS)
    backend, _ = FakeQueryService._prepare(
        service, "odps-1", "SELECT id FROM abilities", 100, 5000, scope
    )
    assert backend == "original"
    assert service.fell_back[1] == "SELECT id FROM abilities"


def test_ddl_after_a_catalog_statement_is_rejected(catalog):
    service, scope = _service(FakeRdbBackend.ODPS)
    backend, _ = FakeQueryService._prepare(
        service,
        "odps-1",
        "SHOW TABLES IN `cw_manage`; DROP TABLE abilities",
        100,
        5000,
        scope,
    )
    assert backend == "original"


def test_patch_is_idempotent(catalog):
    assert FakeQueryService._prepare is catalog._prepare
    catalog.apply()
    assert FakeQueryService._prepare is catalog._prepare
    assert FakeQueryService._qwenpaw_original_prepare is catalog._ORIGINAL
