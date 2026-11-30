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
import json
from pathlib import Path
import subprocess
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

AXE_VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
AXE_MIN_JS_PATH = AXE_VENDOR_DIR / "axe.min.js"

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

WAIT_FOR_SETTLED_ANIMATIONS_JS = r"""async () => {
  const waitFrame = () =>
    new Promise((resolve) =>
      typeof requestAnimationFrame === "function"
        ? requestAnimationFrame(() => resolve())
        : setTimeout(resolve, 16)
    );
  await waitFrame();
  await waitFrame();
  if (typeof document.getAnimations === "function") {
    const running = document
      .getAnimations({ subtree: true })
      .filter((anim) => {
        if (anim.playState !== "running" && anim.playState !== "pending") return false;
        const timing =
          anim.effect && typeof anim.effect.getComputedTiming === "function"
            ? anim.effect.getComputedTiming()
            : null;
        return !timing || timing.iterations !== Infinity;
      });
    if (running.length > 0) {
      await Promise.race([
        Promise.allSettled(running.map((anim) => anim.finished)),
        new Promise((resolve) => setTimeout(resolve, 1000)),
      ]);
      await waitFrame();
    }
  }
}"""

_NODE_AXE_RUNNER_JS = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const { chromium } = require(payload.nodePlaywrightDir);

function isLaunchError(err) {
  const msg = String(err && (err.message || err));
  return (
    msg.includes("Executable doesn't exist") ||
    msg.includes("Failed to launch") ||
    msg.includes("ENOENT") ||
    msg.includes("spawn ")
  );
}

async function launchChromium() {
  try {
    return await chromium.launch({ headless: true });
  } catch (err) {
    if (payload.executablePath) {
      try {
        return await chromium.launch({ headless: true, executablePath: payload.executablePath });
      } catch (err2) {
        if (isLaunchError(err2)) return { unavailableReason: String(err2.message || err2) };
        throw err2;
      }
    }
    if (isLaunchError(err)) return { unavailableReason: String(err.message || err) };
    throw err;
  }
}

function isAllowedOrigin(urlStr, baseOrigin) {
  if (!urlStr) return true;
  if (urlStr.startsWith("data:") || urlStr.startsWith("blob:") || urlStr === "about:blank") {
    return true;
  }
  try {
    const parsed = new URL(urlStr);
    if (parsed.origin === baseOrigin) return true;
    const host = parsed.hostname;
    return host === "127.0.0.1" || host === "localhost";
  } catch (_) {
    return false;
  }
}

function splitAxeArgs(rawOpts) {
  const opts = Object.assign({}, rawOpts || {});
  const include = opts.include || null;
  const exclude = opts.exclude || null;
  delete opts.include;
  delete opts.exclude;
  let context = null;
  if (include || exclude) {
    context = {};
    if (include) context.include = include;
    if (exclude) context.exclude = exclude;
  }
  return { context, options: opts };
}

(async () => {
  const axeSrc = fs.readFileSync(payload.axePath, "utf8");
  const baseUrl = payload.baseUrl;
  const baseOrigin = new URL(baseUrl).origin;

  const launched = await launchChromium();
  if (launched && launched.unavailableReason) {
    process.stdout.write(JSON.stringify({ status: "unavailable", reason: launched.unavailableReason }));
    return;
  }

  const browser = launched;
  const results = [];
  try {
    for (const ctxSpec of payload.contexts || []) {
      const vp = ctxSpec.viewport || { width: 1280, height: 800 };
      const ctxOpts = {
        viewport: { width: vp.width, height: vp.height },
        colorScheme: ctxSpec.colorScheme || "light",
        forcedColors: ctxSpec.forcedColors || "none",
        bypassCSP: payload.bypassCsp !== false,
      };
      if (typeof ctxSpec.hasTouch === "boolean") ctxOpts.hasTouch = ctxSpec.hasTouch;
      if (ctxSpec.reducedMotion) ctxOpts.reducedMotion = ctxSpec.reducedMotion;

      const ctx = await browser.newContext(ctxOpts);
      const page = await ctx.newPage();

      let currentErrors = [];
      let externalRequests = [];
      page.on("pageerror", (err) => {
        currentErrors.push(`pageerror: ${err && (err.message || String(err))}`);
      });
      page.on("request", (req) => {
        if (!isAllowedOrigin(req.url(), baseOrigin)) {
          externalRequests.push(req.url());
        }
      });

      try {
        if (payload.credentials && payload.credentials.username) {
          const loginUrl = new URL(payload.loginPath || "/login/", baseUrl).toString();
          await page.goto(loginUrl, { waitUntil: "networkidle" });
          await page.fill('input[name="username"]', payload.credentials.username);
          await page.fill('input[name="password"]', payload.credentials.password || "");
          await Promise.all([
            page.waitForNavigation({ waitUntil: "networkidle" }),
            page.click('button[type="submit"]'),
          ]);
        }

        for (const routeSpec of payload.routes || []) {
          currentErrors = [];
          externalRequests = [];
          const routePath = typeof routeSpec === "string" ? routeSpec : routeSpec.path;
          const label = (typeof routeSpec === "object" && routeSpec.label) || routePath;
          const targetUrl = new URL(routePath, baseUrl).toString();

          let axeResult = null;
          let overflow = null;
          let finalUrl = targetUrl;
          let httpStatus = null;

          try {
            const resp = await page.goto(targetUrl, { waitUntil: "networkidle" });
            httpStatus = resp ? resp.status() : null;
            const expectedStatus =
              typeof routeSpec === "object" && routeSpec.expectedStatus != null
                ? Number(routeSpec.expectedStatus)
                : null;
            const allowHttpError =
              typeof routeSpec === "object" && Boolean(routeSpec.allowHttpError);
            const statusOk =
              httpStatus !== null &&
              (expectedStatus !== null
                ? httpStatus === expectedStatus
                : httpStatus < 400 || allowHttpError);
            if (!statusOk) {
              currentErrors.push(
                expectedStatus !== null
                  ? `httpError: expected HTTP status ${expectedStatus} but got ${httpStatus} for ${targetUrl}`
                  : `httpError: unexpected HTTP status ${httpStatus} for ${targetUrl}`
              );
            }
            if (typeof routeSpec === "object" && routeSpec.waitForSelector) {
              await page.waitForSelector(routeSpec.waitForSelector, { state: "visible", timeout: 10000 });
            }
            if (typeof routeSpec === "object" && routeSpec.actionJs) {
              await page.evaluate(routeSpec.actionJs);
            }
            // Wait for CSS transitions/animations (e.g. <dialog> open fade-in or theme
            // toggles) to settle so axe-core never measures mid-transition contrast colors.
            await page.evaluate(__WAIT_FOR_SETTLED_ANIMATIONS_JS__);

            finalUrl = page.url();
            const mergedOpts = Object.assign(
              {},
              payload.defaultAxeOptions || {},
              (typeof routeSpec === "object" && routeSpec.axeOptions) || {}
            );
            const { context, options } = splitAxeArgs(mergedOpts);

            await page.evaluate(axeSrc);
            axeResult = await page.evaluate(
              async ({ ctxArg, optsArg }) => {
                if (!window.axe || typeof window.axe.run !== "function") {
                  throw new Error("window.axe.run unavailable after evaluation");
                }
                const target = ctxArg || document;
                const report = await window.axe.run(target, optsArg);
                return {
                  axeVersion: (report.testEngine && report.testEngine.version) || window.axe.version || "",
                  violations: report.violations || [],
                  passesCount: (report.passes || []).length,
                  incompleteCount: (report.incomplete || []).length,
                };
              },
              { ctxArg: context, optsArg: options }
            );

            if (payload.checkOverflow !== false) {
              overflow = await page.evaluate(() => ({
                scrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
                hasOverflow: document.documentElement.scrollWidth > window.innerWidth,
              }));
            }
          } catch (routeErr) {
            currentErrors.push(`routeError: ${routeErr && (routeErr.stack || routeErr.message || String(routeErr))}`);
          }

          if (payload.checkExternalRequests !== false && externalRequests.length > 0) {
            currentErrors.push(`externalRequests: ${externalRequests.join(", ")}`);
          }

          results.push({
            label,
            route: routePath,
            url: finalUrl,
            httpStatus,
            contextLabel: ctxSpec.label || `${ctxOpts.viewport.width}x${ctxOpts.viewport.height}-${ctxOpts.colorScheme}-${ctxOpts.forcedColors}`,
            viewport: [ctxOpts.viewport.width, ctxOpts.viewport.height],
            colorScheme: ctxOpts.colorScheme,
            forcedColors: ctxOpts.forcedColors,
            axeVersion: (axeResult && axeResult.axeVersion) || "",
            violations: (axeResult && axeResult.violations) || [],
            passesCount: (axeResult && axeResult.passesCount) || 0,
            incompleteCount: (axeResult && axeResult.incompleteCount) || 0,
            overflow,
            externalRequests,
            errors: currentErrors,
          });
        }
      } finally {
        await ctx.close().catch(() => {});
      }
    }
    process.stdout.write(JSON.stringify({ status: "ok", data: results }));
  } catch (err) {
    process.stdout.write(
      JSON.stringify({
        status: "failed",
        error: String(err && (err.stack || err.message || err)),
      })
    );
    process.exitCode = 1;
  } finally {
    await browser.close().catch(() => {});
  }
})();
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)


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


def _find_chromium_executable(info: dict[str, Any]) -> str | None:
    cache_dir = Path(info["ms_playwright_cache"])
    if cache_dir.exists():
        for pattern in (
            "chromium-*/chrome-linux64/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        ):
            matches = sorted(cache_dir.glob(pattern))
            if matches and matches[0].is_file():
                return str(matches[0])
    return info.get("system_chromium")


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
    timeout: float = 300.0,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Run headless Chromium + vendored axe-core across routes and contexts via Node Playwright.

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

    payload = {
        "axePath": str(axe_path),
        "nodePlaywrightDir": info["node_playwright_dir"],
        "executablePath": _find_chromium_executable(info),
        "baseUrl": base_url,
        "loginPath": login_path,
        "credentials": _normalize_credentials(credentials),
        "bypassCsp": bool(bypass_csp),
        "defaultAxeOptions": build_axe_run_options() if default_axe_options is None else dict(default_axe_options),
        "checkOverflow": bool(check_overflow),
        "checkExternalRequests": bool(check_external_requests),
        "contexts": normalized_contexts,
        "routes": list(routes),
    }

    proc = subprocess.run(
        [info["node_bin"], "-e", _NODE_AXE_RUNNER_JS],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    stdout = proc.stdout.strip()
    if not stdout:
        msg = f"Node Playwright axe runner produced no output (rc={proc.returncode}): stderr={proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    try:
        result = json.loads(stdout.splitlines()[-1])
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON from Node Playwright axe runner (rc={proc.returncode}): {exc}\nstdout={stdout}\nstderr={proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg) from exc

    if result.get("status") == "unavailable":
        reason = f"Chromium failed to launch: {result.get('reason')}"
        if test_case is not None:
            test_case.skipTest(reason)
        raise PlaywrightUnavailableError(reason)

    if result.get("status") != "ok" or proc.returncode != 0:
        msg = f"Chromium axe audit failed: {result.get('error') or proc.stderr}"
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    return list(result.get("data") or [])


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
    timeout: float = 300.0,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Audit routes across a Cartesian matrix of viewports and color/contrast schemes.

    Route entries support the same dict keys as ``run_axe_audit_batch``
    (including ``expectedStatus`` and ``allowHttpError``).
    """
    vp_list: Sequence[str | tuple[int, int] | dict[str, int]] = (
        list(VIEWPORT_MATRIX.values()) if viewports is None else viewports
    )
    scheme_list: Sequence[str | tuple[str, str]] = list(COLOR_MATRIX) if schemes is None else schemes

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
        timeout=timeout,
        test_case=test_case,
    )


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
                {"path": "/ok", "label": "synthetic-ok"},
                {"path": "/bad", "label": "synthetic-bad"},
                {"path": "/missing-404", "label": "synthetic-404-unexpected"},
                {"path": "/missing-404", "label": "synthetic-404-expected", "expectedStatus": 404},
            ],
            contexts=[{"viewport": (1280, 800), "colorScheme": "light", "forcedColors": "none", "label": "smoke-csp"}],
            bypass_csp=False,
        )
        ok_report, bad_report, unexp_404_report, exp_404_report = csp_reports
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

        anon_reports = audit_routes_matrix(
            base_url=server.base_url,
            routes=["/login/"],
            viewports=[(1440, 900), (1280, 800), (390, 844)],
            schemes=["light", "dark", "forced-colors"],
        )
        auth_reports = audit_routes_matrix(
            base_url=server.base_url,
            routes=["/", "/projects/", "/publications/"],
            credentials=(staff.username, DEFAULT_E2E_PASSWORD),
            viewports=[(1440, 900), (1280, 800), (390, 844)],
            schemes=["light", "dark", "forced-colors"],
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if args.smoke:
        return _run_smoke()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
