"""物理 Dataset source 是名字，不是 SQL（``patches/profiling_dataset_source.py``）。

MySQL 的库名允许 ``-``：``new-api.abilities`` 是合法全名，却不是合法 SQL。
上游 ``dataset_source_columns`` 把它交给 sqlglot 后抛 ParseError，整批
DATASET_FIELDS 探查随之失败。补丁在入口处把解析不了的全名换成等价的带引号
引用，其余输入原样透传。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd
import pytest

from profiling.algo.handlers import dataset_fields
from profiling.algo.snapshots import TableSnapshot

PATCH_FILE = (
    Path(__file__).resolve().parents[1] / "patches" / "profiling_dataset_source.py"
)

COLUMNS = pd.DataFrame(
    [
        {
            "table_name": "abilities",
            "column_name": "id",
            "data_type": "bigint",
            "is_nullable": "N",
            "is_primary": "Y",
            "column_comment": "主键",
        },
        {
            "table_name": "abilities",
            "column_name": "country",
            "data_type": "varchar",
            "is_nullable": "Y",
            "is_primary": "N",
            "column_comment": "国家",
        },
    ]
)


@pytest.fixture
def patch(monkeypatch):
    """加载补丁；它 import 时会改 ``dataset_fields`` 的模块属性，用完还原。"""
    monkeypatch.setattr(
        dataset_fields,
        "dataset_source_columns",
        dataset_fields.dataset_source_columns,
    )
    spec = importlib.util.spec_from_file_location(
        "profiling_dataset_source", PATCH_FILE
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(*, table_fullname="new-api.abilities", table_schema="new-api"):
    row = {"table_name": "abilities", "table_comment": "能力"}
    if table_schema is not None:
        row["table_schema"] = table_schema
    if table_fullname is not None:
        row["table_fullname"] = table_fullname
    return TableSnapshot(
        table_meta=pd.DataFrame([row]),
        column_meta={"abilities": COLUMNS},
    )


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_hyphenated_fullname_is_quoted_before_parsing(patch, dialect):
    columns = patch.dataset_source_columns(
        "new-api.abilities", snapshot(), dialect=dialect
    )
    assert columns["column_name"].tolist() == ["id", "country"]


def test_schema_only_metadata_resolves_the_same_pointer(patch):
    """``dataset.py`` 在缺 ``table_fullname`` 时用 ``schema.table``。"""
    columns = patch.dataset_source_columns(
        "new-api.abilities",
        snapshot(table_fullname=None, table_schema="new-api"),
        dialect="postgres",
    )
    assert columns["column_name"].tolist() == ["id", "country"]


def test_parseable_metadata_is_passed_through_untouched(patch):
    """本来就能解析的快照不复制、不改写——补丁不碰老路径。"""
    tables = snapshot(table_fullname="public.abilities", table_schema="public")
    table_meta, pointers = patch._escaped(tables.table_meta, "postgres")
    assert table_meta is tables.table_meta
    assert pointers == {}


def test_unknown_name_still_fails(patch):
    with pytest.raises(ValueError, match="找不到物理表"):
        patch.dataset_source_columns(
            "new-api.missing", snapshot(), dialect="postgres"
        )


@pytest.mark.parametrize(
    "source", ["SELECT ( FROM new-api.abilities", "a.b.c.d.abilities"]
)
def test_broken_source_still_fails(patch, source):
    """猜不出名字的输入不猜：上游照旧明确失败。"""
    with pytest.raises(ValueError):
        patch.dataset_source_columns(source, snapshot(), dialect="postgres")


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_installer_wires_the_patch_into_the_handlers_package(tmp_path):
    """构建期安装：补丁落在 ``handlers`` 里，并由 ``__init__`` 在 import 时加载。"""
    installer = load_module(
        "install_profiling_adapters",
        PATCH_FILE.parent / "install_profiling_adapters.py",
    )
    handlers = tmp_path / "handlers"
    handlers.mkdir()
    (handlers / "__init__.py").write_text("", encoding="utf-8")

    installer.install_dataset_source_patch(handlers, PATCH_FILE)
    installer.patch_handlers_init(handlers)
    installer.patch_handlers_init(handlers)  # 幂等

    assert (handlers / "dataset_source_patch.py").is_file()
    init = (handlers / "__init__.py").read_text(encoding="utf-8")
    assert init.count("dataset_source_patch") == 1
    assert init.startswith("from . import dataset_source_patch")


def test_parseable_sources_match_upstream_exactly(patch):
    """能解析的名字走老路径：补丁的输出必须与上游逐行相同。"""
    upstream = dataset_fields._qwenpaw_original_dataset_source_columns
    tables = snapshot(table_fullname="public.abilities", table_schema="public")
    sources = ("public.abilities", "abilities", 'SELECT id FROM "public"."abilities"')
    for source in sources:
        expected = upstream(source, tables, dialect="postgres")
        got = patch.dataset_source_columns(source, tables, dialect="postgres")
        pd.testing.assert_frame_equal(got, expected)



def _missing_columns_error() -> ValueError:
    return ValueError(
        "无法按 Dataset source 解析 dataset_field: 物理表缺少列元数据: cw_manage.d"
    )


def test_a_table_without_column_metadata_is_skipped_not_fatal(patch, monkeypatch, caplog):
    """一条 dataset 的物理表没列元数据时，不该把整批 DATASET_FIELDS 拖垮。"""

    def broken(source, tables, *, dialect="postgres"):
        raise _missing_columns_error()

    monkeypatch.setattr(patch, "_ORIGINAL", broken)
    with caplog.at_level("WARNING"):
        frame = patch.dataset_source_columns(
            "new-api.abilities", snapshot(), dialect="postgres"
        )

    assert frame.empty
    assert list(frame.columns) == [
        "column_name",
        "data_type",
        "column_comment",
        "is_primary",
        "is_nullable",
    ]
    assert "没有列元数据" in caplog.text


def test_other_parse_failures_still_propagate(patch, monkeypatch):
    def broken(source, tables, *, dialect="postgres"):
        raise ValueError("无法按 Dataset source 解析 dataset_field: 找不到物理表: x")

    monkeypatch.setattr(patch, "_ORIGINAL", broken)
    with pytest.raises(ValueError, match="找不到物理表"):
        patch.dataset_source_columns("x", snapshot(), dialect="postgres")
