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


def locate_package() -> Path:
    """Return the installed ``profiling.algo.inputs`` directory.

    The package is located by walking ``sys.path`` rather than by import:
    importing it (even indirectly through ``find_spec``) runs the structural
    guard, which fails until the patch is in place.
    """
    relative = Path(*PACKAGE.split("."))
    for entry in sys.path:
        if not entry:
            continue
        candidate = Path(entry) / relative
        if (candidate / "__init__.py").is_file():
            return candidate
    raise SystemExit(f"cannot locate the {PACKAGE} package on sys.path")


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


def patch_sql_module() -> bool:
    """Register the MySQL and ODPS self-built executors.

    The executors live in their own module and register themselves through
    ``SqlExecutor.__init_subclass__``. The module only has to be imported
    once, before the structural guard runs, so it is imported here.
    """
    import importlib

    module = importlib.import_module(SQL_MODULE)
    importlib.import_module("profiling_mysql_odps_executors")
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
