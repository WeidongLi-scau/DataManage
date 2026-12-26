#!/usr/bin/env python3
"""Isolated 5,200+ record scale benchmark for TeamInfo.

Creates an ephemeral `/tmp/teaminfo-bench-*` workspace (SQLite WAL, DATA_ROOT,
STATIC_ROOT, DJANGO_DEBUG=0, MEILI_ENABLED=0, DEV_SYNC_FILE_PROCESSING=1),
seeds 5,200+ materials + folders + users + journals + audit logs, and measures:
  1. SQL query counts via Django CaptureQueriesContext
  2. Warm HTTP P50/P95 latencies & HTML payload sizes against a local WSGI server
  3. Static asset raw & gzip byte sizes under library/static/
  4. Headless Chromium Core Web Vitals (TTFB, FCP, LCP, CLS, INP, DCL, Load)

Never touches /data/TeamInfo/data/ or /data/TeamInfo/.local-data/.
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
import gzip
import hashlib
from html.parser import HTMLParser
import importlib.util
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SQL_QUERY_BUDGETS: dict[str, int] = {
    "home_staff": 20,
    "home_search_staff": 20,
    "home_member": 20,
    "recycle_bin": 18,
    "manage_users": 15,
    "manage_journals": 15,
    "manage_audit": 15,
    "workspace_starred": 15,
    "workspace_recent": 15,
    "system_status": 20,
    "publications": 20,
    "material_detail": 22,
    "folder_browse": 22,
    "quick_search": 10,
    "api_materials": 15,
    "api_workspace_recent": 15,
    "upload_batch_detail": 15,
    "upload_batch_status": 15,
    "home_date_filter": 20,
    "home_year_filter": 20,
    "publications_year_filter": 20,
    "workbench": 18,
    "agenda": 16,
    "review_dispatch": 18,
    "dashboard": 22,
    "dashboard_overdue": 10,
    "dashboard_unchecked": 10,
    "dashboard_recheck": 16,
    "plan": 12,
    "plan_responsibilities": 14,
    "timeline": 12,
    "targets": 10,
    "report": 16,
    "portfolio": 16,
    "research_home": 12,
    "research_record": 36,
    "research_quality": 18,
    "research_evidence": 18,
    "home_passages": 16,
    "publications_stats": 12,
    "publications_compile": 10,
    "collections": 12,
    "suggested_metadata_queue": 12,
    "projects": 10,
    "project_files": 14,
    "project_files_filtered": 14,
    "notifications": 12,
    "manage_tags": 10,
    "manage_groups": 14,
    "api_search_passages": 10,
    "api_stats_research": 12,
}

_EXTRACT_SQL_RE = re.compile(r"(?<![A-Z0-9_])EXTRACT\(")
_CAST_DATE_SQL_RE = re.compile(r"CAST\([^)]+AS\s+DATE\)")


class _CsrfParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.csrf_token: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("name") == "csrfmiddlewaretoken" and attr_map.get("value"):
            self.csrf_token = attr_map["value"]


class _ThreadedWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietWSGIRequestHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _StaticRootMiddleware:
    """Serve `/static/*` from `STATIC_ROOT` when `DJANGO_DEBUG=0`."""

    def __init__(self, app: Any, static_root: Path | str, static_url: str = "/static/") -> None:
        self.app = app
        self.static_root = Path(static_root).resolve()
        self.static_url = static_url if static_url.startswith("/") else f"/{static_url}"

    def __call__(self, environ: dict[str, Any], start_response: Any) -> Any:
        path_info = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if method in {"GET", "HEAD"} and path_info.startswith(self.static_url):
            rel = path_info[len(self.static_url) :].lstrip("/")
            if not rel:
                return self._not_found(start_response)
            candidate = (self.static_root / rel).resolve()
            if not candidate.is_relative_to(self.static_root) or not candidate.is_file():
                return self._not_found(start_response)
            content_type, _ = mimetypes.guess_type(str(candidate))
            ctype = content_type or "application/octet-stream"
            data = candidate.read_bytes()
            headers = [
                ("Content-Type", ctype),
                ("Content-Length", str(len(data))),
                ("X-Content-Type-Options", "nosniff"),
            ]
            start_response("200 OK", headers)
            return [b""] if method == "HEAD" else [data]
        return self.app(environ, start_response)

    @staticmethod
    def _not_found(start_response: Any) -> list[bytes]:
        body = b"Not Found"
        start_response(
            "404 Not Found",
            [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))],
        )
        return [body]


def _create_postgres_scratch_db() -> dict[str, str]:
    """Create an isolated PostgreSQL scratch database for benchmark runs."""
    import psycopg
    from psycopg import sql

    pg_user = os.environ.get("DATABASE_USER") or os.environ.get("PGUSER") or "teaminfo"
    pg_password = os.environ.get("DATABASE_PASSWORD") or os.environ.get("PGPASSWORD") or ""
    pg_host = os.environ.get("DATABASE_HOST") or os.environ.get("PGHOST") or "127.0.0.1"
    pg_port = os.environ.get("DATABASE_PORT") or os.environ.get("PGPORT") or "5432"
    maint_db = os.environ.get("DATABASE_NAME") or os.environ.get("PGDATABASE") or "postgres"
    scratch_db = f"teaminfo_bench_{secrets.token_hex(6)}"

    conn_kwargs: dict[str, Any] = {
        "dbname": maint_db,
        "user": pg_user,
        "password": pg_password,
        "host": pg_host,
        "port": pg_port,
        "autocommit": True,
    }
    try:
        conn = psycopg.connect(**conn_kwargs)
    except Exception:
        if maint_db != "postgres":
            conn_kwargs["dbname"] = "postgres"
            maint_db = "postgres"
            conn = psycopg.connect(**conn_kwargs)
        else:
            raise
    with conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch_db)))
    return {
        "db_name": scratch_db,
        "maint_db": maint_db,
        "user": pg_user,
        "password": pg_password,
        "host": pg_host,
        "port": pg_port,
    }


def _drop_postgres_scratch_db(pg_info: dict[str, str] | None) -> None:
    """Drop the isolated PostgreSQL scratch database created for a benchmark run."""
    if not pg_info or not pg_info.get("db_name"):
        return
    import psycopg
    from psycopg import sql

    with psycopg.connect(
        dbname=pg_info.get("maint_db", "postgres"),
        user=pg_info.get("user", "teaminfo"),
        password=pg_info.get("password", ""),
        host=pg_info.get("host", "127.0.0.1"),
        port=pg_info.get("port", "5432"),
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(pg_info["db_name"])))


def setup_isolated_env(
    db_engine: str = "sqlite",
    pg_scratch_out: dict[str, str] | None = None,
) -> Path:
    """Create isolated `/tmp/teaminfo-bench-*` workspace and initialize Django."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="teaminfo-bench-"))
    pg_info: dict[str, str] | None = None
    try:
        data_dir = tmp_dir / "data"
        (data_dir / "files").mkdir(parents=True, exist_ok=True)
        static_dir = tmp_dir / "staticfiles"
        static_dir.mkdir(parents=True, exist_ok=True)
        db_path = tmp_dir / "bench.sqlite3"

        os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
        if db_engine == "postgres":
            pg_info = _create_postgres_scratch_db()
            if pg_scratch_out is not None:
                pg_scratch_out.update(pg_info)
            os.environ["DB_ENGINE"] = "postgres"
            os.environ["DATABASE_NAME"] = pg_info["db_name"]
            os.environ["DATABASE_USER"] = pg_info["user"]
            os.environ["DATABASE_PASSWORD"] = pg_info["password"]
            os.environ["DATABASE_HOST"] = pg_info["host"]
            os.environ["DATABASE_PORT"] = pg_info["port"]
        else:
            os.environ["DB_ENGINE"] = "sqlite"
            os.environ["SQLITE_PATH"] = str(db_path)
        os.environ["DATA_ROOT"] = str(data_dir)
        os.environ["STATIC_ROOT"] = str(static_dir)
        os.environ["DJANGO_DEBUG"] = "0"
        os.environ["DJANGO_SECRET_KEY"] = secrets.token_urlsafe(64)
        os.environ["DJANGO_ALLOWED_HOSTS"] = "127.0.0.1,localhost,testserver"
        os.environ["CSRF_TRUSTED_ORIGINS"] = ""
        os.environ["ENABLE_HTTPS"] = "0"
        os.environ["MEILI_ENABLED"] = "0"
        os.environ["DEV_SYNC_FILE_PROCESSING"] = "1"
        os.environ["REDIS_URL"] = "redis://127.0.0.1:0/0"
        os.environ["CACHE_BACKEND"] = "locmem"
        os.environ["DJANGO_LOG_LEVEL"] = "WARNING"
        os.environ["AGENT_API_RATE_LIMIT"] = "10000"

        import django
        from django.conf import settings
        from django.core.management import call_command

        django.setup()
        if db_engine == "postgres" and pg_info is not None:
            settings.DATABASES["default"]["NAME"] = pg_info["db_name"]

        call_command("migrate", "--noinput", verbosity=0)
        call_command("collectstatic", "--noinput", verbosity=0)
        return tmp_dir
    except Exception:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass
        try:
            _drop_postgres_scratch_db(pg_info)
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def _write_blob_files(media_root: Path, count: int = 20) -> list[dict[str, Any]]:
    specs = [
        (".pdf", "application/pdf", b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"),
        (".txt", "text/plain; charset=utf-8", b"TeamInfo benchmark research text sample.\n"),
        (
            ".png",
            "image/png",
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde",
        ),
        (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK\x03\x04bench-docx"),
    ]
    blobs: list[dict[str, Any]] = []
    for idx in range(count):
        ext, ctype, base_bytes = specs[idx % len(specs)]
        payload = base_bytes + f"\n# bench-blob-{idx:03d}\n".encode()
        sha = hashlib.sha256(payload).hexdigest()
        rel_path = f"objects/{sha[:2]}/{sha}"
        target = media_root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        blobs.append(
            {
                "ext": ext,
                "content_type": ctype,
                "sha256": sha,
                "rel_path": rel_path,
                "size": len(payload),
            }
        )
    return blobs


def _build_realistic_academic_text(idx: int, target_kb: int) -> str:
    """Generate deterministic multi-paragraph UTF-8 academic text of ~N KB."""
    target_bytes = max(1, int(target_kb)) * 1024
    if idx % 7 == 0:
        lead = (
            f"Study {idx:04d}: Tactile sensor calibration benchmark across viscoelastic elastomers "
            f"(±0.5 μm repeatability, α = 0.021 N/mm², β = 1.48, 22.5 ℃).\n\n"
        )
    else:
        lead = (
            f"Document {idx:04d}: Multi-modal laboratory measurement log and archival protocol "
            f"(resolution ±1.2 μm, baseline drift α = 0.015, ambient 21.8 ℃).\n\n"
        )
    paragraphs = [
        (
            "Section 1 — Experimental Methodology: High-density piezoresistive transducer arrays were mounted "
            "on an optically flat granite reference stage and excited with sinusoidal indentation waveforms "
            "ranging from 0.5 Hz to 40 Hz. Synchronized force-torque measurements and time-stamped telemetry "
            "streams were archived under immutable SHA-256 checksums for reproducible cross-lab validation."
        ),
        (
            "Section 2 — Signal Conditioning & Drift Compensation: Raw differential bridge voltages passed "
            "through a fourth-order Bessel low-pass filter (cutoff 120 Hz) before 24-bit sigma-delta "
            "quantization. Thermal hysteresis compensation reduced zero-load baseline drift by 63.4% over "
            "continuous eight-hour endurance cycles across batches A through D."
        ),
        (
            "Section 3 — Statistical Evaluation & Archival Notes: Variance-stabilized regression models "
            "confirmed linear sensitivity across the 0.05–18.0 N operating envelope (R² = 0.996, n = 480). "
            "校准记录与实验参数摘要均已随原始数据一并归档，便于团队成员快速检索与复现。"
        ),
    ]
    chunks: list[str] = [lead]
    total_bytes = len(lead.encode("utf-8"))
    para_idx = idx % len(paragraphs)
    while total_bytes < target_bytes:
        block = f"[Batch-{idx:04d}.{para_idx}] {paragraphs[para_idx % len(paragraphs)]}\n\n"
        chunks.append(block)
        total_bytes += len(block.encode("utf-8"))
        para_idx += 1
    return "".join(chunks)


def _seed_planning_data(groups, members, total_tasks, now):
    """Keep half the tasks in the measured project and spread the rest over the portfolio."""
    from django.utils import timezone

    from library.models import Material, ProjectMilestone, ProjectTarget, ProjectTask

    today = timezone.localdate(now)
    start = today - timedelta(days=14)
    statuses = ProjectTask.Status
    cycle = (statuses.DONE, statuses.DOING, statuses.TODO, statuses.TODO)
    milestones = []
    tasks = []
    targets = []
    dependencies = []
    per_group, remainder = divmod(total_tasks // 2, len(groups) - 1)
    for index, group in enumerate(groups):
        count = total_tasks - total_tasks // 2 if index == 0 else per_group + int(index <= remainder)
        roster = members[group.pk]
        targets.extend(
            ProjectTarget(group=group, year=today.year, category=category, quantity=12)
            for category in (Material.RecordType.PUBLICATION, Material.RecordType.PATENT)
        )
        for i in range(count):
            if i % 40 == 0:
                milestones.append(
                    ProjectMilestone(
                        group=group,
                        title=f"阶段验收 {i // 40 + 1}",
                        status=statuses.DOING,
                        start_date=start,
                        deadline=today + timedelta(days=21),
                    )
                )
            status = cycle[i % len(cycle)]
            # Chain a completed, a running and a blocked task, then leave one ready to start.
            if i % len(cycle) in (1, 2):
                dependencies.append((len(tasks), len(tasks) - 1))
            tasks.append(
                ProjectTask(
                    group=group,
                    milestone=milestones[-1],
                    title=f"实验任务 {i + 1}",
                    assignee_id=roster[i % len(roster)],
                    start_date=start,
                    deadline=today + timedelta(days=i % 28 - 7),
                    priority=1 + i % 3,
                    status=status,
                    completed_at=now if status == statuses.DONE else None,
                )
            )
    ProjectTarget.objects.bulk_create(targets)
    ProjectMilestone.objects.bulk_create(milestones)
    ProjectTask.objects.bulk_create(tasks, batch_size=500)
    through = ProjectTask.dependencies.through
    through.objects.bulk_create(
        [
            through(from_projecttask_id=tasks[child].pk, to_projecttask_id=tasks[parent].pk)
            for child, parent in dependencies
        ],
        batch_size=500,
    )
    return {
        "project_milestones": len(milestones),
        "project_tasks": len(tasks),
        "task_dependencies": len(dependencies),
        "project_targets": len(targets),
    }


def seed_benchmark_data(
    scale: int = 5200,
    realistic_text_kb: int = 0,
    stored_files_count: int | None = None,
) -> dict[str, Any]:
    """Seed realistic multi-group scale dataset with 5,200+ materials by default."""
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.contrib.auth.hashers import make_password
    from django.db import connection, transaction
    from django.utils import timezone

    from library.models import (
        ArchiveGroup,
        AuditLog,
        Folder,
        GroupMembership,
        Journal,
        Material,
        MaterialAnnotation,
        MaterialCategory,
        MaterialCollection,
        MaterialRelation,
        MaterialTextChunk,
        MaterialVersion,
        Notification,
        PersonalAccessToken,
        PublicationMetadata,
        RecentMaterialAccess,
        StarredMaterial,
        StoredFile,
        Tag,
        UploadBatch,
        UploadBatchItem,
        UserAccountState,
    )

    t0 = time.perf_counter()
    user_model = get_user_model()
    password = "BenchPassword!2026"
    pw_hash = make_password(password)
    now = timezone.now()

    # Scale allocation (at scale=5200: 3700 regular + 1000 publications + 500 deleted = 5200)
    total_materials = max(100, int(scale))
    deleted_count = max(20, round(total_materials * (500 / 5200)))
    pub_count = max(20, round(total_materials * (1000 / 5200)))
    regular_count = total_materials - deleted_count - pub_count
    if regular_count < 20:
        regular_count = 20
        total_materials = regular_count + pub_count + deleted_count

    with transaction.atomic():
        # 1. Users (300 total)
        staff_user = user_model.objects.create(
            username="bench_staff",
            email="bench_staff@example.org",
            password=pw_hash,
            first_name="Bench",
            last_name="Staff",
            is_staff=True,
            is_active=True,
        )
        member_user = user_model.objects.create(
            username="bench_member",
            email="bench_member@example.org",
            password=pw_hash,
            first_name="Bench",
            last_name="Member",
            is_staff=False,
            is_active=True,
        )
        extra_users = [
            user_model(
                username=f"bench_user_{idx:03d}",
                email=f"bench_user_{idx:03d}@example.org",
                password=pw_hash,
                first_name="研究员",
                last_name=f"{idx:03d}",
                is_staff=False,
                is_active=(idx % 25 != 0),
            )
            for idx in range(1, 299)
        ]
        user_model.objects.bulk_create(extra_users, batch_size=500)
        all_users = [staff_user, member_user, *list(user_model.objects.filter(username__startswith="bench_user_"))]
        UserAccountState.objects.bulk_create(
            [UserAccountState(user=u, must_change_password=False) for u in all_users],
            batch_size=500,
        )

        # 2. ArchiveGroups (1 public + 11 private = 12)
        groups: list[ArchiveGroup] = [
            ArchiveGroup(
                name="Public Research Commons",
                description="Benchmark public archive group",
                is_public=True,
                is_active=True,
            )
        ]
        for idx in range(1, 12):
            groups.append(
                ArchiveGroup(
                    name=f"Research Lab {idx:02d}",
                    description=f"Private benchmark lab group {idx:02d}",
                    is_public=False,
                    is_active=True,
                )
            )
        ArchiveGroup.objects.bulk_create(groups)
        groups = list(ArchiveGroup.objects.order_by("id"))
        member_through = ArchiveGroup.members.through
        manager_through = ArchiveGroup.managers.through
        member_links = []
        manager_links = []
        for g_idx, grp in enumerate(groups):
            member_links.append(member_through(archivegroup_id=grp.id, user_id=staff_user.id))
            manager_links.append(manager_through(archivegroup_id=grp.id, user_id=staff_user.id))
            if g_idx == 0 or g_idx <= 6:
                member_links.append(member_through(archivegroup_id=grp.id, user_id=member_user.id))
            for u_offset in range(10):
                u = all_users[2 + ((g_idx * 17 + u_offset) % (len(all_users) - 2))]
                member_links.append(member_through(archivegroup_id=grp.id, user_id=u.id))
        member_through.objects.bulk_create(member_links, ignore_conflicts=True, batch_size=500)
        manager_through.objects.bulk_create(manager_links, ignore_conflicts=True, batch_size=500)
        manager_pairs = {(row.archivegroup_id, row.user_id) for row in manager_links}
        membership_rows = [
            GroupMembership(group_id=gid, user_id=uid, role=GroupMembership.Role.MANAGER)
            for gid, uid in sorted(manager_pairs)
        ] + [
            GroupMembership(group_id=gid, user_id=uid, role=GroupMembership.Role.CONTRIBUTOR)
            for gid, uid in sorted({(row.archivegroup_id, row.user_id) for row in member_links} - manager_pairs)
        ]
        GroupMembership.objects.bulk_create(membership_rows, ignore_conflicts=True, batch_size=500)

        active_users = {user.pk for user in all_users if user.is_active}
        rosters = {group.pk: [] for group in groups}
        for link in member_links:
            if link.user_id in active_users:
                rosters[link.archivegroup_id].append(link.user_id)
        planning_counts = _seed_planning_data(groups, rosters, total_materials, now)

        # 3. Categories (15), Journals (300), Collections (20)
        categories = MaterialCategory.objects.bulk_create(
            [MaterialCategory(name=f"Benchmark Category {idx:02d}") for idx in range(1, 16)]
        )
        journals = Journal.objects.bulk_create(
            [
                Journal(
                    name=f"Journal of Tactile Systems {idx:03d}",
                    normalized_name=f"journal of tactile systems {idx:03d}",
                    abbreviation=f"JTS-{idx:03d}",
                    is_active=True,
                )
                for idx in range(1, 301)
            ],
            batch_size=300,
        )
        collections = MaterialCollection.objects.bulk_create(
            [
                MaterialCollection(
                    name=f"Special Collection {idx:02d}",
                    description="Benchmark collection",
                    created_by=staff_user,
                    is_active=True,
                )
                for idx in range(1, 21)
            ]
        )
        coll_group_through = MaterialCollection.groups.through
        coll_group_through.objects.bulk_create(
            [
                coll_group_through(materialcollection_id=c.id, archivegroup_id=groups[idx % len(groups)].id)
                for idx, c in enumerate(collections)
            ],
            batch_size=200,
        )

        # 4. Folders (200 active nested depth 1-3 + 20 soft-deleted)
        depth1_folders = Folder.objects.bulk_create(
            [
                Folder(
                    group=groups[idx % len(groups)],
                    parent=None,
                    name=f"Root-Folder-{idx:03d}",
                    normalized_name=f"root-folder-{idx:03d}",
                    created_by=staff_user,
                )
                for idx in range(48)
            ]
        )
        depth2_folders = Folder.objects.bulk_create(
            [
                Folder(
                    group=depth1_folders[idx % len(depth1_folders)].group,
                    parent=depth1_folders[idx % len(depth1_folders)],
                    name=f"Sub-Folder-{idx:03d}",
                    normalized_name=f"sub-folder-{idx:03d}",
                    created_by=staff_user,
                )
                for idx in range(80)
            ]
        )
        depth3_folders = Folder.objects.bulk_create(
            [
                Folder(
                    group=depth2_folders[idx % len(depth2_folders)].group,
                    parent=depth2_folders[idx % len(depth2_folders)],
                    name=f"Leaf-Folder-{idx:03d}",
                    normalized_name=f"leaf-folder-{idx:03d}",
                    created_by=staff_user,
                )
                for idx in range(72)
            ]
        )
        active_folders = [*depth1_folders, *depth2_folders, *depth3_folders]
        deleted_folders = Folder.objects.bulk_create(
            [
                Folder(
                    group=groups[idx % len(groups)],
                    parent=None,
                    name=f"Deleted-Folder-{idx:02d}",
                    normalized_name=f"deleted-folder-{idx:02d}",
                    created_by=staff_user,
                    deleted_at=now - timedelta(days=idx % 10),
                    deletion_batch=uuid.uuid4(),
                )
                for idx in range(20)
            ]
        )

        # 5. StoredFiles (diverse blobs across objects/<2>/ directories)
        target_stored_files = (
            max(1, int(stored_files_count))
            if stored_files_count is not None
            else (200 if scale >= 500 else max(4, min(200, int(scale))))
        )
        media_root = Path(settings.MEDIA_ROOT)
        blob_specs = _write_blob_files(media_root, count=target_stored_files)
        stored_files = StoredFile.objects.bulk_create(
            [
                StoredFile(
                    sha256=spec["sha256"],
                    file=spec["rel_path"],
                    file_size=spec["size"],
                    content_type=spec["content_type"],
                )
                for spec in blob_specs
            ]
        )

        # 6. Materials (regular + publication + soft-deleted)
        materials: list[Material] = []
        base_date = date(2025, 1, 15)
        for idx in range(total_materials):
            if idx < regular_count:
                record_type = Material.RecordType.MATERIAL
                is_deleted = False
                title = f"Tactile Sensing Experiment {idx:04d}" if idx % 7 == 0 else f"Lab Dataset & Report {idx:04d}"
            elif idx < regular_count + pub_count:
                record_type = Material.RecordType.PUBLICATION
                is_deleted = False
                title = (
                    f"Tactile Perception Journal Article {idx:04d}"
                    if idx % 5 == 0
                    else f"Robotics Research Paper {idx:04d}"
                )
            else:
                record_type = Material.RecordType.MATERIAL
                is_deleted = True
                title = f"Archived Draft Material {idx:04d}"

            folder = active_folders[idx % len(active_folders)] if idx % 10 != 0 else None
            uploader = staff_user if idx % 3 == 0 else (member_user if idx % 3 == 1 else all_users[2 + (idx % 50)])
            lifecycle_status = Material.LifecycleStatus.DRAFT
            assigned_reviewer = None
            due_date = None
            if not is_deleted and record_type == Material.RecordType.MATERIAL and idx in (10, 11, 12, 13):
                lifecycle_status = Material.LifecycleStatus.IN_REVIEW
                assigned_reviewer = staff_user if idx in (10, 11) else None
                # Item 12 is shared with the public project. Exercise a nonempty overdue page.
                due_date = timezone.localdate() + timedelta(days=-1 if idx == 12 else 3)
            materials.append(
                Material(
                    title=title,
                    folder=folder,
                    description=f"Benchmark record {idx} for scale evaluation.",
                    category=categories[idx % len(categories)],
                    tags="tactile,benchmark" if idx % 7 == 0 else f"topic-{idx % 12},archive",
                    record_type=record_type,
                    lifecycle_status=lifecycle_status,
                    assigned_reviewer=assigned_reviewer,
                    due_date=due_date,
                    document_date=base_date - timedelta(days=idx % 900),
                    uploaded_by=uploader,
                    deleted_at=(now - timedelta(hours=(idx % 72) + 1)) if is_deleted else None,
                    deleted_by=staff_user if is_deleted else None,
                )
            )
        Material.objects.bulk_create(materials, batch_size=500)
        materials = list(Material.objects.order_by("id"))

        # 7. MaterialVersions
        versions: list[MaterialVersion] = []
        sugg_pub_seen = 0
        for idx, mat in enumerate(materials):
            spec = blob_specs[idx % len(blob_specs)]
            sf = stored_files[idx % len(stored_files)]
            if realistic_text_kb > 0:
                extracted = _build_realistic_academic_text(idx, realistic_text_kb)
            else:
                extracted = (
                    f"tactile sensor calibration benchmark paper {idx}"
                    if idx % 7 == 0
                    else f"extracted document body {idx}"
                )
            suggested_meta: dict[str, Any] = {}
            if mat.deleted_at is None and mat.record_type == Material.RecordType.PUBLICATION and sugg_pub_seen < 12:
                if sugg_pub_seen < 8:
                    suggested_meta = {
                        "title": mat.title,
                        "doi": f"10.1000/sugg.{idx:04d}",
                        "year": 2024,
                        "source": "pdf",
                    }
                else:
                    suggested_meta = {
                        "title": mat.title,
                        "doi": f"10.1000/sugg.{idx:04d}",
                        "queue_dismissed": True,
                        "source": "pdf",
                    }
                sugg_pub_seen += 1
            versions.append(
                MaterialVersion(
                    material=mat,
                    version_number=1,
                    original_file=spec["rel_path"],
                    stored_file=sf,
                    original_name=f"material_{idx:04d}{spec['ext']}",
                    extension=spec["ext"],
                    content_type=spec["content_type"],
                    file_size=spec["size"],
                    sha256=spec["sha256"],
                    extracted_text=extracted,
                    suggested_metadata=suggested_meta,
                    status=MaterialVersion.Status.READY,
                    created_by=mat.uploaded_by,
                )
            )
        MaterialVersion.objects.bulk_create(versions, batch_size=500)
        versions = list(MaterialVersion.objects.order_by("id"))

        for mat, ver in zip(materials, versions, strict=True):
            mat.current_version = ver
        Material.objects.bulk_update(materials, ["current_version"], batch_size=500)

        from library.services.search import chunk_search_tokens, iter_text_chunks

        chunk_rows: list[MaterialTextChunk] = []
        if realistic_text_kb > 0:
            for ver in versions:
                for seq, piece in iter_text_chunks(ver.extracted_text):
                    chunk_rows.append(
                        MaterialTextChunk(
                            version_id=ver.id,
                            seq=seq,
                            content=piece,
                            search_tokens=chunk_search_tokens(piece),
                        )
                    )
        else:
            sample_chunk_versions = [
                ver for i, ver in enumerate(versions) if materials[i].deleted_at is None and i % 7 == 0
            ][:40]
            for ver in sample_chunk_versions:
                for seq, piece in iter_text_chunks(ver.extracted_text):
                    chunk_rows.append(
                        MaterialTextChunk(
                            version_id=ver.id,
                            seq=seq,
                            page_number=1,
                            content=piece,
                            search_tokens=chunk_search_tokens(piece),
                        )
                    )
        if chunk_rows:
            MaterialTextChunk.objects.bulk_create(chunk_rows, batch_size=500)

        # 8. Material.groups & Material.collections M2M
        mat_grp_through = Material.groups.through
        mat_grp_rows = []
        for idx, mat in enumerate(materials):
            primary_group = mat.folder.group_id if mat.folder_id else groups[idx % len(groups)].id
            mat_grp_rows.append(mat_grp_through(material_id=mat.id, archivegroup_id=primary_group))
            if idx % 4 == 0:
                mat_grp_rows.append(mat_grp_through(material_id=mat.id, archivegroup_id=groups[0].id))
        mat_grp_through.objects.bulk_create(mat_grp_rows, ignore_conflicts=True, batch_size=1000)

        mat_coll_through = Material.collections.through
        mat_coll_rows = [
            mat_coll_through(material_id=mat.id, collection_id=collections[idx % len(collections)].id)
            for idx, mat in enumerate(materials)
            if idx % 3 == 0
        ]
        mat_coll_through.objects.bulk_create(mat_coll_rows, ignore_conflicts=True, batch_size=1000)

        # 9. PublicationMetadata for publication materials
        pub_materials = [m for m in materials if m.record_type == Material.RecordType.PUBLICATION]
        pub_rows: list[PublicationMetadata] = []
        for idx, mat in enumerate(pub_materials):
            journal = journals[idx % len(journals)]
            year = 2018 + (idx % 9)
            month = 1 + (idx % 12)
            pub_rows.append(
                PublicationMetadata(
                    material=mat,
                    bibtex_raw=(
                        f"@article{{bench{idx:04d},\n"
                        f"  title={{{mat.title}}},\n"
                        f"  author={{Zhang, Wei and Li, Ming}},\n"
                        f"  journal={{{journal.name}}},\n"
                        f"  year={{{year}}},\n"
                        f"  volume={{{10 + (idx % 20)}}},\n"
                        f"  pages={{1--12}},\n"
                        f"  doi={{10.1000/bench.{idx:04d}}}\n"
                        f"}}"
                    ),
                    authors="Zhang, Wei; Li, Ming",
                    publication_date=date(year, month, 1),
                    publication_year=year,
                    publication_month=month,
                    journal=journal,
                    journal_name=journal.name,
                    volume=str(10 + (idx % 20)),
                    issue=str(1 + (idx % 4)),
                    pages="1-12",
                    doi="" if (mat.deleted_at is None and idx < 8) else f"10.1000/bench.{idx:04d}",
                    url=f"https://example.org/papers/{idx:04d}",
                )
            )
        PublicationMetadata.objects.bulk_create(pub_rows, batch_size=500)

        # 10. AuditLog (2,000 rows)
        audit_actions = [
            "auth.login",
            "material.upload",
            "material.download",
            "material.update",
            "material.soft_delete",
        ]
        AuditLog.objects.bulk_create(
            [
                AuditLog(
                    actor=staff_user if idx % 2 == 0 else member_user,
                    action=audit_actions[idx % len(audit_actions)],
                    object_type="Material",
                    object_id=str(materials[idx % len(materials)].id),
                    details={"bench": True, "seq": idx},
                    created_at=now - timedelta(minutes=idx),
                )
                for idx in range(2000)
            ],
            batch_size=500,
        )

        # 11. StarredMaterial (~40 rows), RecentMaterialAccess (~50 rows), sample annotations/relations & PAT
        active_materials = [m for m in materials if m.deleted_at is None]
        active_folder_materials = [m for m in active_materials if m.folder_id is not None]
        sample_material = next(
            (
                m
                for m in active_folder_materials
                if m.current_version_id is not None and m.current_version.extension == ".txt"
            ),
            active_folder_materials[0] if active_folder_materials else active_materials[0],
        )
        sample_folder = sample_material.folder or active_folders[0]
        sample_group_id = sample_folder.group_id
        sample_folder_id = sample_folder.id
        sample_material_id = sample_material.id

        MaterialAnnotation.objects.bulk_create(
            [
                MaterialAnnotation(
                    material=sample_material,
                    version=sample_material.current_version,
                    version_number=(
                        sample_material.current_version.version_number if sample_material.current_version else 1
                    ),
                    author=staff_user,
                    body="Benchmark annotation 1: verify calibration repeatability.",
                ),
                MaterialAnnotation(
                    material=sample_material,
                    version=sample_material.current_version,
                    version_number=(
                        sample_material.current_version.version_number if sample_material.current_version else 1
                    ),
                    author=staff_user,
                    body="Benchmark annotation 2: cross-check hysteresis baseline.",
                ),
            ]
        )
        rel_targets = [m for m in active_materials if m.id != sample_material_id][:2]
        if len(rel_targets) >= 2:
            MaterialRelation.objects.bulk_create(
                [
                    MaterialRelation(
                        from_material=sample_material,
                        to_material=rel_targets[0],
                        relation_type=MaterialRelation.RelationType.PAPER_DATASET,
                        created_by=staff_user,
                    ),
                    MaterialRelation(
                        from_material=sample_material,
                        to_material=rel_targets[1],
                        relation_type=MaterialRelation.RelationType.PAPER_CODE,
                        created_by=staff_user,
                    ),
                ]
            )

        _, bench_pat = PersonalAccessToken.create_token(
            user=staff_user,
            name="bench_pat",
            scopes=["read"],
        )

        StarredMaterial.objects.bulk_create(
            [StarredMaterial(user=staff_user, material=mat) for mat in active_materials[:40]],
            ignore_conflicts=True,
            batch_size=100,
        )
        RecentMaterialAccess.objects.bulk_create(
            [
                RecentMaterialAccess(
                    user=staff_user if idx % 2 == 0 else member_user,
                    material=mat,
                    accessed_at=now - timedelta(minutes=idx),
                )
                for idx, mat in enumerate(active_materials[:50])
            ],
            ignore_conflicts=True,
            batch_size=100,
        )

        # 12. UploadBatch (20 items)
        bench_batch = UploadBatch.objects.create(
            created_by=staff_user,
            title="Benchmark Upload Batch",
        )
        UploadBatchItem.objects.bulk_create(
            [
                UploadBatchItem(
                    batch=bench_batch,
                    material=mat,
                    original_name=(
                        mat.current_version.original_name if mat.current_version_id else f"batch_item_{idx:02d}.txt"
                    ),
                    status=MaterialVersion.Status.READY,
                )
                for idx, mat in enumerate(active_materials[:20])
            ],
            batch_size=100,
        )

        # 13. Tags (65 rows) + M2M links & Notifications (30 rows)
        tag_objs = Tag.objects.bulk_create(
            [Tag(name=f"bench-tag-{idx:02d}", slug=f"bench-tag-{idx:02d}") for idx in range(1, 66)]
        )
        tag_through = Material.tag_items.through
        tag_through.objects.bulk_create(
            [
                tag_through(material_id=mat.id, tag_id=tag_objs[idx % len(tag_objs)].id)
                for idx, mat in enumerate(active_materials[:130])
            ],
            ignore_conflicts=True,
            batch_size=500,
        )
        Notification.objects.bulk_create(
            [
                Notification(
                    recipient=staff_user if idx < 25 else member_user,
                    actor=member_user if idx < 25 else staff_user,
                    group=groups[idx % len(groups)],
                    material=active_materials[idx % len(active_materials)],
                    kind=Notification.Kind.MENTION if idx % 2 == 0 else Notification.Kind.REVIEW_ASSIGNED,
                    title=f"Benchmark notification {idx:02d}",
                    body=f"Benchmark notification body {idx:02d}",
                    is_read=(idx % 3 != 0),
                )
                for idx in range(30)
            ],
            batch_size=100,
        )

    if connection.vendor == "postgresql":
        with connection.cursor() as cur:
            cur.execute("ANALYZE;")

    seed_elapsed_s = time.perf_counter() - t0
    return {
        "staff_username": "bench_staff",
        "member_username": "bench_member",
        "password": password,
        "bench_pat": bench_pat,
        "sample_material_id": sample_material_id,
        "sample_group_id": sample_group_id,
        "dashboard_group_id": groups[0].pk,
        "sample_folder_id": sample_folder_id,
        "sample_batch_id": bench_batch.pk,
        "seed_elapsed_s": round(seed_elapsed_s, 3),
        "counts": {
            "materials_total": Material.objects.count(),
            "materials_active": Material.objects.filter(deleted_at__isnull=True).count(),
            "materials_regular_active": Material.objects.filter(
                deleted_at__isnull=True, record_type=Material.RecordType.MATERIAL
            ).count(),
            "publications_active": PublicationMetadata.objects.filter(material__deleted_at__isnull=True).count(),
            "materials_deleted": Material.objects.filter(deleted_at__isnull=False).count(),
            "folders_active": Folder.objects.filter(deleted_at__isnull=True).count(),
            "folders_deleted": len(deleted_folders),
            "groups": ArchiveGroup.objects.count(),
            **planning_counts,
            "users": user_model.objects.count(),
            "journals": Journal.objects.count(),
            "categories": MaterialCategory.objects.count(),
            "collections": MaterialCollection.objects.count(),
            "stored_files": StoredFile.objects.count(),
            "text_chunks": MaterialTextChunk.objects.count(),
            "audit_logs": AuditLog.objects.count(),
            "upload_batches": UploadBatch.objects.count(),
            "upload_batch_items": UploadBatchItem.objects.count(),
        },
    }


def check_sql_hygiene(label: str, path: str, captured_queries: list[dict[str, Any]]) -> list[str]:
    """Assert no full extracted_text SELECT leaks and no non-SARGable date/year SQL."""
    violations: list[str] = []
    for q in captured_queries:
        sql = str(q.get("sql") or "")
        upper = sql.upper()
        stripped_upper = upper.lstrip()
        if stripped_upper.startswith("SELECT"):
            select_clause = re.split(r"\bFROM\b", stripped_upper, maxsplit=1)[0]
            if "EXTRACTED_TEXT" in select_clause and "SUBSTR(" not in select_clause and "LENGTH(" not in select_clause:
                violations.append(
                    f"Route '{label}' ({path}) selected full extracted_text without SUBSTR/LENGTH: {sql[:240]}"
                )
        if _EXTRACT_SQL_RE.search(upper):
            violations.append(f"Route '{label}' ({path}) emitted non-SARGable EXTRACT(...): {sql[:240]}")
        if _CAST_DATE_SQL_RE.search(upper):
            violations.append(f"Route '{label}' ({path}) emitted non-SARGable CAST(... AS DATE): {sql[:240]}")
        if "DJANGO_DATE_TRUNC" in upper or "DJANGO_DATETIME_CAST_DATE" in upper:
            violations.append(f"Route '{label}' ({path}) emitted non-SARGable django_date_trunc/cast_date: {sql[:240]}")
    return violations


def _planning_routes(group_id: int) -> list[tuple[str, str]]:
    plan = f"/projects/{group_id}/plan/"
    return [
        ("plan", plan),
        ("plan_responsibilities", f"{plan}?view=responsibilities&scope=all"),
        ("dashboard_unchecked", f"/projects/dashboard/?project={group_id}&queue=unchecked"),
        ("project_files", f"/projects/{group_id}/files/list/"),
        ("project_files_filtered", f"/projects/{group_id}/files/list/?sort=-file_size&lock=unlocked"),
        ("dashboard_recheck", f"/projects/dashboard/?project={group_id}&queue=recheck"),
        ("timeline", f"{plan}?view=timeline"),
        ("targets", f"{plan}?view=targets"),
        ("report", f"/projects/{group_id}/report/"),
        ("portfolio", "/projects/portfolio/"),
    ]


def measure_sql_queries(
    seed_info: dict[str, Any],
    *,
    hygiene_violations_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Measure SQL query count and DB time per target route via CaptureQueriesContext."""
    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext

    user_model = get_user_model()
    staff_user = user_model.objects.get(username=seed_info["staff_username"])
    member_user = user_model.objects.get(username=seed_info["member_username"])

    pat_headers = {"Authorization": f"Bearer {seed_info['bench_pat']}"}
    dashboard = f"/projects/dashboard/?project={seed_info['dashboard_group_id']}"
    routes: list[tuple[str, str, Any, dict[str, str] | None]] = [
        ("home_staff", "/", staff_user, None),
        ("home_search_staff", "/?q=tactile", staff_user, None),
        ("home_date_filter", "/?after=2024-01-01&before=2024-12-31", staff_user, None),
        ("home_year_filter", "/?year=2023", staff_user, None),
        ("home_member", "/", member_user, None),
        ("recycle_bin", "/recycle-bin/", staff_user, None),
        ("manage_users", "/manage/users/", staff_user, None),
        ("manage_journals", "/manage/journals/", staff_user, None),
        ("manage_audit", "/manage/audit/", staff_user, None),
        ("workspace_starred", "/workspace/starred/", staff_user, None),
        ("workspace_recent", "/workspace/recent/", staff_user, None),
        ("system_status", "/system/", staff_user, None),
        ("publications", "/publications/", staff_user, None),
        ("publications_year_filter", "/publications/?year=2023", staff_user, None),
        ("upload_batch_detail", f"/batches/{seed_info['sample_batch_id']}/", staff_user, None),
        ("upload_batch_status", f"/batches/{seed_info['sample_batch_id']}/status/", staff_user, None),
        ("material_detail", f"/materials/{seed_info['sample_material_id']}/", staff_user, None),
        (
            "folder_browse",
            f"/projects/{seed_info['sample_group_id']}/files/{seed_info['sample_folder_id']}/",
            staff_user,
            None,
        ),
        ("quick_search", "/workspace/quick-search/?q=tactile", staff_user, None),
        ("api_materials", "/api/v1/materials/?q=tactile", None, pat_headers),
        ("api_workspace_recent", "/api/v1/workspace/recent/", None, pat_headers),
        ("workbench", "/workbench/", staff_user, None),
        ("agenda", "/workbench/agenda/", staff_user, None),
        ("review_dispatch", "/workbench/dispatch/", staff_user, None),
        ("dashboard", dashboard, staff_user, None),
        ("dashboard_overdue", f"{dashboard}&queue=overdue", staff_user, None),
        *((label, path, staff_user, None) for label, path in _planning_routes(seed_info["dashboard_group_id"])),
        ("research_home", "/research/", staff_user, None),
        ("research_record", f"/research/materials/{seed_info['sample_material_id']}/", staff_user, None),
        ("research_quality", "/research/quality/", staff_user, None),
        ("research_evidence", "/research/evidence/?question=tactile", staff_user, None),
        ("home_passages", "/?view=passages&q=tactile", staff_user, None),
        ("publications_stats", "/publications/stats/", staff_user, None),
        ("publications_compile", "/publications/compile/", staff_user, None),
        ("collections", "/collections/", staff_user, None),
        ("suggested_metadata_queue", "/materials/suggested-metadata/", staff_user, None),
        ("projects", "/projects/", staff_user, None),
        ("notifications", "/notifications/", staff_user, None),
        ("manage_tags", "/manage/tags/", staff_user, None),
        ("manage_groups", "/manage/groups/", staff_user, None),
        ("api_search_passages", "/api/v1/search/passages/?q=tactile", None, pat_headers),
        ("api_stats_research", "/api/v1/stats/research/", None, pat_headers),
    ]

    results: list[dict[str, Any]] = []
    for label, path, user, req_headers in routes:
        client = Client()
        if user is not None:
            client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(path, headers=req_headers) if req_headers else client.get(path)
        if resp.status_code != 200:
            raise RuntimeError(f"SQL benchmark route {path} ({label}) returned status {resp.status_code}")
        if hygiene_violations_out is not None:
            hygiene_violations_out.extend(check_sql_hygiene(label, path, ctx.captured_queries))
        sql_ms = sum(float(q.get("time") or 0.0) * 1000.0 for q in ctx.captured_queries)
        results.append(
            {
                "label": label,
                "path": path,
                "role": "pat" if user is None else ("staff" if user.is_staff else "member"),
                "sql_count": len(ctx),
                "sql_time_ms": round(sql_ms, 2),
                "html_bytes": len(resp.content),
            }
        )
    return results


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_vals[low]
    frac = rank - low
    return sorted_vals[low] * (1.0 - frac) + sorted_vals[high] * frac


class _BenchServer:
    def __init__(self) -> None:
        from django.conf import settings
        from django.core.wsgi import get_wsgi_application

        wsgi_app = _StaticRootMiddleware(get_wsgi_application(), settings.STATIC_ROOT, settings.STATIC_URL)
        self.httpd = _ThreadedWSGIServer(("127.0.0.1", 0), _QuietWSGIRequestHandler)
        self.httpd.set_app(wsgi_app)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> _BenchServer:
        self.thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5.0)


def _login_requests_session(base_url: str, username: str, password: str) -> requests.Session:
    session = requests.Session()
    login_url = f"{base_url}/login/"
    r1 = session.get(login_url, timeout=15)
    r1.raise_for_status()
    parser = _CsrfParser()
    parser.feed(r1.text)
    if not parser.csrf_token:
        raise RuntimeError("Failed to parse CSRF token on /login/")
    r2 = session.post(
        login_url,
        data={
            "csrfmiddlewaretoken": parser.csrf_token,
            "username": username,
            "password": password,
        },
        headers={"Referer": login_url},
        timeout=15,
    )
    r2.raise_for_status()
    if "/login/" in r2.url or "/password/change/" in r2.url:
        raise RuntimeError(f"Login redirect unexpected for {username}: {r2.url}")
    return session


def measure_http_latencies(base_url: str, seed_info: dict[str, Any], runs: int) -> list[dict[str, Any]]:
    """Measure warm HTTP P50/P95 response latencies and payload sizes."""
    staff_sess = _login_requests_session(base_url, seed_info["staff_username"], seed_info["password"])
    member_sess = _login_requests_session(base_url, seed_info["member_username"], seed_info["password"])
    api_sess = requests.Session()
    api_sess.headers.update({"Authorization": f"Bearer {seed_info['bench_pat']}"})
    dashboard = f"/projects/dashboard/?project={seed_info['dashboard_group_id']}"

    targets = [
        ("home_staff", "/", staff_sess),
        ("home_search_staff", "/?q=tactile", staff_sess),
        ("home_date_filter", "/?after=2024-01-01&before=2024-12-31", staff_sess),
        ("home_year_filter", "/?year=2023", staff_sess),
        ("home_member", "/", member_sess),
        ("recycle_bin", "/recycle-bin/", staff_sess),
        ("manage_users", "/manage/users/", staff_sess),
        ("manage_journals", "/manage/journals/", staff_sess),
        ("manage_audit", "/manage/audit/", staff_sess),
        ("workspace_starred", "/workspace/starred/", staff_sess),
        ("workspace_recent", "/workspace/recent/", staff_sess),
        ("system_status", "/system/", staff_sess),
        ("publications", "/publications/", staff_sess),
        ("publications_year_filter", "/publications/?year=2023", staff_sess),
        ("upload_batch_detail", f"/batches/{seed_info['sample_batch_id']}/", staff_sess),
        ("upload_batch_status", f"/batches/{seed_info['sample_batch_id']}/status/", staff_sess),
        ("material_detail", f"/materials/{seed_info['sample_material_id']}/", staff_sess),
        (
            "folder_browse",
            f"/projects/{seed_info['sample_group_id']}/files/{seed_info['sample_folder_id']}/",
            staff_sess,
        ),
        ("quick_search", "/workspace/quick-search/?q=tactile", staff_sess),
        ("api_materials", "/api/v1/materials/?q=tactile", api_sess),
        ("api_workspace_recent", "/api/v1/workspace/recent/", api_sess),
        ("workbench", "/workbench/", staff_sess),
        ("agenda", "/workbench/agenda/", staff_sess),
        ("review_dispatch", "/workbench/dispatch/", staff_sess),
        ("dashboard", dashboard, staff_sess),
        ("dashboard_overdue", f"{dashboard}&queue=overdue", staff_sess),
        *((label, path, staff_sess) for label, path in _planning_routes(seed_info["dashboard_group_id"])),
        ("research_home", "/research/", staff_sess),
        ("research_record", f"/research/materials/{seed_info['sample_material_id']}/", staff_sess),
        ("research_quality", "/research/quality/", staff_sess),
        ("research_evidence", "/research/evidence/?question=tactile", staff_sess),
        ("home_passages", "/?view=passages&q=tactile", staff_sess),
        ("publications_stats", "/publications/stats/", staff_sess),
        ("publications_compile", "/publications/compile/", staff_sess),
        ("collections", "/collections/", staff_sess),
        ("suggested_metadata_queue", "/materials/suggested-metadata/", staff_sess),
        ("projects", "/projects/", staff_sess),
        ("notifications", "/notifications/", staff_sess),
        ("manage_tags", "/manage/tags/", staff_sess),
        ("manage_groups", "/manage/groups/", staff_sess),
        ("api_search_passages", "/api/v1/search/passages/?q=tactile", api_sess),
        ("api_stats_research", "/api/v1/stats/research/", api_sess),
    ]

    results: list[dict[str, Any]] = []
    try:
        for label, path, sess in targets:
            url = f"{base_url}{path}"
            for _ in range(2):
                warm = sess.get(url, timeout=30)
                if warm.status_code != 200 or "/login/" in warm.url:
                    raise RuntimeError(f"Warmup failed on {path}: {warm.status_code} {warm.url}")

            samples_ms: list[float] = []
            html_bytes = 0
            for _ in range(runs):
                t0 = time.perf_counter()
                resp = sess.get(url, timeout=30)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code != 200 or "/login/" in resp.url:
                    raise RuntimeError(f"Request failed on {path}: {resp.status_code} {resp.url}")
                samples_ms.append(elapsed_ms)
                html_bytes = len(resp.content)

            samples_sorted = sorted(samples_ms)
            results.append(
                {
                    "label": label,
                    "path": path,
                    "runs": runs,
                    "p50_ms": round(statistics.median(samples_sorted), 2),
                    "p95_ms": round(_percentile(samples_sorted, 95.0), 2),
                    "min_ms": round(samples_sorted[0], 2),
                    "max_ms": round(samples_sorted[-1], 2),
                    "html_bytes": html_bytes,
                }
            )
    finally:
        staff_sess.close()
        member_sess.close()
        api_sess.close()
    return results


def measure_static_assets() -> dict[str, Any]:
    """Measure raw and gzip (level 6) byte sizes under `library/static/`."""
    static_dir = REPO_ROOT / "library" / "static"
    files = sorted(
        (p for p in static_dir.rglob("*") if p.is_file()), key=lambda p: p.relative_to(static_dir).as_posix()
    )
    entries: list[dict[str, Any]] = []
    total_raw = 0
    total_gzip = 0
    for path in files:
        raw = path.read_bytes()
        gz = gzip.compress(raw, compresslevel=6)
        rel = path.relative_to(static_dir).as_posix()
        entries.append({"path": rel, "raw_bytes": len(raw), "gzip_bytes": len(gz)})
        total_raw += len(raw)
        total_gzip += len(gz)
    return {
        "file_count": len(entries),
        "total_raw_bytes": total_raw,
        "total_gzip_bytes": total_gzip,
        "files": entries,
    }


def _detect_playwright_backend() -> dict[str, Any]:
    py_available = importlib.util.find_spec("playwright") is not None
    node_bin = shutil.which("node")
    node_pw_dir = Path("/tmp/teaminfo-ui-tools/node_modules/playwright")
    cache_dir = Path.home() / ".cache" / "ms-playwright"
    executable_path: str | None = None
    if cache_dir.exists():
        for pattern in (
            "chromium-*/chrome-linux64/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        ):
            matches = sorted(cache_dir.glob(pattern))
            if matches and matches[0].is_file():
                executable_path = str(matches[0])
                break
    return {
        "python_playwright": py_available,
        "node_bin": node_bin,
        "node_playwright_dir": str(node_pw_dir) if node_pw_dir.is_dir() else None,
        "executable_path": executable_path,
    }


_CWV_INIT_SCRIPT = r"""
(() => {
  window.__teaminfoCwv = {
    fcpMs: null,
    lcpMs: null,
    cls: 0,
    inpMs: null,
  };
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (entry.name === 'first-contentful-paint' && window.__teaminfoCwv.fcpMs === null) {
          window.__teaminfoCwv.fcpMs = entry.startTime;
        }
      }
    }).observe({ type: 'paint', buffered: true });
  } catch (_) {}
  try {
    new PerformanceObserver((list) => {
      const entries = list.getEntries();
      if (entries.length > 0) {
        window.__teaminfoCwv.lcpMs = entries[entries.length - 1].startTime;
      }
    }).observe({ type: 'largest-contentful-paint', buffered: true });
  } catch (_) {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) {
          window.__teaminfoCwv.cls += entry.value;
        }
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch (_) {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (entry.duration !== undefined) {
          if (window.__teaminfoCwv.inpMs === null || entry.duration > window.__teaminfoCwv.inpMs) {
            window.__teaminfoCwv.inpMs = entry.duration;
          }
        }
      }
    }).observe({ type: 'event', buffered: true, durationThreshold: 0 });
  } catch (_) {}
})();
"""

_NODE_CWV_DRIVER = r"""
const payload = JSON.parse(process.env.TEAMINFO_BENCH_CWV_PAYLOAD || "{}");
const { chromium } = require(payload.nodePlaywrightDir);

(async () => {
  const launchOpts = { headless: true };
  if (payload.executablePath) {
    launchOpts.executablePath = payload.executablePath;
  }
  const browser = await chromium.launch(launchOpts);
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await context.addInitScript(payload.initScript);
    const page = await context.newPage();

    await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
    await page.fill('input[name="username"]', payload.username);
    await page.fill('input[name="password"]', payload.password);
    await Promise.all([
      page.waitForNavigation({ waitUntil: "networkidle" }),
      page.click('button[type="submit"]'),
    ]);

    const rows = [];
    for (const route of payload.routes) {
      await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
      await page.waitForTimeout(100);
      const clickTarget = (await page.locator("main h1").count()) > 0 ? "main h1" : "body";
      await page.click(clickTarget).catch(() => {});
      await page.waitForTimeout(150);

      const metrics = await page.evaluate(() => {
        const nav = performance.getEntriesByType("navigation")[0];
        const cwv = window.__teaminfoCwv || {};
        const round2 = (v) => (typeof v === "number" && Number.isFinite(v) ? Math.round(v * 100) / 100 : null);
        const round4 = (v) => (typeof v === "number" && Number.isFinite(v) ? Math.round(v * 10000) / 10000 : null);
        return {
          ttfb_ms: nav ? round2(nav.responseStart - nav.requestStart) : null,
          fcp_ms: round2(cwv.fcpMs),
          lcp_ms: round2(cwv.lcpMs),
          cls: round4(cwv.cls),
          inp_ms: round2(cwv.inpMs),
          dom_content_loaded_ms: nav ? round2(nav.domContentLoadedEventEnd) : null,
          load_ms: nav ? round2(nav.loadEventEnd) : null,
        };
      });
      rows.push({ path: route, ...metrics });
    }
    process.stdout.write(JSON.stringify({ status: "ok", rows }));
  } finally {
    await browser.close().catch(() => {});
  }
})().catch((err) => {
  process.stdout.write(JSON.stringify({ status: "error", error: String(err && (err.stack || err)) }));
  process.exitCode = 1;
});
"""


def measure_playwright_cwv(base_url: str, seed_info: dict[str, Any]) -> dict[str, Any]:
    """Measure Core Web Vitals via Python Playwright or Node Playwright fallback."""
    routes = [
        "/",
        "/recycle-bin/",
        "/manage/users/",
        "/manage/journals/",
        "/manage/audit/",
        "/workspace/starred/",
        "/workspace/recent/",
        "/system/",
        "/publications/",
        f"/materials/{seed_info['sample_material_id']}/",
        f"/projects/{seed_info['sample_group_id']}/files/{seed_info['sample_folder_id']}/",
    ]
    backend = _detect_playwright_backend()

    if backend["python_playwright"]:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {"headless": True}
            if backend["executable_path"]:
                launch_kwargs["executable_path"] = backend["executable_path"]
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                context.add_init_script(_CWV_INIT_SCRIPT)
                page = context.new_page()
                page.goto(f"{base_url}/login/", wait_until="networkidle")
                page.fill('input[name="username"]', seed_info["staff_username"])
                page.fill('input[name="password"]', seed_info["password"])
                with page.expect_navigation(wait_until="networkidle"):
                    page.click('button[type="submit"]')

                rows: list[dict[str, Any]] = []
                for route in routes:
                    page.goto(f"{base_url}{route}", wait_until="networkidle")
                    page.wait_for_timeout(100)
                    target = "main h1" if page.locator("main h1").count() > 0 else "body"
                    page.click(target)
                    page.wait_for_timeout(150)
                    metrics = page.evaluate(
                        """() => {
                          const nav = performance.getEntriesByType("navigation")[0];
                          const cwv = window.__teaminfoCwv || {};
                          const r2 = (v) => (typeof v === "number" && Number.isFinite(v) ? Math.round(v * 100) / 100 : null);
                          const r4 = (v) => (typeof v === "number" && Number.isFinite(v) ? Math.round(v * 10000) / 10000 : null);
                          return {
                            ttfb_ms: nav ? r2(nav.responseStart - nav.requestStart) : null,
                            fcp_ms: r2(cwv.fcpMs),
                            lcp_ms: r2(cwv.lcpMs),
                            cls: r4(cwv.cls),
                            inp_ms: r2(cwv.inpMs),
                            dom_content_loaded_ms: nav ? r2(nav.domContentLoadedEventEnd) : null,
                            load_ms: nav ? r2(nav.loadEventEnd) : null,
                          };
                        }"""
                    )
                    rows.append({"path": route, **metrics})
                return {
                    "driver": "python-playwright",
                    "inp_duration_threshold_ms": 0,
                    "rows": rows,
                }
            finally:
                browser.close()

    if backend["node_bin"] and backend["node_playwright_dir"]:
        env = os.environ.copy()
        env["TEAMINFO_BENCH_CWV_PAYLOAD"] = json.dumps(
            {
                "baseUrl": base_url,
                "username": seed_info["staff_username"],
                "password": seed_info["password"],
                "routes": routes,
                "initScript": _CWV_INIT_SCRIPT,
                "nodePlaywrightDir": backend["node_playwright_dir"],
                "executablePath": backend["executable_path"],
            }
        )
        proc = subprocess.run(
            [backend["node_bin"], "-"],
            input=_NODE_CWV_DRIVER,
            env=env,
            text=True,
            capture_output=True,
            timeout=180,
        )
        stdout = proc.stdout.strip()
        if proc.returncode != 0 or not stdout:
            raise RuntimeError(f"Node Playwright CWV failed (rc={proc.returncode}): {stdout}\n{proc.stderr}")
        parsed = json.loads(stdout.splitlines()[-1])
        if parsed.get("status") != "ok":
            raise RuntimeError(f"Node Playwright CWV error: {parsed.get('error')}")
        return {
            "driver": "node-playwright",
            "inp_duration_threshold_ms": 0,
            "rows": parsed["rows"],
        }

    return {"driver": "unavailable", "inp_duration_threshold_ms": 0, "rows": []}


def format_markdown_report(report: dict[str, Any]) -> str:
    """Format benchmark report as clean Markdown tables."""
    lines: list[str] = []
    counts = report["seed"]["counts"]
    lines.append("## Scale Dataset Summary")
    lines.append(
        f"- Seed time: `{report['seed']['seed_elapsed_s']}s` | "
        f"Total Materials: `{counts['materials_total']}` "
        f"(Active regular: `{counts['materials_regular_active']}`, "
        f"Active publications: `{counts['publications_active']}`, "
        f"Soft-deleted: `{counts['materials_deleted']}`) | "
        f"Folders: `{counts['folders_active']}` active / `{counts['folders_deleted']}` deleted | "
        f"Users: `{counts['users']}` | Journals: `{counts['journals']}` | "
        f"Groups: `{counts['groups']}` | StoredFiles: `{counts['stored_files']}` | "
        f"AuditLogs: `{counts['audit_logs']}`"
    )
    lines.append("")

    lines.append("## SQL Query Counts (CaptureQueriesContext)")
    lines.append("| Label | Route | Role | SQL Count | SQL Time (ms) | HTML Bytes |")
    lines.append("|---|---|---|---:|---:|---:|")
    for row in report["sql"]:
        lines.append(
            f"| {row['label']} | `{row['path']}` | {row['role']} | {row['sql_count']} | "
            f"{row['sql_time_ms']:.2f} | {row['html_bytes']:,} |"
        )
    lines.append("")

    lines.append("## HTTP Latency (Warm Sequential WSGI)")
    lines.append("| Label | Route | Runs | P50 (ms) | P95 (ms) | Min (ms) | Max (ms) | HTML Bytes |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for row in report["http"]:
        lines.append(
            f"| {row['label']} | `{row['path']}` | {row['runs']} | {row['p50_ms']:.2f} | "
            f"{row['p95_ms']:.2f} | {row['min_ms']:.2f} | {row['max_ms']:.2f} | {row['html_bytes']:,} |"
        )
    lines.append("")

    static = report["static"]
    lines.append("## Static Asset Sizes (`library/static/`)")
    lines.append("| File | Raw Bytes | Gzip Bytes |")
    lines.append("|---|---:|---:|")
    for item in static["files"]:
        lines.append(f"| `{item['path']}` | {item['raw_bytes']:,} | {item['gzip_bytes']:,} |")
    lines.append(
        f"| **Total ({static['file_count']} files)** | **{static['total_raw_bytes']:,}** | **{static['total_gzip_bytes']:,}** |"
    )
    lines.append("")

    cwv = report["cwv"]
    lines.append(
        f"## Playwright Core Web Vitals (`{cwv['driver']}`, "
        f"`event.durationThreshold={cwv['inp_duration_threshold_ms']}ms`, 1440x900)"
    )
    if cwv["rows"]:
        lines.append("| Route | TTFB (ms) | FCP (ms) | LCP (ms) | CLS | INP (ms) | DCL (ms) | Load (ms) |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for row in cwv["rows"]:
            fmt = lambda val: "-" if val is None else f"{val}"  # noqa: E731
            lines.append(
                f"| `{row['path']}` | {fmt(row['ttfb_ms'])} | {fmt(row['fcp_ms'])} | {fmt(row['lcp_ms'])} | "
                f"{fmt(row['cls'])} | {fmt(row['inp_ms'])} | {fmt(row['dom_content_loaded_ms'])} | {fmt(row['load_ms'])} |"
            )
    else:
        lines.append("- Playwright CWV skipped or unavailable.")
    lines.append("")
    return "\n".join(lines)


def check_sql_budgets(sql_metrics: list[dict[str, Any]]) -> list[str]:
    """Return human-readable violations for any route exceeding SQL_QUERY_BUDGETS."""
    by_label = {row["label"]: row for row in sql_metrics}
    violations: list[str] = []
    for label, limit in SQL_QUERY_BUDGETS.items():
        row = by_label.get(label)
        if row is None:
            violations.append(f"Missing SQL benchmark row for budgeted route '{label}' (limit <= {limit})")
            continue
        count = int(row["sql_count"])
        if count > limit:
            violations.append(f"Route '{label}' ({row['path']}) executed {count} SQL queries > budget {limit}")
    return violations


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TeamInfo 5,200+ scale benchmark runner")
    parser.add_argument("--scale", type=int, default=5200, help="Total materials to seed (default: 5200)")
    parser.add_argument("--runs", type=int, default=25, help="Warm HTTP runs per route (default: 25)")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON output path")
    parser.add_argument("--skip-cwv", action="store_true", help="Skip Playwright Core Web Vitals measurement")
    parser.add_argument(
        "--realistic-text-kb",
        type=int,
        default=0,
        help="When > 0, generate ~N KB realistic UTF-8 extracted_text + MaterialTextChunk rows per version (default: 0)",
    )
    parser.add_argument(
        "--db-engine",
        choices=("sqlite", "postgres"),
        default="sqlite",
        help="Database engine for isolated benchmark run (default: sqlite)",
    )
    parser.add_argument(
        "--stored-files",
        type=int,
        default=None,
        help="Number of distinct StoredFile blobs to seed (default: 200 when --scale >= 500)",
    )
    parser.add_argument(
        "--assert-sql-budget",
        action="store_true",
        help="Assert per-route CaptureQueriesContext upper bounds after printing the Markdown report",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    tmp_dir: Path | None = None
    pg_scratch: dict[str, str] = {}
    try:
        tmp_dir = setup_isolated_env(db_engine=args.db_engine, pg_scratch_out=pg_scratch)
        seed_info = seed_benchmark_data(
            scale=args.scale,
            realistic_text_kb=args.realistic_text_kb,
            stored_files_count=args.stored_files,
        )
        sql_hygiene_violations: list[str] = []
        sql_metrics = measure_sql_queries(seed_info, hygiene_violations_out=sql_hygiene_violations)
        with _BenchServer() as server:
            http_metrics = measure_http_latencies(server.base_url, seed_info, runs=max(1, args.runs))
            if args.skip_cwv:
                cwv_metrics = {"driver": "skipped", "inp_duration_threshold_ms": 0, "rows": []}
            else:
                cwv_metrics = measure_playwright_cwv(server.base_url, seed_info)
        static_metrics = measure_static_assets()

        report = {
            "seed": {
                "seed_elapsed_s": seed_info["seed_elapsed_s"],
                "counts": seed_info["counts"],
            },
            "sql": sql_metrics,
            "http": http_metrics,
            "static": static_metrics,
            "cwv": cwv_metrics,
        }
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")

        sys.stdout.write(format_markdown_report(report))
        if args.assert_sql_budget:
            violations = [*check_sql_budgets(sql_metrics), *sql_hygiene_violations]
            if violations:
                sys.stderr.write("SQL budget assertion failed:\n")
                for v in violations:
                    sys.stderr.write(f"- {v}\n")
                return 1
        return 0
    finally:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:
            pass
        try:
            _drop_postgres_scratch_db(pg_scratch or None)
        except Exception as exc:
            sys.stderr.write(f"Warning: failed to drop scratch postgres DB {pg_scratch.get('db_name')}: {exc}\n")
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
