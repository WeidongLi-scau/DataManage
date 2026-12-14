(() => {
  const updateResumeRow = (badge, page) => {
    const validPage = Number.isFinite(page) && page > 1;
    if (validPage) {
      badge.textContent = `读至第 ${page} 页 · 续读`;
      badge.hidden = false;
    } else {
      badge.textContent = "";
      badge.hidden = true;
    }

    const row = badge.closest("li, .workbench-item");
    const link = row ? row.querySelector("a[data-resume-link]") : null;
    if (link instanceof HTMLAnchorElement) {
      const rawHref = link.getAttribute("href") || "";
      if (!rawHref) return;
      try {
        const nextUrl = new URL(rawHref, window.location.origin);
        if (validPage) {
          nextUrl.searchParams.set("page", String(page));
          nextUrl.hash = "sec-preview";
        } else {
          nextUrl.searchParams.delete("page");
          if (nextUrl.hash === "#sec-preview") {
            nextUrl.hash = "";
          }
        }
        link.setAttribute("href", `${nextUrl.pathname}${nextUrl.search}${nextUrl.hash}`);
      } catch {
        const basePath = rawHref.split("#")[0].split("?")[0];
        link.setAttribute("href", validPage ? `${basePath}?page=${page}#sec-preview` : basePath);
      }
    }
  };

  const initResumeBadges = () => {
    const badges = document.querySelectorAll("[data-resume-material-id]");
    if (!badges.length) return;

    badges.forEach((badge) => {
      if (badge.dataset.resumeIsPdf !== "1") return;
      const matId = (badge.dataset.resumeMaterialId || "").trim();
      const verId = (badge.dataset.resumeVersionId || "").trim();
      if (!matId || !verId) return;

      const serverTs = Number.parseInt(badge.dataset.resumeTs || "0", 10) || 0;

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
      const localPage = Number.parseInt(String(parsed?.page ?? ""), 10);
      const localTs = Number.parseInt(String(parsed?.ts ?? "0"), 10) || 0;
      if (!Number.isFinite(localPage) || localPage < 1) return;

      if (serverTs === 0) {
        if (localPage > 1) {
          updateResumeRow(badge, localPage);
        }
      } else if (localTs > serverTs) {
        updateResumeRow(badge, localPage);
      }
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initResumeBadges);
  } else {
    initResumeBadges();
  }
})();
