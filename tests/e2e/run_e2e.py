#!/usr/bin/env python3
"""Single CLI entry point for TeamInfo opaque-box E2E tests.

Usage:
    .venv/bin/python tests/e2e/run_e2e.py
    .venv/bin/python tests/e2e/run_e2e.py -v
    .venv/bin/python tests/e2e/run_e2e.py -v -k health
    .venv/bin/python tests/e2e/run_e2e.py tests/e2e/test_smoke.py
    .venv/bin/python tests/e2e/run_e2e.py --debug -v
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import unittest


def _generate_secret_key() -> str:
    while True:
        key = secrets.token_urlsafe(64)
        if len(key) >= 64 and "replace-with" not in key:
            return key


def _normalize_target(target: str, repo_root: Path, e2e_dir: Path) -> str:
    candidate = Path(target)
    if target.endswith(".py") or "/" in target or os.sep in target:
        resolved = candidate if candidate.is_absolute() else (repo_root / candidate)
        if not resolved.exists() and (e2e_dir / candidate).exists():
            resolved = e2e_dir / candidate
        try:
            rel = resolved.resolve().relative_to(repo_root.resolve())
        except ValueError:
            return target
        parts = list(rel.parts)
        if parts and parts[-1].endswith(".py"):
            parts[-1] = parts[-1][:-3]
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)
    if not target.startswith("tests.") and (e2e_dir / f"{target.split('.')[0]}.py").exists():
        return f"tests.e2e.{target}"
    return target


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run TeamInfo opaque-box E2E tests in an isolated /tmp environment.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose unittest output (verbosity=2).",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Quiet unittest output (verbosity=0).",
    )
    parser.add_argument(
        "-f",
        "--failfast",
        action="store_true",
        help="Stop on first test failure or error.",
    )
    parser.add_argument(
        "-b",
        "--buffer",
        action="store_true",
        help="Buffer stdout and stderr during test runs.",
    )
    parser.add_argument(
        "-k",
        dest="patterns",
        action="append",
        default=[],
        help="Only run test methods and classes matching the substring/pattern.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Run Django with DJANGO_DEBUG=1 instead of production-parity DJANGO_DEBUG=0.",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional test file paths or dotted unittest names under tests/e2e/.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    e2e_dir = Path(__file__).resolve().parent
    repo_root = e2e_dir.parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    run_tmp = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-"))
    try:
        data_dir = run_tmp / "data"
        (data_dir / "files").mkdir(parents=True, exist_ok=True)
        static_dir = run_tmp / "staticfiles"
        static_dir.mkdir(parents=True, exist_ok=True)
        sqlite_path = run_tmp / "e2e.sqlite3"
        template_db_path = run_tmp / "template.sqlite3"

        os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
        os.environ["DB_ENGINE"] = "sqlite"
        os.environ["SQLITE_PATH"] = str(sqlite_path)
        os.environ["DATA_ROOT"] = str(data_dir)
        os.environ["STATIC_ROOT"] = str(static_dir)
        os.environ["DJANGO_DEBUG"] = "1" if args.debug else "0"
        os.environ["DJANGO_SECRET_KEY"] = _generate_secret_key()
        os.environ["DJANGO_ALLOWED_HOSTS"] = "127.0.0.1,localhost,testserver"
        os.environ["ENABLE_HTTPS"] = "0"
        os.environ["MEILI_ENABLED"] = "0"
        os.environ["DEV_SYNC_FILE_PROCESSING"] = "1"
        os.environ["REDIS_URL"] = "redis://127.0.0.1:0/0"
        os.environ["CACHE_BACKEND"] = "locmem"

        import django
        from django.conf import settings
        from django.core.management import call_command
        from django.db import connections

        from tests.e2e import harness

        django.setup()
        harness.configure_sqlite_database_options()
        harness.register_sqlite_connection_hook()

        call_command("migrate", "--noinput", verbosity=0)
        harness.apply_sqlite_pragmas(sqlite_path)
        if not settings.DEBUG:
            call_command("collectstatic", "--noinput", verbosity=0)

        connections.close_all()
        harness.copy_sqlite_db(sqlite_path, template_db_path)
        harness.set_template_db_path(template_db_path)

        loader = unittest.TestLoader()
        if args.patterns:
            loader.testNamePatterns = [
                f"*{pat}*" if "*" not in pat and "?" not in pat else pat for pat in args.patterns
            ]

        if args.targets:
            normalized = [_normalize_target(t, repo_root, e2e_dir) for t in args.targets]
            suite = loader.loadTestsFromNames(normalized)
        else:
            suite = loader.discover(
                start_dir=str(e2e_dir),
                pattern="test_*.py",
                top_level_dir=str(repo_root),
            )

        verbosity = 2 if args.verbose else (0 if args.quiet else 1)
        runner = unittest.TextTestRunner(
            verbosity=verbosity,
            failfast=args.failfast,
            buffer=args.buffer,
        )
        result = runner.run(suite)
        return 0 if result.wasSuccessful() else 1
    finally:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass
        shutil.rmtree(run_tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
