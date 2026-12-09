/**
 * TeamInfo Offline KaTeX MathML Renderer (MIT wrapper around katex v0.16).
 *
 * Security & CSP invariants:
 * - Uses KaTeX `output: "mathml"` ONLY (zero inline styles, zero external webfonts).
 * - Zero .style / setAttribute('style', ...) / .cssText writes.
 * - Progressive enhancement: raw TeX remains readable when JS is disabled.
 */
(() => {
  "use strict";

  const MATH_SELECTOR = "[data-katex], .math-inline, .math-display, .arithmatex, code.language-math";

  function stripMathDelimiters(raw) {
    let text = String(raw || "").trim();
    if (!text) return "";
    if (text.startsWith("$$") && text.endsWith("$$") && text.length >= 4) {
      return text.slice(2, -2).trim();
    }
    if (text.startsWith("\\[") && text.endsWith("\\]") && text.length >= 4) {
      return text.slice(2, -2).trim();
    }
    if (text.startsWith("\\(") && text.endsWith("\\)") && text.length >= 4) {
      return text.slice(2, -2).trim();
    }
    if (text.startsWith("$") && text.endsWith("$") && text.length >= 2 && !text.startsWith("$$")) {
      return text.slice(1, -1).trim();
    }
    return text;
  }

  function isDisplayElement(el, rawText) {
    const mode = (el.getAttribute("data-katex") || "").trim().toLowerCase();
    if (mode === "display" || el.getAttribute("data-katex-display") === "true") return true;
    if (mode === "inline" || el.getAttribute("data-katex-display") === "false") return false;
    if (el.classList.contains("math-display")) return true;
    if (el.tagName === "DIV") return true;
    if (el.tagName === "CODE" && el.parentElement && el.parentElement.tagName === "PRE") return true;
    return rawText.startsWith("$$") || rawText.startsWith("\\[");
  }

  function renderMathElement(el) {
    if (!el || el.dataset.katexRendered === "1") return;
    if (!window.katex || typeof window.katex.renderToString !== "function") return;

    const raw = el.getAttribute("data-tex") ?? el.textContent ?? "";
    const tex = stripMathDelimiters(raw);
    if (!tex) return;

    const displayMode = isDisplayElement(el, String(raw).trim());
    let html;
    try {
      html = window.katex.renderToString(tex, {
        displayMode,
        output: "mathml",
        throwOnError: false,
        strict: false,
      });
    } catch {
      return;
    }

    const parsed = new DOMParser().parseFromString(html, "text/html");
    const renderedNode = parsed.body.firstElementChild;
    if (!renderedNode) return;

    const imported = document.importNode(renderedNode, true);
    if (el.tagName === "CODE" && el.parentElement && el.parentElement.tagName === "PRE") {
      const container = document.createElement("div");
      container.className = "katex-block";
      container.setAttribute("data-katex-rendered", "1");
      container.append(imported);
      el.parentElement.replaceWith(container);
      return;
    }

    el.setAttribute("data-katex-rendered", "1");
    el.replaceChildren(imported);
  }

  function renderAllMath(root = document) {
    if (!window.katex || typeof window.katex.renderToString !== "function") return;
    const scope = root && typeof root.querySelectorAll === "function" ? root : document;
    scope.querySelectorAll(MATH_SELECTOR).forEach(renderMathElement);
  }

  document.addEventListener("teaminfo:render-math", (event) => {
    renderAllMath(event?.detail?.root || document);
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => renderAllMath(document));
  } else {
    renderAllMath(document);
  }
})();
