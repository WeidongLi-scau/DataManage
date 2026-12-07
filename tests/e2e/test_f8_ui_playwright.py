"""Opaque-box E2E tests for F8: UI Accessibility, Theme, Responsive, IME & Error States.

Implements a two-layer test architecture:
1. `F8SsrUiContractTests`: Always-run HTTP/SSR semantic HTML, accessibility,
   `aria-current`, `<dialog>`, `<time>`, CJK `display_name`, empty, and 404 tests.
2. `F8ChromiumPlaywrightTests`: Real headless Chromium tests driven via Python
   Playwright (when installed) or Node Playwright (`/tmp/teaminfo-ui-tools/node_modules/playwright`
   + `~/.cache/ms-playwright/chromium_headless_shell-*`) with zero temp JS/screenshot leaks.
"""

from __future__ import annotations

import base64
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    REPO_ROOT,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    detect_playwright_runtime,
    ensure_e2e_django,
    make_bibtex_str,
    make_pdf_bytes,
)

ensure_e2e_django()


class _LinkAttrParser(HTMLParser):
    """Collect tags with target attributes from SSR HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.current_nav_depth = 0
        self.nav_aria_current: list[tuple[str, str]] = []
        self._capture_a_href: str | None = None
        self._capture_a_aria: str | None = None
        self._capture_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        self.tags.append((tag_l, attr_map))
        if tag_l == "nav" and "main-nav" in attr_map.get("class", "").split():
            self.current_nav_depth += 1
        if self.current_nav_depth > 0 and tag_l == "a" and "aria-current" in attr_map:
            self._capture_a_href = attr_map.get("href", "")
            self._capture_a_aria = attr_map.get("aria-current", "")
            self._capture_text = []

    def handle_data(self, data: str) -> None:
        if self._capture_a_href is not None:
            self._capture_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "a" and self._capture_a_href is not None:
            if self._capture_a_aria == "page":
                self.nav_aria_current.append((self._capture_a_href, "".join(self._capture_text).strip()))
            self._capture_a_href = None
            self._capture_a_aria = None
            self._capture_text = []
        if tag_l == "nav" and self.current_nav_depth > 0:
            self.current_nav_depth -= 1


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


_NODE_PW_WRAPPER = r"""
const payload = JSON.parse(process.env.TEAMINFO_E2E_PAYLOAD || "{}");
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

(async () => {
  const launched = await launchChromium();
  if (launched && launched.unavailableReason) {
    process.stdout.write(JSON.stringify({ status: "unavailable", reason: launched.unavailableReason }));
    return;
  }
  const browser = launched;
  try {
    const runScenario = new Function(
      "browser",
      "payload",
      `return (async () => {\n${payload.scenarioJs}\n})();`
    );
    const data = await runScenario(browser, payload);
    process.stdout.write(JSON.stringify({ status: "ok", data: data || {} }));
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
"""


def _run_chromium_scenario(
    test_case: unittest.TestCase,
    scenario_js: str,
    payload: dict[str, Any],
    *,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Execute a Chromium Playwright scenario via Node Playwright (stdin, zero disk leaks)."""
    info = detect_playwright_runtime()
    if not (info["node_bin"] and info["node_playwright_dir"] and info["chromium_available"]):
        test_case.skipTest(
            f"Chromium Playwright runtime unavailable: node={info['node_bin']}, "
            f"node_pw={info['node_playwright_dir']}, reason={info['reason']}"
        )

    full_payload = {
        **payload,
        "nodePlaywrightDir": info["node_playwright_dir"],
        "executablePath": _find_chromium_executable(info),
        "scenarioJs": scenario_js,
    }
    env = os.environ.copy()
    env["TEAMINFO_E2E_PAYLOAD"] = json.dumps(full_payload)
    proc = subprocess.run(
        [info["node_bin"], "-"],
        input=_NODE_PW_WRAPPER,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    stdout = proc.stdout.strip()
    if not stdout:
        test_case.fail(f"Node Playwright produced no output (rc={proc.returncode}): stderr={proc.stderr}")
    try:
        result = json.loads(stdout.splitlines()[-1])
    except json.JSONDecodeError as exc:
        test_case.fail(
            f"Invalid JSON from Node Playwright (rc={proc.returncode}): {exc}\nstdout={stdout}\nstderr={proc.stderr}"
        )

    if result.get("status") == "unavailable":
        test_case.skipTest(f"Chromium failed to launch: {result.get('reason')}")
    if result.get("status") != "ok" or proc.returncode != 0:
        test_case.fail(f"Chromium scenario failed: {result.get('error') or proc.stderr}")
    return result.get("data") or {}


def _seed_staff_in_subprocess_db(srv: IsolatedSubprocessServer, username: str) -> None:
    env = os.environ.copy()
    env.update(
        {
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DB_ENGINE": "sqlite",
            "SQLITE_PATH": str(srv.db_path),
            "DATA_ROOT": str(srv.data_root),
            "STATIC_ROOT": str(srv.static_root),
        }
    )
    script = (
        f"import sys, django; sys.path.insert(0, r'{REPO_ROOT}'); django.setup(); "
        "from tests.e2e.harness import SeedFactory, DEFAULT_E2E_PASSWORD; "
        f"SeedFactory.create_user({username!r}, password=DEFAULT_E2E_PASSWORD, "
        "is_staff=True, must_change_password=False)"
    )
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


class F8SsrUiContractTests(unittest.TestCase):
    """Always-run SSR semantic HTML, accessibility, and error-state contract tests."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "f8_ssr_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.latin_user = SeedFactory.create_user(
            "f8_ssr_latin",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Ada",
            last_name="Lovelace",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F8 SSR 项目组",
            members=[cls.staff, cls.latin_user],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_ssr_landmarks_skip_link_and_aria_current_uniqueness(self) -> None:
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            route_expectations = {
                "/": ("/", "资料检索"),
                "/projects/": ("/projects/", "项目资料"),
                "/publications/": ("/publications/", "已发表成果"),
                "/upload/": ("/upload/", "上传资料"),
                "/manage/collections/": ("/manage/collections/", "专题合集"),
                "/recycle-bin/": ("/recycle-bin/", "回收站"),
                "/system/": ("/system/", "系统状态"),
                "/manage/": ("/manage/", "系统管理"),
                "/manage/users/": ("/manage/", "系统管理"),
                "/manage/groups/": ("/manage/", "系统管理"),
                "/manage/categories/": ("/manage/", "系统管理"),
                "/manage/journals/": ("/manage/", "系统管理"),
            }
            for route, (exp_href, exp_label) in route_expectations.items():
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, f"Unexpected status on {route}")
                self.assertIn('name="color-scheme" content="light dark"', resp.text)
                self.assertIn('class="skip-link" href="#main-content"', resp.text)
                self.assertIn('id="main-content" class="page-shell" tabindex="-1"', resp.text)

                parser = _LinkAttrParser()
                parser.feed(resp.text)
                parser.close()
                self.assertEqual(
                    len(parser.nav_aria_current),
                    1,
                    f"Expected exactly 1 aria-current='page' on {route}, got {parser.nav_aria_current}",
                )
                self.assertEqual(parser.nav_aria_current[0], (exp_href, exp_label))
        finally:
            client.close()

    def test_ssr_empty_states_and_custom_404_template(self) -> None:
        from django.conf import settings

        no_group_user = SeedFactory.create_user(
            "f8_ssr_empty_proj",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        c_empty = self.server.make_client()
        c_staff = self.server.make_client()
        try:
            c_empty.login(no_group_user.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertIn("暂未分配项目，请联系管理员。", c_empty.get("/projects/").text)

            c_staff.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertIn("没有已删除的文件夹。", c_staff.get("/recycle-bin/").text)
            self.assertIn("回收站为空", c_staff.get("/recycle-bin/").text)
            self.assertIn(
                "没有符合条件的资料",
                c_staff.get("/", params={"q": "nonexistent_ssr_query_999"}).text,
            )

            if not settings.DEBUG:
                r404 = c_staff.get("/materials/999999/")
                self.assertEqual(r404.status_code, 404)
                self.assertIn('id="error-404-title"', r404.text)
                self.assertIn("页面不存在或暂无访问权限", r404.text)
                self.assertIn("返回资料检索", r404.text)
            else:
                sub = IsolatedSubprocessServer(debug=False).start()
                try:
                    _seed_staff_in_subprocess_db(sub, "f8_404_sub")
                    sub_client = sub.make_client()
                    try:
                        sub_client.login("f8_404_sub", DEFAULT_E2E_PASSWORD, expect_success=True)
                        r404 = sub_client.get("/materials/999999/")
                        self.assertEqual(r404.status_code, 404)
                        self.assertIn('id="error-404-title"', r404.text)
                        self.assertIn("页面不存在或暂无访问权限", r404.text)
                        self.assertIn("返回资料检索", r404.text)
                    finally:
                        sub_client.close()
                finally:
                    sub.stop()
        finally:
            c_empty.close()
            c_staff.close()

    def test_ssr_detail_dialog_markup_preview_hint_time_and_cjk_names(self) -> None:
        bin_mat, _ = SeedFactory.create_material_with_version(
            title="F8 SSR Binary Blob",
            uploaded_by=self.staff,
            groups=[self.group],
            file_name="ssr.bin",
            file_bytes=b"\x00\x01\x02\x03SSR_BIN",
        )
        pdf_mat, _ = SeedFactory.create_material_with_version(
            title="F8 SSR PDF Doc",
            uploaded_by=self.latin_user,
            groups=[self.group],
            file_name="ssr.pdf",
            file_bytes=make_pdf_bytes("ssr pdf"),
        )

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            home = client.get("/")
            self.assertEqual(home.status_code, 200)
            self.assertIn("张明", home.text)
            self.assertNotIn("明 张", home.text)
            self.assertIn("Ada Lovelace", home.text)
            self.assertRegex(home.text, r'<time datetime="\d{4}-\d{2}-\d{2}T')

            bin_detail = client.get(f"/materials/{bin_mat.pk}/")
            self.assertNotIn(">在线预览<", bin_detail.text)
            self.assertIn("该格式暂不支持在线预览，请直接下载", bin_detail.text)

            pdf_detail = client.get(f"/materials/{pdf_mat.pk}/")
            self.assertIn(">在线预览<", pdf_detail.text)
            self.assertIn('id="delete-material-dialog"', pdf_detail.text)
            self.assertIn("data-open-delete-dialog", pdf_detail.text)
            self.assertRegex(pdf_detail.text, r'<time datetime="\d{4}-\d{2}-\d{2}T')
        finally:
            client.close()


class F8ChromiumPlaywrightTests(unittest.TestCase):
    """Real Chromium Playwright tests covering F8 Tier 1 (>= 5) and Tier 2 (>= 5)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.staff = SeedFactory.create_user(
            "f8_pw_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.latin_user = SeedFactory.create_user(
            "f8_pw_latin",
            password=DEFAULT_E2E_PASSWORD,
            first_name="Ada",
            last_name="Lovelace",
            must_change_password=False,
        )
        cls.empty_user = SeedFactory.create_user(
            "f8_pw_empty",
            password=DEFAULT_E2E_PASSWORD,
            first_name="空",
            last_name="李",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group(
            "F8 Playwright 项目组",
            members=[cls.staff, cls.latin_user],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )
        cls.folder = SeedFactory.create_folder(cls.group, "UI验证目录", created_by=cls.staff)
        cls.pdf_mat, _ = SeedFactory.create_material_with_version(
            title="F8 Chromium PDF Material",
            uploaded_by=cls.staff,
            groups=[cls.group],
            folder=cls.folder,
            file_name="ui_pdf.pdf",
            file_bytes=make_pdf_bytes("UI PDF"),
        )
        cls.bin_mat, _ = SeedFactory.create_material_with_version(
            title="F8 Chromium BIN Material",
            uploaded_by=cls.latin_user,
            groups=[cls.group],
            folder=cls.folder,
            file_name="ui_bin.bin",
            file_bytes=b"\x00\x01\x02\x03UI_BIN",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Browser Tests (>= 5)
    # ------------------------------------------------------------------

    def test_tier1_desktop_and_mobile_zero_horizontal_overflow(self) -> None:
        scenario_js = r"""
const viewports = [
  { name: "desktop", width: 1280, height: 800 },
  { name: "mobile", width: 390, height: 844 },
];
const errors = [];
const checks = [];

for (const vp of viewports) {
  const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height } });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`${vp.name} pageerror: ${e.message}`));
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(`${vp.name} console: ${msg.text()}`);
  });

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  const loginOverflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (loginOverflow.scrollWidth > loginOverflow.innerWidth) {
    throw new Error(`${vp.name} /login/ horizontal overflow: ${JSON.stringify(loginOverflow)}`);
  }

  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);

  for (const route of payload.routes) {
    await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
    const dims = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    checks.push({ vp: vp.name, route, ...dims });
    if (dims.scrollWidth > dims.innerWidth) {
      throw new Error(`${vp.name} ${route} horizontal overflow: ${JSON.stringify(dims)}`);
    }
  }
  await ctx.close();
}

if (errors.length) throw new Error(`Console/page errors: ${errors.join("; ")}`);
return { checks };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": [
                    "/",
                    "/upload/",
                    "/projects/",
                    "/manage/",
                    "/recycle-bin/",
                    "/system/",
                    f"/materials/{self.pdf_mat.pk}/",
                ],
            },
        )
        self.assertEqual(len(data["checks"]), 14)

    def test_tier1_light_and_dark_color_scheme_contrast(self) -> None:
        scenario_js = r"""
function compositeOver(fg, bg) {
  const outA = fg.a + bg.a * (1 - fg.a);
  if (outA <= 0) return { r: 0, g: 0, b: 0, a: 0 };
  return {
    r: (fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / outA,
    g: (fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / outA,
    b: (fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / outA,
    a: outA,
  };
}
function relLum(c) {
  const norm = [c.r, c.g, c.b].map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * norm[0] + 0.7152 * norm[1] + 0.0722 * norm[2];
}
function contrastRatio(fg, bg) {
  if (!fg || fg.a <= 0) throw new Error(`Transparent foreground color not allowed: ${JSON.stringify(fg)}`);
  if (!bg || bg.a < 0.99) throw new Error(`Non-opaque resolved background: ${JSON.stringify(bg)}`);
  const effectiveFg = compositeOver(fg, bg);
  const l1 = relLum(effectiveFg);
  const l2 = relLum(bg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}
function formatRgb(c) {
  return `rgb(${Math.round(c.r)}, ${Math.round(c.g)}, ${Math.round(c.b)})`;
}

const results = {};
for (const scheme of ["light", "dark"]) {
  const ctx = await browser.newContext({ colorScheme: scheme, viewport: { width: 1280, height: 800 } });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

  await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
  await page.fill('input[name="username"]', payload.username);
  await page.fill('input[name="password"]', payload.password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: "networkidle" }),
    page.click('button[type="submit"]'),
  ]);
  await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });

  const styles = await page.evaluate(() => {
    const parseRgba = (str) => {
      const m =
        str &&
        str.match(
          /rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)/
        );
      if (!m) throw new Error(`Cannot parse color: ${str}`);
      let a = 1;
      if (m[4] !== undefined) {
        a = m[4].endsWith("%") ? Number(m[4].slice(0, -1)) / 100 : Number(m[4]);
      }
      if (!Number.isFinite(a) || a < 0 || a > 1) {
        throw new Error(`Invalid alpha in color: ${str}`);
      }
      return { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a };
    };
    const compositeOverLocal = (fg, bg) => {
      const outA = fg.a + bg.a * (1 - fg.a);
      if (outA <= 0) return { r: 0, g: 0, b: 0, a: 0 };
      return {
        r: (fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / outA,
        g: (fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / outA,
        b: (fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / outA,
        a: outA,
      };
    };
    const effectiveOpacity = (el) => {
      let op = 1;
      let cur = el;
      while (cur) {
        op *= Number(getComputedStyle(cur).opacity || 1);
        cur = cur.parentElement;
      }
      return op;
    };
    const fgWithOpacity = (el) => {
      const c = parseRgba(getComputedStyle(el).color);
      return { ...c, a: c.a * effectiveOpacity(el) };
    };
    const resolveBg = (el) => {
      const layers = [];
      let cur = el;
      let hitOpaque = false;
      while (cur) {
        const rawBg = parseRgba(getComputedStyle(cur).backgroundColor);
        const bg = { ...rawBg, a: rawBg.a * effectiveOpacity(cur) };
        if (bg.a > 0) {
          layers.push(bg);
          if (bg.a >= 0.999) {
            hitOpaque = true;
            break;
          }
        }
        cur = cur.parentElement;
      }
      let acc = hitOpaque
        ? { ...layers.pop(), a: 1 }
        : { r: 255, g: 255, b: 255, a: 1 };
      for (let i = layers.length - 1; i >= 0; i--) {
        acc = compositeOverLocal(layers[i], acc);
      }
      return acc;
    };

    const bodyStyle = getComputedStyle(document.body);
    const h1 = document.querySelector("h1");
    const headingP = document.querySelector(".page-heading p");
    const surface = document.querySelector(".search-surface");
    const surfLabel = document.querySelector(".search-surface .filter-row label");
    const card = document.querySelector(".material-card");
    const desc = document.querySelector(".material-description");
    if (!h1 || !headingP || !surface || !surfLabel || !card || !desc) {
      throw new Error(
        `Missing required home elements: h1=${Boolean(h1)}, headingP=${Boolean(headingP)}, ` +
        `surface=${Boolean(surface)}, surfLabel=${Boolean(surfLabel)}, card=${Boolean(card)}, desc=${Boolean(desc)}`
      );
    }

    const bodyOwnRaw = bodyStyle.backgroundColor;
    const surfOwnRaw = getComputedStyle(surface).backgroundColor;
    const cardOwnRaw = getComputedStyle(card).backgroundColor;
    const bodyOwn = parseRgba(bodyOwnRaw);
    const surfOwn = parseRgba(surfOwnRaw);
    const cardOwn = parseRgba(cardOwnRaw);

    return {
      bodyOwn,
      bodyOwnRaw,
      bodyResolved: resolveBg(document.body),
      bodyFg: fgWithOpacity(document.body),
      h1Fg: fgWithOpacity(h1),
      h1Bg: resolveBg(h1),
      headingPFg: fgWithOpacity(headingP),
      headingPBg: resolveBg(headingP),
      surfOwn,
      surfOwnRaw,
      surfResolved: resolveBg(surface),
      surfLabelFg: fgWithOpacity(surfLabel),
      surfLabelBg: resolveBg(surfLabel),
      cardOwn,
      cardOwnRaw,
      cardResolved: resolveBg(card),
      descFg: fgWithOpacity(desc),
      descBg: resolveBg(desc),
    };
  });
  if (errors.length) throw new Error(`${scheme} errors: ${errors.join("; ")}`);

  if (styles.bodyOwn.a < 0.99) {
    throw new Error(`${scheme} body background must be opaque (got ${styles.bodyOwnRaw})`);
  }
  if (styles.surfOwn.a < 0.99) {
    throw new Error(`${scheme} .search-surface background must be opaque (got ${styles.surfOwnRaw})`);
  }
  if (styles.cardOwn.a < 0.99) {
    throw new Error(`${scheme} .material-card background must be opaque (got ${styles.cardOwnRaw})`);
  }

  const primaryRatio = contrastRatio(styles.h1Fg, styles.h1Bg);
  const headingPRatio = contrastRatio(styles.headingPFg, styles.headingPBg);
  const surfLabelRatio = contrastRatio(styles.surfLabelFg, styles.surfLabelBg);
  const descRatio = contrastRatio(styles.descFg, styles.descBg);
  for (const [label, ratio] of [
    ["h1", primaryRatio],
    ["page-heading p", headingPRatio],
    ["search-surface label", surfLabelRatio],
    ["material-description", descRatio],
  ]) {
    if (ratio < 4.5) {
      throw new Error(`${scheme} ${label} contrast too low: ${ratio.toFixed(2)} (${JSON.stringify(styles)})`);
    }
  }
  results[scheme] = {
    bodyBg: formatRgb(styles.bodyResolved),
    surfBg: formatRgb(styles.surfResolved),
    cardBg: formatRgb(styles.cardResolved),
    bodyAlpha: styles.bodyOwn.a,
    surfAlpha: styles.surfOwn.a,
    cardAlpha: styles.cardOwn.a,
    primaryRatio,
    headingPRatio,
    surfLabelRatio,
    descRatio,
  };
  await ctx.close();
}

if (results.light.bodyBg === results.dark.bodyBg) {
  throw new Error(`Dark mode did not change body background: ${results.light.bodyBg}`);
}
if (results.light.surfBg === results.dark.surfBg || results.light.cardBg === results.dark.cardBg) {
  throw new Error(`Dark mode did not change surface/card background: ${JSON.stringify(results)}`);
}
return results;
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        for scheme in ("light", "dark"):
            self.assertGreaterEqual(data[scheme]["bodyAlpha"], 0.99)
            self.assertGreaterEqual(data[scheme]["surfAlpha"], 0.99)
            self.assertGreaterEqual(data[scheme]["cardAlpha"], 0.99)
            self.assertGreaterEqual(data[scheme]["primaryRatio"], 4.5)
            self.assertGreaterEqual(data[scheme]["headingPRatio"], 4.5)
            self.assertGreaterEqual(data[scheme]["surfLabelRatio"], 4.5)
            self.assertGreaterEqual(data[scheme]["descRatio"], 4.5)
        self.assertNotEqual(data["light"]["bodyBg"], data["dark"]["bodyBg"])
        self.assertNotEqual(data["light"]["surfBg"], data["dark"]["surfBg"])
        self.assertNotEqual(data["light"]["cardBg"], data["dark"]["cardBg"])

    def test_tier1_skip_link_keyboard_focus_transfer(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });

await page.keyboard.press("Tab");
const firstFocus = await page.evaluate(() => ({
  tag: document.activeElement?.tagName,
  cls: document.activeElement?.className,
  href: document.activeElement?.getAttribute("href"),
}));
if (!firstFocus.cls?.includes("skip-link")) {
  throw new Error(`Expected .skip-link on first Tab, got ${JSON.stringify(firstFocus)}`);
}
await page.keyboard.press("Enter");
const afterEnter = await page.evaluate(() => ({
  id: document.activeElement?.id,
  tag: document.activeElement?.tagName,
}));
await ctx.close();
if (afterEnter.id !== "main-content") {
  throw new Error(`Expected focus on #main-content, got ${JSON.stringify(afterEnter)}`);
}
return { firstFocus, afterEnter };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(data["afterEnter"]["id"], "main-content")

    def test_tier1_upload_js_file_selection_bibtex_parse_and_record_type_toggle(self) -> None:
        pdf_b64 = base64.b64encode(make_pdf_bytes("Upload JS PDF")).decode("ascii")
        bibtex = make_bibtex_str(
            title="Chromium Parsed Paper",
            author="Zhang, Ming and Lovelace, Ada",
            year="2025",
            journal="Test JS Journal",
            doi="10.1000/js.2025",
        )
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });

await page.setInputFiles("#id_files", {
  name: "chromium_paper.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});

const fileState = await page.evaluate(() => ({
  summary: document.querySelector("#selected-files")?.textContent?.trim(),
  rows: document.querySelectorAll("#per-file-metadata .file-metadata-row").length,
  relPaths: document.querySelector("#relative-paths")?.value,
  clearHidden: document.querySelector("#clear-files")?.hidden,
  titleHidden: document.querySelector('[data-field="title"]')?.hidden,
}));
if (!fileState.summary?.includes("已选择 1 个文件") || fileState.rows !== 1) {
  throw new Error(`File selection JS failed: ${JSON.stringify(fileState)}`);
}
if (fileState.clearHidden || !fileState.titleHidden || fileState.relPaths !== '["chromium_paper.pdf"]') {
  throw new Error(`Unexpected upload UI state after file pick: ${JSON.stringify(fileState)}`);
}

// Toggle record_type -> publication
await page.selectOption("#id_record_type", "publication");
const pubVisible = await page.evaluate(() => ({
  pubHidden: document.querySelector("#publication-fields")?.hidden,
  docDateHidden: document.querySelector('[data-field="document_date"]')?.hidden,
}));
if (pubVisible.pubHidden || !pubVisible.docDateHidden) {
  throw new Error(`Publication toggle failed: ${JSON.stringify(pubVisible)}`);
}

// Parse BibTeX via /bibliography/parse/
await page.fill("#id_bibtex_raw", payload.bibtex);
await page.click("[data-parse-bibtex]");
await page.waitForFunction(() => {
  const s = document.querySelector("[data-bibtex-status]")?.textContent || "";
  return s.includes("已读取") || s.includes("字段已读取");
});
const parsed = await page.evaluate(() => ({
  authors: document.querySelector("#id_authors")?.value,
  year: document.querySelector("#id_publication_year")?.value,
  doi: document.querySelector("#id_doi")?.value,
  journalName: document.querySelector("#id_journal_name")?.value,
  rowTitle: document.querySelector("#per-file-metadata textarea")?.value,
}));
if (!parsed.authors?.includes("Zhang") || parsed.year !== "2025" || parsed.doi !== "10.1000/js.2025") {
  throw new Error(`BibTeX population failed: ${JSON.stringify(parsed)}`);
}

// Toggle back to material
await page.selectOption("#id_record_type", "material");
const matVisible = await page.evaluate(() => ({
  pubHidden: document.querySelector("#publication-fields")?.hidden,
  docDateHidden: document.querySelector('[data-field="document_date"]')?.hidden,
}));
await ctx.close();
if (!matVisible.pubHidden || matVisible.docDateHidden) {
  throw new Error(`Material toggle back failed: ${JSON.stringify(matVisible)}`);
}
if (errors.length) throw new Error(`Console/page errors: ${errors.join("; ")}`);
return { fileState, parsed };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pdfBase64": pdf_b64,
                "bibtex": bibtex,
            },
        )
        self.assertEqual(data["parsed"]["doi"], "10.1000/js.2025")

    def test_tier1_empty_and_404_states_in_chromium(self) -> None:
        from django.conf import settings

        # Use a fresh isolated subprocess server with debug=False so home is completely empty
        # AND custom templates/404.html always renders regardless of --debug.
        sub = IsolatedSubprocessServer(debug=False).start()
        try:
            _seed_staff_in_subprocess_db(sub, "f8_empty_sub")
            # Seed a second user with zero groups via python one-liner
            env = os.environ.copy()
            env.update(
                {
                    "DJANGO_SETTINGS_MODULE": "config.settings",
                    "DB_ENGINE": "sqlite",
                    "SQLITE_PATH": str(sub.db_path),
                    "DATA_ROOT": str(sub.data_root),
                    "STATIC_ROOT": str(sub.static_root),
                }
            )
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import sys, django; sys.path.insert(0, r'{REPO_ROOT}'); django.setup(); "
                    "from tests.e2e.harness import SeedFactory, DEFAULT_E2E_PASSWORD; "
                    "SeedFactory.create_user('f8_nogrp_sub', password=DEFAULT_E2E_PASSWORD, "
                    "must_change_password=False)",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )

            scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
let allow404 = false;
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => {
  if (m.type() === "error" && !allow404) errors.push(m.text());
});

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', "f8_empty_sub");
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const homeEmpty = await page.textContent("main");
if (!homeEmpty.includes("资料库还没有内容")) {
  throw new Error(`Expected empty home state, got: ${homeEmpty}`);
}

await page.goto(`${payload.baseUrl}/?q=notfoundxyz`, { waitUntil: "networkidle" });
const homeFiltered = await page.textContent("main");
if (!homeFiltered.includes("没有符合条件的资料")) {
  throw new Error(`Expected filtered empty home state, got: ${homeFiltered}`);
}

await page.goto(`${payload.baseUrl}/recycle-bin/`, { waitUntil: "networkidle" });
const rbEmpty = await page.textContent("main");
if (!rbEmpty.includes("回收站为空")) {
  throw new Error(`Expected empty recycle bin, got: ${rbEmpty}`);
}

allow404 = true;
const resp404 = await page.goto(`${payload.baseUrl}/materials/999999/`, { waitUntil: "networkidle" });
const title404 = await page.textContent("#error-404-title");
if (resp404.status() !== 404 || !title404?.includes("页面不存在或暂无访问权限")) {
  throw new Error(`Expected custom 404 page, status=${resp404.status()}, title=${title404}`);
}
allow404 = false;

// Check empty /projects/ with user having zero groups
const ctx2 = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page2 = await ctx2.newPage();
await page2.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page2.fill('input[name="username"]', "f8_nogrp_sub");
await page2.fill('input[name="password"]', payload.password);
await Promise.all([
  page2.waitForNavigation({ waitUntil: "networkidle" }),
  page2.click('button[type="submit"]'),
]);
await page2.goto(`${payload.baseUrl}/projects/`, { waitUntil: "networkidle" });
const projEmpty = await page2.textContent("main");
await ctx2.close();
await ctx.close();

if (!projEmpty.includes("暂未分配项目，请联系管理员。")) {
  throw new Error(`Expected empty projects state, got: ${projEmpty}`);
}
if (errors.length) throw new Error(`Errors: ${errors.join("; ")}`);
return { ok: true, debugModeAtRunner: payload.runnerDebug };
"""
            data = _run_chromium_scenario(
                self,
                scenario_js,
                {
                    "baseUrl": sub.base_url,
                    "password": DEFAULT_E2E_PASSWORD,
                    "runnerDebug": bool(settings.DEBUG),
                },
            )
            self.assertTrue(data["ok"])
        finally:
            sub.stop()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value & Edge-Case Browser Tests (>= 5)
    # ------------------------------------------------------------------

    def test_tier2_mobile_manage_table_container_stacked_layout(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

const tableReports = [];
for (const route of ["/manage/users/", "/manage/groups/"]) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const check = await page.evaluate(() => {
    const thead = document.querySelector(".manage-table thead");
    const cells = Array.from(document.querySelectorAll(".manage-table tbody td[data-label]"));
    const maxCellRight = cells.reduce((m, el) => Math.max(m, el.getBoundingClientRect().right), 0);
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      theadDisplay: thead ? getComputedStyle(thead).display : null,
      cellCount: cells.length,
      maxCellRight,
    };
  });
  tableReports.push({ route, ...check });
  if (check.scrollWidth > check.innerWidth) {
    throw new Error(`Mobile overflow on ${route}: ${JSON.stringify(check)}`);
  }
  if (check.theadDisplay !== "none") {
    throw new Error(`Expected stacked table (@container) thead hidden on ${route}: ${JSON.stringify(check)}`);
  }
  if (check.cellCount === 0 || check.maxCellRight > check.innerWidth + 1) {
    throw new Error(`Mobile manage-table cell clipped on ${route}: ${JSON.stringify(check)}`);
  }
}
await ctx.close();
if (errors.length) throw new Error(`Errors: ${errors.join("; ")}`);
return { tableReports };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(len(data["tableReports"]), 2)

    def test_tier2_ime_composition_and_enter_submit_guard(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const cdp = await ctx.newCDPSession(page);
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// 1) /upload/ single-line inputs guard Enter (including during IME composition via upload.js + app-core.js)
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
let uploadSubmitted = false;
await page.exposeFunction("__recordUploadSubmit", () => { uploadSubmitted = true; });
await page.evaluate(() => {
  window.__uploadKeyEvents = [];
  document.querySelector(".material-fields-form")?.addEventListener("submit", () => {
    window.__recordUploadSubmit();
  });
  window.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "id_tags" && e.key === "Enter") {
      window.__uploadKeyEvents.push({
        isTrusted: e.isTrusted,
        isComposing: e.isComposing,
        keyCode: e.keyCode,
        defaultPrevented: e.defaultPrevented,
      });
    }
  });
});

await page.focus("#id_tags");
await cdp.send("Input.imeSetComposition", { text: "ziliao", selectionStart: 6, selectionEnd: 6 });
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyDown",
  key: "Enter",
  code: "Enter",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp",
  key: "Enter",
  code: "Enter",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
await cdp.send("Input.insertText", { text: "资料" });
await page.keyboard.press("Enter");
await page.waitForTimeout(150);

const uploadResult = await page.evaluate(() => ({
  url: new URL(window.location.href).pathname,
  tagsValue: document.querySelector("#id_tags")?.value || "",
  events: window.__uploadKeyEvents || [],
}));
if (uploadSubmitted || uploadResult.url !== "/upload/") {
  throw new Error(`Upload form prematurely submitted: submitted=${uploadSubmitted}, ${JSON.stringify(uploadResult)}`);
}
if (uploadResult.tagsValue !== "资料") {
  throw new Error(`Expected committed IME text on #id_tags, got ${JSON.stringify(uploadResult)}`);
}
const uploadComposingEvt = uploadResult.events.find((e) => e.isTrusted && e.isComposing && e.keyCode === 229);
const uploadPlainEvt = uploadResult.events.find((e) => e.isTrusted && !e.isComposing && e.keyCode === 13);
if (!uploadComposingEvt || !uploadComposingEvt.defaultPrevented) {
  throw new Error(`Upload composing Enter was not defaultPrevented: ${JSON.stringify(uploadResult.events)}`);
}
if (!uploadPlainEvt || !uploadPlainEvt.defaultPrevented) {
  throw new Error(`Upload non-composing Enter was not defaultPrevented by upload.js: ${JSON.stringify(uploadResult.events)}`);
}

// 2) / search input: app-core.js FE-18 must preventDefault() ONLY during active IME composition
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
await page.evaluate(() => {
  window.__searchKeyEvents = [];
  window.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "search-query" && e.key === "Enter") {
      window.__searchKeyEvents.push({
        isTrusted: e.isTrusted,
        isComposing: e.isComposing,
        keyCode: e.keyCode,
        defaultPrevented: e.defaultPrevented,
      });
    }
  });
});

await page.focus("#search-query");
await cdp.send("Input.imeSetComposition", { text: "F8", selectionStart: 2, selectionEnd: 2 });
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyDown",
  key: "Enter",
  code: "Enter",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
await cdp.send("Input.dispatchKeyEvent", {
  type: "keyUp",
  key: "Enter",
  code: "Enter",
  windowsVirtualKeyCode: 229,
  nativeVirtualKeyCode: 229,
});
const domImeCheck = await page.evaluate(() => {
  const q = document.querySelector("#search-query");
  const imeEnter = new KeyboardEvent("keydown", {
    key: "Enter",
    code: "Enter",
    keyCode: 229,
    isComposing: true,
    bubbles: true,
    cancelable: true,
  });
  const dispatchResult = q.dispatchEvent(imeEnter);
  return {
    dispatchResult,
    defaultPrevented: imeEnter.defaultPrevented,
    events: window.__searchKeyEvents || [],
  };
});
await page.waitForTimeout(150);
if (new URL(page.url()).search.includes("q=F8")) {
  throw new Error(`Search navigated prematurely during IME composition: ${page.url()}`);
}
if (domImeCheck.dispatchResult !== false || !domImeCheck.defaultPrevented) {
  throw new Error(`Synthetic IME Enter was not defaultPrevented on #search-query: ${JSON.stringify(domImeCheck)}`);
}
const searchTrustedIme = domImeCheck.events.find((e) => e.isTrusted && e.isComposing && e.keyCode === 229);
if (!searchTrustedIme || !searchTrustedIme.defaultPrevented) {
  throw new Error(`Trusted CDP IME Enter was not defaultPrevented on #search-query: ${JSON.stringify(domImeCheck)}`);
}

// Commit IME text (ends composition) then press non-composing Enter to submit search
await cdp.send("Input.insertText", { text: "F8 Chromium" });
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.keyboard.press("Enter"),
]);
const searchQuery = new URL(page.url()).searchParams.get("q");
await ctx.close();
if (searchQuery !== "F8 Chromium") {
  throw new Error(`Expected search submit after compositionend, got url=${page.url()}`);
}
if (errors.length) throw new Error(`Errors: ${errors.join("; ")}`);
return {
  uploadUrl: uploadResult.url,
  tagsValue: uploadResult.tagsValue,
  searchQuery,
  searchImeDefaultPrevented: searchTrustedIme.defaultPrevented,
};
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
            },
        )
        self.assertEqual(data["uploadUrl"], "/upload/")
        self.assertEqual(data["tagsValue"], "资料")
        self.assertEqual(data["searchQuery"], "F8 Chromium")
        self.assertTrue(data["searchImeDefaultPrevented"])

    def test_tier2_aria_current_page_uniqueness_in_dom(self) -> None:
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

const results = {};
for (const route of payload.routes) {
  await page.goto(`${payload.baseUrl}${route}`, { waitUntil: "networkidle" });
  const active = await page.evaluate(() =>
    Array.from(document.querySelectorAll('nav.main-nav a[aria-current="page"]')).map((a) => ({
      href: a.getAttribute("href"),
      text: a.textContent.trim(),
    }))
  );
  if (active.length !== 1) {
    throw new Error(`Expected exactly 1 aria-current="page" on ${route}, got ${JSON.stringify(active)}`);
  }
  results[route] = active[0];
}
await ctx.close();
if (results["/manage/collections/"].text !== "专题合集") {
  throw new Error(`Wrong aria-current on /manage/collections/: ${JSON.stringify(results["/manage/collections/"])}`);
}
if (results["/manage/users/"].text !== "系统管理") {
  throw new Error(`Wrong aria-current on /manage/users/: ${JSON.stringify(results["/manage/users/"])}`);
}
return results;
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "routes": [
                    "/",
                    "/projects/",
                    "/publications/",
                    "/upload/",
                    "/manage/collections/",
                    "/recycle-bin/",
                    "/system/",
                    "/manage/",
                    "/manage/users/",
                ],
            },
        )
        self.assertEqual(data["/manage/collections/"]["text"], "专题合集")

    def test_tier2_native_dialog_delete_flow_and_preview_button_visibility(self) -> None:

        disposable_pdf, _ = SeedFactory.create_material_with_version(
            title="F8 Dialog Delete Target",
            uploaded_by=self.staff,
            groups=[self.group],
            folder=self.folder,
            file_name="delete_me.pdf",
            file_bytes=make_pdf_bytes("Dialog Delete"),
        )

        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });

await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// 1) BIN detail hides 在线预览 link
await page.goto(`${payload.baseUrl}/materials/${payload.binId}/`, { waitUntil: "networkidle" });
const binCheck = await page.evaluate(() => ({
  previewLinks: Array.from(document.querySelectorAll(".detail-actions a")).filter((a) =>
    a.textContent.includes("在线预览")
  ).length,
  hintText: document.querySelector(".preview-hint")?.textContent?.trim() || "",
}));
if (binCheck.previewLinks !== 0 || !binCheck.hintText.includes("暂不支持在线预览")) {
  throw new Error(`Unexpected preview state on .bin: ${JSON.stringify(binCheck)}`);
}

// 2) PDF detail shows 在线预览 and native <dialog> delete open -> cancel -> confirm
await page.goto(`${payload.baseUrl}/materials/${payload.pdfId}/`, { waitUntil: "networkidle" });
const pdfInit = await page.evaluate(() => ({
  previewLinks: Array.from(document.querySelectorAll(".detail-actions a")).filter((a) =>
    a.textContent.includes("在线预览")
  ).length,
  fallbackExists: Boolean(document.querySelector("[data-delete-fallback]")),
  openBtnHidden: document.querySelector("[data-open-delete-dialog]")?.hidden,
}));
if (pdfInit.previewLinks !== 1 || pdfInit.fallbackExists || pdfInit.openBtnHidden) {
  throw new Error(`Unexpected PDF detail controls: ${JSON.stringify(pdfInit)}`);
}

await page.click("[data-open-delete-dialog]");
const isOpen1 = await page.evaluate(() => document.querySelector("#delete-material-dialog")?.open === true);
if (!isOpen1) throw new Error("Delete dialog failed to open");

await page.click('#delete-material-dialog button[value="cancel"]');
const isOpenAfterCancel = await page.evaluate(
  () => document.querySelector("#delete-material-dialog")?.open === true
);
if (isOpenAfterCancel) throw new Error("Delete dialog stayed open after cancel");

await page.click("[data-open-delete-dialog]");
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('#delete-material-dialog button.danger[type="submit"]'),
]);
const finalPath = new URL(page.url()).pathname;
await ctx.close();
if (errors.length) throw new Error(`Errors: ${errors.join("; ")}`);
return { finalPath };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "binId": self.bin_mat.pk,
                "pdfId": disposable_pdf.pk,
            },
        )
        self.assertEqual(data["finalPath"], "/")
        disposable_pdf.refresh_from_db()
        self.assertIsNotNone(disposable_pdf.deleted_at)

    def test_tier2_fit_title_textarea_resize_time_and_cjk_display_name(self) -> None:
        pdf_b64 = base64.b64encode(make_pdf_bytes("FitTitle PDF")).decode("ascii")
        scenario_js = r"""
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
await page.goto(`${payload.baseUrl}/login/`, { waitUntil: "networkidle" });
await page.fill('input[name="username"]', payload.username);
await page.fill('input[name="password"]', payload.password);
await Promise.all([
  page.waitForNavigation({ waitUntil: "networkidle" }),
  page.click('button[type="submit"]'),
]);

// Check CJK display_name & <time datetime> on /
await page.goto(`${payload.baseUrl}/`, { waitUntil: "networkidle" });
const homeMeta = await page.evaluate(() => ({
  userMenuText: document.querySelector(".user-menu")?.textContent || "",
  homeText: document.querySelector(".material-list")?.textContent || "",
  timeAttrs: Array.from(document.querySelectorAll("time")).map((t) => t.getAttribute("datetime")),
}));
if (!homeMeta.userMenuText.includes("张明") || homeMeta.userMenuText.includes("明 张")) {
  throw new Error(`CJK display_name broken in user menu: ${homeMeta.userMenuText}`);
}
if (!homeMeta.homeText.includes("Ada Lovelace")) {
  throw new Error(`Latin display_name missing on home: ${homeMeta.homeText}`);
}
if (!homeMeta.timeAttrs.length || homeMeta.timeAttrs.some((dt) => !dt || !/^\d{4}-\d{2}-\d{2}T/.test(dt))) {
  throw new Error(`Invalid <time datetime>: ${JSON.stringify(homeMeta.timeAttrs)}`);
}

// Check fitTitle() textarea auto-resize on /upload/
await page.goto(`${payload.baseUrl}/upload/`, { waitUntil: "networkidle" });
await page.setInputFiles("#id_files", {
  name: "resize_test.pdf",
  mimeType: "application/pdf",
  buffer: Buffer.from(payload.pdfBase64, "base64"),
});
const before = await page.evaluate(() => {
  const ta = document.querySelector("#per-file-metadata textarea");
  return ta ? { clientHeight: ta.clientHeight, rows: ta.rows } : { clientHeight: 0, rows: 0 };
});
await page.fill(
  "#per-file-metadata textarea",
  "第一行标题内容\n第二行标题内容\n第三行标题内容\n第四行标题内容\n第五行标题内容"
);
const after = await page.evaluate(() => {
  const ta = document.querySelector("#per-file-metadata textarea");
  return {
    styleAttr: ta.getAttribute("style"),
    rows: ta.rows,
    scrollHeight: ta.scrollHeight,
    clientHeight: ta.clientHeight,
  };
});
await ctx.close();
if (
  after.styleAttr !== null ||
  after.rows <= before.rows ||
  after.clientHeight <= before.clientHeight ||
  after.scrollHeight > after.clientHeight + 4
) {
  throw new Error(`fitTitle() did not auto-resize properly: before=${JSON.stringify(before)}, after=${JSON.stringify(after)}`);
}
return { before, after, timeCount: homeMeta.timeAttrs.length };
"""
        data = _run_chromium_scenario(
            self,
            scenario_js,
            {
                "baseUrl": self.server.base_url,
                "username": self.staff.username,
                "password": DEFAULT_E2E_PASSWORD,
                "pdfBase64": pdf_b64,
            },
        )
        self.assertIsNone(data["after"]["styleAttr"])
        self.assertGreater(data["after"]["rows"], data["before"]["rows"])
        self.assertGreater(data["after"]["clientHeight"], data["before"]["clientHeight"])
        self.assertLessEqual(data["after"]["scrollHeight"], data["after"]["clientHeight"] + 4)
        self.assertGreaterEqual(data["timeCount"], 1)


if __name__ == "__main__":
    unittest.main()
