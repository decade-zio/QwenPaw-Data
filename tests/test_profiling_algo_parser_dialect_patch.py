"""``parser_dialect`` 跟着数据源类型走（``patches/profiling_algo_parser_dialect.py``）。

``AlgoConfig.parser_dialect`` 默认 ``postgres``，而 ``algo_provider`` 构造配置
时不传它——于是 MySQL / ODPS 数据源的 SQL 也按 postgres 解析。MySQL 里手写的
反引号 SQL（```SELECT ... FROM `new-api`.`abilities```）在 postgres 方言下必然
失败。补丁包装 ``AlgoConfig.build``：没显式给 ``parser_dialect`` 时按
``input_table_datasource_type or datasource_type`` 派生方言，给了就透传。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from profiling.algo.config import AlgoConfig

PATCH_FILE = (
    Path(__file__).resolve().parents[1]
    / "patches"
    / "profiling_algo_parser_dialect.py"
)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def patch(monkeypatch):
    """加载补丁；它 import 时会替换 ``AlgoConfig.build``，用完还原。"""
    original = AlgoConfig.__dict__["build"]
    monkeypatch.setattr(AlgoConfig, "build", original)
    module = load_module("profiling.algo.parser_dialect_patch", PATCH_FILE)
    return module


def build(**fields):
    fields.setdefault("datasource_id", "demo")
    return AlgoConfig.build(**fields)


@pytest.mark.parametrize(
    ("datasource_type", "expected"),
    [
        ("mysql", "mysql"),
        ("mariadb", "mysql"),
        ("tidb", "mysql"),
        (" MariaDB ", "mysql"),
        ("odps", "hive"),
        ("maxcompute", "hive"),
        ("postgresql", "postgres"),
        ("postgres", "postgres"),
        ("hologres", "postgres"),
        ("sqlite", "sqlite"),
        ("bigquery", "bigquery"),
        ("oracle", "postgres"),
        ("", "postgres"),
        (None, "postgres"),
    ],
)
def test_dialect_follows_the_datasource_type(patch, datasource_type, expected):
    assert patch.dialect_for(datasource_type) == expected


@pytest.mark.parametrize(
    ("datasource_type", "expected"),
    [
        ("mysql", "mysql"),
        ("MariaDB", "mysql"),
        ("odps", "hive"),
        ("maxcompute", "hive"),
        ("postgresql", "postgres"),
        ("oracle", "postgres"),
    ],
)
def test_build_derives_parser_dialect(patch, datasource_type, expected):
    """``algo_provider`` 就是这么构造的：只给数据源类型，不给方言。"""
    assert build(datasource_type=datasource_type).parser_dialect == expected


def test_absent_datasource_type_keeps_the_upstream_default(patch):
    assert build().parser_dialect == patch.DEFAULT_DIALECT


def test_explicit_parser_dialect_is_never_overwritten(patch):
    config = build(datasource_type="mysql", parser_dialect="duckdb")
    assert config.parser_dialect == "duckdb"


def test_table_layer_override_wins(patch):
    """``resolved_table_type()`` 的口径：表层覆盖优先于通用类型。"""
    config = build(datasource_type="mysql", input_table_datasource_type="sqlite")
    assert config.parser_dialect == "sqlite"


def test_other_fields_still_reach_the_model(patch):
    """包装只补一个缺省字段，上游的校验与派生一个都不能少。"""
    config = build(datasource_type="mysql", datasource_connection={"host": "h"})
    assert config.datasource_connection == {"host": "h"}
    assert config.resolved_table_type() == "mysql"
    with pytest.raises(KeyError, match="未声明的参数"):
        build(datasource_type="mysql", not_a_field=1)


def test_apply_is_idempotent(patch):
    original = AlgoConfig._qwenpaw_original_build
    patch.apply()
    patch.apply()
    assert AlgoConfig.__dict__["build"].__func__ is patch.build
    assert AlgoConfig._qwenpaw_original_build is original
    assert build(datasource_type="mysql").parser_dialect == "mysql"


def test_installer_wires_the_patch_into_the_algo_package(tmp_path):
    """构建期安装：补丁落在 ``algo`` 里，并由 ``__init__`` 在 import 时加载。"""
    installer = load_module(
        "install_profiling_adapters",
        PATCH_FILE.parent / "install_profiling_adapters.py",
    )
    algo = tmp_path / "algo"
    algo.mkdir()
    (algo / "__init__.py").write_text("", encoding="utf-8")

    installer.install_parser_dialect_patch(algo, PATCH_FILE)
    installer.patch_algo_init(algo)
    installer.patch_algo_init(algo)  # 幂等

    assert (algo / "parser_dialect_patch.py").is_file()
    init = (algo / "__init__.py").read_text(encoding="utf-8")
    assert init.count("parser_dialect_patch") == 1
    assert init.startswith("from . import parser_dialect_patch")
