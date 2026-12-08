#!/usr/bin/env python3
"""Cross-platform installer for TeamInfo Agent Skill (Python 3.9+ stdlib)."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

INSTALLER_VERSION = "1.0.0"
SKILL_NAME = "teaminfo-library"
RECEIPT_FILENAME = ".teaminfo-install.json"

DEFAULT_AGENTS = ("claude", "codex", "gemini", "cursor")
EXTRA_AGENTS = ("antigravity", "opencode")
ALL_AGENTS = DEFAULT_AGENTS + EXTRA_AGENTS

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
        RECEIPT_FILENAME,
    }
)
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd", ".sqlite3", ".log"})
REQUIRED_SKILL_FILES = (
    "SKILL.md",
    "scripts/teaminfo_cli.py",
    "scripts/teaminfo_mcp.py",
)
PAT_SECRET_RE = re.compile(rb"ti_pat_[0-9a-fA-F]{8}_[A-Za-z0-9_-]{8,}")
PAT_LITERAL_RE = re.compile(r"ti_pat_[A-Za-z0-9_\-\u0080-\uffff]+")
CLI_VERSION_RE = re.compile(r'^CLI_VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)

_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_MAX_CAPABILITIES_BYTES = 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 500
_MAX_ARCHIVE_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_ARCHIVE_MEMBER_BYTES = 8 * 1024 * 1024
_MAX_ARCHIVE_COMPRESSION_RATIO = 100
_STREAM_CHUNK_SIZE = 65536
_SECRET_SCAN_OVERLAP = 128


class InstallerError(Exception):
    """Structured installer error with stable non-zero exit code."""

    def __init__(self, code: str, message: str, *, exit_code: int = 2, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details if details is not None else {}


def _scrub_pat_literals(value: Any) -> Any:
    if isinstance(value, str):
        return PAT_LITERAL_RE.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [_scrub_pat_literals(item) for item in value]
    if isinstance(value, tuple):
        return [_scrub_pat_literals(item) for item in value]
    if isinstance(value, dict):
        return {_scrub_pat_literals(k): _scrub_pat_literals(v) for k, v in value.items()}
    return value


def _has_surrogates(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _sanitize_surrogates_for_output(value: Any) -> Any:
    if isinstance(value, str):
        if _has_surrogates(value):
            return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)
        return value
    if isinstance(value, list):
        return [_sanitize_surrogates_for_output(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_surrogates_for_output(item) for item in value]
    if isinstance(value, dict):
        return {_sanitize_surrogates_for_output(k): _sanitize_surrogates_for_output(v) for k, v in value.items()}
    return value


def _sanitize_argparse_message(message: str) -> str:
    sanitized = PAT_LITERAL_RE.sub("[REDACTED]", message)
    sanitized = re.sub(r"(-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*)=([^\s]+)", r"\1=[REDACTED]", sanitized)
    sanitized = re.sub(
        r"(ignored explicit argument\s+)(['\"]).*?\2",
        r"\1'[REDACTED]'",
        sanitized,
    )
    prefix = "unrecognized arguments:"
    if prefix in sanitized:
        head, tail = sanitized.split(prefix, 1)
        redacted_tokens: list[str] = []
        for tok in tail.split():
            if tok.startswith("-"):
                if re.match(r"^-[A-Za-z][^=].*$", tok):
                    redacted_tokens.append(f"{tok[:2]}[REDACTED]")
                elif "=" in tok:
                    flag_part, _ = tok.split("=", 1)
                    redacted_tokens.append(f"{flag_part}=[REDACTED]")
                else:
                    redacted_tokens.append(tok)
            else:
                redacted_tokens.append("[REDACTED]")
        sanitized = f"{head}{prefix} {' '.join(redacted_tokens)}"
    return sanitized


class _StrictArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:  # type: ignore[override]
        raise InstallerError("INVALID_ARGS", _sanitize_argparse_message(message), exit_code=2)


def _reject_secret_cli_flags(argv: list[str]) -> None:
    for arg in argv:
        if arg == "--":
            break
        flag = arg.split("=", 1)[0].lower()
        if flag == "--tok" or flag.startswith("--token"):
            raise InstallerError(
                "FORBIDDEN_TOKEN_FLAG",
                "Refusing --token / --tok on command line; tokens must never appear in argv/ps history. "
                "Use TEAMINFO_TOKEN or ~/.config/teaminfo/config.json instead.",
                exit_code=2,
            )


def _parse_semver(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(raw or "").strip().lstrip("v").split("."):
        match = re.match(r"^(\d+)", piece)
        if not match:
            break
        parts.append(int(match.group(1)))
    return tuple(parts) if parts else (0,)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_excluded_relpath(rel_posix: str) -> bool:
    parts = PurePosixPath(rel_posix).parts
    if not parts:
        return True
    for part in parts[:-1]:
        if part in EXCLUDED_DIRS or part.startswith("."):
            return True
    filename = parts[-1]
    if filename in EXCLUDED_FILES or filename.startswith(".env.") or filename.startswith("."):
        return True
    suffix = PurePosixPath(filename).suffix.lower()
    if suffix in EXCLUDED_SUFFIXES:
        return True
    return False


def _validate_archive_relpath(raw_name: str) -> str | None:
    if "\x00" in raw_name:
        raise InstallerError("UNSAFE_ARCHIVE", "Archive entry contains null byte.")
    normalized = raw_name.replace("\\", "/").strip()
    if not normalized or normalized in (".", "./"):
        return None
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise InstallerError("UNSAFE_ARCHIVE", f"Archive entry uses absolute path: {raw_name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise InstallerError("UNSAFE_ARCHIVE", f"Archive entry attempts path traversal: {raw_name!r}")
    if parts and parts[0] == SKILL_NAME:
        parts = parts[1:]
    if not parts:
        return None
    return "/".join(parts)


def _scan_bytes_for_secrets(rel_posix: str, data: bytes) -> None:
    if PAT_SECRET_RE.search(data):
        raise InstallerError(
            "SECRET_DETECTED",
            f"Refusing file containing a TeamInfo PAT secret: {rel_posix}",
        )


def _safe_exists(path: Path, *, code: str = "INSTALL_IO_ERROR", label: str = "path") -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise InstallerError(code, f"Failed to access {label} '{path}': {exc}", exit_code=2) from exc


def _safe_is_file(path: Path, *, code: str = "INSTALL_IO_ERROR", label: str = "file") -> bool:
    try:
        return path.is_file()
    except OSError as exc:
        raise InstallerError(code, f"Failed to access {label} '{path}': {exc}", exit_code=2) from exc


def _safe_is_dir(path: Path, *, code: str = "INSTALL_IO_ERROR", label: str = "directory") -> bool:
    try:
        return path.is_dir()
    except OSError as exc:
        raise InstallerError(code, f"Failed to access {label} '{path}': {exc}", exit_code=2) from exc


def _safe_is_symlink(path: Path, *, code: str = "INSTALL_IO_ERROR", label: str = "path") -> bool:
    try:
        return path.is_symlink()
    except OSError as exc:
        raise InstallerError(code, f"Failed to access {label} '{path}': {exc}", exit_code=2) from exc


def _safe_resolve(path: Path, *, code: str = "INSTALL_IO_ERROR", label: str = "path") -> Path:
    try:
        return path.resolve()
    except OSError as exc:
        raise InstallerError(code, f"Failed to resolve {label} '{path}': {exc}", exit_code=2) from exc


def _raise_walk_error(exc: OSError) -> None:
    raise InstallerError(
        "INSTALL_IO_ERROR",
        f"Failed to traverse directory '{exc.filename}': {exc}",
        exit_code=2,
    ) from exc


def _safe_expanduser(raw_path: str | Path, *, code: str = "INVALID_PATH", label: str = "path") -> Path:
    try:
        return Path(raw_path).expanduser()
    except (RuntimeError, OSError) as exc:
        raise InstallerError(code, f"Failed to expand {label} '{raw_path}': {exc}", exit_code=2) from exc


def _safe_home_dir() -> Path:
    try:
        return Path.home()
    except (RuntimeError, OSError) as exc:
        raise InstallerError("INVALID_PATH", f"Failed to determine user home directory: {exc}", exit_code=2) from exc


def _resolve_home_dir(home_override: str | None) -> tuple[Path, bool]:
    if home_override:
        return (
            _safe_resolve(
                _safe_expanduser(home_override, label="home directory"),
                code="INSTALL_IO_ERROR",
                label="home directory",
            ),
            True,
        )
    return _safe_resolve(_safe_home_dir(), code="INSTALL_IO_ERROR", label="home directory"), False


def _canonical_dir_for(home_dir: Path) -> Path:
    return home_dir / ".agents" / "skills" / SKILL_NAME


def _resolve_agent_targets(agents_arg: str, home_dir: Path, *, home_overridden: bool) -> list[tuple[str, Path]]:
    raw_items = [item.strip().lower() for item in (agents_arg or "all").split(",") if item.strip()]
    if not raw_items or raw_items == ["none"]:
        return []
    selected: list[str] = []
    for item in raw_items:
        if item == "none":
            return []
        if item == "all":
            for name in DEFAULT_AGENTS:
                if name not in selected:
                    selected.append(name)
        elif item in ALL_AGENTS:
            if item not in selected:
                selected.append(item)
        else:
            raise InstallerError(
                "INVALID_AGENT",
                f"Unknown agent target {item!r}; valid choices: {', '.join(ALL_AGENTS)}, all, none.",
            )

    opencode_base = home_dir / ".config"
    if not home_overridden and os.name == "posix":
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            opencode_base = _safe_resolve(
                _safe_expanduser(xdg, label="XDG_CONFIG_HOME"),
                code="INSTALL_IO_ERROR",
                label="XDG_CONFIG_HOME",
            )

    mapping: dict[str, Path] = {
        "claude": home_dir / ".claude" / "skills" / SKILL_NAME,
        "codex": home_dir / ".codex" / "skills" / SKILL_NAME,
        "gemini": home_dir / ".gemini" / "skills" / SKILL_NAME,
        "cursor": home_dir / ".cursor" / "skills" / SKILL_NAME,
        "antigravity": home_dir / ".gemini" / "antigravity" / "skills" / SKILL_NAME,
        "opencode": opencode_base / "opencode" / "skills" / SKILL_NAME,
    }
    return [(name, mapping[name]) for name in selected]


def _parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if "\x00" in raw_line:
            raise InstallerError("INVALID_SHA256SUMS", f"SHA256SUMS line {line_no} contains null byte.")
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line)
        if not match:
            raise InstallerError("INVALID_SHA256SUMS", f"Malformed SHA256SUMS line {line_no}.")
        digest = match.group(1).lower()
        raw_name = match.group(2).strip()
        if "\\" in raw_name:
            raise InstallerError("INVALID_SHA256SUMS", f"Invalid backslash in SHA256SUMS path on line {line_no}.")
        if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
            raise InstallerError("INVALID_SHA256SUMS", f"Absolute path not allowed in SHA256SUMS on line {line_no}.")
        parts = [p for p in raw_name.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            raise InstallerError("INVALID_SHA256SUMS", f"Invalid path in SHA256SUMS on line {line_no}.")
        if parts[0] == SKILL_NAME and len(parts) > 1:
            parts = parts[1:]
        rel_posix = "/".join(parts)
        sums[rel_posix] = digest
    if not sums:
        raise InstallerError("INVALID_SHA256SUMS", "SHA256SUMS contains no valid checksum entries.", exit_code=2)
    return sums


def _read_sha256sums_text(path: Path, *, label: str | None = None) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        desc = label or f"SHA256SUMS file '{path}'"
        raise InstallerError("INVALID_SHA256SUMS", f"Failed to read {desc}: {exc}", exit_code=2)


def _verify_bundle_sha256(
    bundle_path: Path,
    *,
    expected_sha256: str | None = None,
    sha256_file: Path | None = None,
    sha256_text: str | None = None,
    no_verify: bool = False,
) -> str:
    try:
        actual = _sha256_file(bundle_path)
    except OSError as exc:
        raise InstallerError(
            "INSTALL_IO_ERROR",
            f"Failed to read bundle '{bundle_path}': {exc}",
            exit_code=2,
        ) from exc
    if no_verify:
        return actual

    if expected_sha256:
        cleaned = expected_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned):
            raise InstallerError("INVALID_SHA256", "Expected SHA-256 must be a 64-character hex string.")
        if actual != cleaned:
            raise InstallerError(
                "SHA256_MISMATCH",
                f"SHA-256 mismatch for {bundle_path.name}: expected {cleaned}, got {actual}.",
            )
        return actual

    sums_content = sha256_text
    if sums_content is None and sha256_file is not None:
        if not _safe_is_file(sha256_file, code="INVALID_SHA256SUMS", label="SHA256SUMS file"):
            raise InstallerError("SHA256_FILE_NOT_FOUND", f"SHA256SUMS file not found: {sha256_file}")
        sums_content = _read_sha256sums_text(sha256_file)
    elif sums_content is None:
        sibling = bundle_path.parent / "SHA256SUMS"
        if _safe_is_file(sibling, code="INVALID_SHA256SUMS", label="SHA256SUMS file"):
            sums_content = _read_sha256sums_text(sibling)
        else:
            raise InstallerError(
                "SHA256_REQUIRED",
                "Local --bundle requires SHA256SUMS (or --sha256-file / --expected-sha256 / --no-verify-sha256).",
                exit_code=2,
            )

    if sums_content is not None:
        parsed = _parse_sha256sums(sums_content)
        expected = parsed.get(bundle_path.name)
        if not expected:
            lower_target = bundle_path.name.lower()
            expected = next(
                (digest for fname, digest in parsed.items() if fname.lower() == lower_target),
                None,
            )
        if not expected:
            raise InstallerError(
                "SHA256_ENTRY_MISSING",
                f"No checksum entry for {bundle_path.name!r} found in SHA256SUMS.",
            )
        if actual != expected:
            raise InstallerError(
                "SHA256_MISMATCH",
                f"SHA-256 mismatch for {bundle_path.name}: expected {expected}, got {actual}.",
            )
    return actual


def _is_non_loopback_http(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "http":
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host not in {"localhost", "127.0.0.1", "::1"}


def _resolve_ca_bundle(ca_bundle: str | None = None) -> str | None:
    raw = (
        (ca_bundle or "").strip()
        or os.environ.get("TEAMINFO_CA_BUNDLE", "").strip()
        or os.environ.get("SSL_CERT_FILE", "").strip()
    )
    if not raw:
        return None
    expanded = _safe_expanduser(raw, code="INVALID_CA_BUNDLE", label="CA bundle")
    resolved = _safe_resolve(expanded, code="INVALID_CA_BUNDLE", label="CA bundle")
    if not _safe_is_file(resolved, code="INVALID_CA_BUNDLE", label="CA bundle") or not os.access(resolved, os.R_OK):
        raise InstallerError(
            "INVALID_CA_BUNDLE",
            f"CA bundle file not found or unreadable: {resolved}",
            exit_code=2,
        )
    return str(resolved)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        location = headers.get("Location", "") if headers else ""
        raise InstallerError(
            "UNSAFE_REDIRECT",
            _scrub_pat_literals(f"Refusing HTTP {code} redirect to {location or newurl!r}."),
            exit_code=2,
            details={"http_status": code, "location": _scrub_pat_literals(location)},
        )


def _open_installer_url(req: urllib.request.Request, *, timeout: float, ca_bundle: str | None = None) -> Any:
    resolved_ca = _resolve_ca_bundle(ca_bundle)
    try:
        ssl_ctx = ssl.create_default_context(cafile=resolved_ca)
    except (ssl.SSLError, OSError) as exc:
        raise InstallerError(
            "INVALID_CA_BUNDLE", f"Failed to load CA bundle '{resolved_ca}': {exc}", exit_code=2
        ) from exc
    opener = urllib.request.build_opener(_NoRedirectHandler(), urllib.request.HTTPSHandler(context=ssl_ctx))
    return opener.open(req, timeout=timeout)


def _download_to_path(
    url: str,
    dest: Path,
    *,
    timeout: float = 30.0,
    max_bytes: int = _MAX_DOWNLOAD_BYTES,
    ca_bundle: str | None = None,
) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise InstallerError("INVALID_URL", _scrub_pat_literals(f"Invalid URL {url!r}: {exc}"), exit_code=2) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not hostname:
        raise InstallerError(
            "INVALID_URL",
            _scrub_pat_literals(f"Unsupported URL {url!r}; expected http:// or https://."),
            exit_code=2,
        )
    try:
        req = urllib.request.Request(
            url, method="GET", headers={"User-Agent": f"teaminfo-installer/{INSTALLER_VERSION}"}
        )
    except ValueError as exc:
        raise InstallerError("INVALID_URL", _scrub_pat_literals(f"Invalid URL {url!r}: {exc}"), exit_code=2) from exc
    try:
        with _open_installer_url(req, timeout=timeout, ca_bundle=ca_bundle) as resp:
            content_length_raw = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
            if content_length_raw is not None:
                try:
                    content_length = int(str(content_length_raw).strip())
                except ValueError:
                    content_length = None
                if content_length is not None and content_length > max_bytes:
                    raise InstallerError(
                        "DOWNLOAD_TOO_LARGE",
                        f"Remote bundle size ({content_length} bytes) exceeds limit ({max_bytes} bytes).",
                        exit_code=2,
                    )
            total_read = 0
            with dest.open("wb") as fh:
                while True:
                    chunk = resp.read(_STREAM_CHUNK_SIZE)
                    if not chunk:
                        remaining = getattr(resp, "length", None)
                        if isinstance(remaining, int) and remaining > 0:
                            raise http.client.IncompleteRead(b"", remaining)
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise InstallerError(
                            "DOWNLOAD_TOO_LARGE",
                            f"Downloaded bundle exceeds limit ({max_bytes} bytes).",
                            exit_code=2,
                        )
                    fh.write(chunk)
    except InstallerError:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except urllib.error.HTTPError as exc:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        if exc.code in {301, 302, 303, 307, 308}:
            raise InstallerError(
                "UNSAFE_REDIRECT",
                _scrub_pat_literals(f"Refusing HTTP {exc.code} redirect from {url}."),
                exit_code=2,
                details={"http_status": exc.code},
            ) from exc
        raise InstallerError("DOWNLOAD_FAILED", _scrub_pat_literals(f"Failed to download {url}: {exc}"))
    except (UnicodeEncodeError, ValueError) as exc:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise InstallerError("INVALID_URL", _scrub_pat_literals(f"Invalid URL {url!r}: {exc}"), exit_code=2) from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise InstallerError("DOWNLOAD_FAILED", _scrub_pat_literals(f"Failed to download {url}: {exc}"))


def _stream_extract_member(
    src_stream: Any,
    dest_path: Path,
    *,
    rel_posix: str,
    max_member_bytes: int,
    total_extracted_before: int,
    max_total_bytes: int,
    bundle_size: int,
    max_ratio: int,
) -> int:
    member_bytes = 0
    overlap = b""
    ratio_denom = max(1024, bundle_size)
    try:
        with dest_path.open("wb") as fh:
            while True:
                chunk = src_stream.read(_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                member_bytes += len(chunk)
                if member_bytes > max_member_bytes:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Archive member {rel_posix!r} exceeds {max_member_bytes} bytes.",
                    )
                total_after = total_extracted_before + member_bytes
                if total_after > max_total_bytes:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Total extracted archive size exceeds {max_total_bytes} bytes.",
                    )
                if total_after > 1024 * 1024 and (total_after / ratio_denom) > max_ratio:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Archive compression ratio exceeds {max_ratio}x safety limit.",
                    )
                scan_buf = overlap + chunk
                _scan_bytes_for_secrets(rel_posix, scan_buf)
                overlap = scan_buf[-_SECRET_SCAN_OVERLAP:]
                fh.write(chunk)
    except Exception:
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return member_bytes


def _extract_tar_safely(bundle_path: Path, stage_dir: Path) -> None:
    try:
        bundle_size = bundle_path.stat().st_size
        resolved_stage = stage_dir.resolve()
        member_count = 0
        total_bytes = 0
        with tarfile.open(bundle_path, mode="r:*") as tf:
            for member in tf:
                member_count += 1
                if member_count > _MAX_ARCHIVE_MEMBERS:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Archive exceeds maximum member count ({_MAX_ARCHIVE_MEMBERS}).",
                    )
                if member.issym() or member.islnk() or member.isfifo() or member.ischr() or member.isblk():
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Archive contains unsupported special entry {member.name!r}.",
                    )
                rel_posix = _validate_archive_relpath(member.name)
                if rel_posix is None:
                    continue
                if member.isdir():
                    if not _is_excluded_relpath(f"{rel_posix}/placeholder"):
                        (stage_dir / rel_posix).mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isreg():
                    raise InstallerError("UNSAFE_ARCHIVE", f"Unsupported archive member type: {member.name!r}")
                if member.size < 0 or member.size > _MAX_ARCHIVE_MEMBER_BYTES:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Archive member {member.name!r} declared size exceeds {_MAX_ARCHIVE_MEMBER_BYTES} bytes.",
                    )
                if _is_excluded_relpath(rel_posix):
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise InstallerError("UNSAFE_ARCHIVE", f"Could not read archive entry {member.name!r}")
                dest = (stage_dir / rel_posix).resolve()
                if resolved_stage not in dest.parents:
                    raise InstallerError("UNSAFE_ARCHIVE", f"Path traversal detected for {member.name!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with extracted:
                    written = _stream_extract_member(
                        extracted,
                        dest,
                        rel_posix=rel_posix,
                        max_member_bytes=_MAX_ARCHIVE_MEMBER_BYTES,
                        total_extracted_before=total_bytes,
                        max_total_bytes=_MAX_ARCHIVE_TOTAL_BYTES,
                        bundle_size=bundle_size,
                        max_ratio=_MAX_ARCHIVE_COMPRESSION_RATIO,
                    )
                total_bytes += written
                if os.name == "posix" and (member.mode & 0o111 or dest.suffix in (".py", ".sh")):
                    dest.chmod(0o755)
    except InstallerError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error, lzma.LZMAError, UnicodeDecodeError) as exc:
        raise InstallerError("INVALID_ARCHIVE", f"Failed to read tar archive {bundle_path}: {exc}") from exc


def _extract_zip_safely(bundle_path: Path, stage_dir: Path) -> None:
    try:
        bundle_size = bundle_path.stat().st_size
        resolved_stage = stage_dir.resolve()
        member_count = 0
        total_bytes = 0
        with zipfile.ZipFile(bundle_path, mode="r") as zf:
            for info in zf.infolist():
                member_count += 1
                if member_count > _MAX_ARCHIVE_MEMBERS:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Zip archive exceeds maximum member count ({_MAX_ARCHIVE_MEMBERS}).",
                    )
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == stat.S_IFLNK:
                    raise InstallerError("UNSAFE_ARCHIVE", f"Zip archive contains symlink entry {info.filename!r}.")
                rel_posix = _validate_archive_relpath(info.filename)
                if rel_posix is None:
                    continue
                if info.is_dir():
                    if not _is_excluded_relpath(f"{rel_posix}/placeholder"):
                        (stage_dir / rel_posix).mkdir(parents=True, exist_ok=True)
                    continue
                if info.file_size < 0 or info.file_size > _MAX_ARCHIVE_MEMBER_BYTES:
                    raise InstallerError(
                        "UNSAFE_ARCHIVE",
                        f"Zip member {info.filename!r} declared size exceeds {_MAX_ARCHIVE_MEMBER_BYTES} bytes.",
                    )
                if _is_excluded_relpath(rel_posix):
                    continue
                dest = (stage_dir / rel_posix).resolve()
                if resolved_stage not in dest.parents:
                    raise InstallerError("UNSAFE_ARCHIVE", f"Path traversal detected for {info.filename!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as zmember:
                    written = _stream_extract_member(
                        zmember,
                        dest,
                        rel_posix=rel_posix,
                        max_member_bytes=_MAX_ARCHIVE_MEMBER_BYTES,
                        total_extracted_before=total_bytes,
                        max_total_bytes=_MAX_ARCHIVE_TOTAL_BYTES,
                        bundle_size=bundle_size,
                        max_ratio=_MAX_ARCHIVE_COMPRESSION_RATIO,
                    )
                total_bytes += written
                if os.name == "posix" and (((info.external_attr >> 16) & 0o111) or dest.suffix in (".py", ".sh")):
                    dest.chmod(0o755)
    except InstallerError:
        raise
    except (
        zipfile.BadZipFile,
        OSError,
        EOFError,
        zlib.error,
        lzma.LZMAError,
        RuntimeError,
        NotImplementedError,
        UnicodeDecodeError,
    ) as exc:
        raise InstallerError("INVALID_ARCHIVE", f"Failed to read zip archive {bundle_path}: {exc}") from exc


def _copy_source_safely(source_dir: Path, stage_dir: Path) -> None:
    if not _safe_is_dir(source_dir, code="INVALID_SOURCE", label="skill source directory"):
        raise InstallerError("SOURCE_NOT_FOUND", f"Skill source directory not found: {source_dir}")
    resolved_source = _safe_resolve(source_dir, code="INVALID_SOURCE", label="skill source directory")
    for root, dirnames, filenames in os.walk(resolved_source, followlinks=False, onerror=_raise_walk_error):
        root_path = Path(root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in EXCLUDED_DIRS
            and not d.startswith(".")
            and not _safe_is_symlink(root_path / d, code="INVALID_SOURCE", label="skill directory")
        )
        for fname in sorted(filenames):
            src_file = root_path / fname
            if _safe_is_symlink(src_file, code="INVALID_SOURCE", label="skill file") or not _safe_is_file(
                src_file, code="INVALID_SOURCE", label="skill file"
            ):
                continue
            rel_posix = src_file.relative_to(resolved_source).as_posix()
            if _is_excluded_relpath(rel_posix):
                continue
            try:
                data = src_file.read_bytes()
                _scan_bytes_for_secrets(rel_posix, data)
                dest = stage_dir / rel_posix
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                if os.name == "posix":
                    dest.chmod(0o755 if dest.suffix in (".py", ".sh") else 0o644)
            except OSError as exc:
                raise InstallerError(
                    "INSTALL_IO_ERROR",
                    f"Failed to copy skill file '{src_file}': {exc}",
                    exit_code=2,
                ) from exc


def _validate_skill_tree(skill_dir: Path) -> dict[str, Any]:
    for req_rel in REQUIRED_SKILL_FILES:
        if not _safe_is_file(skill_dir / req_rel, code="INVALID_SKILL_FILE", label="required skill file"):
            raise InstallerError("MISSING_SKILL_FILE", f"Required skill file missing: {req_rel}")

    try:
        skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError("INVALID_SKILL_FILE", f"Failed to read SKILL.md: {exc}", exit_code=2) from exc
    word_count = len(skill_md.split())
    if word_count >= 500:
        raise InstallerError(
            "SKILL_MD_TOO_LONG",
            f"SKILL.md has {word_count} words (must be < 500).",
        )
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n", skill_md, re.DOTALL)
    if not fm_match:
        raise InstallerError("SKILL_MD_INVALID_FRONTMATTER", "SKILL.md is missing valid YAML frontmatter.")
    fm_body = fm_match.group(1)
    name_match = re.search(r"^name:\s*(.+)$", fm_body, re.MULTILINE)
    desc_match = re.search(r"^description:\s*(.+)$", fm_body, re.MULTILINE)
    if not name_match or name_match.group(1).strip().strip("\"'") != SKILL_NAME:
        raise InstallerError("SKILL_MD_INVALID_NAME", f"SKILL.md frontmatter name must be {SKILL_NAME!r}.")
    if not desc_match:
        raise InstallerError("SKILL_MD_INVALID_DESC", "SKILL.md frontmatter is missing description.")
    desc_val = desc_match.group(1).strip().strip("\"'")
    if not desc_val.startswith("Use when") or len(desc_val) > 500:
        raise InstallerError(
            "SKILL_MD_INVALID_DESC",
            "SKILL.md description must start with 'Use when' and be <= 500 characters.",
        )

    try:
        cli_src = (skill_dir / "scripts" / "teaminfo_cli.py").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError(
            "INVALID_SKILL_FILE",
            f"Failed to read scripts/teaminfo_cli.py: {exc}",
            exit_code=2,
        ) from exc
    try:
        (skill_dir / "scripts" / "teaminfo_mcp.py").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError(
            "INVALID_SKILL_FILE",
            f"Failed to read scripts/teaminfo_mcp.py: {exc}",
            exit_code=2,
        ) from exc
    ver_match = CLI_VERSION_RE.search(cli_src)
    cli_version = ver_match.group(1) if ver_match else INSTALLER_VERSION

    files_sha256: dict[str, str] = {}
    for root, dirnames, filenames in os.walk(skill_dir, followlinks=False, onerror=_raise_walk_error):
        root_path = Path(root)
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            fpath = root_path / fname
            if _safe_is_symlink(fpath, code="INVALID_SKILL_FILE", label="skill file") or not _safe_is_file(
                fpath, code="INVALID_SKILL_FILE", label="skill file"
            ):
                continue
            rel_posix = fpath.relative_to(skill_dir).as_posix()
            if _is_excluded_relpath(rel_posix):
                continue
            try:
                files_sha256[rel_posix] = _sha256_file(fpath)
            except OSError as exc:
                raise InstallerError(
                    "INVALID_SKILL_FILE",
                    f"Failed to hash skill file '{rel_posix}': {exc}",
                    exit_code=2,
                ) from exc

    return {
        "cli_version": cli_version,
        "skill_md_words": word_count,
        "files_sha256": files_sha256,
    }


def _is_windows_junction(path: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        if not path.exists():
            return False
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_reparse_tag", 0))


def _remove_path_safely(path: Path) -> None:
    try:
        if path.is_symlink():
            path.unlink()
            return
        if _is_windows_junction(path):
            path.rmdir()
            return
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    except OSError as exc:
        raise InstallerError("INSTALL_IO_ERROR", f"Failed to remove path '{path}': {exc}", exit_code=2) from exc


def _is_symlink_to_canonical(target_dir: Path, resolved_canonical: Path) -> bool:
    if not _safe_is_symlink(target_dir, code="INSTALL_IO_ERROR", label="target path"):
        return False
    try:
        return target_dir.resolve() == resolved_canonical
    except OSError:
        try:
            return Path(os.readlink(target_dir)) == resolved_canonical
        except OSError:
            return False


def _is_managed_receipt_target(
    receipt: dict[str, Any] | None,
    agent_name: str | None,
    target_dir: Path,
    expected_mode: str,
) -> bool:
    if not receipt or not isinstance(receipt.get("agent_targets"), list):
        return False
    target_str = str(target_dir)
    for item in receipt["agent_targets"]:
        if not isinstance(item, dict):
            continue
        if item.get("mode") != expected_mode:
            continue
        if agent_name is not None and item.get("agent") not in (None, agent_name):
            continue
        if item.get("path") == target_str:
            return True
    return False


def _read_junction_target(path: Path, fallback: Path | None = None) -> Path | None:
    try:
        raw = os.readlink(path)
    except OSError:
        try:
            resolved = path.resolve()
            if resolved != path:
                return resolved
        except OSError:
            pass
        return fallback
    target = Path(raw)
    if not target.is_absolute():
        target = path.parent / target
    try:
        return target.resolve()
    except OSError:
        return target


def _is_junction_to_canonical(
    target_dir: Path,
    resolved_canonical: Path,
    receipt: dict[str, Any] | None,
    agent_name: str | None,
) -> bool:
    if not _is_windows_junction(target_dir):
        return False
    try:
        link_raw = os.readlink(target_dir)
    except OSError:
        link_raw = None
    if link_raw is not None:
        link_target = Path(link_raw)
        if not link_target.is_absolute():
            link_target = target_dir.parent / link_target
        try:
            resolved_target = link_target.resolve()
        except OSError:
            resolved_target = link_target
        if resolved_target != resolved_canonical:
            return False
    else:
        try:
            resolved_target = target_dir.resolve()
        except OSError:
            resolved_target = None
        if resolved_target is not None and resolved_target != target_dir and resolved_target != resolved_canonical:
            return False
    return _is_managed_receipt_target(receipt, agent_name, target_dir, "junction")


def _link_or_copy_agent_target(
    canonical_dir: Path,
    target_dir: Path,
    *,
    force_copy: bool,
    allow_overwrite: bool,
    existing_receipt: dict[str, Any] | None = None,
    agent_name: str | None = None,
) -> str:
    try:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallerError(
            "INSTALL_IO_ERROR",
            f"Failed to prepare target directory '{target_dir.parent}': {exc}",
            exit_code=2,
        ) from exc
    resolved_canonical = _safe_resolve(canonical_dir, code="INSTALL_IO_ERROR", label="canonical skill directory")
    if _safe_is_symlink(target_dir) or _safe_exists(target_dir):
        if _safe_is_symlink(target_dir):
            if _is_symlink_to_canonical(target_dir, resolved_canonical):
                if not force_copy:
                    return "symlink"
                try:
                    target_dir.unlink()
                except OSError as exc:
                    raise InstallerError(
                        "INSTALL_IO_ERROR",
                        f"Failed to remove existing symlink '{target_dir}': {exc}",
                        exit_code=2,
                    ) from exc
            else:
                if not allow_overwrite:
                    raise InstallerError(
                        "TARGET_EXISTS",
                        f"Existing symlink at {target_dir} points elsewhere; pass --force to replace.",
                    )
                try:
                    target_dir.unlink()
                except OSError as exc:
                    raise InstallerError(
                        "INSTALL_IO_ERROR",
                        f"Failed to remove existing symlink '{target_dir}': {exc}",
                        exit_code=2,
                    ) from exc
        elif _is_windows_junction(target_dir):
            is_managed_junction = _is_junction_to_canonical(
                target_dir, resolved_canonical, existing_receipt, agent_name
            )
            if not allow_overwrite and not is_managed_junction:
                raise InstallerError(
                    "TARGET_EXISTS",
                    f"Existing junction at {target_dir} would be overwritten; pass --force to replace.",
                )
            _remove_path_safely(target_dir)
        else:
            is_managed_copy = _safe_is_dir(target_dir) and _is_managed_receipt_target(
                existing_receipt, agent_name, target_dir, "copy"
            )
            if not allow_overwrite and not is_managed_copy:
                raise InstallerError(
                    "TARGET_EXISTS",
                    f"Existing path at {target_dir} would be overwritten; pass --force to replace.",
                )
            _remove_path_safely(target_dir)

    if not force_copy:
        try:
            os.symlink(str(canonical_dir), str(target_dir), target_is_directory=True)
            return "symlink"
        except (OSError, NotImplementedError):
            if os.name != "nt":
                raise InstallerError(
                    "SYMLINK_FAILED",
                    f"Failed to create symlink {target_dir} -> {canonical_dir}; retry with --copy.",
                )

        if os.name == "nt":
            try:
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(target_dir), str(canonical_dir)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return "junction"
            except (OSError, subprocess.SubprocessError):
                pass

    try:
        shutil.copytree(
            canonical_dir,
            target_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", RECEIPT_FILENAME),
        )
    except (OSError, shutil.Error) as exc:
        raise InstallerError(
            "INSTALL_IO_ERROR",
            f"Failed to copy skill files to '{target_dir}': {exc}",
            exit_code=2,
        ) from exc
    return "copy"


def _load_receipt(canonical_dir: Path) -> dict[str, Any] | None:
    receipt_path = canonical_dir / RECEIPT_FILENAME
    if not _safe_is_file(receipt_path, code="INSTALL_IO_ERROR", label="install receipt"):
        return None
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _resolve_optional_token(
    base_url: str,
    *,
    home_dir: Path | None = None,
    home_overridden: bool | None = None,
) -> str | None:
    if home_overridden is None:
        home_overridden = home_dir is not None
    env_tok = os.environ.get("TEAMINFO_TOKEN", "").strip()
    if env_tok:
        return env_tok
    override = os.environ.get("TEAMINFO_CONFIG", "").strip()
    if override:
        cfg_path = _safe_expanduser(override, label="TEAMINFO_CONFIG")
    elif not home_overridden and os.name == "posix" and os.environ.get("XDG_CONFIG_HOME", "").strip():
        cfg_path = (
            _safe_expanduser(os.environ["XDG_CONFIG_HOME"].strip(), label="XDG_CONFIG_HOME")
            / "teaminfo"
            / "config.json"
        )
    else:
        effective_home = home_dir if home_dir is not None else _safe_home_dir()
        cfg_path = effective_home / ".config" / "teaminfo" / "config.json"
    if not _safe_is_file(cfg_path, code="INSTALL_IO_ERROR", label="config file"):
        return None
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(cfg, dict):
        return None
    profiles = cfg.get("profiles") or {}
    active = cfg.get("active_profile") or "default"
    prof = profiles.get(active) if isinstance(profiles, dict) else None
    if isinstance(prof, dict):
        prof_url = str(prof.get("url") or "").rstrip("/")
        if not prof_url or prof_url == base_url.rstrip("/"):
            tok = str(prof.get("token") or "").strip()
            if tok:
                return tok
    return None


def _fetch_server_capabilities(
    base_url: str,
    *,
    timeout: float = 15.0,
    home_dir: Path | None = None,
    home_overridden: bool | None = None,
    ca_bundle: str | None = None,
    allow_insecure_http: bool = False,
    warnings_out: list[str] | None = None,
) -> dict[str, Any]:
    cleaned = base_url.strip()
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise InstallerError(
            "INVALID_URL",
            _scrub_pat_literals(f"Invalid server URL {base_url!r}: {exc}"),
            exit_code=2,
        ) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not hostname:
        raise InstallerError(
            "INVALID_URL",
            _scrub_pat_literals(f"Invalid server URL: {base_url!r}"),
            exit_code=2,
        )
    cap_url = f"{cleaned.rstrip('/')}/api/v1/capabilities/"
    headers = {
        "Accept": "application/json",
        "User-Agent": f"teaminfo-installer/{INSTALLER_VERSION}",
    }
    token = _resolve_optional_token(cleaned, home_dir=home_dir, home_overridden=home_overridden)
    if token:
        if _is_non_loopback_http(cleaned):
            if not allow_insecure_http:
                raise InstallerError(
                    "INSECURE_HTTP_WITH_TOKEN",
                    "Refusing to send PAT token over non-loopback plain http:// URL; "
                    "use https:// or pass --allow-insecure-http.",
                    exit_code=2,
                )
            if warnings_out is not None:
                warnings_out.append("Sending PAT token over plain http:// because --allow-insecure-http was specified.")
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(cap_url, method="GET", headers=headers)
    except ValueError as exc:
        raise InstallerError(
            "INVALID_URL",
            _scrub_pat_literals(f"Invalid server URL {base_url!r}: {exc}"),
            exit_code=2,
        ) from exc
    try:
        with _open_installer_url(req, timeout=timeout, ca_bundle=ca_bundle) as resp:
            content_length_raw = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
            if content_length_raw is not None:
                try:
                    content_length = int(str(content_length_raw).strip())
                except ValueError:
                    content_length = None
                if content_length is not None and content_length > _MAX_CAPABILITIES_BYTES:
                    raise InstallerError(
                        "CAPABILITIES_TOO_LARGE",
                        f"Server /api/v1/capabilities/ size ({content_length} bytes) exceeds limit "
                        f"({_MAX_CAPABILITIES_BYTES} bytes).",
                        exit_code=2,
                    )
            chunks = bytearray()
            while True:
                chunk = resp.read(_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > _MAX_CAPABILITIES_BYTES:
                    raise InstallerError(
                        "CAPABILITIES_TOO_LARGE",
                        f"Server /api/v1/capabilities/ response exceeds limit ({_MAX_CAPABILITIES_BYTES} bytes).",
                        exit_code=2,
                    )
            raw_bytes = bytes(chunks)
    except InstallerError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in {301, 302, 303, 307, 308}:
            raise InstallerError(
                "UNSAFE_REDIRECT",
                _scrub_pat_literals(f"Refusing HTTP {exc.code} redirect from {cap_url}."),
                exit_code=2,
                details={"http_status": exc.code},
            ) from exc
        raise InstallerError(
            "CAPABILITIES_FAILED",
            _scrub_pat_literals(f"Server /api/v1/capabilities/ returned HTTP {exc.code}."),
        )
    except (UnicodeEncodeError, ValueError) as exc:
        raise InstallerError(
            "INVALID_REQUEST",
            _scrub_pat_literals(f"Invalid request for {cap_url}: {exc}"),
            exit_code=2,
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
        raise InstallerError(
            "CAPABILITIES_FAILED",
            _scrub_pat_literals(f"Failed to query {cap_url}: {exc}"),
        )
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerError(
            "CAPABILITIES_FAILED",
            _scrub_pat_literals(f"Failed to query {cap_url}: {exc}"),
        )
    if not isinstance(payload, dict):
        raise InstallerError("CAPABILITIES_INVALID", "Server /api/v1/capabilities/ returned non-object JSON.")
    return payload


def _derive_sibling_sha_url(bundle_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(bundle_url)
        _ = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise InstallerError("INVALID_URL", f"Invalid bundle URL {bundle_url!r}: {exc}", exit_code=2) from exc
    path_parts = parsed.path.rsplit("/", 1)
    prefix = path_parts[0] if len(path_parts) == 2 else ""
    new_path = f"{prefix}/SHA256SUMS" if prefix else "/SHA256SUMS"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, "", ""))


def _precheck_agent_targets(
    canonical_dir: Path,
    agent_targets: list[tuple[str, Path]],
    *,
    allow_overwrite: bool,
    existing_receipt: dict[str, Any] | None = None,
) -> None:
    if allow_overwrite:
        return
    resolved_canonical = _safe_resolve(canonical_dir, code="INSTALL_IO_ERROR", label="canonical skill directory")
    for agent_name, target_dir in agent_targets:
        if _safe_is_symlink(target_dir, code="INSTALL_IO_ERROR", label="target path"):
            if _is_symlink_to_canonical(target_dir, resolved_canonical):
                continue
            raise InstallerError(
                "TARGET_EXISTS",
                f"Existing symlink at {target_dir} points elsewhere; pass --force to replace.",
            )
        if _is_windows_junction(target_dir):
            if _is_junction_to_canonical(target_dir, resolved_canonical, existing_receipt, agent_name):
                continue
            raise InstallerError(
                "TARGET_EXISTS",
                f"Existing junction at {target_dir} would be overwritten; pass --force to replace.",
            )
        if _safe_exists(target_dir, code="INSTALL_IO_ERROR", label="target path"):
            if _safe_is_dir(
                target_dir, code="INSTALL_IO_ERROR", label="target directory"
            ) and _is_managed_receipt_target(existing_receipt, agent_name, target_dir, "copy"):
                continue
            raise InstallerError(
                "TARGET_EXISTS",
                f"Existing path at {target_dir} would be overwritten; pass --force to replace.",
            )


def _cmd_install_or_update(args: argparse.Namespace) -> dict[str, Any]:
    home_dir, home_overridden = _resolve_home_dir(args.home)
    canonical_dir = _canonical_dir_for(home_dir)
    agent_targets = _resolve_agent_targets(args.agents, home_dir, home_overridden=home_overridden)

    existing_receipt = _load_receipt(canonical_dir)
    if _safe_exists(canonical_dir) and existing_receipt is None and not args.force and not args.update:
        raise InstallerError(
            "CANONICAL_EXISTS",
            f"Directory already exists at {canonical_dir} without {RECEIPT_FILENAME}; pass --force or --update.",
        )

    allow_overwrite = bool(args.force)
    _precheck_agent_targets(
        canonical_dir,
        agent_targets,
        allow_overwrite=allow_overwrite,
        existing_receipt=existing_receipt,
    )

    try:
        canonical_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallerError(
            "INSTALL_IO_ERROR",
            f"Failed to prepare canonical directory '{canonical_dir.parent}': {exc}",
            exit_code=2,
        ) from exc
    stage_parent = canonical_dir.parent
    try:
        stage_tmp_ctx = tempfile.TemporaryDirectory(prefix=".teaminfo-stage-", dir=str(stage_parent))
    except OSError as exc:
        raise InstallerError(
            "INSTALL_IO_ERROR",
            f"Failed to create staging directory under '{stage_parent}': {exc}",
            exit_code=2,
        ) from exc
    with stage_tmp_ctx as tmp_str:
        tmp_dir = Path(tmp_str)
        stage_skill_dir = tmp_dir / SKILL_NAME
        try:
            stage_skill_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstallerError(
                "INSTALL_IO_ERROR",
                f"Failed to create staging skill directory '{stage_skill_dir}': {exc}",
                exit_code=2,
            ) from exc

        source_desc = ""
        bundle_sha256 = None

        if args.bundle_url:
            try:
                parsed_bundle_url = urllib.parse.urlsplit(args.bundle_url)
            except ValueError as exc:
                raise InstallerError(
                    "INVALID_URL",
                    f"Invalid bundle URL {args.bundle_url!r}: {exc}",
                    exit_code=2,
                ) from exc
            url_name = PurePosixPath(parsed_bundle_url.path).name or "bundle.tar.gz"
            url_lower = url_name.lower()
            if not (url_lower.endswith(".tar.gz") or url_lower.endswith(".tgz") or url_lower.endswith(".zip")):
                url_name = "bundle.tar.gz"
                url_lower = "bundle.tar.gz"
            bundle_path = tmp_dir / url_name
            _download_to_path(args.bundle_url, bundle_path, ca_bundle=args.ca_bundle)
            sha_text = None
            if not args.no_verify_sha256 and not args.expected_sha256:
                if args.sha256_file:
                    sha_text = _read_sha256sums_text(_safe_expanduser(args.sha256_file, label="SHA256SUMS file"))
                else:
                    sha_url = args.sha256_url or _derive_sibling_sha_url(args.bundle_url)
                    sha_dl = tmp_dir / "SHA256SUMS"
                    _download_to_path(
                        sha_url,
                        sha_dl,
                        max_bytes=_MAX_CAPABILITIES_BYTES,
                        ca_bundle=args.ca_bundle,
                    )
                    sha_text = _read_sha256sums_text(sha_dl, label="downloaded SHA256SUMS")
            bundle_sha256 = _verify_bundle_sha256(
                bundle_path,
                expected_sha256=args.expected_sha256,
                sha256_text=sha_text,
                no_verify=args.no_verify_sha256,
            )
            if url_lower.endswith(".zip"):
                _extract_zip_safely(bundle_path, stage_skill_dir)
            else:
                _extract_tar_safely(bundle_path, stage_skill_dir)
            source_desc = args.bundle_url
        elif args.bundle:
            bundle_path = _safe_resolve(
                _safe_expanduser(args.bundle, label="bundle archive"),
                code="INVALID_BUNDLE",
                label="bundle archive",
            )
            if not _safe_is_file(bundle_path, code="INVALID_BUNDLE", label="bundle archive"):
                raise InstallerError("BUNDLE_NOT_FOUND", f"Bundle archive not found: {bundle_path}")
            sha_file = (
                _safe_resolve(
                    _safe_expanduser(args.sha256_file, label="SHA256SUMS file"),
                    code="INVALID_SHA256SUMS",
                    label="SHA256SUMS file",
                )
                if args.sha256_file
                else None
            )
            bundle_sha256 = _verify_bundle_sha256(
                bundle_path,
                expected_sha256=args.expected_sha256,
                sha256_file=sha_file,
                no_verify=args.no_verify_sha256,
            )
            lower_name = bundle_path.name.lower()
            if lower_name.endswith(".zip"):
                _extract_zip_safely(bundle_path, stage_skill_dir)
            elif lower_name.endswith(".tar.gz") or lower_name.endswith(".tgz"):
                _extract_tar_safely(bundle_path, stage_skill_dir)
            else:
                raise InstallerError(
                    "UNSUPPORTED_BUNDLE",
                    f"Unsupported bundle extension for {bundle_path.name!r}; expected .tar.gz, .tgz, or .zip.",
                )
            source_desc = str(bundle_path)
        else:
            source_dir = (
                _safe_resolve(
                    _safe_expanduser(args.source, label="skill source directory"),
                    code="INVALID_SOURCE",
                    label="skill source directory",
                )
                if args.source
                else _safe_resolve(Path(__file__), code="INVALID_SOURCE", label="installer script").parent.parent
            )
            _copy_source_safely(source_dir, stage_skill_dir)
            source_desc = str(source_dir)

        meta = _validate_skill_tree(stage_skill_dir)

        # Install atomically into canonical_dir + all agent targets + receipt inside staging lifetime
        backup_dir = tmp_dir / "previous-canonical"
        canonical_symlink_target: str | None = None
        try:
            if _safe_is_symlink(canonical_dir):
                canonical_symlink_target = os.readlink(canonical_dir)
                canonical_dir.unlink()
            elif _safe_exists(canonical_dir):
                shutil.move(str(canonical_dir), str(backup_dir))
            try:
                shutil.move(str(stage_skill_dir), str(canonical_dir))
            except Exception:
                if canonical_symlink_target is not None and not _safe_is_symlink(canonical_dir):
                    os.symlink(canonical_symlink_target, str(canonical_dir), target_is_directory=True)
                elif backup_dir.exists() and not canonical_dir.exists():
                    shutil.move(str(backup_dir), str(canonical_dir))
                raise
        except (OSError, shutil.Error) as exc:
            raise InstallerError(
                "INSTALL_IO_ERROR",
                f"Failed to install skill into '{canonical_dir}': {exc}",
                exit_code=2,
            ) from exc

        allow_overwrite = bool(args.force)
        target_backups_dir = tmp_dir / "target-backups"
        target_backups: list[tuple[Path, str, Any]] = []
        created_targets: list[Path] = []
        recorded_targets: list[dict[str, str]] = []
        try:
            for idx, (agent_name, target_path) in enumerate(agent_targets):
                if _safe_is_symlink(target_path):
                    link_raw = os.readlink(target_path)
                    target_backups.append((target_path, "symlink", link_raw))
                    target_path.unlink()
                elif _is_windows_junction(target_path):
                    j_target = _read_junction_target(target_path, canonical_dir)
                    target_backups.append((target_path, "junction", j_target))
                    target_path.rmdir()
                elif _safe_exists(target_path):
                    target_backups_dir.mkdir(parents=True, exist_ok=True)
                    bak_path = target_backups_dir / f"target_{idx}"
                    shutil.move(str(target_path), str(bak_path))
                    target_backups.append((target_path, "path", bak_path))

                created_targets.append(target_path)
                mode = _link_or_copy_agent_target(
                    canonical_dir,
                    target_path,
                    force_copy=bool(args.copy),
                    allow_overwrite=allow_overwrite,
                    existing_receipt=existing_receipt,
                    agent_name=agent_name,
                )
                recorded_targets.append({"agent": agent_name, "path": str(target_path), "mode": mode})

            receipt = {
                "installer_version": INSTALLER_VERSION,
                "skill_name": SKILL_NAME,
                "skill_version": meta["cli_version"],
                "skill_md_words": meta["skill_md_words"],
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": source_desc,
                "bundle_sha256": bundle_sha256,
                "canonical_dir": str(canonical_dir),
                "files_sha256": meta["files_sha256"],
                "agent_targets": recorded_targets,
            }
            (canonical_dir / RECEIPT_FILENAME).write_text(
                json.dumps(receipt, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:
            for created_path in reversed(created_targets):
                try:
                    _remove_path_safely(created_path)
                except InstallerError:
                    pass
            for orig_path, bak_kind, bak_val in reversed(target_backups):
                try:
                    orig_path.parent.mkdir(parents=True, exist_ok=True)
                    if bak_kind == "symlink":
                        os.symlink(str(bak_val), str(orig_path), target_is_directory=True)
                    elif bak_kind == "junction" and bak_val is not None:
                        subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(orig_path), str(bak_val)],
                            check=False,
                            capture_output=True,
                            text=True,
                        )
                    elif bak_kind == "path" and Path(bak_val).exists():
                        shutil.move(str(bak_val), str(orig_path))
                except OSError:
                    pass
            try:
                if _safe_is_symlink(canonical_dir) or _safe_exists(canonical_dir):
                    _remove_path_safely(canonical_dir)
                if canonical_symlink_target is not None:
                    os.symlink(canonical_symlink_target, str(canonical_dir), target_is_directory=True)
                elif backup_dir.exists():
                    shutil.move(str(backup_dir), str(canonical_dir))
            except (OSError, shutil.Error, InstallerError):
                pass
            if isinstance(exc, InstallerError):
                raise
            raise InstallerError(
                "INSTALL_IO_ERROR",
                f"Failed to complete atomic skill installation: {exc}",
                exit_code=2,
            ) from exc

        # Prune stale agent targets only after new targets and receipt succeed
        new_target_paths = {str(p) for _, p in agent_targets}
        if existing_receipt and isinstance(existing_receipt.get("agent_targets"), list):
            resolved_canonical = _safe_resolve(
                canonical_dir, code="INSTALL_IO_ERROR", label="canonical skill directory"
            )
            for old_item in existing_receipt["agent_targets"]:
                if not isinstance(old_item, dict):
                    continue
                old_path_str = old_item.get("path")
                if not old_path_str or str(old_path_str) in new_target_paths:
                    continue
                old_path = Path(str(old_path_str))
                old_agent = old_item.get("agent")
                old_mode = old_item.get("mode")
                try:
                    if _safe_is_symlink(old_path):
                        if _is_symlink_to_canonical(old_path, resolved_canonical):
                            old_path.unlink()
                    elif _is_windows_junction(old_path):
                        if _is_junction_to_canonical(old_path, resolved_canonical, existing_receipt, old_agent):
                            old_path.rmdir()
                    elif old_mode == "copy" and _safe_is_dir(old_path):
                        if _is_managed_receipt_target(existing_receipt, old_agent, old_path, "copy"):
                            _remove_path_safely(old_path)
                except OSError:
                    pass

    return {
        "action": "update" if args.update else "install",
        "skill_name": SKILL_NAME,
        "skill_version": meta["cli_version"],
        "canonical_dir": str(canonical_dir),
        "file_count": len(meta["files_sha256"]),
        "bundle_sha256": bundle_sha256,
        "agent_targets": recorded_targets,
    }


def _cmd_uninstall(args: argparse.Namespace) -> dict[str, Any]:
    home_dir, home_overridden = _resolve_home_dir(args.home)
    canonical_dir = _canonical_dir_for(home_dir)
    receipt = _load_receipt(canonical_dir)

    candidate_targets: list[tuple[str, Path]] = []
    seen_paths: set[str] = set()
    if receipt and isinstance(receipt.get("agent_targets"), list):
        for item in receipt["agent_targets"]:
            if isinstance(item, dict) and item.get("path"):
                p = Path(str(item["path"]))
                seen_paths.add(str(p))
                candidate_targets.append((str(item.get("agent") or "custom"), p))
    for agent_name, target_path in _resolve_agent_targets(args.agents, home_dir, home_overridden=home_overridden):
        if str(target_path) not in seen_paths:
            seen_paths.add(str(target_path))
            candidate_targets.append((agent_name, target_path))

    removed_targets: list[dict[str, str]] = []
    for agent_name, target_path in candidate_targets:
        if _safe_is_symlink(target_path):
            try:
                points_here = target_path.resolve() == canonical_dir.resolve()
            except OSError:
                try:
                    points_here = str(os.readlink(target_path)) == str(canonical_dir)
                except OSError:
                    points_here = False
            if points_here or args.force:
                try:
                    target_path.unlink()
                except OSError as exc:
                    raise InstallerError(
                        "INSTALL_IO_ERROR",
                        f"Failed to remove symlink '{target_path}': {exc}",
                        exit_code=2,
                    ) from exc
                removed_targets.append({"agent": agent_name, "path": str(target_path), "mode": "symlink"})
        elif _is_windows_junction(target_path):
            resolved_canonical = (
                _safe_resolve(canonical_dir, code="INSTALL_IO_ERROR", label="canonical skill directory")
                if _safe_exists(canonical_dir) or _safe_is_symlink(canonical_dir)
                else canonical_dir
            )
            if _is_junction_to_canonical(target_path, resolved_canonical, receipt, agent_name) or args.force:
                try:
                    target_path.rmdir()
                except OSError as exc:
                    raise InstallerError(
                        "INSTALL_IO_ERROR",
                        f"Failed to remove junction '{target_path}': {exc}",
                        exit_code=2,
                    ) from exc
                removed_targets.append({"agent": agent_name, "path": str(target_path), "mode": "junction"})
        elif _safe_exists(target_path):
            is_managed_copy = False
            if receipt and isinstance(receipt.get("agent_targets"), list):
                for item in receipt["agent_targets"]:
                    if isinstance(item, dict) and item.get("path") == str(target_path) and item.get("mode") == "copy":
                        is_managed_copy = True
                        break
            if is_managed_copy or args.force:
                _remove_path_safely(target_path)
                removed_targets.append({"agent": agent_name, "path": str(target_path), "mode": "copy"})

    removed_canonical = False
    if _safe_exists(canonical_dir) or _safe_is_symlink(canonical_dir):
        _remove_path_safely(canonical_dir)
        removed_canonical = True

    return {
        "action": "uninstall",
        "skill_name": SKILL_NAME,
        "canonical_dir": str(canonical_dir),
        "removed_canonical": removed_canonical,
        "removed_targets": removed_targets,
    }


def _cmd_check(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    home_dir, home_overridden = _resolve_home_dir(args.home)
    canonical_dir = _canonical_dir_for(home_dir)
    if not _safe_is_dir(canonical_dir):
        raise InstallerError("NOT_INSTALLED", f"Skill is not installed at {canonical_dir}.")

    meta = _validate_skill_tree(canonical_dir)
    receipt = _load_receipt(canonical_dir)
    integrity_errors: list[str] = []

    if receipt and isinstance(receipt.get("files_sha256"), dict) and receipt["files_sha256"]:
        expected_files: dict[str, str] = receipt["files_sha256"]
        for rel_posix, expected_hash in expected_files.items():
            fpath = canonical_dir / rel_posix
            if not _safe_is_file(fpath):
                integrity_errors.append(f"missing:{rel_posix}")
                continue
            try:
                actual_hash = _sha256_file(fpath)
            except OSError as exc:
                raise InstallerError("INSTALL_IO_ERROR", f"Failed to read '{fpath}': {exc}", exit_code=2) from exc
            if actual_hash != expected_hash:
                integrity_errors.append(f"modified:{rel_posix}")
        extra_files = sorted(set(meta["files_sha256"].keys()) - set(expected_files.keys()))
        for rel_posix in extra_files:
            integrity_errors.append(f"unexpected:{rel_posix}")
    else:
        integrity_errors.append("missing_or_invalid_receipt")

    local_sha_file = (
        _safe_resolve(
            _safe_expanduser(args.sha256_file, label="SHA256SUMS file"),
            code="INVALID_SHA256SUMS",
            label="SHA256SUMS file",
        )
        if args.sha256_file
        else None
    )
    if local_sha_file is not None and args.bundle:
        _verify_bundle_sha256(
            _safe_resolve(
                _safe_expanduser(args.bundle, label="bundle archive"),
                code="INVALID_BUNDLE",
                label="bundle archive",
            ),
            sha256_file=local_sha_file,
        )
    elif local_sha_file is not None:
        if not _safe_is_file(local_sha_file, code="INVALID_SHA256SUMS", label="SHA256SUMS file"):
            raise InstallerError("SHA256_FILE_NOT_FOUND", f"SHA256SUMS file not found: {local_sha_file}")
        parsed_sums = _parse_sha256sums(_read_sha256sums_text(local_sha_file))
        archive_suffixes = (".tar.gz", ".tgz", ".zip")
        if all(rel.lower().endswith(archive_suffixes) for rel in parsed_sums):
            raise InstallerError(
                "BUNDLE_REQUIRED",
                "--sha256-file contains bundle checksums; pass --bundle alongside --sha256-file.",
                exit_code=2,
            )
        resolved_canonical_root = _safe_resolve(
            canonical_dir, code="INSTALL_IO_ERROR", label="canonical skill directory"
        )
        for rel_posix, expected_hash in parsed_sums.items():
            candidate = _safe_resolve(canonical_dir / rel_posix, code="INVALID_SHA256SUMS", label="checksum target")
            if resolved_canonical_root not in candidate.parents:
                raise InstallerError("INVALID_SHA256SUMS", f"Path traversal detected in SHA256SUMS: {rel_posix!r}")
            if not _safe_is_file(candidate, code="INVALID_SHA256SUMS", label="checksum target"):
                integrity_errors.append(f"sha256sums_missing:{rel_posix}")
                continue
            try:
                if _sha256_file(candidate) != expected_hash:
                    integrity_errors.append(f"sha256sums_mismatch:{rel_posix}")
            except OSError as exc:
                raise InstallerError("INSTALL_IO_ERROR", f"Failed to read '{candidate}': {exc}", exit_code=2) from exc
        for rel_posix in sorted(meta["files_sha256"]):
            if rel_posix not in parsed_sums:
                integrity_errors.append(f"sha256sums_missing:{rel_posix}")

    if integrity_errors:
        raise InstallerError(
            "INTEGRITY_FAILED",
            f"Installed files failed integrity verification: {', '.join(integrity_errors)}",
            details={"errors": integrity_errors},
        )

    target_checks: list[dict[str, Any]] = []
    targets = _resolve_agent_targets(args.agents, home_dir, home_overridden=home_overridden)
    for agent_name, target_path in targets:
        if _safe_is_symlink(target_path):
            try:
                ok = target_path.resolve() == canonical_dir.resolve()
            except OSError:
                ok = False
            target_checks.append({"agent": agent_name, "path": str(target_path), "mode": "symlink", "ok": ok})
        elif _is_windows_junction(target_path):
            ok = _is_junction_to_canonical(target_path, canonical_dir.resolve(), receipt, agent_name)
            target_checks.append({"agent": agent_name, "path": str(target_path), "mode": "junction", "ok": ok})
        elif _safe_is_dir(target_path):
            ok = True
            for rel_posix, expected_hash in meta["files_sha256"].items():
                copied = target_path / rel_posix
                try:
                    if not copied.is_file() or _sha256_file(copied) != expected_hash:
                        ok = False
                        break
                except OSError:
                    ok = False
                    break
            target_checks.append({"agent": agent_name, "path": str(target_path), "mode": "copy", "ok": ok})
        else:
            target_checks.append({"agent": agent_name, "path": str(target_path), "mode": "missing", "ok": False})

    broken_targets = [t for t in target_checks if not t["ok"]]
    if broken_targets:
        raise InstallerError(
            "AGENT_TARGETS_INVALID",
            "One or more agent skill targets are missing or out of sync: "
            + ", ".join(f"{t['agent']}({t['mode']})" for t in broken_targets),
            details={"targets": target_checks},
        )

    warnings: list[str] = []
    server_info: dict[str, Any] | None = None
    version_drift = False
    target_url = (args.url or os.environ.get("TEAMINFO_URL", "")).strip()
    if target_url:
        caps = _fetch_server_capabilities(
            target_url,
            home_dir=home_dir,
            home_overridden=home_overridden,
            ca_bundle=args.ca_bundle,
            allow_insecure_http=bool(args.allow_insecure_http),
            warnings_out=warnings,
        )
        server_skill_version = str(caps.get("skill_version") or "0.0.0")
        min_skill_version = str(caps.get("min_skill_version") or "0.0.0")
        local_version = meta["cli_version"]
        if _parse_semver(local_version) < _parse_semver(min_skill_version):
            raise InstallerError(
                "SKILL_VERSION_INCOMPATIBLE",
                f"Installed skill version {local_version} is below server minimum compatible version {min_skill_version}.",
                details={
                    "installed_version": local_version,
                    "skill_version": server_skill_version,
                    "min_skill_version": min_skill_version,
                },
            )
        if local_version != server_skill_version:
            version_drift = True
            warnings.append(
                f"Installed skill version {local_version} differs from server skill_version {server_skill_version}."
            )
        server_info = {
            "url": target_url.rstrip("/"),
            "server_version": caps.get("server_version"),
            "skill_version": server_skill_version,
            "min_skill_version": min_skill_version,
            "version_drift": version_drift,
        }

    exit_code = 2 if (version_drift and args.strict) else 0
    report = {
        "action": "check",
        "ok": exit_code == 0,
        "skill_name": SKILL_NAME,
        "skill_version": meta["cli_version"],
        "skill_md_words": meta["skill_md_words"],
        "canonical_dir": str(canonical_dir),
        "file_count": len(meta["files_sha256"]),
        "agent_targets": target_checks,
        "server": server_info,
        "version_drift": version_drift,
        "warnings": warnings,
    }
    return exit_code, report


def _build_parser() -> _StrictArgumentParser:
    parser = _StrictArgumentParser(
        prog="python3 scripts/install.py",
        description="Install, verify, update, or uninstall the TeamInfo Agent Skill across AI coding agents.",
    )
    parser.add_argument("--home", help="Override user home directory (defaults to Path.home()).")
    parser.add_argument(
        "--agents",
        default="all",
        help="Comma-separated agents (claude,codex,gemini,cursor,antigravity,opencode,all,none). Default: all.",
    )
    parser.add_argument("--source", help="Path to unpacked teaminfo-library/ skill directory.")
    parser.add_argument("--bundle", help="Path to local bundle.tar.gz / .tgz / bundle.zip archive.")
    parser.add_argument("--sha256-file", help="Path to SHA256SUMS file for bundle verification.")
    parser.add_argument("--expected-sha256", help="Expected 64-char hex SHA-256 digest for bundle.")
    parser.add_argument("--bundle-url", help="HTTP(S) URL of bundle.tar.gz or bundle.zip.")
    parser.add_argument("--sha256-url", help="HTTP(S) URL of SHA256SUMS file.")
    parser.add_argument("--no-verify-sha256", action="store_true", help="Skip SHA-256 verification for bundle.")
    parser.add_argument("--url", help="TeamInfo base URL for /api/v1/capabilities/ drift check with --check.")
    parser.add_argument("--ca-bundle", help="Path to custom CA certificate bundle (.pem) for HTTPS requests.")
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="Allow sending Bearer token over non-loopback plain http:// during --check.",
    )
    parser.add_argument("--copy", action="store_true", help="Copy files to agent directories instead of symlinking.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing unmanaged target directories.")
    parser.add_argument("--update", action="store_true", help="Update existing installation and refresh agent links.")
    parser.add_argument("--uninstall", action="store_true", help="Remove TeamInfo skill from canonical and agent dirs.")
    parser.add_argument("--check", action="store_true", help="Verify installed files, checksums, and agent links.")
    parser.add_argument("--strict", action="store_true", help="Treat server skill_version drift as failure on --check.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument("--version", action="store_true", help="Print installer version and exit.")
    return parser


def _emit_human(result: dict[str, Any]) -> None:
    result = _sanitize_surrogates_for_output(result)
    action = result.get("action")
    if action in ("install", "update"):
        verb = "Updated" if action == "update" else "Installed"
        sys.stdout.write(
            f"{verb} {result['skill_name']} v{result['skill_version']} -> {result['canonical_dir']} "
            f"({result['file_count']} files)\n"
        )
        for target in result.get("agent_targets") or []:
            sys.stdout.write(f"  - {target['agent']}: {target['path']} ({target['mode']})\n")
    elif action == "uninstall":
        sys.stdout.write(
            f"Uninstalled {result['skill_name']} (canonical removed={result['removed_canonical']}, "
            f"targets removed={len(result.get('removed_targets') or [])})\n"
        )
    elif action == "check":
        sys.stdout.write(
            f"Check OK={result['ok']}: {result['skill_name']} v{result['skill_version']} "
            f"({result['file_count']} files, SKILL.md {result['skill_md_words']} words)\n"
        )
        for warning in result.get("warnings") or []:
            sys.stderr.write(f"WARNING: {warning}\n")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in raw_argv
    try:
        _reject_secret_cli_flags(raw_argv)
        parser = _build_parser()
        args = parser.parse_args(raw_argv)
        if args.version:
            if args.json:
                sys.stdout.write(json.dumps({"installer_version": INSTALLER_VERSION, "skill": SKILL_NAME}) + "\n")
            else:
                sys.stdout.write(f"teaminfo-installer {INSTALLER_VERSION}\n")
            return 0

        selected_modes = sum(bool(flag) for flag in (args.uninstall, args.check, args.update))
        if selected_modes > 1:
            raise InstallerError("CONFLICTING_MODES", "Specify only one of --update, --uninstall, or --check.")

        if args.uninstall:
            result = _cmd_uninstall(args)
            exit_code = 0
        elif args.check:
            exit_code, result = _cmd_check(args)
        else:
            result = _cmd_install_or_update(args)
            exit_code = 0

        safe_result = _sanitize_surrogates_for_output(result)
        if args.json:
            sys.stdout.write(json.dumps(safe_result, ensure_ascii=False, indent=2) + "\n")
        else:
            _emit_human(safe_result)
        return exit_code
    except InstallerError as exc:
        safe_message = _sanitize_surrogates_for_output(_scrub_pat_literals(exc.message))
        safe_details = _sanitize_surrogates_for_output(_scrub_pat_literals(exc.details))
        if json_requested:
            sys.stderr.write(
                json.dumps(
                    {"error": {"code": exc.code, "message": safe_message, "details": safe_details}},
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            sys.stderr.write(f"ERROR [{exc.code}]: {safe_message}\n")
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
