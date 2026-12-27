#!/usr/bin/env python3
"""Self-hosted Playwright + axe-core WCAG 2.2 AA accessibility helper.

Designed for TeamInfo opaque-box E2E testing without external CDNs:
- Reads vendored `tests/e2e/vendor/axe.min.js` directly from disk inside Node.
- Passes configuration JSON via `stdin` (avoiding Linux `ARG_MAX` / env limits).
- Injects `axe-core` via `page.evaluate(axeSrc)` (preserving Strict CSP pages).
- Defaults `iframes=False` so sandboxed PDF/preview iframes do not stall scans.
- Exposes a standalone `--smoke` CLI mode (never named `test_*.py`).
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any
import unittest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.e2e.harness import (  # noqa: E402
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    PlaywrightUnavailableError,
    SeedFactory,
    detect_playwright_runtime,
    ensure_e2e_django,
    make_pdf_bytes,
    make_text_bytes,
)
from tests.e2e.playwright_runner import (  # noqa: E402
    AXE_MIN_JS_PATH,
    WAIT_FOR_SETTLED_ANIMATIONS_JS,
    find_chromium_executable,
    run_axe_scan_batch,
)

AXE_VENDOR_DIR = AXE_MIN_JS_PATH.parent
FULL_A11Y_ENV_VAR = "TEAMINFO_E2E_FULL_A11Y"

DEFAULT_WCAG22_AA_TAGS: tuple[str, ...] = (
    "wcag2a",
    "wcag2aa",
    "wcag21a",
    "wcag21aa",
    "wcag22aa",
)
BLOCKING_IMPACTS: frozenset[str] = frozenset({"critical", "serious"})

VIEWPORT_MATRIX: dict[str, tuple[int, int]] = {
    "desktop_xl": (1440, 900),
    "desktop": (1280, 800),
    "mobile": (390, 844),
    "mobile_xs": (320, 640),
}

CANONICAL_PR_VIEWPORTS: tuple[tuple[int, int], ...] = (
    VIEWPORT_MATRIX["desktop"],
    VIEWPORT_MATRIX["mobile_xs"],
)
CANONICAL_FULL_VIEWPORTS: tuple[tuple[int, int], ...] = (
    VIEWPORT_MATRIX["desktop_xl"],
    VIEWPORT_MATRIX["desktop"],
    VIEWPORT_MATRIX["mobile"],
    VIEWPORT_MATRIX["mobile_xs"],
)
CANONICAL_PR_SCHEMES: tuple[str, ...] = ("light", "dark")
CANONICAL_FULL_SCHEMES: tuple[str, ...] = ("light", "dark", "forced-colors")

COLOR_MATRIX: tuple[tuple[str, str], ...] = (
    ("light", "none"),
    ("dark", "none"),
    ("light", "active"),
)

_SCHEME_MAP: dict[str, tuple[str, str]] = {
    "light": ("light", "none"),
    "dark": ("dark", "none"),
    "forced-colors": ("light", "active"),
    "forced_colors": ("light", "active"),
}


def is_full_a11y_enabled() -> bool:
    """Return True when exhaustive 4-viewport x 3-theme full a11y mode is enabled."""
    return os.environ.get(FULL_A11Y_ENV_VAR, "").strip() == "1"


def get_canonical_a11y_profile(*, full_a11y: bool | None = None) -> dict[str, Any]:
    """Return viewport/scheme presets for canonical PR mode vs `--full-a11y` mode."""
    use_full = is_full_a11y_enabled() if full_a11y is None else bool(full_a11y)
    if use_full:
        return {
            "full_a11y": True,
            "viewports": list(CANONICAL_FULL_VIEWPORTS),
            "schemes": list(CANONICAL_FULL_SCHEMES),
            "forced_colors_viewports": list(CANONICAL_FULL_VIEWPORTS),
        }
    return {
        "full_a11y": False,
        "viewports": list(CANONICAL_PR_VIEWPORTS),
        "schemes": list(CANONICAL_PR_SCHEMES),
        "forced_colors_viewports": [VIEWPORT_MATRIX["desktop"], VIEWPORT_MATRIX["mobile_xs"]],
    }


def get_axe_script_path() -> Path:
    """Return the path to vendored `axe.min.js` after verifying it exists."""
    if not AXE_MIN_JS_PATH.is_file():
        raise FileNotFoundError(
            f"Vendored axe-core script not found at {AXE_MIN_JS_PATH}. Ensure tests/e2e/vendor/axe.min.js is present."
        )
    return AXE_MIN_JS_PATH


def build_axe_run_options(
    *,
    tags: Sequence[str] = DEFAULT_WCAG22_AA_TAGS,
    disabled_rules: Sequence[str] = (),
    include: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    iframes: bool = False,
) -> dict[str, Any]:
    """Build JSON-serializable options for `window.axe.run()`."""
    options: dict[str, Any] = {"iframes": bool(iframes)}
    if tags:
        options["runOnly"] = {"type": "tag", "values": list(tags)}
    if disabled_rules:
        options["rules"] = {str(rule_id): {"enabled": False} for rule_id in disabled_rules}
    if include is not None:
        options["include"] = list(include)
    if exclude is not None:
        options["exclude"] = list(exclude)
    return options


def filter_violations(
    violations: Iterable[dict[str, Any]],
    *,
    blocking_impacts: Iterable[str] | None = BLOCKING_IMPACTS,
    ignored_rules: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Filter axe violation objects down to blocking impacts and non-ignored rules.

    Passing ``blocking_impacts=()`` matches no impact levels and returns ``[]``;
    passing ``blocking_impacts=None`` disables impact filtering and returns all
    non-ignored violations.
    """
    allowed_impacts = None if blocking_impacts is None else {str(imp).lower() for imp in blocking_impacts}
    ignored = set(ignored_rules)
    filtered: list[dict[str, Any]] = []
    for item in violations:
        rule_id = str(item.get("id", ""))
        impact = str(item.get("impact") or "").lower()
        if rule_id in ignored:
            continue
        if allowed_impacts is not None and impact not in allowed_impacts:
            continue
        filtered.append(item)
    return filtered


def _truncate_text(value: str, max_len: int = 160) -> str:
    compact = " ".join(value.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


def format_violations(
    violations: Sequence[dict[str, Any]],
    *,
    label: str = "",
) -> str:
    """Format axe violation details into a readable diagnostic string."""
    if not violations:
        return f"[{label}] 0 violations" if label else "0 violations"

    header = (
        f"[{label}] {len(violations)} blocking violation(s):" if label else f"{len(violations)} blocking violation(s):"
    )
    lines = [header]
    for idx, viol in enumerate(violations, start=1):
        rule_id = viol.get("id", "<unknown>")
        impact = viol.get("impact", "unknown")
        help_text = viol.get("help", "")
        help_url = viol.get("helpUrl", "")
        lines.append(f"  {idx}. [{impact}] {rule_id}: {help_text} ({help_url})")
        for node in (viol.get("nodes") or [])[:5]:
            target = ", ".join(str(t) for t in (node.get("target") or []))
            html = _truncate_text(str(node.get("html") or ""), max_len=140)
            summary = _truncate_text(str(node.get("failureSummary") or ""), max_len=180)
            lines.append(f"     - target: {target or '<none>'}")
            if html:
                lines.append(f"       html: {html}")
            if summary:
                lines.append(f"       summary: {summary}")
        extra_nodes = len(viol.get("nodes") or []) - 5
        if extra_nodes > 0:
            lines.append(f"     ... (+{extra_nodes} more node(s))")
    return "\n".join(lines)


def assert_no_a11y_violations(
    report_or_reports: dict[str, Any] | Sequence[dict[str, Any]],
    *,
    blocking_impacts: Iterable[str] | None = BLOCKING_IMPACTS,
    ignored_rules: Iterable[str] = (),
    check_overflow: bool = True,
    allow_empty: bool = False,
    test_case: unittest.TestCase | None = None,
) -> None:
    """Assert zero blocking axe violations, scan errors, and (optionally) horizontal overflow."""
    if isinstance(report_or_reports, dict):
        items: list[dict[str, Any]] = [report_or_reports] if report_or_reports else []
    else:
        seq = list(report_or_reports)
        if seq and "violations" not in seq[0] and "id" in seq[0]:
            items = [{"label": "scan", "violations": seq, "errors": []}]
        else:
            items = seq

    if not items:
        if allow_empty:
            return
        empty_msg = "No accessibility scan reports to validate (empty report list)"
        if test_case is not None:
            raise test_case.failureException(empty_msg)
        raise AssertionError(empty_msg)

    failure_blocks: list[str] = []
    for report in items:
        raw_label = report.get("label") or report.get("route") or "page"
        ctx_label = report.get("contextLabel")
        label_parts = [str(raw_label)]
        if ctx_label:
            label_parts.append(str(ctx_label))
        report_label = " @ ".join(label_parts)

        errors = report.get("errors") or []
        if errors:
            failure_blocks.append(f"[{report_label}] scan errors: {'; '.join(str(e) for e in errors)}")

        if check_overflow:
            overflow = report.get("overflow") or {}
            if overflow.get("hasOverflow"):
                scroll_w = overflow.get("scrollWidth")
                inner_w = overflow.get("innerWidth")
                failure_blocks.append(
                    f"[{report_label}] horizontal overflow detected: "
                    f"scrollWidth={scroll_w} > innerWidth={inner_w} "
                    f"(label={raw_label!r}, contextLabel={ctx_label or 'single'!r})"
                )

        blocking = filter_violations(
            report.get("violations") or [],
            blocking_impacts=blocking_impacts,
            ignored_rules=ignored_rules,
        )
        if blocking:
            failure_blocks.append(format_violations(blocking, label=report_label))

    if failure_blocks:
        message = "\n\n".join(failure_blocks)
        if test_case is not None:
            raise test_case.failureException(message)
        raise AssertionError(message)


_find_chromium_executable = find_chromium_executable


def _normalize_viewport(vp: tuple[int, int] | dict[str, int] | str) -> dict[str, int]:
    if isinstance(vp, str):
        if vp not in VIEWPORT_MATRIX:
            raise ValueError(f"Unknown viewport preset {vp!r}; expected one of {tuple(VIEWPORT_MATRIX)}")
        width, height = VIEWPORT_MATRIX[vp]
        return {"width": width, "height": height}
    if isinstance(vp, dict):
        return {"width": int(vp["width"]), "height": int(vp["height"])}
    width, height = vp
    return {"width": int(width), "height": int(height)}


def _normalize_scheme(scheme: str | tuple[str, str]) -> tuple[str, str]:
    if isinstance(scheme, str):
        key = scheme.strip().lower()
        if key not in _SCHEME_MAP:
            raise ValueError(f"Unknown color scheme {scheme!r}; expected one of {tuple(_SCHEME_MAP)}")
        return _SCHEME_MAP[key]
    color_scheme, forced_colors = scheme
    return str(color_scheme), str(forced_colors)


def _normalize_credentials(
    credentials: tuple[str, str] | dict[str, str] | None,
) -> dict[str, str] | None:
    if credentials is None:
        return None
    if isinstance(credentials, dict):
        return {
            "username": str(credentials["username"]),
            "password": str(credentials.get("password", "")),
        }
    username, password = credentials
    return {"username": str(username), "password": str(password)}


def run_axe_audit_batch(
    *,
    base_url: str,
    routes: Sequence[str | dict[str, Any]],
    contexts: Sequence[dict[str, Any]],
    credentials: tuple[str, str] | dict[str, str] | None = None,
    login_path: str = "/login/",
    bypass_csp: bool = True,
    default_axe_options: dict[str, Any] | None = None,
    check_overflow: bool = True,
    check_external_requests: bool = True,
    use_storage_state: bool = True,
    timeout: float = 300.0,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Run headless Chromium + vendored axe-core across routes and contexts via persistent Playwright.

    Each entry in ``routes`` may be a path string or a dict supporting:
    ``path``, ``label``, ``waitForSelector``, ``actionJs``, ``axeOptions``,
    ``expectedStatus`` (e.g., ``404`` for custom error-page audits), and
    ``allowHttpError`` (bool).
    """
    if not routes:
        raise ValueError("routes must not be empty")
    if not contexts:
        raise ValueError("contexts must not be empty")

    axe_path = get_axe_script_path()
    info = detect_playwright_runtime()
    if not (info["node_bin"] and info["node_playwright_dir"] and info["chromium_available"]):
        msg = (
            f"Chromium Playwright runtime unavailable: node={info['node_bin']}, "
            f"node_pw={info['node_playwright_dir']}, reason={info['reason']}"
        )
        if test_case is not None:
            test_case.skipTest(msg)
        raise PlaywrightUnavailableError(msg)

    normalized_contexts = []
    for ctx in contexts:
        vp = _normalize_viewport(ctx.get("viewport", (1280, 800)))
        norm_ctx: dict[str, Any] = {
            "viewport": vp,
            "colorScheme": ctx.get("colorScheme", "light"),
            "forcedColors": ctx.get("forcedColors", "none"),
        }
        if "hasTouch" in ctx:
            norm_ctx["hasTouch"] = bool(ctx["hasTouch"])
        elif vp["width"] <= 480:
            norm_ctx["hasTouch"] = True
        if ctx.get("reducedMotion"):
            norm_ctx["reducedMotion"] = str(ctx["reducedMotion"])
        if ctx.get("label"):
            norm_ctx["label"] = str(ctx["label"])
        normalized_contexts.append(norm_ctx)

    resolved_axe_opts = build_axe_run_options() if default_axe_options is None else dict(default_axe_options)
    return run_axe_scan_batch(
        base_url=base_url,
        routes=list(routes),
        contexts=normalized_contexts,
        axe_path=axe_path,
        credentials=_normalize_credentials(credentials),
        login_path=login_path,
        bypass_csp=bypass_csp,
        default_axe_options=resolved_axe_opts,
        check_overflow=check_overflow,
        check_external_requests=check_external_requests,
        use_storage_state=use_storage_state,
        timeout=timeout,
        skip_if_unavailable=True,
        test_case=test_case,
    )


def audit_routes_matrix(
    *,
    base_url: str,
    routes: Sequence[str | dict[str, Any]],
    credentials: tuple[str, str] | dict[str, str] | None = None,
    viewports: Sequence[str | tuple[int, int] | dict[str, int]] | None = None,
    schemes: Sequence[str | tuple[str, str]] | None = None,
    bypass_csp: bool = True,
    iframes: bool = False,
    disabled_rules: Sequence[str] = (),
    tags: Sequence[str] = DEFAULT_WCAG22_AA_TAGS,
    check_overflow: bool = True,
    use_storage_state: bool = True,
    timeout: float = 300.0,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Audit routes across a Cartesian matrix of viewports and color/contrast schemes.

    When ``viewports`` or ``schemes`` are omitted, selects the canonical PR matrix
    (``1280x800`` + ``320x640`` x ``light``/``dark``) or the full 4x3 matrix when
    ``TEAMINFO_E2E_FULL_A11Y=1``.
    """
    profile = get_canonical_a11y_profile()
    vp_list: Sequence[str | tuple[int, int] | dict[str, int]] = profile["viewports"] if viewports is None else viewports
    scheme_list: Sequence[str | tuple[str, str]] = profile["schemes"] if schemes is None else schemes

    contexts: list[dict[str, Any]] = []
    for vp in vp_list:
        norm_vp = _normalize_viewport(vp)
        for scheme in scheme_list:
            color_scheme, forced_colors = _normalize_scheme(scheme)
            mode_label = "forced-colors" if forced_colors == "active" else color_scheme
            contexts.append(
                {
                    "viewport": norm_vp,
                    "colorScheme": color_scheme,
                    "forcedColors": forced_colors,
                    "hasTouch": norm_vp["width"] <= 480,
                    "label": f"{norm_vp['width']}x{norm_vp['height']} {mode_label}",
                }
            )

    default_opts = build_axe_run_options(
        tags=tags,
        disabled_rules=disabled_rules,
        iframes=iframes,
    )
    return run_axe_audit_batch(
        base_url=base_url,
        routes=routes,
        contexts=contexts,
        credentials=credentials,
        bypass_csp=bypass_csp,
        default_axe_options=default_opts,
        check_overflow=check_overflow,
        use_storage_state=use_storage_state,
        timeout=timeout,
        test_case=test_case,
    )


def build_canonical_route_inventory(
    *,
    group_id: int | None = None,
    folder_id: int | None = None,
    pub_mat_id: int | None = None,
    md_mat_id: int | None = None,
    batch_id: int | None = None,
    member_id: int | None = None,
    include_member_empty: bool = True,
    include_forced_password: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Build the single authoritative canonical route inventory (~30 unique routes).

    Covers every layout, public/auth role state, modals, and empty/error states
    without duplicating identical scans across suites.
    """
    staff_routes: list[dict[str, Any]] = [
        {"path": "/", "label": "home"},
        {"path": "/?record_type=publication", "label": "home-filtered-pub"},
        {"path": "/?q=no_such_match_xyz_999", "label": "home-empty"},
        {"path": "/workspace/starred/", "label": "workspace-starred"},
        {"path": "/workspace/recent/", "label": "workspace-recent"},
        {"path": "/filters/saved/", "label": "saved-filters"},
        {"path": "/projects/", "label": "projects"},
    ]
    if group_id is not None:
        staff_routes.extend(
            [
                {"path": f"/projects/{group_id}/", "label": "project-detail"},
                {"path": f"/projects/{group_id}/files/", "label": "folder-root"},
            ]
        )
        if folder_id is not None:
            staff_routes.append({"path": f"/projects/{group_id}/files/{folder_id}/", "label": "folder-browse"})
    if pub_mat_id is not None:
        staff_routes.extend(
            [
                {"path": f"/materials/{pub_mat_id}/", "label": "material-detail-pub"},
                {"path": f"/materials/{pub_mat_id}/preview/", "label": "material-preview-pdf"},
                {"path": f"/materials/{pub_mat_id}/edit/", "label": "material-edit"},
            ]
        )
    if md_mat_id is not None:
        staff_routes.extend(
            [
                {"path": f"/materials/{md_mat_id}/", "label": "material-detail-md"},
                {"path": f"/materials/{md_mat_id}/preview/", "label": "material-preview-md"},
            ]
        )
    staff_routes.append({"path": "/upload/", "label": "upload"})
    if batch_id is not None:
        staff_routes.append({"path": f"/batches/{batch_id}/", "label": "batch-detail"})
    staff_routes.extend(
        [
            {"path": "/my/uploads/", "label": "my-uploads"},
            {"path": "/publications/", "label": "publications"},
            {"path": "/publications/import-bib/", "label": "publications-import-bib"},
            {"path": "/manage/collections/", "label": "manage-collections"},
            {"path": "/recycle-bin/", "label": "recycle-bin"},
            {"path": "/system/", "label": "system-status"},
            {"path": "/manage/", "label": "manage-hub"},
            {"path": "/manage/users/", "label": "manage-users"},
        ]
    )
    if member_id is not None:
        staff_routes.append({"path": f"/manage/users/{member_id}/", "label": "manage-user-detail"})
    staff_routes.extend(
        [
            {"path": "/manage/groups/", "label": "manage-groups"},
            {"path": "/manage/categories/", "label": "manage-categories"},
            {"path": "/manage/journals/", "label": "manage-journals"},
            {"path": "/manage/audit/", "label": "manage-audit"},
            {"path": "/account/", "label": "account-settings"},
            {"path": "/account/agent-skill/", "label": "account-agent-skill"},
            {"path": "/guide/", "label": "guide-home"},
            {"path": "/guide/quick-start/", "label": "guide-quick-start"},
        ]
    )

    modals: list[dict[str, Any]] = [
        {
            "path": "/",
            "label": "modal-command-palette",
            "actionJs": (
                "(async () => {"
                "  document.querySelector('.cmd-trigger[data-open-command-palette]')?.click();"
                "  await new Promise((r) => setTimeout(r, 150));"
                "})()"
            ),
        },
        {
            "path": "/",
            "label": "modal-shortcut-help",
            "actionJs": (
                "(async () => {"
                "  document.querySelector('#shortcut-help-dialog')?.showModal();"
                "  await new Promise((r) => setTimeout(r, 150));"
                "})()"
            ),
        },
    ]
    if pub_mat_id is not None:
        modals.append(
            {
                "path": f"/materials/{pub_mat_id}/",
                "label": "modal-delete-material",
                "actionJs": (
                    "(async () => {"
                    "  document.querySelector('[data-open-delete-dialog]')?.click();"
                    "  await new Promise((r) => setTimeout(r, 150));"
                    "})()"
                ),
            }
        )
    if group_id is not None:
        modals.append(
            {
                "path": f"/projects/{group_id}/files/",
                "label": "modal-new-folder",
                "actionJs": (
                    "(async () => {"
                    "  document.querySelector('[data-modal-open=\"new-folder-dialog\"]')?.click();"
                    "  await new Promise((r) => setTimeout(r, 150));"
                    "})()"
                ),
            }
        )

    forced_colors_routes: list[dict[str, Any]] = [
        {"path": "/?record_type=publication", "label": "fc-home-chips"},
        {"path": "/upload/", "label": "fc-upload"},
        {"path": "/publications/", "label": "fc-publications"},
        {"path": "/recycle-bin/", "label": "fc-recycle-bin"},
        {"path": "/manage/users/", "label": "fc-manage-users"},
        {"path": "/manage/audit/", "label": "fc-manage-audit"},
        {"path": "/system/", "label": "fc-system"},
        {"path": "/account/", "label": "fc-account"},
    ]
    if group_id is not None and folder_id is not None:
        forced_colors_routes.append({"path": f"/projects/{group_id}/files/{folder_id}/", "label": "fc-folder"})
    if pub_mat_id is not None:
        forced_colors_routes.append(
            {
                "path": f"/materials/{pub_mat_id}/",
                "label": "fc-detail-dialog",
                "actionJs": "document.querySelector('[data-open-delete-dialog]')?.click();",
            }
        )

    inventory: dict[str, list[dict[str, Any]]] = {
        "anonymous": [{"path": "/login/", "label": "login"}],
        "not_found": [{"path": "/nonexistent-a11y-404/", "label": "404-not-found", "expectedStatus": 404}],
        "staff": staff_routes,
        "modals": modals,
        "mobile_expanded": [
            {
                "path": "/",
                "label": "home-mobile-filters-expanded",
                "actionJs": "document.querySelector('.search-filters-summary')?.click();",
            }
        ],
        "forced_colors_representative": forced_colors_routes,
    }
    if include_member_empty:
        inventory["member_empty"] = [
            {"path": "/", "label": "home-empty-presets"},
            {"path": "/?sort=created_at", "label": "home-sort-only"},
            {"path": "/projects/", "label": "projects-empty"},
            {"path": "/workspace/starred/", "label": "starred-empty"},
        ]
    if include_forced_password:
        inventory["forced_password"] = [{"path": "/password/change/", "label": "password-change"}]
    return inventory


def run_canonical_a11y_audit(
    *,
    base_url: str,
    staff_credentials: tuple[str, str] | dict[str, str],
    not_found_base_url: str | None = None,
    member_credentials: tuple[str, str] | dict[str, str] | None = None,
    forced_pw_credentials: tuple[str, str] | dict[str, str] | None = None,
    inventory: dict[str, list[dict[str, Any]]] | None = None,
    route_ids: dict[str, int | None] | None = None,
    full_a11y: bool | None = None,
    bypass_csp: bool = False,
    timeout: float = 300.0,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Run the authoritative canonical route inventory in PR mode or `--full-a11y` mode."""
    profile = get_canonical_a11y_profile(full_a11y=full_a11y)
    use_full = bool(profile["full_a11y"])
    inv = inventory or build_canonical_route_inventory(
        **(route_ids or {}),
        include_member_empty=member_credentials is not None,
        include_forced_password=forced_pw_credentials is not None,
    )

    viewports = profile["viewports"]
    schemes = profile["schemes"]
    reports: list[dict[str, Any]] = []

    if inv.get("anonymous"):
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["anonymous"],
                viewports=viewports,
                schemes=CANONICAL_FULL_SCHEMES if use_full else ("light", "dark", "forced-colors"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if inv.get("not_found"):
        reports.extend(
            audit_routes_matrix(
                base_url=not_found_base_url or base_url,
                routes=inv["not_found"],
                viewports=viewports,
                schemes=CANONICAL_FULL_SCHEMES if use_full else ("light", "dark", "forced-colors"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if inv.get("staff"):
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["staff"],
                credentials=staff_credentials,
                viewports=viewports,
                schemes=schemes,
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if inv.get("modals"):
        modal_vps = viewports if use_full else [VIEWPORT_MATRIX["desktop"], VIEWPORT_MATRIX["mobile_xs"]]
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["modals"],
                credentials=staff_credentials,
                viewports=modal_vps,
                schemes=("light", "dark"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if inv.get("mobile_expanded"):
        mob_vps = (
            [VIEWPORT_MATRIX["mobile"], VIEWPORT_MATRIX["mobile_xs"]] if use_full else [VIEWPORT_MATRIX["mobile_xs"]]
        )
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["mobile_expanded"],
                credentials=staff_credentials,
                viewports=mob_vps,
                schemes=("light", "dark"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if not use_full and inv.get("forced_colors_representative"):
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["forced_colors_representative"],
                credentials=staff_credentials,
                viewports=[VIEWPORT_MATRIX["desktop"], VIEWPORT_MATRIX["mobile_xs"]],
                schemes=["forced-colors"],
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if member_credentials is not None and inv.get("member_empty"):
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["member_empty"],
                credentials=member_credentials,
                viewports=viewports if use_full else [VIEWPORT_MATRIX["desktop"], VIEWPORT_MATRIX["mobile_xs"]],
                schemes=("light", "dark"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    if forced_pw_credentials is not None and inv.get("forced_password"):
        reports.extend(
            audit_routes_matrix(
                base_url=base_url,
                routes=inv["forced_password"],
                credentials=forced_pw_credentials,
                viewports=viewports,
                schemes=("light", "dark"),
                bypass_csp=bypass_csp,
                timeout=timeout,
                test_case=test_case,
            )
        )

    return reports


def wait_for_animations_sync(page: Any) -> None:
    """Wait for finite CSS transitions/animations to settle on a Python Playwright `Page`."""
    page.evaluate(WAIT_FOR_SETTLED_ANIMATIONS_JS)


def inject_axe_sync(page: Any, *, axe_path: Path | None = None) -> None:
    """Inject vendored `axe.min.js` into a Python Playwright `Page` via `page.evaluate`."""
    resolved = axe_path or get_axe_script_path()
    axe_src = resolved.read_text(encoding="utf-8")
    page.evaluate(axe_src)


def run_axe_sync(
    page: Any,
    *,
    tags: Sequence[str] = DEFAULT_WCAG22_AA_TAGS,
    disabled_rules: Sequence[str] = (),
    include: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    iframes: bool = False,
    auto_inject: bool = True,
) -> dict[str, Any]:
    """Run `window.axe.run()` inside a Python Playwright `Page` and return a normalized report."""
    if auto_inject:
        inject_axe_sync(page)
    raw_opts = build_axe_run_options(
        tags=tags,
        disabled_rules=disabled_rules,
        include=include,
        exclude=exclude,
        iframes=iframes,
    )
    inc = raw_opts.pop("include", None)
    exc = raw_opts.pop("exclude", None)
    ctx_arg: dict[str, Any] | None = None
    if inc or exc:
        ctx_arg = {}
        if inc:
            ctx_arg["include"] = inc
        if exc:
            ctx_arg["exclude"] = exc

    report = page.evaluate(
        """async ({ ctxArg, optsArg }) => {
            const settleAnimations = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
            await settleAnimations();
            const target = ctxArg || document;
            const r = await window.axe.run(target, optsArg);
            return {
                axeVersion: (r.testEngine && r.testEngine.version) || window.axe.version || "",
                violations: r.violations || [],
                passesCount: (r.passes || []).length,
                incompleteCount: (r.incomplete || []).length,
            };
        }""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS),
        {"ctxArg": ctx_arg, "optsArg": raw_opts},
    )
    report["url"] = page.url
    report["errors"] = []
    return report


_SMOKE_STRICT_CSP = "default-src 'self'; script-src 'self' 'nonce-smoke'; style-src 'self';"

_SMOKE_PAGES: dict[str, bytes] = {
    "/broken-stylesheets": (
        b'<!doctype html><html lang="en"><head><title>Missing styles</title>'
        b'<link rel="stylesheet" href="/static/library/css/app.0123456789ab.css?private=query">'
        b'<link rel="stylesheet" href="/static/library/css/blocked.css">'
        b'<link rel="stylesheet" href="/private/synthetic.css">'
        b"</head><body><main><h1>Missing styles</h1></main></body></html>"
    ),
    "/ok": (
        b'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        b"<title>Strict CSP Smoke OK</title></head>"
        b'<body><header><nav aria-label="Primary"><a href="/ok" aria-current="page">Home</a></nav></header>'
        b'<main id="main-content"><h1>Accessible Strict CSP Page</h1>'
        b'<form><label for="q">Search</label><input id="q" name="q" type="text">'
        b'<button type="submit">Submit</button></form></main></body></html>'
    ),
    "/bad": (
        b"<!doctype html><html><head><meta charset='utf-8'></head>"
        b'<body><main><img src="/ok"><button type="button"></button></main></body></html>'
    ),
    "/overflow": (
        b'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        b"<title>Overflow Smoke</title></head>"
        b'<body><main id="main-content"><h1>Overflow Check</h1>'
        b'<svg width="360" height="10" role="img" aria-label="Wide graphic"></svg>'
        b"</main></body></html>"
    ),
}


class _SmokeCspHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/private/synthetic.css":
            # End the connection without an HTTP response.
            self.close_connection = True
            return
        if self.path.startswith("/static/library/css/app."):
            # Unlike a nosniff HTML error page, CSS exposes the HTTP status to Chromium.
            self.send_response(404)
            self.send_header("Content-Type", "text/css")
            self.end_headers()
            return
        body = _SMOKE_PAGES.get(self.path)
        if body is None:
            not_found_body = (
                b'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                b"<title>404 Not Found</title></head>"
                b'<body><main id="main-content"><h1>404 Not Found</h1></main></body></html>'
            )
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", _SMOKE_STRICT_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(not_found_body)))
            self.end_headers()
            self.wfile.write(not_found_body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", _SMOKE_STRICT_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _run_smoke() -> int:
    print("=== TeamInfo Self-Hosted axe-core Stage 1 Smoke Check ===")

    axe_path = get_axe_script_path()
    print(f"[1/3] Vendored axe-core found: {axe_path} ({axe_path.stat().st_size} bytes)")

    # Verify empty-input and falsy-parameter guards
    if filter_violations([{"id": "x", "impact": "critical"}], blocking_impacts=()) != []:
        raise AssertionError("Expected blocking_impacts=() to filter out all violations")
    if len(filter_violations([{"id": "x", "impact": "minor"}], blocking_impacts=None)) != 1:
        raise AssertionError("Expected blocking_impacts=None to return all violations")
    try:
        assert_no_a11y_violations([])
    except AssertionError:
        pass
    else:
        raise AssertionError("Expected assert_no_a11y_violations([]) to raise AssertionError")
    assert_no_a11y_violations([], allow_empty=True)

    # 2. Inline Strict CSP synthetic server checks (bypass_csp=False via page.evaluate)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SmokeCspHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        smoke_base = f"http://127.0.0.1:{port}"
        try:
            run_axe_audit_batch(
                base_url=smoke_base,
                routes=[],
                contexts=[{"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none"}],
            )
        except ValueError:
            pass
        else:
            raise AssertionError("Expected run_axe_audit_batch(routes=[]) to raise ValueError")

        csp_reports = run_axe_audit_batch(
            base_url=smoke_base,
            routes=[
                {"path": "/broken-stylesheets", "label": "synthetic-stylesheets"},
                {"path": "/ok", "label": "synthetic-ok"},
                {"path": "/bad", "label": "synthetic-bad"},
                {"path": "/missing-404", "label": "synthetic-404-unexpected"},
                {"path": "/missing-404", "label": "synthetic-404-expected", "expectedStatus": 404},
            ],
            contexts=[{"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none", "label": "smoke-csp"}],
            bypass_csp=False,
        )
        css_report, ok_report, bad_report, unexp_404_report, exp_404_report = csp_reports
        errors = css_report["errors"]
        failed = r"stylesheet: request failed \(net::ERR_[A-Z0-9_]{1,64}\) "
        if (
            css_report["httpStatus"] != 200
            or len(errors) != 3
            or "stylesheet: HTTP 404 /static/library/css/app.0123456789ab.css" not in errors
            or not any(re.fullmatch(failed + r"\[redacted\]", error) for error in errors)
            or not any(
                error == "stylesheet: HTTP 404 /static/library/css/blocked.css"
                or re.fullmatch(failed + r"/static/library/css/blocked\.css", error)
                for error in errors
            )
        ):
            raise AssertionError(f"Expected three sanitized stylesheet diagnostics, got {errors!r}")
        print("      Same-origin stylesheet diagnostics verified for HTTP 404, nosniff and a dropped connection")
        if ok_report["axeVersion"] != "4.14.1":
            raise AssertionError(f"Expected axe-core 4.14.1, got {ok_report['axeVersion']!r}")
        if ok_report.get("httpStatus") != 200 or exp_404_report.get("httpStatus") != 404:
            raise AssertionError(
                f"Unexpected httpStatus fields: {ok_report.get('httpStatus')}, {exp_404_report.get('httpStatus')}"
            )
        assert_no_a11y_violations(ok_report)
        assert_no_a11y_violations(exp_404_report)
        print(
            f"[2/3] Strict CSP compliant fixture passed: axe={ok_report['axeVersion']}, "
            f"passes={ok_report['passesCount']}, blocking_violations=0"
        )

        caught_failure = False
        try:
            assert_no_a11y_violations(bad_report)
        except AssertionError as exc:
            caught_failure = True
            rule_ids = [v["id"] for v in filter_violations(bad_report["violations"])]
            print(
                f"      Broken fixture caught as expected: rules={rule_ids}\n"
                f"      Sample diagnostic: {str(exc).splitlines()[0]}"
            )
        if not caught_failure:
            raise AssertionError("Expected assert_no_a11y_violations() to raise on synthetic broken fixture")

        try:
            assert_no_a11y_violations(unexp_404_report)
        except AssertionError:
            pass
        else:
            raise AssertionError("Expected assert_no_a11y_violations() to fail on unexpected HTTP 404")

        overflow_reports = run_axe_audit_batch(
            base_url=smoke_base,
            routes=[{"path": "/overflow", "label": "synthetic-overflow"}],
            contexts=[{"viewport": (320, 640), "colorScheme": "light", "forcedColors": "none", "label": "320x640"}],
            bypass_csp=False,
            default_axe_options={},
        )
        try:
            assert_no_a11y_violations(overflow_reports)
        except AssertionError:
            pass
        else:
            raise AssertionError("Expected assert_no_a11y_violations() to fail on horizontal overflow at 320x640")
        assert_no_a11y_violations(overflow_reports, check_overflow=False)
        print(
            "      Guards verified: overflow assertion, empty routes/reports, HTTP >=400/expectedStatus=404, falsy options"
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 3. Live isolated TeamInfo server scan across matrix presets
    ensure_e2e_django()
    server = LiveE2EServer(isolated=True).start()
    try:
        staff = SeedFactory.create_user(
            "axe_smoke_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        group = SeedFactory.create_group(
            "Axe Smoke Group",
            members=[staff],
            managers=[staff],
            with_default_folder=True,
            created_by=staff,
        )
        journal = SeedFactory.create_journal("IEEE Robotics Letters", abbreviation="RA-L")
        SeedFactory.create_material_with_version(
            title="Smoke Baseline Sample",
            description="Sample material for axe-core Stage 1 smoke scan.",
            uploaded_by=staff,
            groups=[group],
            file_name="smoke_doc.txt",
            file_bytes=make_text_bytes("Smoke test content for TeamInfo."),
        )
        SeedFactory.create_material_with_version(
            title="Smoke Publication Paper",
            description="Sample publication for axe-core Stage 1 smoke scan.",
            uploaded_by=staff,
            groups=[group],
            record_type="publication",
            file_name="smoke_pub.pdf",
            file_bytes=make_pdf_bytes("Smoke publication PDF"),
            pub_kwargs={
                "authors": "Zhang, Ming",
                "journal": journal,
                "journal_name": journal.name,
                "publication_year": 2026,
                "doi": "10.1109/LRA.2026.000001",
            },
        )

        profile = get_canonical_a11y_profile()
        smoke_viewports = profile["viewports"]
        smoke_schemes = ["light", "dark", "forced-colors"]
        anon_reports = audit_routes_matrix(
            base_url=server.base_url,
            routes=["/login/"],
            viewports=smoke_viewports,
            schemes=smoke_schemes,
        )
        auth_reports = audit_routes_matrix(
            base_url=server.base_url,
            routes=["/", "/projects/", "/publications/"],
            credentials=(staff.username, DEFAULT_E2E_PASSWORD),
            viewports=smoke_viewports,
            schemes=smoke_schemes,
        )
        all_reports = anon_reports + auth_reports

        print("[3/3] Live TeamInfo isolated server baseline summary (informational in Stage 1):")
        for rep in all_reports:
            if rep["errors"]:
                raise AssertionError(f"Runtime scan error on {rep['route']} ({rep['contextLabel']}): {rep['errors']}")
            blocking = filter_violations(rep["violations"])
            rule_summary = ", ".join(f"{v['id']}({v['impact']})" for v in blocking) or "none"
            overflow = rep.get("overflow") or {}
            print(
                f"      {rep['route']:16s} | {rep['contextLabel']:22s} | "
                f"passes={rep['passesCount']:2d} incomplete={rep['incompleteCount']:2d} | "
                f"overflow={overflow.get('hasOverflow')} | blocking=[{rule_summary}]"
            )
    finally:
        server.stop()

    print("=== Smoke Check Complete (Stage 1 infrastructure verified) ===")
    return 0


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Self-hosted axe-core helper for TeamInfo E2E tests.")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run Stage 1 end-to-end verification against strict CSP fixtures and a live isolated TeamInfo server.",
    )
    parser.add_argument(
        "--full-a11y",
        action="store_true",
        help="Enable exhaustive 4-viewport x 3-theme matrix (sets TEAMINFO_E2E_FULL_A11Y=1).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if args.full_a11y:
        os.environ[FULL_A11Y_ENV_VAR] = "1"
    if args.smoke:
        return _run_smoke()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
