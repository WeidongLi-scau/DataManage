from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import tarfile
import threading
import zipfile

from django.conf import settings

EXCLUDED_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
    }
)
EXCLUDED_FILES = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        ".env",
        "config.json",
        ".teaminfo-install.json",
    }
)
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd", ".sqlite3", ".log"})
EXECUTABLE_SUFFIXES = frozenset({".py", ".sh"})
PAT_SECRET_RE = re.compile(rb"ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{8,}")
_ZIP_FIXED_TIME = (2024, 1, 1, 0, 0, 0)

_CACHE_LOCK = threading.Lock()
_CACHED_KEY: tuple[str, tuple[tuple[str, int, int], ...]] | None = None
_CACHED_ARTIFACTS: SkillBundleArtifacts | None = None


@dataclass(frozen=True)
class SkillBundleArtifacts:
    tar_bytes: bytes
    zip_bytes: bytes
    tar_sha256: str
    zip_sha256: str
    sha256sums_text: str
    file_count: int
    fingerprint: tuple[tuple[str, int, int], ...]


def get_skill_source_dir() -> Path:
    return Path(settings.BASE_DIR) / "skills" / "teaminfo-library"


def skill_bundle_available(skill_dir: Path | None = None) -> bool:
    target = skill_dir or get_skill_source_dir()
    return (
        target.is_dir()
        and (target / "SKILL.md").is_file()
        and (target / "scripts" / "teaminfo_cli.py").is_file()
        and (target / "scripts" / "teaminfo_mcp.py").is_file()
    )


def _is_excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIRS or name.startswith(".")


def _is_excluded_file(path: Path) -> bool:
    name = path.name
    if name in EXCLUDED_FILES or name.startswith(".env.") or name.startswith("."):
        return True
    return path.suffix.lower() in EXCLUDED_SUFFIXES


def _scan_for_secrets(arcname: str, data: bytes) -> None:
    if PAT_SECRET_RE.search(data):
        raise ValueError(f"Refusing to bundle file containing PAT token pattern: {arcname}")
    secret_key = getattr(settings, "SECRET_KEY", "") or ""
    if len(secret_key) >= 8 and secret_key.encode("utf-8") in data:
        raise ValueError(f"Refusing to bundle file containing Django SECRET_KEY: {arcname}")


def _stat_skill_tree(skill_dir: Path) -> tuple[list[tuple[str, Path, int]], tuple[tuple[str, int, int], ...]]:
    resolved = skill_dir.resolve()
    entries: list[tuple[str, Path, int]] = []
    fingerprint: list[tuple[str, int, int]] = []
    for root, dirnames, filenames in os.walk(resolved, followlinks=False):
        root_path = Path(root)
        dirnames[:] = sorted(d for d in dirnames if not _is_excluded_dir(d) and not (root_path / d).is_symlink())
        for fname in sorted(filenames):
            fpath = root_path / fname
            if fpath.is_symlink() or not fpath.is_file() or _is_excluded_file(fpath):
                continue
            rel = fpath.relative_to(resolved).as_posix()
            arcname = f"teaminfo-library/{rel}"
            mode = 0o755 if fpath.suffix.lower() in EXECUTABLE_SUFFIXES else 0o644
            st = fpath.stat()
            entries.append((arcname, fpath, mode))
            fingerprint.append((arcname, st.st_mtime_ns, st.st_size))
    entries.sort(key=lambda item: item[0])
    fingerprint.sort(key=lambda item: item[0])
    return entries, tuple(fingerprint)


def _collect_dir_names(entries: list[tuple[str, Path, int]]) -> list[str]:
    dirs: set[str] = {"teaminfo-library"}
    for arcname, _, _ in entries:
        parts = arcname.split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:idx]))
    return sorted(dirs)


def _build_tar_gz(dir_names: list[str], file_records: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for dname in dir_names:
                dinfo = tarfile.TarInfo(name=dname)
                dinfo.type = tarfile.DIRTYPE
                dinfo.mode = 0o755
                dinfo.uid = 0
                dinfo.gid = 0
                dinfo.uname = ""
                dinfo.gname = ""
                dinfo.mtime = 0
                tf.addfile(dinfo)
            for arcname, data, mode in file_records:
                finfo = tarfile.TarInfo(name=arcname)
                finfo.type = tarfile.REGTYPE
                finfo.mode = mode
                finfo.uid = 0
                finfo.gid = 0
                finfo.uname = ""
                finfo.gname = ""
                finfo.mtime = 0
                finfo.size = len(data)
                tf.addfile(finfo, io.BytesIO(data))
    return buf.getvalue()


def _build_zip(dir_names: list[str], file_records: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dname in dir_names:
            dinfo = zipfile.ZipInfo(filename=f"{dname}/", date_time=_ZIP_FIXED_TIME)
            dinfo.create_system = 3
            dinfo.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
            zf.writestr(dinfo, b"")
        for arcname, data, mode in file_records:
            zinfo = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_FIXED_TIME)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.create_system = 3
            zinfo.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(zinfo, data)
    return buf.getvalue()


def build_skill_bundle_artifacts(skill_dir: Path | None = None) -> SkillBundleArtifacts:
    target = skill_dir or get_skill_source_dir()
    if not skill_bundle_available(target):
        raise FileNotFoundError(f"TeamInfo skill source directory not found or incomplete: {target}")

    entries, fingerprint = _stat_skill_tree(target)
    file_records: list[tuple[str, bytes, int]] = []
    for arcname, fpath, mode in entries:
        data = fpath.read_bytes()
        _scan_for_secrets(arcname, data)
        file_records.append((arcname, data, mode))

    dir_names = _collect_dir_names(entries)
    tar_bytes = _build_tar_gz(dir_names, file_records)
    zip_bytes = _build_zip(dir_names, file_records)
    tar_sha256 = hashlib.sha256(tar_bytes).hexdigest()
    zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()
    sha256sums_text = f"{tar_sha256}  bundle.tar.gz\n{zip_sha256}  bundle.zip\n"

    return SkillBundleArtifacts(
        tar_bytes=tar_bytes,
        zip_bytes=zip_bytes,
        tar_sha256=tar_sha256,
        zip_sha256=zip_sha256,
        sha256sums_text=sha256sums_text,
        file_count=len(file_records),
        fingerprint=fingerprint,
    )


def get_skill_bundle_artifacts(skill_dir: Path | None = None) -> SkillBundleArtifacts:
    global _CACHED_KEY, _CACHED_ARTIFACTS
    target = (skill_dir or get_skill_source_dir()).resolve()
    if not skill_bundle_available(target):
        raise FileNotFoundError(f"TeamInfo skill source directory not found or incomplete: {target}")

    _, fingerprint = _stat_skill_tree(target)
    cache_key = (str(target), fingerprint)
    with _CACHE_LOCK:
        if _CACHED_KEY == cache_key and _CACHED_ARTIFACTS is not None:
            return _CACHED_ARTIFACTS
        artifacts = build_skill_bundle_artifacts(target)
        _CACHED_KEY = cache_key
        _CACHED_ARTIFACTS = artifacts
        return artifacts
