(() => {
  const VIEW_KEY = "teaminfo:view-mode";
  const PRESET_KEY = "teaminfo:saved-filters";

  const core = window.TeamInfoCore || {};
  const getCsrfToken = () => window.TeamInfoCore?.getCsrfToken?.() || "";
  const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));
  const showToast = (msg, opts) => (core.showToast || window.TeamInfoUI?.showToast)?.(msg, opts);
  const announceMsg = (msg) => (core.announce || window.TeamInfoUI?.announce)?.(msg);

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
      window.TeamInfoUIControls?.refreshSelect(folder);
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

  // 1b. Responsive mobile secondary filter disclosure
  const mobileFilters = document.querySelector("[data-mobile-filters]");
  if (mobileFilters) {
    if (typeof window.matchMedia === "function") {
      const mobileMq = window.matchMedia("(max-width: 48rem)");
      if (!mobileFilters.dataset.keepOpen) {
        mobileFilters.open = !mobileMq.matches;
      }
      mobileFilters.querySelector("summary")?.addEventListener("click", () => {
        mobileFilters.dataset.userToggled = "1";
      });
      const syncMobileFilters = (mq) => {
        if (!mq.matches) {
          mobileFilters.open = true;
        } else if (!mobileFilters.dataset.keepOpen && !mobileFilters.dataset.userToggled) {
          mobileFilters.open = false;
        }
      };
      if (typeof mobileMq.addEventListener === "function") {
        mobileMq.addEventListener("change", syncMobileFilters);
      }
    }
    mobileFilters.dataset.filtersReady = "1";
  }

  // 2. Compact List / Card / Table / Passages View Switcher (100% No-JS href + instant JS list/card toggle)
  const viewToggle = document.querySelector("[data-view-toggle]");
  const materialList = document.getElementById?.("material-results-list");
  let viewInput = document.querySelector("[data-view-input]");
  const searchFormEl =
    document.getElementById?.("home-search-form") || document.querySelector?.("[data-saved-filter-source-form]") || null;
  const searchQueryInput = document.getElementById?.("search-query") || document.getElementById?.("pub-filter-q") || null;

  // Keep the native GET form for no-script and keyboard submission.
  searchFormEl?.addEventListener("formdata", (event) => {
    const params = event.formData;
    for (const key of new Set(params.keys())) {
      if (params.getAll(key).every((value) => value === "")) params.delete(key);
    }
  });

  const ensurePassageHintEl = () => {
    let hintEl = document.querySelector("[data-passage-empty-hint]");
    if (!hintEl && searchQueryInput) {
      hintEl = document.createElement("p");
      hintEl.className = "search-passage-hint muted";
      hintEl.dataset.passageEmptyHint = "";
      hintEl.setAttribute("role", "status");
      hintEl.setAttribute("aria-live", "polite");
      hintEl.hidden = true;
      const searchBox = searchQueryInput.closest(".search-box");
      if (searchBox && searchBox.parentElement) {
        searchBox.insertAdjacentElement("afterend", hintEl);
      } else {
        searchQueryInput.insertAdjacentElement("afterend", hintEl);
      }
    }
    return hintEl;
  };

  if (searchQueryInput && "value" in searchQueryInput && typeof searchQueryInput.addEventListener === "function") {
    searchQueryInput.addEventListener("input", () => {
      if (String(searchQueryInput.value || "").trim() !== "") {
        const hintEl = document.querySelector("[data-passage-empty-hint]");
        if (hintEl) hintEl.hidden = true;
      }
    });
  }

  if (viewToggle) {
    viewToggle.hidden = false;
    const links = Array.from(viewToggle.querySelectorAll("[data-view-mode]"));
    const urlParams = new URLSearchParams(window.location?.search || "");
    const rawUrlView = (urlParams.get("view") || "").trim().toLowerCase();

    const syncToggleUi = (mode) => {
      const activeKey =
        mode === "card" || mode === "cards"
          ? "cards"
          : mode === "table"
            ? "table"
            : mode === "passage" || mode === "passages"
              ? "passages"
              : "list";
      links.forEach((el) => {
        const isCurrent = el.dataset.viewMode === activeKey;
        el.classList.toggle("is-active", isCurrent);
        if (isCurrent) {
          el.setAttribute("aria-current", "true");
        } else {
          el.removeAttribute("aria-current");
        }
      });
      if (viewInput instanceof HTMLInputElement) {
        if (activeKey === "table") {
          viewInput.value = "table";
          viewInput.disabled = false;
        } else if (activeKey === "passages") {
          viewInput.value = "passages";
          viewInput.disabled = false;
        } else if (activeKey === "cards") {
          viewInput.value = "card";
          viewInput.disabled = false;
        } else {
          viewInput.value = "list";
          viewInput.disabled = true;
        }
      }
    };

    const applyCardOrListView = (mode, { persist = true, syncUrl = false } = {}) => {
      if (!materialList) return;
      const resolved = mode === "card" || mode === "cards" ? "cards" : "list";
      materialList.classList.toggle("is-cards", resolved === "cards");
      syncToggleUi(resolved);
      // One SSR result set serves both layouts. Preserve the active view on every exit.
      const layout = resolved === "cards" ? "card" : "list";
      materialList.querySelectorAll?.("a[href*='?origin='], [data-detail-url]").forEach((link) => {
        const attr = link.hasAttribute("data-detail-url") ? "data-detail-url" : "href";
        const url = new URL(link.getAttribute(attr), window.location.href);
        if (!url.searchParams.has("origin") || url.origin !== window.location.origin) return;
        url.searchParams.set("layout", layout);
        link.setAttribute(attr, url.pathname + url.search + url.hash);
      });
      if (persist) {
        try {
          localStorage.setItem(VIEW_KEY, resolved);
        } catch {}
      }
      if (syncUrl && typeof window.history?.replaceState === "function") {
        const nextUrl = new URL(window.location.href);
        if (resolved === "cards") {
          nextUrl.searchParams.set("view", "card");
        } else {
          nextUrl.searchParams.delete("view");
        }
        window.history.replaceState(null, "", nextUrl.toString());
      }
    };

    if (materialList) {
      let initial = "list";
      if (rawUrlView === "card" || rawUrlView === "cards") {
        initial = "cards";
      } else if (rawUrlView === "list") {
        initial = "list";
      } else {
        try {
          if (localStorage.getItem(VIEW_KEY) === "cards") initial = "cards";
        } catch {}
      }
      applyCardOrListView(initial, { persist: Boolean(rawUrlView), syncUrl: false });
    } else if (rawUrlView === "table") {
      syncToggleUi("table");
    } else if (rawUrlView === "passage" || rawUrlView === "passages") {
      syncToggleUi("passages");
    } else {
      syncToggleUi(rawUrlView || "list");
    }

    links.forEach((el) => {
      el.addEventListener("click", (event) => {
        const mode = el.dataset.viewMode;
        if (mode === "table") {
          return;
        }
        if (mode === "passages") {
          if (searchQueryInput instanceof HTMLInputElement && searchQueryInput.value.trim() === "") {
            event.preventDefault();
            if (viewInput instanceof HTMLInputElement) {
              viewInput.value = "passages";
              viewInput.disabled = false;
            } else if (searchFormEl) {
              const hiddenView = document.createElement("input");
              hiddenView.type = "hidden";
              hiddenView.name = "view";
              hiddenView.value = "passages";
              hiddenView.dataset.viewInput = "";
              searchFormEl.prepend(hiddenView);
              viewInput = hiddenView;
            }
            syncToggleUi("passages");
            const hintEl = ensurePassageHintEl();
            if (hintEl) {
              hintEl.textContent = "请输入关键词后按回车即可按正文段落检索";
              hintEl.hidden = false;
            }
            searchQueryInput.focus({ preventScroll: true });
            if (typeof searchQueryInput.scrollIntoView === "function") {
              searchQueryInput.scrollIntoView({ block: "center", behavior: "smooth" });
            }
          }
          return;
        }
        const hintEl = document.querySelector("[data-passage-empty-hint]");
        if (hintEl) hintEl.hidden = true;
        if (materialList) {
          event.preventDefault();
          applyCardOrListView(mode, { persist: true, syncUrl: true });
        } else {
          try {
            localStorage.setItem(VIEW_KEY, mode === "cards" ? "cards" : "list");
          } catch {}
        }
      });
    });
  }

  // 3. Saved Filter Presets (SSR server-synced + localStorage fallback)
  const saveDisclosure = document.querySelector("[data-save-filter-disclosure]");
  const saveSummary = saveDisclosure?.querySelector("[data-save-preset]");
  const saveForm = saveDisclosure?.querySelector("[data-save-filter-form]");
  const saveNameInput = saveForm?.querySelector("#save-filter-name");
  const saveCancelBtn = saveForm?.querySelector("[data-save-filter-cancel]");
  const presetBar = document.querySelector("[data-saved-presets]");
  const presetList = document.querySelector("[data-preset-list]");
  if (presetBar && presetList) {
    const saveUrl = presetBar.dataset.saveUrl || "/filters/saved/";
    const isServerSynced = presetBar.dataset.serverSynced === "1";
    const userId = presetBar.dataset.userId || "";
    const filterScope = presetBar.dataset.filterScope || "home";
    const presetBaseUrl = presetBar.dataset.baseUrl || window.location?.pathname || "/";
    const presetStorageKey = userId ? `${PRESET_KEY}:u${userId}:${filterScope}` : `${PRESET_KEY}:${filterScope}`;

    const SAVED_FILTER_KEYS = [
      "q",
      "type",
      "group",
      "folder",
      "recursive",
      "category",
      "collection",
      "uploader",
      "tag",
      "tags",
      "record_type",
      "year",
      "year_from",
      "year_to",
      "after",
      "before",
      "document_after",
      "document_before",
      "ext",
      "status",
      "has_file",
      "starred",
      "author",
      "author_role",
      "journal",
      "volume",
      "issue",
      "doi",
      "lifecycle_status",
      "legal_status",
      "project_stage",
      "degree_level",
      "semester",
      "cas_partition",
      "ccf_rank",
      "view",
      "sort",
    ];

    const normalizeFilterQuery = (rawQuery) => {
      const source = new URLSearchParams(String(rawQuery || "").replace(/^\?/, ""));
      const cleaned = new URLSearchParams();
      SAVED_FILTER_KEYS.forEach((key) => {
        const values = source.getAll(key);
        const selected = key === "tag" || key === "tags" ? values : values.slice(-1);
        selected.forEach((value) => {
          if (value.trim()) cleaned.append(key, value.trim().slice(0, 255));
        });
      });
      return cleaned.toString();
    };

    const readSsrPresets = () =>
      Array.from(presetList.querySelectorAll("[data-preset-chip]"))
        .map((el) => {
          const rawQuery = (el.dataset.query || "").replace(/^\?/, "");
          return {
            id: el.dataset.filterId ? Number(el.dataset.filterId) : null,
            label: (el.dataset.label || el.querySelector("a")?.textContent || "").trim(),
            query: normalizeFilterQuery(rawQuery) || rawQuery,
            editUrl: el.dataset.editUrl || "",
            deleteUrl: el.dataset.deleteUrl || "",
            synced: true,
          };
        })
        .filter((item) => item.label && item.query);

    const loadLocalPresets = () => {
      if (isServerSynced && !userId) return [];
      try {
        const parsed = JSON.parse(localStorage.getItem(presetStorageKey) || "[]");
        return Array.isArray(parsed)
          ? parsed
              .filter((item) => item && typeof item.label === "string" && typeof item.query === "string")
              .map((item) => ({
                id: typeof item.id === "number" ? item.id : null,
                label: item.label.trim(),
                query: normalizeFilterQuery(item.query),
                editUrl: typeof item.editUrl === "string" ? item.editUrl : "",
                deleteUrl: typeof item.deleteUrl === "string" ? item.deleteUrl : "",
                synced: Boolean(item.synced),
              }))
              .filter((item) => item.label && item.query)
          : [];
      } catch {
        return [];
      }
    };

    const saveLocalPresets = (items) => {
      if (isServerSynced && !userId) return;
      try {
        localStorage.setItem(presetStorageKey, JSON.stringify(items.slice(0, 20)));
      } catch {}
    };

    let currentPresets = (() => {
      const ssr = readSsrPresets();
      if (!isServerSynced) return loadLocalPresets();
      const local = userId ? loadLocalPresets() : [];
      const ssrQueries = new Set(ssr.map((item) => item.query));
      const unsyncedLocal = local.filter((item) => !item.synced && !ssrQueries.has(item.query));
      const merged = [...ssr, ...unsyncedLocal];
      if (userId) saveLocalPresets(merged);
      return merged;
    })();

    const postServerFilter = async (url, payload) => {
      const token = getCsrfToken();
      const body = new URLSearchParams(payload);
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "Accept": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          ...(token ? { "X-CSRFToken": token } : {}),
        },
        body,
      });
      if (!response.ok) {
        let message = "操作失败";
        try {
          const data = await response.json();
          if (data?.error) message = data.error;
        } catch {}
        const err = new Error(message);
        err.status = response.status;
        throw err;
      }
      return response.json();
    };

    const ACTIVE_FILTER_KEYS = [
      "q",
      "category",
      "group",
      "tags",
      "tag",
      "type",
      "record_type",
      "after",
      "before",
      "document_after",
      "document_before",
      "collection",
      "folder",
      "uploader",
      "starred",
      "has_file",
      "status",
      "lifecycle_status",
      "legal_status",
      "project_stage",
      "degree_level",
      "semester",
      "author",
      "author_role",
      "journal",
      "ext",
      "cas_partition",
      "ccf_rank",
      "year",
      "year_from",
      "year_to",
      "volume",
      "issue",
      "doi",
    ];

    const hasActiveFilters = () => {
      if (presetBar.dataset.hasFilters === "1") return true;
      const params = new URLSearchParams(window.location?.search || "");
      if ((params.get("view") || "").trim().toLowerCase() === "passages") return true;
      if ((params.get("recursive") || "").trim() === "0") return true;
      for (const key of ACTIVE_FILTER_KEYS) {
        if (params.getAll(key).some((v) => String(v || "").trim() !== "")) {
          return true;
        }
      }
      if (searchQueryInput instanceof HTMLInputElement && searchQueryInput.value.trim() !== "") {
        return true;
      }
      if (searchFormEl) {
        for (const name of ACTIVE_FILTER_KEYS) {
          if (name === "q") continue;
          const field = searchFormEl.elements?.namedItem?.(name);
          if (!field) continue;
          if (typeof RadioNodeList !== "undefined" && field instanceof RadioNodeList) {
            for (const node of field) {
              if ("value" in node && String(node.value || "").trim() !== "") return true;
            }
          } else if ("value" in field && String(field.value || "").trim() !== "") {
            return true;
          }
        }
        const recursiveEl = searchFormEl.elements?.namedItem?.("recursive");
        if (recursiveEl && "value" in recursiveEl && String(recursiveEl.value || "").trim() === "0") {
          return true;
        }
      }
      return false;
    };

    const renderPresets = () => {
      presetList.replaceChildren();
      presetBar.hidden = currentPresets.length === 0 && !hasActiveFilters();
      if (currentPresets.length === 0) {
        const emptyHint = document.createElement("span");
        emptyHint.className = "preset-empty-hint muted";
        emptyHint.dataset.presetEmpty = "";
        emptyHint.textContent = "设置筛选条件后可保存为常用视图";
        presetList.append(emptyHint);
        return;
      }
      currentPresets.forEach((preset, idx) => {
        const chip = document.createElement("span");
        chip.className = "preset-chip";
        chip.dataset.presetChip = "";
        chip.dataset.query = preset.query;
        chip.dataset.label = preset.label;
        if (preset.id) chip.dataset.filterId = String(preset.id);

        const link = document.createElement("a");
        link.href = `${presetBaseUrl}?${preset.query}`;
        link.textContent = preset.label;

        const renameBtn = document.createElement("button");
        renameBtn.type = "button";
        renameBtn.className = "preset-chip-action";
        renameBtn.textContent = "重命名";
        renameBtn.setAttribute("aria-label", `重命名筛选组合 ${preset.label}`);
        renameBtn.addEventListener("click", () => {
          if (chip.querySelector(".preset-rename-inline")) return;
          const editor = document.createElement("span");
          editor.className = "preset-rename-inline";
          const input = document.createElement("input");
          input.type = "text";
          input.value = preset.label;
          input.maxLength = 80;
          input.setAttribute("aria-label", `输入筛选组合 ${preset.label} 的新名称`);
          const okBtn = document.createElement("button");
          okBtn.type = "button";
          okBtn.textContent = "保存";
          const cancelBtn = document.createElement("button");
          cancelBtn.type = "button";
          cancelBtn.textContent = "取消";

          const closeEditor = () => renderPresets();
          const commitRename = async () => {
            const nextName = input.value.trim().slice(0, 80);
            if (!nextName) {
              input.focus();
              return;
            }
            if (preset.id) {
              const editUrl = preset.editUrl || `/filters/saved/${preset.id}/edit/`;
              try {
                const data = await postServerFilter(editUrl, { name: nextName });
                currentPresets[idx].label = data?.filter?.name || nextName;
                saveLocalPresets(currentPresets);
                renderPresets();
                showToast(`已重命名为“${currentPresets[idx].label}”`, { level: "success" });
                return;
              } catch (err) {
                showToast(err.message || "重命名失败", { level: "error" });
                return;
              }
            }
            currentPresets[idx].label = nextName;
            saveLocalPresets(currentPresets);
            renderPresets();
          };

          okBtn.addEventListener("click", commitRename);
          cancelBtn.addEventListener("click", closeEditor);
          input.addEventListener("keydown", (event) => {
            if (isImeEvent(event)) return;
            if (event.key === "Enter") {
              event.preventDefault();
              commitRename();
            } else if (event.key === "Escape") {
              event.preventDefault();
              closeEditor();
            }
          });
          editor.append(input, okBtn, cancelBtn);
          chip.replaceChildren(editor);
          input.focus();
          input.select();
        });

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        const spriteUrl =
          document.querySelector('meta[name="ui-sprite-url"]')?.getAttribute("content") || "";
        if (typeof document.createElementNS === "function" && spriteUrl) {
          const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
          svg.setAttribute("class", "icon");
          svg.setAttribute("aria-hidden", "true");
          const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
          use.setAttribute("href", `${spriteUrl}#i-x`);
          svg.append(use);
          removeBtn.append(svg);
        } else {
          removeBtn.textContent = "删除";
        }
        removeBtn.setAttribute("aria-label", `删除已存筛选 ${preset.label}`);
        removeBtn.addEventListener("click", async () => {
          const snapshot = currentPresets.slice();
          const target = currentPresets[idx];
          currentPresets.splice(idx, 1);
          saveLocalPresets(currentPresets);
          renderPresets();
          if (target?.id) {
            const deleteUrl = target.deleteUrl || `/filters/saved/${target.id}/delete/`;
            try {
              await postServerFilter(deleteUrl, {});
            } catch (err) {
              currentPresets = snapshot;
              saveLocalPresets(currentPresets);
              renderPresets();
              showToast(err?.message || "删除已存筛选失败，请稍后重试", { level: "error" });
              return;
            }
          }
          announceMsg(`已删除筛选组合 ${target?.label || ""}`);
        });

        chip.append(link, renameBtn, removeBtn);
        presetList.append(chip);
      });
    };

    const syncUnsyncedToServer = async (preset) => {
      try {
        const data = await postServerFilter(saveUrl, {
          name: preset.label,
          query_string: preset.query,
          scope: filterScope,
          mode: "quick",
        });
        if (data?.filter?.id) {
          preset.id = data.filter.id;
          preset.label = data.filter.name || preset.label;
          preset.query = data.filter.query_string || preset.query;
          preset.editUrl = `/filters/saved/${preset.id}/edit/`;
          preset.deleteUrl = `/filters/saved/${preset.id}/delete/`;
          preset.synced = true;
          currentPresets = currentPresets.filter(
            (item) => item === preset || (item.id !== preset.id && item.query !== preset.query)
          );
          saveLocalPresets(currentPresets);
          renderPresets();
        }
      } catch {
        // Retain localStorage fallback when offline/unavailable
      }
    };

    const computeSuggestedLabel = () => {
      const initialDefault = (saveNameInput?.defaultValue || "").trim();
      if (initialDefault && initialDefault !== "常用筛选") return initialDefault;
      const chips = Array.from(document.querySelectorAll(".filter-chip"))
        .map((el) => el.textContent.replace(/×\s*$/, "").trim())
        .slice(0, 2);
      return chips.join(" · ").slice(0, 32) || "常用筛选";
    };

    if (saveDisclosure && saveForm && saveNameInput) {
      saveDisclosure.addEventListener("toggle", () => {
        if (!saveDisclosure.open) return;
        const currentVal = saveNameInput.value.trim();
        if (!currentVal || currentVal === saveNameInput.defaultValue) {
          saveNameInput.value = computeSuggestedLabel();
        }
        requestAnimationFrame(() => {
          saveNameInput.focus({ preventScroll: true });
          saveNameInput.select();
        });
      });

      saveDisclosure.addEventListener("keydown", (event) => {
        if (isImeEvent(event)) return;
        if (event.key === "Escape" && saveDisclosure.open) {
          event.preventDefault();
          saveDisclosure.open = false;
          saveSummary?.focus({ preventScroll: true });
        }
      });

      saveCancelBtn?.addEventListener("click", () => {
        saveDisclosure.open = false;
        saveSummary?.focus({ preventScroll: true });
      });

      let saving = false;
      saveForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (saving) return;
        const rawQuery = saveForm.querySelector('input[name="query_string"]')?.value || window.location.search;
        const queryStr = normalizeFilterQuery(rawQuery);
        if (!queryStr) return;
        const customName = saveNameInput.value.trim().slice(0, 80);
        if (!customName) {
          saveNameInput.focus();
          return;
        }
        const formScope = saveForm.querySelector?.('input[name="scope"]')?.value || filterScope;
        saving = true;
        try {
          const data = await postServerFilter(saveUrl, {
            name: customName,
            query_string: queryStr,
            scope: formScope,
          });
          if (data?.filter?.id) {
            const savedPreset = {
              id: data.filter.id,
              label: data.filter.name || customName,
              query: data.filter.query_string || queryStr,
              editUrl: `/filters/saved/${data.filter.id}/edit/`,
              deleteUrl: `/filters/saved/${data.filter.id}/delete/`,
              synced: true,
            };
            currentPresets = currentPresets.filter(
              (item) => item.id !== savedPreset.id && item.query !== savedPreset.query
            );
            currentPresets.unshift(savedPreset);
            saveLocalPresets(currentPresets);
            renderPresets();
            saveDisclosure.open = false;
            showToast(`已保存筛选组合“${savedPreset.label}”`, { level: "success" });
            saveSummary?.focus({ preventScroll: true });
          }
        } catch (err) {
          if (err && typeof err.status === "number" && err.status >= 400 && err.status < 500) {
            showToast(err.message || "保存失败", { level: "error" });
            saveNameInput.focus();
            saveNameInput.select();
          } else {
            currentPresets = currentPresets.filter((item) => item.query !== queryStr);
            const fallbackPreset = {
              id: null,
              label: customName,
              query: queryStr,
              editUrl: "",
              deleteUrl: "",
              synced: false,
            };
            currentPresets.unshift(fallbackPreset);
            saveLocalPresets(currentPresets);
            renderPresets();
            saveDisclosure.open = false;
            showToast(`已保存筛选组合“${customName}”`, { level: "success" });
          }
        } finally {
          saving = false;
        }
      });
    }

    renderPresets();
    currentPresets.filter((item) => !item.synced).forEach((item) => syncUnsyncedToServer(item));
  }

  // 4. Home Results Header Sort Control (instant submit on pointer option click; explicit apply button on keyboard change)
  const sortSelect = document.querySelector("select[data-sort-autosubmit]");
  if (typeof HTMLSelectElement !== "undefined" && sortSelect instanceof HTMLSelectElement) {
    const sortForm = sortSelect.form || document.getElementById?.("home-search-form");
    const sortApplyBtn = document.querySelector("[data-sort-apply]");
    const initialSortValue = sortSelect.value;

    const submitSortForm = () => {
      if (!sortForm) return;
      if (typeof sortForm.requestSubmit === "function") {
        sortForm.requestSubmit();
      } else {
        sortForm.submit();
      }
    };

    if (sortApplyBtn) {
      sortApplyBtn.addEventListener("click", submitSortForm);
    }

    sortSelect.addEventListener("change", () => {
      const changed = sortSelect.value !== initialSortValue;
      const source = window.TeamInfoUIControls?.getLastSelectChangeSource?.(sortSelect) || "keyboard";
      if (changed && source === "pointer") {
        if (sortApplyBtn) sortApplyBtn.hidden = true;
        submitSortForm();
        return;
      }
      if (sortApplyBtn) sortApplyBtn.hidden = !changed;
      if (changed) {
        announceMsg("排序方式已更改，请点击“应用排序”确认");
      }
    });
  }

  // 5. Progressive Type-Contextual Facet Refresh on Home Search
  const searchForm = document.getElementById("home-search-form");
  const groupSelect = document.querySelector("#search-group");
  const recordTypeSelect = document.querySelector("[data-record-type-select]");
  const facetsUrl = searchForm?.dataset?.facetsUrl;
  const facetBar = document.querySelector("[data-contextual-facets-bar]");
  const contextualWrap = document.querySelector("[data-contextual-select-wrap]");
  const contextualLabel = document.querySelector("[data-contextual-label]");
  const contextualSelect = document.querySelector("[data-contextual-select]");
  const contextualTagsWrap = document.querySelector("[data-contextual-tags]");
  if (searchForm && recordTypeSelect && facetsUrl && facetBar && contextualWrap && contextualLabel && contextualSelect) {
    let facetController = null;

    async function refreshContextualFacets() {
      if (facetController) facetController.abort();
      facetController = new AbortController();
      const signal = facetController.signal;
      const params = new URLSearchParams();
      if (recordTypeSelect.value) params.set("record_type", recordTypeSelect.value);
      const groupVal = groupSelect?.value || "";
      if (groupVal) params.set("group", groupVal);

      try {
        const resp = await fetch(`${facetsUrl}?${params.toString()}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          signal,
        });
        if (!resp.ok) return;
        const data = await resp.json();
        if (signal.aborted) return;
        const key = data.contextual_key || "";
        const options = Array.isArray(data.contextual_options) ? data.contextual_options : [];
        if (key) {
          contextualLabel.textContent = data.contextual_label || "上下文分面";
          contextualSelect.name = key;
          const allOpt = document.createElement("option");
          allOpt.value = "";
          allOpt.textContent = "全部";
          const opts = [allOpt];
          options.forEach((opt) => {
            const el = document.createElement("option");
            el.value = opt.value;
            el.textContent = `${opt.label} (${opt.count})`;
            opts.push(el);
          });
          contextualSelect.replaceChildren(...opts);
          contextualWrap.hidden = false;
          window.TeamInfoUIControls?.refreshSelect?.(contextualSelect);
        } else {
          contextualSelect.name = "legal_status";
          contextualSelect.value = "";
          contextualWrap.hidden = true;
          window.TeamInfoUIControls?.refreshSelect?.(contextualSelect);
        }

        if (contextualTagsWrap && Array.isArray(data.tags)) {
          const titleSpan = document.createElement("span");
          titleSpan.className = "contextual-facet-title";
          titleSpan.textContent = "标签分面：";
          const children = [titleSpan];
          const baseParams = new URLSearchParams(window.location.search);
          baseParams.delete("page");
          baseParams.delete("locate");
          if (recordTypeSelect.value) {
            baseParams.set("record_type", recordTypeSelect.value);
          } else {
            baseParams.delete("record_type");
          }
          if (groupSelect?.value) {
            baseParams.set("group", groupSelect.value);
          } else {
            baseParams.delete("group");
          }
          const activeRawTags = [...baseParams.getAll("tag"), ...baseParams.getAll("tags")]
            .flatMap((v) => String(v || "").split(/[,，]+/))
            .map((t) => t.trim())
            .filter(Boolean);
          const activeTagList = [];
          const seenActive = new Set();
          activeRawTags.forEach((t) => {
            const k = t.toLowerCase();
            if (!seenActive.has(k)) {
              seenActive.add(k);
              activeTagList.push(t);
            }
          });
          data.tags.slice(0, 8).forEach((tagItem) => {
            const linkParams = new URLSearchParams(baseParams.toString());
            linkParams.delete("tag");
            linkParams.delete("tags");
            const tagCf = String(tagItem.name || "").toLowerCase();
            const isActive = seenActive.has(tagCf);
            const nextTags = isActive
              ? activeTagList.filter((t) => t.toLowerCase() !== tagCf)
              : [...activeTagList, tagItem.name];
            if (nextTags.length) {
              linkParams.set("tags", nextTags.join(", "));
            }
            const link = document.createElement("a");
            link.className = `tag tag-link facet-tag-link${isActive ? " is-active" : ""}`;
            const qs = linkParams.toString();
            link.href = qs ? `?${qs}` : window.location.pathname;
            link.dataset.facetTag = tagItem.name;
            if (isActive) link.setAttribute("aria-current", "true");
            const countSpan = document.createElement("span");
            countSpan.className = "tabular";
            countSpan.textContent = `(${tagItem.count})`;
            link.append(document.createTextNode(`${tagItem.name} `), countSpan);
            children.push(link);
          });
          contextualTagsWrap.replaceChildren(...children);
          contextualTagsWrap.hidden = data.tags.length === 0;
        }

        const hasAny = Boolean(key || (data.tags && data.tags.length) || (data.lifecycle_statuses && data.lifecycle_statuses.length));
        facetBar.hidden = !hasAny;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }

    recordTypeSelect.addEventListener("change", refreshContextualFacets);
    if (groupSelect) {
      groupSelect.addEventListener("change", refreshContextualFacets);
    }

    const lifecycleSelect = document.querySelector("#search-lifecycle-status");
    const facetApplyBtn = document.querySelector("[data-facet-apply]");
    const submitFacetForm = () => {
      if (typeof searchForm.requestSubmit === "function") {
        searchForm.requestSubmit();
      } else {
        searchForm.submit();
      }
    };
    const handleFacetSelectChange = (selectEl) => {
      const source = window.TeamInfoUIControls?.getLastSelectChangeSource?.(selectEl) || "keyboard";
      if (source === "pointer") {
        if (facetApplyBtn) facetApplyBtn.hidden = true;
        submitFacetForm();
        return;
      }
      if (facetApplyBtn) facetApplyBtn.hidden = false;
      announceMsg("筛选条件已更改，请点击“应用筛选”确认");
    };
    if (lifecycleSelect) {
      lifecycleSelect.addEventListener("change", () => handleFacetSelectChange(lifecycleSelect));
    }
    contextualSelect.addEventListener("change", () => handleFacetSelectChange(contextualSelect));
  }
})();
