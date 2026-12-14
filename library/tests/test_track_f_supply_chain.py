import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from django.conf import settings
from django.test import SimpleTestCase
import yaml

REPO_ROOT = Path(settings.BASE_DIR)


def _parse_hash_locked_requirements(path: Path) -> tuple[list[str], list[tuple[str, str, list[str]]]]:
    """Return (include_lines, [(pkg_name, version, [sha256_hashes...])]) from a hash-locked req file."""
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    logical_lines: list[str] = []
    buf = ""
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if buf:
                logical_lines.append(buf)
                buf = ""
            continue
        if stripped.endswith("\\"):
            buf = f"{buf} {stripped[:-1].strip()}".strip()
        else:
            buf = f"{buf} {stripped}".strip()
            logical_lines.append(buf)
            buf = ""
    if buf:
        logical_lines.append(buf)

    includes: list[str] = []
    entries: list[tuple[str, str, list[str]]] = []
    for line in logical_lines:
        if line.startswith("-r ") or line.startswith("--requirement "):
            includes.append(line.split(None, 1)[1].strip())
            continue
        parts = line.split()
        spec = parts[0]
        if "==" not in spec:
            raise AssertionError(f"{path.name}: expected exact '==' pin, got {spec!r}")
        pkg_name, pkg_ver = spec.split("==", 1)
        hashes = []
        for token in parts[1:]:
            if not token.startswith("--hash=sha256:"):
                raise AssertionError(f"{path.name}: unexpected token {token!r} in {line!r}")
            digest = token.split(":", 1)[1]
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise AssertionError(f"{path.name}: invalid sha256 digest {digest!r} for {pkg_name}")
            hashes.append(digest)
        if not hashes:
            raise AssertionError(f"{path.name}: missing --hash=sha256:... for {pkg_name}")
        entries.append((pkg_name, pkg_ver, hashes))
    return includes, entries


class TrackFSupplyChainTests(SimpleTestCase):
    def test_vendor_manifest_and_readme_match_disk_sha256(self):
        vendor_dir = REPO_ROOT / "library" / "static" / "library" / "vendor"
        manifest_path = vendor_dir / "VENDOR_MANIFEST.json"
        readme_path = vendor_dir / "README.md"

        self.assertTrue(manifest_path.is_file(), "Missing VENDOR_MANIFEST.json")
        self.assertTrue(readme_path.is_file(), "Missing vendor README.md")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("schema_version"), 1)
        self.assertEqual(manifest.get("offline_policy"), "zero_external_cdn")
        packages = manifest.get("packages", {})
        self.assertEqual(packages.get("pdfjs-dist", {}).get("version"), "4.10.38")
        self.assertEqual(packages.get("mermaid", {}).get("version"), "11.17.2")
        self.assertEqual(packages.get("katex", {}).get("version"), "0.16.47")

        entries = manifest.get("files", [])
        self.assertEqual(manifest.get("file_count"), len(entries))
        self.assertGreaterEqual(len(entries), 175)

        disk_files = sorted(
            p.relative_to(REPO_ROOT).as_posix()
            for p in vendor_dir.rglob("*")
            if p.is_file() and p.name not in {"VENDOR_MANIFEST.json", "README.md"}
        )
        manifest_paths = [entry["path"] for entry in entries]
        self.assertEqual(len(manifest_paths), len(set(manifest_paths)))
        self.assertEqual(sorted(manifest_paths), disk_files)

        for entry in entries:
            for key in ("component", "role", "version", "license", "upstream", "origin", "size_bytes", "sha256"):
                self.assertIn(key, entry, f"Missing {key} in {entry}")
            file_path = REPO_ROOT / entry["path"]
            data = file_path.read_bytes()
            self.assertEqual(entry["size_bytes"], len(data), f"Size mismatch for {entry['path']}")
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(data).hexdigest(),
                f"SHA-256 mismatch for {entry['path']}",
            )

        readme_text = readme_path.read_text(encoding="utf-8")
        for needle in (
            "VENDOR_MANIFEST.json",
            "4.10.38",
            "11.17.2",
            "0.16.47",
            "Apache-2.0",
            "MIT",
            "teaminfo-pdf-viewer.mjs",
            "mermaid-frame.js",
            "katex-render.js",
        ):
            self.assertIn(needle, readme_text)

    def test_requirements_files_are_hash_locked_and_playwright_free(self):
        req_path = REPO_ROOT / "requirements.txt"
        req_dev_path = REPO_ROOT / "requirements-dev.txt"

        rt_includes, rt_entries = _parse_hash_locked_requirements(req_path)
        self.assertEqual(rt_includes, [])
        rt_map = {pkg.lower().replace("_", "-"): (ver, hashes) for pkg, ver, hashes in rt_entries}
        for required_rt in ("django", "gunicorn", "psycopg", "psycopg-binary", "django-rq", "redis", "cryptography"):
            self.assertIn(required_rt, rt_map)
        self.assertNotIn("playwright", rt_map)

        dev_includes, dev_entries = _parse_hash_locked_requirements(req_dev_path)
        self.assertIn("requirements.txt", dev_includes)
        dev_map = {pkg.lower().replace("_", "-"): (ver, hashes) for pkg, ver, hashes in dev_entries}
        for required_dev in ("ruff", "coverage", "pip-audit"):
            self.assertIn(required_dev, dev_map)
        self.assertNotIn("playwright", dev_map)
        self.assertNotIn("greenlet", dev_map)

    def test_dockerfile_digest_pinning_stage_split_and_dockerignore(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(
            dockerfile,
            r"FROM\s+python:3\.13-slim-bookworm@sha256:[0-9a-f]{64}\s+AS\s+base",
        )
        self.assertIn("--require-hashes", dockerfile)

        sections = re.split(r"(?=^FROM\s+)", dockerfile, flags=re.MULTILINE)
        base_sec = next(s for s in sections if "AS base" in s)
        worker_sec = next(s for s in sections if "AS worker" in s)

        for web_runtime_pkg in ("7zip", "libarchive-tools", "fonts-noto-cjk"):
            self.assertIn(web_runtime_pkg, base_sec)
        for worker_only_pkg in (
            "poppler-utils",
            "tesseract-ocr",
            "tesseract-ocr-chi-sim",
            "tesseract-ocr-eng",
            "libreoffice-writer",
            "libreoffice-impress",
            "libreoffice-calc",
        ):
            self.assertNotIn(worker_only_pkg, base_sec)
            self.assertIn(worker_only_pkg, worker_sec)

        dockerignore_lines = {
            line.strip()
            for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for expected in ("tests", "library/tests", ".coverage*", "*.sqlite3"):
            self.assertIn(expected, dockerignore_lines)

    def test_ci_workflow_pins_shas_digests_playwright_and_pr_dr_gates(self):
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_doc = yaml.safe_load(ci_text)
        jobs = ci_doc["jobs"]

        sha_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
        for job_name, job in jobs.items():
            for step in job.get("steps", []):
                uses = step.get("uses")
                if uses:
                    self.assertRegex(uses, sha_re, f"Unpinned GitHub Action in {job_name}: {uses}")

        services = jobs["postgres-topology-integration"]["services"]
        for svc_name in ("postgres", "redis", "meilisearch"):
            self.assertRegex(
                services[svc_name]["image"],
                r"@sha256:[0-9a-f]{64}$",
                f"CI service {svc_name} image must be digest-pinned",
            )

        lint_runs = "\n".join(str(s.get("run", "")) for s in jobs["lint-and-checks"]["steps"])
        self.assertIn("pip install --require-hashes -r requirements-dev.txt", lint_runs)
        self.assertIn("pip-audit", lint_runs)
        self.assertIn("teaminfo-pdf-viewer.mjs", lint_runs)
        self.assertIn("katex-render.js", lint_runs)
        self.assertIn("mermaid-frame.js", lint_runs)
        self.assertIn("--profile", lint_runs)
        self.assertIn("resources/templates/list", lint_runs)
        self.assertIn("prompts/list", lint_runs)

        unit_runs = "\n".join(str(s.get("run", "")) for s in jobs["unit-tests"]["steps"])
        self.assertIn("pip install --require-hashes -r requirements-dev.txt", unit_runs)
        self.assertIn("--fail-under=85", unit_runs)

        e2e_runs = "\n".join(str(s.get("run", "")) for s in jobs["e2e-tests"]["steps"])
        self.assertIn("pip install --require-hashes -r requirements-dev.txt", e2e_runs)
        self.assertRegex(e2e_runs, r"playwright@\d+\.\d+\.\d+")

        pg_runs = "\n".join(str(s.get("run", "")) for s in jobs["postgres-topology-integration"]["steps"])
        for suite in (
            "test_c0_regressions",
            "test_c1_ui_ux",
            "test_c2_ocr_previews_exports",
            "test_c3_workflows_search",
            "test_c4_security_ops_chunked",
            "test_pdf_pages_ocr_search_viewer",
            "test_b1_parity_and_friction",
            "test_b2_roles_knowledge_workflows",
            "test_r6_challenger_reliability",
            "test_r6_challenger_security",
            "test_agent_",
            "test_track_",
        ):
            self.assertIn(suite, pg_runs)

        self.assertIn("scripts/backup.sh --mode postgres", pg_runs)
        self.assertIn("ci_pg_restore_test", pg_runs)

    def test_backup_sh_direct_postgres_mode_and_restore_check_roundtrip(self):
        backup_script = REPO_ROOT / "scripts" / "backup.sh"
        restore_check_script = REPO_ROOT / "scripts" / "restore-check.sh"

        syntax = subprocess.run(["bash", "-n", str(backup_script)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        with tempfile.TemporaryDirectory(prefix="teaminfo-f1-pg-") as tmpdir:
            root = Path(tmpdir)
            data_root = root / "data"
            (data_root / "files" / "objects" / "ab").mkdir(parents=True)
            (data_root / "files" / "objects" / "ab" / "ab1234").write_bytes(b"pg-direct-blob")
            out_dir = root / "backups"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pg_log = root / "pg_commands.log"

            pg_dump_stub = bin_dir / "pg_dump"
            pg_dump_stub.write_text(
                f"""#!{sys.executable}
import os, sys
with open({str(pg_log)!r}, "a", encoding="utf-8") as fh:
    fh.write("pg_dump " + " ".join(sys.argv[1:]) + " PGPASSWORD=" + os.environ.get("PGPASSWORD", "") + "\\n")
sys.stdout.buffer.write(b"PGDMP_DIRECT_STUB")
""",
                encoding="utf-8",
            )
            pg_dump_stub.chmod(0o755)

            pg_restore_stub = bin_dir / "pg_restore"
            pg_restore_stub.write_text(
                f"""#!{sys.executable}
import sys
with open({str(pg_log)!r}, "a", encoding="utf-8") as fh:
    fh.write("pg_restore " + " ".join(sys.argv[1:]) + "\\n")
if "--list" in sys.argv[1:]:
    sys.stdout.write("1; 100 TABLE public django_migrations teaminfo\\n")
""",
                encoding="utf-8",
            )
            pg_restore_stub.chmod(0o755)

            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "DATABASE_HOST": "127.0.0.1",
                "DATABASE_PORT": "5432",
                "DATABASE_NAME": "teaminfo_ci",
                "DATABASE_USER": "teaminfo_u",
                "DATABASE_PASSWORD": "direct-pg-password",
            }
            dry = subprocess.run(
                ["bash", str(backup_script), "--mode", "postgres", "--data-root", str(data_root), "--dry-run"],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("pg_direct=1 host=127.0.0.1 port=5432 db=teaminfo_ci user=teaminfo_u", dry.stdout)

            run_bk = subprocess.run(
                [
                    "bash",
                    str(backup_script),
                    "--mode",
                    "postgres",
                    "--pg-direct",
                    "--data-root",
                    str(data_root),
                    "--output-dir",
                    str(out_dir),
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(run_bk.returncode, 0, run_bk.stderr)
            archive = next(out_dir.glob("teaminfo-backup-postgres-*.tar.gz"))
            log_text = pg_log.read_text(encoding="utf-8")
            self.assertIn("pg_dump -h 127.0.0.1 -p 5432 -U teaminfo_u -d teaminfo_ci -Fc", log_text)
            self.assertIn("PGPASSWORD=direct-pg-password", log_text)

            run_rc = subprocess.run(
                ["bash", str(restore_check_script), "--archive", str(archive)],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(run_rc.returncode, 0, run_rc.stderr)
            self.assertIn("Restore check PASSED", run_rc.stdout)
