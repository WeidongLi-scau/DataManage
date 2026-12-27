"""Unified persistent Node/Chromium Playwright runner and `storageState` cache.

Provides a single long-lived Node + Chromium browser process per Python worker
process, using isolated `browser.newContext()` instances per scenario/context
and strict `(base_url, username)` `storageState` caching (with explicit opt-out
for auth-mutating flows).
"""

from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Sequence
import importlib.util
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
from typing import Any
import unittest
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
AXE_MIN_JS_PATH = Path(__file__).resolve().parent / "vendor" / "axe.min.js"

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


class PlaywrightUnavailableError(RuntimeError):
    """Raised when Playwright package or headless Chromium binary is unavailable."""


def _resolve_playwright_cache_dir() -> Path:
    env_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_path and env_path != "0":
        return Path(env_path)
    return Path.home() / ".cache" / "ms-playwright"


def detect_playwright_runtime() -> dict[str, Any]:
    """Probe Python Playwright, Node Playwright, and Chromium executable availability."""
    py_playwright = importlib.util.find_spec("playwright") is not None
    system_chromium = None
    for candidate in ("chromium", "chromium-browser", "google-chrome", "google-chrome-beta"):
        found = shutil.which(candidate)
        if found:
            system_chromium = found
            break

    node_bin = shutil.which("node")
    node_playwright_dir = None
    for candidate_dir in (
        REPO_ROOT / "node_modules" / "playwright",
        Path("/tmp/teaminfo-ui-tools/node_modules/playwright"),
    ):
        if candidate_dir.exists():
            node_playwright_dir = str(candidate_dir)
            break

    cache_dir = _resolve_playwright_cache_dir()
    cached_browsers: list[str] = []
    if cache_dir.exists():
        for entry in cache_dir.iterdir():
            if (
                entry.is_dir()
                and not entry.name.startswith(".")
                and entry.name.lower().startswith(("chromium", "chrome"))
            ):
                cached_browsers.append(entry.name)

    chromium_available = bool(system_chromium or cached_browsers)
    python_ready = bool(py_playwright and chromium_available)

    reason_parts = []
    if not py_playwright:
        reason_parts.append("Python 'playwright' package is not installed in .venv")
    if not chromium_available:
        reason_parts.append(f"No Chromium browser binary in PATH or {cache_dir}")

    return {
        "python_playwright": py_playwright,
        "system_chromium": system_chromium,
        "node_bin": node_bin,
        "node_playwright_dir": node_playwright_dir,
        "ms_playwright_cache": str(cache_dir),
        "cached_browsers": cached_browsers,
        "chromium_available": chromium_available,
        "python_ready": python_ready,
        "reason": "; ".join(reason_parts) if reason_parts else "ready",
    }


def find_chromium_executable(info: dict[str, Any]) -> str | None:
    """Return the first cached or system Chromium executable path."""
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


def normalize_base_url(base_url: str) -> str:
    """Normalize a server base URL for cache keying."""
    return str(base_url).strip().rstrip("/")


_PERSISTENT_WORKER_JS = r"""
const fs = require("fs");
const readline = require("readline");

// Redirect console.* to stderr so stdout carries strictly NDJSON protocol frames.
const writeStderr = (...args) => {
  try {
    process.stderr.write(args.map((a) => (typeof a === "string" ? a : JSON.stringify(a))).join(" ") + "\n");
  } catch (_) {}
};
console.log = writeStderr;
console.info = writeStderr;
console.warn = writeStderr;
console.error = writeStderr;

const initCfg = JSON.parse(process.env.TEAMINFO_PW_WORKER_CONFIG || "{}");
const { chromium } = require(initCfg.nodePlaywrightDir);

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
    if (initCfg.executablePath) {
      try {
        return await chromium.launch({ headless: true, executablePath: initCfg.executablePath });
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

async function waitForPageReady(page, opts) {
  const timeout = (opts && opts.timeout) || 10000;
  await page.waitForFunction(
    () => {
      if (document.readyState !== "complete") return false;
      const landmark = document.querySelector("main, [role='main']");
      if (landmark) {
        const cs = window.getComputedStyle(landmark);
        return cs.display !== "none" && cs.visibility !== "hidden";
      }
      return Boolean(document.body);
    },
    { timeout }
  );
  if (opts && opts.selector) {
    await page.waitForSelector(opts.selector, { state: "visible", timeout });
  }
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      await Promise.race([
        document.fonts.ready.catch(() => {}),
        new Promise((resolve) => setTimeout(resolve, 1000)),
      ]);
    }
  });
}

async function gotoReady(page, url, opts) {
  const resp = await page.goto(url, { waitUntil: "load" });
  await waitForPageReady(page, opts);
  return resp;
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

const settleAnimationsFn = __WAIT_FOR_SETTLED_ANIMATIONS_JS__;
const axeSourceCache = new Map();

function readAxeSource(axePath) {
  if (!axePath) return "";
  if (!axeSourceCache.has(axePath)) {
    axeSourceCache.set(axePath, fs.readFileSync(axePath, "utf8"));
  }
  return axeSourceCache.get(axePath);
}

function sendFrame(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

async function closeAllContexts(browser) {
  for (const ctx of browser.contexts()) {
    await ctx.close().catch(() => {});
  }
}

async function handleLoginStorageState(browser, req) {
  const baseUrl = req.baseUrl;
  const loginPath = req.loginPath || "/login/";
  const username = req.username;
  const password = req.password || "";
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await ctx.newPage();
  try {
    const loginUrl = new URL(loginPath, baseUrl).toString();
    await gotoReady(page, loginUrl, { selector: 'input[name="username"]' });
    await page.fill('input[name="username"]', username);
    await page.fill('input[name="password"]', password);
    await Promise.all([
      page.waitForNavigation({ waitUntil: "load" }),
      page.click('button[type="submit"]'),
    ]);
    await waitForPageReady(page);
    const currentPath = new URL(page.url()).pathname;
    const loginPathname = new URL(loginUrl).pathname;
    if (currentPath === loginPathname) {
      const hasErr = await page.locator(".alert.error").count();
      if (hasErr > 0) {
        const errText = await page.locator(".alert.error").first().innerText();
        throw new Error(`Login failed for ${username}: ${errText.trim()}`);
      }
    }
    return await ctx.storageState();
  } finally {
    await ctx.close().catch(() => {});
  }
}

async function handleAxeBatch(browser, req) {
  const axeSrc = readAxeSource(req.axePath);
  const baseUrl = req.baseUrl;
  const baseOrigin = new URL(baseUrl).origin;
  const results = [];

  for (const ctxSpec of req.contexts || []) {
    const vp = ctxSpec.viewport || { width: 1280, height: 800 };
    const ctxOpts = {
      viewport: { width: vp.width, height: vp.height },
      colorScheme: ctxSpec.colorScheme || "light",
      forcedColors: ctxSpec.forcedColors || "none",
      bypassCSP: req.bypassCsp !== false,
    };
    if (typeof ctxSpec.hasTouch === "boolean") ctxOpts.hasTouch = ctxSpec.hasTouch;
    if (ctxSpec.reducedMotion) ctxOpts.reducedMotion = ctxSpec.reducedMotion;
    if (req.storageState) ctxOpts.storageState = req.storageState;

    const ctx = await browser.newContext(ctxOpts);
    const page = await ctx.newPage();

    let currentErrors = [];
    let externalRequests = [];
    const stylesheets = new Map();
    page.on("pageerror", (err) => {
      currentErrors.push(`pageerror: ${err && (err.message || String(err))}`);
    });
    page.on("request", (r) => {
      if (!isAllowedOrigin(r.url(), baseOrigin)) {
        externalRequests.push(r.url());
      }
      if (r.resourceType() === "stylesheet") {
        const url = new URL(r.url());
        if (url.origin !== baseOrigin) return;
        // Only log public CSS asset paths, never query parameters or private URLs.
        const asset = /^\/static\/library\/css\/[\w.-]+\.css$/.test(url.pathname);
        stylesheets.set(r, asset ? url.pathname : "[redacted]");
      }
    });
    function reportStylesheetError(request, reason) {
      const path = stylesheets.get(request);
      if (!path) return;
      // A blocked HTTP error response can also emit requestfailed.
      stylesheets.delete(request);
      currentErrors.push(`stylesheet: ${reason} ${path}`);
    }
    page.on("requestfailed", (r) => {
      if (!stylesheets.has(r)) return;
      const code = r.failure()?.errorText;
      const detail = /^net::ERR_[A-Z0-9_]{1,64}$/.test(code) ? ` (${code})` : "";
      reportStylesheetError(r, `request failed${detail}`);
    });
    page.on("response", (response) => {
      if (response.status() >= 400) reportStylesheetError(response.request(), `HTTP ${response.status()}`);
    });

    try {
      if (!req.storageState && req.credentials && req.credentials.username) {
        const loginUrl = new URL(req.loginPath || "/login/", baseUrl).toString();
        await gotoReady(page, loginUrl, { selector: 'input[name="username"]' });
        await page.fill('input[name="username"]', req.credentials.username);
        await page.fill('input[name="password"]', req.credentials.password || "");
        await Promise.all([
          page.waitForNavigation({ waitUntil: "load" }),
          page.click('button[type="submit"]'),
        ]);
        await waitForPageReady(page);
      }

      for (const routeSpec of req.routes || []) {
        currentErrors = [];
        externalRequests = [];
        stylesheets.clear();
        const routePath = typeof routeSpec === "string" ? routeSpec : routeSpec.path;
        const label = (typeof routeSpec === "object" && routeSpec.label) || routePath;
        const targetUrl = new URL(routePath, baseUrl).toString();

        let axeResult = null;
        let overflow = null;
        let finalUrl = targetUrl;
        let httpStatus = null;

        try {
          const resp = await gotoReady(page, targetUrl, {
            selector: typeof routeSpec === "object" ? routeSpec.waitForSelector : null,
          });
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
          if (typeof routeSpec === "object" && routeSpec.actionJs) {
            await page.evaluate(routeSpec.actionJs);
          }
          await page.evaluate(settleAnimationsFn);

          finalUrl = page.url();
          const mergedOpts = Object.assign(
            {},
            req.defaultAxeOptions || {},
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

          if (req.checkOverflow !== false) {
            overflow = await page.evaluate(() => ({
              scrollWidth: document.documentElement.scrollWidth,
              innerWidth: window.innerWidth,
              hasOverflow: document.documentElement.scrollWidth > window.innerWidth,
            }));
          }
        } catch (routeErr) {
          currentErrors.push(`routeError: ${routeErr && (routeErr.stack || routeErr.message || String(routeErr))}`);
        }

        if (req.checkExternalRequests !== false && externalRequests.length > 0) {
          currentErrors.push(`externalRequests: ${externalRequests.join(", ")}`);
        }

        results.push({
          label,
          route: routePath,
          url: finalUrl,
          httpStatus,
          contextLabel:
            ctxSpec.label ||
            `${ctxOpts.viewport.width}x${ctxOpts.viewport.height}-${ctxOpts.colorScheme}-${ctxOpts.forcedColors}`,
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
  return results;
}

async function handleRunScenario(browser, req) {
  const payload = Object.assign({}, req.payload || {});
  const axePath = req.axePath || "";
  const axeSrc = req.includeAxe && axePath ? readAxeSource(axePath) : "";
  if (req.includeAxe && axePath) {
    payload.axePath = axePath;
    payload.axeSrc = axeSrc;
  }
  if (req.storageState && !payload.storageState) {
    payload.storageState = req.storageState;
  }
  const helpers = {
    chromium,
    axeSrc,
    axePath,
    isAllowedOrigin,
    waitForPageReady,
    gotoReady,
    storageState: req.storageState || null,
  };
  try {
    const runScenario = new Function(
      "browser",
      "payload",
      "helpers",
      `return (async () => {\n${req.scenarioJs}\n})();`
    );
    const data = await runScenario(browser, payload, helpers);
    return data === undefined ? {} : data;
  } finally {
    await closeAllContexts(browser);
  }
}

(async () => {
  const launched = await launchChromium();
  if (launched && launched.unavailableReason) {
    sendFrame({ id: "__init__", status: "unavailable", reason: launched.unavailableReason });
    process.exitCode = 1;
    return;
  }
  const browser = launched;
  sendFrame({ id: "__init__", status: "ready" });

  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    let req;
    try {
      req = JSON.parse(trimmed);
    } catch (parseErr) {
      sendFrame({ id: null, status: "failed", error: `Invalid JSON request: ${parseErr.message}` });
      continue;
    }

    const reqId = req.id || null;
    if (req.cmd === "shutdown") {
      sendFrame({ id: reqId, status: "ok", data: {} });
      break;
    }
    if (req.cmd === "ping") {
      sendFrame({ id: reqId, status: "ok", data: { connected: browser.isConnected() } });
      continue;
    }
    try {
      let data;
      if (req.cmd === "login_storage_state") {
        data = await handleLoginStorageState(browser, req);
      } else if (req.cmd === "axe_batch") {
        data = await handleAxeBatch(browser, req);
      } else if (req.cmd === "run_scenario") {
        data = await handleRunScenario(browser, req);
      } else {
        throw new Error(`Unknown command: ${req.cmd}`);
      }
      sendFrame({ id: reqId, status: "ok", data });
    } catch (err) {
      await closeAllContexts(browser);
      sendFrame({
        id: reqId,
        status: "failed",
        error: String(err && (err.stack || err.message || err)),
      });
    }
  }
  await browser.close().catch(() => {});
})().catch((err) => {
  sendFrame({ id: "__init__", status: "failed", error: String(err && (err.stack || err.message || err)) });
  process.exitCode = 1;
});
""".replace("__WAIT_FOR_SETTLED_ANIMATIONS_JS__", WAIT_FOR_SETTLED_ANIMATIONS_JS)


class PersistentPlaywrightRunner:
    """Thread-safe persistent Node/Chromium runner speaking NDJSON over stdio."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._owner_pid: int = os.getpid()
        self._runtime_key: tuple[str, str, str | None] | None = None

    def _reset_after_fork_if_needed(self) -> None:
        cur_pid = os.getpid()
        if self._owner_pid != cur_pid:
            self._proc = None
            self._stdout_queue = None
            self._stderr_tail = deque(maxlen=200)
            self._runtime_key = None
            self._owner_pid = cur_pid

    def _ensure_started(
        self,
        *,
        startup_timeout: float = 60.0,
        skip_if_unavailable: bool = False,
        test_case: unittest.TestCase | None = None,
    ) -> dict[str, Any]:
        self._reset_after_fork_if_needed()
        info = detect_playwright_runtime()
        if not (info["node_bin"] and info["node_playwright_dir"] and info["chromium_available"]):
            msg = (
                f"Chromium Playwright runtime unavailable: node={info['node_bin']}, "
                f"node_pw={info['node_playwright_dir']}, reason={info['reason']}"
            )
            self._fail_or_skip(msg, test_case=test_case, skip_if_unavailable=skip_if_unavailable, unavailable=True)

        exe_path = find_chromium_executable(info)
        key = (str(info["node_bin"]), str(info["node_playwright_dir"]), exe_path)

        if self._proc is not None:
            if self._proc.poll() is not None or self._runtime_key != key:
                self.close()

        if self._proc is None:
            env = os.environ.copy()
            env["TEAMINFO_PW_WORKER_CONFIG"] = json.dumps(
                {
                    "nodePlaywrightDir": info["node_playwright_dir"],
                    "executablePath": exe_path,
                }
            )
            proc = subprocess.Popen(
                [info["node_bin"], "-e", _PERSISTENT_WORKER_JS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                bufsize=1,
            )
            out_q: queue.Queue[str | None] = queue.Queue()
            self._stderr_tail.clear()

            def _read_stdout() -> None:
                assert proc.stdout is not None
                try:
                    for line in proc.stdout:
                        out_q.put(line)
                finally:
                    out_q.put(None)

            def _read_stderr() -> None:
                assert proc.stderr is not None
                for line in proc.stderr:
                    self._stderr_tail.append(line.rstrip("\r\n"))

            threading.Thread(target=_read_stdout, name="pw-worker-stdout", daemon=True).start()
            threading.Thread(target=_read_stderr, name="pw-worker-stderr", daemon=True).start()

            self._proc = proc
            self._stdout_queue = out_q
            self._runtime_key = key

            try:
                init_frame = self._read_frame(expected_id="__init__", timeout=startup_timeout)
            except Exception:
                self.close()
                raise

            if init_frame.get("status") == "unavailable":
                reason = f"Chromium failed to launch: {init_frame.get('reason')}"
                self.close()
                self._fail_or_skip(
                    reason, test_case=test_case, skip_if_unavailable=skip_if_unavailable, unavailable=True
                )
            if init_frame.get("status") != "ready":
                err = init_frame.get("error") or "\n".join(self._stderr_tail)
                self.close()
                self._fail_or_skip(
                    f"Persistent Playwright worker failed to start: {err}",
                    test_case=test_case,
                    skip_if_unavailable=False,
                )

        return info

    def _read_frame(self, *, expected_id: str, timeout: float) -> dict[str, Any]:
        assert self._stdout_queue is not None
        while True:
            try:
                line = self._stdout_queue.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError(
                    f"Timed out after {timeout}s waiting for Playwright worker response (id={expected_id}). "
                    f"stderr={self._recent_stderr()}"
                ) from exc
            if line is None:
                rc = self._proc.poll() if self._proc is not None else None
                raise RuntimeError(f"Playwright worker exited unexpectedly (rc={rc}). stderr={self._recent_stderr()}")
            text = line.strip()
            if not text:
                continue
            frame = json.loads(text)
            if frame.get("id") == expected_id or frame.get("id") == "__init__":
                return frame

    def _recent_stderr(self) -> str:
        return "\n".join(list(self._stderr_tail)[-20:])

    @staticmethod
    def _fail_or_skip(
        msg: str,
        *,
        test_case: unittest.TestCase | None,
        skip_if_unavailable: bool,
        unavailable: bool = False,
    ) -> None:
        if unavailable and skip_if_unavailable:
            if test_case is not None:
                test_case.skipTest(msg)
            raise PlaywrightUnavailableError(msg)
        if test_case is not None:
            test_case.fail(msg)
        if unavailable:
            raise RuntimeError(msg)
        raise AssertionError(msg)

    def request(
        self,
        cmd: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 180.0,
        skip_if_unavailable: bool = False,
        test_case: unittest.TestCase | None = None,
    ) -> Any:
        with self._lock:
            self._ensure_started(skip_if_unavailable=skip_if_unavailable, test_case=test_case)
            assert self._proc is not None and self._proc.stdin is not None
            req_id = uuid.uuid4().hex
            frame = {"id": req_id, "cmd": cmd, **(payload or {})}
            try:
                self._proc.stdin.write(json.dumps(frame) + "\n")
                self._proc.stdin.flush()
                resp = self._read_frame(expected_id=req_id, timeout=timeout)
            except (BrokenPipeError, OSError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
                self.close()
                msg = f"Playwright worker error on {cmd}: {exc}"
                if test_case is not None:
                    test_case.fail(msg)
                raise RuntimeError(msg) from exc

            if resp.get("status") == "unavailable":
                reason = f"Chromium failed to launch: {resp.get('reason')}"
                self.close()
                self._fail_or_skip(
                    reason, test_case=test_case, skip_if_unavailable=skip_if_unavailable, unavailable=True
                )

            if resp.get("status") != "ok":
                err_msg = resp.get("error") or self._recent_stderr() or "unknown worker error"
                if cmd == "run_scenario":
                    full_msg = f"Node Playwright scenario failed: {err_msg}"
                else:
                    full_msg = f"Chromium {cmd} failed: {err_msg}"
                self._fail_or_skip(full_msg, test_case=test_case, skip_if_unavailable=False)

            return resp.get("data")

    def close(self) -> None:
        with self._lock:
            self._reset_after_fork_if_needed()
            proc = self._proc
            self._proc = None
            self._stdout_queue = None
            self._runtime_key = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    try:
                        proc.stdin.write(json.dumps({"id": "shutdown", "cmd": "shutdown"}) + "\n")
                        proc.stdin.flush()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass


_RUNNER_SINGLETON: PersistentPlaywrightRunner | None = None
_RUNNER_LOCK = threading.Lock()
_STORAGE_STATE_LOCK = threading.Lock()
_STORAGE_STATE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def get_persistent_runner() -> PersistentPlaywrightRunner:
    """Return the process-scoped persistent Node/Chromium runner singleton."""
    global _RUNNER_SINGLETON
    with _RUNNER_LOCK:
        if _RUNNER_SINGLETON is None:
            _RUNNER_SINGLETON = PersistentPlaywrightRunner()
        return _RUNNER_SINGLETON


def close_persistent_runner() -> None:
    """Shut down the persistent Node/Chromium worker process cleanly."""
    global _RUNNER_SINGLETON
    with _RUNNER_LOCK:
        runner = _RUNNER_SINGLETON
        _RUNNER_SINGLETON = None
    if runner is not None:
        runner.close()


atexit.register(close_persistent_runner)


def get_cached_storage_state(base_url: str, username: str) -> dict[str, Any] | None:
    """Retrieve cached Playwright `storageState` strictly keyed by `(base_url, username)`."""
    key = (normalize_base_url(base_url), str(username))
    with _STORAGE_STATE_LOCK:
        state = _STORAGE_STATE_CACHE.get(key)
        return json.loads(json.dumps(state)) if state is not None else None


def set_cached_storage_state(base_url: str, username: str, state: dict[str, Any]) -> None:
    """Store Playwright `storageState` strictly keyed by `(base_url, username)`."""
    key = (normalize_base_url(base_url), str(username))
    with _STORAGE_STATE_LOCK:
        _STORAGE_STATE_CACHE[key] = json.loads(json.dumps(state))


def invalidate_storage_state(base_url: str | None = None, username: str | None = None) -> None:
    """Invalidate cached `storageState` entries for a server URL and/or username."""
    norm_url = normalize_base_url(base_url) if base_url is not None else None
    with _STORAGE_STATE_LOCK:
        if norm_url is None and username is None:
            _STORAGE_STATE_CACHE.clear()
            return
        to_delete = [
            key
            for key in _STORAGE_STATE_CACHE
            if (norm_url is None or key[0] == norm_url) and (username is None or key[1] == str(username))
        ]
        for key in to_delete:
            del _STORAGE_STATE_CACHE[key]


def get_or_create_storage_state(
    base_url: str,
    username: str,
    password: str,
    *,
    login_path: str = "/login/",
    bypass_cache: bool = False,
    timeout: float = 60.0,
    skip_if_unavailable: bool = False,
    test_case: unittest.TestCase | None = None,
) -> dict[str, Any]:
    """Return a Playwright `storageState` for `(base_url, username)`, logging in once if needed."""
    norm_url = normalize_base_url(base_url)
    if not bypass_cache:
        cached = get_cached_storage_state(norm_url, username)
        if cached is not None:
            return cached

    runner = get_persistent_runner()
    state = runner.request(
        "login_storage_state",
        {
            "baseUrl": norm_url,
            "loginPath": login_path,
            "username": str(username),
            "password": str(password),
        },
        timeout=timeout,
        skip_if_unavailable=skip_if_unavailable,
        test_case=test_case,
    )
    if not bypass_cache:
        set_cached_storage_state(norm_url, username, state)
    return state


def run_playwright_script(
    test_case: unittest.TestCase | None,
    scenario_js: str,
    payload: dict[str, Any] | None = None,
    *,
    include_axe: bool = False,
    timeout: float = 180.0,
    skip_if_unavailable: bool = False,
    credentials: tuple[str, str] | dict[str, str] | None = None,
    base_url: str | None = None,
    login_path: str = "/login/",
    use_storage_state: bool = True,
    bypass_storage_state: bool = False,
) -> dict[str, Any]:
    """Execute a Node Playwright scenario on the persistent Chromium browser."""
    axe_path_str = ""
    if include_axe:
        if not AXE_MIN_JS_PATH.is_file():
            msg = f"Vendored axe-core not found at {AXE_MIN_JS_PATH}"
            if test_case is not None:
                test_case.fail(msg)
            raise RuntimeError(msg)
        axe_path_str = str(AXE_MIN_JS_PATH)

    storage_state: dict[str, Any] | None = None
    eff_base_url = base_url or (payload or {}).get("baseUrl")
    if credentials and eff_base_url and use_storage_state and not bypass_storage_state:
        if isinstance(credentials, dict):
            uname = str(credentials["username"])
            pw = str(credentials.get("password", ""))
        else:
            uname, pw = str(credentials[0]), str(credentials[1])
        storage_state = get_or_create_storage_state(
            str(eff_base_url),
            uname,
            pw,
            login_path=login_path,
            timeout=min(timeout, 60.0),
            skip_if_unavailable=skip_if_unavailable,
            test_case=test_case,
        )

    runner = get_persistent_runner()
    data = runner.request(
        "run_scenario",
        {
            "scenarioJs": scenario_js,
            "payload": dict(payload or {}),
            "includeAxe": bool(include_axe),
            "axePath": axe_path_str,
            "storageState": storage_state,
        },
        timeout=timeout,
        skip_if_unavailable=skip_if_unavailable,
        test_case=test_case,
    )
    return dict(data) if isinstance(data, dict) else {"value": data}


def run_persistent_tasks(
    tasks: Sequence[dict[str, Any]],
    *,
    timeout: float = 300.0,
    skip_if_unavailable: bool = False,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Execute a sequence of scenario tasks on the persistent Chromium runner."""
    results: list[dict[str, Any]] = []
    for task in tasks:
        res = run_playwright_script(
            test_case,
            task["scenario_js"],
            task.get("payload"),
            include_axe=bool(task.get("include_axe", False)),
            timeout=float(task.get("timeout", timeout)),
            skip_if_unavailable=skip_if_unavailable,
            credentials=task.get("credentials"),
            base_url=task.get("base_url"),
            login_path=str(task.get("login_path", "/login/")),
            use_storage_state=bool(task.get("use_storage_state", True)),
            bypass_storage_state=bool(task.get("bypass_storage_state", False)),
        )
        results.append(res)
    return results


def run_axe_scan_batch(
    *,
    base_url: str,
    routes: Sequence[str | dict[str, Any]],
    contexts: Sequence[dict[str, Any]],
    axe_path: Path,
    credentials: dict[str, str] | None = None,
    login_path: str = "/login/",
    bypass_csp: bool = True,
    default_axe_options: dict[str, Any] | None = None,
    check_overflow: bool = True,
    check_external_requests: bool = True,
    use_storage_state: bool = True,
    timeout: float = 300.0,
    skip_if_unavailable: bool = True,
    test_case: unittest.TestCase | None = None,
) -> list[dict[str, Any]]:
    """Execute an axe-core audit batch on the persistent Chromium browser."""
    norm_url = normalize_base_url(base_url)
    storage_state: dict[str, Any] | None = None
    if credentials and credentials.get("username") and use_storage_state:
        storage_state = get_or_create_storage_state(
            norm_url,
            credentials["username"],
            credentials.get("password", ""),
            login_path=login_path,
            timeout=min(timeout, 60.0),
            skip_if_unavailable=skip_if_unavailable,
            test_case=test_case,
        )

    runner = get_persistent_runner()
    data = runner.request(
        "axe_batch",
        {
            "axePath": str(axe_path),
            "baseUrl": norm_url,
            "loginPath": login_path,
            "credentials": credentials,
            "storageState": storage_state,
            "bypassCsp": bool(bypass_csp),
            "defaultAxeOptions": dict(default_axe_options or {}),
            "checkOverflow": bool(check_overflow),
            "checkExternalRequests": bool(check_external_requests),
            "contexts": list(contexts),
            "routes": list(routes),
        },
        timeout=timeout,
        skip_if_unavailable=skip_if_unavailable,
        test_case=test_case,
    )
    return list(data or [])
