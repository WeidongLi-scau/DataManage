document.addEventListener("DOMContentLoaded", () => {
  // FE-18: Prevent active IME composition Enter (isComposing / keyCode 229) from submitting any form
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    if (!event.isComposing && event.keyCode !== 229) return;
    const target = event.target;
    if (!(target instanceof HTMLInputElement) || !target.form) return;
    if (["submit", "button", "reset", "file", "checkbox", "radio", "image"].includes(target.type)) return;
    event.preventDefault();
  });

  // Bulk selection count & checkbox sync (home & directory)
  document.querySelectorAll(".bulk-select-form").forEach((form) => {
    const all = form.querySelector("[data-select-page]");
    const countEl = form.querySelector("[data-selection-count]");
    const boxes = Array.from(form.querySelectorAll('[name="materials"]'));
    if (!all || !boxes.length) return;
    const update = () => {
      const count = boxes.filter((box) => box.checked).length;
      all.checked = count === boxes.length;
      all.indeterminate = count > 0 && count < boxes.length;
      if (countEl) countEl.textContent = `已选 ${count} 项`;
      boxes[0]?.setCustomValidity(count ? "" : "请先选择至少一份资料。");
    };
    all.addEventListener("change", () => {
      boxes.forEach((box) => {
        box.checked = all.checked;
      });
      update();
    });
    boxes.forEach((box) => box.addEventListener("change", update));
    update();
  });

  // FE-07: Native modal <dialog> delete confirmation with non-JS <details> fallback
  const openDeleteBtn = document.querySelector("[data-open-delete-dialog]");
  const deleteDialog = document.querySelector("#delete-material-dialog");
  const deleteFallback = document.querySelector("[data-delete-fallback]");
  if (openDeleteBtn && deleteDialog && typeof deleteDialog.showModal === "function") {
    deleteFallback?.remove();
    openDeleteBtn.hidden = false;
    if (!("commandForElement" in HTMLButtonElement.prototype)) {
      openDeleteBtn.addEventListener("click", () => deleteDialog.showModal());
    }
  }

  // FE-17: Accessible password visibility toggle with aria-pressed
  document.querySelectorAll("[data-password-toggle]").forEach((button) => {
    const input = document.getElementById(button.dataset.passwordToggle);
    if (!input) return;
    button.hidden = false;
    button.addEventListener("click", () => {
      const nextVisible = input.type === "password";
      input.type = nextVisible ? "text" : "password";
      button.setAttribute("aria-pressed", String(nextVisible));
    });
  });

  // FE-10: One-click Copy button with HTTP LAN execCommand fallback & live status
  const copyButtons = document.querySelectorAll("[data-copy-target]");
  if (copyButtons.length) {
    copyButtons.forEach((button) => {
      button.hidden = false;
    });

    const timers = new WeakMap();
    let lastMessage = "";

    const legacyCopy = (text) => {
      const previousFocus = document.activeElement;
      const field = Object.assign(document.createElement("textarea"), { value: text });
      field.setAttribute("readonly", "");
      field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
      document.body.append(field);
      field.select();
      try {
        return document.execCommand("copy");
      } finally {
        field.remove();
        previousFocus?.focus({ preventScroll: true });
      }
    };

    const reportCopy = (button, ok) => {
      const statusEl = button.parentElement?.querySelector(".copy-status");
      clearTimeout(timers.get(button));
      button.removeAttribute("data-copied");
      button.removeAttribute("data-failed");
      let message = ok ? "已复制账号与密码" : "复制失败，请手动全选文本框复制";
      if (message === lastMessage) message += "\u00A0";
      lastMessage = message;
      button.setAttribute(ok ? "data-copied" : "data-failed", "");
      if (statusEl) {
        statusEl.textContent = "";
        requestAnimationFrame(() => {
          statusEl.textContent = message;
        });
      }
      timers.set(
        button,
        setTimeout(() => {
          button.removeAttribute("data-copied");
          button.removeAttribute("data-failed");
          if (statusEl) statusEl.textContent = "";
        }, 3000)
      );
    };

    const copyFromTarget = async (button, target) => {
      const text = target.matches("input, textarea") ? target.value : target.innerText.trim();
      if (!text) return;
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(text);
        } else if (!legacyCopy(text)) {
          throw new Error("Copy failed");
        }
        reportCopy(button, true);
      } catch {
        try {
          if (legacyCopy(text)) {
            reportCopy(button, true);
          } else {
            reportCopy(button, false);
          }
        } catch {
          reportCopy(button, false);
        }
      }
    };

    if ("CommandEvent" in window) {
      document.addEventListener(
        "command",
        (event) => {
          if (event.command === "--copy" && event.source && event.target) {
            copyFromTarget(event.source, event.target);
          }
        },
        true
      );
    } else {
      document.addEventListener("click", (event) => {
        if (event.defaultPrevented) return;
        const button = event.target.closest('button[command="--copy"]');
        if (!button) return;
        const targetId = button.getAttribute("commandfor") || button.dataset.copyTarget;
        const target = targetId ? document.getElementById(targetId) : null;
        if (target) copyFromTarget(button, target);
      });
    }
  }
});
