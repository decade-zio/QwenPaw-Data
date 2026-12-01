#!/usr/bin/env python3
"""Install the MySQL and ODPS profiling adapters into the installed package.

The published wheels ship table-layer adapters for PostgreSQL, SQLite and
BigQuery only. MySQL and ODPS work everywhere else in the stack — the SQL
executor routes them through ``pymysql_direct`` and ``odps_akless`` — but the
profiling engine dispatches its metadata layer by ``datasource_type`` and
raises ``KeyError: 'mysql'`` for anything it does not know.

The package's structural guard also requires every claimed dialect key to
have a self-built SQL executor, so this script installs those too.

Both patches are idempotent and run after ``pip install`` in the image build,
so the container works without patching the published wheels.

The adapter sources live in ``patches/`` next to this script.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

#: Adapter module name -> source file in this directory.
ADAPTERS = {
    "table_input_mysql": "profiling_mysql_table_input.py",
    "table_input_odps": "profiling_odps_table_input.py",
}

#: The package that owns the table-layer dispatch.
PACKAGE = "profiling.algo.inputs"

#: The module that owns the self-built SQL executors.
SQL_MODULE = "profiling.algo.sql"

#: The handlers package that resolves a Dataset source into output columns.
HANDLERS_PACKAGE = "profiling.algo.handlers"

#: Patch module installed into ``profiling.algo.handlers``.
DATASET_SOURCE_PATCH = "dataset_source_patch"

#: Source file of that patch, in this directory.
DATASET_SOURCE_PATCH_FILE = "profiling_dataset_source.py"

#: Import line appended to ``handlers/__init__.py`` so the patch is applied
#: before anything imports ``dataset_source_columns`` from the module.
DATASET_SOURCE_IMPORT = (
    "from . import dataset_source_patch  # noqa: F401"
    " —— 让 dataset_fields 在 import 时就带上补丁"
)

#: The SQL admission package that rejects ``SHOW`` / ``DESC``.
SQL_SERVICE_PACKAGE = "context_manager.sql"

#: Patch module installed into ``context_manager.sql``.
CATALOG_PATCH = "catalog_statements"

#: Source file of that patch, in this directory.
CATALOG_PATCH_FILE = "context_manager_sql_catalog.py"

#: Import line appended to ``context_manager/sql/__init__.py``.
CATALOG_IMPORT = (
    "from . import catalog_statements  # noqa: F401"
    " —— 让 SQL 准入在 import 时就认 ODPS 目录语句"
)

#: The algorithm package that owns ``AlgoConfig``.
ALGO_PACKAGE = "profiling.algo"

#: Patch module installed into ``profiling.algo``.
PARSER_DIALECT_PATCH = "parser_dialect_patch"

#: Source file of that patch, in this directory.
PARSER_DIALECT_PATCH_FILE = "profiling_algo_parser_dialect.py"

#: Import line appended to ``profiling/algo/__init__.py``.
PARSER_DIALECT_IMPORT = (
    "from . import parser_dialect_patch  # noqa: F401"
    " —— 让 parser_dialect 跟着数据源类型走"
)


def locate_package_dir(package: str) -> Path:
    """Return the installed directory of ``package``.

    Packages are located by walking ``sys.path`` rather than by import:
    importing ``profiling.algo.inputs`` (even indirectly through
    ``find_spec``) runs the structural guard, which fails until the patch is
    in place.
    """
    relative = Path(*package.split("."))
    for entry in sys.path:
        if not entry:
            continue
        candidate = Path(entry) / relative
        if (candidate / "__init__.py").is_file():
            return candidate
    raise SystemExit(f"cannot locate the {package} package on sys.path")


def locate_package() -> Path:
    """Return the installed ``profiling.algo.inputs`` directory."""
    return locate_package_dir(PACKAGE)


def locate_sql_module() -> Path:
    """Return the directory holding the installed ``profiling.algo.sql``."""
    relative = Path(*SQL_MODULE.split("."))
    for entry in sys.path:
        if not entry:
            continue
        candidate = Path(entry) / relative
        if candidate.with_suffix(".py").is_file():
            return candidate.parent
    raise SystemExit(f"cannot locate the {SQL_MODULE} module on sys.path")


def patch_init(package_dir: Path) -> bool:
    """Register the new adapters in the package's ``__init__``.

    The upstream ``__init__`` imports each dialect module for its
    registration side effect and then runs a structural guard. Both the
    import list and the guard need the new modules, so the file is rewritten
    rather than parsed.
    """
    init_file = package_dir / "__init__.py"
    original = init_file.read_text(encoding="utf-8")

    marker = "from . import (  # noqa: E402, F401 —— import 本包即注册全部方言（dialect_keys 自注册）"
    if marker not in original:
        raise SystemExit(
            "cannot find the dialect import block in "
            f"{init_file}; the published package changed and this patch needs "
            "updating",
        )

    patched = original
    if "table_input_mysql" not in patched:
        patched = patched.replace(
            marker,
            marker
            + "\n    table_input_mysql,\n    table_input_odps,",
            1,
        )
        print("  __init__.py: registered table_input_mysql, table_input_odps")
    else:
        print("  __init__.py: dialect imports already present")

    # The structural guard below checks that every claimed dialect key has a
    # self-built executor. The executors live in their own module and
    # register on import, so that module has to be imported before the guard
    # runs.
    guard = "from ..sql import SqlExecutor as _SqlExecutor"
    if guard not in patched:
        raise SystemExit(
            "cannot find the structural guard in "
            f"{init_file}; the published package changed and this patch needs "
            "updating",
        )
    executor_import = (
        "from .. import mysql_odps_executors as _mysql_odps_executors  # noqa: F401"
    )
    if executor_import not in patched:
        patched = patched.replace(guard, executor_import + "\n" + guard, 1)
        print("  __init__.py: imported the MySQL/ODPS executors")

    if patched != original:
        init_file.write_text(patched, encoding="utf-8")
    return True


def install_dataset_source_patch(handlers_dir: Path, source: Path) -> None:
    """Install the Dataset source patch next to ``dataset_fields``.

    ``dataset_source_columns`` resolves a physical Dataset source by parsing
    it with sqlglot. A MySQL database may be named ``new-api``, so the full
    name ``new-api.abilities`` is a valid name but not valid SQL: the parse
    error aborts the whole DATASET_FIELDS probe. The patch quotes such names
    before handing them to the upstream implementation.
    """
    target = handlers_dir / f"{DATASET_SOURCE_PATCH}.py"
    shutil.copyfile(source, target)
    print(f"  installed {target.name}")


def patch_handlers_init(handlers_dir: Path) -> bool:
    """Import the patch from ``handlers/__init__.py``.

    ``algo_provider`` binds ``dataset_source_columns`` at import time
    (``from .handlers.dataset_fields import dataset_source_columns``), so the
    patch has to be applied while the package is being imported — before that
    line runs.
    """
    init_file = handlers_dir / "__init__.py"
    original = init_file.read_text(encoding="utf-8") if init_file.is_file() else ""
    if DATASET_SOURCE_PATCH in original:
        print("  handlers/__init__.py: patch already imported")
        return True
    separator = "\n\n" if original.strip() else ""
    init_file.write_text(
        original.rstrip("\n") + separator + DATASET_SOURCE_IMPORT + "\n",
        encoding="utf-8",
    )
    print("  handlers/__init__.py: imported the Dataset source patch")
    return True


def patch_sql_module() -> bool:
    """Register the MySQL and ODPS self-built executors.

    The executors live in their own module and register themselves through
    ``SqlExecutor.__init_subclass__``. The module only has to be imported
    once, before the structural guard runs, so it is imported here.
    """
    import importlib

    importlib.import_module(SQL_MODULE)
    importlib.import_module("profiling_mysql_odps_executors")
    return True


def locate_sql_service_dir() -> Path:
    """Return the directory holding the installed ``context_manager.sql``."""
    return locate_package_dir(SQL_SERVICE_PACKAGE)


def install_catalog_patch(sql_dir: Path, source: Path) -> None:
    """Install the SQL admission patch next to ``query.py``.

    The profiling ODPS adapter reads metadata with ``SHOW TABLES`` / ``DESC``,
    which are catalog statements rather than queries: the admission layer
    rejects them, so every ODPS BIZ_DOMAIN probe fails before it reaches the
    database. The patch lets them through for the metadata zone only.
    """
    target = sql_dir / f"{CATALOG_PATCH}.py"
    shutil.copyfile(source, target)
    print(f"  installed {target.name}")


def patch_sql_init(sql_dir: Path) -> bool:
    """Import the admission patch from ``context_manager/sql/__init__.py``.

    ``SqlQueryService._prepare`` is looked up on the class at call time, so
    importing the patch module once is enough. Doing it from the package
    ``__init__`` means any code path that reaches the service has it applied.
    """
    init_file = sql_dir / "__init__.py"
    original = init_file.read_text(encoding="utf-8") if init_file.is_file() else ""
    if CATALOG_PATCH in original:
        print("  sql/__init__.py: patch already imported")
        return True
    separator = "\n\n" if original.strip() else ""
    init_file.write_text(
        original.rstrip("\n") + separator + CATALOG_IMPORT + "\n",
        encoding="utf-8",
    )
    print("  sql/__init__.py: imported the SQL admission patch")
    return True


def locate_algo_dir() -> Path:
    """Return the directory holding the installed ``profiling.algo``."""
    return locate_package_dir(ALGO_PACKAGE)


def install_parser_dialect_patch(algo_dir: Path, source: Path) -> None:
    """Install the parser-dialect patch next to ``config.py``.

    ``parser_dialect`` defaults to ``postgres`` and nobody overrides it when
    the profiling config is built, so a MySQL Dataset source written as
    ``SELECT ... FROM `new-api`.`abilities`` is parsed with the wrong dialect.
    The patch derives it from the datasource type instead.
    """
    target = algo_dir / f"{PARSER_DIALECT_PATCH}.py"
    shutil.copyfile(source, target)
    print(f"  installed {target.name}")


def patch_algo_init(algo_dir: Path) -> bool:
    """Import the patch from ``profiling/algo/__init__.py``.

    ``AlgoConfig.build`` is looked up on the class at call time, so importing
    the patch once is enough. The package ``__init__`` is the earliest point
    that every probe path shares.
    """
    init_file = algo_dir / "__init__.py"
    original = init_file.read_text(encoding="utf-8") if init_file.is_file() else ""
    if PARSER_DIALECT_PATCH in original:
        print("  algo/__init__.py: patch already imported")
        return True
    separator = "\n\n" if original.strip() else ""
    init_file.write_text(
        original.rstrip("\n") + separator + PARSER_DIALECT_IMPORT + "\n",
        encoding="utf-8",
    )
    print("  algo/__init__.py: imported the parser dialect patch")
    return True


def verify_parser_dialect_patch() -> bool:
    """Check that ``AlgoConfig.build`` derives the dialect from the source type.

    A real ``build`` call needs the process baseline, which reads env and the
    host config file; that is exactly what the runtime does, so a failure
    here is worth reporting but not worth breaking the image for — the module
    wiring and the pure mapping below are the deterministic part.
    """
    patched = f"{ALGO_PACKAGE}.{PARSER_DIALECT_PATCH}"
    from profiling.algo.config import AlgoConfig

    build = AlgoConfig.build
    if getattr(build, "__module__", "") != patched:
        print(
            f"ERROR: AlgoConfig.build is not patched ({build.__module__!r})",
            file=sys.stderr,
        )
        return False
    print(f"  algo/__init__.py: AlgoConfig.build is patched ({patched})")

    patch = sys.modules[patched]
    for datasource_type, expected in (
        ("mysql", "mysql"),
        ("mariadb", "mysql"),
        ("odps", "hive"),
        ("maxcompute", "hive"),
        ("postgresql", "postgres"),
        ("oracle", "postgres"),
    ):
        actual = patch.dialect_for(datasource_type)
        if actual != expected:
            print(
                f"ERROR: dialect_for({datasource_type!r}) == {actual!r}, "
                f"expected {expected!r}",
                file=sys.stderr,
            )
            return False
    print("  algo/__init__.py: datasource types map to dialects")

    try:
        config = AlgoConfig.build(datasource_id="verify", datasource_type="mysql")
    except Exception as exc:  # noqa: BLE001 —— 基线不可用时跳过实建校验
        print(f"  algo/__init__.py: skipped a live build ({exc!r})")
        return True
    if config.parser_dialect != "mysql":
        print(
            f"ERROR: build(datasource_type='mysql').parser_dialect "
            f"== {config.parser_dialect!r}",
            file=sys.stderr,
        )
        return False
    print("  algo/__init__.py: build(datasource_type='mysql') -> mysql")
    return True


def verify_catalog_patch() -> bool:
    """Check the admission patch is wired and still classifies statements."""
    from context_manager.sql import catalog_statements
    from context_manager.sql.query import SqlQueryService

    if SqlQueryService._prepare is not catalog_statements._prepare:
        print(
            "ERROR: SqlQueryService._prepare is not patched "
            f"({SqlQueryService._prepare!r})",
            file=sys.stderr,
        )
        return False
    cases = [
        ("SHOW TABLES IN `cw_manage`", "hive", "SHOW"),
        ("DESC `abilities`", "hive", "DESC"),
        ("DESCRIBE abilities", "hive", "DESC"),
        ("SHOW TABLES; DROP TABLE abilities", "hive", None),
        ("SELECT 1", "hive", None),
    ]
    for statement, dialect, expected in cases:
        actual = catalog_statements.catalog_keyword(statement, dialect)
        if actual != expected:
            print(
                f"ERROR: catalog_keyword({statement!r}, {dialect!r}) "
                f"= {actual!r}, expected {expected!r}",
                file=sys.stderr,
            )
            return False

    # The keyword check deliberately ignores the dialect: sqlglot parses
    # ``SHOW TABLES IN `x``` as a ``Command`` under postgres as well. What
    # keeps the relaxation ODPS-only is this backend gate, so that is what
    # the build has to pin.
    from context_manager.sql.config import RdbBackend

    if catalog_statements._ALLOWED_BACKENDS != frozenset({RdbBackend.ODPS}):
        print(
            "ERROR: the catalog patch is not limited to the ODPS backend "
            f"({sorted(catalog_statements._ALLOWED_BACKENDS)})",
            file=sys.stderr,
        )
        return False
    if catalog_statements._METADATA_ZONE != "metadata":
        print(
            "ERROR: the catalog patch is not limited to the metadata zone "
            f"({catalog_statements._METADATA_ZONE!r})",
            file=sys.stderr,
        )
        return False
    print("  SQL admission patch: catalog statements accepted, queries untouched")
    return True


def verify_odps_adapter() -> bool:
    """The ODPS adapter must read ``SHOW TABLES`` rows, not nested-subquery it."""
    import pandas as pd

    from profiling.algo.inputs import table_input_odps

    if "FROM (" in table_input_odps._SQL_TABLES:
        print(
            "ERROR: the ODPS table discovery SQL still wraps SHOW in a "
            "subquery, which no SQL dialect parses",
            file=sys.stderr,
        )
        return False
    # A single failing DESC used to drop a table without a trace: the
    # service reduces driver errors to Relational SQL execution failed.
    for attribute in ("_FETCH_ATTEMPTS", "_describe", "_column_statements"):
        if not hasattr(table_input_odps, attribute):
            print(
                f"ERROR: the ODPS adapter lost its {attribute} helper",
                file=sys.stderr,
            )
            return False
    if table_input_odps._FETCH_ATTEMPTS < 2:
        print("ERROR: the ODPS adapter no longer retries DESC", file=sys.stderr)
        return False
    if not hasattr(table_input_odps.OdpsSourceTableInput, "_qualified_columns_sql"):
        print(
            "ERROR: the ODPS adapter lost its project-qualified DESC fallback",
            file=sys.stderr,
        )
        return False
    shaped = table_input_odps.shape_tables(
        pd.DataFrame(
            [
                {"table_name": "orders", "comment": "订单", "is_dir": "false"},
                {"table_name": "ods_raw", "comment": "", "is_dir": "false"},
                {"table_name": "sub", "comment": "", "is_dir": "true"},
            ]
        ),
        project="cw_manage",
    )
    if shaped["table_name"].tolist() != ["orders"]:
        print(f"ERROR: ODPS table shaping returned {shaped}", file=sys.stderr)
        return False
    if shaped["table_fullname"].tolist() != ["cw_manage.orders"]:
        print(f"ERROR: ODPS table full name is wrong: {shaped}", file=sys.stderr)
        return False
    columns = table_input_odps.shape_columns(
        pd.DataFrame(
            [
                {"col_name": "id", "type": "bigint", "comment": "主键"},
                {"col_name": "# Partition Information", "type": "", "comment": ""},
                {"col_name": "dt", "type": "string", "comment": "分区"},
            ]
        )
    )
    if columns["column_name"].tolist() != ["id", "dt"]:
        print(f"ERROR: ODPS column shaping returned {columns}", file=sys.stderr)
        return False
    # Some projects answer ``SHOW TABLES`` with a single unnamed column (the
    # connection layer lands it as ``column_1``). Shaping must still read the
    # names: a blank name goes out as ``DESC ``` `` and the probe silently
    # comes back with zero tables.
    unnamed = table_input_odps.shape_tables(
        pd.DataFrame({"column_1": ["orders"]}), project="cw_manage"
    )
    if unnamed["table_name"].tolist() != ["orders"]:
        print(
            f"ERROR: ODPS table shaping lost an unnamed catalog column: {unnamed}",
            file=sys.stderr,
        )
        return False
    unnamed_columns = table_input_odps.shape_columns(
        pd.DataFrame({"column_1": ["id", "dt"]})
    )
    if unnamed_columns["column_name"].tolist() != ["id", "dt"]:
        print(
            "ERROR: ODPS column shaping lost an unnamed catalog column: "
            f"{unnamed_columns}",
            file=sys.stderr,
        )
        return False
    # ``SHOW TABLES`` may glue a shared prefix onto the table name
    # (``p4_...:ods_x``). ``DESC`` needs the bare name, or the service answers
    # ``Table not found`` for every row.
    prefixed = table_input_odps.shape_tables(
        pd.DataFrame({"table_name": ["p4_1:orders", "p4_2:orders"]}),
        project="cw_manage",
    )
    if prefixed["table_name"].tolist() != ["orders"]:
        print(
            "ERROR: ODPS table shaping kept a catalog prefix in the name: "
            f"{prefixed}",
            file=sys.stderr,
        )
        return False
    print("  ODPS adapter: catalog rows shaped into the table/column contract")
    return True


def verify_dataset_source_patch() -> bool:
    """Resolve a hyphenated database name the way a MySQL Dataset does.

    The build fails when the patched entry point is not the one
    ``algo_provider`` would import, or when it no longer resolves
    ``new-api.abilities`` — a wheel upgrade that changes the module layout
    breaks the build instead of the runtime.
    """
    import pandas as pd

    from profiling.algo.handlers import dataset_fields
    from profiling.algo.snapshots import TableSnapshot

    patched = f"{HANDLERS_PACKAGE}.{DATASET_SOURCE_PATCH}"
    module = sys.modules.get(patched)
    if module is None or not hasattr(module, "_MISSING_COLUMNS"):
        print(
            "ERROR: the Dataset source patch lost its missing-column tolerance",
            file=sys.stderr,
        )
        return False
    if dataset_fields.dataset_source_columns.__module__ != patched:
        print(
            "ERROR: dataset_source_columns is not patched "
            f"({dataset_fields.dataset_source_columns.__module__!r})",
            file=sys.stderr,
        )
        return False

    snapshot = TableSnapshot(
        table_meta=pd.DataFrame(
            [
                {
                    "table_name": "abilities",
                    "table_comment": "能力",
                    "table_schema": "new-api",
                    "table_fullname": "new-api.abilities",
                }
            ]
        ),
        column_meta={
            "abilities": pd.DataFrame(
                [
                    {
                        "table_name": "abilities",
                        "column_name": "id",
                        "data_type": "bigint",
                        "is_nullable": "N",
                        "is_primary": "Y",
                        "column_comment": "主键",
                    }
                ]
            )
        },
    )
    for dialect in ("postgres", "mysql"):
        try:
            columns = dataset_fields.dataset_source_columns(
                "new-api.abilities", snapshot, dialect=dialect
            )
        except Exception as exc:  # noqa: BLE001 —— 构建期校验，失败即中断
            print(f"ERROR: {dialect}: {exc!r}", file=sys.stderr)
            return False
        if columns["column_name"].tolist() != ["id"]:
            print(f"ERROR: {dialect}: unexpected columns {columns}", file=sys.stderr)
            return False
        print(f"  Dataset source patch: {dialect} resolves new-api.abilities")
    return True


def main() -> int:
    here = Path(__file__).resolve().parent
    package_dir = locate_package()
    print(f"package: {package_dir}")

    for module_name, source_name in ADAPTERS.items():
        source = here / source_name
        if not source.is_file():
            raise SystemExit(f"adapter source not found: {source}")
        target = package_dir / f"{module_name}.py"
        shutil.copyfile(source, target)
        print(f"  installed {target.name}")

    # The executors must be importable by name from the inputs package.
    sql_module = locate_sql_module()
    shutil.copyfile(
        here / "profiling_mysql_odps_executors.py",
        sql_module / "mysql_odps_executors.py",
    )
    print("  installed mysql_odps_executors.py")

    patch_init(package_dir)

    # The ODPS adapter reads metadata with catalog statements, which the
    # admission layer rejects unless the catalog patch is imported first.
    sql_service_dir = locate_sql_service_dir()
    install_catalog_patch(sql_service_dir, here / CATALOG_PATCH_FILE)
    patch_sql_init(sql_service_dir)

    # ``parser_dialect`` has to follow the datasource type: a MySQL Dataset
    # source is a name, and only the mysql dialect reads it back as one.
    algo_dir = locate_algo_dir()
    install_parser_dialect_patch(algo_dir, here / PARSER_DIALECT_PATCH_FILE)
    patch_algo_init(algo_dir)

    # The Dataset source patch lives next to ``dataset_fields`` and has to be
    # imported while ``profiling.algo.handlers`` itself is imported.
    handlers_dir = locate_package_dir(HANDLERS_PACKAGE)
    install_dataset_source_patch(handlers_dir, here / DATASET_SOURCE_PATCH_FILE)
    patch_handlers_init(handlers_dir)

    # Verify the registration actually took effect.
    import importlib
    import sys as _sys

    for name in list(_sys.modules):
        if name.startswith("profiling.algo.inputs") or name.startswith(
            "profiling.algo.sql"
        ):
            del _sys.modules[name]

    from profiling.algo.inputs.table_input_base import TableInput
    from profiling.algo.sql import SqlExecutor

    print(f"registered table dialects: {sorted(TableInput._registry)}")
    print(f"registered sql dialects  : {sorted(SqlExecutor._registry)}")
    for key in ("mysql", "odps"):
        if key not in TableInput._registry:
            print(f"ERROR: {key!r} is still not a table dialect", file=sys.stderr)
            return 1
        if key not in SqlExecutor._registry:
            print(f"ERROR: {key!r} is still not an sql dialect", file=sys.stderr)
            return 1

    if not verify_dataset_source_patch():
        return 1
    if not verify_parser_dialect_patch():
        return 1
    if not verify_catalog_patch():
        return 1
    if not verify_odps_adapter():
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
