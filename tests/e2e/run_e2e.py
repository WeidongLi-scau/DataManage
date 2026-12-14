#!/usr/bin/env python3
"""Single CLI entry point for TeamInfo opaque-box E2E tests.

Usage:
    .venv/bin/python tests/e2e/run_e2e.py
    .venv/bin/python tests/e2e/run_e2e.py -v
    .venv/bin/python tests/e2e/run_e2e.py -v -k health
    .venv/bin/python tests/e2e/run_e2e.py -j 4
    .venv/bin/python tests/e2e/run_e2e.py --shard 1/3
    .venv/bin/python tests/e2e/run_e2e.py --full-a11y tests/e2e/test_phase3_a11y_axe.py
    .venv/bin/python tests/e2e/run_e2e.py --real-hashers tests/e2e/test_f1_auth.py
    .venv/bin/python tests/e2e/run_e2e.py tests/e2e/test_smoke.py
    .venv/bin/python tests/e2e/run_e2e.py --debug -v
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

# Deterministic cost weights (post-A1 durations in seconds) for weighted LPT sharding.
E2E_MODULE_WEIGHTS: dict[str, int] = {
    "tests.e2e.test_phase3_a11y_axe": 75,
    "tests.e2e.test_phase3_csp_and_topology": 50,
    "tests.e2e.test_phase3_governance_and_scale": 46,
    "tests.e2e.test_ui_controls": 38,
    "tests.e2e.test_phase3_preview_and_collab": 33,
    "tests.e2e.test_phase3_tier3_combinations": 28,
    "tests.e2e.test_phase3_tier4_workloads": 28,
    "tests.e2e.test_phase3_ux_and_a11y": 28,
    "tests.e2e.test_track_d_ux_and_fallbacks": 25,
    "tests.e2e.test_track_e_workflows_e2e": 25,
    "tests.e2e.test_phase3_models_and_workspace": 25,
    "tests.e2e.test_agent_cli_live": 14,
    "tests.e2e.test_b1_parity_e2e": 14,
    "tests.e2e.test_b2_workflows_e2e": 14,
    "tests.e2e.test_agent_dist_a11y": 13,
    "tests.e2e.test_f8_ui_playwright": 12,
    "tests.e2e.test_tier4_workloads": 12,
    "tests.e2e.test_agent_pat_ui": 12,
    "tests.e2e.test_phase2_ui_playwright": 10,
    "tests.e2e.test_acl_leak_e2e": 10,
    "tests.e2e.test_tier3_combinations": 9,
    "tests.e2e.test_f2_upload": 8,
    "tests.e2e.test_phase3_tier5_adversarial": 7,
    "tests.e2e.test_f5_materials": 6,
    "tests.e2e.test_tier5_adversarial": 6,
    "tests.e2e.test_system_adaptation_e2e": 6,
    "tests.e2e.test_batch2_e2e": 6,
    "tests.e2e.test_batch3_e2e": 6,
    "tests.e2e.test_batch4_e2e": 6,
    "tests.e2e.test_f3_search_export": 4,
    "tests.e2e.test_agent_api_write": 4,
    "tests.e2e.test_agent_api_read": 4,
    "tests.e2e.test_f1_auth": 4,
    "tests.e2e.test_f4_folders_projects": 4,
    "tests.e2e.test_f6_isolation": 4,
    "tests.e2e.test_f7_admin_system": 4,
    "tests.e2e.test_smoke": 1,
}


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


def parse_shard_spec(raw: str) -> tuple[int, int]:
    """Parse `--shard k/N` into `(k, N)` validating `1 <= k <= N`."""
    match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", raw or "")
    if not match:
        raise ValueError(f"Invalid --shard specification {raw!r}; expected k/N (e.g. 1/3).")
    index = int(match.group(1))
    total = int(match.group(2))
    if total < 1 or index < 1 or index > total:
        raise ValueError(f"Invalid --shard range {index}/{total}; require 1 <= k <= N and N >= 1.")
    return index, total


def discover_e2e_modules(e2e_dir: Path, repo_root: Path) -> list[str]:
    """Return sorted dotted module names for all `tests/e2e/test_*.py` files."""
    modules: list[str] = []
    for path in sorted(e2e_dir.glob("test_*.py")):
        rel = path.resolve().relative_to(repo_root.resolve())
        modules.append(".".join(rel.with_suffix("").parts))
    return modules


def estimate_target_weight(target: str, repo_root: Path) -> int:
    """Return deterministic cost weight for a dotted E2E test target."""
    if target in E2E_MODULE_WEIGHTS:
        return E2E_MODULE_WEIGHTS[target]
    parts = target.split(".")
    for prefix_len in range(len(parts), 0, -1):
        prefix = ".".join(parts[:prefix_len])
        if prefix in E2E_MODULE_WEIGHTS:
            return E2E_MODULE_WEIGHTS[prefix]
    module_path = repo_root / Path(*parts[:3]).with_suffix(".py")
    if module_path.is_file():
        text = module_path.read_text(encoding="utf-8", errors="ignore")
        lines = len(text.splitlines())
        pw_hits = len(re.findall(r"run_node_playwright|audit_routes_matrix|run_axe_audit_batch", text))
        srv_hits = len(re.findall(r"LiveE2EServer|IsolatedSubprocessServer", text))
        return max(5, (lines // 50) + (pw_hits * 4) + (srv_hits * 2))
    return 10


def pack_weighted_bins(
    targets: Sequence[str],
    num_bins: int,
    *,
    repo_root: Path | None = None,
) -> list[list[str]]:
    """Deterministically distribute targets across `num_bins` via LPT bin packing."""
    if num_bins < 1:
        raise ValueError("num_bins must be >= 1")
    root = repo_root or Path(__file__).resolve().parent.parent.parent
    bins: list[list[str]] = [[] for _ in range(num_bins)]
    bin_weights: list[int] = [0 for _ in range(num_bins)]

    weighted = [(estimate_target_weight(t, root), t) for t in targets]
    weighted.sort(key=lambda item: (-item[0], item[1]))

    for weight, target in weighted:
        best_idx = min(range(num_bins), key=lambda idx: (bin_weights[idx], len(bins[idx]), idx))
        bins[best_idx].append(target)
        bin_weights[best_idx] += weight

    return bins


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
        "--real-hashers",
        action="store_true",
        help="Use default PBKDF2 password hashers instead of fast MD5 test hashers (sets TEAMINFO_TEST_FAST_HASHERS=0).",
    )
    parser.add_argument(
        "--full-a11y",
        action="store_true",
        help="Enable exhaustive 4-viewport x 3-theme axe-core matrix (sets TEAMINFO_E2E_FULL_A11Y=1).",
    )
    parser.add_argument(
        "--shard",
        default=None,
        metavar="k/N",
        help="Run shard k of N using deterministic cost-weighted bin packing (1 <= k <= N).",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=1,
        help="Number of isolated local parallel worker processes (default: 1).",
    )
    parser.add_argument(
        "--_worker",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Optional test file paths or dotted unittest names under tests/e2e/.",
    )
    return parser


def _run_unittest_targets(
    targets: Sequence[str],
    *,
    args: argparse.Namespace,
    repo_root: Path,
    e2e_dir: Path,
) -> int:
    loader = unittest.TestLoader()
    if args.patterns:
        loader.testNamePatterns = [f"*{pat}*" if "*" not in pat and "?" not in pat else pat for pat in args.patterns]

    if targets:
        suite = loader.loadTestsFromNames(list(targets))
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


def _run_worker_process(args: argparse.Namespace, repo_root: Path, e2e_dir: Path) -> int:
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    if args.real_hashers:
        os.environ["TEAMINFO_TEST_FAST_HASHERS"] = "0"
    else:
        os.environ.setdefault("TEAMINFO_TEST_FAST_HASHERS", "1")
    if args.full_a11y:
        os.environ["TEAMINFO_E2E_FULL_A11Y"] = "1"

    import django
    from django.test import override_settings

    from tests.e2e import harness
    from tests.e2e.playwright_runner import close_persistent_runner

    django.setup()
    if os.environ.get("TEAMINFO_TEST_FAST_HASHERS") == "1":
        override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]).enable()
    harness.configure_sqlite_database_options()
    template_env = os.environ.get("TEAMINFO_E2E_TEMPLATE_DB", "").strip()
    if template_env and Path(template_env).is_file():
        harness.set_template_db_path(Path(template_env))

    try:
        normalized = [_normalize_target(t, repo_root, e2e_dir) for t in args.targets]
        return _run_unittest_targets(normalized, args=args, repo_root=repo_root, e2e_dir=e2e_dir)
    finally:
        try:
            close_persistent_runner()
        except Exception:
            pass
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass


def _run_parallel_workers(
    buckets: list[list[str]],
    *,
    args: argparse.Namespace,
    run_id: str,
    template_db_path: Path,
    static_dir: Path,
    orig_pw_cache: Path,
) -> int:
    non_empty = [(idx, bucket) for idx, bucket in enumerate(buckets) if bucket]
    if not non_empty:
        print("No test modules assigned to this shard/run.")
        return 0

    base_cmd = [sys.executable, str(Path(__file__).resolve()), "--_worker"]
    if args.verbose:
        base_cmd.append("-v")
    elif args.quiet:
        base_cmd.append("-q")
    if args.failfast:
        base_cmd.append("-f")
    if args.buffer:
        base_cmd.append("-b")
    for pat in args.patterns:
        base_cmd.extend(["-k", pat])
    if args.debug:
        base_cmd.append("--debug")
    if args.real_hashers:
        base_cmd.append("--real-hashers")
    if args.full_a11y:
        base_cmd.append("--full-a11y")

    print_lock = threading.Lock()
    tmp_root = Path(tempfile.gettempdir())

    def _exec_worker(w_idx: int, targets: list[str]) -> tuple[int, int, str]:
        worker_dir = tmp_root / f"teaminfo-e2e-{run_id}-w{w_idx}"
        worker_home = worker_dir / "home"
        worker_tmp = worker_dir / "tmp"
        worker_data = worker_dir / "data"
        (worker_data / "files").mkdir(parents=True, exist_ok=True)
        worker_home.mkdir(parents=True, exist_ok=True)
        worker_tmp.mkdir(parents=True, exist_ok=True)

        worker_template = worker_dir / "template.sqlite3"
        worker_db = worker_dir / "e2e.sqlite3"

        from tests.e2e import harness

        harness.copy_sqlite_db(template_db_path, worker_template)
        harness.copy_sqlite_db(template_db_path, worker_db)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(worker_home),
                "TMPDIR": str(worker_tmp),
                "TEMP": str(worker_tmp),
                "TMP": str(worker_tmp),
                "TEAMINFO_E2E_WORK_DIR": str(worker_dir),
                "TEAMINFO_E2E_TEMPLATE_DB": str(worker_template),
                "SQLITE_PATH": str(worker_db),
                "DATA_ROOT": str(worker_data),
                "STATIC_ROOT": str(static_dir),
            }
        )
        if orig_pw_cache.exists() and not env.get("PLAYWRIGHT_BROWSERS_PATH"):
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(orig_pw_cache)

        try:
            proc = subprocess.run(
                [*base_cmd, *targets],
                cwd=str(Path(__file__).resolve().parent.parent.parent),
                env=env,
                capture_output=True,
                text=True,
            )
            combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
            return w_idx, proc.returncode, combined
        finally:
            shutil.rmtree(worker_dir, ignore_errors=True)

    overall_rc = 0
    with ThreadPoolExecutor(max_workers=len(non_empty)) as pool:
        futures = {pool.submit(_exec_worker, idx, bucket): (idx, bucket) for idx, bucket in non_empty}
        for fut in as_completed(futures):
            w_idx, bucket = futures[fut]
            _, rc, output = fut.result()
            if rc != 0:
                overall_rc = 1
            with print_lock:
                status = "PASS" if rc == 0 else f"FAIL (rc={rc})"
                print(f"=== Worker w{w_idx} [{status}] ({len(bucket)} module(s): {', '.join(bucket)}) ===")
                if output:
                    print(output)
                sys.stdout.flush()

    return overall_rc


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.jobs < 1:
        parser.error("--jobs / -j must be >= 1")

    shard_spec: tuple[int, int] | None = None
    if args.shard is not None:
        try:
            shard_spec = parse_shard_spec(args.shard)
        except ValueError as exc:
            parser.error(str(exc))

    e2e_dir = Path(__file__).resolve().parent
    repo_root = e2e_dir.parent.parent

    if args._worker:
        return _run_worker_process(args, repo_root, e2e_dir)

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    if args.real_hashers:
        os.environ["TEAMINFO_TEST_FAST_HASHERS"] = "0"
    else:
        os.environ.setdefault("TEAMINFO_TEST_FAST_HASHERS", "1")

    if args.full_a11y:
        os.environ["TEAMINFO_E2E_FULL_A11Y"] = "1"

    orig_pw_cache = Path.home() / ".cache" / "ms-playwright"
    run_tmp = Path(tempfile.mkdtemp(prefix="teaminfo-e2e-"))
    run_id = run_tmp.name.removeprefix("teaminfo-e2e-") or secrets.token_hex(4)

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
        os.environ["TEAMINFO_E2E_WORK_DIR"] = str(run_tmp)

        import django
        from django.conf import settings
        from django.core.management import call_command
        from django.db import connections
        from django.test import override_settings

        from tests.e2e import harness

        django.setup()
        if os.environ.get("TEAMINFO_TEST_FAST_HASHERS") == "1":
            override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]).enable()

        call_command("migrate", "--noinput", verbosity=0)
        if not settings.DEBUG:
            call_command("collectstatic", "--noinput", verbosity=0)
            if (static_dir / "staticfiles.json").is_file():
                os.environ["TEAMINFO_E2E_SHARED_STATIC_ROOT"] = str(static_dir)

        connections.close_all()
        harness.copy_sqlite_db(sqlite_path, template_db_path)
        harness.set_template_db_path(template_db_path)

        if args.targets:
            selected_targets = [_normalize_target(t, repo_root, e2e_dir) for t in args.targets]
        else:
            selected_targets = discover_e2e_modules(e2e_dir, repo_root)

        if shard_spec is not None:
            shard_idx, shard_total = shard_spec
            shard_bins = pack_weighted_bins(selected_targets, shard_total, repo_root=repo_root)
            selected_targets = shard_bins[shard_idx - 1]
            if not selected_targets:
                print(f"Shard {shard_idx}/{shard_total} has 0 assigned targets; skipping.")
                return 0

        if args.jobs > 1 and len(selected_targets) > 1:
            worker_count = min(args.jobs, len(selected_targets))
            worker_bins = pack_weighted_bins(selected_targets, worker_count, repo_root=repo_root)
            return _run_parallel_workers(
                worker_bins,
                args=args,
                run_id=run_id,
                template_db_path=template_db_path,
                static_dir=static_dir,
                orig_pw_cache=orig_pw_cache,
            )

        return _run_unittest_targets(selected_targets, args=args, repo_root=repo_root, e2e_dir=e2e_dir)
    finally:
        try:
            from tests.e2e.playwright_runner import close_persistent_runner

            close_persistent_runner()
        except Exception:
            pass
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass
        shutil.rmtree(run_tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
