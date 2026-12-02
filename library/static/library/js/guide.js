(function () {
  "use strict";

  const copyTimers = new WeakMap();
  let lastAnnouncement = "";

  function legacyCopyText(text) {
    const previousFocus = document.activeElement;
    const field = document.createElement("textarea");
    field.value = text;
    field.setAttribute("readonly", "");
    field.className = "clipboard-proxy";
    document.body.appendChild(field);
    field.select();
    try {
      return document.execCommand("copy");
    } catch (_err) {
      return false;
    } finally {
      field.remove();
      if (previousFocus && typeof previousFocus.focus === "function") {
        previousFocus.focus({ preventScroll: true });
      }
    }
  }

  function announceCopyResult(button, ok) {
    const status = button.nextElementSibling;
    const prevTimer = copyTimers.get(button);
    if (prevTimer) window.clearTimeout(prevTimer);

    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    button.textContent = ok ? "已复制" : "复制失败";
    button.setAttribute(ok ? "data-copied" : "data-failed", "");

    if (status && status.classList.contains("guide-copy-status")) {
      let message = ok ? "已复制到剪贴板" : "复制失败，请手动选中复制";
      if (message === lastAnnouncement) message += "\u00A0";
      lastAnnouncement = message;
      status.textContent = "";
      window.requestAnimationFrame(function () {
        status.textContent = message;
      });
    }

    copyTimers.set(
      button,
      window.setTimeout(function () {
        button.removeAttribute("data-copied");
        button.removeAttribute("data-failed");
        button.textContent = "复制";
        if (status && status.classList.contains("guide-copy-status")) {
          status.textContent = "";
        }
      }, 2000)
    );
  }

  async function runGuideCopy(button, target) {
    if (!button || !target) return;
    const text = (target.innerText || target.textContent || "").trim();
    if (!text) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(text);
        announceCopyResult(button, true);
        return;
      }
      announceCopyResult(button, legacyCopyText(text));
    } catch (_err) {
      announceCopyResult(button, legacyCopyText(text));
    }
  }

  function initCopyButtons() {
    if ("CommandEvent" in window) {
      document.addEventListener(
        "command",
        function (event) {
          if (event.command === "--guide-copy" && event.source && event.target) {
            runGuideCopy(event.source, event.target);
          }
        },
        true
      );
      return;
    }

    document.addEventListener("click", function (event) {
      if (event.defaultPrevented) return;
      const button = event.target.closest('button[command="--guide-copy"]');
      if (!button) return;
      const targetId = button.getAttribute("commandfor");
      if (!targetId) return;
      const target = document.getElementById(targetId);
      if (target) runGuideCopy(button, target);
    });
  }

  function initGuideScrollspy() {
    const tocNav = document.querySelector("[data-guide-toc]");
    if (!tocNav) return;
    const links = Array.from(tocNav.querySelectorAll('a[href^="#"]'));
    if (!links.length) return;

    const supportsNative =
      typeof CSS !== "undefined" &&
      typeof CSS.supports === "function" &&
      CSS.supports("scroll-target-group", "auto");

    if (supportsNative) {
      const syncAria = function () {
        let current = null;
        try {
          current = tocNav.querySelector("a:target-current");
        } catch (_err) {
          current = null;
        }
        links.forEach(function (link) {
          if (link === current) {
            link.setAttribute("aria-current", "true");
          } else {
            link.removeAttribute("aria-current");
          }
        });
      };
      syncAria();
      document.addEventListener("scrollend", syncAria, { passive: true });
      return;
    }

    if (typeof IntersectionObserver !== "function") return;
    const linkById = new Map();
    const headings = [];
    links.forEach(function (link) {
      const id = link.getAttribute("href").slice(1);
      const heading = document.getElementById(id);
      if (heading) {
        linkById.set(id, link);
        headings.push(heading);
      }
    });
    if (!headings.length) return;

    const setActive = function (activeId) {
      links.forEach(function (link) {
        const isCurrent = link.getAttribute("href") === "#" + activeId;
        link.classList.toggle("target-current", isCurrent);
        if (isCurrent) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      });
    };

    const observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting && entry.target.id && linkById.has(entry.target.id)) {
            setActive(entry.target.id);
          }
        });
      },
      { rootMargin: "-15% 0px -70% 0px", threshold: 0 }
    );
    headings.forEach(function (heading) {
      observer.observe(heading);
    });
  }

  initCopyButtons();
  initGuideScrollspy();
})();
