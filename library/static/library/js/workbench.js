(() => {
  const initResumeBadges = () => {
    const badges = document.querySelectorAll("[data-resume-material-id]");
    if (!badges.length) return;

    badges.forEach((badge) => {
      if (badge.dataset.resumeIsPdf !== "1") return;
      const matId = (badge.dataset.resumeMaterialId || "").trim();
      const verId = (badge.dataset.resumeVersionId || "").trim();
      if (!matId || !verId) return;

      let raw = null;
      try {
        raw = window.localStorage?.getItem(`teaminfo:pdf-pos:m${matId}:v${verId}`) ?? null;
      } catch {
        return;
      }
      if (!raw) return;

      let parsed = null;
      try {
        parsed = JSON.parse(raw);
      } catch {
        return;
      }
      const page = Number.parseInt(String(parsed?.page ?? ""), 10);
      if (!Number.isFinite(page) || page <= 1) return;

      badge.textContent = `读至第 ${page} 页 · 继续阅读`;
      badge.hidden = false;

      const row = badge.closest("li, .workbench-item");
      const link = row ? row.querySelector("a[data-resume-link]") : null;
      if (link instanceof HTMLAnchorElement) {
        const rawHref = link.getAttribute("href") || "";
        if (!rawHref) return;
        try {
          const nextUrl = new URL(rawHref, window.location.origin);
          nextUrl.searchParams.set("page", String(page));
          nextUrl.hash = "sec-preview";
          link.setAttribute("href", `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`);
        } catch {
          const basePath = rawHref.split("#")[0].split("?")[0];
          link.setAttribute("href", `${basePath}?page=${page}#sec-preview`);
        }
      }
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initResumeBadges);
  } else {
    initResumeBadges();
  }
})();
