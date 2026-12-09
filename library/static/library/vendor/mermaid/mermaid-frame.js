/**
 * TeamInfo Offline Mermaid Frame Renderer (MIT wrapper around mermaid v11).
 *
 * Designed to execute ONLY inside an opaque-origin `<iframe sandbox="allow-scripts">`
 * with `securityLevel: "strict"` and `startOnLoad: false`.
 * Zero .style / setAttribute('style', ...) / .cssText writes.
 */
(() => {
  "use strict";

  function resolveMermaidTheme() {
    const attrTheme = (document.documentElement.getAttribute("data-theme") || "").trim().toLowerCase();
    if (attrTheme === "dark") return "dark";
    if (attrTheme === "light") return "default";
    try {
      const params = new URLSearchParams(window.location.search);
      const queryTheme = (params.get("theme") || "").trim().toLowerCase();
      if (queryTheme === "dark") return "dark";
      if (queryTheme === "light") return "default";
    } catch {
      // ignore invalid URL search
    }
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "default";
  }

  function readDiagramSource() {
    const jsonScript = document.querySelector('script[type="application/json"]#mermaid-diagram-source, script[type="application/json"][data-mermaid-source]');
    if (jsonScript) {
      try {
        const parsed = JSON.parse(jsonScript.textContent || "");
        if (typeof parsed === "string") return parsed.trim();
        if (parsed && typeof parsed.source === "string") return parsed.source.trim();
      } catch {
        // fall through to DOM text source
      }
    }
    const sourceEl = document.querySelector("[data-mermaid-source]");
    return sourceEl ? (sourceEl.textContent || "").trim() : "";
  }

  function showRenderError(container, message) {
    const alert = document.createElement("p");
    alert.className = "mermaid-render-error";
    alert.setAttribute("role", "alert");
    alert.textContent = message;
    container.prepend(alert);
  }

  async function renderDiagram() {
    const container =
      document.querySelector("[data-mermaid-container]") ||
      document.getElementById("mermaid-root") ||
      document.body;
    const source = readDiagramSource();
    if (!container || !source || !window.mermaid) return;

    try {
      window.mermaid.initialize({
        startOnLoad: false,
        securityLevel: "strict",
        theme: resolveMermaidTheme(),
      });
      const result = await window.mermaid.render("teaminfo-mermaid-diagram", source);
      const svgText = typeof result === "string" ? result : result?.svg || "";
      if (!svgText) {
        showRenderError(container, "未能生成 Mermaid 图表。");
        return;
      }
      const parsed = new DOMParser().parseFromString(svgText, "image/svg+xml");
      const svgEl = parsed.documentElement;
      if (!svgEl || svgEl.nodeName.toLowerCase() !== "svg" || parsed.querySelector("parsererror")) {
        showRenderError(container, "Mermaid 图表输出解析失败。");
        return;
      }
      const adopted = document.importNode(svgEl, true);
      container.replaceChildren(adopted);
      if (typeof result?.bindFunctions === "function") {
        result.bindFunctions(container);
      }
    } catch {
      showRenderError(container, "Mermaid 图表渲染失败，请检查语法。");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      void renderDiagram();
    });
  } else {
    void renderDiagram();
  }
})();
