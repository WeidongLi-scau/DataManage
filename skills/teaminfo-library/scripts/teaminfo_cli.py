#!/usr/bin/env python3
"""Zero-dependency CLI for TeamInfo Agent API v1 (Python 3.9+ stdlib)."""

from __future__ import annotations

import argparse
import collections
import contextvars
import getpass
import hashlib
import http.client
import io
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import warnings

CLI_VERSION = "1.0.0"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_CONFLICT = 5
EXIT_NETWORK = 6

_DEFAULT_TIMEOUT = 30.0
_DOWNLOAD_CHUNK_SIZE = 65536
_DEFAULT_CHUNKED_PART_SIZE = 20 * 1024 * 1024
_CHECK_HASH_BATCH_SIZE = 200
_MAX_RETRY_WAIT_SECONDS = 5.0
_MAX_TOTAL_RETRY_SLEEP = 5.0
_MAX_RETRIES = 3
_MAX_POOL_PER_HOST = 4
_MAX_POOL_KEYS = 16
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ACTIVE_CA_BUNDLE: contextvars.ContextVar[str | None] = contextvars.ContextVar("active_ca_bundle", default=None)
_CONN_POOL_LOCK = threading.Lock()
_CONN_POOL: dict[tuple[str, str, int, str | None], collections.deque[http.client.HTTPConnection]] = {}
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_RECORD_TYPE_CHOICES = ("material", "publication", "patent", "project", "thesis", "code_data", "teaching")
_RELATION_TYPE_CHOICES = (
    "paper_dataset",
    "paper_code",
    "paper_slides",
    "thesis_code",
    "thesis_slides",
    "project_doc",
    "patent_paper",
    "patent_transfer",
    "course_material",
    "cites",
    "extends",
    "rebuttal",
    "supersedes",
    "related",
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PAT_LITERAL_RE = re.compile(r"ti_pat_[A-Za-z0-9_\-\u0080-\uffff]+")


def _scrub_pat_literals(value: Any) -> Any:
    if isinstance(value, str):
        return PAT_LITERAL_RE.sub("ti_pat_[REDACTED]", value)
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


def _validate_no_surrogates(value: Any, *, label: str = "input") -> None:
    if isinstance(value, str):
        if _has_surrogates(value):
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ENCODING",
                f"Invalid UTF-8 encoding in {label}: input contains lone surrogate characters.",
            )
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_no_surrogates(item, label=label)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _validate_no_surrogates(k, label=f"{label} key")
            _validate_no_surrogates(v, label=label)


def _sanitize_argparse_message(message: str) -> str:
    sanitized = PAT_LITERAL_RE.sub("ti_pat_[REDACTED]", message)
    sanitized = re.sub(
        r"(-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*)=([^\s]+)",
        lambda m: f"{m.group(1)}={'ti_pat_[REDACTED]' if 'ti_pat_[REDACTED]' in m.group(2) else '[REDACTED]'}",
        sanitized,
    )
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
                    flag_part, val_part = tok.split("=", 1)
                    redacted_tokens.append(
                        f"{flag_part}={'ti_pat_[REDACTED]' if 'ti_pat_[REDACTED]' in val_part else '[REDACTED]'}"
                    )
                else:
                    redacted_tokens.append(tok)
            else:
                redacted_tokens.append("ti_pat_[REDACTED]" if "ti_pat_[REDACTED]" in tok else "[REDACTED]")
        sanitized = f"{head}{prefix} {' '.join(redacted_tokens)}"
    return sanitized


class CLIError(Exception):
    """Structured CLI error mapped to stable exit code."""

    def __init__(
        self,
        exit_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.message = message
        self.details = details if details is not None else {}


class _CLIArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that formats usage errors to stderr via CLIError."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:  # type: ignore[override]
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", _sanitize_argparse_message(message))


def _mask_token(token: str) -> str:
    cleaned = token.strip()
    if not cleaned:
        return "***"
    if cleaned.startswith("ti_pat_") and len(cleaned) >= 15:
        return f"{cleaned[:15]}_***"
    if len(cleaned) > 6:
        return f"{cleaned[:6]}_***"
    return "***"


def _parse_semver(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(raw or "").strip().lstrip("v").split("."):
        m = re.match(r"^(\d+)", piece)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts) if parts else (0,)


def _validate_base_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    if not cleaned:
        raise CLIError(EXIT_USAGE, "INVALID_URL", "Server URL cannot be empty.")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise CLIError(
            EXIT_USAGE,
            "INVALID_URL",
            f"Unsupported server URL {raw_url!r}: {exc}",
            details={"url": raw_url},
        ) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not hostname:
        raise CLIError(
            EXIT_USAGE,
            "INVALID_URL",
            f"Unsupported server URL {raw_url!r}; expected http:// or https:// with a host.",
            details={"url": raw_url},
        )
    return cleaned.rstrip("/")


def _is_non_loopback_http(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme.lower() != "http":
        return False
    host = (hostname or "").strip().lower().rstrip(".")
    return host not in _LOOPBACK_HOSTS


def _is_insecure_http_allowed(args: argparse.Namespace) -> bool:
    if bool(getattr(args, "allow_insecure_http", False)):
        return True
    env_val = os.environ.get("TEAMINFO_ALLOW_INSECURE_HTTP", "").strip().lower()
    return env_val in ("1", "true", "yes")


def _safe_expanduser(raw_path: str | Path, *, code: str = "INVALID_PATH", label: str = "path") -> Path:
    try:
        return Path(raw_path).expanduser()
    except (RuntimeError, OSError) as exc:
        raise CLIError(EXIT_USAGE, code, f"Failed to expand {label} '{raw_path}': {exc}") from exc


def _safe_home_dir() -> Path:
    try:
        return Path.home()
    except (RuntimeError, OSError) as exc:
        raise CLIError(EXIT_USAGE, "INVALID_PATH", f"Failed to determine user home directory: {exc}") from exc


def _get_config_path() -> Path:
    override = os.environ.get("TEAMINFO_CONFIG", "").strip()
    if override:
        return _safe_expanduser(override, label="TEAMINFO_CONFIG")
    if os.name == "posix":
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            return _safe_expanduser(xdg, label="XDG_CONFIG_HOME") / "teaminfo" / "config.json"
    return _safe_home_dir() / ".config" / "teaminfo" / "config.json"


def _safe_path_exists(path: Path, *, code: str = "FILE_READ_ERROR", label: str = "path") -> bool:
    try:
        return path.exists()
    except OSError as exc:
        raise CLIError(EXIT_USAGE, code, f"Failed to access {label} '{path}': {exc}") from exc


def _safe_path_is_file(path: Path, *, code: str = "FILE_READ_ERROR", label: str = "file") -> bool:
    try:
        return path.is_file()
    except OSError as exc:
        raise CLIError(EXIT_USAGE, code, f"Failed to access {label} '{path}': {exc}") from exc


def _safe_path_stat(path: Path, *, code: str = "FILE_READ_ERROR", label: str = "path") -> os.stat_result:
    try:
        return path.stat()
    except OSError as exc:
        raise CLIError(EXIT_USAGE, code, f"Failed to stat {label} '{path}': {exc}") from exc


def _inspect_config_permissions(config_path: Path) -> tuple[bool, str | None]:
    if os.name != "posix" or not _safe_path_exists(config_path, code="INVALID_CONFIG", label="config file"):
        return False, None
    mode = stat.S_IMODE(_safe_path_stat(config_path, code="INVALID_CONFIG", label="config file").st_mode)
    insecure = (mode & 0o077) != 0
    return insecure, oct(mode)


def _load_config(config_path: Path, *, warn_insecure: bool = True) -> dict[str, Any]:
    if not _safe_path_exists(config_path, code="INVALID_CONFIG", label="config file"):
        return {"active_profile": "default", "profiles": {}}
    insecure, mode_str = _inspect_config_permissions(config_path)
    if insecure and warn_insecure:
        sys.stderr.write(
            _sanitize_surrogates_for_output(
                f"WARNING: Config file '{config_path}' has insecure permissions ({mode_str}); "
                "expected 0600 (run: chmod 600).\n"
            )
        )
    try:
        raw = config_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CLIError(
            EXIT_USAGE,
            "INVALID_CONFIG",
            f"Failed to read config file '{config_path}': {exc}",
        )
    if not isinstance(data, dict):
        raise CLIError(EXIT_USAGE, "INVALID_CONFIG", f"Config file '{config_path}' must contain a JSON object.")
    profiles = data.get("profiles")
    if profiles is None:
        data["profiles"] = {}
    elif not isinstance(profiles, dict):
        raise CLIError(EXIT_USAGE, "INVALID_CONFIG", "Config 'profiles' must be a JSON object.")
    return data


def _save_config(config_path: Path, data: dict[str, Any]) -> None:
    _validate_no_surrogates(data, label="config data")
    parent = config_path.parent
    tmp_path: str | None = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(parent, 0o700)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(parent),
            prefix=".teaminfo-config-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
        tmp_path = None
    except (OSError, UnicodeEncodeError, ValueError) as exc:
        raise CLIError(EXIT_USAGE, "CONFIG_WRITE_ERROR", f"Failed to write config '{config_path}': {exc}") from exc
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_credentials(
    args: argparse.Namespace,
    *,
    warn_insecure: bool = True,
) -> dict[str, Any]:
    config_path = _get_config_path()
    config_exists = _safe_path_exists(config_path, code="INVALID_CONFIG", label="config file")
    json_mode = bool(getattr(args, "json", False))
    config_data = _load_config(config_path, warn_insecure=warn_insecure and not json_mode)
    profiles = config_data.get("profiles", {})

    cli_profile = getattr(args, "profile", None)
    if cli_profile is not None:
        profile_name = cli_profile.strip()
        if not profile_name:
            raise CLIError(EXIT_USAGE, "INVALID_PROFILE", "Profile name cannot be empty.")
    else:
        profile_name = (
            os.environ.get("TEAMINFO_PROFILE", "").strip()
            or str(config_data.get("active_profile") or "default").strip()
            or "default"
        )
    _validate_no_surrogates(profile_name, label="profile name")
    profile_entry = profiles.get(profile_name) if isinstance(profiles.get(profile_name), dict) else {}

    cli_url = getattr(args, "url", None)
    env_url = os.environ.get("TEAMINFO_URL", "").strip()
    cfg_url = str(profile_entry.get("url") or "").strip() if profile_entry else ""

    if cli_url is not None:
        base_url = _validate_base_url(cli_url)
        url_source = "flag"
    elif env_url:
        base_url = _validate_base_url(env_url)
        url_source = "env"
    elif cfg_url:
        base_url = _validate_base_url(cfg_url)
        url_source = "config"
    else:
        raise CLIError(
            EXIT_AUTH,
            "CREDENTIALS_MISSING",
            "Missing TeamInfo server URL. Set TEAMINFO_URL, pass --url, or run 'login'.",
        )

    env_token = os.environ.get("TEAMINFO_TOKEN", "").strip()
    cfg_token = str(profile_entry.get("token") or "").strip() if profile_entry else ""
    if env_token:
        token = env_token
        token_source = "env"
    elif cfg_token:
        token = cfg_token
        token_source = "config"
    else:
        raise CLIError(
            EXIT_AUTH,
            "CREDENTIALS_MISSING",
            "Missing TeamInfo PAT token. Set TEAMINFO_TOKEN or run 'login'.",
        )

    if url_source == "env" and token_source == "env":
        source = "env"
    elif url_source == "config" and token_source == "config":
        source = f"config:{config_path}"
    else:
        source = f"url:{url_source},token:{token_source}"

    if _is_non_loopback_http(base_url) and not _is_insecure_http_allowed(args):
        raise CLIError(
            EXIT_USAGE,
            "INSECURE_HTTP_WITH_TOKEN",
            "Refusing to send PAT token over non-loopback plain http:// URL; "
            "use https://, pass --allow-insecure-http, or set TEAMINFO_ALLOW_INSECURE_HTTP=1.",
            details={"url": base_url},
        )

    return {
        "base_url": base_url,
        "token": token,
        "masked_token": _mask_token(token),
        "profile": profile_name,
        "source": source,
        "url_source": url_source,
        "token_source": token_source,
        "config_path": config_path,
        "config_exists": config_exists,
    }


def _map_http_status_to_exit(status: int, error_code: str = "") -> int:
    if status in (400, 405, 413, 416):
        return EXIT_USAGE
    if status in (401, 403) or error_code in ("AUTH_INVALID", "SCOPE_INSUFFICIENT", "PERMISSION_DENIED"):
        return EXIT_AUTH
    if status == 404 or error_code == "NOT_FOUND":
        return EXIT_NOT_FOUND
    if status == 409 or error_code in ("CONFLICT_OPTIMISTIC_LOCK", "HASH_DUPLICATE"):
        return EXIT_CONFLICT
    if status == 429 or status >= 500 or error_code in ("RATE_LIMITED", "INTERNAL_ERROR"):
        return EXIT_NETWORK
    if 400 <= status < 500:
        return EXIT_USAGE
    return EXIT_NETWORK


def _build_http_error(
    status: int,
    reason: str,
    headers: Any,
    raw_body: bytes,
) -> CLIError:
    text_body = raw_body.decode("utf-8", errors="replace").strip()
    retry_after = headers.get("Retry-After") if headers else None

    if text_body:
        try:
            parsed = json.loads(text_body)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                err_obj = parsed["error"]
                default_code = "RATE_LIMITED" if status == 429 else f"HTTP_{status}"
                code = str(err_obj.get("code") or default_code)
                message = str(err_obj.get("message") or f"HTTP {status}")
                details = err_obj.get("details")
                if not isinstance(details, dict):
                    details = {}
                if retry_after and "retry_after" not in details:
                    details["retry_after"] = retry_after
                return CLIError(_map_http_status_to_exit(status, code), code, message, details=details)
        except json.JSONDecodeError:
            pass

    code = "RATE_LIMITED" if status == 429 else f"HTTP_{status}"
    msg = f"HTTP {status}: {text_body or reason}"
    details: dict[str, Any] = {"http_status": status}
    if retry_after:
        details["retry_after"] = retry_after
    return CLIError(_map_http_status_to_exit(status, code), code, msg, details=details)


def _parse_http_error(exc: urllib.error.HTTPError) -> CLIError:
    status = exc.code
    raw_body = b""
    try:
        raw_body = exc.read()
    except (OSError, http.client.HTTPException, ValueError):
        pass
    return _build_http_error(status, str(exc.reason), exc.headers, raw_body)


def _encode_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes, str]],
) -> tuple[bytes, str]:
    boundary = f"----TeamInfoBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    try:
        for idx in range(len(fields)):
            name, value = fields[idx]
            _validate_no_surrogates(name, label="form field name")
            _validate_no_surrogates(value, label="form field value")
            safe_name = name.replace('"', '\\"').replace("\r", "").replace("\n", "")
            parts.append(
                (f'--{boundary}\r\nContent-Disposition: form-data; name="{safe_name}"\r\n\r\n{value}\r\n').encode()
            )

        for idx in range(len(files)):
            field_name, filename, content_bytes, content_type = files[idx]
            _validate_no_surrogates(field_name, label="file field name")
            _validate_no_surrogates(filename, label="filename")
            _validate_no_surrogates(content_type, label="content type")
            safe_field = field_name.replace('"', '\\"').replace("\r", "").replace("\n", "")
            safe_file = os.path.basename(filename).replace('"', '\\"').replace("\r", "").replace("\n", "")
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_file}"\r\n'
                    f"Content-Type: {content_type}\r\n"
                    f"\r\n"
                ).encode()
            )
            parts.append(content_bytes)
            parts.append(b"\r\n")

        parts.append(f"--{boundary}--\r\n".encode("ascii"))
    except UnicodeEncodeError as exc:
        raise CLIError(
            EXIT_USAGE,
            "INVALID_ENCODING",
            f"Invalid UTF-8 encoding in multipart payload: {exc}",
        ) from exc
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _build_api_url(
    base_url: str,
    path: str,
    query_items: list[tuple[str, str]] | None = None,
) -> str:
    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"{base_url}{clean_path}"
    if query_items:
        _validate_no_surrogates(query_items, label="query parameters")
        try:
            url = f"{url}?{urllib.parse.urlencode(query_items)}"
        except UnicodeEncodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ENCODING",
                f"Invalid UTF-8 encoding in query parameters: {exc}",
            ) from exc
    return url


class _StreamingMultipartBody:
    """Memory-bounded multipart/form-data body streaming files sequentially with upfront Content-Length."""

    def __init__(
        self,
        fields: list[tuple[str, str]],
        file_specs: list[tuple[str, Path, str, str]],
    ) -> None:
        self.boundary = f"----TeamInfoBoundary{uuid.uuid4().hex}"
        self.content_type = f"multipart/form-data; boundary={self.boundary}"

        field_parts: list[bytes] = []
        try:
            for name, value in fields:
                _validate_no_surrogates(name, label="form field name")
                _validate_no_surrogates(value, label="form field value")
                safe_name = name.replace('"', '\\"').replace("\r", "").replace("\n", "")
                field_parts.append(
                    (
                        f'--{self.boundary}\r\nContent-Disposition: form-data; name="{safe_name}"\r\n\r\n{value}\r\n'
                    ).encode()
                )
        except UnicodeEncodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ENCODING",
                f"Invalid UTF-8 encoding in multipart payload: {exc}",
            ) from exc
        self._field_bytes = b"".join(field_parts)

        self._file_parts: list[tuple[bytes, Path, int, bytes]] = []
        total = len(self._field_bytes)
        try:
            for field_name, file_path, upload_filename, content_type in file_specs:
                _validate_no_surrogates(field_name, label="file field name")
                _validate_no_surrogates(upload_filename, label="filename")
                _validate_no_surrogates(content_type, label="content type")
                try:
                    file_size = os.path.getsize(file_path)
                except OSError as exc:
                    raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to stat file '{file_path}': {exc}") from exc
                safe_field = field_name.replace('"', '\\"').replace("\r", "").replace("\n", "")
                safe_file = os.path.basename(upload_filename).replace('"', '\\"').replace("\r", "").replace("\n", "")
                header_bytes = (
                    f"--{self.boundary}\r\n"
                    f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_file}"\r\n'
                    f"Content-Type: {content_type}\r\n"
                    f"\r\n"
                ).encode()
                trailer_bytes = b"\r\n"
                self._file_parts.append((header_bytes, file_path, file_size, trailer_bytes))
                total += len(header_bytes) + file_size + len(trailer_bytes)
        except UnicodeEncodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ENCODING",
                f"Invalid UTF-8 encoding in multipart payload: {exc}",
            ) from exc

        self._closing_bytes = f"--{self.boundary}--\r\n".encode("ascii")
        self.total_length = total + len(self._closing_bytes)

    def __len__(self) -> int:
        return self.total_length

    def iter_chunks(self, chunk_size: int = _DOWNLOAD_CHUNK_SIZE):
        if self._field_bytes:
            for off in range(0, len(self._field_bytes), chunk_size):
                yield self._field_bytes[off : off + chunk_size]
        for header_bytes, file_path, expected_size, trailer_bytes in self._file_parts:
            yield header_bytes
            sent = 0
            try:
                with file_path.open("rb") as fh:
                    while sent < expected_size:
                        to_read = min(chunk_size, expected_size - sent)
                        chunk = fh.read(to_read)
                        if not chunk:
                            raise CLIError(
                                EXIT_USAGE,
                                "FILE_READ_ERROR",
                                f"File '{file_path}' shrank while streaming upload.",
                            )
                        sent += len(chunk)
                        yield chunk
            except OSError as exc:
                raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read file '{file_path}': {exc}") from exc
            yield trailer_bytes
        yield self._closing_bytes


def _resolve_ca_bundle(cli_ca_bundle: str | None = None) -> str | None:
    raw = (
        (cli_ca_bundle or "").strip()
        or (_ACTIVE_CA_BUNDLE.get() or "").strip()
        or os.environ.get("TEAMINFO_CA_BUNDLE", "").strip()
        or os.environ.get("SSL_CERT_FILE", "").strip()
        or os.environ.get("REQUESTS_CA_BUNDLE", "").strip()
    )
    if not raw:
        return None
    ca_path = _safe_expanduser(raw, code="INVALID_CA_BUNDLE", label="CA bundle")
    try:
        if not ca_path.is_file():
            raise CLIError(EXIT_USAGE, "INVALID_CA_BUNDLE", f"CA bundle file not found: '{raw}'.")
        with ca_path.open("rb") as fh:
            fh.read(1)
    except CLIError:
        raise
    except OSError as exc:
        raise CLIError(EXIT_USAGE, "INVALID_CA_BUNDLE", f"Failed to read CA bundle '{raw}': {exc}") from exc
    return str(ca_path)


def _acquire_pooled_connection(
    pool_key: tuple[str, str, int, str | None],
    *,
    timeout: float,
    ssl_context: ssl.SSLContext | None,
) -> tuple[http.client.HTTPConnection, bool]:
    scheme, host, port, _ = pool_key
    while True:
        candidate: http.client.HTTPConnection | None = None
        with _CONN_POOL_LOCK:
            dq = _CONN_POOL.get(pool_key)
            if dq:
                candidate = dq.popleft()
                if not dq:
                    _CONN_POOL.pop(pool_key, None)
        if candidate is None:
            break
        try:
            if candidate.sock is not None:
                candidate.sock.settimeout(timeout)
                candidate.timeout = timeout
                return candidate, True
        except OSError:
            pass
        try:
            candidate.close()
        except OSError:
            pass

    if scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl_context)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    return conn, False


def _release_pooled_connection(
    pool_key: tuple[str, str, int, str | None],
    conn: http.client.HTTPConnection,
) -> None:
    if conn.sock is None:
        try:
            conn.close()
        except OSError:
            pass
        return
    with _CONN_POOL_LOCK:
        dq = _CONN_POOL.get(pool_key)
        if dq is None:
            while len(_CONN_POOL) >= _MAX_POOL_KEYS:
                _, old_dq = _CONN_POOL.popitem()
                for old_conn in old_dq:
                    try:
                        old_conn.close()
                    except OSError:
                        pass
            dq = collections.deque()
            _CONN_POOL[pool_key] = dq
        if len(dq) >= _MAX_POOL_PER_HOST:
            try:
                conn.close()
            except OSError:
                pass
            return
        dq.append(conn)


class _HTTPResponseWrapper:
    """Context-managed HTTP response wrapper supporting keep-alive pooling and .length delegation."""

    def __init__(
        self,
        resp: http.client.HTTPResponse,
        pool_key: tuple[str, str, int, str | None],
        conn: http.client.HTTPConnection,
    ) -> None:
        self._resp = resp
        self._pool_key = pool_key
        self._conn = conn
        self._closed = False
        self._error_seen = False

    @property
    def status(self) -> int:
        return self._resp.status

    @property
    def headers(self) -> http.client.HTTPMessage:
        return self._resp.headers

    @property
    def length(self) -> int | None:
        return self._resp.length

    def read(self, amt: int | None = None) -> bytes:
        try:
            if amt is None or amt < 0:
                return self._resp.read()
            return self._resp.read(amt)
        except Exception:
            self._error_seen = True
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        can_reuse = (
            not self._error_seen
            and self._resp.status < 400
            and self._resp.isclosed()
            and self._resp.version == 11
            and (self._resp.headers.get("Connection") or "").lower() != "close"
        )
        if can_reuse:
            _release_pooled_connection(self._pool_key, self._conn)
        else:
            try:
                self._resp.close()
            except OSError:
                pass
            try:
                self._conn.close()
            except OSError:
                pass

    def __enter__(self) -> _HTTPResponseWrapper:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if exc_type is not None:
            self._error_seen = True
        self.close()
        return False


def _open_request(
    *,
    method: str,
    url: str,
    token: str,
    timeout: float,
    body: bytes | _StreamingMultipartBody | None = None,
    headers: dict[str, str] | None = None,
    ca_bundle: str | None = None,
) -> _HTTPResponseWrapper:
    req_headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "User-Agent": f"teaminfo-cli/{CLI_VERSION}",
    }
    if headers:
        for k, v in headers.items():
            req_headers[k] = v

    if not math.isfinite(timeout) or timeout <= 0:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--timeout must be a positive finite number.")

    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if scheme not in ("http", "https") or not host:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", f"Invalid request URL: {url!r}")
    port = parsed.port or (443 if scheme == "https" else 80)
    req_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")

    resolved_ca = _resolve_ca_bundle(ca_bundle)
    ssl_context: ssl.SSLContext | None = None
    if scheme == "https":
        try:
            ssl_context = ssl.create_default_context(cafile=resolved_ca)
        except (OSError, ssl.SSLError, ValueError) as exc:
            if resolved_ca:
                raise CLIError(
                    EXIT_USAGE, "INVALID_CA_BUNDLE", f"Failed to load CA bundle '{resolved_ca}': {exc}"
                ) from exc
            raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"SSL initialization failed: {exc}") from exc

    pool_key = (scheme, host, port, resolved_ca)
    is_idempotent = method.upper() in ("GET", "HEAD", "PUT")
    can_retry_body = body is None or isinstance(body, (bytes, bytearray))

    if isinstance(body, _StreamingMultipartBody):
        req_headers.setdefault("Content-Type", body.content_type)
        req_headers["Content-Length"] = str(len(body))

    total_sleep = 0.0
    attempt = 0
    stale_retried = False

    while True:
        conn, reused = _acquire_pooled_connection(pool_key, timeout=timeout, ssl_context=ssl_context)
        try:
            if isinstance(body, _StreamingMultipartBody):
                conn.putrequest(method, req_path)
                for hk, hv in req_headers.items():
                    if hk.lower() != "host":
                        conn.putheader(hk, hv)
                conn.endheaders()
                for chunk in body.iter_chunks():
                    conn.send(chunk)
            else:
                conn.request(method, req_path, body=body, headers=req_headers)
            resp = conn.getresponse()
        except CLIError:
            conn.close()
            raise
        except UnicodeEncodeError as exc:
            conn.close()
            raise CLIError(EXIT_USAGE, "INVALID_ENCODING", f"Invalid character encoding in request: {exc}") from exc
        except (ValueError, OverflowError) as exc:
            conn.close()
            raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", f"Invalid request parameter: {exc}") from exc
        except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as exc:
            conn.close()
            if reused and not stale_retried and is_idempotent:
                stale_retried = True
                continue
            raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Request failed: {exc}") from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError, ssl.SSLError) as exc:
            conn.close()
            raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Request failed: {exc}") from exc

        status = resp.status
        if status in _REDIRECT_STATUSES:
            location = resp.getheader("Location") or ""
            conn.close()
            raise CLIError(
                EXIT_NETWORK,
                "UNSAFE_REDIRECT",
                f"Refusing HTTP {status} redirect to prevent credential leakage.",
                details={"http_status": status, "location": location},
            )

        if status < 400:
            return _HTTPResponseWrapper(resp, pool_key, conn)

        raw_err = b""
        try:
            raw_err = resp.read()
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            conn.close()

        remaining_budget = min(_MAX_RETRY_WAIT_SECONDS, _MAX_TOTAL_RETRY_SLEEP - total_sleep, timeout)

        if status == 429:
            retry_after_raw = resp.getheader("Retry-After")
            parsed_wait: float | None = None
            if retry_after_raw is not None:
                try:
                    parsed_wait = float(retry_after_raw.strip())
                except ValueError:
                    parsed_wait = None
            if parsed_wait is not None:
                if parsed_wait > remaining_budget:
                    raise _build_http_error(status, resp.reason, resp.headers, raw_err)
                wait_s = max(0.0, parsed_wait)
            else:
                wait_s = 0.25 * (2**attempt)

            if can_retry_body and attempt < _MAX_RETRIES and wait_s <= remaining_budget:
                if wait_s > 0:
                    time.sleep(wait_s)
                    total_sleep += wait_s
                attempt += 1
                stale_retried = False
                continue
            raise _build_http_error(status, resp.reason, resp.headers, raw_err)

        if status in (502, 503, 504) and is_idempotent and attempt < _MAX_RETRIES:
            wait_s = 0.25 * (2**attempt)
            if wait_s <= remaining_budget:
                time.sleep(wait_s)
                total_sleep += wait_s
                attempt += 1
                stale_retried = False
                continue

        raise _build_http_error(status, resp.reason, resp.headers, raw_err)


def _api_request_json(
    *,
    base_url: str,
    token: str,
    method: str,
    path: str,
    timeout: float,
    query_items: list[tuple[str, str]] | None = None,
    json_body: dict[str, Any] | None = None,
    raw_bytes: bytes | None = None,
    raw_content_type: str = "application/octet-stream",
    extra_headers: dict[str, str] | None = None,
    multipart: tuple[list[tuple[str, str]], list[tuple[str, str, bytes, str]]] | None = None,
    streaming_body: _StreamingMultipartBody | None = None,
    ca_bundle: str | None = None,
) -> Any:
    url = _build_api_url(base_url, path, query_items=query_items)
    body_payload: bytes | _StreamingMultipartBody | None = None
    headers: dict[str, str] = {"Accept": "application/json"}
    if extra_headers:
        for hk, hv in extra_headers.items():
            headers[hk] = hv

    if json_body is not None:
        _validate_no_surrogates(json_body, label="JSON request body")
        try:
            body_payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ENCODING",
                f"Invalid UTF-8 encoding in JSON request body: {exc}",
            ) from exc
        headers["Content-Type"] = "application/json; charset=utf-8"
    elif raw_bytes is not None:
        body_payload = raw_bytes
        headers.setdefault("Content-Type", raw_content_type)
        headers["Content-Length"] = str(len(raw_bytes))
    elif streaming_body is not None:
        body_payload = streaming_body
        headers["Content-Type"] = streaming_body.content_type
        headers["Content-Length"] = str(len(streaming_body))
    elif multipart is not None:
        fields, files = multipart
        body_payload, content_type = _encode_multipart(fields, files)
        headers["Content-Type"] = content_type

    open_kwargs: dict[str, Any] = {
        "method": method,
        "url": url,
        "token": token,
        "timeout": timeout,
        "body": body_payload,
        "headers": headers,
    }
    if ca_bundle is not None:
        open_kwargs["ca_bundle"] = ca_bundle

    try:
        with _open_request(**open_kwargs) as resp:
            raw = resp.read()
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError, ssl.SSLError) as exc:
        raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Request failed: {exc}") from exc
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CLIError(
            EXIT_NETWORK,
            "INVALID_RESPONSE",
            f"Expected JSON response from {path}, got invalid JSON: {exc}",
        )


def _api_request_text(
    *,
    base_url: str,
    token: str,
    path: str,
    timeout: float,
    query_items: list[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    url = _build_api_url(base_url, path, query_items=query_items)
    try:
        with _open_request(method="GET", url=url, token=token, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "text/plain")
            raw = resp.read()
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError, ssl.SSLError) as exc:
        raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Request failed: {exc}") from exc
    return raw.decode("utf-8", errors="replace"), content_type


def _parse_int_tokens(values: list[str] | None, *, flag_name: str) -> list[int]:
    if not values:
        return []
    result: list[int] = []
    for raw in values:
        for piece in str(raw).split(","):
            cleaned = piece.strip()
            if not cleaned:
                continue
            try:
                result.append(int(cleaned))
            except ValueError:
                raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", f"{flag_name} must be integer(s), got {cleaned!r}.")
    return result


def _parse_str_tokens(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    for raw in values:
        for piece in str(raw).split(","):
            cleaned = piece.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _parse_json_object_arg(raw: str, *, flag_name: str) -> dict[str, Any]:
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CLIError(EXIT_USAGE, "INVALID_JSON", f"{flag_name} is not valid JSON: {exc}")
    if not isinstance(loaded, dict):
        raise CLIError(EXIT_USAGE, "INVALID_JSON", f"{flag_name} must be a JSON object.")
    return loaded


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read file '{path}': {exc}")
    return digest.hexdigest()


def _read_stdin_utf8(label: str, *, encoding: str = "utf-8") -> str:
    if sys.stdin is None:
        raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read {label} from stdin: stdin is unavailable.")
    try:
        buffer = getattr(sys.stdin, "buffer", None)
        if buffer is not None:
            raw_bytes = buffer.read()
            text = raw_bytes.decode(encoding)
        else:
            text = sys.stdin.read()
            if encoding == "utf-8-sig" and text.startswith("\ufeff"):
                text = text[1:]
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read {label} from stdin: {exc}")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        raise CLIError(
            EXIT_USAGE,
            "FILE_READ_ERROR",
            f"Failed to read {label} from stdin: input contains invalid UTF-8 surrogate characters.",
        )
    return text


def _format_cell(val: Any, max_width: int = 48) -> str:
    if val is None:
        text = "-"
    elif isinstance(val, bool):
        text = "true" if val else "false"
    elif isinstance(val, list):
        text = ", ".join(str(item) for item in val) if val else "-"
    elif isinstance(val, dict):
        if "name" in val:
            text = str(val["name"])
        elif "title" in val:
            text = str(val["title"])
        elif "username" in val:
            text = str(val["username"])
        else:
            text = json.dumps(val, ensure_ascii=False)
    else:
        text = str(val)
    text = " ".join(text.splitlines())
    if len(text) > max_width:
        return f"{text[: max_width - 3]}..."
    return text


def _render_table(headers: list[str], rows: list[list[Any]]) -> str:
    str_rows: list[list[str]] = []
    widths = [len(h) for h in headers]
    for r_idx in range(len(rows)):
        row = rows[r_idx]
        formatted_row: list[str] = []
        for c_idx in range(len(headers)):
            cell = _format_cell(row[c_idx] if c_idx < len(row) else None)
            if len(cell) > widths[c_idx]:
                widths[c_idx] = len(cell)
            formatted_row.append(cell)
        str_rows.append(formatted_row)

    def _fmt_line(cells: list[str]) -> str:
        padded: list[str] = []
        for idx in range(len(headers)):
            padded.append(cells[idx].ljust(widths[idx]))
        return " | ".join(padded)

    sep = "-+-".join("-" * w for w in widths)
    lines = [_fmt_line(headers), sep]
    for row in str_rows:
        lines.append(_fmt_line(row))
    return "\n".join(lines)


def _render_kv_table(data: dict[str, Any]) -> str:
    rows = [[k, v] for k, v in data.items()]
    return _render_table(["KEY", "VALUE"], rows)


def _extract_table_from_payload(command: str, data: Any) -> tuple[list[str], list[list[Any]]] | None:
    if not isinstance(data, dict):
        return None
    if command in ("search", "starred") and isinstance(data.get("items"), list):
        headers = ["ID", "TYPE", "TITLE", "GROUPS", "UPDATED_AT", "VERSION_TOKEN"]
        rows = [
            [
                item.get("id"),
                item.get("record_type"),
                item.get("title"),
                item.get("groups"),
                item.get("updated_at"),
                item.get("version_token"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "cite" and isinstance(data.get("items"), list):
        headers = ["ID", "TITLE", "AUTHORS", "YEAR", "DOI"]
        rows = []
        for item in data["items"]:
            pub = item.get("publication") or {}
            rows.append(
                [
                    item.get("id"),
                    item.get("title"),
                    pub.get("authors"),
                    pub.get("publication_year"),
                    pub.get("doi"),
                ]
            )
        return headers, rows
    if command == "recent":
        rows = []
        for entry in data.get("personal_items") or []:
            mat = entry.get("material") or {}
            rows.append(["personal", entry.get("accessed_at"), "-", mat.get("id"), mat.get("title")])
        for entry in data.get("team_accesses") or []:
            mat = entry.get("material") or {}
            usr = (entry.get("user") or {}).get("username")
            rows.append(["team_access", entry.get("accessed_at"), usr, mat.get("id"), mat.get("title")])
        for mat in data.get("team_updates") or []:
            rows.append(["team_update", mat.get("updated_at"), "-", mat.get("id"), mat.get("title")])
        return ["SOURCE", "TIMESTAMP", "USER", "MATERIAL_ID", "TITLE"], rows
    if command == "filter" and isinstance(data.get("items"), list):
        headers = ["ID", "NAME", "QUERY_STRING", "UPDATED_AT", "VERSION_TOKEN"]
        rows = [
            [
                item.get("id"),
                item.get("name"),
                item.get("query_string"),
                item.get("updated_at"),
                item.get("version_token"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "annotate" and isinstance(data.get("annotations"), list):
        headers = ["ID", "VERSION", "AUTHOR", "BODY", "VERSION_TOKEN"]
        rows = [
            [
                item.get("id"),
                item.get("version_number"),
                (item.get("author") or {}).get("username"),
                item.get("body"),
                item.get("version_token"),
            ]
            for item in data["annotations"]
        ]
        return headers, rows
    if command == "relate" and isinstance(data.get("relations"), list):
        headers = ["ID", "TYPE", "DIRECTION", "TARGET_ID", "TARGET_TITLE"]
        rows = [
            [
                item.get("id"),
                item.get("relation_type"),
                item.get("direction"),
                (item.get("target") or {}).get("id"),
                (item.get("target") or {}).get("title"),
            ]
            for item in data["relations"]
        ]
        return headers, rows
    if command == "tree" and isinstance(data.get("tree"), list):
        rows: list[list[Any]] = []

        def _walk(nodes: list[dict[str, Any]], depth: int) -> None:
            for node in nodes:
                indent = "  " * depth
                rows.append(
                    [
                        node.get("id"),
                        f"{indent}{node.get('name')}",
                        node.get("material_count"),
                        node.get("version_token"),
                    ]
                )
                children = node.get("children") or []
                if children:
                    _walk(children, depth + 1)

        _walk(data["tree"], 0)
        return ["ID", "NAME", "MATERIALS", "VERSION_TOKEN"], rows
    if command == "check-hash" and isinstance(data.get("results"), list):
        headers = ["SHA256", "DUPLICATE", "MATCH_COUNT", "MATCH_IDS"]
        rows = [
            [
                item.get("sha256"),
                item.get("duplicate"),
                len(item.get("matches") or []),
                ", ".join(str(m.get("material_id")) for m in (item.get("matches") or [])) or "-",
            ]
            for item in data["results"]
        ]
        return headers, rows
    if command == "upload" and isinstance(data.get("files"), list):
        headers = ["INDEX", "FILENAME", "SIZE", "DUPLICATE", "SHA256"]
        rows = [
            [item.get("index"), item.get("filename"), item.get("size"), item.get("duplicate"), item.get("sha256")]
            for item in data["files"]
        ]
        return headers, rows
    if command in ("upload", "organize") and isinstance(data.get("items"), list):
        headers = ["ID", "TITLE", "FOLDER_ID", "TAGS", "VERSION_TOKEN"]
        rows = [
            [
                item.get("id", item.get("material_id")),
                item.get("title"),
                item.get("folder_id"),
                item.get("tags"),
                item.get("version_token"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "upload-chunked" and isinstance(data, dict):
        if data.get("dry_run"):
            headers = ["FILENAME", "TOTAL_SIZE", "CHUNK_SIZE", "TOTAL_CHUNKS", "DUPLICATE", "SHA256"]
            rows = [
                [
                    data.get("filename"),
                    data.get("total_size"),
                    data.get("chunk_size"),
                    data.get("total_chunks"),
                    data.get("duplicate"),
                    data.get("sha256"),
                ]
            ]
            return headers, rows
        headers = ["UPLOAD_ID", "STATUS", "MATERIAL_ID", "VERSION_ID", "FILE_SIZE", "SHA256"]
        rows = [
            [
                data.get("upload_id"),
                data.get("status"),
                data.get("material_id"),
                data.get("version_id"),
                data.get("file_size"),
                data.get("sha256"),
            ]
        ]
        return headers, rows
    if command == "bib-import" and isinstance(data.get("entries"), list):
        headers = ["INDEX", "TITLE", "YEAR", "DOI", "DUPLICATE"]
        rows = [
            [
                item.get("index"),
                item.get("title"),
                item.get("publication_year"),
                item.get("doi"),
                item.get("has_duplicate"),
            ]
            for item in data["entries"]
        ]
        return headers, rows
    if command == "search-passages" and isinstance(data.get("items"), list):
        headers = ["MATERIAL_ID", "PAGE", "SCORE", "TITLE", "SNIPPET"]
        rows = [
            [
                item.get("material_id"),
                item.get("page_number"),
                item.get("score"),
                item.get("title"),
                item.get("snippet"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "notifications" and isinstance(data.get("items"), list):
        headers = ["ID", "READ", "KIND", "TITLE", "CREATED_AT"]
        rows = [
            [
                item.get("id"),
                item.get("is_read"),
                item.get("kind"),
                item.get("title"),
                item.get("created_at"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "similar-materials" and isinstance(data.get("items"), list):
        headers = ["ID", "TYPE", "TITLE", "LIFECYCLE"]
        rows = [
            [
                item.get("id"),
                item.get("record_type"),
                item.get("title"),
                item.get("lifecycle_status"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "material-graph" and isinstance(data.get("nodes"), list):
        headers = ["ID", "HOP", "TYPE", "TITLE"]
        rows = [
            [
                node.get("id"),
                node.get("hop"),
                node.get("record_type"),
                node.get("title"),
            ]
            for node in data["nodes"]
        ]
        return headers, rows
    if command == "page-matches" and isinstance(data.get("matches"), list):
        headers = ["PAGE", "SCORE", "SNIPPET"]
        rows = [
            [
                item.get("page_number"),
                item.get("score"),
                item.get("snippet"),
            ]
            for item in data["matches"]
        ]
        return headers, rows
    if command == "share" and isinstance(data.get("links"), list):
        headers = ["ID", "PREFIX", "LABEL", "VIEWS", "MAX_VIEWS", "DOWNLOAD", "REVOKED", "EXPIRES_AT"]
        rows = [
            [
                item.get("id"),
                item.get("token_prefix"),
                item.get("label"),
                item.get("view_count"),
                item.get("max_views"),
                item.get("allow_download"),
                item.get("is_revoked"),
                item.get("expires_at"),
            ]
            for item in data["links"]
        ]
        return headers, rows
    if command == "journals" and isinstance(data.get("items"), list):
        headers = ["ID", "NAME", "ABBR", "CAS", "TOP", "CCF", "IF", "ISSN", "PUBS"]
        rows = [
            [
                item.get("id"),
                item.get("name"),
                item.get("abbreviation"),
                item.get("cas_partition"),
                item.get("is_top"),
                item.get("ccf_rank"),
                item.get("impact_factor"),
                item.get("issn"),
                item.get("publication_count"),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "suggested-metadata" and isinstance(data.get("items"), list):
        headers = ["MATERIAL_ID", "TITLE", "VERSION", "SOURCE", "LOCKED", "BLANK_FIELDS"]
        rows = [
            [
                item.get("material_id"),
                item.get("title"),
                item.get("version_number"),
                item.get("source_label"),
                item.get("is_locked"),
                ", ".join(f.get("key", "") for f in (item.get("blank_fields") or [])),
            ]
            for item in data["items"]
        ]
        return headers, rows
    if command == "stats-research" and isinstance(data.get("overview"), dict):
        overview = data["overview"]
        rows: list[list[Any]] = [
            ["overview", "accessible_group_count", overview.get("accessible_group_count")],
            ["overview", "target_group_count", overview.get("target_group_count")],
            ["overview", "total_publications", overview.get("total_publications")],
            ["overview", "publications_with_file", overview.get("publications_with_file")],
            ["overview", "publications_without_file", overview.get("publications_without_file")],
            ["overview", "unclassified_cas_count", overview.get("unclassified_cas_count")],
            ["overview", "unclassified_ccf_count", overview.get("unclassified_ccf_count")],
            ["overview", "unspecified_author_role_count", overview.get("unspecified_author_role_count")],
            ["overview", "template_completion_rate", overview.get("template_completion_rate")],
            ["overview", "review_overdue", overview.get("review_overdue")],
            ["overview", "review_sla_on_time_rate", overview.get("review_sla_on_time_rate")],
        ]
        for row in data.get("cas_distribution") or []:
            if isinstance(row, dict):
                rows.append(["cas", row.get("key"), f"{row.get('count', 0)} ({row.get('percent', 0.0)}%)"])
        for row in data.get("ccf_distribution") or []:
            if isinstance(row, dict):
                rows.append(["ccf", row.get("key"), f"{row.get('count', 0)} ({row.get('percent', 0.0)}%)"])
        for row in data.get("year_series") or []:
            if isinstance(row, dict):
                rows.append(["year", row.get("label", row.get("year")), row.get("count", 0)])
        return ["SECTION", "METRIC", "VALUE"], rows
    return None


def _emit_output(args: argparse.Namespace, command: str, data: Any) -> None:
    data = _sanitize_surrogates_for_output(data)
    if getattr(args, "json", False):
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return

    if getattr(args, "table", False):
        table_spec = _extract_table_from_payload(command, data)
        if table_spec is not None:
            headers, rows = table_spec
            sys.stdout.write(_render_table(headers, rows) + "\n")
            return
        if isinstance(data, dict):
            sys.stdout.write(_render_kv_table(data) + "\n")
            return
        sys.stdout.write(str(data) + "\n")
        return

    table_spec = _extract_table_from_payload(command, data)
    if table_spec is not None:
        headers, rows = table_spec
        if rows:
            sys.stdout.write(_render_table(headers, rows) + "\n")
        else:
            sys.stdout.write("(no items)\n")
        if isinstance(data, dict) and isinstance(data.get("pagination"), dict):
            p = data["pagination"]
            sys.stdout.write(f"Page {p.get('page')}/{p.get('total_pages')} (total: {p.get('total_items')})\n")
        return

    if isinstance(data, dict):
        sys.stdout.write(_render_kv_table(data) + "\n")
    else:
        sys.stdout.write(str(data) + "\n")


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def _cmd_login(args: argparse.Namespace) -> int:
    cli_url = getattr(args, "url", None)
    if cli_url is not None:
        base_url = _validate_base_url(cli_url)
    else:
        raw_url = os.environ.get("TEAMINFO_URL", "").strip()
        if not raw_url:
            raise CLIError(EXIT_USAGE, "MISSING_URL", "--url is required for login (or set TEAMINFO_URL).")
        base_url = _validate_base_url(raw_url)

    config_path = _get_config_path()
    config_data = _load_config(config_path, warn_insecure=False)
    cli_profile = getattr(args, "profile", None)
    if cli_profile is not None:
        profile_name = cli_profile.strip()
        if not profile_name:
            raise CLIError(EXIT_USAGE, "INVALID_PROFILE", "Profile name cannot be empty.")
    else:
        profile_name = (
            os.environ.get("TEAMINFO_PROFILE", "").strip()
            or str(config_data.get("active_profile") or "default").strip()
            or "default"
        )
    _validate_no_surrogates(profile_name, label="profile name")

    if getattr(args, "token_stdin", False):
        raw_token = _read_stdin_utf8("token", encoding="utf-8").strip()
    else:
        if not sys.stdin.isatty():
            has_tty = False
            if os.name == "posix":
                try:
                    tty_fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
                    os.close(tty_fd)
                    has_tty = True
                except OSError:
                    has_tty = False
            if not has_tty:
                raise CLIError(
                    EXIT_USAGE,
                    "CLI_USAGE_ERROR",
                    "Interactive token prompt failed (no TTY/stdin); use --token-stdin or TEAMINFO_TOKEN.",
                )
        try:
            if bool(getattr(args, "json", False)):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", getpass.GetPassWarning)
                    raw_token = getpass.getpass("TeamInfo Personal Access Token: ", stream=io.StringIO()).strip()
            else:
                raw_token = getpass.getpass("TeamInfo Personal Access Token: ").strip()
        except (EOFError, KeyboardInterrupt):
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                "Interactive token prompt failed (no TTY/stdin); use --token-stdin or TEAMINFO_TOKEN.",
            )

    if not raw_token:
        raise CLIError(EXIT_USAGE, "MISSING_TOKEN", "Personal Access Token cannot be empty.")

    if _is_non_loopback_http(base_url) and not _is_insecure_http_allowed(args):
        raise CLIError(
            EXIT_USAGE,
            "INSECURE_HTTP_WITH_TOKEN",
            "Refusing to send PAT token over non-loopback plain http:// URL; "
            "use https://, pass --allow-insecure-http, or set TEAMINFO_ALLOW_INSECURE_HTTP=1.",
            details={"url": base_url},
        )

    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    me_data = _api_request_json(
        base_url=base_url,
        token=raw_token,
        method="GET",
        path="/api/v1/me/",
        timeout=timeout,
    )

    config_path = _get_config_path()
    config_data = _load_config(config_path, warn_insecure=False)
    profiles = config_data.setdefault("profiles", {})
    profiles[profile_name] = {
        "url": base_url,
        "token": raw_token,
    }
    config_data["active_profile"] = profile_name
    _save_config(config_path, config_data)

    user_info = me_data.get("user") if isinstance(me_data, dict) else {}
    token_info = me_data.get("token") if isinstance(me_data, dict) else {}
    result = {
        "status": "authenticated",
        "profile": profile_name,
        "url": base_url,
        "config_path": str(config_path),
        "token_masked": _mask_token(raw_token),
        "user": (user_info or {}).get("username"),
        "scopes": (token_info or {}).get("scopes", []),
    }
    _emit_output(args, "login", result)
    return EXIT_OK


def _cmd_whoami(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    me_data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/me/",
        timeout=timeout,
    )
    user_info = me_data.get("user") or {}
    token_info = me_data.get("token") or {}
    groups = me_data.get("accessible_groups") or []
    result = {
        "profile": creds["profile"],
        "source": creds["source"],
        "url": creds["base_url"],
        "token_masked": creds["masked_token"],
        "user_id": user_info.get("id"),
        "username": user_info.get("username"),
        "display_name": user_info.get("display_name"),
        "is_staff": user_info.get("is_staff"),
        "is_superuser": user_info.get("is_superuser"),
        "token_name": token_info.get("name"),
        "scopes": token_info.get("scopes", []),
        "is_group_scoped": bool(token_info.get("is_group_scoped", False)),
        "allowed_group_ids": token_info.get("allowed_group_ids", []),
        "accessible_groups_count": len(groups),
    }
    _emit_output(args, "whoami", result)
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    config_path = _get_config_path()
    config_exists = _safe_path_exists(config_path, code="INVALID_CONFIG", label="config file")
    insecure_perms, mode_str = _inspect_config_permissions(config_path)
    json_mode = bool(getattr(args, "json", False))
    warnings: list[str] = []
    if insecure_perms:
        warnings.append("config_permissions_insecure")

    creds = _resolve_credentials(args, warn_insecure=True)
    if _is_non_loopback_http(creds["base_url"]):
        warnings.append("insecure_http_url")
        if not json_mode:
            sys.stderr.write(
                _sanitize_surrogates_for_output(
                    f"WARNING: Server URL '{creds['base_url']}' uses plain http:// on a non-loopback host; prefer https://.\n"
                )
            )

    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    me_data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/me/",
        timeout=timeout,
    )
    caps_data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/capabilities/",
        timeout=timeout,
    )

    server_skill_version = str(caps_data.get("skill_version") or "0.0.0")
    min_skill_version = str(caps_data.get("min_skill_version") or "0.0.0")

    if _parse_semver(CLI_VERSION) < _parse_semver(min_skill_version):
        raise CLIError(
            EXIT_USAGE,
            "SKILL_VERSION_INCOMPATIBLE",
            f"CLI version {CLI_VERSION} is older than server minimum compatible version {min_skill_version}; please upgrade.",
            details={
                "cli_version": CLI_VERSION,
                "skill_version": server_skill_version,
                "min_skill_version": min_skill_version,
            },
        )

    version_drift = CLI_VERSION != server_skill_version
    if version_drift:
        warnings.append("skill_version_drift")
        if not json_mode:
            sys.stderr.write(
                _sanitize_surrogates_for_output(
                    f"WARNING: CLI version {CLI_VERSION} differs from server skill_version {server_skill_version} "
                    f"(min_skill_version: {min_skill_version}).\n"
                )
            )

    user_info = me_data.get("user") or {}
    token_info = me_data.get("token") or {}
    report = {
        "healthy": not warnings,
        "cli_version": CLI_VERSION,
        "server_version": caps_data.get("server_version"),
        "skill_version": server_skill_version,
        "min_skill_version": min_skill_version,
        "version_drift": version_drift,
        "profile": creds["profile"],
        "source": creds["source"],
        "url": creds["base_url"],
        "token_masked": creds["masked_token"],
        "config_path": str(config_path),
        "config_exists": config_exists,
        "config_mode": mode_str,
        "config_permissions_insecure": insecure_perms,
        "user": user_info.get("username"),
        "scopes": token_info.get("scopes", []),
        "meili_enabled": caps_data.get("meili_enabled"),
        "warnings": warnings,
    }
    _emit_output(args, "doctor", report)
    return EXIT_OK


def _cmd_me(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/me/",
        timeout=timeout,
    )
    section = getattr(args, "section", "all")
    if section != "all" and isinstance(data, dict):
        key_map = {
            "user": "user",
            "token": "token",
            "groups": "accessible_groups",
            "collections": "accessible_collections",
            "categories": "categories",
            "journals": "journals",
        }
        mapped = key_map[section]
        data = {mapped: data.get(mapped)}
    _emit_output(args, "me", data)
    return EXIT_OK


def _cmd_capabilities(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/capabilities/",
        timeout=timeout,
    )
    _emit_output(args, "capabilities", data)
    return EXIT_OK


def _collect_search_query_items(args: argparse.Namespace) -> list[tuple[str, str]]:
    query_items: list[tuple[str, str]] = []
    simple_map = [
        ("q", "q"),
        ("group", "group"),
        ("folder", "folder"),
        ("category", "category"),
        ("collection", "collection"),
        ("uploader", "uploader"),
        ("record_type", "record_type"),
        ("type", "type"),
        ("year", "year"),
        ("year_from", "year_from"),
        ("year_to", "year_to"),
        ("cas_partition", "cas_partition"),
        ("ccf_rank", "ccf_rank"),
        ("after", "after"),
        ("before", "before"),
        ("document_after", "document_after"),
        ("document_before", "document_before"),
        ("author", "author"),
        ("author_role", "author_role"),
        ("journal", "journal"),
        ("volume", "volume"),
        ("issue", "issue"),
        ("doi", "doi"),
        ("sort", "sort"),
        ("status", "status"),
        ("lifecycle_status", "lifecycle_status"),
        ("legal_status", "legal_status"),
        ("project_stage", "project_stage"),
        ("degree_level", "degree_level"),
        ("semester", "semester"),
        ("page", "page"),
        ("page_size", "page_size"),
        ("fields", "fields"),
    ]
    for idx in range(len(simple_map)):
        attr_name, param_name = simple_map[idx]
        val = getattr(args, attr_name, None)
        if val is not None and val != "":
            query_items.append((param_name, str(val)))

    if getattr(args, "include_facets", False):
        query_items.append(("include_facets", "true"))

    if getattr(args, "no_recursive", False):
        query_items.append(("recursive", "false"))
    if getattr(args, "starred", None) is True:
        query_items.append(("starred", "true"))
    elif getattr(args, "starred", None) is False:
        query_items.append(("starred", "false"))
    if getattr(args, "has_file", None) is True:
        query_items.append(("has_file", "true"))
    elif getattr(args, "has_file", None) is False:
        query_items.append(("has_file", "false"))

    for tag in getattr(args, "tag", None) or []:
        query_items.append(("tag", tag))
    return query_items


def _cmd_search(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items = _collect_search_query_items(args)

    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/materials/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "search", data)
    return EXIT_OK


def _cmd_materials_export(args: argparse.Namespace) -> int:
    fmt = str(getattr(args, "format", None) or "csv").strip().lower()
    query_items = _collect_search_query_items(args)
    query_items.insert(0, ("format", fmt))
    return _download_stream(
        args,
        path="/api/v1/materials/export/",
        fallback_filename=f"search-results.{fmt}",
        command="materials-export",
        summary_extra={"format": fmt},
        query_items=query_items,
    )


def _cmd_get(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "ann_version", None) is not None:
        query_items.append(("ann_version", str(args.ann_version)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{args.material_id}/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "get", data)
    return EXIT_OK


def _cmd_text(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "offset", None) is not None:
        query_items.append(("offset", str(args.offset)))
    if getattr(args, "limit", None) is not None:
        query_items.append(("limit", str(args.limit)))
    if getattr(args, "version_id", None) is not None:
        query_items.append(("version_id", str(args.version_id)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{args.material_id}/text/",
        timeout=timeout,
        query_items=query_items,
    )
    if getattr(args, "json", False) or getattr(args, "table", False):
        _emit_output(args, "text", data)
    else:
        raw_text = str(data.get("text") or "")
        safe_text = _sanitize_surrogates_for_output(raw_text)
        sys.stdout.write(safe_text)
        if not safe_text.endswith("\n"):
            sys.stdout.write("\n")
        if data.get("has_more"):
            next_off = int(data.get("offset", 0)) + len(raw_text)
            sys.stderr.write(
                _sanitize_surrogates_for_output(
                    f"[has_more=true; total_length={data.get('total_length')}; next --offset {next_off}]\n"
                )
            )
    return EXIT_OK


def _sanitize_cd_filename(raw_name: str) -> str | None:
    cleaned = raw_name.replace("\\", "/").strip().strip('"')
    cleaned = os.path.basename(cleaned).strip()
    if not cleaned or cleaned in (".", ".."):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or (0xD800 <= ord(ch) <= 0xDFFF) for ch in cleaned):
        return None
    return cleaned


def _parse_content_disposition_filename(header_val: str | None) -> str | None:
    if not header_val:
        return None
    m_star = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", header_val, re.IGNORECASE)
    if m_star:
        decoded = urllib.parse.unquote(m_star.group(1).strip().strip('"'))
        return _sanitize_cd_filename(decoded)
    m_plain = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)', header_val, re.IGNORECASE)
    if m_plain:
        raw_name = (m_plain.group(1) or m_plain.group(2) or "").strip()
        if raw_name:
            return _sanitize_cd_filename(raw_name)
    return None


def _download_stream(
    args: argparse.Namespace,
    *,
    path: str,
    fallback_filename: str,
    command: str,
    summary_extra: dict[str, Any],
    headers: dict[str, str] | None = None,
    query_items: list[tuple[str, str]] | None = None,
) -> int:
    output_arg: str | None = getattr(args, "output", None)
    force = bool(getattr(args, "force", False))

    if output_arg and output_arg != "-":
        if "\x00" in output_arg:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_OUTPUT_PATH",
                "Output path cannot contain embedded NUL characters.",
            )
        out_path = Path(output_arg)
        if _safe_path_exists(out_path, code="INVALID_OUTPUT_PATH", label="output file") and not force:
            raise CLIError(
                EXIT_USAGE,
                "FILE_EXISTS",
                f"Output file '{out_path}' already exists; pass --force to overwrite.",
                details={"output": str(out_path)},
            )
        if not _safe_path_exists(out_path.parent, code="INVALID_OUTPUT_PATH", label="output directory"):
            raise CLIError(
                EXIT_USAGE,
                "INVALID_OUTPUT_PATH",
                f"Parent directory '{out_path.parent}' does not exist.",
                details={"output": str(out_path)},
            )

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    url = _build_api_url(creds["base_url"], path, query_items=query_items)
    with _open_request(
        method="GET",
        url=url,
        token=creds["token"],
        timeout=timeout,
        headers=headers or {},
    ) as resp:
        status_code = resp.status
        cd_name = _parse_content_disposition_filename(resp.headers.get("Content-Disposition"))
        if output_arg == "-":
            while True:
                try:
                    chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
                except (
                    http.client.HTTPException,
                    TimeoutError,
                    ssl.SSLError,
                    urllib.error.URLError,
                    ConnectionError,
                    OSError,
                ) as exc:
                    raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Download failed: {exc}") from exc
                if not chunk:
                    remaining = getattr(resp, "length", None)
                    if isinstance(remaining, int) and remaining > 0:
                        raise CLIError(
                            EXIT_NETWORK,
                            "NETWORK_ERROR",
                            f"Download failed: truncated response ({remaining} bytes remaining).",
                        )
                    break
                try:
                    sys.stdout.buffer.write(chunk)
                except OSError as exc:
                    raise CLIError(
                        EXIT_USAGE, "WRITE_ERROR", f"Failed to write downloaded data to stdout: {exc}"
                    ) from exc
            try:
                sys.stdout.buffer.flush()
            except OSError as exc:
                raise CLIError(EXIT_USAGE, "WRITE_ERROR", f"Failed to flush downloaded data to stdout: {exc}") from exc
            return EXIT_OK

        if output_arg:
            target_path = Path(output_arg)
        else:
            fallback_name = cd_name or fallback_filename
            try:
                target_path = Path.cwd() / fallback_name
            except OSError as exc:
                raise CLIError(
                    EXIT_USAGE,
                    "INVALID_OUTPUT_PATH",
                    f"Failed to resolve current working directory: {exc}",
                ) from exc

        if "\x00" in str(target_path):
            raise CLIError(
                EXIT_USAGE,
                "INVALID_OUTPUT_PATH",
                "Resolved output path cannot contain embedded NUL characters.",
            )

        if _safe_path_exists(target_path, code="INVALID_OUTPUT_PATH", label="output file") and not force:
            raise CLIError(
                EXIT_USAGE,
                "FILE_EXISTS",
                f"Output file '{target_path}' already exists; pass --force to overwrite.",
                details={"output": str(target_path)},
            )

        bytes_written = 0
        tmp_path: str | None = None
        try:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=str(target_path.parent),
                    prefix=".teaminfo-dl-",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    tmp_path = handle.name
                    while True:
                        try:
                            chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
                        except (
                            http.client.HTTPException,
                            TimeoutError,
                            ssl.SSLError,
                            urllib.error.URLError,
                            ConnectionError,
                            OSError,
                        ) as exc:
                            raise CLIError(EXIT_NETWORK, "NETWORK_ERROR", f"Download failed: {exc}") from exc
                        if not chunk:
                            remaining = getattr(resp, "length", None)
                            if isinstance(remaining, int) and remaining > 0:
                                raise CLIError(
                                    EXIT_NETWORK,
                                    "NETWORK_ERROR",
                                    f"Download failed: truncated response ({remaining} bytes remaining).",
                                )
                            break
                        handle.write(chunk)
                        bytes_written += len(chunk)
                os.replace(tmp_path, target_path)
                tmp_path = None
            except (OSError, ValueError) as exc:
                raise CLIError(
                    EXIT_USAGE, "WRITE_ERROR", f"Failed to write downloaded file '{target_path}': {exc}"
                ) from exc
        finally:
            if tmp_path:
                try:
                    Path(tmp_path).unlink(missing_ok=True)
                except OSError:
                    pass

    summary = {
        **summary_extra,
        "status": status_code,
        "output": str(target_path),
        "bytes_written": bytes_written,
    }
    _emit_output(args, command, summary)
    return EXIT_OK


def _cmd_download(args: argparse.Namespace) -> int:
    if getattr(args, "version_id", None) is not None:
        path = f"/api/v1/materials/{args.material_id}/versions/{args.version_id}/download/"
    else:
        path = f"/api/v1/materials/{args.material_id}/download/"

    headers: dict[str, str] = {}
    range_arg = getattr(args, "range", None)
    if range_arg:
        cleaned_range = range_arg.strip()
        if "=" not in cleaned_range:
            cleaned_range = f"bytes={cleaned_range}"
        headers["Range"] = cleaned_range

    return _download_stream(
        args,
        path=path,
        fallback_filename=f"material_{args.material_id}.bin",
        command="download",
        summary_extra={
            "material_id": args.material_id,
            "version_id": getattr(args, "version_id", None),
        },
        headers=headers,
    )


def _cmd_tree(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "folder_id", None) is not None:
        query_items.append(("folder_id", str(args.folder_id)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/projects/{args.group_id}/tree/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "tree", data)
    return EXIT_OK


def _cmd_check_hash(args: argparse.Namespace) -> int:
    raw_paths: list[str] = list(getattr(args, "paths", None) or [])
    raw_hashes = _parse_str_tokens(getattr(args, "sha256", None))

    hashes: list[str] = []
    for raw_p in raw_paths:
        p = Path(raw_p)
        if not _safe_path_exists(p, code="FILE_READ_ERROR", label="file") or not _safe_path_is_file(
            p, code="FILE_READ_ERROR", label="file"
        ):
            raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"Local file not found or not a regular file: '{raw_p}'.")
        hashes.append(_compute_file_sha256(p))

    for raw_h in raw_hashes:
        cleaned = raw_h.strip().lower()
        if not _SHA256_HEX_RE.match(cleaned):
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ARGUMENT",
                f"Invalid SHA-256 hex digest: '{raw_h}' (expected 64 hex characters).",
            )
        hashes.append(cleaned)

    if not hashes:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_INPUT",
            "Provide at least one local file path or --sha256 digest.",
        )

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    all_results: list[dict[str, Any]] = []
    for start in range(0, len(hashes), _CHECK_HASH_BATCH_SIZE):
        chunk = hashes[start : start + _CHECK_HASH_BATCH_SIZE]
        chunk_res = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/check-hash/",
            timeout=timeout,
            json_body={"hashes": chunk},
        )
        if isinstance(chunk_res, dict):
            for entry in chunk_res.get("results") or []:
                if isinstance(entry, dict):
                    all_results.append(entry)

    duplicate_count = sum(1 for item in all_results if item.get("duplicate"))
    payload = {
        "results": all_results,
        "has_duplicates": duplicate_count > 0,
        "duplicate_count": duplicate_count,
    }
    _emit_output(args, "check-hash", payload)
    return EXIT_OK


_UNSET = object()


def _build_chunked_metadata(
    args: argparse.Namespace,
    *,
    change_note: Any = _UNSET,
    expected_updated_at: Any = _UNSET,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    collection_ids = _parse_int_tokens(getattr(args, "collection_id", None), flag_name="--collection")
    if collection_ids:
        metadata["collection_ids"] = collection_ids
    if getattr(args, "category_id", None) is not None:
        metadata["category_id"] = int(args.category_id)
    for attr_name, key in (
        ("record_type", "record_type"),
        ("title", "title"),
        ("description", "description"),
        ("tags", "tags"),
        ("document_date", "document_date"),
        ("change_note", "change_note"),
        ("version_label", "version_label"),
        ("expected_updated_at", "expected_updated_at"),
    ):
        if key == "change_note" and change_note is not _UNSET:
            val = change_note
        elif key == "expected_updated_at" and expected_updated_at is not _UNSET:
            val = expected_updated_at
        else:
            val = getattr(args, attr_name, None)
        if val is not None:
            metadata[key] = str(val)
    if getattr(args, "extra_metadata_json", None) is not None:
        metadata["extra_metadata"] = _parse_json_object_arg(args.extra_metadata_json, flag_name="--extra-metadata-json")
    pub_obj: dict[str, Any] = {}
    for attr_name, api_key in (
        ("authors", "authors"),
        ("author_role", "author_role"),
        ("corresponding_authors", "corresponding_authors"),
        ("journal_id", "journal_id"),
        ("journal_name", "journal_name"),
        ("year", "publication_year"),
        ("month", "publication_month"),
        ("pub_date", "publication_date"),
        ("volume", "volume"),
        ("issue", "issue"),
        ("pages", "pages"),
        ("doi", "doi"),
        ("pub_url", "url"),
        ("bibtex_raw", "bibtex_raw"),
    ):
        val = getattr(args, attr_name, None)
        if val is not None:
            pub_obj[api_key] = val
    if pub_obj:
        metadata["publication"] = pub_obj
    return metadata


def _run_chunked_upload(
    args: argparse.Namespace,
    *,
    file_path: Path,
    creds: dict[str, Any],
    timeout: float,
    relative_path: str | None = None,
    folder_id: Any = _UNSET,
    group_ids: Any = _UNSET,
    material_id: Any = _UNSET,
    expected_updated_at: Any = _UNSET,
    allow_duplicate: Any = _UNSET,
    confirm_public: Any = _UNSET,
    change_note: Any = _UNSET,
) -> dict[str, Any]:
    if not _safe_path_exists(file_path, code="FILE_READ_ERROR", label="file") or not _safe_path_is_file(
        file_path, code="FILE_READ_ERROR", label="file"
    ):
        raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"Local file not found or not a regular file: '{file_path}'.")

    st = _safe_path_stat(file_path, code="FILE_READ_ERROR", label="file")
    total_size = int(st.st_size)
    req_chunk_size = getattr(args, "chunk_size", None)
    if req_chunk_size is not None and req_chunk_size < 1:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--chunk-size must be a positive integer.")

    expected_sha256 = _compute_file_sha256(file_path)
    dry_run = bool(getattr(args, "dry_run", False))
    eff_allow_duplicate = (
        bool(allow_duplicate) if allow_duplicate is not _UNSET else bool(getattr(args, "allow_duplicate", False))
    )
    eff_confirm_public = (
        bool(confirm_public) if confirm_public is not _UNSET else bool(getattr(args, "confirm_public", False))
    )
    resume_upload_id = (getattr(args, "resume_upload_id", None) or "").strip()

    if dry_run:
        eff_chunk_size = int(req_chunk_size) if req_chunk_size is not None else _DEFAULT_CHUNKED_PART_SIZE
        total_chunks = 1 if total_size == 0 else (total_size + eff_chunk_size - 1) // eff_chunk_size
        chk = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/check-hash/",
            timeout=timeout,
            json_body={"hashes": [expected_sha256]},
        )
        matches: list[Any] = []
        duplicate = False
        if isinstance(chk, dict):
            results = chk.get("results") or []
            if results and isinstance(results[0], dict):
                duplicate = bool(results[0].get("duplicate"))
                matches = list(results[0].get("matches") or [])
        return {
            "dry_run": True,
            "chunked": True,
            "filename": file_path.name,
            "total_size": total_size,
            "chunk_size": eff_chunk_size,
            "total_chunks": total_chunks,
            "sha256": expected_sha256,
            "duplicate": duplicate,
            "matches": matches,
            "resume_upload_id": resume_upload_id or None,
        }

    if resume_upload_id:
        session_info = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/uploads/chunked/{urllib.parse.quote(resume_upload_id, safe='')}/status/",
            timeout=timeout,
        )
    else:
        init_payload: dict[str, Any] = {
            "filename": file_path.name,
            "total_size": total_size,
            "expected_sha256": expected_sha256,
        }
        if req_chunk_size is not None:
            init_payload["chunk_size"] = int(req_chunk_size)
        if eff_confirm_public:
            init_payload["confirm_public"] = True
        eff_material_id = material_id if material_id is not _UNSET else getattr(args, "material_id", None)
        if eff_material_id is not None:
            init_payload["material_id"] = int(eff_material_id)
        else:
            eff_folder_id = folder_id if folder_id is not _UNSET else getattr(args, "folder_id", None)
            if eff_folder_id is not None:
                init_payload["folder_id"] = int(eff_folder_id)
        if group_ids is not _UNSET:
            eff_group_ids = [int(g) for g in (group_ids or [])]
        else:
            eff_group_ids = _parse_int_tokens(getattr(args, "group_id", None), flag_name="--group")
        if eff_group_ids:
            init_payload["group_ids"] = eff_group_ids
        metadata = _build_chunked_metadata(
            args,
            change_note=change_note,
            expected_updated_at=expected_updated_at,
        )
        if relative_path:
            metadata["relative_path"] = relative_path
        if metadata:
            init_payload["metadata"] = metadata

        session_info = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/uploads/chunked/init/",
            timeout=timeout,
            json_body=init_payload,
        )

    if not isinstance(session_info, dict) or not session_info.get("upload_id"):
        raise CLIError(EXIT_NETWORK, "INVALID_RESPONSE", "Chunked upload session response missing upload_id.")

    upload_id = str(session_info["upload_id"])
    if session_info.get("status") == "completed":
        return session_info

    chunk_size = int(session_info.get("chunk_size") or req_chunk_size or _DEFAULT_CHUNKED_PART_SIZE)
    missing_chunks = list(session_info.get("missing_chunks") or [])

    if missing_chunks:
        try:
            with file_path.open("rb") as fh:
                for chunk_idx in missing_chunks:
                    idx_int = int(chunk_idx)
                    offset = idx_int * chunk_size
                    read_len = max(0, min(chunk_size, total_size - offset)) if total_size > 0 else 0
                    fh.seek(offset)
                    chunk_bytes = fh.read(read_len) if read_len > 0 else b""
                    chunk_sha256 = hashlib.sha256(chunk_bytes).hexdigest()
                    session_info = _api_request_json(
                        base_url=creds["base_url"],
                        token=creds["token"],
                        method="PUT",
                        path=f"/api/v1/uploads/chunked/{urllib.parse.quote(upload_id, safe='')}/chunk/{idx_int}/",
                        timeout=timeout,
                        raw_bytes=chunk_bytes,
                        raw_content_type="application/octet-stream",
                        extra_headers={"X-Chunk-Sha256": chunk_sha256},
                    )
        except OSError as exc:
            raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed reading chunk from '{file_path}': {exc}") from exc

    complete_payload: dict[str, Any] = {
        "expected_sha256": expected_sha256,
    }
    if eff_allow_duplicate:
        complete_payload["allow_duplicate"] = True
    if eff_confirm_public:
        complete_payload["confirm_public"] = True
    dup_res = getattr(args, "duplicate_resolution", None)
    if dup_res:
        complete_payload["duplicate_resolution"] = str(dup_res)
    dup_target = getattr(args, "duplicate_target_material_id", None)
    if dup_target is not None:
        complete_payload["duplicate_target_material_id"] = int(dup_target)

    return _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/uploads/chunked/{urllib.parse.quote(upload_id, safe='')}/complete/",
        timeout=timeout,
        json_body=complete_payload,
    )


def _cmd_upload_chunked(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    file_path = Path(args.file)
    rel_path = getattr(args, "relative_path", None)
    data = _run_chunked_upload(
        args,
        file_path=file_path,
        creds=creds,
        timeout=timeout,
        relative_path=rel_path.replace("\\", "/") if isinstance(rel_path, str) and rel_path else None,
    )
    _emit_output(args, "upload-chunked", data)
    return EXIT_OK


def _cmd_upload(args: argparse.Namespace) -> int:
    raw_paths: list[str] = list(args.paths)
    local_files: list[Path] = []
    for raw_p in raw_paths:
        p = Path(raw_p)
        if not _safe_path_exists(p, code="FILE_READ_ERROR", label="file") or not _safe_path_is_file(
            p, code="FILE_READ_ERROR", label="file"
        ):
            raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"Local file not found or not a regular file: '{raw_p}'.")
        local_files.append(p)

    rel_paths_arg: list[str] | None = getattr(args, "relative_path", None)
    preserve_tree = bool(getattr(args, "preserve_tree", False))
    if rel_paths_arg is not None and preserve_tree:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "Cannot combine --preserve-tree and --relative-path.")

    relative_paths: list[str] = []
    if rel_paths_arg is not None:
        if len(rel_paths_arg) != len(local_files):
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ARGUMENT",
                f"--relative-path count ({len(rel_paths_arg)}) must match file count ({len(local_files)}).",
            )
        for idx in range(len(rel_paths_arg)):
            relative_paths.append(rel_paths_arg[idx].replace("\\", "/"))
    elif preserve_tree:
        for idx in range(len(raw_paths)):
            p_raw = raw_paths[idx]
            p_obj = Path(p_raw)
            if p_obj.is_absolute():
                relative_paths.append(p_obj.name)
            else:
                cleaned = os.path.normpath(p_raw).replace("\\", "/")
                while cleaned.startswith("./"):
                    cleaned = cleaned[2:]
                relative_paths.append(cleaned if cleaned and not cleaned.startswith("..") else p_obj.name)

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))

    if getattr(args, "chunked", False) or getattr(args, "resume_upload_id", None):
        if len(local_files) != 1:
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ARGUMENT",
                "--chunked supports exactly one file at a time; run upload-chunked per file.",
            )
        data = _run_chunked_upload(
            args,
            file_path=local_files[0],
            creds=creds,
            timeout=timeout,
            relative_path=relative_paths[0] if relative_paths else None,
        )
        _emit_output(args, "upload-chunked", data)
        return EXIT_OK

    hashes = [_compute_file_sha256(p) for p in local_files]
    dry_run = bool(getattr(args, "dry_run", False))
    allow_duplicate = bool(getattr(args, "allow_duplicate", False))

    if not dry_run:
        indexed_results: list[tuple[int, dict[str, Any]]] = []
        has_duplicates = False
        for start in range(0, len(hashes), _CHECK_HASH_BATCH_SIZE):
            chunk = hashes[start : start + _CHECK_HASH_BATCH_SIZE]
            chunk_res = _api_request_json(
                base_url=creds["base_url"],
                token=creds["token"],
                method="POST",
                path="/api/v1/materials/check-hash/",
                timeout=timeout,
                json_body={"hashes": chunk},
            )
            if isinstance(chunk_res, dict):
                if chunk_res.get("has_duplicates"):
                    has_duplicates = True
                for offset, entry in enumerate(chunk_res.get("results") or []):
                    if isinstance(entry, dict):
                        indexed_results.append((start + offset, entry))
                        if entry.get("duplicate"):
                            has_duplicates = True

        if has_duplicates and not allow_duplicate:
            dup_items = []
            for idx, entry in indexed_results:
                if entry.get("duplicate"):
                    dup_items.append(
                        {
                            "file": str(local_files[idx]) if idx < len(local_files) else None,
                            "sha256": entry.get("sha256"),
                            "matches": entry.get("matches", []),
                        }
                    )
            raise CLIError(
                EXIT_CONFLICT,
                "HASH_DUPLICATE",
                "Duplicate content detected by SHA-256 pre-flight check; pass --allow-duplicate to upload anyway.",
                details={"duplicates": dup_items},
            )

    fields: list[tuple[str, str]] = []
    if dry_run:
        fields.append(("dry_run", "true"))
    if allow_duplicate:
        fields.append(("allow_duplicate", "true"))
    if getattr(args, "confirm_public", False):
        fields.append(("confirm_public", "true"))

    folder_id = getattr(args, "folder_id", None)
    if folder_id is not None:
        fields.append(("folder_id", str(folder_id)))

    group_ids = _parse_int_tokens(getattr(args, "group_id", None), flag_name="--group")
    if group_ids:
        fields.append(("group_ids", json.dumps(group_ids)))

    collection_ids = _parse_int_tokens(getattr(args, "collection_id", None), flag_name="--collection")
    if collection_ids:
        fields.append(("collection_ids", json.dumps(collection_ids)))

    category_id = getattr(args, "category_id", None)
    if category_id is not None:
        fields.append(("category_id", str(category_id)))

    if getattr(args, "record_type", None):
        fields.append(("record_type", str(args.record_type)))
    if getattr(args, "title", None) is not None:
        fields.append(("title", str(args.title)))
    if getattr(args, "description", None) is not None:
        fields.append(("description", str(args.description)))
    if getattr(args, "tags", None) is not None:
        fields.append(("tags", str(args.tags)))
    if getattr(args, "document_date", None) is not None:
        fields.append(("document_date", str(args.document_date)))
    if getattr(args, "change_note", None) is not None:
        fields.append(("change_note", str(args.change_note)))
    if getattr(args, "version_label", None) is not None:
        fields.append(("version_label", str(args.version_label)))
    if getattr(args, "extra_metadata_json", None) is not None:
        extra_obj = _parse_json_object_arg(args.extra_metadata_json, flag_name="--extra-metadata-json")
        fields.append(("extra_metadata", json.dumps(extra_obj, ensure_ascii=False)))
    if relative_paths:
        fields.append(("relative_paths", json.dumps(relative_paths)))

    pub_field_map = [
        ("authors", "authors"),
        ("author_role", "author_role"),
        ("corresponding_authors", "corresponding_authors"),
        ("journal_id", "journal_id"),
        ("journal_name", "journal_name"),
        ("year", "publication_year"),
        ("month", "publication_month"),
        ("pub_date", "publication_date"),
        ("volume", "volume"),
        ("issue", "issue"),
        ("pages", "pages"),
        ("doi", "doi"),
        ("pub_url", "url"),
        ("bibtex_raw", "bibtex_raw"),
    ]

    if dry_run:
        file_manifests: list[dict[str, Any]] = []
        for idx in range(len(local_files)):
            p = local_files[idx]
            sha = hashes[idx]
            st = _safe_path_stat(p, code="FILE_READ_ERROR", label="file")
            file_manifests.append({"filename": p.name, "size": st.st_size, "sha256": sha})

        dry_payload: dict[str, Any] = {
            "dry_run": True,
            "file_manifests": file_manifests,
        }
        if allow_duplicate:
            dry_payload["allow_duplicate"] = True
        if getattr(args, "confirm_public", False):
            dry_payload["confirm_public"] = True
        if folder_id is not None:
            dry_payload["folder_id"] = folder_id
        if group_ids:
            dry_payload["group_ids"] = group_ids
        if collection_ids:
            dry_payload["collection_ids"] = collection_ids
        if category_id is not None:
            dry_payload["category_id"] = category_id
        if getattr(args, "record_type", None):
            dry_payload["record_type"] = str(args.record_type)
        if getattr(args, "title", None) is not None:
            dry_payload["title"] = str(args.title)
        if getattr(args, "description", None) is not None:
            dry_payload["description"] = str(args.description)
        if getattr(args, "tags", None) is not None:
            dry_payload["tags"] = str(args.tags)
        if getattr(args, "document_date", None) is not None:
            dry_payload["document_date"] = str(args.document_date)
        if getattr(args, "change_note", None) is not None:
            dry_payload["change_note"] = str(args.change_note)
        if getattr(args, "version_label", None) is not None:
            dry_payload["version_label"] = str(args.version_label)
        if getattr(args, "extra_metadata_json", None) is not None:
            dry_payload["extra_metadata"] = _parse_json_object_arg(
                args.extra_metadata_json, flag_name="--extra-metadata-json"
            )
        if relative_paths:
            dry_payload["relative_paths"] = relative_paths

        pub_obj: dict[str, Any] = {}
        for attr_name, api_key in pub_field_map:
            val = getattr(args, attr_name, None)
            if val is not None:
                pub_obj[api_key] = val
        if pub_obj:
            dry_payload["publication"] = pub_obj

        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/upload/",
            timeout=timeout,
            json_body=dry_payload,
        )
    else:
        for idx in range(len(pub_field_map)):
            attr_name, api_key = pub_field_map[idx]
            val = getattr(args, attr_name, None)
            if val is not None:
                fields.append((api_key, str(val)))

        file_specs: list[tuple[str, Path, str, str]] = []
        for p in local_files:
            guessed_type, _ = mimetypes.guess_type(p.name)
            file_specs.append(("files", p, p.name, guessed_type or "application/octet-stream"))

        streaming_body = _StreamingMultipartBody(fields, file_specs)
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/upload/",
            timeout=timeout,
            streaming_body=streaming_body,
        )
    _emit_output(args, "upload", data)
    return EXIT_OK


def _cmd_replace(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for replace.",
        )
    file_path = Path(args.file)
    if not _safe_path_exists(file_path, code="FILE_READ_ERROR", label="file") or not _safe_path_is_file(
        file_path, code="FILE_READ_ERROR", label="file"
    ):
        raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"File not found: '{args.file}'.")

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    guessed_type, _ = mimetypes.guess_type(file_path.name)
    fields = [("expected_updated_at", expected)]
    if getattr(args, "change_note", None) is not None:
        fields.append(("change_note", str(args.change_note)))
    if getattr(args, "version_label", None) is not None:
        fields.append(("version_label", str(args.version_label)))
    streaming_body = _StreamingMultipartBody(
        fields,
        [("file", file_path, file_path.name, guessed_type or "application/octet-stream")],
    )

    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/replace/",
        timeout=timeout,
        streaming_body=streaming_body,
    )
    _emit_output(args, "replace", data)
    return EXIT_OK


def _cmd_update(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for update.",
        )

    payload: dict[str, Any] = {"expected_updated_at": expected}
    if getattr(args, "title", None) is not None:
        payload["title"] = args.title
    if getattr(args, "description", None) is not None:
        payload["description"] = args.description
    if getattr(args, "clear_category", False):
        payload["category_id"] = None
    elif getattr(args, "category_id", None) is not None:
        payload["category_id"] = args.category_id
    if getattr(args, "tags", None) is not None:
        payload["tags"] = args.tags
    if getattr(args, "record_type", None) is not None:
        payload["record_type"] = args.record_type
    if getattr(args, "clear_document_date", False):
        payload["document_date"] = None
    elif getattr(args, "document_date", None) is not None:
        payload["document_date"] = args.document_date

    group_ids = _parse_int_tokens(getattr(args, "group_id", None), flag_name="--group-id")
    if group_ids:
        payload["group_ids"] = group_ids

    if getattr(args, "clear_collections", False):
        payload["collection_ids"] = []
    else:
        collection_ids = _parse_int_tokens(getattr(args, "collection_id", None), flag_name="--collection-id")
        if collection_ids:
            payload["collection_ids"] = collection_ids

    if getattr(args, "publication_json", None) is not None:
        payload["publication"] = _parse_json_object_arg(args.publication_json, flag_name="--publication-json")
    if getattr(args, "extra_metadata_json", None) is not None:
        payload["extra_metadata"] = _parse_json_object_arg(args.extra_metadata_json, flag_name="--extra-metadata-json")
    if getattr(args, "confirm_public", False):
        payload["confirm_public"] = True
    if getattr(args, "author_role", None) is not None:
        payload["author_role"] = args.author_role
    if getattr(args, "corresponding_authors", None) is not None:
        payload["corresponding_authors"] = args.corresponding_authors
    if getattr(args, "journal_abbreviation", None) is not None:
        payload["journal_abbreviation"] = args.journal_abbreviation
    if getattr(args, "entry_overrides_json", None) is not None:
        try:
            parsed_overrides = json.loads(args.entry_overrides_json)
        except json.JSONDecodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                f"--entry-overrides-json is not valid JSON: {exc}",
            )
        if not isinstance(parsed_overrides, (list, dict)):
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                "--entry-overrides-json must be a JSON object or array.",
            )
        payload["entry_overrides"] = parsed_overrides

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="PATCH",
        path=f"/api/v1/materials/{args.material_id}/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "update", data)
    return EXIT_OK


def _parse_organize_items(args: argparse.Namespace) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    raw_ids = _parse_int_tokens(getattr(args, "ids", None), flag_name="--ids")
    if raw_ids:
        raw_expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if not raw_expected:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_EXPECTED_UPDATED_AT",
                "--expected-updated-at is required when using --ids.",
            )
        if raw_expected.startswith("{"):
            token_map = _parse_json_object_arg(raw_expected, flag_name="--expected-updated-at")
            for mat_id in raw_ids:
                tok = token_map.get(str(mat_id))
                if not isinstance(tok, str) or not tok.strip():
                    raise CLIError(
                        EXIT_USAGE,
                        "MISSING_EXPECTED_UPDATED_AT",
                        f"Missing expected_updated_at token for material_id {mat_id} in JSON map.",
                    )
                items.append({"material_id": mat_id, "expected_updated_at": tok.strip()})
        else:
            for mat_id in raw_ids:
                items.append({"material_id": mat_id, "expected_updated_at": raw_expected})

    for raw_item in getattr(args, "item", None) or []:
        id_part, sep, tok_part = str(raw_item).partition(":")
        if not sep or not tok_part.strip():
            raise CLIError(
                EXIT_USAGE,
                "INVALID_ARGUMENT",
                f"--item must use format ID:TOKEN, got {raw_item!r}.",
            )
        try:
            mat_id = int(id_part.strip())
        except ValueError:
            raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", f"Invalid material ID in --item: {raw_item!r}.")
        items.append({"material_id": mat_id, "expected_updated_at": tok_part.strip()})

    items_file = getattr(args, "items_file", None)
    if items_file:
        path = Path(items_file)
        if not _safe_path_exists(path, code="FILE_READ_ERROR", label="items file") or not _safe_path_is_file(
            path, code="FILE_READ_ERROR", label="items file"
        ):
            raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"Items file not found: '{items_file}'.")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CLIError(EXIT_USAGE, "INVALID_JSON", f"Failed to parse --items-file '{items_file}': {exc}")
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                try:
                    mat_id = int(k)
                except ValueError:
                    raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", f"Invalid material ID {k!r} in --items-file.")
                items.append({"material_id": mat_id, "expected_updated_at": str(v or "").strip()})
        elif isinstance(loaded, list):
            for entry in loaded:
                if not isinstance(entry, dict):
                    raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "Each item in --items-file list must be an object.")
                items.append(entry)
        else:
            raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--items-file must contain a JSON array or object.")

    if not items:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_ITEMS",
            "Specify target items via --item ID:TOKEN, --ids + --expected-updated-at, or --items-file.",
        )
    return items


def _cmd_organize(args: argparse.Namespace) -> int:
    items = _parse_organize_items(args)
    operations: dict[str, Any] = {}

    if getattr(args, "folder_id", None) is not None:
        operations["folder_id"] = args.folder_id
    if getattr(args, "clear_category", False):
        operations["category_id"] = None
    elif getattr(args, "category_id", None) is not None:
        operations["category_id"] = args.category_id

    add_groups = _parse_int_tokens(getattr(args, "add_groups", None), flag_name="--add-groups")
    remove_groups = _parse_int_tokens(getattr(args, "remove_groups", None), flag_name="--remove-groups")
    set_groups = _parse_int_tokens(getattr(args, "set_groups", None), flag_name="--set-groups")
    if add_groups:
        operations["add_group_ids"] = add_groups
    if remove_groups:
        operations["remove_group_ids"] = remove_groups
    if set_groups:
        operations["set_group_ids"] = set_groups

    add_cols = _parse_int_tokens(getattr(args, "add_collections", None), flag_name="--add-collections")
    remove_cols = _parse_int_tokens(getattr(args, "remove_collections", None), flag_name="--remove-collections")
    if add_cols:
        operations["add_collection_ids"] = add_cols
    if remove_cols:
        operations["remove_collection_ids"] = remove_cols

    if getattr(args, "add_tags", None) is not None:
        operations["add_tags"] = _parse_str_tokens(args.add_tags)
    if getattr(args, "remove_tags", None) is not None:
        operations["remove_tags"] = _parse_str_tokens(args.remove_tags)
    if getattr(args, "set_tags", None) is not None:
        operations["set_tags"] = _parse_str_tokens(args.set_tags)
    if getattr(args, "tags_mode", None) is not None:
        operations["tags_mode"] = str(args.tags_mode)
    if getattr(args, "tags", None) is not None:
        operations["tags"] = _parse_str_tokens(args.tags)
    if getattr(args, "record_type", None) is not None:
        operations["record_type"] = str(args.record_type)
    if getattr(args, "clear_document_date", False):
        operations["document_date"] = None
    elif getattr(args, "document_date", None) is not None:
        operations["document_date"] = str(args.document_date)
    if getattr(args, "lifecycle_status", None) is not None:
        operations["lifecycle_status"] = str(args.lifecycle_status)
    if getattr(args, "clear_assigned_reviewer", False):
        operations["clear_assigned_reviewer"] = True
    elif getattr(args, "assigned_reviewer", None) is not None:
        raw_rev = str(args.assigned_reviewer).strip()
        try:
            operations["assigned_reviewer"] = int(raw_rev)
        except ValueError:
            operations["assigned_reviewer"] = raw_rev
    if getattr(args, "clear_due_date", False):
        operations["clear_due_date"] = True
    elif getattr(args, "due_date", None) is not None:
        operations["due_date"] = str(args.due_date)
    if getattr(args, "clear_due_note", False):
        operations["clear_due_note"] = True
    elif getattr(args, "due_note", None) is not None:
        operations["due_note"] = str(args.due_note)

    if not operations:
        raise CLIError(EXIT_USAGE, "MISSING_OPERATIONS", "Specify at least one organize operation.")

    payload: dict[str, Any] = {
        "items": items,
        "operations": operations,
        "dry_run": bool(getattr(args, "dry_run", False)),
    }
    if getattr(args, "authorization_confirmed", False):
        payload["authorization_confirmed"] = True
    if getattr(args, "confirm_public", False):
        payload["confirm_public"] = True
    if getattr(args, "author_role", None) is not None:
        payload["author_role"] = args.author_role
    if getattr(args, "corresponding_authors", None) is not None:
        payload["corresponding_authors"] = args.corresponding_authors
    if getattr(args, "journal_abbreviation", None) is not None:
        payload["journal_abbreviation"] = args.journal_abbreviation
    if getattr(args, "entry_overrides_json", None) is not None:
        try:
            parsed_overrides = json.loads(args.entry_overrides_json)
        except json.JSONDecodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                f"--entry-overrides-json is not valid JSON: {exc}",
            )
        if not isinstance(parsed_overrides, (list, dict)):
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                "--entry-overrides-json must be a JSON object or array.",
            )
        payload["entry_overrides"] = parsed_overrides

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path="/api/v1/materials/batch-organize/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "organize", data)
    return EXIT_OK


def _cmd_folder(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.folder_action

    if sub == "create":
        payload: dict[str, Any] = {"name": args.name}
        if getattr(args, "parent_id", None) is not None:
            payload["parent_id"] = args.parent_id
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/projects/{args.group_id}/folders/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "rename":
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if not expected:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_EXPECTED_UPDATED_AT",
                "--expected-updated-at is required for folder rename.",
            )
        payload = {"expected_updated_at": expected, "name": args.name}
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/folders/{args.folder_id}/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "move":
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if not expected:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_EXPECTED_UPDATED_AT",
                "--expected-updated-at is required for folder move.",
            )
        to_root = bool(getattr(args, "to_root", False))
        parent_id = getattr(args, "parent_id", None)
        if not to_root and parent_id is None:
            raise CLIError(EXIT_USAGE, "MISSING_TARGET", "Specify --parent-id <id> or --to-root for folder move.")
        payload = {
            "expected_updated_at": expected,
            "parent_id": None if to_root else parent_id,
        }
        if getattr(args, "authorization_confirmed", False):
            payload["authorization_confirmed"] = True
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/folders/{args.folder_id}/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "delete":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/folders/{args.folder_id}/",
            timeout=timeout,
        )
    elif sub == "restore":
        payload = {}
        if getattr(args, "to_root", False):
            payload["parent_id"] = None
        elif getattr(args, "parent_id", None) is not None:
            payload["parent_id"] = args.parent_id
        if getattr(args, "name", None) is not None:
            payload["name"] = args.name
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/folders/{args.folder_id}/restore/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "download":
        dl_q: list[tuple[str, str]] = []
        if getattr(args, "include_manifest", False):
            dl_q.append(("include_manifest", "1"))
        if getattr(args, "include_bib", False):
            dl_q.append(("include_bib", "1"))
        return _download_stream(
            args,
            path=f"/api/v1/folders/{args.folder_id}/download/",
            fallback_filename=f"folder_{args.folder_id}.zip",
            command="folder-download",
            summary_extra={"folder_id": args.folder_id},
            query_items=dl_q or None,
        )
    elif sub == "lock":
        payload = {"is_locked": bool(getattr(args, "is_locked", True))}
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if expected:
            payload["expected_updated_at"] = expected
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/folders/{args.folder_id}/lock/",
            timeout=timeout,
            json_body=payload,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown folder action: {sub}")

    _emit_output(args, "folder", data)
    return EXIT_OK


def _cmd_star(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/star/",
        timeout=timeout,
        json_body={"starred": True},
    )
    _emit_output(args, "star", data)
    return EXIT_OK


def _cmd_unstar(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="DELETE",
        path=f"/api/v1/materials/{args.material_id}/star/",
        timeout=timeout,
    )
    _emit_output(args, "unstar", data)
    return EXIT_OK


def _cmd_starred(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    for key in ("q", "page", "page_size", "fields"):
        val = getattr(args, key, None)
        if val is not None and val != "":
            query_items.append((key, str(val)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/workspace/starred/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "starred", data)
    return EXIT_OK


def _cmd_recent(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    for key in ("tab", "limit", "page", "page_size", "fields"):
        val = getattr(args, key, None)
        if val is not None and val != "":
            query_items.append((key, str(val)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/workspace/recent/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "recent", data)
    return EXIT_OK


def _cmd_filter(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.filter_action

    if sub == "list":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/filters/saved/",
            timeout=timeout,
        )
    elif sub == "save":
        payload: dict[str, Any] = {"name": args.name}
        if getattr(args, "query_string", None) is not None:
            payload["query_string"] = args.query_string
        elif getattr(args, "query_params_json", None) is not None:
            payload["query_params"] = _parse_json_object_arg(args.query_params_json, flag_name="--query-params-json")
        else:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_QUERY",
                "Provide --query-string or --query-params-json for filter save.",
            )
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/filters/saved/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "update":
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if not expected:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_EXPECTED_UPDATED_AT",
                "--expected-updated-at is required for filter update.",
            )
        payload = {"expected_updated_at": expected}
        has_updates = False
        if getattr(args, "name", None) is not None:
            payload["name"] = args.name
            has_updates = True
        if getattr(args, "query_string", None) is not None:
            payload["query_string"] = args.query_string
            has_updates = True
        if getattr(args, "query_params_json", None) is not None:
            payload["query_params"] = _parse_json_object_arg(args.query_params_json, flag_name="--query-params-json")
            has_updates = True
        if not has_updates:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --name, --query-string, or --query-params-json.")
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/filters/saved/{args.filter_id}/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "delete":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/filters/saved/{args.filter_id}/",
            timeout=timeout,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown filter action: {sub}")

    _emit_output(args, "filter", data)
    return EXIT_OK


def _cmd_annotate(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.annotate_action

    if sub == "list":
        query_items: list[tuple[str, str]] = []
        if getattr(args, "version_number", None) is not None:
            query_items.append(("version_number", str(args.version_number)))
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/materials/{args.material_id}/annotations/",
            timeout=timeout,
            query_items=query_items,
        )
    elif sub == "add":
        payload: dict[str, Any] = {"body": args.body}
        if getattr(args, "version_id", None) is not None:
            payload["version_id"] = args.version_id
        if getattr(args, "version_number", None) is not None:
            payload["version_number"] = args.version_number
        if getattr(args, "parent_id", None) is not None:
            payload["parent_id"] = args.parent_id
        if getattr(args, "location_hint", None) is not None:
            payload["location_hint"] = args.location_hint
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/materials/{args.material_id}/annotations/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "edit":
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if not expected:
            raise CLIError(
                EXIT_USAGE,
                "MISSING_EXPECTED_UPDATED_AT",
                "--expected-updated-at is required for annotate edit.",
            )
        payload = {"expected_updated_at": expected}
        has_updates = False
        if getattr(args, "body", None) is not None:
            payload["body"] = args.body
            has_updates = True
        if getattr(args, "location_hint", None) is not None:
            payload["location_hint"] = args.location_hint
            has_updates = True
        if getattr(args, "version_id", None) is not None:
            payload["version_id"] = args.version_id
            has_updates = True
        if getattr(args, "version_number", None) is not None:
            payload["version_number"] = args.version_number
            has_updates = True
        if not has_updates:
            raise CLIError(
                EXIT_USAGE, "MISSING_FIELDS", "Specify --body, --location-hint, --version-id, or --version-number."
            )
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/annotations/{args.annotation_id}/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "resolve":
        payload = {"is_resolved": not bool(getattr(args, "reopen", False))}
        expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if expected:
            payload["expected_updated_at"] = expected
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/annotations/{args.annotation_id}/resolve/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "delete":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/annotations/{args.annotation_id}/",
            timeout=timeout,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown annotate action: {sub}")

    _emit_output(args, "annotate", data)
    return EXIT_OK


def _cmd_relate(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.relate_action

    if sub == "list":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/materials/{args.material_id}/relations/",
            timeout=timeout,
        )
    elif sub == "add":
        payload: dict[str, Any] = {
            "target_material_id": args.target_material_id,
            "relation_type": getattr(args, "relation_type", "related"),
        }
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/materials/{args.material_id}/relations/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "remove":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/materials/{args.material_id}/relations/{args.relation_id}/",
            timeout=timeout,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown relate action: {sub}")

    _emit_output(args, "relate", data)
    return EXIT_OK


def _cmd_cite(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))

    fmt = getattr(args, "format", None)
    if not fmt:
        fmt = "json" if getattr(args, "json", False) else "bibtex"

    combined_ids: list[int] = list(getattr(args, "pos_ids", None) or [])
    combined_ids.extend(_parse_int_tokens(getattr(args, "ids", None), flag_name="--ids"))
    unique_ids = list(dict.fromkeys(combined_ids))

    query_items: list[tuple[str, str]] = [("format", fmt)]
    if unique_ids:
        query_items.append(("ids", ",".join(str(i) for i in unique_ids)))
    else:
        for key in (
            "year",
            "year_from",
            "year_to",
            "cas_partition",
            "ccf_rank",
            "author",
            "author_role",
            "journal",
            "group",
            "q",
            "page",
            "page_size",
            "fields",
        ):
            val = getattr(args, key, None)
            if val is not None and val != "":
                query_items.append((key, str(val)))

    if fmt == "json":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/publications/",
            timeout=timeout,
            query_items=query_items,
        )
        _emit_output(args, "cite", data)
    elif fmt == "xlsx" or getattr(args, "output", None):
        ext_map = {
            "bibtex": "publications.bib",
            "ris": "publications.ris",
            "csljson": "publications.csl.json",
            "ieee": "publications-ieee.txt",
            "gbt7714": "publications-gbt7714.txt",
            "apa": "publications-apa.txt",
            "csv": "publications.csv",
            "xlsx": "publications.xlsx",
        }
        return _download_stream(
            args,
            path="/api/v1/publications/",
            fallback_filename=ext_map.get(fmt, f"publications.{fmt}"),
            command="cite",
            summary_extra={"format": fmt},
            query_items=query_items,
        )
    else:
        text, _ = _api_request_text(
            base_url=creds["base_url"],
            token=creds["token"],
            path="/api/v1/publications/",
            timeout=timeout,
            query_items=query_items,
        )
        if getattr(args, "json", False):
            _emit_output(args, "cite", {"format": fmt, "ids": unique_ids, "content": text})
        else:
            safe_text = _sanitize_surrogates_for_output(text)
            sys.stdout.write(safe_text)
            if safe_text and not safe_text.endswith("\n"):
                sys.stdout.write("\n")
    return EXIT_OK


def _cmd_publications_compile(args: argparse.Namespace) -> int:
    combined_ids: list[int] = list(getattr(args, "pos_ids", None) or [])
    combined_ids.extend(_parse_int_tokens(getattr(args, "ids", None), flag_name="--ids"))
    unique_ids = list(dict.fromkeys(combined_ids))

    query_items: list[tuple[str, str]] = []
    bundle_title = getattr(args, "bundle_title", None) or getattr(args, "title", None)
    if bundle_title:
        query_items.append(("bundle_title", str(bundle_title)))
    if getattr(args, "no_pdfs", False):
        query_items.append(("include_pdfs", "false"))
    if getattr(args, "include_notes", False):
        query_items.append(("include_notes", "true"))
    if getattr(args, "include_stats_sheet", None) is True:
        query_items.append(("include_stats_sheet", "true"))
    elif getattr(args, "include_stats_sheet", None) is False:
        query_items.append(("include_stats_sheet", "false"))
    if getattr(args, "format", None):
        query_items.append(("format", str(args.format)))
    if unique_ids:
        query_items.append(("ids", ",".join(str(i) for i in unique_ids)))
    else:
        for key in (
            "year",
            "year_from",
            "year_to",
            "cas_partition",
            "ccf_rank",
            "author",
            "author_role",
            "journal",
            "group",
            "q",
            "status",
        ):
            val = getattr(args, key, None)
            if val is not None and val != "":
                query_items.append((key, str(val)))
        if getattr(args, "starred", None) is True:
            query_items.append(("starred", "true"))
        elif getattr(args, "starred", None) is False:
            query_items.append(("starred", "false"))
        if getattr(args, "has_file", None) is True:
            query_items.append(("has_file", "true"))
        elif getattr(args, "has_file", None) is False:
            query_items.append(("has_file", "false"))
        for tag in getattr(args, "tag", None) or []:
            query_items.append(("tag", tag))

    return _download_stream(
        args,
        path="/api/v1/publications/compile/",
        fallback_filename="publications-compilation.zip",
        command="publications-compile",
        summary_extra={"ids": unique_ids},
        query_items=query_items or None,
    )


def _cmd_bib_import(args: argparse.Namespace) -> int:
    source = getattr(args, "source", None)
    use_stdin = bool(getattr(args, "bibtex_stdin", False)) or source == "-"
    if not use_stdin and not source:
        raise CLIError(EXIT_USAGE, "MISSING_INPUT", "Provide a BibTeX file path, '-', or --bibtex-stdin.")

    if use_stdin:
        bibtex_text = _read_stdin_utf8("BibTeX", encoding="utf-8-sig")
    else:
        path = Path(str(source))
        if not _safe_path_exists(path, code="FILE_READ_ERROR", label="BibTeX file") or not _safe_path_is_file(
            path, code="FILE_READ_ERROR", label="BibTeX file"
        ):
            raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"BibTeX file not found: '{source}'.")
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read BibTeX file '{source}': {exc}")
        for encoding in ("utf-8-sig", "gb18030", "latin-1"):
            try:
                bibtex_text = raw_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            bibtex_text = raw_bytes.decode("utf-8", errors="replace")

    if not bibtex_text.strip():
        raise CLIError(EXIT_USAGE, "EMPTY_BIBTEX", "BibTeX input cannot be empty.")

    payload: dict[str, Any] = {
        "bibtex": bibtex_text,
        "dry_run": bool(getattr(args, "dry_run", False)),
        "skip_duplicates": not bool(getattr(args, "no_skip_duplicates", False)),
    }
    group_ids = _parse_int_tokens(getattr(args, "group_id", None), flag_name="--group")
    if group_ids:
        payload["group_ids"] = group_ids
    if getattr(args, "folder_id", None) is not None:
        payload["folder_id"] = args.folder_id
    if getattr(args, "category_id", None) is not None:
        payload["category_id"] = args.category_id
    collection_ids = _parse_int_tokens(getattr(args, "collection_id", None), flag_name="--collection")
    if collection_ids:
        payload["collection_ids"] = collection_ids
    selected_indices = _parse_int_tokens(getattr(args, "selected_indices", None), flag_name="--selected-indices")
    if selected_indices:
        payload["selected_indices"] = selected_indices
    if getattr(args, "confirm_public", False):
        payload["confirm_public"] = True
    if getattr(args, "author_role", None) is not None:
        payload["author_role"] = args.author_role
    if getattr(args, "corresponding_authors", None) is not None:
        payload["corresponding_authors"] = args.corresponding_authors
    if getattr(args, "journal_abbreviation", None) is not None:
        payload["journal_abbreviation"] = args.journal_abbreviation
    if getattr(args, "entry_overrides_json", None) is not None:
        try:
            parsed_overrides = json.loads(args.entry_overrides_json)
        except json.JSONDecodeError as exc:
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                f"--entry-overrides-json is not valid JSON: {exc}",
            )
        if not isinstance(parsed_overrides, (list, dict)):
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                "--entry-overrides-json must be a JSON object or array.",
            )
        payload["entry_overrides"] = parsed_overrides

    raw_pdf_paths = list(getattr(args, "pdf_files", None) or [])
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    if raw_pdf_paths:
        pdf_paths: list[Path] = []
        for raw_p in raw_pdf_paths:
            p = Path(str(raw_p))
            if not _safe_path_exists(p, code="FILE_READ_ERROR", label="PDF file") or not _safe_path_is_file(
                p, code="FILE_READ_ERROR", label="PDF file"
            ):
                raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"PDF file not found: '{raw_p}'.")
            pdf_paths.append(p)
        fields: list[tuple[str, str]] = [
            ("bibtex", bibtex_text),
            ("dry_run", "true" if payload["dry_run"] else "false"),
            ("skip_duplicates", "true" if payload["skip_duplicates"] else "false"),
        ]
        if group_ids:
            fields.append(("group_ids", json.dumps(group_ids)))
        if getattr(args, "folder_id", None) is not None:
            fields.append(("folder_id", str(args.folder_id)))
        if getattr(args, "category_id", None) is not None:
            fields.append(("category_id", str(args.category_id)))
        if collection_ids:
            fields.append(("collection_ids", json.dumps(collection_ids)))
        if selected_indices:
            fields.append(("selected_indices", json.dumps(selected_indices)))
        if payload.get("confirm_public"):
            fields.append(("confirm_public", "true"))
        for key in ("author_role", "corresponding_authors", "journal_abbreviation"):
            if payload.get(key) is not None:
                fields.append((key, str(payload[key])))
        if "entry_overrides" in payload:
            fields.append(("entry_overrides", json.dumps(payload["entry_overrides"], ensure_ascii=False)))
        file_specs: list[tuple[str, Path, str, str]] = [("files", p, p.name, "application/pdf") for p in pdf_paths]
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/publications/import-bib/",
            timeout=timeout,
            streaming_body=_StreamingMultipartBody(fields, file_specs),
        )
    else:
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/publications/import-bib/",
            timeout=timeout,
            json_body=payload,
        )
    _emit_output(args, "bib-import", data)
    return EXIT_OK


def _cmd_delete(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    json_body: dict[str, Any] | None = None
    if getattr(args, "expected_updated_at", None) is not None:
        json_body = {"expected_updated_at": args.expected_updated_at}
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="DELETE",
        path=f"/api/v1/materials/{args.material_id}/",
        timeout=timeout,
        json_body=json_body,
    )
    _emit_output(args, "delete", data)
    return EXIT_OK


def _cmd_restore(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/restore/",
        timeout=timeout,
    )
    _emit_output(args, "restore", data)
    return EXIT_OK


def _cmd_version_restore(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for version-restore.",
        )
    payload: dict[str, Any] = {"expected_updated_at": expected}
    if getattr(args, "change_note", None) is not None:
        payload["change_note"] = args.change_note
    if getattr(args, "version_label", None) is not None:
        payload["version_label"] = args.version_label
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/versions/{args.version_id}/restore/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "version-restore", data)
    return EXIT_OK


def _cmd_version_retry(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/versions/{args.version_id}/retry/",
        timeout=timeout,
    )
    _emit_output(args, "version-retry", data)
    return EXIT_OK


def _cmd_batch_status(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/batches/{args.batch_id}/status/",
        timeout=timeout,
    )
    _emit_output(args, "batch-status", data)
    return EXIT_OK


def _cmd_deleted_list(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    for key in ("q", "page", "page_size", "fields"):
        val = getattr(args, key, None)
        if val is not None and val != "":
            query_items.append((key, str(val)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/materials/deleted/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "deleted-list", data)
    return EXIT_OK


# ---------------------------------------------------------------------------
# Stage B2 Commands & Bidirectional Sync
# ---------------------------------------------------------------------------

_MAX_SYNC_DEPTH = 20
_MAX_SYNC_PATH_LEN = 2048


def _cmd_lock(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    payload: dict[str, Any] = {"is_locked": bool(args.is_locked)}
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if expected:
        payload["expected_updated_at"] = expected
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/lock/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "lock", data)
    return EXIT_OK


def _cmd_lifecycle(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for lifecycle transitions.",
        )
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/lifecycle/",
        timeout=timeout,
        json_body={
            "lifecycle_status": args.lifecycle_status,
            "expected_updated_at": expected,
        },
    )
    _emit_output(args, "lifecycle", data)
    return EXIT_OK


def _cmd_review(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {}
    if getattr(args, "clear_due_date", False):
        payload["due_date"] = None
    elif getattr(args, "due_date", None) is not None:
        payload["due_date"] = str(args.due_date)
    if getattr(args, "clear_due_note", False):
        payload["due_note"] = None
    elif getattr(args, "due_note", None) is not None:
        payload["due_note"] = str(args.due_note)
    if getattr(args, "clear_reviewer", False):
        payload["assigned_reviewer"] = None
    elif getattr(args, "assigned_reviewer", None) is not None:
        raw_rev = str(args.assigned_reviewer).strip()
        try:
            payload["assigned_reviewer"] = int(raw_rev)
        except ValueError:
            payload["assigned_reviewer"] = raw_rev

    if not payload:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_INPUT",
            "Provide at least one of --due-date/--clear-due-date, --due-note/--clear-due-note, or --assigned-reviewer/--clear-reviewer.",
        )

    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if expected:
        payload["expected_updated_at"] = expected

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/review/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "review", data)
    return EXIT_OK


def _cmd_search_passages(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    for key in ("q", "group", "record_type", "material_id", "page", "page_size"):
        val = getattr(args, key, None)
        if val is not None:
            query_items.append((key, str(val)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/search/passages/",
        query_items=query_items or None,
        timeout=timeout,
    )
    _emit_output(args, "search-passages", data)
    return EXIT_OK


def _cmd_notifications(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "unread_only", False):
        query_items.append(("unread_only", "true"))
    for key in ("page", "page_size"):
        val = getattr(args, key, None)
        if val is not None:
            query_items.append((key, str(val)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/notifications/",
        query_items=query_items or None,
        timeout=timeout,
    )
    _emit_output(args, "notifications", data)
    return EXIT_OK


def _cmd_notification_read(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    mark_all = bool(getattr(args, "all", False))
    notif_id = getattr(args, "notification_id", None)
    if mark_all and notif_id is not None:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "Specify either notification_id or --all, not both.")
    if not mark_all and notif_id is None:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "Either notification_id or --all is required.")
    path = "/api/v1/notifications/read-all/" if mark_all else f"/api/v1/notifications/{int(notif_id)}/read/"
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=path,
        timeout=timeout,
        json_body={},
    )
    _emit_output(args, "notification-read", data)
    return EXIT_OK


def _cmd_similar_materials(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "limit", None) is not None:
        query_items.append(("limit", str(int(args.limit))))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{int(args.material_id)}/similar/",
        query_items=query_items or None,
        timeout=timeout,
    )
    _emit_output(args, "similar-materials", data)
    return EXIT_OK


def _cmd_material_graph(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "hops", None) is not None:
        query_items.append(("hops", str(int(args.hops))))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{int(args.material_id)}/graph/",
        query_items=query_items or None,
        timeout=timeout,
    )
    _emit_output(args, "material-graph", data)
    return EXIT_OK


def _cmd_bulk_lifecycle(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    payload: dict[str, Any] = {"lifecycle_status": args.lifecycle_status}
    items_file = getattr(args, "items_file", None)
    raw_ids = _parse_int_tokens(getattr(args, "material_ids", None), flag_name="--material-ids")
    if items_file:
        try:
            loaded = json.loads(Path(items_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CLIError(EXIT_USAGE, "INVALID_ITEMS_FILE", f"Failed to read --items-file: {exc}") from exc
        if not isinstance(loaded, list) or not loaded:
            raise CLIError(EXIT_USAGE, "INVALID_ITEMS_FILE", "--items-file must contain a non-empty JSON list.")
        payload["items"] = loaded
    elif raw_ids:
        payload["material_ids"] = raw_ids
    else:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "Either --material-ids or --items-file is required.")

    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path="/api/v1/materials/bulk/lifecycle/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "bulk-lifecycle", data)
    return EXIT_OK


def _cmd_cross_group_move(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for cross-group-move.",
        )
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    payload: dict[str, Any] = {
        "target_group_id": args.target_group_id,
        "expected_updated_at": expected,
        "shared_group_mode": args.shared_group_mode,
    }
    if getattr(args, "target_folder_id", None) is not None:
        payload["target_folder_id"] = args.target_folder_id
    if getattr(args, "confirm_public", False):
        payload["confirm_public"] = True
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/cross-group-move/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "cross-group-move", data)
    return EXIT_OK


def _cmd_diff(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = []
    if getattr(args, "v1", None) is not None:
        query_items.append(("v1", str(args.v1)))
    if getattr(args, "v2", None) is not None:
        query_items.append(("v2", str(args.v2)))
    if getattr(args, "context", None) is not None:
        query_items.append(("context", str(args.context)))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{args.material_id}/diff/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "diff", data)
    return EXIT_OK


def _cmd_zip_entries(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{args.material_id}/zip-entries/",
        timeout=timeout,
    )
    _emit_output(args, "zip-entries", data)
    return EXIT_OK


def _cmd_zip_download(args: argparse.Namespace) -> int:
    member_path = str(getattr(args, "member_path", "") or "").strip()
    if not member_path:
        raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--path is required.")
    leaf = Path(member_path.replace("\\", "/")).name or f"material_{args.material_id}_member"
    return _download_stream(
        args,
        path=f"/api/v1/materials/{args.material_id}/zip-entries/download/",
        fallback_filename=leaf,
        command="zip-download",
        summary_extra={"material_id": args.material_id, "member_path": member_path},
        query_items=[("path", member_path)],
    )


def _cmd_extract_zip(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    payload: dict[str, Any] = {}
    if getattr(args, "group_id", None) is not None:
        payload["group_id"] = args.group_id
    if getattr(args, "target_folder_id", None) is not None:
        payload["target_folder_id"] = args.target_folder_id
    if getattr(args, "tags", None) is not None:
        payload["tags"] = args.tags
    if getattr(args, "category_id", None) is not None:
        payload["category_id"] = args.category_id
    if getattr(args, "record_type", None) is not None:
        payload["record_type"] = args.record_type
    if getattr(args, "lifecycle_status", None) is not None:
        payload["lifecycle_status"] = args.lifecycle_status
    if getattr(args, "title_prefix", None) is not None:
        payload["title_prefix"] = args.title_prefix
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/extract-zip/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "extract-zip", data)
    return EXIT_OK


def _cmd_adopt_metadata(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for adopt-metadata.",
        )
    payload: dict[str, Any] = {"expected_updated_at": expected}
    if getattr(args, "overwrite", False):
        payload["overwrite"] = True
    if getattr(args, "mode", None) is not None:
        payload["mode"] = str(args.mode)
    fields = _parse_str_tokens(getattr(args, "fields", None))
    if fields:
        payload["fields"] = fields
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/adopt-metadata/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "adopt-metadata", data)
    return EXIT_OK


def _cmd_convert_to_zip(args: argparse.Namespace) -> int:
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if not expected:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_EXPECTED_UPDATED_AT",
            "--expected-updated-at is required for convert-to-zip.",
        )
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/convert-to-zip/",
        timeout=timeout,
        json_body={"expected_updated_at": expected},
    )
    _emit_output(args, "convert-to-zip", data)
    return EXIT_OK


def _cmd_bulk_metadata(args: argparse.Namespace) -> int:
    file_arg = getattr(args, "file", None)
    rows_json_arg = getattr(args, "rows_json", None)
    if bool(file_arg) == bool(rows_json_arg):
        raise CLIError(
            EXIT_USAGE,
            "CLI_USAGE_ERROR",
            "Specify either --file <csv|xlsx> or --rows-json <json>, not both.",
        )
    dry_run = bool(getattr(args, "dry_run", False))
    atomic = bool(getattr(args, "atomic", False))
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    if file_arg:
        path = Path(str(file_arg))
        if not _safe_path_exists(path, code="FILE_READ_ERROR", label="metadata file") or not _safe_path_is_file(
            path, code="FILE_READ_ERROR", label="metadata file"
        ):
            raise CLIError(EXIT_USAGE, "FILE_NOT_FOUND", f"Metadata file not found: '{file_arg}'.")
        guessed_type, _ = mimetypes.guess_type(path.name)
        form_fields = [("dry_run", "true" if dry_run else "false")]
        if atomic:
            form_fields.append(("atomic", "true"))
        streaming_body = _StreamingMultipartBody(
            form_fields,
            [("metadata_file", path, path.name, guessed_type or "application/octet-stream")],
        )
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/bulk-metadata/",
            timeout=timeout,
            streaming_body=streaming_body,
        )
    else:
        try:
            parsed_rows = json.loads(str(rows_json_arg))
        except json.JSONDecodeError as exc:
            raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"--rows-json is not valid JSON: {exc}") from exc
        if not isinstance(parsed_rows, list) or not parsed_rows:
            raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", "--rows-json must be a non-empty JSON array.")
        json_payload: dict[str, Any] = {"dry_run": dry_run, "rows": parsed_rows}
        if atomic:
            json_payload["atomic"] = True
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/bulk-metadata/",
            timeout=timeout,
            json_body=json_payload,
        )
    _emit_output(args, "bulk-metadata", data)
    return EXIT_OK


def _cmd_collection(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.collection_action
    if sub == "list":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/collections/",
            timeout=timeout,
        )
    elif sub == "create":
        payload: dict[str, Any] = {"name": args.name}
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        group_ids = _parse_int_tokens(getattr(args, "group_id", None), flag_name="--group-id")
        if group_ids:
            payload["group_ids"] = group_ids
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/collections/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "get":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/collections/{args.collection_id}/",
            timeout=timeout,
        )
    elif sub == "update":
        payload = {}
        if getattr(args, "name", None) is not None:
            payload["name"] = args.name
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        if getattr(args, "expected_updated_at", None):
            payload["expected_updated_at"] = args.expected_updated_at
        if not payload:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --name or --description.")
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/collections/{args.collection_id}/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "delete":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/collections/{args.collection_id}/",
            timeout=timeout,
        )
    elif sub == "add-item":
        payload = {"material_id": args.material_id}
        if getattr(args, "position", None) is not None:
            payload["position"] = args.position
        if getattr(args, "curator_note", None) is not None:
            payload["curator_note"] = args.curator_note
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/collections/{args.collection_id}/items/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "reorder":
        ordered_ids = _parse_int_tokens(getattr(args, "material_ids", None), flag_name="--material-ids")
        if not ordered_ids:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --material-ids.")
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/collections/{args.collection_id}/items/",
            timeout=timeout,
            json_body={"ordered_material_ids": ordered_ids},
        )
    elif sub == "remove-item":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="DELETE",
            path=f"/api/v1/collections/{args.collection_id}/items/{args.material_id}/",
            timeout=timeout,
        )
    elif sub == "export":
        return _download_stream(
            args,
            path=f"/api/v1/collections/{args.collection_id}/export/",
            fallback_filename=f"collection-{args.collection_id}.zip",
            command="collection-export",
            summary_extra={"collection_id": args.collection_id},
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown collection action: {sub}")
    _emit_output(args, "collection", data)
    return EXIT_OK


def _cmd_tag(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.tag_action
    if sub == "list":
        query_items: list[tuple[str, str]] = []
        if getattr(args, "q", None):
            query_items.append(("q", str(args.q)))
        if getattr(args, "limit", None) is not None:
            query_items.append(("limit", str(args.limit)))
        if getattr(args, "group", None) is not None:
            query_items.append(("group", str(args.group)))
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/tags/",
            timeout=timeout,
            query_items=query_items,
        )
    elif sub == "merge":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/tags/merge/",
            timeout=timeout,
            json_body={"source": args.source, "target_name": args.target_name},
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown tag action: {sub}")
    _emit_output(args, "tag", data)
    return EXIT_OK


def _cmd_group(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.group_action
    if sub == "memberships":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/projects/{args.group_id}/memberships/",
            timeout=timeout,
        )
    elif sub == "set-role":
        payload: dict[str, Any] = {"role": args.role}
        if getattr(args, "user_id", None) is not None:
            payload["user_id"] = args.user_id
        elif getattr(args, "username", None):
            payload["username"] = args.username
        else:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --user-id or --username.")
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/projects/{args.group_id}/memberships/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "remove-member":
        if getattr(args, "user_id", None) is not None:
            data = _api_request_json(
                base_url=creds["base_url"],
                token=creds["token"],
                method="DELETE",
                path=f"/api/v1/projects/{args.group_id}/memberships/{args.user_id}/",
                timeout=timeout,
            )
        elif getattr(args, "username", None):
            data = _api_request_json(
                base_url=creds["base_url"],
                token=creds["token"],
                method="DELETE",
                path=f"/api/v1/projects/{args.group_id}/memberships/",
                timeout=timeout,
                json_body={"username": args.username},
            )
        else:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --user-id or --username.")
    elif sub == "settings":
        payload = {}
        if getattr(args, "allow_public_write", None) is not None:
            payload["allow_public_write"] = bool(args.allow_public_write)
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        if not payload:
            raise CLIError(
                EXIT_USAGE, "MISSING_FIELDS", "Specify --allow-public-write/--no-allow-public-write or --description."
            )
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="PATCH",
            path=f"/api/v1/projects/{args.group_id}/settings/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "transfer-ownership":
        payload = {}
        if getattr(args, "from_user_id", None) is not None:
            payload["from_user_id"] = args.from_user_id
        elif getattr(args, "from_username", None):
            payload["from_username"] = args.from_username
        else:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --from-user-id or --from-username.")
        if getattr(args, "to_user_id", None) is not None:
            payload["to_user_id"] = args.to_user_id
        elif getattr(args, "to_username", None):
            payload["to_username"] = args.to_username
        else:
            raise CLIError(EXIT_USAGE, "MISSING_FIELDS", "Specify --to-user-id or --to-username.")
        material_ids = _parse_int_tokens(getattr(args, "material_ids", None), flag_name="--material-ids")
        if material_ids:
            payload["material_ids"] = material_ids
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/projects/{args.group_id}/transfer-ownership/",
            timeout=timeout,
            json_body=payload,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown group action: {sub}")
    _emit_output(args, "group", data)
    return EXIT_OK


def _cmd_folder_template(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.template_action
    if sub == "list":
        query_items: list[tuple[str, str]] = []
        if getattr(args, "group", None) is not None:
            query_items.append(("group", str(args.group)))
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/folder-templates/",
            timeout=timeout,
            query_items=query_items,
        )
    elif sub == "create":
        raw_struct = (getattr(args, "structure_json", None) or "").strip()
        try:
            parsed_struct = json.loads(raw_struct)
        except json.JSONDecodeError as exc:
            raise CLIError(EXIT_USAGE, "INVALID_JSON", f"--structure-json must be valid JSON: {exc}") from exc
        if not isinstance(parsed_struct, list):
            raise CLIError(EXIT_USAGE, "INVALID_JSON", "--structure-json must be a JSON list.")
        payload: dict[str, Any] = {"name": args.name, "structure_json": parsed_struct}
        if getattr(args, "description", None) is not None:
            payload["description"] = args.description
        if getattr(args, "group_id", None) is not None:
            payload["group_id"] = args.group_id
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/folder-templates/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "apply":
        payload = {"template_id": args.template_id}
        if getattr(args, "parent_folder_id", None) is not None:
            payload["parent_folder_id"] = args.parent_folder_id
        if getattr(args, "dry_run", False):
            payload["dry_run"] = True
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/projects/{args.group_id}/apply-template/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "backfill":
        payload = {}
        if getattr(args, "template_id", None) is not None:
            payload["template_id"] = args.template_id
        if getattr(args, "parent_folder_id", None) is not None:
            payload["parent_folder_id"] = args.parent_folder_id
        if getattr(args, "dry_run", False):
            payload["dry_run"] = True
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/projects/{args.group_id}/backfill-template/",
            timeout=timeout,
            json_body=payload,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown folder-template action: {sub}")
    _emit_output(args, "folder-template", data)
    return EXIT_OK


def _cmd_journals(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.journals_action
    if sub == "list":
        query_items: list[tuple[str, str]] = []
        for key, param in (
            ("q", "q"),
            ("filter", "filter"),
            ("cas_partition", "cas_partition"),
            ("ccf_rank", "ccf_rank"),
            ("page", "page"),
            ("page_size", "page_size"),
        ):
            val = getattr(args, key, None)
            if val is not None and val != "":
                query_items.append((param, str(val)))
        if getattr(args, "is_top", None) is True:
            query_items.append(("is_top", "true"))
        elif getattr(args, "is_top", None) is False:
            query_items.append(("is_top", "false"))
        if getattr(args, "include_inactive", False):
            query_items.append(("include_inactive", "true"))
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/journals/",
            timeout=timeout,
            query_items=query_items,
        )
    elif sub == "sync":
        dry_run = not bool(getattr(args, "apply", False))
        if getattr(args, "dry_run", False):
            dry_run = True
        payload: dict[str, Any] = {
            "dry_run": dry_run,
            "overwrite": bool(getattr(args, "overwrite", False)),
            "merge_conferences": bool(getattr(args, "merge_conferences", False)),
            "create_missing": not bool(getattr(args, "no_create_missing", False)),
        }
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/journals/sync/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "merge":
        source_ids = _parse_int_tokens(getattr(args, "source_ids", None), flag_name="--source-ids")
        if not source_ids:
            raise CLIError(EXIT_USAGE, "MISSING_INPUT", "Specify at least one --source-ids journal ID.")
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/journals/merge/",
            timeout=timeout,
            json_body={"target_id": args.target_id, "source_ids": source_ids},
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown journals action: {sub}")
    _emit_output(args, "journals", data)
    return EXIT_OK


def _cmd_suggested_metadata(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.suggested_action
    if sub == "list":
        query_items: list[tuple[str, str]] = []
        for key in ("group", "q", "page", "page_size"):
            val = getattr(args, key, None)
            if val is not None and val != "":
                query_items.append((key, str(val)))
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/materials/suggested-metadata/",
            timeout=timeout,
            query_items=query_items,
        )
    elif sub in {"accept", "dismiss"}:
        combined_ids: list[int] = list(getattr(args, "pos_ids", None) or [])
        combined_ids.extend(_parse_int_tokens(getattr(args, "material_ids", None), flag_name="--material-ids"))
        unique_ids = list(dict.fromkeys(combined_ids))
        if not unique_ids:
            raise CLIError(EXIT_USAGE, "MISSING_INPUT", "Provide one or more material IDs.")
        payload: dict[str, Any] = {"action": sub}
        raw_expected = (getattr(args, "expected_updated_at", None) or "").strip()
        if len(unique_ids) == 1:
            payload["material_id"] = unique_ids[0]
            if raw_expected:
                payload["expected_updated_at"] = raw_expected
        else:
            payload["material_ids"] = unique_ids
            if raw_expected:
                if raw_expected.startswith("{"):
                    try:
                        parsed_map = json.loads(raw_expected)
                    except json.JSONDecodeError as exc:
                        raise CLIError(
                            EXIT_USAGE, "INVALID_JSON", f"--expected-updated-at is not valid JSON: {exc}"
                        ) from exc
                    if not isinstance(parsed_map, dict):
                        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", "--expected-updated-at JSON must be an object.")
                    payload["expected_updated_ats"] = parsed_map
                else:
                    payload["expected_updated_ats"] = {str(mid): raw_expected for mid in unique_ids}
        if sub == "accept" and getattr(args, "fields", None):
            payload["fields"] = _parse_str_tokens(args.fields)
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path="/api/v1/materials/suggested-metadata/review/",
            timeout=timeout,
            json_body=payload,
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown suggested-metadata action: {sub}")
    _emit_output(args, "suggested-metadata", data)
    return EXIT_OK


def _cmd_reextract(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    payload: dict[str, Any] = {}
    expected = (getattr(args, "expected_updated_at", None) or "").strip()
    if expected:
        payload["expected_updated_at"] = expected
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path=f"/api/v1/materials/{args.material_id}/reextract/",
        timeout=timeout,
        json_body=payload or None,
    )
    _emit_output(args, "reextract", data)
    return EXIT_OK


def _cmd_bulk_review(args: argparse.Namespace) -> int:
    items = _parse_organize_items(args)
    operations: dict[str, Any] = {}
    if getattr(args, "lifecycle_status", None) is not None:
        operations["lifecycle_status"] = str(args.lifecycle_status)
    if getattr(args, "clear_assigned_reviewer", False):
        operations["clear_assigned_reviewer"] = True
    elif getattr(args, "assigned_reviewer", None) is not None:
        raw_rev = str(args.assigned_reviewer).strip()
        try:
            operations["assigned_reviewer"] = int(raw_rev)
        except ValueError:
            operations["assigned_reviewer"] = raw_rev
    if getattr(args, "clear_due_date", False):
        operations["clear_due_date"] = True
    elif getattr(args, "due_date", None) is not None:
        operations["due_date"] = str(args.due_date)
    if getattr(args, "clear_due_note", False):
        operations["clear_due_note"] = True
    elif getattr(args, "due_note", None) is not None:
        operations["due_note"] = str(args.due_note)
    if not operations:
        raise CLIError(
            EXIT_USAGE,
            "MISSING_OPERATIONS",
            "Specify at least one of --lifecycle-status, --assigned-reviewer/--clear-assigned-reviewer, --due-date/--clear-due-date, or --due-note/--clear-due-note.",
        )
    payload: dict[str, Any] = {
        "items": items,
        "operations": operations,
        "dry_run": bool(getattr(args, "dry_run", False)),
    }
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="POST",
        path="/api/v1/materials/batch-organize/",
        timeout=timeout,
        json_body=payload,
    )
    _emit_output(args, "bulk-review", data)
    return EXIT_OK


def _cmd_stats_research(args: argparse.Namespace) -> int:
    query_items: list[tuple[str, str]] = []
    group_val = getattr(args, "group", None)
    if group_val is not None:
        if int(group_val) < 1:
            raise CLIError(EXIT_USAGE, "VALIDATION_ERROR", "--group must be >= 1.")
        query_items.append(("group", str(int(group_val))))
    year_from = getattr(args, "year_from", None)
    if year_from is not None:
        yf = int(year_from)
        if yf < 1900 or yf > 2100:
            raise CLIError(EXIT_USAGE, "VALIDATION_ERROR", "--year-from must be between 1900 and 2100.")
        query_items.append(("year_from", str(yf)))
    year_to = getattr(args, "year_to", None)
    if year_to is not None:
        yt = int(year_to)
        if yt < 1900 or yt > 2100:
            raise CLIError(EXIT_USAGE, "VALIDATION_ERROR", "--year-to must be between 1900 and 2100.")
        query_items.append(("year_to", str(yt)))
    if year_from is not None and year_to is not None and int(year_from) > int(year_to):
        raise CLIError(EXIT_USAGE, "VALIDATION_ERROR", "--year-from cannot exceed --year-to.")

    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path="/api/v1/stats/research/",
        timeout=timeout,
        query_items=query_items,
    )
    _emit_output(args, "stats-research", data)
    return EXIT_OK


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(r"\[")
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                parts.append(f"[{stuff}]")
                i = j + 1
                continue
        else:
            parts.append(re.escape(ch))
        i += 1
    return re.compile("^" + "".join(parts) + "$")


def _load_teaminfo_ignore_rules(local_dir: Path) -> list[dict[str, Any]]:
    ignore_path = local_dir / ".teaminfoignore"
    if os.path.islink(ignore_path):
        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink .teaminfoignore: {ignore_path}")
    if not ignore_path.exists():
        return []
    if not ignore_path.is_file():
        raise CLIError(EXIT_USAGE, "INVALID_PATH", f".teaminfoignore is not a regular file: {ignore_path}")
    try:
        raw_text = ignore_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Failed to read .teaminfoignore: {exc}") from exc

    rules: list[dict[str, Any]] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:]
        elif line.startswith("\\!") or line.startswith("\\#"):
            line = line[1:]
        line = line.strip()
        if not line:
            continue
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue
        anchored = line.startswith("/")
        if anchored:
            line = line.lstrip("/")
        if "/" in line:
            anchored = True
        rules.append(
            {
                "negated": negated,
                "dir_only": dir_only,
                "anchored": anchored,
                "regex": _glob_to_regex(line),
            }
        )
    return rules


_SYNC_MANIFEST_NAME = ".teaminfo-sync-manifest.json"
_DEFAULT_MAX_UPLOAD_SIZE = 100 * 1024 * 1024


def _cmd_page_matches(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    query_items: list[tuple[str, str]] = [("q", str(getattr(args, "q", "") or ""))]
    if getattr(args, "version_id", None) is not None:
        query_items.append(("version_id", str(int(args.version_id))))
    data = _api_request_json(
        base_url=creds["base_url"],
        token=creds["token"],
        method="GET",
        path=f"/api/v1/materials/{int(args.material_id)}/preview/page-matches/",
        query_items=query_items,
        timeout=timeout,
    )
    _emit_output(args, "page-matches", data)
    return EXIT_OK


def _cmd_share(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.share_action
    mat_id = int(args.material_id)

    if sub == "list":
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path=f"/api/v1/materials/{mat_id}/shares/",
            timeout=timeout,
        )
    elif sub == "create":
        payload: dict[str, Any] = {}
        if getattr(args, "ttl_hours", None) is not None:
            payload["ttl_hours"] = int(args.ttl_hours)
        if getattr(args, "ttl_days", None) is not None:
            payload["ttl_days"] = int(args.ttl_days)
        if getattr(args, "expires_at", None) is not None:
            payload["expires_at"] = str(args.expires_at)
        if getattr(args, "max_views", None) is not None:
            payload["max_views"] = int(args.max_views)
        if getattr(args, "passcode", None) is not None:
            payload["passcode"] = str(args.passcode)
        if getattr(args, "no_download", False):
            payload["allow_download"] = False
        if getattr(args, "label", None) is not None:
            payload["label"] = str(args.label)
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/materials/{mat_id}/shares/",
            timeout=timeout,
            json_body=payload,
        )
    elif sub == "revoke":
        share_id = int(args.share_id)
        data = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="POST",
            path=f"/api/v1/materials/{mat_id}/shares/{share_id}/revoke/",
            timeout=timeout,
            json_body={},
        )
    else:
        raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown share action: {sub}")

    _emit_output(args, "share", data)
    return EXIT_OK


def _is_ignored_by_rules(rel_posix: str, *, is_dir: bool, rules: list[dict[str, Any]]) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    if name in (".git", ".teaminfoignore", _SYNC_MANIFEST_NAME):
        return True
    ignored = False
    for rule in rules:
        if rule["dir_only"] and not is_dir:
            continue
        target = rel_posix if rule["anchored"] else name
        matched = bool(rule["regex"].match(target))
        if not matched and not rule["anchored"]:
            matched = bool(rule["regex"].match(rel_posix))
        if matched:
            ignored = not rule["negated"]
    return ignored


def _scan_local_sync_tree(local_dir: Path, rules: list[dict[str, Any]]) -> list[tuple[tuple[str, ...], str, Path, str]]:
    if os.path.islink(local_dir):
        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink directory: {local_dir}")
    if not local_dir.exists() or not local_dir.is_dir():
        raise CLIError(EXIT_USAGE, "INVALID_PATH", f"Local directory does not exist: {local_dir}")

    collected: list[tuple[tuple[str, ...], str, Path, str]] = []

    def _walk(curr_dir: Path, rel_parts: tuple[str, ...]) -> None:
        try:
            entries = sorted(os.scandir(curr_dir), key=lambda e: e.name)
        except OSError as exc:
            raise CLIError(EXIT_USAGE, "FILE_READ_ERROR", f"Cannot list directory '{curr_dir}': {exc}") from exc

        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink during sync: {entry_path}")
            name = entry.name
            if "\x00" in name:
                raise CLIError(EXIT_USAGE, "INVALID_PATH", f"Refusing filename with NUL byte: {name!r}")
            rel_posix = "/".join((*rel_parts, name))
            is_dir = entry.is_dir(follow_symlinks=False)
            if name in (".git", _SYNC_MANIFEST_NAME):
                continue
            if _is_ignored_by_rules(rel_posix, is_dir=is_dir, rules=rules):
                continue
            if is_dir:
                _walk(entry_path, (*rel_parts, name))
            elif entry.is_file(follow_symlinks=False):
                sha256_hex = _compute_file_sha256(entry_path)
                collected.append((rel_parts, name, entry_path, sha256_hex))

    _walk(local_dir, ())
    return collected


def _load_sync_manifest(local_dir: Path) -> dict[str, Any]:
    manifest_path = local_dir / _SYNC_MANIFEST_NAME
    if os.path.islink(manifest_path):
        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink sync manifest: {manifest_path}")
    if not manifest_path.exists():
        return {"version": 1, "folder_id": None, "entries": {}}
    if not manifest_path.is_file():
        return {"version": 1, "folder_id": None, "entries": {}}
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"version": 1, "folder_id": None, "entries": {}}
    if not isinstance(loaded, dict) or not isinstance(loaded.get("entries"), dict):
        return {"version": 1, "folder_id": None, "entries": {}}
    return {
        "version": int(loaded.get("version") or 1),
        "folder_id": loaded.get("folder_id"),
        "entries": dict(loaded["entries"]),
    }


def _save_sync_manifest(local_dir: Path, folder_id: int, entries: dict[str, Any]) -> None:
    manifest_path = local_dir / _SYNC_MANIFEST_NAME
    if os.path.islink(manifest_path):
        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink sync manifest: {manifest_path}")
    payload = {
        "version": 1,
        "folder_id": int(folder_id),
        "entries": entries,
    }
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".teaminfo_manifest_", suffix=".tmp", dir=str(local_dir))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, manifest_path)
        tmp_path = None
    except (OSError, UnicodeEncodeError, ValueError) as exc:
        raise CLIError(EXIT_USAGE, "WRITE_ERROR", f"Failed to write sync manifest '{manifest_path}': {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_manifest_watermark_match(
    manifest_entries: dict[str, Any],
    *,
    rel_display: str,
    material_id: int,
    remote_sha: str,
    local_sha: str,
    version_id: int | None = None,
    check_version_id: bool = False,
) -> bool:
    entry = manifest_entries.get(rel_display)
    if not isinstance(entry, dict):
        return False
    if entry.get("material_id") != material_id:
        return False
    if check_version_id and entry.get("version_id") != version_id:
        return False
    entry_remote_sha = str(entry.get("remote_sha256") or "").lower()
    entry_downloaded_sha = str(entry.get("downloaded_sha256") or "").lower()
    return bool(remote_sha and entry_remote_sha == remote_sha and entry_downloaded_sha == local_sha)


def _fetch_sync_max_upload_size(creds: dict[str, Any], timeout: float) -> int:
    try:
        caps = _api_request_json(
            base_url=creds["base_url"],
            token=creds["token"],
            method="GET",
            path="/api/v1/capabilities/",
            timeout=timeout,
        )
    except CLIError:
        return _DEFAULT_MAX_UPLOAD_SIZE
    if isinstance(caps, dict):
        limits = caps.get("limits")
        if isinstance(limits, dict):
            raw_max = limits.get("max_upload_size")
            if not isinstance(raw_max, bool) and isinstance(raw_max, int) and raw_max > 0:
                return raw_max
    return _DEFAULT_MAX_UPLOAD_SIZE


def _find_child_folder_id_in_tree(nodes: list[dict[str, Any]], parent_fid: int, name: str) -> int | None:
    target_cf = name.casefold()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        children = node.get("children") or []
        if node.get("id") == parent_fid:
            for child in children:
                if isinstance(child, dict) and str(child.get("name") or "").casefold() == target_cf:
                    return int(child["id"])
        nested = _find_child_folder_id_in_tree(children, parent_fid, name)
        if nested is not None:
            return nested
    return None


def _extract_upload_material_id(res: dict[str, Any]) -> Any:
    if res.get("material_id") is not None:
        return res.get("material_id")
    created_items = res.get("items") or []
    return created_items[0].get("id") if created_items else None


def _extract_replace_version_number(res: dict[str, Any]) -> Any:
    if res.get("version_number") is not None:
        return res.get("version_number")
    return (res.get("current_version") or {}).get("version_number")


def _next_conflict_backup_path(target_path: Path) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    stem = target_path.stem
    suffix = target_path.suffix
    candidate = target_path.with_name(f"{stem}.conflict-{ts}{suffix}")
    counter = 1
    while candidate.exists() or os.path.islink(candidate):
        candidate = target_path.with_name(f"{stem}.conflict-{ts}-{counter}{suffix}")
        counter += 1
    return candidate


def _discover_folder_tree_and_materials(
    *,
    base_url: str,
    token: str,
    timeout: float,
    folder_id: int,
) -> tuple[int, dict[str, Any], dict[int, tuple[str, ...]], dict[tuple[str, ...], int], list[dict[str, Any]]]:
    me_data = _api_request_json(
        base_url=base_url,
        token=token,
        method="GET",
        path="/api/v1/me/",
        timeout=timeout,
    )
    groups = me_data.get("accessible_groups") or []
    tree_data = None
    group_id = None
    for grp in groups:
        gid = grp.get("id")
        if gid is None:
            continue
        try:
            candidate = _api_request_json(
                base_url=base_url,
                token=token,
                method="GET",
                path=f"/api/v1/projects/{gid}/tree/",
                timeout=timeout,
                query_items=[("folder_id", str(folder_id))],
            )
            tree_data = candidate
            group_id = int(gid)
            break
        except CLIError as exc:
            if exc.exit_code == EXIT_NOT_FOUND or exc.code == "NOT_FOUND":
                continue
            raise

    if tree_data is None or group_id is None or not (tree_data.get("tree") or []):
        raise CLIError(EXIT_NOT_FOUND, "NOT_FOUND", f"Folder {folder_id} not found.")

    root_node = tree_data["tree"][0]
    folder_id_to_rel: dict[int, tuple[str, ...]] = {}
    rel_to_folder_id: dict[tuple[str, ...], int] = {}

    def _index_tree(node: dict[str, Any], rel_parts: tuple[str, ...]) -> None:
        fid = int(node["id"])
        folder_id_to_rel[fid] = rel_parts
        rel_to_folder_id[rel_parts] = fid
        for child in node.get("children") or []:
            _index_tree(child, (*rel_parts, str(child["name"])))

    _index_tree(root_node, ())

    remote_materials: list[dict[str, Any]] = []
    page = 1
    while True:
        page_data = _api_request_json(
            base_url=base_url,
            token=token,
            method="GET",
            path="/api/v1/materials/",
            timeout=timeout,
            query_items=[
                ("folder", str(folder_id)),
                ("recursive", "true"),
                ("page", str(page)),
                ("page_size", "100"),
            ],
        )
        remote_materials.extend(page_data.get("items") or [])
        pagination = page_data.get("pagination") or {}
        if not pagination.get("has_next"):
            break
        page += 1

    return group_id, root_node, folder_id_to_rel, rel_to_folder_id, remote_materials


def _validate_safe_sync_segment(seg: str, *, label: str) -> str:
    if not isinstance(seg, str):
        raise CLIError(EXIT_USAGE, "UNSAFE_REMOTE_PATH", f"Invalid {label}: {seg!r}")
    if "\x00" in seg:
        raise CLIError(EXIT_USAGE, "UNSAFE_REMOTE_PATH", f"NUL byte in remote {label}: {seg!r}")
    if "/" in seg or "\\" in seg or seg in ("", ".", ".."):
        raise CLIError(EXIT_USAGE, "UNSAFE_REMOTE_PATH", f"Path traversal or separator in remote {label}: {seg!r}")
    if re.match(r"^[A-Za-z]:", seg) or any(ord(ch) < 32 for ch in seg):
        raise CLIError(EXIT_USAGE, "UNSAFE_REMOTE_PATH", f"Unsafe characters in remote {label}: {seg!r}")
    return seg


def _safe_local_sync_target(local_dir: Path, rel_dirs: tuple[str, ...], filename: str) -> Path:
    root_resolved = local_dir.resolve()
    safe_dirs = [_validate_safe_sync_segment(d, label="folder name") for d in rel_dirs]
    safe_file = _validate_safe_sync_segment(filename, label="filename")

    curr = local_dir
    for d in safe_dirs:
        curr = curr / d
        if os.path.islink(curr):
            raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink directory on pull: {curr}")
    target = curr / safe_file
    if os.path.islink(target):
        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink target on pull: {target}")

    resolved_target = (root_resolved.joinpath(*safe_dirs, safe_file)).resolve()
    try:
        resolved_target.relative_to(root_resolved)
    except ValueError as exc:
        raise CLIError(EXIT_USAGE, "UNSAFE_REMOTE_PATH", f"Remote path escapes target directory: {target}") from exc
    return target


def _sleep_for_retry_or_raise(exc: CLIError, attempt: int, *, max_attempts: int = 3) -> bool:
    if attempt + 1 >= max_attempts:
        return False
    is_rate_limited = exc.code == "RATE_LIMITED" or (exc.details or {}).get("http_status") == 429
    if not is_rate_limited:
        return False
    raw_retry = (exc.details or {}).get("retry_after")
    wait_s = 0.25 * (2**attempt)
    if raw_retry is not None:
        try:
            wait_s = max(0.0, min(5.0, float(str(raw_retry).strip())))
        except ValueError:
            pass
    if wait_s > 0:
        time.sleep(wait_s)
    return True


def _cmd_sync(args: argparse.Namespace) -> int:
    creds = _resolve_credentials(args)
    timeout = float(getattr(args, "timeout", _DEFAULT_TIMEOUT))
    sub = args.sync_action
    dry_run = bool(getattr(args, "dry_run", False))

    if sub == "push":
        local_dir = _safe_expanduser(args.local_dir, code="INVALID_PATH", label="local directory")
        rules = _load_teaminfo_ignore_rules(local_dir)
        local_files = _scan_local_sync_tree(local_dir, rules)
        manifest_data = _load_sync_manifest(local_dir)
        manifest_entries: dict[str, Any] = manifest_data.get("entries") or {}

        folder_id = int(args.folder_id)
        group_id, root_node, folder_id_to_rel, rel_to_folder_id, remote_materials = _discover_folder_tree_and_materials(
            base_url=creds["base_url"],
            token=creds["token"],
            timeout=timeout,
            folder_id=folder_id,
        )

        root_display = str(root_node.get("display_path") or root_node.get("name") or "")
        root_parts = [p for p in root_display.split(" / ") if p] if root_display else []
        root_depth = max(1, len(root_parts))

        needed_dirs: list[tuple[str, ...]] = []
        seen_needed: set[tuple[str, ...]] = set()
        for rel_dirs, _fname, _path, _sha in local_files:
            if root_depth + len(rel_dirs) > _MAX_SYNC_DEPTH:
                raise CLIError(
                    EXIT_USAGE,
                    "PATH_LIMIT_EXCEEDED",
                    f"Folder depth exceeds max {_MAX_SYNC_DEPTH}: {'/'.join(rel_dirs)}",
                )
            full_path_str = " / ".join([*root_parts, *rel_dirs])
            if len(full_path_str) > _MAX_SYNC_PATH_LEN:
                raise CLIError(
                    EXIT_USAGE,
                    "PATH_LIMIT_EXCEEDED",
                    f"Folder path length exceeds {_MAX_SYNC_PATH_LEN} characters.",
                )
            for i in range(1, len(rel_dirs) + 1):
                prefix = rel_dirs[:i]
                if prefix not in rel_to_folder_id and prefix not in seen_needed:
                    seen_needed.add(prefix)
                    needed_dirs.append(prefix)
        needed_dirs.sort(key=lambda p: (len(p), p))

        # Index remote materials by (rel_dir_tuple, original_name) deterministically
        remote_by_key: dict[tuple[tuple[str, ...], str], list[dict[str, Any]]] = {}
        for mat in remote_materials:
            fid = mat.get("folder_id")
            if fid is None and isinstance(mat.get("folder"), dict):
                fid = mat["folder"].get("id")
            if fid is None or int(fid) not in folder_id_to_rel:
                continue
            rel_dir = folder_id_to_rel[int(fid)]
            ver = mat.get("current_version") or {}
            orig_name = str(ver.get("original_name") or "").strip()
            if not orig_name:
                continue
            remote_by_key.setdefault((rel_dir, orig_name), []).append(mat)

        for key in remote_by_key:
            remote_by_key[key].sort(
                key=lambda m: (str(m.get("updated_at") or ""), int(m.get("id") or 0)),
                reverse=True,
            )

        warnings_list: list[str] = []
        folders_created: list[dict[str, Any]] = []
        uploaded_list: list[dict[str, Any]] = []
        replaced_list: list[dict[str, Any]] = []
        skipped_list: list[dict[str, Any]] = []

        if not dry_run:
            for prefix in needed_dirs:
                parent_rel = prefix[:-1]
                parent_fid = rel_to_folder_id[parent_rel]
                name = prefix[-1]
                for attempt in range(3):
                    try:
                        created_folder = _api_request_json(
                            base_url=creds["base_url"],
                            token=creds["token"],
                            method="POST",
                            path=f"/api/v1/projects/{group_id}/folders/",
                            timeout=timeout,
                            json_body={"name": name, "parent_id": parent_fid},
                        )
                        rel_to_folder_id[prefix] = int(created_folder["id"])
                        folders_created.append({"path": "/".join(prefix), "folder_id": created_folder["id"]})
                        break
                    except CLIError as exc:
                        if exc.exit_code == EXIT_CONFLICT:
                            tree_resp = _api_request_json(
                                base_url=creds["base_url"],
                                token=creds["token"],
                                method="GET",
                                path=f"/api/v1/projects/{group_id}/tree/",
                                timeout=timeout,
                                query_items=[("folder_id", str(parent_fid))],
                            )
                            existing_fid = _find_child_folder_id_in_tree(tree_resp.get("tree") or [], parent_fid, name)
                            if existing_fid is None:
                                root_tree = _api_request_json(
                                    base_url=creds["base_url"],
                                    token=creds["token"],
                                    method="GET",
                                    path=f"/api/v1/projects/{group_id}/tree/",
                                    timeout=timeout,
                                )
                                existing_fid = _find_child_folder_id_in_tree(
                                    root_tree.get("tree") or [], parent_fid, name
                                )
                            if existing_fid is not None:
                                rel_to_folder_id[prefix] = existing_fid
                                folders_created.append(
                                    {"path": "/".join(prefix), "folder_id": existing_fid, "existing": True}
                                )
                                break
                            raise
                        if not _sleep_for_retry_or_raise(exc, attempt):
                            raise
        else:
            folders_created = [{"path": "/".join(prefix), "planned": True} for prefix in needed_dirs]

        change_note = getattr(args, "change_note", None)
        on_conflict = getattr(args, "on_conflict", "fail")
        confirm_public = bool(getattr(args, "confirm_public", False))
        max_upload_size = _DEFAULT_MAX_UPLOAD_SIZE if dry_run else _fetch_sync_max_upload_size(creds, timeout)

        for rel_dirs, filename, local_path, local_sha in local_files:
            rel_display = "/".join((*rel_dirs, filename))
            matches = remote_by_key.get((rel_dirs, filename), [])
            if len(matches) > 1:
                warnings_list.append(
                    f"Duplicate remote filename '{rel_display}' ({len(matches)} records); matched deterministically to material #{matches[0]['id']}."
                )

            if matches:
                exact_match = next(
                    (m for m in matches if ((m.get("current_version") or {}).get("sha256") or "").lower() == local_sha),
                    None,
                )
                if exact_match is not None:
                    skipped_list.append(
                        {"path": rel_display, "material_id": exact_match["id"], "reason": "identical_sha256"}
                    )
                    continue

                target_mat = matches[0]
                mat_id = int(target_mat["id"])
                remote_sha = str(((target_mat.get("current_version") or {}).get("sha256")) or "").lower()
                if _is_manifest_watermark_match(
                    manifest_entries,
                    rel_display=rel_display,
                    material_id=mat_id,
                    remote_sha=remote_sha,
                    local_sha=local_sha,
                ):
                    skipped_list.append({"path": rel_display, "material_id": mat_id, "reason": "manifest_unchanged"})
                    continue

                expected_tok = str(target_mat.get("version_token") or target_mat.get("updated_at") or "")
                if dry_run:
                    replaced_list.append({"path": rel_display, "material_id": mat_id, "planned": True})
                    continue

                local_size = int(_safe_path_stat(local_path, code="FILE_READ_ERROR", label="file").st_size)
                use_chunked = local_size > max_upload_size
                guessed_type, _ = mimetypes.guess_type(filename)
                for attempt in range(3):
                    try:
                        if use_chunked:
                            res = _run_chunked_upload(
                                args,
                                file_path=local_path,
                                creds=creds,
                                timeout=timeout,
                                material_id=mat_id,
                                expected_updated_at=expected_tok,
                                allow_duplicate=True,
                                confirm_public=confirm_public,
                                change_note=change_note,
                            )
                        else:
                            form_fields = [("expected_updated_at", expected_tok)]
                            if change_note is not None:
                                form_fields.append(("change_note", str(change_note)))
                            streaming_body = _StreamingMultipartBody(
                                form_fields,
                                [("file", local_path, filename, guessed_type or "application/octet-stream")],
                            )
                            res = _api_request_json(
                                base_url=creds["base_url"],
                                token=creds["token"],
                                method="POST",
                                path=f"/api/v1/materials/{mat_id}/replace/",
                                timeout=timeout,
                                streaming_body=streaming_body,
                            )
                        replaced_list.append(
                            {
                                "path": rel_display,
                                "material_id": mat_id,
                                "version_number": _extract_replace_version_number(res),
                            }
                        )
                        break
                    except CLIError as exc:
                        if exc.code == "CONFLICT_OPTIMISTIC_LOCK" or exc.exit_code == EXIT_CONFLICT:
                            if on_conflict == "fail":
                                raise
                            if on_conflict == "skip":
                                skipped_list.append(
                                    {"path": rel_display, "material_id": mat_id, "reason": "conflict_skipped"}
                                )
                                warnings_list.append(f"Skipped '{rel_display}' due to optimistic lock conflict.")
                                break
                            if attempt < 2:
                                latest = _api_request_json(
                                    base_url=creds["base_url"],
                                    token=creds["token"],
                                    method="GET",
                                    path=f"/api/v1/materials/{mat_id}/",
                                    timeout=timeout,
                                )
                                latest_sha = (((latest.get("current_version") or {}).get("sha256")) or "").lower()
                                if latest_sha == local_sha:
                                    skipped_list.append(
                                        {"path": rel_display, "material_id": mat_id, "reason": "identical_sha256"}
                                    )
                                    break
                                if _is_manifest_watermark_match(
                                    manifest_entries,
                                    rel_display=rel_display,
                                    material_id=mat_id,
                                    remote_sha=latest_sha,
                                    local_sha=local_sha,
                                ):
                                    skipped_list.append(
                                        {"path": rel_display, "material_id": mat_id, "reason": "manifest_unchanged"}
                                    )
                                    break
                                expected_tok = str(latest.get("version_token") or latest.get("updated_at") or "")
                                time.sleep(0.15 * (attempt + 1))
                                continue
                            raise
                        if _sleep_for_retry_or_raise(exc, attempt):
                            continue
                        raise
            else:
                if dry_run:
                    uploaded_list.append({"path": rel_display, "planned": True})
                    continue

                target_fid = rel_to_folder_id[rel_dirs]
                local_size = int(_safe_path_stat(local_path, code="FILE_READ_ERROR", label="file").st_size)
                use_chunked = local_size > max_upload_size
                guessed_type, _ = mimetypes.guess_type(filename)
                for attempt in range(3):
                    try:
                        if use_chunked:
                            res = _run_chunked_upload(
                                args,
                                file_path=local_path,
                                creds=creds,
                                timeout=timeout,
                                folder_id=target_fid,
                                allow_duplicate=True,
                                confirm_public=confirm_public,
                                change_note=change_note,
                            )
                        else:
                            form_fields = [
                                ("folder_id", str(target_fid)),
                                ("allow_duplicate", "true"),
                            ]
                            if confirm_public:
                                form_fields.append(("confirm_public", "true"))
                            if change_note is not None:
                                form_fields.append(("change_note", str(change_note)))
                            streaming_body = _StreamingMultipartBody(
                                form_fields,
                                [("files", local_path, filename, guessed_type or "application/octet-stream")],
                            )
                            res = _api_request_json(
                                base_url=creds["base_url"],
                                token=creds["token"],
                                method="POST",
                                path="/api/v1/materials/upload/",
                                timeout=timeout,
                                streaming_body=streaming_body,
                            )
                        uploaded_list.append({"path": rel_display, "material_id": _extract_upload_material_id(res)})
                        break
                    except CLIError as exc:
                        if _sleep_for_retry_or_raise(exc, attempt):
                            continue
                        raise

        result = {
            "mode": "push",
            "dry_run": dry_run,
            "folder_id": folder_id,
            "group_id": group_id,
            "local_dir": str(local_dir),
            "folders_created": folders_created,
            "uploaded": uploaded_list,
            "replaced": replaced_list,
            "skipped": skipped_list,
            "warnings": warnings_list,
        }
        _emit_output(args, "sync", result)
        return EXIT_OK

    if sub == "pull":
        folder_id = int(args.folder_id)
        local_dir = _safe_expanduser(args.local_dir, code="INVALID_PATH", label="local directory")
        if os.path.islink(local_dir):
            raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink target directory: {local_dir}")
        if local_dir.exists() and not local_dir.is_dir():
            raise CLIError(EXIT_USAGE, "INVALID_PATH", f"Target path is not a directory: {local_dir}")

        on_conflict = getattr(args, "on_conflict", "skip")
        manifest_data = _load_sync_manifest(local_dir) if local_dir.exists() else {"version": 1, "entries": {}}
        manifest_entries = dict(manifest_data.get("entries") or {})
        manifest_dirty = False

        group_id, _root_node, folder_id_to_rel, _rel_to_folder_id, remote_materials = (
            _discover_folder_tree_and_materials(
                base_url=creds["base_url"],
                token=creds["token"],
                timeout=timeout,
                folder_id=folder_id,
            )
        )

        # Deterministic ordering & duplicate disambiguation
        grouped: dict[tuple[tuple[str, ...], str], list[dict[str, Any]]] = {}
        skipped_metadata_only: list[dict[str, Any]] = []
        warnings_list = []

        for mat in remote_materials:
            if not mat.get("has_file") or not mat.get("current_version"):
                skipped_metadata_only.append(
                    {
                        "material_id": mat.get("id"),
                        "title": mat.get("title") or "",
                        "reason": "metadata_only",
                    }
                )
                continue
            fid = mat.get("folder_id")
            if fid is None and isinstance(mat.get("folder"), dict):
                fid = mat["folder"].get("id")
            if fid is None or int(fid) not in folder_id_to_rel:
                continue
            rel_dirs = folder_id_to_rel[int(fid)]
            ver = mat["current_version"]
            raw_name = str(ver.get("original_name") or f"material_{mat['id']}")
            _validate_safe_sync_segment(raw_name, label="filename")
            for seg in rel_dirs:
                _validate_safe_sync_segment(seg, label="folder name")
            grouped.setdefault((rel_dirs, raw_name), []).append(mat)

        downloaded_list: list[dict[str, Any]] = []
        skipped_list = []

        for (rel_dirs, raw_name), bucket in sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            bucket.sort(key=lambda m: (str(m.get("updated_at") or ""), int(m.get("id") or 0)), reverse=True)
            if len(bucket) > 1:
                warnings_list.append(
                    f"Duplicate remote filename '{'/'.join((*rel_dirs, raw_name))}' ({len(bucket)} records); disambiguating older copies with __mat<id>."
                )

            for idx, mat in enumerate(bucket):
                mat_id = int(mat["id"])
                ver = mat["current_version"]
                ver_id = ver.get("id")
                remote_sha = str(ver.get("sha256") or "").lower()
                if idx == 0:
                    target_name = raw_name
                else:
                    stem, suffix = os.path.splitext(raw_name)
                    target_name = f"{stem}__mat{mat_id}{suffix}"

                if target_name in (".git", ".teaminfoignore", _SYNC_MANIFEST_NAME):
                    warnings_list.append(f"Skipped reserved local filename '{target_name}' (material #{mat_id}).")
                    continue

                target_path = _safe_local_sync_target(local_dir, rel_dirs, target_name)
                rel_display = "/".join((*rel_dirs, target_name))
                needs_backup = False

                if target_path.exists():
                    if os.path.islink(target_path):
                        raise CLIError(EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink target file: {target_path}")
                    local_sha = _compute_file_sha256(target_path)
                    if remote_sha and local_sha == remote_sha:
                        skipped_list.append({"path": rel_display, "material_id": mat_id, "reason": "identical_sha256"})
                        if not dry_run:
                            manifest_entries[rel_display] = {
                                "material_id": mat_id,
                                "version_id": ver_id,
                                "remote_sha256": remote_sha,
                                "downloaded_sha256": local_sha,
                                "updated_at": str(mat.get("updated_at") or ""),
                            }
                            manifest_dirty = True
                        continue
                    if _is_manifest_watermark_match(
                        manifest_entries,
                        rel_display=rel_display,
                        material_id=mat_id,
                        remote_sha=remote_sha,
                        local_sha=local_sha,
                        version_id=ver_id,
                        check_version_id=True,
                    ):
                        skipped_list.append(
                            {"path": rel_display, "material_id": mat_id, "reason": "manifest_unchanged"}
                        )
                        continue
                    entry = manifest_entries.get(rel_display)
                    local_unmodified = (
                        isinstance(entry, dict) and str(entry.get("downloaded_sha256") or "").lower() == local_sha
                    )
                    if not local_unmodified:
                        if on_conflict == "skip":
                            skipped_list.append(
                                {"path": rel_display, "material_id": mat_id, "reason": "local_modified"}
                            )
                            warnings_list.append(f"Skipped locally modified file '{rel_display}' (--on-conflict skip).")
                            continue
                        if on_conflict == "backup":
                            needs_backup = True

                if dry_run:
                    planned_entry: dict[str, Any] = {
                        "path": rel_display,
                        "material_id": mat_id,
                        "planned": True,
                    }
                    if needs_backup:
                        planned_entry["action"] = "backup"
                    downloaded_list.append(planned_entry)
                    continue

                target_path.parent.mkdir(parents=True, exist_ok=True)
                url = _build_api_url(creds["base_url"], f"/api/v1/materials/{mat_id}/download/")
                for attempt in range(3):
                    tmp_path = None
                    try:
                        dl_hash = hashlib.sha256()
                        bytes_received = 0
                        with _open_request(method="GET", url=url, token=creds["token"], timeout=timeout) as resp:
                            raw_cl = resp.headers.get("Content-Length")
                            expected_cl: int | None = None
                            if raw_cl is not None:
                                try:
                                    expected_cl = int(str(raw_cl).strip())
                                except ValueError:
                                    expected_cl = None
                            wm_applied = (resp.headers.get("X-Watermark-Applied") or "").strip() == "1" or (
                                resp.headers.get("X-TeamInfo-Watermarked") or ""
                            ).strip() == "1"

                            fd, tmp_name = tempfile.mkstemp(prefix=".teaminfo_sync_", dir=str(target_path.parent))
                            tmp_path = Path(tmp_name)
                            with os.fdopen(fd, "wb") as dst:
                                while True:
                                    chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    dst.write(chunk)
                                    dl_hash.update(chunk)
                                    bytes_received += len(chunk)

                            remaining = getattr(resp, "length", None)
                            if (expected_cl is not None and bytes_received != expected_cl) or (
                                isinstance(remaining, int) and remaining > 0
                            ):
                                raise CLIError(
                                    EXIT_NETWORK,
                                    "DOWNLOAD_INCOMPLETE",
                                    f"Incomplete download for '{rel_display}': received {bytes_received} bytes"
                                    + (f", expected {expected_cl}" if expected_cl is not None else "")
                                    + ".",
                                )

                        downloaded_sha = dl_hash.hexdigest()
                        if (
                            not wm_applied
                            and remote_sha
                            and _SHA256_HEX_RE.match(remote_sha)
                            and downloaded_sha != remote_sha
                        ):
                            raise CLIError(
                                EXIT_NETWORK,
                                "CHECKSUM_MISMATCH",
                                f"Downloaded SHA-256 mismatch for '{rel_display}': expected {remote_sha}, got {downloaded_sha}.",
                            )

                        if os.path.islink(target_path):
                            raise CLIError(
                                EXIT_USAGE, "SYMLINK_REJECTED", f"Refusing symlink target file: {target_path}"
                            )
                        backup_path: Path | None = None
                        if needs_backup and target_path.exists():
                            backup_path = _next_conflict_backup_path(target_path)
                            os.replace(target_path, backup_path)
                        os.replace(tmp_path, target_path)
                        tmp_path = None
                        manifest_entries[rel_display] = {
                            "material_id": mat_id,
                            "version_id": ver_id,
                            "remote_sha256": remote_sha,
                            "downloaded_sha256": downloaded_sha,
                            "updated_at": str(mat.get("updated_at") or ""),
                        }
                        manifest_dirty = True
                        dl_entry: dict[str, Any] = {"path": rel_display, "material_id": mat_id}
                        if backup_path is not None:
                            dl_entry["backed_up_to"] = str(backup_path)
                        downloaded_list.append(dl_entry)
                        break
                    except CLIError as exc:
                        if tmp_path is not None and tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                        if _sleep_for_retry_or_raise(exc, attempt):
                            continue
                        raise
                    except OSError as exc:
                        if tmp_path is not None and tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                        raise CLIError(EXIT_USAGE, "WRITE_ERROR", f"Failed to write '{target_path}': {exc}") from exc

        if not dry_run and (manifest_dirty or downloaded_list):
            local_dir.mkdir(parents=True, exist_ok=True)
            _save_sync_manifest(local_dir, folder_id, manifest_entries)

        result = {
            "mode": "pull",
            "dry_run": dry_run,
            "folder_id": folder_id,
            "group_id": group_id,
            "local_dir": str(local_dir),
            "downloaded": downloaded_list,
            "skipped": skipped_list,
            "skipped_metadata_only": skipped_metadata_only,
            "warnings": warnings_list,
        }
        _emit_output(args, "sync", result)
        return EXIT_OK

    raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", f"Unknown sync action: {sub}")


# ---------------------------------------------------------------------------
# CLI Argument Parser
# ---------------------------------------------------------------------------


def _build_shared_parent(*, suppress_defaults: bool) -> _CLIArgumentParser:
    parent = _CLIArgumentParser(add_help=False)
    default_val: Any = argparse.SUPPRESS if suppress_defaults else None
    bool_default: Any = argparse.SUPPRESS if suppress_defaults else False
    timeout_default: Any = argparse.SUPPRESS if suppress_defaults else _DEFAULT_TIMEOUT

    parent.add_argument("--url", dest="url", default=default_val, help="TeamInfo base URL (overrides TEAMINFO_URL)")
    parent.add_argument(
        "--profile",
        dest="profile",
        default=default_val,
        help="Credential profile name in config.json (default: active_profile or 'default')",
    )
    parent.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=timeout_default,
        help="HTTP request timeout in seconds (default: 30)",
    )
    parent.add_argument(
        "--ca-bundle",
        dest="ca_bundle",
        default=default_val,
        help="Custom CA certificate bundle PEM path (overrides TEAMINFO_CA_BUNDLE / SSL_CERT_FILE)",
    )
    parent.add_argument("--json", dest="json", action="store_true", default=bool_default, help="Output JSON to stdout")
    parent.add_argument(
        "--table",
        dest="table",
        action="store_true",
        default=bool_default,
        help="Output aligned ASCII/UTF-8 table to stdout",
    )
    parent.add_argument(
        "--allow-insecure-http",
        dest="allow_insecure_http",
        action="store_true",
        default=bool_default,
        help="Allow sending PAT tokens over non-loopback plain http:// URLs (unsafe; overrides TEAMINFO_ALLOW_INSECURE_HTTP)",
    )
    return parent


def build_parser() -> _CLIArgumentParser:
    top_parent = _build_shared_parent(suppress_defaults=False)
    sub_parent = _build_shared_parent(suppress_defaults=True)

    parser = _CLIArgumentParser(
        prog="python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py",
        description="Zero-dependency TeamInfo Agent API v1 CLI (Python 3.9+ stdlib).",
        parents=[top_parent],
    )
    parser.add_argument("--version", action="version", version=f"teaminfo_cli {CLI_VERSION}")

    subparsers = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    # login
    p_login = subparsers.add_parser(
        "login",
        parents=[sub_parent],
        help="Validate and store a Personal Access Token into config.json (0600)",
    )
    p_login.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read PAT from stdin instead of interactive prompt (never pass --token on CLI)",
    )
    p_login.set_defaults(handler=_cmd_login)

    # whoami
    p_whoami = subparsers.add_parser("whoami", parents=[sub_parent], help="Show active profile, URL, and /me summary")
    p_whoami.set_defaults(handler=_cmd_whoami)

    # doctor
    p_doctor = subparsers.add_parser(
        "doctor",
        parents=[sub_parent],
        help="Check config permissions, TLS/HTTP, PAT validity, and server skill_version drift",
    )
    p_doctor.set_defaults(handler=_cmd_doctor)

    # me
    p_me = subparsers.add_parser(
        "me", parents=[sub_parent], help="Fetch /api/v1/me/ user, scopes, and accessible entities"
    )
    p_me.add_argument(
        "--section",
        choices=("all", "user", "token", "groups", "collections", "categories", "journals"),
        default="all",
        help="Optional subset to print",
    )
    p_me.set_defaults(handler=_cmd_me)

    # capabilities
    p_caps = subparsers.add_parser("capabilities", parents=[sub_parent], help="Fetch /api/v1/capabilities/")
    p_caps.set_defaults(handler=_cmd_capabilities)

    # search
    p_search = subparsers.add_parser("search", parents=[sub_parent], help="Search and filter accessible materials")
    p_search.add_argument("--q", help="Search query string")
    p_search.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_search.add_argument("--folder", type=int, help="Filter by Folder ID")
    p_search.add_argument("--no-recursive", action="store_true", help="Restrict --folder to direct children only")
    p_search.add_argument("--category", type=int, help="Filter by MaterialCategory ID")
    p_search.add_argument("--collection", type=int, help="Filter by MaterialCollection ID")
    p_search.add_argument("--uploader", type=int, help="Filter by uploader User ID")
    p_search.add_argument(
        "--tag", "--tags", dest="tag", action="append", help="Filter by tag (repeatable, AND-matched)"
    )
    p_search.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Filter by record_type")
    p_search.add_argument("--type", help="Filter by file extension (e.g. pdf)")
    p_search.add_argument("--year", type=int, help="Filter by year")
    p_search.add_argument("--year-from", type=int, help="Filter by minimum year (1900-2100)")
    p_search.add_argument("--year-to", type=int, help="Filter by maximum year (1900-2100)")
    p_search.add_argument(
        "--cas-partition",
        help="Filter publications by CAS partition (1区..4区, Q1..Q4, or unclassified)",
    )
    p_search.add_argument("--ccf-rank", help="Filter publications by CCF rank (A, B, C, or unclassified)")
    p_search.add_argument("--after", help="Created after YYYY-MM-DD")
    p_search.add_argument("--before", help="Created before YYYY-MM-DD")
    p_search.add_argument("--document-after", help="Document date after YYYY-MM-DD")
    p_search.add_argument("--document-before", help="Document date before YYYY-MM-DD")
    p_search.add_argument("--author", help="Filter by publication author (format-agnostic)")
    p_search.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first", "first_or_corresponding", "unspecified"),
        help="Filter publications by authorship role",
    )
    p_search.add_argument("--journal", help="Filter by publication journal name or abbreviation")
    p_search.add_argument("--volume", help="Filter by publication volume")
    p_search.add_argument("--issue", help="Filter by publication issue")
    p_search.add_argument("--doi", help="Filter by DOI")
    star_group = p_search.add_mutually_exclusive_group()
    star_group.add_argument(
        "--starred", dest="starred", action="store_const", const=True, help="Only starred materials"
    )
    star_group.add_argument(
        "--no-starred", dest="starred", action="store_const", const=False, help="Exclude starred materials"
    )
    has_file_group = p_search.add_mutually_exclusive_group()
    has_file_group.add_argument(
        "--has-file", dest="has_file", action="store_const", const=True, help="Only materials with an uploaded file"
    )
    has_file_group.add_argument(
        "--no-has-file", dest="has_file", action="store_const", const=False, help="Only metadata-only materials"
    )
    p_search.add_argument(
        "--status",
        choices=("pending", "processing", "ready", "failed"),
        help="Filter by current version processing status",
    )
    p_search.add_argument(
        "--lifecycle-status",
        choices=("draft", "in_review", "approved", "final", "archived"),
        help="Filter by material lifecycle status",
    )
    p_search.add_argument("--legal-status", help="Filter patent records by legal_status")
    p_search.add_argument("--project-stage", help="Filter project records by project_stage")
    p_search.add_argument("--degree-level", help="Filter thesis records by degree_level")
    p_search.add_argument("--semester", help="Filter teaching records by semester")
    p_search.add_argument(
        "--include-facets",
        action="store_true",
        help="Include contextual facets in search response",
    )
    p_search.add_argument(
        "--sort",
        choices=(
            "-created_at",
            "created_at",
            "-updated_at",
            "updated_at",
            "-document_date",
            "document_date",
            "title",
            "-title",
            "original_name",
            "-original_name",
            "file_size",
            "-file_size",
        ),
        help="Sort order",
    )
    p_search.add_argument("--page", type=int, help="Page number (default: 1)")
    p_search.add_argument("--page-size", type=int, help="Items per page (1..100)")
    p_search.add_argument("--fields", help="Comma-separated fields projection")
    p_search.set_defaults(handler=_cmd_search)

    # get
    p_get = subparsers.add_parser("get", parents=[sub_parent], help="Get full material detail, citations, and tokens")
    p_get.add_argument("material_id", type=int, help="Material ID")
    p_get.add_argument("--ann-version", type=int, help="Filter annotations by version number")
    p_get.set_defaults(handler=_cmd_get)

    # text
    p_text = subparsers.add_parser("text", parents=[sub_parent], help="Read sliced extracted full text")
    p_text.add_argument("material_id", type=int, help="Material ID")
    p_text.add_argument("--offset", type=int, help="Character offset (>= 0)")
    p_text.add_argument("--limit", type=int, help="Character slice limit")
    p_text.add_argument("--version-id", type=int, help="Specific version ID")
    p_text.set_defaults(handler=_cmd_text)

    # download
    p_dl = subparsers.add_parser("download", parents=[sub_parent], help="Download material or specific version binary")
    p_dl.add_argument("material_id", type=int, help="Material ID")
    p_dl.add_argument("-o", "--output", help="Output file path (or '-' for raw stdout)")
    p_dl.add_argument("--version-id", type=int, help="Specific version ID")
    p_dl.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_dl.add_argument("--range", help="Byte range header (e.g. bytes=0-1023)")
    p_dl.set_defaults(handler=_cmd_download)

    # tree
    p_tree = subparsers.add_parser("tree", parents=[sub_parent], help="Get folder hierarchy for an ArchiveGroup")
    p_tree.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_tree.add_argument("--folder-id", type=int, help="Optional subtree root folder ID")
    p_tree.set_defaults(handler=_cmd_tree)

    # check-hash
    p_chk = subparsers.add_parser(
        "check-hash",
        parents=[sub_parent],
        help="Check SHA-256 hashes of local files or hex digests against accessible materials",
    )
    p_chk.add_argument("paths", nargs="*", help="Local file path(s) to hash and check")
    p_chk.add_argument(
        "--sha256",
        action="append",
        help="Explicit 64-char SHA-256 hex digest (repeatable or comma-separated)",
    )
    p_chk.set_defaults(handler=_cmd_check_hash)

    # upload
    p_up = subparsers.add_parser(
        "upload",
        parents=[sub_parent],
        help="Upload file(s) with automatic SHA-256 duplicate pre-flight",
    )
    p_up.add_argument("paths", nargs="+", help="Local file path(s) to upload")
    p_up.add_argument(
        "--dry-run", action="store_true", help="Preview upload and duplicate check without creating records"
    )
    p_up.add_argument("--allow-duplicate", action="store_true", help="Upload even if matching SHA-256 already exists")
    p_up.add_argument(
        "--confirm-public",
        action="store_true",
        help="Explicitly confirm exposing materials into a public ArchiveGroup",
    )
    p_up.add_argument(
        "--group", "--group-id", dest="group_id", action="append", help="Target group ID (repeatable/CSV)"
    )
    p_up.add_argument("--folder", "--folder-id", dest="folder_id", type=int, help="Target folder ID")
    p_up.add_argument("--category", "--category-id", dest="category_id", type=int, help="Category ID")
    p_up.add_argument(
        "--collection", "--collection-id", dest="collection_id", action="append", help="Collection ID (repeatable/CSV)"
    )
    p_up.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Record type")
    p_up.add_argument("--title", help="Shared title override")
    p_up.add_argument("--description", help="Shared description")
    p_up.add_argument("--tags", help="Comma-separated tags")
    p_up.add_argument("--document-date", help="Document date YYYY-MM-DD")
    p_up.add_argument("--change-note", help="Version 1 change note (max 300 chars)")
    p_up.add_argument("--version-label", help="Version 1 short label (max 64 chars)")
    p_up.add_argument("--extra-metadata-json", help="JSON object with structured extra_metadata fields")
    p_up.add_argument("--preserve-tree", action="store_true", help="Preserve relative directory hierarchy on upload")
    p_up.add_argument(
        "--relative-path",
        action="append",
        help="Explicit relative path per uploaded file (repeatable, must match file count)",
    )
    p_up.add_argument("--authors", help="Publication authors")
    p_up.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first"),
        help="Publication authorship role badge",
    )
    p_up.add_argument("--corresponding-authors", help="Publication corresponding author(s)")
    p_up.add_argument("--journal-id", type=int, help="Publication journal ID")
    p_up.add_argument("--journal-name", help="Publication journal name")
    p_up.add_argument("--year", type=int, help="Publication year")
    p_up.add_argument("--month", type=int, help="Publication month")
    p_up.add_argument("--pub-date", help="Publication date YYYY-MM-DD")
    p_up.add_argument("--volume", help="Publication volume")
    p_up.add_argument("--issue", help="Publication issue")
    p_up.add_argument("--pages", help="Publication pages")
    p_up.add_argument("--doi", help="Publication DOI")
    p_up.add_argument("--pub-url", help="Publication URL")
    p_up.add_argument("--bibtex-raw", help="Raw BibTeX string")
    p_up.add_argument(
        "--chunked",
        action="store_true",
        help="Use resumable chunked upload API for a single large file (up to 2 GiB)",
    )
    p_up.add_argument("--chunk-size", type=int, help="Chunk size in bytes when using --chunked")
    p_up.add_argument("--resume-upload-id", help="Resume an existing chunked upload session UUID")
    p_up.add_argument(
        "--duplicate-resolution",
        choices=("separate", "new_version"),
        help="Duplicate resolution mode when completing chunked upload",
    )
    p_up.add_argument(
        "--duplicate-target-material-id",
        type=int,
        help="Target material ID when --duplicate-resolution new_version",
    )
    p_up.set_defaults(handler=_cmd_upload)

    # upload-chunked
    p_upc = subparsers.add_parser(
        "upload-chunked",
        parents=[sub_parent],
        help="Resumable chunked upload for a large file (create or replace)",
    )
    p_upc.add_argument("file", help="Local file path to upload")
    p_upc.add_argument("--dry-run", action="store_true", help="Compute SHA-256 and check duplicates without uploading")
    p_upc.add_argument("--chunk-size", type=int, help="Optional chunk size in bytes")
    p_upc.add_argument("--resume-upload-id", help="Resume an existing chunked upload session UUID")
    p_upc.add_argument("--allow-duplicate", action="store_true", help="Upload even if matching SHA-256 exists")
    p_upc.add_argument("--confirm-public", action="store_true", help="Confirm exposing material into a public group")
    p_upc.add_argument(
        "--duplicate-resolution",
        choices=("separate", "new_version"),
        help="Duplicate resolution mode on complete",
    )
    p_upc.add_argument(
        "--duplicate-target-material-id",
        type=int,
        help="Target material ID when --duplicate-resolution new_version",
    )
    p_upc.add_argument("--material-id", type=int, help="Optional target Material ID to replace via chunked upload")
    p_upc.add_argument("--expected-updated-at", help="Optimistic lock token when replacing --material-id")
    p_upc.add_argument(
        "--group", "--group-id", dest="group_id", action="append", help="Target group ID (repeatable/CSV)"
    )
    p_upc.add_argument("--folder", "--folder-id", dest="folder_id", type=int, help="Target folder ID")
    p_upc.add_argument("--category", "--category-id", dest="category_id", type=int, help="Category ID")
    p_upc.add_argument(
        "--collection", "--collection-id", dest="collection_id", action="append", help="Collection ID (repeatable/CSV)"
    )
    p_upc.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Record type")
    p_upc.add_argument("--title", help="Title override")
    p_upc.add_argument("--description", help="Description")
    p_upc.add_argument("--tags", help="Comma-separated tags")
    p_upc.add_argument("--document-date", help="Document date YYYY-MM-DD")
    p_upc.add_argument("--change-note", help="Version change note (max 300 chars)")
    p_upc.add_argument("--version-label", help="Version short label (max 64 chars)")
    p_upc.add_argument("--extra-metadata-json", help="JSON object with extra_metadata fields")
    p_upc.add_argument("--relative-path", help="Optional relative path metadata")
    p_upc.add_argument("--authors", help="Publication authors")
    p_upc.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first"),
        help="Publication authorship role badge",
    )
    p_upc.add_argument("--corresponding-authors", help="Publication corresponding author(s)")
    p_upc.add_argument("--journal-id", type=int, help="Publication journal ID")
    p_upc.add_argument("--journal-name", help="Publication journal name")
    p_upc.add_argument("--year", type=int, help="Publication year")
    p_upc.add_argument("--month", type=int, help="Publication month")
    p_upc.add_argument("--pub-date", help="Publication date YYYY-MM-DD")
    p_upc.add_argument("--volume", help="Publication volume")
    p_upc.add_argument("--issue", help="Publication issue")
    p_upc.add_argument("--pages", help="Publication pages")
    p_upc.add_argument("--doi", help="Publication DOI")
    p_upc.add_argument("--pub-url", help="Publication URL")
    p_upc.add_argument("--bibtex-raw", help="Raw BibTeX string")
    p_upc.set_defaults(handler=_cmd_upload_chunked)

    # replace
    p_rep = subparsers.add_parser("replace", parents=[sub_parent], help="Replace material file (creates new version)")
    p_rep.add_argument("material_id", type=int, help="Material ID")
    p_rep.add_argument("file", help="Replacement local file path")
    p_rep.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_rep.add_argument("--change-note", help="Version change note (max 300 chars)")
    p_rep.add_argument("--version-label", help="Short version label (max 64 chars)")
    p_rep.set_defaults(handler=_cmd_replace)

    # update
    p_upd = subparsers.add_parser("update", parents=[sub_parent], help="Update material metadata with optimistic lock")
    p_upd.add_argument("material_id", type=int, help="Material ID")
    p_upd.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_upd.add_argument("--title", help="New title")
    p_upd.add_argument("--description", help="New description")
    cat_group = p_upd.add_mutually_exclusive_group()
    cat_group.add_argument("--category", "--category-id", dest="category_id", type=int, help="Category ID")
    cat_group.add_argument("--clear-category", action="store_true", help="Clear category")
    p_upd.add_argument("--tags", help="Comma-separated tags (replaces existing tags)")
    p_upd.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Record type")
    date_group = p_upd.add_mutually_exclusive_group()
    date_group.add_argument("--document-date", help="Document date YYYY-MM-DD")
    date_group.add_argument("--clear-document-date", action="store_true", help="Clear document date")
    p_upd.add_argument("--group", "--group-id", dest="group_id", action="append", help="Group IDs (repeatable/CSV)")
    col_group = p_upd.add_mutually_exclusive_group()
    col_group.add_argument(
        "--collection", "--collection-id", dest="collection_id", action="append", help="Collection IDs (repeatable/CSV)"
    )
    col_group.add_argument("--clear-collections", action="store_true", help="Clear collections")
    p_upd.add_argument("--publication-json", help="JSON object with publication metadata fields")
    p_upd.add_argument("--extra-metadata-json", help="JSON object with structured extra_metadata fields")
    p_upd.add_argument(
        "--confirm-public",
        action="store_true",
        help="Explicitly confirm exposing a private material into a public ArchiveGroup",
    )
    p_upd.set_defaults(handler=_cmd_update)

    # organize
    p_org = subparsers.add_parser(
        "organize",
        parents=[sub_parent],
        help="Batch organize materials atomically with per-item optimistic locks",
    )
    p_org.add_argument("--ids", action="append", help="Material ID(s) (repeatable or comma-separated)")
    p_org.add_argument(
        "--expected-updated-at",
        help="Single version_token/ISO timestamp or JSON map {id: token} when using --ids",
    )
    p_org.add_argument("--item", action="append", help="Material item in ID:TOKEN format (repeatable)")
    p_org.add_argument("--items-file", help="JSON file with items list or {id: token} map")
    p_org.add_argument("--folder", "--folder-id", dest="folder_id", type=int, help="Move into folder ID")
    org_cat = p_org.add_mutually_exclusive_group()
    org_cat.add_argument("--category", "--category-id", dest="category_id", type=int, help="Set category ID")
    org_cat.add_argument("--clear-category", action="store_true", help="Clear category")
    p_org.add_argument(
        "--group", "--add-groups", "--add-group-id", dest="add_groups", action="append", help="Add group IDs"
    )
    p_org.add_argument(
        "--remove-groups", "--remove-group-id", dest="remove_groups", action="append", help="Remove group IDs"
    )
    p_org.add_argument("--set-groups", "--set-group-id", dest="set_groups", action="append", help="Replace group IDs")
    p_org.add_argument(
        "--add-collections", "--add-collection-id", dest="add_collections", action="append", help="Add collection IDs"
    )
    p_org.add_argument(
        "--remove-collections",
        "--remove-collection-id",
        dest="remove_collections",
        action="append",
        help="Remove collection IDs",
    )
    p_org.add_argument("--add-tags", action="append", help="Add tags (comma-separated or repeatable)")
    p_org.add_argument("--remove-tags", action="append", help="Remove tags (comma-separated or repeatable)")
    p_org.add_argument("--set-tags", action="append", help="Replace tags (comma-separated or repeatable)")
    p_org.add_argument(
        "--tags-mode",
        choices=("add", "remove", "overwrite"),
        help="Tag edit mode when passing --tags",
    )
    p_org.add_argument(
        "--tags", action="append", help="Tags payload used with --tags-mode (comma-separated/repeatable)"
    )
    p_org.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Set record type")
    org_date = p_org.add_mutually_exclusive_group()
    org_date.add_argument("--document-date", help="Set document date YYYY-MM-DD")
    org_date.add_argument("--clear-document-date", action="store_true", help="Clear document date")
    p_org.add_argument(
        "--lifecycle-status",
        choices=("draft", "in_review", "approved", "final", "archived"),
        help="Transition lifecycle status",
    )
    org_rev = p_org.add_mutually_exclusive_group()
    org_rev.add_argument("--assigned-reviewer", help="Assign reviewer user ID or username")
    org_rev.add_argument(
        "--clear-assigned-reviewer",
        "--clear-reviewer",
        dest="clear_assigned_reviewer",
        action="store_true",
        help="Clear assigned reviewer",
    )
    org_ddate = p_org.add_mutually_exclusive_group()
    org_ddate.add_argument("--due-date", help="Set review due date (YYYY-MM-DD)")
    org_ddate.add_argument("--clear-due-date", action="store_true", help="Clear review due_date")
    org_dnote = p_org.add_mutually_exclusive_group()
    org_dnote.add_argument("--due-note", help="Set review due note (max 200 chars)")
    org_dnote.add_argument("--clear-due-note", action="store_true", help="Clear review due_note")
    p_org.add_argument("--dry-run", action="store_true", help="Preview batch changes without committing")
    p_org.add_argument(
        "--confirm-cross-group",
        "--authorization-confirmed",
        dest="authorization_confirmed",
        action="store_true",
        help="Explicitly confirm cross-group authorization change (staff/superuser only)",
    )
    p_org.add_argument(
        "--confirm-public",
        action="store_true",
        help="Explicitly confirm exposing private materials into a public ArchiveGroup",
    )
    p_org.set_defaults(handler=_cmd_organize)

    # folder
    p_folder = subparsers.add_parser(
        "folder", parents=[sub_parent], help="Create, rename, move, delete, restore folders"
    )
    folder_subs = p_folder.add_subparsers(dest="folder_action", required=True, metavar="<action>")

    p_f_create = folder_subs.add_parser("create", parents=[sub_parent], help="Create a folder in a project group")
    p_f_create.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_f_create.add_argument("name", help="Folder name")
    p_f_create.add_argument("--parent-id", type=int, help="Parent folder ID")
    p_f_create.add_argument("--description", help="Folder description")
    p_f_create.set_defaults(handler=_cmd_folder)

    p_f_rename = folder_subs.add_parser(
        "rename", parents=[sub_parent], help="Rename a folder (requires optimistic lock)"
    )
    p_f_rename.add_argument("folder_id", type=int, help="Folder ID")
    p_f_rename.add_argument("name", help="New folder name")
    p_f_rename.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_f_rename.add_argument("--description", help="Updated description")
    p_f_rename.set_defaults(handler=_cmd_folder)

    p_f_move = folder_subs.add_parser("move", parents=[sub_parent], help="Move a folder (requires optimistic lock)")
    p_f_move.add_argument("folder_id", type=int, help="Folder ID")
    move_target = p_f_move.add_mutually_exclusive_group()
    move_target.add_argument("--parent-id", type=int, help="Target parent folder ID")
    move_target.add_argument("--to-root", action="store_true", help="Move folder to project root")
    p_f_move.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_f_move.add_argument(
        "--confirm-cross-group",
        "--authorization-confirmed",
        dest="authorization_confirmed",
        action="store_true",
        help="Confirm cross-group folder move (staff/superuser only)",
    )
    p_f_move.set_defaults(handler=_cmd_folder)

    p_f_del = folder_subs.add_parser("delete", parents=[sub_parent], help="Soft-delete folder subtree to recycle bin")
    p_f_del.add_argument("folder_id", type=int, help="Folder ID")
    p_f_del.set_defaults(handler=_cmd_folder)

    p_f_res = folder_subs.add_parser("restore", parents=[sub_parent], help="Restore soft-deleted folder subtree")
    p_f_res.add_argument("folder_id", type=int, help="Folder ID")
    res_target = p_f_res.add_mutually_exclusive_group()
    res_target.add_argument("--parent-id", type=int, help="Override target parent folder ID")
    res_target.add_argument("--to-root", action="store_true", help="Restore to project root")
    p_f_res.add_argument("--name", help="Override restored folder name")
    p_f_res.set_defaults(handler=_cmd_folder)

    p_f_dl = folder_subs.add_parser(
        "download", parents=[sub_parent], help="Download accessible materials in folder as a ZIP archive"
    )
    p_f_dl.add_argument("folder_id", type=int, help="Folder ID")
    p_f_dl.add_argument("-o", "--output", help="Output ZIP file path (or '-' for raw stdout)")
    p_f_dl.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_f_dl.add_argument("--include-manifest", action="store_true", help="Include manifest.json inside ZIP")
    p_f_dl.add_argument("--include-bib", action="store_true", help="Include citations.bib inside ZIP")
    p_f_dl.set_defaults(handler=_cmd_folder)

    p_f_lock = folder_subs.add_parser("lock", parents=[sub_parent], help="Lock or unlock a folder (managers/staff)")
    p_f_lock.add_argument("folder_id", type=int, help="Folder ID")
    fl_grp = p_f_lock.add_mutually_exclusive_group(required=True)
    fl_grp.add_argument("--lock", dest="is_locked", action="store_const", const=True, help="Lock the folder")
    fl_grp.add_argument("--unlock", dest="is_locked", action="store_const", const=False, help="Unlock the folder")
    p_f_lock.add_argument("--expected-updated-at", help="Optional optimistic lock token")
    p_f_lock.set_defaults(handler=_cmd_folder)

    # star / unstar / starred / recent
    p_star = subparsers.add_parser("star", parents=[sub_parent], help="Star a material")
    p_star.add_argument("material_id", type=int, help="Material ID")
    p_star.set_defaults(handler=_cmd_star)

    p_unstar = subparsers.add_parser("unstar", parents=[sub_parent], help="Unstar a material")
    p_unstar.add_argument("material_id", type=int, help="Material ID")
    p_unstar.set_defaults(handler=_cmd_unstar)

    p_starred = subparsers.add_parser("starred", parents=[sub_parent], help="List starred materials")
    p_starred.add_argument("--q", help="Filter query")
    p_starred.add_argument("--page", type=int, help="Page number")
    p_starred.add_argument("--page-size", type=int, help="Items per page")
    p_starred.add_argument("--fields", help="Comma-separated fields")
    p_starred.set_defaults(handler=_cmd_starred)

    p_recent = subparsers.add_parser("recent", parents=[sub_parent], help="Show recent personal/team material activity")
    p_recent.add_argument("--tab", choices=("all", "personal", "team"), help="Activity tab")
    p_recent.add_argument("--limit", type=int, help="Limit per section for tab=all (1..50)")
    p_recent.add_argument("--page", type=int, help="Page number for tab=personal|team")
    p_recent.add_argument("--page-size", type=int, help="Page size for tab=personal|team")
    p_recent.add_argument("--fields", help="Comma-separated fields")
    p_recent.set_defaults(handler=_cmd_recent)

    # filter
    p_filter = subparsers.add_parser("filter", parents=[sub_parent], help="Manage saved search filters")
    filter_subs = p_filter.add_subparsers(dest="filter_action", required=True, metavar="<action>")

    p_fl_list = filter_subs.add_parser("list", parents=[sub_parent], help="List saved filters")
    p_fl_list.set_defaults(handler=_cmd_filter)

    p_fl_save = filter_subs.add_parser("save", parents=[sub_parent], help="Save a search filter")
    p_fl_save.add_argument("name", help="Saved filter name")
    fl_q = p_fl_save.add_mutually_exclusive_group()
    fl_q.add_argument("--query-string", help="URL query string (e.g. 'q=bert&type=pdf')")
    fl_q.add_argument("--query-params-json", help="JSON object of filter params")
    p_fl_save.set_defaults(handler=_cmd_filter)

    p_fl_upd = filter_subs.add_parser(
        "update", parents=[sub_parent], help="Update a saved filter (requires optimistic lock)"
    )
    p_fl_upd.add_argument("filter_id", type=int, help="Saved filter ID")
    p_fl_upd.add_argument("--name", help="Updated filter name")
    fl_uq = p_fl_upd.add_mutually_exclusive_group()
    fl_uq.add_argument("--query-string", help="Updated query string")
    fl_uq.add_argument("--query-params-json", help="Updated JSON object of filter params")
    p_fl_upd.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_fl_upd.set_defaults(handler=_cmd_filter)

    p_fl_del = filter_subs.add_parser("delete", parents=[sub_parent], help="Delete a saved filter")
    p_fl_del.add_argument("filter_id", type=int, help="Saved filter ID")
    p_fl_del.set_defaults(handler=_cmd_filter)

    # annotate
    p_ann = subparsers.add_parser("annotate", parents=[sub_parent], help="Manage version-bound material annotations")
    ann_subs = p_ann.add_subparsers(dest="annotate_action", required=True, metavar="<action>")

    p_an_list = ann_subs.add_parser("list", parents=[sub_parent], help="List annotations on a material")
    p_an_list.add_argument("material_id", type=int, help="Material ID")
    p_an_list.add_argument("--version-number", type=int, help="Filter by version number")
    p_an_list.set_defaults(handler=_cmd_annotate)

    p_an_add = ann_subs.add_parser("add", parents=[sub_parent], help="Add an annotation to a material")
    p_an_add.add_argument("material_id", type=int, help="Material ID")
    p_an_add.add_argument("body", help="Annotation text")
    p_an_add.add_argument("--version-id", type=int, help="Target version ID")
    p_an_add.add_argument("--version-number", type=int, help="Target version number")
    p_an_add.add_argument("--parent-id", type=int, help="Parent annotation ID for 1-level reply")
    p_an_add.add_argument("--location-hint", help="Optional location hint (max 120 chars)")
    p_an_add.set_defaults(handler=_cmd_annotate)

    p_an_edit = ann_subs.add_parser(
        "edit", parents=[sub_parent], help="Edit an existing annotation (requires optimistic lock)"
    )
    p_an_edit.add_argument("annotation_id", type=int, help="Annotation ID")
    p_an_edit.add_argument("--body", help="Updated annotation body")
    p_an_edit.add_argument("--location-hint", help="Updated location hint (max 120 chars)")
    p_an_edit.add_argument("--version-id", type=int, help="Updated version ID")
    p_an_edit.add_argument("--version-number", type=int, help="Updated version number")
    p_an_edit.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_an_edit.set_defaults(handler=_cmd_annotate)

    p_an_res = ann_subs.add_parser("resolve", parents=[sub_parent], help="Resolve or reopen an annotation thread")
    p_an_res.add_argument("annotation_id", type=int, help="Annotation ID")
    p_an_res.add_argument("--reopen", action="store_true", help="Reopen instead of marking resolved")
    p_an_res.add_argument("--expected-updated-at", help="Optional optimistic lock token")
    p_an_res.set_defaults(handler=_cmd_annotate)

    p_an_del = ann_subs.add_parser("delete", parents=[sub_parent], help="Delete an annotation")
    p_an_del.add_argument("annotation_id", type=int, help="Annotation ID")
    p_an_del.set_defaults(handler=_cmd_annotate)

    # relate
    p_rel = subparsers.add_parser("relate", parents=[sub_parent], help="Manage bidirectional material relations")
    rel_subs = p_rel.add_subparsers(dest="relate_action", required=True, metavar="<action>")

    p_rl_list = rel_subs.add_parser("list", parents=[sub_parent], help="List relations for a material")
    p_rl_list.add_argument("material_id", type=int, help="Material ID")
    p_rl_list.set_defaults(handler=_cmd_relate)

    p_rl_add = rel_subs.add_parser("add", parents=[sub_parent], help="Create a relation between two materials")
    p_rl_add.add_argument("material_id", type=int, help="Source material ID")
    p_rl_add.add_argument("target_material_id", type=int, help="Target material ID")
    p_rl_add.add_argument(
        "--type",
        dest="relation_type",
        choices=_RELATION_TYPE_CHOICES,
        default="related",
        help="Relation type (default: related)",
    )
    p_rl_add.set_defaults(handler=_cmd_relate)

    p_rl_rem = rel_subs.add_parser("remove", parents=[sub_parent], help="Remove a relation from a material")
    p_rl_rem.add_argument("material_id", type=int, help="Material ID")
    p_rl_rem.add_argument("relation_id", type=int, help="Relation ID")
    p_rl_rem.set_defaults(handler=_cmd_relate)

    # cite / publications
    for cmd_name in ("cite", "publications"):
        p_cite = subparsers.add_parser(
            cmd_name, parents=[sub_parent], help="Export publication citations/tables or query publications"
        )
        p_cite.add_argument("pos_ids", nargs="*", type=int, help="Publication material ID(s)")
        p_cite.add_argument("--ids", action="append", help="Publication ID(s) (repeatable/CSV)")
        p_cite.add_argument(
            "--format",
            choices=("gbt7714", "apa", "bibtex", "json", "ris", "csljson", "ieee", "csv", "xlsx"),
            help="Citation or table export format",
        )
        p_cite.add_argument("--year", type=int, help="Filter by publication year")
        p_cite.add_argument("--year-from", type=int, help="Filter by minimum publication year (1900-2100)")
        p_cite.add_argument("--year-to", type=int, help="Filter by maximum publication year (1900-2100)")
        p_cite.add_argument(
            "--cas-partition",
            help="Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)",
        )
        p_cite.add_argument("--ccf-rank", help="Filter by CCF rank (A, B, C, or unclassified)")
        p_cite.add_argument("--author", help="Filter by author (format-agnostic)")
        p_cite.add_argument(
            "--author-role",
            choices=(
                "first",
                "corresponding",
                "first_corresponding",
                "co_first",
                "first_or_corresponding",
                "unspecified",
            ),
            help="Filter by authorship role",
        )
        p_cite.add_argument("--journal", help="Filter by journal name or abbreviation")
        p_cite.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
        p_cite.add_argument("--q", help="Search query")
        p_cite.add_argument("--page", type=int, help="Page number")
        p_cite.add_argument("--page-size", type=int, help="Page size")
        p_cite.add_argument("--fields", help="Comma-separated fields")
        p_cite.add_argument("-o", "--output", help="Output file path for exported citations/XLSX (or '-' for stdout)")
        p_cite.add_argument("--force", action="store_true", help="Overwrite existing output file")
        p_cite.set_defaults(handler=_cmd_cite)

    # publications-compile
    p_pcomp = subparsers.add_parser(
        "publications-compile",
        parents=[sub_parent],
        help="Compile filtered publications into an annual/grant ZIP bundle",
    )
    p_pcomp.add_argument("pos_ids", nargs="*", type=int, help="Publication material ID(s)")
    p_pcomp.add_argument("--ids", action="append", help="Publication ID(s) (repeatable/CSV)")
    p_pcomp.add_argument("--bundle-title", help="Custom compilation title inside REPORT.md and NOTES.md")
    p_pcomp.add_argument("--title", help="Legacy alias of --bundle-title")
    p_pcomp.add_argument("--no-pdfs", action="store_true", help="Exclude PDF/attachment files from ZIP bundle")
    p_pcomp.add_argument("--include-notes", action="store_true", help="Include compiled NOTES.md reading notes")
    pc_stats = p_pcomp.add_mutually_exclusive_group()
    pc_stats.add_argument(
        "--include-stats-sheet",
        dest="include_stats_sheet",
        action="store_const",
        const=True,
        help="Include statistics summary sheet in summary.xlsx (default)",
    )
    pc_stats.add_argument(
        "--no-stats-sheet",
        dest="include_stats_sheet",
        action="store_const",
        const=False,
        help="Exclude statistics summary sheet from summary.xlsx",
    )
    p_pcomp.add_argument(
        "--format",
        choices=("bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"),
        help="Optional extra formatted citation file inside ZIP",
    )
    p_pcomp.add_argument("--year", type=int, help="Filter by publication year")
    p_pcomp.add_argument("--year-from", type=int, help="Filter by minimum publication year (1900-2100)")
    p_pcomp.add_argument("--year-to", type=int, help="Filter by maximum publication year (1900-2100)")
    p_pcomp.add_argument(
        "--cas-partition",
        help="Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)",
    )
    p_pcomp.add_argument("--ccf-rank", help="Filter by CCF rank (A, B, C, or unclassified)")
    p_pcomp.add_argument("--author", help="Filter by author")
    p_pcomp.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first", "first_or_corresponding", "unspecified"),
        help="Filter by authorship role",
    )
    p_pcomp.add_argument("--journal", help="Filter by journal name or abbreviation")
    p_pcomp.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_pcomp.add_argument("--q", help="Search query")
    p_pcomp.add_argument("--tag", "--tags", dest="tag", action="append", help="Filter by tag (repeatable)")
    pc_star = p_pcomp.add_mutually_exclusive_group()
    pc_star.add_argument("--starred", dest="starred", action="store_const", const=True, help="Only starred")
    pc_star.add_argument("--no-starred", dest="starred", action="store_const", const=False, help="Exclude starred")
    pc_hf = p_pcomp.add_mutually_exclusive_group()
    pc_hf.add_argument("--has-file", dest="has_file", action="store_const", const=True, help="Only with attached file")
    pc_hf.add_argument("--no-has-file", dest="has_file", action="store_const", const=False, help="Only without file")
    p_pcomp.add_argument(
        "--status", choices=("pending", "processing", "ready", "failed"), help="Filter by processing status"
    )
    p_pcomp.add_argument("-o", "--output", help="Output ZIP file path (or '-' for raw stdout)")
    p_pcomp.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_pcomp.set_defaults(handler=_cmd_publications_compile)

    # bib-import
    p_bib = subparsers.add_parser(
        "bib-import",
        parents=[sub_parent],
        help="Preview or import BibTeX entries into publications",
    )
    p_bib.add_argument("source", nargs="?", help="Path to .bib file, or '-' for stdin")
    p_bib.add_argument("--bibtex-stdin", action="store_true", help="Read BibTeX from stdin")
    p_bib.add_argument("--dry-run", action="store_true", help="Parse and detect duplicates without importing")
    p_bib.add_argument(
        "--group", "--group-id", dest="group_id", action="append", help="Target group ID (repeatable/CSV)"
    )
    p_bib.add_argument("--folder", "--folder-id", dest="folder_id", type=int, help="Target Folder ID")
    p_bib.add_argument("--category", "--category-id", dest="category_id", type=int, help="Category ID")
    p_bib.add_argument(
        "--collection", "--collection-id", dest="collection_id", action="append", help="Collection ID (repeatable/CSV)"
    )
    p_bib.add_argument(
        "--pdf", dest="pdf_files", action="append", help="Local PDF path for DOI/title auto-match (repeatable)"
    )
    p_bib.add_argument("--no-skip-duplicates", action="store_true", help="Import duplicate entries as well")
    p_bib.add_argument(
        "--selected-indices",
        action="append",
        help="0-based entry indices to import (repeatable or comma-separated)",
    )
    p_bib.add_argument(
        "--confirm-public",
        action="store_true",
        help="Explicitly confirm importing entries into a public ArchiveGroup",
    )
    p_bib.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first"),
        help="Default publication authorship role badge for imported entries",
    )
    p_bib.add_argument(
        "--corresponding-authors",
        help="Default corresponding author(s) for imported entries",
    )
    p_bib.add_argument(
        "--journal-abbreviation",
        help="Default journal abbreviation for imported entries",
    )
    p_bib.add_argument(
        "--entry-overrides-json",
        help="JSON object or array of per-entry BibTeX overrides",
    )
    p_bib.set_defaults(handler=_cmd_bib_import)

    # delete (soft-delete only)
    p_del = subparsers.add_parser("delete", parents=[sub_parent], help="Soft-delete a material into recycle bin")
    p_del.add_argument("material_id", type=int, help="Material ID")
    p_del.add_argument("--expected-updated-at", help="Optional optimistic lock version_token or ISO updated_at")
    p_del.set_defaults(handler=_cmd_delete)

    # restore
    p_res = subparsers.add_parser("restore", parents=[sub_parent], help="Restore a soft-deleted material")
    p_res.add_argument("material_id", type=int, help="Material ID")
    p_res.set_defaults(handler=_cmd_restore)

    # deleted-list
    p_del_list = subparsers.add_parser(
        "deleted-list", parents=[sub_parent], help="List soft-deleted materials in the recycle bin"
    )
    p_del_list.add_argument("--q", help="Filter deleted materials by title or metadata")
    p_del_list.add_argument("--page", type=int, help="Page number")
    p_del_list.add_argument("--page-size", type=int, help="Items per page (1..100)")
    p_del_list.add_argument("--fields", help="Comma-separated fields projection")
    p_del_list.set_defaults(handler=_cmd_deleted_list)

    # batch-status
    p_batch = subparsers.add_parser("batch-status", parents=[sub_parent], help="Get upload batch processing status")
    p_batch.add_argument("batch_id", type=int, help="UploadBatch ID")
    p_batch.set_defaults(handler=_cmd_batch_status)

    # version-replace / version-restore / version-retry
    p_vrep = subparsers.add_parser(
        "version-replace", parents=[sub_parent], help="Replace material file (alias of replace)"
    )
    p_vrep.add_argument("material_id", type=int, help="Material ID")
    p_vrep.add_argument("file", help="Replacement local file path")
    p_vrep.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_vrep.add_argument("--change-note", help="Version change note (max 300 chars)")
    p_vrep.add_argument("--version-label", help="Short version label (max 64 chars)")
    p_vrep.set_defaults(handler=_cmd_replace)

    p_vres = subparsers.add_parser(
        "version-restore", parents=[sub_parent], help="Restore a historical version as the new active version"
    )
    p_vres.add_argument("material_id", type=int, help="Material ID")
    p_vres.add_argument("version_id", type=int, help="Target MaterialVersion ID")
    p_vres.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_vres.add_argument("--change-note", help="Restore change note (max 300 chars)")
    p_vres.add_argument("--version-label", help="Short version label (max 64 chars)")
    p_vres.set_defaults(handler=_cmd_version_restore)

    p_vretry = subparsers.add_parser(
        "version-retry", parents=[sub_parent], help="Retry failed or stale processing for a material version"
    )
    p_vretry.add_argument("material_id", type=int, help="Material ID")
    p_vretry.add_argument("version_id", type=int, help="MaterialVersion ID")
    p_vretry.set_defaults(handler=_cmd_version_retry)

    # flat folder commands (parity aliases alongside `folder <action>`)
    p_fc = subparsers.add_parser("folder-create", parents=[sub_parent], help="Create a folder in a project group")
    p_fc.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_fc.add_argument("name", help="Folder name")
    p_fc.add_argument("--parent-id", type=int, help="Parent folder ID")
    p_fc.add_argument("--description", help="Folder description")
    p_fc.set_defaults(handler=_cmd_folder, folder_action="create")

    p_fr = subparsers.add_parser(
        "folder-rename", parents=[sub_parent], help="Rename a folder (requires optimistic lock)"
    )
    p_fr.add_argument("folder_id", type=int, help="Folder ID")
    p_fr.add_argument("name", help="New folder name")
    p_fr.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_fr.add_argument("--description", help="Updated description")
    p_fr.set_defaults(handler=_cmd_folder, folder_action="rename")

    p_fm = subparsers.add_parser("folder-move", parents=[sub_parent], help="Move a folder (requires optimistic lock)")
    p_fm.add_argument("folder_id", type=int, help="Folder ID")
    p_fm_target = p_fm.add_mutually_exclusive_group()
    p_fm_target.add_argument("--parent-id", type=int, help="Target parent folder ID")
    p_fm_target.add_argument("--to-root", action="store_true", help="Move folder to project root")
    p_fm.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_fm.add_argument(
        "--confirm-cross-group",
        "--authorization-confirmed",
        dest="authorization_confirmed",
        action="store_true",
        help="Confirm cross-group folder move (staff/superuser only)",
    )
    p_fm.set_defaults(handler=_cmd_folder, folder_action="move")

    p_fd = subparsers.add_parser(
        "folder-delete", parents=[sub_parent], help="Soft-delete folder subtree to recycle bin"
    )
    p_fd.add_argument("folder_id", type=int, help="Folder ID")
    p_fd.set_defaults(handler=_cmd_folder, folder_action="delete")

    p_fres_flat = subparsers.add_parser(
        "folder-restore", parents=[sub_parent], help="Restore soft-deleted folder subtree"
    )
    p_fres_flat.add_argument("folder_id", type=int, help="Folder ID")
    p_fres_flat_target = p_fres_flat.add_mutually_exclusive_group()
    p_fres_flat_target.add_argument("--parent-id", type=int, help="Override target parent folder ID")
    p_fres_flat_target.add_argument("--to-root", action="store_true", help="Restore to project root")
    p_fres_flat.add_argument("--name", help="Override restored folder name")
    p_fres_flat.set_defaults(handler=_cmd_folder, folder_action="restore")

    p_fdl_flat = subparsers.add_parser(
        "folder-download", parents=[sub_parent], help="Download accessible materials in folder as a ZIP archive"
    )
    p_fdl_flat.add_argument("folder_id", type=int, help="Folder ID")
    p_fdl_flat.add_argument("-o", "--output", help="Output ZIP file path (or '-' for raw stdout)")
    p_fdl_flat.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_fdl_flat.add_argument("--include-manifest", action="store_true", help="Include manifest.json inside ZIP")
    p_fdl_flat.add_argument("--include-bib", action="store_true", help="Include citations.bib inside ZIP")
    p_fdl_flat.set_defaults(handler=_cmd_folder, folder_action="download")

    p_flock_flat = subparsers.add_parser(
        "folder-lock", parents=[sub_parent], help="Lock or unlock a folder (managers/staff)"
    )
    p_flock_flat.add_argument("folder_id", type=int, help="Folder ID")
    fl_flat_grp = p_flock_flat.add_mutually_exclusive_group(required=True)
    fl_flat_grp.add_argument("--lock", dest="is_locked", action="store_const", const=True, help="Lock folder")
    fl_flat_grp.add_argument("--unlock", dest="is_locked", action="store_const", const=False, help="Unlock folder")
    p_flock_flat.add_argument("--expected-updated-at", help="Optional optimistic lock token")
    p_flock_flat.set_defaults(handler=_cmd_folder, folder_action="lock")

    # flat annotation & relation commands
    p_aa = subparsers.add_parser("annotation-add", parents=[sub_parent], help="Add annotation to a material")
    p_aa.add_argument("material_id", type=int, help="Material ID")
    p_aa.add_argument("--body", required=True, help="Annotation body")
    p_aa.add_argument("--parent-id", type=int, help="Parent annotation ID for 1-level reply")
    p_aa.add_argument("--location-hint", help="Optional location hint (max 120 chars)")
    p_aa_ver = p_aa.add_mutually_exclusive_group()
    p_aa_ver.add_argument("--version-id", type=int, help="Target version ID")
    p_aa_ver.add_argument("--version-number", type=int, help="Target version number")
    p_aa.set_defaults(handler=_cmd_annotate, annotate_action="add")

    p_ar_flat = subparsers.add_parser(
        "annotation-resolve", parents=[sub_parent], help="Resolve or reopen an annotation"
    )
    p_ar_flat.add_argument("annotation_id", type=int, help="Annotation ID")
    p_ar_flat.add_argument("--reopen", action="store_true", help="Reopen instead of marking resolved")
    p_ar_flat.add_argument("--expected-updated-at", help="Optional optimistic lock token")
    p_ar_flat.set_defaults(handler=_cmd_annotate, annotate_action="resolve")

    p_ad = subparsers.add_parser("annotation-delete", parents=[sub_parent], help="Delete an annotation")
    p_ad.add_argument("annotation_id", type=int, help="Annotation ID")
    p_ad.set_defaults(handler=_cmd_annotate, annotate_action="delete")

    p_ra = subparsers.add_parser("relation-add", parents=[sub_parent], help="Link two accessible materials")
    p_ra.add_argument("material_id", type=int, help="Source Material ID")
    p_ra.add_argument("--target", dest="target_material_id", type=int, required=True, help="Target Material ID")
    p_ra.add_argument(
        "--type",
        dest="relation_type",
        default="related",
        choices=_RELATION_TYPE_CHOICES,
        help="Relation type (default: related)",
    )
    p_ra.set_defaults(handler=_cmd_relate, relate_action="add")

    p_rd = subparsers.add_parser("relation-delete", parents=[sub_parent], help="Remove a material relation")
    p_rd.add_argument("material_id", type=int, help="Source Material ID")
    p_rd.add_argument("relation_id", type=int, help="Relation ID")
    p_rd.set_defaults(handler=_cmd_relate, relate_action="remove")

    # Stage B2 commands
    p_lock = subparsers.add_parser("lock", parents=[sub_parent], help="Lock or unlock a material (managers/staff)")
    p_lock.add_argument("material_id", type=int, help="Material ID")
    lk_grp = p_lock.add_mutually_exclusive_group(required=True)
    lk_grp.add_argument("--lock", dest="is_locked", action="store_const", const=True, help="Lock the material")
    lk_grp.add_argument("--unlock", dest="is_locked", action="store_const", const=False, help="Unlock the material")
    p_lock.add_argument("--expected-updated-at", help="Optional optimistic lock token")
    p_lock.set_defaults(handler=_cmd_lock)

    p_life = subparsers.add_parser(
        "lifecycle", parents=[sub_parent], help="Transition material lifecycle status (requires optimistic lock)"
    )
    p_life.add_argument("material_id", type=int, help="Material ID")
    p_life.add_argument(
        "lifecycle_status",
        choices=("draft", "in_review", "approved", "final", "archived"),
        help="Target lifecycle status",
    )
    p_life.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_life.set_defaults(handler=_cmd_lifecycle)

    p_cgm = subparsers.add_parser(
        "cross-group-move",
        parents=[sub_parent],
        help="Move a material across project groups (requires optimistic lock)",
    )
    p_cgm.add_argument("material_id", type=int, help="Material ID")
    p_cgm.add_argument("target_group_id", type=int, help="Target ArchiveGroup ID")
    p_cgm.add_argument("--target-folder-id", type=int, help="Optional target folder ID")
    p_cgm.add_argument(
        "--shared-group-mode",
        choices=("replace", "preserve", "append_source"),
        default="replace",
        help="How to handle existing secondary groups (default: replace)",
    )
    p_cgm.add_argument("--confirm-public", action="store_true", help="Confirm moving into a public group")
    p_cgm.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_cgm.set_defaults(handler=_cmd_cross_group_move)

    p_diff = subparsers.add_parser("diff", parents=[sub_parent], help="Diff two text versions of a material")
    p_diff.add_argument("material_id", type=int, help="Material ID")
    p_diff.add_argument("--v1", type=int, help="Left version number")
    p_diff.add_argument("--v2", type=int, help="Right version number")
    p_diff.add_argument("--context", type=int, help="Unified diff context lines (0-20)")
    p_diff.set_defaults(handler=_cmd_diff)

    p_ze = subparsers.add_parser(
        "zip-entries",
        parents=[sub_parent],
        help="List members inside an archive material (.zip, .tar.gz, .tgz, .tar.bz2, .tar.xz, .7z, .rar)",
        description="List members inside an archive material (.zip, .tar.gz, .tgz, .tar.bz2, .tar.xz, .7z, .rar).",
    )
    p_ze.add_argument("material_id", type=int, help="Material ID")
    p_ze.set_defaults(handler=_cmd_zip_entries)

    p_zd = subparsers.add_parser(
        "zip-download",
        parents=[sub_parent],
        help="Download a single member from an archive material (.zip, .tar.gz, .tgz, .tar.bz2, .tar.xz, .7z, .rar)",
        description="Download a single member from an archive material (.zip, .tar.gz, .tgz, .tar.bz2, .tar.xz, .7z, .rar).",
    )
    p_zd.add_argument("material_id", type=int, help="Material ID")
    p_zd.add_argument("--path", dest="member_path", required=True, help="Relative path inside archive")
    p_zd.add_argument("-o", "--output", help="Output file path (or '-' for raw stdout)")
    p_zd.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_zd.set_defaults(handler=_cmd_zip_download)

    p_xz = subparsers.add_parser(
        "extract-zip", parents=[sub_parent], help="Atomically extract a ZIP/TAR.GZ/TGZ/7Z material into a folder tree"
    )
    p_xz.add_argument("material_id", type=int, help="Material ID")
    p_xz.add_argument("--group-id", type=int, help="Target ArchiveGroup ID")
    p_xz.add_argument("--target-folder-id", type=int, help="Target folder ID")
    p_xz.add_argument("--tags", help="Comma-separated tags for extracted materials")
    p_xz.add_argument("--category-id", type=int, help="Category ID")
    p_xz.add_argument("--record-type", help="Record type")
    p_xz.add_argument("--lifecycle-status", help="Initial lifecycle status")
    p_xz.add_argument("--title-prefix", help="Prefix for extracted material titles")
    p_xz.set_defaults(handler=_cmd_extract_zip)

    p_mexp = subparsers.add_parser(
        "materials-export", parents=[sub_parent], help="Export filtered global search results as CSV or XLSX"
    )
    p_mexp.add_argument("--format", choices=("csv", "xlsx"), default="csv", help="Export format (default: csv)")
    p_mexp.add_argument("--q", help="Search query string")
    p_mexp.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_mexp.add_argument("--folder", type=int, help="Filter by Folder ID")
    p_mexp.add_argument("--no-recursive", action="store_true", help="Restrict --folder to direct children only")
    p_mexp.add_argument("--category", type=int, help="Filter by MaterialCategory ID")
    p_mexp.add_argument("--collection", type=int, help="Filter by MaterialCollection ID")
    p_mexp.add_argument("--uploader", type=int, help="Filter by uploader User ID")
    p_mexp.add_argument("--tag", "--tags", dest="tag", action="append", help="Filter by tag (repeatable)")
    p_mexp.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Filter by record_type")
    p_mexp.add_argument("--type", help="Filter by file extension")
    p_mexp.add_argument("--year", type=int, help="Filter by year")
    p_mexp.add_argument("--year-from", type=int, help="Filter by minimum year (1900-2100)")
    p_mexp.add_argument("--year-to", type=int, help="Filter by maximum year (1900-2100)")
    p_mexp.add_argument(
        "--cas-partition",
        help="Filter publications by CAS partition (1区..4区, Q1..Q4, or unclassified)",
    )
    p_mexp.add_argument("--ccf-rank", help="Filter publications by CCF rank (A, B, C, or unclassified)")
    p_mexp.add_argument("--after", help="Created after YYYY-MM-DD")
    p_mexp.add_argument("--before", help="Created before YYYY-MM-DD")
    p_mexp.add_argument("--document-after", help="Document date after YYYY-MM-DD")
    p_mexp.add_argument("--document-before", help="Document date before YYYY-MM-DD")
    p_mexp.add_argument("--author", help="Filter by publication author")
    p_mexp.add_argument(
        "--author-role",
        choices=("first", "corresponding", "first_corresponding", "co_first", "first_or_corresponding", "unspecified"),
        help="Filter by authorship role",
    )
    p_mexp.add_argument("--journal", help="Filter by journal")
    p_mexp.add_argument("--volume", help="Filter by volume")
    p_mexp.add_argument("--issue", help="Filter by issue")
    p_mexp.add_argument("--doi", help="Filter by DOI")
    mexp_star = p_mexp.add_mutually_exclusive_group()
    mexp_star.add_argument("--starred", dest="starred", action="store_const", const=True, help="Only starred")
    mexp_star.add_argument("--no-starred", dest="starred", action="store_const", const=False, help="Exclude starred")
    mexp_hf = p_mexp.add_mutually_exclusive_group()
    mexp_hf.add_argument("--has-file", dest="has_file", action="store_const", const=True, help="Only with file")
    mexp_hf.add_argument("--no-has-file", dest="has_file", action="store_const", const=False, help="Only without file")
    p_mexp.add_argument("--status", choices=("pending", "processing", "ready", "failed"), help="Processing status")
    p_mexp.add_argument(
        "--lifecycle-status", choices=("draft", "in_review", "approved", "final", "archived"), help="Lifecycle status"
    )
    p_mexp.add_argument("--legal-status", help="Filter patent legal_status")
    p_mexp.add_argument("--project-stage", help="Filter project_stage")
    p_mexp.add_argument("--degree-level", help="Filter degree_level")
    p_mexp.add_argument("--semester", help="Filter semester")
    p_mexp.add_argument("--sort", help="Sort order")
    p_mexp.add_argument("-o", "--output", help="Output CSV/XLSX file path (or '-' for raw stdout)")
    p_mexp.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_mexp.set_defaults(handler=_cmd_materials_export)

    p_adopt = subparsers.add_parser(
        "adopt-metadata",
        parents=[sub_parent],
        help="Adopt suggested metadata extracted for a material (requires optimistic lock)",
    )
    p_adopt.add_argument("material_id", type=int, help="Material ID")
    p_adopt.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_adopt.add_argument("--fields", action="append", help="Suggested field key(s) to adopt (repeatable/CSV)")
    p_adopt.add_argument("--overwrite", action="store_true", help="Overwrite non-empty existing metadata fields")
    p_adopt.add_argument("--mode", choices=("blank_only", "selected"), help="Adoption selection mode")
    p_adopt.set_defaults(handler=_cmd_adopt_metadata)

    p_conv = subparsers.add_parser(
        "convert-to-zip",
        parents=[sub_parent],
        help="Convert a .rar/.7z/.tar* archive material into a standard .zip new version (requires optimistic lock)",
    )
    p_conv.add_argument("material_id", type=int, help="Material ID")
    p_conv.add_argument("--expected-updated-at", help="Optimistic lock version_token or ISO updated_at (required)")
    p_conv.set_defaults(handler=_cmd_convert_to_zip)

    p_bmeta = subparsers.add_parser(
        "bulk-metadata",
        parents=[sub_parent],
        help="Preview or apply bulk metadata updates via CSV/XLSX file or JSON rows",
    )
    p_bmeta.add_argument("--file", help="Path to CSV/XLSX bulk metadata file")
    p_bmeta.add_argument("--rows-json", help="JSON array of bulk metadata update objects")
    p_bmeta.add_argument("--dry-run", action="store_true", help="Preview diffs/conflicts without saving changes")
    p_bmeta.add_argument(
        "--atomic",
        action="store_true",
        help="Roll back the entire batch if any row fails validation, ACL, or optimistic lock checks",
    )
    p_bmeta.set_defaults(handler=_cmd_bulk_metadata)

    p_col = subparsers.add_parser("collection", parents=[sub_parent], help="Manage reading lists and collections")
    col_subs = p_col.add_subparsers(dest="collection_action", required=True, metavar="<action>")

    p_col_l = col_subs.add_parser("list", parents=[sub_parent], help="List accessible collections")
    p_col_l.set_defaults(handler=_cmd_collection)

    p_col_c = col_subs.add_parser("create", parents=[sub_parent], help="Create a reading list or group collection")
    p_col_c.add_argument("name", help="Collection name")
    p_col_c.add_argument("--description", help="Collection description")
    p_col_c.add_argument("--group-id", action="append", help="ArchiveGroup ID(s); omit for personal reading list")
    p_col_c.set_defaults(handler=_cmd_collection)

    p_col_g = col_subs.add_parser("get", parents=[sub_parent], help="Get collection details and ordered items")
    p_col_g.add_argument("collection_id", type=int, help="Collection ID")
    p_col_g.set_defaults(handler=_cmd_collection)

    p_col_u = col_subs.add_parser("update", parents=[sub_parent], help="Update collection metadata")
    p_col_u.add_argument("collection_id", type=int, help="Collection ID")
    p_col_u.add_argument("--name", help="Updated name")
    p_col_u.add_argument("--description", help="Updated description")
    p_col_u.add_argument("--expected-updated-at", help="Optional optimistic lock timestamp")
    p_col_u.set_defaults(handler=_cmd_collection)

    p_col_d = col_subs.add_parser("delete", parents=[sub_parent], help="Delete/deactivate a collection")
    p_col_d.add_argument("collection_id", type=int, help="Collection ID")
    p_col_d.set_defaults(handler=_cmd_collection)

    p_col_ai = col_subs.add_parser("add-item", parents=[sub_parent], help="Add or update a material in a collection")
    p_col_ai.add_argument("collection_id", type=int, help="Collection ID")
    p_col_ai.add_argument("material_id", type=int, help="Material ID")
    p_col_ai.add_argument("--position", type=int, help="Zero-based sort position")
    p_col_ai.add_argument("--curator-note", help="Curator note (max 300 chars)")
    p_col_ai.set_defaults(handler=_cmd_collection)

    p_col_ro = col_subs.add_parser("reorder", parents=[sub_parent], help="Reorder materials in a collection")
    p_col_ro.add_argument("collection_id", type=int, help="Collection ID")
    p_col_ro.add_argument(
        "--material-ids", action="append", required=True, help="Ordered material IDs (repeatable/CSV)"
    )
    p_col_ro.set_defaults(handler=_cmd_collection)

    p_col_ri = col_subs.add_parser("remove-item", parents=[sub_parent], help="Remove a material from a collection")
    p_col_ri.add_argument("collection_id", type=int, help="Collection ID")
    p_col_ri.add_argument("material_id", type=int, help="Material ID")
    p_col_ri.set_defaults(handler=_cmd_collection)

    p_col_ex = col_subs.add_parser("export", parents=[sub_parent], help="Export a collection as an ACL-filtered ZIP")
    p_col_ex.add_argument("collection_id", type=int, help="Collection ID")
    p_col_ex.add_argument("-o", "--output", help="Output ZIP file path (or '-' for raw stdout)")
    p_col_ex.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_col_ex.set_defaults(handler=_cmd_collection)

    p_col_ex_flat = subparsers.add_parser(
        "collection-export", parents=[sub_parent], help="Export a collection as an ACL-filtered ZIP"
    )
    p_col_ex_flat.add_argument("collection_id", type=int, help="Collection ID")
    p_col_ex_flat.add_argument("-o", "--output", help="Output ZIP file path (or '-' for raw stdout)")
    p_col_ex_flat.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_col_ex_flat.set_defaults(handler=_cmd_collection, collection_action="export")

    p_tag = subparsers.add_parser("tag", parents=[sub_parent], help="List or merge normalized tags")
    tag_subs = p_tag.add_subparsers(dest="tag_action", required=True, metavar="<action>")

    p_tag_l = tag_subs.add_parser("list", parents=[sub_parent], help="List accessible tag counts")
    p_tag_l.add_argument("--q", help="Substring filter")
    p_tag_l.add_argument("--limit", type=int, help="Max tags (1..200)")
    p_tag_l.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_tag_l.set_defaults(handler=_cmd_tag)

    p_tag_m = tag_subs.add_parser(
        "merge", parents=[sub_parent], help="Rename or merge a tag across manageable materials"
    )
    p_tag_m.add_argument("source", help="Source tag name or ID")
    p_tag_m.add_argument("target_name", help="Target tag name")
    p_tag_m.set_defaults(handler=_cmd_tag)

    p_grp = subparsers.add_parser(
        "group", parents=[sub_parent], help="Manage group memberships, settings, and ownership"
    )
    grp_subs = p_grp.add_subparsers(dest="group_action", required=True, metavar="<action>")

    p_grp_m = grp_subs.add_parser("memberships", parents=[sub_parent], help="List group memberships and roles")
    p_grp_m.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_grp_m.set_defaults(handler=_cmd_group)

    p_grp_sr = grp_subs.add_parser("set-role", parents=[sub_parent], help="Assign/update a user role in a group")
    p_grp_sr.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_grp_sr_u = p_grp_sr.add_mutually_exclusive_group(required=True)
    p_grp_sr_u.add_argument("--user-id", type=int, help="Target user ID")
    p_grp_sr_u.add_argument("--username", help="Target username")
    p_grp_sr.add_argument(
        "--role",
        required=True,
        choices=("viewer", "contributor", "editor", "manager"),
        help="Group role",
    )
    p_grp_sr.set_defaults(handler=_cmd_group)

    p_grp_rm = grp_subs.add_parser("remove-member", parents=[sub_parent], help="Remove a member from a group")
    p_grp_rm.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_grp_rm_u = p_grp_rm.add_mutually_exclusive_group(required=True)
    p_grp_rm_u.add_argument("--user-id", type=int, help="Target user ID")
    p_grp_rm_u.add_argument("--username", help="Target username")
    p_grp_rm.set_defaults(handler=_cmd_group)

    p_grp_set = grp_subs.add_parser("settings", parents=[sub_parent], help="Update group governance settings")
    p_grp_set.add_argument("group_id", type=int, help="ArchiveGroup ID")
    pw_grp = p_grp_set.add_mutually_exclusive_group()
    pw_grp.add_argument("--allow-public-write", dest="allow_public_write", action="store_const", const=True)
    pw_grp.add_argument("--no-allow-public-write", dest="allow_public_write", action="store_const", const=False)
    p_grp_set.add_argument("--description", help="Updated group description")
    p_grp_set.set_defaults(handler=_cmd_group)

    p_grp_own = grp_subs.add_parser(
        "transfer-ownership", parents=[sub_parent], help="Batch transfer material ownership"
    )
    p_grp_own.add_argument("group_id", type=int, help="ArchiveGroup ID")
    p_grp_own.add_argument("--from-user-id", type=int, help="Current owner user ID")
    p_grp_own.add_argument("--from-username", help="Current owner username")
    p_grp_own.add_argument("--to-user-id", type=int, help="New owner user ID")
    p_grp_own.add_argument("--to-username", help="New owner username")
    p_grp_own.add_argument("--material-ids", action="append", help="Optional subset of material IDs (repeatable/CSV)")
    p_grp_own.set_defaults(handler=_cmd_group)

    p_tpl = subparsers.add_parser(
        "folder-template", parents=[sub_parent], help="List, create, or apply folder templates"
    )
    tpl_subs = p_tpl.add_subparsers(dest="template_action", required=True, metavar="<action>")

    p_tpl_l = tpl_subs.add_parser("list", parents=[sub_parent], help="List available folder templates")
    p_tpl_l.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_tpl_l.set_defaults(handler=_cmd_folder_template)

    p_tpl_c = tpl_subs.add_parser("create", parents=[sub_parent], help="Create a folder structure template")
    p_tpl_c.add_argument("name", help="Template name")
    p_tpl_c.add_argument("--structure-json", required=True, help="JSON list of folder nodes")
    p_tpl_c.add_argument("--description", help="Template description")
    p_tpl_c.add_argument("--group-id", type=int, help="Scope template to ArchiveGroup ID (omit for global)")
    p_tpl_c.set_defaults(handler=_cmd_folder_template)

    p_tpl_a = tpl_subs.add_parser("apply", parents=[sub_parent], help="Apply a folder template to a project group")
    p_tpl_a.add_argument("group_id", type=int, help="Target ArchiveGroup ID")
    p_tpl_a.add_argument("template_id", type=int, help="FolderTemplate ID")
    p_tpl_a.add_argument("--parent-folder-id", type=int, help="Optional parent folder ID")
    p_tpl_a.add_argument("--dry-run", action="store_true", help="Preview template matching without creating folders")
    p_tpl_a.set_defaults(handler=_cmd_folder_template)

    p_tpl_b = tpl_subs.add_parser(
        "backfill", parents=[sub_parent], help="Backfill missing required template folders on an existing project group"
    )
    p_tpl_b.add_argument("group_id", type=int, help="Target ArchiveGroup ID")
    p_tpl_b.add_argument("--template-id", type=int, help="Optional FolderTemplate ID to bind/backfill")
    p_tpl_b.add_argument("--parent-folder-id", type=int, help="Optional parent folder ID")
    p_tpl_b.add_argument("--dry-run", action="store_true", help="Preview missing folders without creating folders")
    p_tpl_b.set_defaults(handler=_cmd_folder_template)

    p_tpl_apply_flat = subparsers.add_parser(
        "apply-template", parents=[sub_parent], help="Apply a folder template to a project group"
    )
    p_tpl_apply_flat.add_argument("group_id", type=int, help="Target ArchiveGroup ID")
    p_tpl_apply_flat.add_argument("template_id", type=int, help="FolderTemplate ID")
    p_tpl_apply_flat.add_argument("--parent-folder-id", type=int, help="Optional parent folder ID")
    p_tpl_apply_flat.add_argument("--dry-run", action="store_true", help="Preview without creating folders")
    p_tpl_apply_flat.set_defaults(handler=_cmd_folder_template, template_action="apply")

    p_tpl_backfill_flat = subparsers.add_parser(
        "template-backfill",
        parents=[sub_parent],
        help="Backfill missing required template folders on an existing project group",
    )
    p_tpl_backfill_flat.add_argument("group_id", type=int, help="Target ArchiveGroup ID")
    p_tpl_backfill_flat.add_argument("--template-id", type=int, help="Optional FolderTemplate ID to bind/backfill")
    p_tpl_backfill_flat.add_argument("--parent-folder-id", type=int, help="Optional parent folder ID")
    p_tpl_backfill_flat.add_argument("--dry-run", action="store_true", help="Preview without creating folders")
    p_tpl_backfill_flat.set_defaults(handler=_cmd_folder_template, template_action="backfill")

    p_sync = subparsers.add_parser("sync", parents=[sub_parent], help="Incremental SHA-256 folder sync (push/pull)")
    sync_subs = p_sync.add_subparsers(dest="sync_action", required=True, metavar="<action>")

    p_sync_push = sync_subs.add_parser(
        "push", parents=[sub_parent], help="Incrementally push a local directory into a TeamInfo folder"
    )
    p_sync_push.add_argument("local_dir", help="Local directory path")
    p_sync_push.add_argument("--folder", dest="folder_id", type=int, required=True, help="Target remote Folder ID")
    p_sync_push.add_argument("--dry-run", action="store_true", help="Preview changes without mutating remote state")
    p_sync_push.add_argument("--change-note", help="Optional change note for replaced versions")
    p_sync_push.add_argument(
        "--confirm-public",
        action="store_true",
        help="Explicitly confirm uploading into a public ArchiveGroup",
    )
    p_sync_push.add_argument(
        "--on-conflict",
        choices=("fail", "skip", "retry"),
        default="fail",
        help="Optimistic lock 409 handling policy (default: fail)",
    )
    p_sync_push.set_defaults(handler=_cmd_sync)

    p_sync_pull = sync_subs.add_parser(
        "pull", parents=[sub_parent], help="Incrementally pull a TeamInfo folder tree into a local directory"
    )
    p_sync_pull.add_argument("folder_id", type=int, help="Source remote Folder ID")
    p_sync_pull.add_argument("local_dir", help="Local target directory path")
    p_sync_pull.add_argument("--dry-run", action="store_true", help="Preview downloads without writing local files")
    p_sync_pull.add_argument(
        "--on-conflict",
        choices=("skip", "backup", "overwrite"),
        default="skip",
        help="Local modification conflict handling policy (default: skip)",
    )
    p_sync_pull.set_defaults(handler=_cmd_sync)

    p_pm = subparsers.add_parser(
        "page-matches",
        parents=[sub_parent],
        help="Find PDF/document page numbers matching a query inside a material",
    )
    p_pm.add_argument("material_id", type=int, help="Material ID")
    p_pm.add_argument("--q", required=True, help="Search query string")
    p_pm.add_argument("--version-id", type=int, help="Optional MaterialVersion ID")
    p_pm.set_defaults(handler=_cmd_page_matches)

    p_share = subparsers.add_parser("share", parents=[sub_parent], help="Manage external share links for a material")
    share_subs = p_share.add_subparsers(dest="share_action", required=True, metavar="<action>")

    p_sh_list = share_subs.add_parser("list", parents=[sub_parent], help="List external share links for a material")
    p_sh_list.add_argument("material_id", type=int, help="Material ID")
    p_sh_list.set_defaults(handler=_cmd_share)

    p_sh_create = share_subs.add_parser(
        "create", parents=[sub_parent], help="Create an external share link for a material"
    )
    p_sh_create.add_argument("material_id", type=int, help="Material ID")
    sh_ttl = p_sh_create.add_mutually_exclusive_group()
    sh_ttl.add_argument("--ttl-hours", type=int, help="Time-to-live in hours")
    sh_ttl.add_argument("--ttl-days", type=int, help="Time-to-live in days (1-365)")
    sh_ttl.add_argument("--expires-at", help="Explicit ISO-8601 expiration timestamp")
    p_sh_create.add_argument("--max-views", type=int, help="Maximum views allowed")
    p_sh_create.add_argument("--passcode", help="Optional access passcode (max 64 chars)")
    p_sh_create.add_argument("--no-download", action="store_true", help="Disable binary downloads on the share link")
    p_sh_create.add_argument("--label", help="Optional share label (max 120 chars)")
    p_sh_create.set_defaults(handler=_cmd_share)

    p_sh_revoke = share_subs.add_parser("revoke", parents=[sub_parent], help="Revoke an external share link")
    p_sh_revoke.add_argument("material_id", type=int, help="Material ID")
    p_sh_revoke.add_argument("share_id", type=int, help="ExternalShareLink ID")
    p_sh_revoke.set_defaults(handler=_cmd_share)

    p_sp = subparsers.add_parser(
        "search-passages", parents=[sub_parent], help="Search document passages with page/offset hits"
    )
    p_sp.add_argument("--q", default="", help="Passage search query")
    p_sp.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_sp.add_argument("--record-type", choices=_RECORD_TYPE_CHOICES, help="Filter by record type")
    p_sp.add_argument("--material-id", type=int, help="Restrict search to a single material ID")
    p_sp.add_argument("--page", type=int, help="Page number")
    p_sp.add_argument("--page-size", type=int, help="Page size (1-100)")
    p_sp.set_defaults(handler=_cmd_search_passages)

    p_notifs = subparsers.add_parser("notifications", parents=[sub_parent], help="List ACL-filtered notifications")
    p_notifs.add_argument("--unread-only", action="store_true", help="Only return unread notifications")
    p_notifs.add_argument("--page", type=int, help="Page number")
    p_notifs.add_argument("--page-size", type=int, help="Page size (1-100)")
    p_notifs.set_defaults(handler=_cmd_notifications)

    p_nread = subparsers.add_parser("notification-read", parents=[sub_parent], help="Mark notification(s) as read")
    p_nread.add_argument("notification_id", nargs="?", type=int, help="Notification ID")
    p_nread.add_argument("--all", action="store_true", help="Mark all accessible unread notifications as read")
    p_nread.set_defaults(handler=_cmd_notification_read)

    p_sim = subparsers.add_parser(
        "similar-materials", parents=[sub_parent], help="Recommend similar accessible materials"
    )
    p_sim.add_argument("material_id", type=int, help="Source Material ID")
    p_sim.add_argument("--limit", type=int, help="Maximum similar items (1-20)")
    p_sim.set_defaults(handler=_cmd_similar_materials)

    p_graph = subparsers.add_parser(
        "material-graph", parents=[sub_parent], help="Inspect 1-hop or 2-hop relation graph"
    )
    p_graph.add_argument("material_id", type=int, help="Center Material ID")
    p_graph.add_argument("--hops", type=int, choices=(1, 2), default=1, help="Traversal depth (1 or 2)")
    p_graph.set_defaults(handler=_cmd_material_graph)

    p_bl = subparsers.add_parser(
        "bulk-lifecycle", parents=[sub_parent], help="Bulk transition lifecycle_status across accessible materials"
    )
    p_bl.add_argument(
        "lifecycle_status",
        choices=("draft", "in_review", "approved", "final", "archived"),
        help="Target lifecycle status",
    )
    p_bl.add_argument("--material-ids", action="append", help="Material IDs (repeatable or comma-separated)")
    p_bl.add_argument("--items-file", help="JSON file of {material_id, expected_updated_at} entries")
    p_bl.set_defaults(handler=_cmd_bulk_lifecycle)

    p_rev = subparsers.add_parser(
        "review", parents=[sub_parent], help="Assign review due_date, due_note, or assigned_reviewer"
    )
    p_rev.add_argument("material_id", type=int, help="Material ID")
    rev_date_group = p_rev.add_mutually_exclusive_group()
    rev_date_group.add_argument("--due-date", help="Review due date (YYYY-MM-DD)")
    rev_date_group.add_argument("--clear-due-date", action="store_true", help="Clear review due_date")
    rev_note_group = p_rev.add_mutually_exclusive_group()
    rev_note_group.add_argument("--due-note", help="Review note (max 200 chars)")
    rev_note_group.add_argument("--clear-due-note", action="store_true", help="Clear review due_note")
    rev_user_group = p_rev.add_mutually_exclusive_group()
    rev_user_group.add_argument("--assigned-reviewer", help="Reviewer user ID or username")
    rev_user_group.add_argument("--clear-reviewer", action="store_true", help="Unassign reviewer")
    p_rev.add_argument("--expected-updated-at", help="Optional optimistic lock version_token or ISO updated_at")
    p_rev.set_defaults(handler=_cmd_review)

    # journals
    p_jrn = subparsers.add_parser("journals", parents=[sub_parent], help="List, sync, or merge journal ranking records")
    jrn_subs = p_jrn.add_subparsers(dest="journals_action", required=True, metavar="<action>")

    p_jrn_l = jrn_subs.add_parser("list", parents=[sub_parent], help="List and filter journal rankings")
    p_jrn_l.add_argument("--q", help="Search name, abbreviation, alias, or ISSN")
    p_jrn_l.add_argument("--filter", choices=("unclassified",), help="Show only unclassified journals")
    p_jrn_l.add_argument("--cas-partition", help="Filter by CAS partition (1区..4区, Q1..Q4, or unclassified)")
    p_jrn_l.add_argument("--ccf-rank", help="Filter by CCF rank (A, B, C, or unclassified)")
    jrn_top = p_jrn_l.add_mutually_exclusive_group()
    jrn_top.add_argument("--is-top", dest="is_top", action="store_const", const=True, help="Only CAS Top journals")
    jrn_top.add_argument("--no-is-top", dest="is_top", action="store_const", const=False, help="Exclude CAS Top")
    p_jrn_l.add_argument("--include-inactive", action="store_true", help="Include inactive journals (staff only)")
    p_jrn_l.add_argument("--page", type=int, help="Page number")
    p_jrn_l.add_argument("--page-size", type=int, help="Page size (1..100)")
    p_jrn_l.set_defaults(handler=_cmd_journals)

    p_jrn_s = jrn_subs.add_parser(
        "sync", parents=[sub_parent], help="Preview or sync rankings from built-in offline dictionary"
    )
    sync_mode = p_jrn_s.add_mutually_exclusive_group()
    sync_mode.add_argument("--dry-run", action="store_true", help="Preview changes without committing (default)")
    sync_mode.add_argument("--apply", action="store_true", help="Apply ranking updates to database")
    p_jrn_s.add_argument("--overwrite", action="store_true", help="Overwrite non-empty existing journal ranking fields")
    p_jrn_s.add_argument(
        "--merge-conferences", action="store_true", help="Detect and merge duplicate conference series"
    )
    p_jrn_s.add_argument("--no-create-missing", action="store_true", help="Do not create missing dictionary journals")
    p_jrn_s.set_defaults(handler=_cmd_journals)

    p_jrn_m = jrn_subs.add_parser(
        "merge", parents=[sub_parent], help="Merge duplicate journal/conference records into a target journal"
    )
    p_jrn_m.add_argument("target_id", type=int, help="Canonical target Journal ID")
    p_jrn_m.add_argument(
        "--source-ids",
        action="append",
        required=True,
        help="Duplicate source Journal ID(s) to merge (repeatable or comma-separated)",
    )
    p_jrn_m.set_defaults(handler=_cmd_journals)

    # suggested-metadata
    p_sm = subparsers.add_parser(
        "suggested-metadata",
        parents=[sub_parent],
        help="List, accept (fill-blanks-only), or dismiss pending suggested metadata",
    )
    sm_subs = p_sm.add_subparsers(dest="suggested_action", required=True, metavar="<action>")

    p_sm_l = sm_subs.add_parser("list", parents=[sub_parent], help="List pending suggested metadata queue")
    p_sm_l.add_argument("--group", type=int, help="Filter by ArchiveGroup ID")
    p_sm_l.add_argument("--q", help="Filter by title or author")
    p_sm_l.add_argument("--page", type=int, help="Page number")
    p_sm_l.add_argument("--page-size", type=int, help="Page size (1..100)")
    p_sm_l.set_defaults(handler=_cmd_suggested_metadata)

    p_sm_a = sm_subs.add_parser(
        "accept", parents=[sub_parent], help="Accept pending suggested metadata (fill-blanks-only)"
    )
    p_sm_a.add_argument("pos_ids", nargs="*", type=int, help="Material ID(s)")
    p_sm_a.add_argument("--material-ids", action="append", help="Material ID(s) (repeatable/CSV)")
    p_sm_a.add_argument("--fields", action="append", help="Optional subset of field keys to adopt (repeatable/CSV)")
    p_sm_a.add_argument(
        "--expected-updated-at",
        help="Optional optimistic lock version_token/ISO or JSON map {material_id: token}",
    )
    p_sm_a.set_defaults(handler=_cmd_suggested_metadata)

    p_sm_d = sm_subs.add_parser("dismiss", parents=[sub_parent], help="Dismiss pending suggested metadata")
    p_sm_d.add_argument("pos_ids", nargs="*", type=int, help="Material ID(s)")
    p_sm_d.add_argument("--material-ids", action="append", help="Material ID(s) (repeatable/CSV)")
    p_sm_d.add_argument(
        "--expected-updated-at",
        help="Optional optimistic lock version_token/ISO or JSON map {material_id: token}",
    )
    p_sm_d.set_defaults(handler=_cmd_suggested_metadata)

    # reextract
    p_re = subparsers.add_parser(
        "reextract",
        parents=[sub_parent],
        help="Trigger single-file PDF text re-extraction and forced OCR",
    )
    p_re.add_argument("material_id", type=int, help="PDF Material ID")
    p_re.add_argument("--expected-updated-at", help="Optional optimistic lock version_token or ISO updated_at")
    p_re.set_defaults(handler=_cmd_reextract)

    # bulk-review
    p_brev = subparsers.add_parser(
        "bulk-review",
        parents=[sub_parent],
        help="Batch assign review metadata and lifecycle status via batch-organize",
    )
    p_brev.add_argument("--ids", action="append", help="Material ID(s) (repeatable or comma-separated)")
    p_brev.add_argument(
        "--expected-updated-at",
        help="Single version_token/ISO timestamp or JSON map {id: token} when using --ids",
    )
    p_brev.add_argument("--item", action="append", help="Material item in ID:TOKEN format (repeatable)")
    p_brev.add_argument("--items-file", help="JSON file with items list or {id: token} map")
    p_brev.add_argument(
        "--lifecycle-status",
        choices=("draft", "in_review", "approved", "final", "archived"),
        help="Target lifecycle status",
    )
    brev_rev = p_brev.add_mutually_exclusive_group()
    brev_rev.add_argument("--assigned-reviewer", help="Reviewer user ID or username")
    brev_rev.add_argument(
        "--clear-assigned-reviewer",
        "--clear-reviewer",
        dest="clear_assigned_reviewer",
        action="store_true",
        help="Clear assigned reviewer",
    )
    brev_dd = p_brev.add_mutually_exclusive_group()
    brev_dd.add_argument("--due-date", help="Review due date (YYYY-MM-DD)")
    brev_dd.add_argument("--clear-due-date", action="store_true", help="Clear review due_date")
    brev_dn = p_brev.add_mutually_exclusive_group()
    brev_dn.add_argument("--due-note", help="Review due note (max 200 chars)")
    brev_dn.add_argument("--clear-due-note", action="store_true", help="Clear review due_note")
    p_brev.add_argument("--dry-run", action="store_true", help="Preview batch review changes without committing")
    p_brev.set_defaults(handler=_cmd_bulk_review)

    # stats-research
    p_stats = subparsers.add_parser(
        "stats-research",
        parents=[sub_parent],
        help="Summarize research publications, CAS/CCF tiers, templates, and review SLA stats",
    )
    p_stats.add_argument("--group", type=int, help="Filter by ArchiveGroup ID (>= 1)")
    p_stats.add_argument("--year-from", type=int, help="Filter start publication year (1900..2100)")
    p_stats.add_argument("--year-to", type=int, help="Filter end publication year (1900..2100)")
    p_stats.set_defaults(handler=_cmd_stats_research)

    return parser


def _write_error(err: CLIError, *, json_mode: bool) -> None:
    safe_message = _sanitize_surrogates_for_output(_scrub_pat_literals(err.message))
    safe_details = _sanitize_surrogates_for_output(_scrub_pat_literals(err.details))
    if json_mode:
        payload = {
            "error": {
                "code": err.code,
                "message": safe_message,
                "details": safe_details,
                "exit_code": err.exit_code,
            }
        }
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        sys.stderr.write(f"ERROR [{err.code}]: {safe_message}\n")
        if safe_details:
            sys.stderr.write(f"Details: {json.dumps(safe_details, ensure_ascii=False)}\n")
        if err.code == "SCOPE_INSUFFICIENT":
            req_scope = safe_details.get("required_scope") if isinstance(safe_details, dict) else None
            scope_note = f" '{req_scope}'" if req_scope else ""
            sys.stderr.write(
                f"Hint: Your PAT lacks required token scope{scope_note}. Mint a token with that scope at /account/agent-skill/.\n"
            )
        elif err.code == "PERMISSION_DENIED":
            sys.stderr.write(
                "Hint: Token scope is valid, but your user role or PAT allowed_groups lacks permission for this group/object. "
                "Run 'me --section groups --json' or check token group scoping at /account/agent-skill/.\n"
            )
        elif (
            err.code == "VALIDATION_ERROR"
            and isinstance(safe_details, dict)
            and safe_details.get("reason") == "public_exposure_confirmation_required"
        ):
            sys.stderr.write("Hint: Confirm public group exposure with the user, then re-run with --confirm-public.\n")


def _reject_cli_token_arg(raw_argv: list[str]) -> None:
    scan_args = raw_argv[: raw_argv.index("--")] if "--" in raw_argv else raw_argv
    for arg in scan_args:
        if arg == "--token-stdin":
            continue
        flag = arg.split("=", 1)[0].lower()
        if flag == "--tok" or flag.startswith("--token"):
            raise CLIError(
                EXIT_USAGE,
                "CLI_USAGE_ERROR",
                "Passing --token / --tok on the CLI is forbidden for security; "
                "use TEAMINFO_TOKEN or login --token-stdin.",
            )


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    scan_args = raw_argv[: raw_argv.index("--")] if "--" in raw_argv else raw_argv
    json_hint = "--json" in scan_args
    parser = build_parser()
    try:
        _reject_cli_token_arg(raw_argv)
        args = parser.parse_args(raw_argv)
        if getattr(args, "json", False) and getattr(args, "table", False):
            raise CLIError(EXIT_USAGE, "CONFLICTING_FLAGS", "Cannot specify both --json and --table.")
        json_hint = bool(getattr(args, "json", False))
        raw_timeout = getattr(args, "timeout", _DEFAULT_TIMEOUT)
        try:
            timeout_val = float(raw_timeout)
        except (TypeError, ValueError, OverflowError):
            raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--timeout must be a positive finite number.")
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise CLIError(EXIT_USAGE, "INVALID_ARGUMENT", "--timeout must be a positive finite number.")
        handler = getattr(args, "handler", None)
        if handler is None:
            raise CLIError(EXIT_USAGE, "CLI_USAGE_ERROR", "No subcommand specified.")
        cli_ca = getattr(args, "ca_bundle", None)
        ca_token = _ACTIVE_CA_BUNDLE.set(cli_ca) if cli_ca else None
        try:
            if cli_ca:
                _resolve_ca_bundle(cli_ca)
            return int(handler(args))
        finally:
            if ca_token is not None:
                _ACTIVE_CA_BUNDLE.reset(ca_token)
    except CLIError as err:
        _write_error(err, json_mode=json_hint)
        return err.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
