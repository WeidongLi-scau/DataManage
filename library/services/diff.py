"""Text version diffing across two MaterialVersion instances."""

import difflib

from django.conf import settings
from django.core.exceptions import ValidationError

from .preview import TEXT_PREVIEW_EXTENSIONS, read_bounded_text

MAX_DIFF_LINES = 20_000


def _extract_diff_text(version, *, max_bytes: int) -> tuple[str, bool, str]:
    """Return (text, truncated, source_kind) for a MaterialVersion."""
    if version is None:
        return "", False, "missing"
    ext = (version.extension or "").lower()
    if ext in TEXT_PREVIEW_EXTENSIONS and version.original_file:
        try:
            text, truncated, _ = read_bounded_text(version.original_file, max_bytes=max_bytes)
            return text.replace("\r\n", "\n").replace("\r", "\n"), truncated, "file"
        except (OSError, ValueError):
            pass
    stored = (version.extracted_text or "").replace("\x00", "")
    if stored:
        encoded_limit = max_bytes
        truncated = len(stored.encode("utf-8", errors="ignore")) > encoded_limit
        if truncated:
            # Slice safely on char boundary
            stored = stored.encode("utf-8", errors="ignore")[:encoded_limit].decode("utf-8", errors="ignore")
        return stored.replace("\r\n", "\n").replace("\r", "\n"), truncated, "extracted_text"
    return "", False, "unavailable"


def diff_material_versions(
    material,
    left_version,
    right_version,
    *,
    context_lines: int = 3,
    max_bytes: int | None = None,
) -> dict:
    """Compute unified & side-by-side line diff between two versions of the same Material."""
    if material is None or left_version is None or right_version is None:
        raise ValidationError("需要指定有效的资料版本进行对比。")
    if left_version.material_id != material.pk or right_version.material_id != material.pk:
        raise ValidationError("所选版本不属于当前资料。")

    byte_limit = max(
        1024,
        int(max_bytes if max_bytes is not None else getattr(settings, "PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024)),
    )
    ctx_lines = max(0, min(int(context_lines), 20))

    left_text, left_trunc, left_source = _extract_diff_text(left_version, max_bytes=byte_limit)
    right_text, right_trunc, right_source = _extract_diff_text(right_version, max_bytes=byte_limit)
    truncated = bool(left_trunc or right_trunc)

    left_meta = {
        "id": left_version.pk,
        "version_number": left_version.version_number,
        "version_label": left_version.version_label,
        "original_name": left_version.original_name,
        "sha256": left_version.sha256,
        "source": left_source,
    }
    right_meta = {
        "id": right_version.pk,
        "version_number": right_version.version_number,
        "version_label": right_version.version_label,
        "original_name": right_version.original_name,
        "sha256": right_version.sha256,
        "source": right_source,
    }

    if left_source == "unavailable" and right_source == "unavailable":
        same_hash = bool(left_version.sha256 and left_version.sha256 == right_version.sha256)
        return {
            "comparable": False,
            "reason": "两个版本均暂无可对比的文本内容（可能为二进制文件或尚未完成解析）。",
            "is_identical": same_hash or left_version.pk == right_version.pk,
            "truncated": False,
            "left": left_meta,
            "right": right_meta,
            "unified_diff": [],
            "side_by_side": [],
            "stats": {"added_lines": 0, "removed_lines": 0, "changed_hunks": 0},
        }

    if left_version.pk == right_version.pk or (
        left_version.sha256
        and right_version.sha256
        and left_version.sha256 == right_version.sha256
        and left_text == right_text
    ):
        left_lines = left_text.splitlines()
        rows = [
            {
                "kind": "equal",
                "left_line": idx + 1,
                "left_text": line,
                "right_line": idx + 1,
                "right_text": line,
            }
            for idx, line in enumerate(left_lines[:MAX_DIFF_LINES])
        ]
        return {
            "comparable": True,
            "reason": "",
            "is_identical": True,
            "truncated": truncated or len(left_lines) > MAX_DIFF_LINES,
            "left": left_meta,
            "right": right_meta,
            "unified_diff": [],
            "side_by_side": rows,
            "stats": {"added_lines": 0, "removed_lines": 0, "changed_hunks": 0},
        }

    left_lines = left_text.splitlines()
    right_lines = right_text.splitlines()
    if len(left_lines) > MAX_DIFF_LINES:
        left_lines = left_lines[:MAX_DIFF_LINES]
        truncated = True
    if len(right_lines) > MAX_DIFF_LINES:
        right_lines = right_lines[:MAX_DIFF_LINES]
        truncated = True

    from_label = f"v{left_version.version_number} ({left_version.original_name})"
    to_label = f"v{right_version.version_number} ({right_version.original_name})"
    unified_lines = list(
        difflib.unified_diff(
            left_lines,
            right_lines,
            fromfile=from_label,
            tofile=to_label,
            n=ctx_lines,
            lineterm="",
        )
    )

    matcher = difflib.SequenceMatcher(None, left_lines, right_lines, autojunk=False)
    side_by_side: list[dict] = []
    added_lines = 0
    removed_lines = 0
    changed_hunks = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                side_by_side.append(
                    {
                        "kind": "equal",
                        "left_line": i1 + offset + 1,
                        "left_text": left_lines[i1 + offset],
                        "right_line": j1 + offset + 1,
                        "right_text": right_lines[j1 + offset],
                    }
                )
        elif tag == "replace":
            changed_hunks += 1
            left_span = i2 - i1
            right_span = j2 - j1
            removed_lines += left_span
            added_lines += right_span
            max_span = max(left_span, right_span)
            for offset in range(max_span):
                has_l = offset < left_span
                has_r = offset < right_span
                side_by_side.append(
                    {
                        "kind": "replace",
                        "left_line": (i1 + offset + 1) if has_l else None,
                        "left_text": left_lines[i1 + offset] if has_l else "",
                        "right_line": (j1 + offset + 1) if has_r else None,
                        "right_text": right_lines[j1 + offset] if has_r else "",
                    }
                )
        elif tag == "delete":
            changed_hunks += 1
            removed_lines += i2 - i1
            for offset in range(i2 - i1):
                side_by_side.append(
                    {
                        "kind": "delete",
                        "left_line": i1 + offset + 1,
                        "left_text": left_lines[i1 + offset],
                        "right_line": None,
                        "right_text": "",
                    }
                )
        elif tag == "insert":
            changed_hunks += 1
            added_lines += j2 - j1
            for offset in range(j2 - j1):
                side_by_side.append(
                    {
                        "kind": "insert",
                        "left_line": None,
                        "left_text": "",
                        "right_line": j1 + offset + 1,
                        "right_text": right_lines[j1 + offset],
                    }
                )

    return {
        "comparable": True,
        "reason": "",
        "is_identical": added_lines == 0 and removed_lines == 0,
        "truncated": truncated,
        "left": left_meta,
        "right": right_meta,
        "unified_diff": unified_lines,
        "side_by_side": side_by_side,
        "stats": {
            "added_lines": added_lines,
            "removed_lines": removed_lines,
            "changed_hunks": changed_hunks,
        },
    }


__all__ = ["MAX_DIFF_LINES", "diff_material_versions"]
