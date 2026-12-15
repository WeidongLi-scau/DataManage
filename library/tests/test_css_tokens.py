"""Enforce CSS design-token discipline across library/static/library/css/*.css."""

from __future__ import annotations

from pathlib import Path
import re

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = REPO_ROOT / "library" / "static" / "library" / "css"
EXCLUDED_FILES = {"pygments.css"}

# Allowed literal values outside :root token blocks
_ALLOWED_GENERIC = {"0", "inherit", "initial", "unset", "revert", "revert-layer", "auto", "none"}
_BARE_LENGTH_RE = re.compile(r"(?<![A-Za-z0-9_-])-?(?:\d+(?:\.\d+)?|\.\d+)(?:px|rem|em|pt|cm|mm|in|ch|ex)\b")
_SPACING_PROPS = frozenset(
    {
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
        "padding-block",
        "padding-block-start",
        "padding-block-end",
        "padding-inline",
        "padding-inline-start",
        "padding-inline-end",
        "margin",
        "margin-top",
        "margin-right",
        "margin-bottom",
        "margin-left",
        "margin-block",
        "margin-block-start",
        "margin-block-end",
        "margin-inline",
        "margin-inline-start",
        "margin-inline-end",
        "gap",
        "row-gap",
        "column-gap",
    }
)
_BARE_DURATION_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:\d+(?:\.\d+)?|\.\d+)m?s\b")
_BARE_INT_RE = re.compile(r"(?<![A-Za-z0-9_-])-?\d+(?:\.\d+)?\b")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _strip_comments_preserve_lines(css: str) -> str:
    return _COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), css)


_PURE_VAR_RE = re.compile(r"var\(\s*--[A-Za-z0-9_-]+\s*\)")


def _strip_pure_vars(val: str) -> str:
    """Strip pure var(--token) references while preserving any fallback values like var(--x, 12px)."""
    return _PURE_VAR_RE.sub("", val)


def _iter_non_token_declarations(css: str):
    """Yield (lineno, selector, prop, value) for declarations outside @layer tokens / bare :root token blocks.

    Uses a brace/semicolon/string/paren-aware scanner so multi-line declarations,
    nested single-line @media rules, and :root[data-density="compact"] rules are all checked.
    """
    cleaned = _strip_comments_preserve_lines(css)
    stack: list[tuple[str, bool]] = []
    buf: list[str] = []
    buf_line = 1
    line = 1
    i = 0
    n = len(cleaned)
    in_str: str | None = None
    paren_depth = 0

    def _emit_decl(chunk: str, decl_line: int):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk or not stack:
            return None
        if stack[-1][1]:
            return None
        prop, val = chunk.split(":", 1)
        prop_s = prop.strip().lower()
        val_s = " ".join(val.split())
        if not re.match(r"^[a-zA-Z_-]+$", prop_s) or prop_s.startswith("--"):
            return None
        sel_chain = " ".join(s[0] for s in stack if s[0] and not s[0].startswith("@"))
        return (decl_line, sel_chain, prop_s, val_s)

    while i < n:
        ch = cleaned[i]
        if ch == "\n":
            line += 1
        if in_str:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(cleaned[i])
                if cleaned[i] == "\n":
                    line += 1
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            if not buf:
                buf_line = line
            in_str = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            if not buf:
                buf_line = line
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0 and ch == "{":
            header = " ".join("".join(buf).split())
            tok_blk = header.startswith("@layer tokens") or any(item[1] for item in stack)
            stack.append((header, tok_blk))
            buf = []
            buf_line = line
            i += 1
            continue
        if paren_depth == 0 and ch == ";":
            emitted = _emit_decl("".join(buf), buf_line)
            if emitted is not None:
                yield emitted
            buf = []
            buf_line = line
            i += 1
            continue
        if paren_depth == 0 and ch == "}":
            emitted = _emit_decl("".join(buf), buf_line)
            if emitted is not None:
                yield emitted
            if stack:
                stack.pop()
            buf = []
            buf_line = line
            i += 1
            continue
        if not buf and ch.isspace():
            i += 1
            continue
        if not buf:
            buf_line = line
        buf.append(ch)
        i += 1


class CSSTokenEnforcementTests(SimpleTestCase):
    def _css_files(self) -> list[Path]:
        return sorted(p for p in CSS_DIR.glob("*.css") if p.name not in EXCLUDED_FILES)

    def test_no_bare_font_weight_font_size_radius_duration_or_z_index(self) -> None:
        violations: list[str] = []
        for css_path in self._css_files():
            css = css_path.read_text(encoding="utf-8")
            self.assertEqual(css.count("{"), css.count("}"), f"{css_path.name} has unbalanced braces")
            for lineno, sel, prop, val in _iter_non_token_declarations(css):
                val_clean = val.replace("!important", "").strip()
                if val_clean in _ALLOWED_GENERIC:
                    continue

                if prop == "font-weight":
                    if _BARE_INT_RE.search(val_clean) or val_clean in {"bold", "bolder", "lighter"}:
                        violations.append(f"{css_path.name}:{lineno} bare font-weight: {val} ({sel})")

                elif prop == "font-size":
                    # Must use var(--fs-*) token (no bare rem/px/em/etc., including in var() fallbacks)
                    val_no_vars = _strip_pure_vars(val_clean)
                    if _BARE_LENGTH_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare font-size: {val} ({sel})")

                elif prop == "font":
                    val_no_vars = _strip_pure_vars(val_clean)
                    if _BARE_LENGTH_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare font shorthand size: {val} ({sel})")

                elif prop == "border-radius" or (prop.startswith("border-") and prop.endswith("-radius")):
                    val_no_vars = _strip_pure_vars(val_clean)
                    if "999px" in val_no_vars or _BARE_LENGTH_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare {prop}: {val} ({sel})")

                elif prop in {"transition", "transition-duration", "transition-timing-function"}:
                    val_no_vars = _strip_pure_vars(val_clean)
                    if _BARE_DURATION_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare {prop} duration: {val} ({sel})")
                    if re.search(r"\bease(?:-(?:in|out|in-out))?\b", val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare {prop} easing: {val} ({sel})")

                elif prop == "z-index":
                    val_no_vars = _strip_pure_vars(val_clean)
                    if _BARE_INT_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare z-index: {val} ({sel})")

                elif prop in _SPACING_PROPS:
                    val_no_vars = _strip_pure_vars(val_clean)
                    if _BARE_LENGTH_RE.search(val_no_vars):
                        violations.append(f"{css_path.name}:{lineno} bare {prop}: {val} ({sel})")

        self.assertEqual(
            violations,
            [],
            "Found bare non-tokenized CSS values:\n" + "\n".join(violations[:40]),
        )

    def test_token_cardinalities_and_hygiene_invariants(self) -> None:
        app_css = (CSS_DIR / "app.css").read_text(encoding="utf-8")
        manage_css = (CSS_DIR / "manage.css").read_text(encoding="utf-8")

        # Strict token scale counts in :root
        fs_tokens = set(re.findall(r"(--fs-\d+)\s*:", app_css))
        fw_tokens = set(re.findall(r"(--fw-[a-z]+)\s*:", app_css))
        dur_tokens = set(re.findall(r"(--dur-\d+)\s*:", app_css))
        z_tokens = set(re.findall(r"(--z-[a-z]+)\s*:", app_css))

        self.assertLessEqual(len(fs_tokens), 6, f"Expected <= 6 --fs-* tokens, got {sorted(fs_tokens)}")
        self.assertLessEqual(len(fw_tokens), 3, f"Expected <= 3 --fw-* tokens, got {sorted(fw_tokens)}")
        self.assertLessEqual(len(dur_tokens), 4, f"Expected <= 4 --dur-* tokens, got {sorted(dur_tokens)}")
        self.assertGreaterEqual(len(z_tokens), 7, f"Expected 7 --z-* tokens, got {sorted(z_tokens)}")

        # No hand-written 999px outside :root token block
        for css_path in self._css_files():
            css = css_path.read_text(encoding="utf-8")
            for lineno, _sel, prop, val in _iter_non_token_declarations(css):
                self.assertNotIn("999px", val, f"{css_path.name}:{lineno} hand-written 999px in {prop}: {val}")

        # No !important on manage.css .status-word font-size
        self.assertNotIn("!important", manage_css, "manage.css must not contain !important")

        # No data:image/svg+xml icons in CSS except --select-chevron-bg
        for css_path in self._css_files():
            css_text = css_path.read_text(encoding="utf-8")
            self.assertNotIn("var(--var(", css_text, f"{css_path.name} contains malformed nested var(--var(")
            for lineno, line in enumerate(css_text.splitlines(), 1):
                if "data:image/svg+xml" in line:
                    self.assertIn(
                        "--select-chevron-bg",
                        line,
                        f"{css_path.name}:{lineno} unexpected data-URI SVG icon (use sprite.svg): {line.strip()[:100]}",
                    )

        # No legacy scattered button classes defined in CSS
        legacy_btn_re = re.compile(
            r"\.(?:table-action-button|card-quick-btn|star-toggle-btn|card-star-btn|"
            r"guide-copy-btn|preview-ann-split-btn|rail-collapse-btn|rail-logout-btn|"
            r"link-button|sch-accent-btn)\b"
        )
        for css_path in self._css_files():
            css_text = _strip_comments_preserve_lines(css_path.read_text(encoding="utf-8"))
            m = legacy_btn_re.search(css_text)
            self.assertIsNone(m, f"{css_path.name} still defines legacy button class {m.group(0) if m else ''}")

        # Same-origin SVG sprite exists with stroke-width="1.5" and ZERO inline <style> (Strict CSP / Gecko safe)
        sprite_path = REPO_ROOT / "library" / "static" / "library" / "icons" / "sprite.svg"
        self.assertTrue(sprite_path.is_file(), "Missing library/static/library/icons/sprite.svg")
        sprite_xml = sprite_path.read_text(encoding="utf-8")
        self.assertIn('stroke-width="1.5"', sprite_xml)
        self.assertNotIn(
            "<style",
            sprite_xml.lower(),
            "sprite.svg must not contain inline <style> (blocked by Strict CSP style-src 'self' in Firefox)",
        )
        sprite_view_ids = set(re.findall(r'<view\b[^>]*\bid="([^"]+)"', sprite_xml))
        for css_path in self._css_files():
            css_text = css_path.read_text(encoding="utf-8")
            for frag in re.findall(r"sprite\.svg#(m-[A-Za-z0-9_-]+)", css_text):
                self.assertIn(
                    frag,
                    sprite_view_ids,
                    f'{css_path.name} references sprite.svg#{frag}, which must exist as a <view id="{frag}"> in sprite.svg',
                )

        # Unified focus ring (Task 2.7): no box-shadow focus rings on :focus* rules
        for css_path in self._css_files():
            css_text = _strip_comments_preserve_lines(css_path.read_text(encoding="utf-8"))
            for m_focus in re.finditer(r"([^{};]*:focus[^{};]*)\{([^{}]+)\}", css_text):
                body = " ".join(m_focus.group(2).split())
                if "box-shadow" in body and "box-shadow: none" not in body:
                    self.fail(f"{css_path.name} uses box-shadow focus ring on {m_focus.group(1).strip()}: {body[:120]}")

        # Stats SVG non-scaling invariant (Task 4.5): preserve 1:1 natural 12px text on mobile
        stats_css = (CSS_DIR / "stats.css").read_text(encoding="utf-8")
        self.assertRegex(stats_css, r"\.stats-svg-chart\s*\{[^}]*max-inline-size:\s*none\s*[;}]")

        # Stacked mobile table rows must reset block-size: auto (including compact density)
        search_css = (CSS_DIR / "search.css").read_text(encoding="utf-8")
        self.assertRegex(
            search_css,
            r':root\[data-density="compact"\]\s+\.material-table\s+tbody\s+tr\s*\{[^}]*block-size:\s*auto\s*[;}]',
        )

        # Publications row must support compact 44px density and keep mobile file-type icon visible
        pub_css = (CSS_DIR / "publications.css").read_text(encoding="utf-8")
        self.assertRegex(
            pub_css, r':root\[data-density="compact"\]\s+\.pub-list\s*>\s*li\s*\{[^}]*min-block-size:\s*2\.75rem'
        )
        self.assertNotRegex(pub_css, r"\.pub-file-badge\s*\{[^}]*display:\s*none")

        # Shared components (.badge-status, .material-row, .density-switch) must NOT live in @layer utilities
        # (where they would override @layer pages rules such as .material-list.is-cards or account.css).
        util_blocks = re.findall(r"@layer utilities\s*\{(.*?)\n\}", app_css, flags=re.S)
        util_no_media = re.sub(
            r"@media\s*\([^)]*\)\s*\{(?:[^{}]|\{[^{}]*\})*\}", "", "\n".join(util_blocks), flags=re.S
        )
        for comp_sel in (".badge-status", ".material-row", ".density-switch"):
            self.assertNotIn(
                comp_sel,
                util_no_media,
                f"Component selector {comp_sel} must live in @layer components, not @layer utilities",
            )

    def test_css_declaration_parser_catches_multiline_var_fallbacks_and_root_attr_rules(self) -> None:
        sample = """
        @layer tokens { :root { --space-2: 0.5rem; } }
        @layer components {
          :root[data-density="compact"] { margin: 12px; }
          .multiline {
            padding:
              10px 20px;
            border-radius: var(--radius-xs, 0.25rem);
            transition-timing-function: ease-in-out;
          }
          @media (min-width: 40rem) { .inline-media { gap: 14px; } }
        }
        """
        decls = [(prop, val) for _, _, prop, val in _iter_non_token_declarations(sample)]
        self.assertIn(("margin", "12px"), decls)
        self.assertIn(("padding", "10px 20px"), decls)
        self.assertIn(("border-radius", "var(--radius-xs, 0.25rem)"), decls)
        self.assertIn(("transition-timing-function", "ease-in-out"), decls)
        self.assertIn(("gap", "14px"), decls)
        self.assertTrue(_BARE_LENGTH_RE.search(_strip_pure_vars("var(--radius-xs, 0.25rem)")))
        self.assertIsNone(_BARE_LENGTH_RE.search(_strip_pure_vars("var(--radius-xs)")))

    def test_no_undefined_css_custom_properties_or_empty_rulesets(self) -> None:
        defined_vars: set[str] = set()
        used_vars: dict[str, set[str]] = {}
        empty_rules: list[str] = []
        sprite_xml = (REPO_ROOT / "library" / "static" / "library" / "icons" / "sprite.svg").read_text(encoding="utf-8")
        defined_symbols = set(re.findall(r'<symbol\b[^>]*\bid="([^"]+)"', sprite_xml))

        for css_path in self._css_files():
            text = _strip_comments_preserve_lines(css_path.read_text(encoding="utf-8"))
            for m in re.finditer(r"(--[A-Za-z0-9_-]+)\s*:", text):
                defined_vars.add(m.group(1))
            for m in re.finditer(r"var\(\s*(--[A-Za-z0-9_-]+)\s*(?:,|\))", text):
                used_vars.setdefault(m.group(1), set()).add(css_path.name)
            for m in re.finditer(r"([^{};]+?)\{\s*\}", text):
                sel = " ".join(m.group(1).split())
                lineno = text[: m.start()].count("\n") + 1
                empty_rules.append(f"{css_path.name}:{lineno} {sel} {{}}")

        js_paths = [
            *(REPO_ROOT / "library" / "static" / "library" / "js").glob("*.js"),
            REPO_ROOT / "library" / "static" / "library" / "vendor" / "pdfjs" / "teaminfo-pdf-viewer.mjs",
        ]
        for js_path in js_paths:
            if not js_path.is_file():
                continue
            js_text = js_path.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"""setProperty\(\s*['"](--[A-Za-z0-9_-]+)['"]""", js_text):
                defined_vars.add(m.group(1))

        undefined = sorted(set(used_vars.keys()) - defined_vars)
        self.assertEqual(
            undefined,
            [],
            "Undefined CSS custom properties referenced: "
            + ", ".join(f"{name} ({', '.join(sorted(used_vars[name]))})" for name in undefined),
        )
        self.assertEqual(empty_rules, [], "Empty CSS rulesets found:\n" + "\n".join(empty_rules))

        # Every static sprite.svg#i-... symbol reference in templates must exist in sprite.svg
        missing_icons: list[str] = []
        for tpl in sorted((REPO_ROOT / "templates").rglob("*.html")):
            tpl_text = tpl.read_text(encoding="utf-8")
            for m in re.finditer(r"""\{%\s*ui_icon\s+['"]([^'"]+)['"]""", tpl_text):
                if m.group(1) not in defined_symbols:
                    missing_icons.append(f"{tpl.relative_to(REPO_ROOT)}:{m.group(1)}")
        self.assertEqual(missing_icons, [], f"Missing sprite.svg symbols: {missing_icons}")

    def test_no_media_rule_shadowed_by_later_base_rule_in_same_layer(self) -> None:
        shadowed: list[str] = []
        for css_path in self._css_files():
            text = _strip_comments_preserve_lines(css_path.read_text(encoding="utf-8"))
            stack: list[tuple[str, int, list[str]]] = []
            buf: list[str] = []
            line = 1
            sel_start_line = 1
            in_str: str | None = None
            paren = 0
            media_rules: list[tuple[int, str, str, str, set[str]]] = []
            base_rules: list[tuple[int, str, str, set[str]]] = []
            i = 0
            n = len(text)
            while i < n:
                ch = text[i]
                if ch == "\n":
                    line += 1
                if in_str:
                    buf.append(ch)
                    if ch == "\\" and i + 1 < n:
                        i += 1
                        buf.append(text[i])
                        if text[i] == "\n":
                            line += 1
                    elif ch == in_str:
                        in_str = None
                    i += 1
                    continue
                if ch in ("'", '"'):
                    if not buf:
                        sel_start_line = line
                    in_str = ch
                    buf.append(ch)
                    i += 1
                    continue
                if ch == "(":
                    paren += 1
                    buf.append(ch)
                    i += 1
                    continue
                if ch == ")":
                    paren = max(0, paren - 1)
                    buf.append(ch)
                    i += 1
                    continue
                if paren == 0 and ch == "{":
                    hdr = " ".join("".join(buf).split())
                    stack.append((hdr, sel_start_line, []))
                    buf = []
                    sel_start_line = line
                    i += 1
                    continue
                if paren == 0 and ch == ";":
                    chunk = " ".join("".join(buf).split())
                    if stack and ":" in chunk:
                        stack[-1][2].append(chunk.split(":", 1)[0].strip().lower())
                    buf = []
                    sel_start_line = line
                    i += 1
                    continue
                if paren == 0 and ch == "}":
                    chunk = " ".join("".join(buf).split())
                    if stack and ":" in chunk:
                        stack[-1][2].append(chunk.split(":", 1)[0].strip().lower())
                    if stack:
                        hdr, sline, props = stack.pop()
                        if props and not hdr.startswith("@"):
                            layers = [s[0] for s in stack if s[0].startswith("@layer")]
                            medias = [s[0] for s in stack if s[0].startswith("@media")]
                            layer = layers[-1] if layers else ""
                            if medias:
                                media_rules.append((sline, layer, " / ".join(medias), hdr, set(props)))
                            else:
                                base_rules.append((sline, layer, hdr, set(props)))
                    buf = []
                    sel_start_line = line
                    i += 1
                    continue
                if not buf and ch.isspace():
                    i += 1
                    continue
                if not buf:
                    sel_start_line = line
                buf.append(ch)
                i += 1

            for ml, mlayer, mcond, msel, mprops in media_rules:
                msels = {s.strip() for s in msel.split(",")}
                for bl, blayer, bsel, bprops in base_rules:
                    if bl > ml and blayer == mlayer:
                        overlap_sels = msels & {s.strip() for s in bsel.split(",")}
                        overlap_props = mprops & bprops
                        if overlap_sels and overlap_props:
                            shadowed.append(
                                f"{css_path.name}:{ml} ({mcond}) {sorted(overlap_sels)} "
                                f"{sorted(overlap_props)} shadowed by base rule at :{bl}"
                            )
        self.assertEqual(shadowed, [], "CSS @media rules shadowed by later base rules:\n" + "\n".join(shadowed))
