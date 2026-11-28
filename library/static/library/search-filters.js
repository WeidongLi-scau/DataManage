(() => {
  const VIEW_KEY = "teaminfo:view-mode";
  const PRESET_KEY = "teaminfo:saved-filters";

  // 1. Project -> Folder cascading selector
  const group = document.querySelector("#search-group");
  const folder = document.querySelector("#search-folder");
  const status = document.querySelector("#folder-filter-status");
  if (group && folder) {
    const original = Array.from(folder.children, (child) => child.cloneNode(true));
    const update = (announce = false) => {
      const previous = folder.value;
      const options = original.filter(
        (option) => !option.dataset.group || !group.value || option.dataset.group === group.value
      );
      folder.replaceChildren(...options.map((option) => option.cloneNode(true)));
      const retained = Array.from(folder.options).some((option) => option.value === previous);
      folder.value = retained ? previous : "";
      if (announce && previous && !retained && status) {
        status.textContent = "已切换项目，文件夹条件已重置。请选择文件夹后应用筛选。";
        status.hidden = false;
      } else if (status) {
        status.hidden = true;
      }
    };
    group.addEventListener("change", () => update(true));
    update();
  }

  // 2. Compact List vs Card View Switcher
  const viewToggle = document.querySelector("[data-view-toggle]");
  const materialList = document.getElementById("material-results-list");
  if (viewToggle && materialList) {
    viewToggle.hidden = false;
    const buttons = Array.from(viewToggle.querySelectorAll("[data-view-mode]"));
    const applyView = (mode, persist = true) => {
      const resolved = mode === "cards" ? "cards" : "list";
      materialList.classList.toggle("is-cards", resolved === "cards");
      buttons.forEach((btn) => {
        btn.setAttribute("aria-pressed", String(btn.dataset.viewMode === resolved));
      });
      if (persist) {
        try {
          localStorage.setItem(VIEW_KEY, resolved);
        } catch {}
      }
    };
    let initial = "list";
    try {
      if (localStorage.getItem(VIEW_KEY) === "cards") initial = "cards";
    } catch {}
    applyView(initial, false);
    buttons.forEach((btn) => {
      btn.addEventListener("click", () => applyView(btn.dataset.viewMode, true));
    });
  }

  // 3. Saved Filter Presets (localStorage, strictly textContent + query-only links)
  const saveBtn = document.querySelector("[data-save-preset]");
  const presetBar = document.querySelector("[data-saved-presets]");
  const presetList = document.querySelector("[data-preset-list]");
  if (presetBar && presetList) {
    const loadPresets = () => {
      try {
        const parsed = JSON.parse(localStorage.getItem(PRESET_KEY) || "[]");
        return Array.isArray(parsed)
          ? parsed.filter((item) => item && typeof item.label === "string" && typeof item.query === "string")
          : [];
      } catch {
        return [];
      }
    };
    const savePresets = (items) => {
      try {
        localStorage.setItem(PRESET_KEY, JSON.stringify(items.slice(0, 8)));
      } catch {}
    };
    const renderPresets = () => {
      const presets = loadPresets();
      presetList.replaceChildren();
      presetBar.hidden = presets.length === 0;
      presets.forEach((preset, idx) => {
        const chip = document.createElement("span");
        chip.className = "preset-chip";
        const link = document.createElement("a");
        const queryClean = preset.query.replace(/^\?/, "");
        link.href = `${window.location.pathname}?${queryClean}`;
        link.textContent = preset.label;
        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.textContent = "×";
        removeBtn.setAttribute("aria-label", `删除已存筛选 ${preset.label}`);
        removeBtn.addEventListener("click", () => {
          const next = loadPresets();
          next.splice(idx, 1);
          savePresets(next);
          renderPresets();
        });
        chip.append(link, removeBtn);
        presetList.append(chip);
      });
    };

    if (saveBtn) {
      saveBtn.hidden = false;
      saveBtn.addEventListener("click", () => {
        const params = new URLSearchParams(window.location.search);
        params.delete("page");
        const queryStr = params.toString();
        if (!queryStr) return;
        const chips = Array.from(document.querySelectorAll(".filter-chip"))
          .map((el) => el.textContent.replace(/×\s*$/, "").trim())
          .slice(0, 2);
        const defaultLabel = chips.join(" · ").slice(0, 32) || "常用筛选";
        const presets = loadPresets().filter((item) => item.query !== queryStr);
        presets.unshift({ label: defaultLabel, query: queryStr });
        savePresets(presets);
        renderPresets();
        window.TeamInfoUI?.showToast(`已保存筛选组合“${defaultLabel}”`, { level: "success" });
      });
    }
    renderPresets();
  }
})();
