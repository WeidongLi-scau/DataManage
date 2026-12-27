from __future__ import annotations

import configparser
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from django.test import SimpleTestCase
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = REPO_ROOT / "scripts" / "backup.sh"


def _write_docker_stub(bin_dir: Path, *, running_services: tuple[str, ...] = ()) -> Path:
    docker_stub = bin_dir / "docker"
    running_payload = "\n".join(running_services)
    docker_stub.write_text(
        f"""#!{sys.executable}
import sys

args = sys.argv[1:]
if "ps" in args and "--services" in args:
    payload = {running_payload!r}
    if payload:
        sys.stdout.write(payload + "\\n")
    sys.exit(0)
if "pg_dump" in args:
    sys.stdout.buffer.write(b"PGDMP_DEPLOY_TEST_STUB")
    sys.exit(0)
sys.exit(0)
""",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)
    return docker_stub


def _clean_subprocess_env(bin_dir: Path) -> dict[str, str]:
    path_parts = [str(bin_dir)]
    for entry in os.environ.get("PATH", "").split(":"):
        if entry:
            path_parts.append(entry)
    return {
        "PATH": ":".join(path_parts),
        "HOME": "/tmp",
        "LC_ALL": "C",
    }


class BackupAutoDiscoveryTests(SimpleTestCase):
    def _prepare_workspace(
        self,
        root: Path,
        *,
        dotenv_text: str | None = None,
        dotenv_local_text: str | None = None,
        with_compose: bool = True,
        running_services: tuple[str, ...] = (),
    ) -> dict[str, Path]:
        pg_data = root / "pg-data"
        (pg_data / "files" / "objects" / "aa").mkdir(parents=True, exist_ok=True)
        (pg_data / "files" / "objects" / "aa" / "aa01").write_bytes(b"pg-blob")

        local_data = root / "local-data"
        (local_data / "files" / "objects" / "bb").mkdir(parents=True, exist_ok=True)
        (local_data / "files" / "objects" / "bb" / "bb01").write_bytes(b"sqlite-blob")

        sqlite_path = local_data / "teaminfo.sqlite3"
        if shutil.which("sqlite3"):
            subprocess.run(["sqlite3", str(sqlite_path), "CREATE TABLE t (id INTEGER PRIMARY KEY);"], check=True)
        else:
            conn = sqlite3.connect(sqlite_path)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

        if with_compose:
            (root / "compose.yaml").write_text(
                "services:\n  db:\n    image: postgres:18-alpine\n",
                encoding="utf-8",
            )

        if dotenv_text is not None:
            (root / ".env").write_text(dotenv_text, encoding="utf-8")
        if dotenv_local_text is not None:
            (root / ".env.local").write_text(dotenv_local_text, encoding="utf-8")

        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        _write_docker_stub(bin_dir, running_services=running_services)

        return {
            "pg_data": pg_data,
            "local_data": local_data,
            "sqlite_path": sqlite_path,
            "bin_dir": bin_dir,
            "backups": root / "backups",
        }

    def test_mode_auto_prefers_dotenv_with_db_engine_postgres_over_dotenv_local(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="teaminfo-backup-auto-pg-") as tmpdir:
            root = Path(tmpdir)
            pg_data = root / "pg-data"
            local_data = root / "local-data"
            paths = self._prepare_workspace(
                root,
                dotenv_text=(f"DB_ENGINE=postgres\nDATABASE_PASSWORD=test-pg-pass\nHOST_DATA_ROOT={pg_data}\n"),
                dotenv_local_text=(
                    f"DB_ENGINE=sqlite\nDATA_ROOT={local_data}\nSQLITE_PATH={local_data / 'teaminfo.sqlite3'}\n"
                ),
                running_services=(),
            )

            proc = subprocess.run(
                ["bash", str(BACKUP_SCRIPT), "--mode", "auto", "--dry-run", "--output-dir", str(paths["backups"])],
                cwd=str(root),
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[dry-run] mode=postgres", proc.stdout)
            self.assertIn(f"[dry-run] media_dir={pg_data}/files", proc.stdout)

    def test_mode_auto_prefers_dotenv_when_db_container_running_without_db_engine(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="teaminfo-backup-auto-ctr-") as tmpdir:
            root = Path(tmpdir)
            pg_data = root / "pg-data"
            local_data = root / "local-data"
            paths = self._prepare_workspace(
                root,
                dotenv_text=(f"DATABASE_PASSWORD=test-pg-pass\nHOST_DATA_ROOT={pg_data}\n"),
                dotenv_local_text=(
                    f"DB_ENGINE=sqlite\nDATA_ROOT={local_data}\nSQLITE_PATH={local_data / 'teaminfo.sqlite3'}\n"
                ),
                running_services=("db", "web", "redis"),
            )

            proc = subprocess.run(
                ["bash", str(BACKUP_SCRIPT), "--mode", "auto", "--output-dir", str(paths["backups"])],
                cwd=str(root),
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            archives = list(paths["backups"].glob("teaminfo-backup-postgres-*.tar.gz"))
            self.assertEqual(len(archives), 1, msg=proc.stdout)
            status_payload = json.loads((pg_data / "backup-status" / "status.json").read_text(encoding="utf-8"))
            self.assertTrue(status_payload["ok"])
            self.assertEqual(status_payload["mode"], "postgres")

    def test_mode_auto_falls_back_to_dotenv_local_when_no_postgres_signal(self):
        if not shutil.which("sqlite3"):
            self.skipTest("sqlite3 binary not installed")

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="teaminfo-backup-auto-sqlite-") as tmpdir:
            root = Path(tmpdir)
            pg_data = root / "pg-data"
            local_data = root / "local-data"
            paths = self._prepare_workspace(
                root,
                dotenv_text=(f"DATABASE_PASSWORD=test-pg-pass\nHOST_DATA_ROOT={pg_data}\n"),
                dotenv_local_text=(
                    f"DB_ENGINE=sqlite\nDATA_ROOT={local_data}\nSQLITE_PATH={local_data / 'teaminfo.sqlite3'}\n"
                ),
                running_services=("web",),
            )

            proc = subprocess.run(
                ["bash", str(BACKUP_SCRIPT), "--mode", "auto", "--dry-run", "--output-dir", str(paths["backups"])],
                cwd=str(root),
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[dry-run] mode=sqlite", proc.stdout)
            self.assertIn(f"[dry-run] sqlite_path={local_data / 'teaminfo.sqlite3'}", proc.stdout)

    def test_sqlite_backup_with_relative_data_root_includes_file_contents(self):
        if not shutil.which("sqlite3"):
            self.skipTest("sqlite3 binary not installed")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = self._prepare_workspace(
                root,
                dotenv_local_text="DB_ENGINE=sqlite\nDATA_ROOT=local-data\nSQLITE_PATH=local-data/teaminfo.sqlite3\n",
            )
            proc = subprocess.run(
                [
                    "bash",
                    str(BACKUP_SCRIPT),
                    "--mode",
                    "sqlite",
                    "--env-file",
                    ".env.local",
                    "--output-dir",
                    "./backups",
                ],
                cwd=root,
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            (archive,) = paths["backups"].glob("teaminfo-backup-sqlite-*.tar.gz")
            with tarfile.open(archive) as bundle:
                prefix = archive.name.removesuffix(".tar.gz")
                with bundle.extractfile(f"{prefix}/files/objects/bb/bb01") as blob:
                    self.assertEqual(blob.read(), b"sqlite-blob")

    def test_explicit_mode_sqlite_and_postgres_are_preserved(self):
        if not shutil.which("sqlite3"):
            self.skipTest("sqlite3 binary not installed")

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="teaminfo-backup-explicit-") as tmpdir:
            root = Path(tmpdir)
            pg_data = root / "pg-data"
            local_data = root / "local-data"
            paths = self._prepare_workspace(
                root,
                dotenv_text=(f"DB_ENGINE=postgres\nDATABASE_PASSWORD=test-pg-pass\nHOST_DATA_ROOT={pg_data}\n"),
                dotenv_local_text=(
                    f"DB_ENGINE=sqlite\nDATA_ROOT={local_data}\nSQLITE_PATH={local_data / 'teaminfo.sqlite3'}\n"
                ),
                running_services=("db",),
            )

            sqlite_proc = subprocess.run(
                ["bash", str(BACKUP_SCRIPT), "--mode", "sqlite", "--dry-run", "--output-dir", str(paths["backups"])],
                cwd=str(root),
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sqlite_proc.returncode, 0, msg=sqlite_proc.stderr)
            self.assertIn("[dry-run] mode=sqlite", sqlite_proc.stdout)
            self.assertIn(f"[dry-run] sqlite_path={local_data / 'teaminfo.sqlite3'}", sqlite_proc.stdout)

            pg_proc = subprocess.run(
                ["bash", str(BACKUP_SCRIPT), "--mode", "postgres", "--dry-run", "--output-dir", str(paths["backups"])],
                cwd=str(root),
                env=_clean_subprocess_env(paths["bin_dir"]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(pg_proc.returncode, 0, msg=pg_proc.stderr)
            self.assertIn("[dry-run] mode=postgres", pg_proc.stdout)
            self.assertIn(f"[dry-run] media_dir={pg_data}/files", pg_proc.stdout)


class DeploymentConfigContractTests(SimpleTestCase):
    def test_dockerfile_worker_cmd_matches_compose_queues(self):
        dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose_data = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
        expected_cmd = compose_data["services"]["worker"]["command"]
        self.assertEqual(
            expected_cmd,
            ["python", "manage.py", "rqworker", "search", "notifications", "default", "ocr"],
        )

        worker_section = dockerfile_text.split("FROM base AS worker", 1)[1]
        expected_cmd_line = 'CMD ["python", "manage.py", "rqworker", "search", "notifications", "default", "ocr"]'
        self.assertIn(expected_cmd_line, worker_section)

    def test_systemd_backup_service_directives_and_path_comments(self):
        service_path = REPO_ROOT / "deploy" / "monitoring" / "systemd" / "teaminfo-backup.service"
        service_text = service_path.read_text(encoding="utf-8")

        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(service_text)
        self.assertIn("Unit", parser)
        self.assertIn("Service", parser)
        self.assertIn("Install", parser)

        working_dir = parser["Service"]["WorkingDirectory"]
        self.assertTrue(working_dir.startswith("/"))
        self.assertNotIn("$", working_dir)
        self.assertIn("scripts/backup.sh", parser["Service"]["ExecStart"])

        comments = "\n".join(line for line in service_text.splitlines() if line.lstrip().startswith("#"))
        self.assertIn("/srv/teaminfo/app", comments)
        self.assertIn("WorkingDirectory=", comments)

    def test_deployment_docs_cover_maintenance_profile_queues_and_backup_paths(self):
        doc_text = (REPO_ROOT / "docs" / "technical" / "deployment.md").read_text(encoding="utf-8")
        self.assertIn("--profile maintenance", doc_text)
        self.assertIn("search notifications default ocr", doc_text)
        self.assertIn("/srv/teaminfo/app", doc_text)
        self.assertIn("cron", doc_text)
        self.assertIn("teaminfo-backup.service", doc_text)
