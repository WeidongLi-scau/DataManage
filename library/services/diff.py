"""Text version diffing across two MaterialVersion instances."""

import difflib

from django.conf import settings
from django.core.exceptions import ValidationError

from .preview import TEXT_PREVIEW_EXTENSIONS, read_bounded_text

MAX_DIFF_BYTES = 2 * 1024 * 1024
MAX_DIFF_LINES = 20_000
MAX_DIFF_MATCHER_LINES = 8_000


def _degraded_diff_response(
    *,
    reason: str,
    left_meta: dict,
    right_meta: dict,
    is_identical: bool = False,
    truncated: bool = False,
) -> dict:
    return {
        "comparable": False,
        "reason": reason,
        "is_identical": is_identical,
        "truncated": truncated,
        "left": left_meta,
        "right": right_meta,
        "unified_diff": [],
        "side_by_side": [],
        "stats": {"added_lines": 0, "removed_lines": 0, "changed_hunks": 0},
    }


def _format_range_unified(start: int, stop: int) -> str:
    beginning = start + 1
    length = stop - start
    if length == 1:
        return f"{beginning}"
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def _group_opcodes(
    opcodes: list[tuple[str, int, int, int, int]],
    n: int = 3,
) -> list[list[tuple[str, int, int, int, int]]]:
    codes = list(opcodes)
    if not codes:
        codes = [("equal", 0, 1, 0, 1)]
    if codes[0][0] == "equal":
        tag, i1, i2, j1, j2 = codes[0]
        codes[0] = (tag, max(i1, i2 - n), i2, max(j1, j2 - n), j2)
    if codes[-1][0] == "equal":
        tag, i1, i2, j1, j2 = codes[-1]
        codes[-1] = (tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n))

    nn = n + n
    groups: list[list[tuple[str, int, int, int, int]]] = []
    group: list[tuple[str, int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in codes:
        if tag == "equal" and i2 - i1 > nn:
            group.append((tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n)))
            groups.append(group)
            group = []
            i1, j1 = max(i1, i2 - n), max(j1, j2 - n)
        group.append((tag, i1, i2, j1, j2))
    if group and not (len(group) == 1 and group[0][0] == "equal"):
        groups.append(group)
    return groups


def _build_unified_diff_from_grouped_opcodes(
    left_lines: list[str],
    right_lines: list[str],
    grouped_opcodes: list[list[tuple[str, int, int, int, int]]],
    *,
    from_label: str,
    to_label: str,
) -> list[str]:
    if not grouped_opcodes:
        return []
    out: list[str] = [f"--- {from_label}", f"+++ {to_label}"]
    for group in grouped_opcodes:
        first, last = group[0], group[-1]
        file1_range = _format_range_unified(first[1], last[2])
        file2_range = _format_range_unified(first[3], last[4])
        out.append(f"@@ -{file1_range} +{file2_range} @@")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in left_lines[i1:i2]:
                    out.append(" " + line)
                continue
            if tag in {"replace", "delete"}:
                for line in left_lines[i1:i2]:
                    out.append("-" + line)
            if tag in {"replace", "insert"}:
                for line in right_lines[j1:j2]:
                    out.append("+" + line)
    return out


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
        encoded = stored.encode("utf-8", errors="ignore")
        truncated = len(encoded) > max_bytes
        if truncated:
            # Slice safely on char boundary
            stored = encoded[:max_bytes].decode("utf-8", errors="ignore")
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

    raw_setting_limit = getattr(settings, "PREVIEW_TEXT_MAX_BYTES", MAX_DIFF_BYTES)
    byte_limit = max(
        1,
        min(
            int(max_bytes if max_bytes is not None else raw_setting_limit),
            int(MAX_DIFF_BYTES),
        ),
    )
    ctx_lines = max(0, min(int(context_lines), 20))

    left_text, left_trunc, left_source = _extract_diff_text(left_version, max_bytes=byte_limit)
    right_text, right_trunc, right_source = _extract_diff_text(right_version, max_bytes=byte_limit)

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
        return _degraded_diff_response(
            reason="两个版本均暂无可对比的文本内容（可能为二进制文件或尚未完成解析）。",
            left_meta=left_meta,
            right_meta=right_meta,
            is_identical=same_hash or left_version.pk == right_version.pk,
            truncated=False,
        )

    if left_trunc or right_trunc:
        return _degraded_diff_response(
            reason=f"版本文本超过单次对比体积上限（{byte_limit // 1024} KB），已跳过在线逐行对比，请下载原件或局部对比。",
            left_meta=left_meta,
            right_meta=right_meta,
            is_identical=left_version.pk == right_version.pk,
            truncated=True,
        )

    left_lines = left_text.splitlines()
    right_lines = right_text.splitlines()
    if len(left_lines) > MAX_DIFF_LINES or len(right_lines) > MAX_DIFF_LINES:
        return _degraded_diff_response(
            reason=f"版本行数超过最大对比限制（最多 {MAX_DIFF_LINES} 行），已降级跳过逐行对比。",
            left_meta=left_meta,
            right_meta=right_meta,
            is_identical=left_version.pk == right_version.pk,
            truncated=True,
        )

    total_left = len(left_lines)
    total_right = len(right_lines)

    prefix = 0
    while prefix < total_left and prefix < total_right and left_lines[prefix] == right_lines[prefix]:
        prefix += 1

    if (
        left_version.pk == right_version.pk
        or (
            prefix == total_left
            and prefix == total_right
            and (not (left_version.sha256 and right_version.sha256) or left_version.sha256 == right_version.sha256)
        )
        or (prefix == total_left and prefix == total_right)
    ):
        rows = [
            {
                "kind": "equal",
                "left_line": idx + 1,
                "left_text": line,
                "right_line": idx + 1,
                "right_text": line,
            }
            for idx, line in enumerate(left_lines)
        ]
        return {
            "comparable": True,
            "reason": "",
            "is_identical": True,
            "truncated": False,
            "left": left_meta,
            "right": right_meta,
            "unified_diff": [],
            "side_by_side": rows,
            "stats": {"added_lines": 0, "removed_lines": 0, "changed_hunks": 0},
        }

    suffix = 0
    while (
        (total_left - suffix > prefix)
        and (total_right - suffix > prefix)
        and left_lines[total_left - 1 - suffix] == right_lines[total_right - 1 - suffix]
    ):
        suffix += 1

    mid_left = left_lines[prefix : total_left - suffix]
    mid_right = right_lines[prefix : total_right - suffix]
    if len(mid_left) > MAX_DIFF_MATCHER_LINES or len(mid_right) > MAX_DIFF_MATCHER_LINES:
        return _degraded_diff_response(
            reason=f"版本间差异窗口超过复杂度预算（最多 {MAX_DIFF_MATCHER_LINES} 差异行），已降级跳过逐行对比。",
            left_meta=left_meta,
            right_meta=right_meta,
            is_identical=False,
            truncated=True,
        )

    from_label = f"v{left_version.version_number} ({left_version.original_name})"
    to_label = f"v{right_version.version_number} ({right_version.original_name})"

    matcher = difflib.SequenceMatcher(None, mid_left, mid_right, autojunk=False)
    if prefix == 0 and suffix == 0:
        opcodes = matcher.get_opcodes()
        grouped_opcodes = list(matcher.get_grouped_opcodes(n=ctx_lines))
    else:
        mid_opcodes = matcher.get_opcodes()
        opcodes: list[tuple[str, int, int, int, int]] = []
        if prefix > 0:
            opcodes.append(("equal", 0, prefix, 0, prefix))
        for tag, i1, i2, j1, j2 in mid_opcodes:
            si1, si2, sj1, sj2 = i1 + prefix, i2 + prefix, j1 + prefix, j2 + prefix
            if tag == "equal" and opcodes and opcodes[-1][0] == "equal":
                prev_tag, pi1, _, pj1, _ = opcodes[-1]
                opcodes[-1] = (prev_tag, pi1, si2, pj1, sj2)
            else:
                opcodes.append((tag, si1, si2, sj1, sj2))
        if suffix > 0:
            left_suf_start = total_left - suffix
            right_suf_start = total_right - suffix
            if opcodes and opcodes[-1][0] == "equal":
                prev_tag, pi1, _, pj1, _ = opcodes[-1]
                opcodes[-1] = (prev_tag, pi1, total_left, pj1, total_right)
            else:
                opcodes.append(("equal", left_suf_start, total_left, right_suf_start, total_right))
        grouped_opcodes = _group_opcodes(opcodes, n=ctx_lines)

    unified_lines = _build_unified_diff_from_grouped_opcodes(
        left_lines,
        right_lines,
        grouped_opcodes,
        from_label=from_label,
        to_label=to_label,
    )

    side_by_side: list[dict] = []
    added_lines = 0
    removed_lines = 0
    changed_hunks = 0
    for tag, i1, i2, j1, j2 in opcodes:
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
        "truncated": False,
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


__all__ = ["MAX_DIFF_BYTES", "MAX_DIFF_LINES", "MAX_DIFF_MATCHER_LINES", "diff_material_versions"]
