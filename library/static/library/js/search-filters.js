(() => {
  const VIEW_KEY = "teaminfo:view-mode";
  const PRESET_KEY = "teaminfo:saved-filters";

  const getCsrfToken = () => {
    const coreToken = window.TeamInfoCore?.getCsrfToken?.();
    if (coreToken) return coreToken;
    const metaToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content");
    if (metaToken) return metaToken;
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input instanceof HTMLInputElement && input.value ? input.value : "";
  };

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
      if (mobileMq.matches && !mobileFilters.dataset.keepOpen) {
        mobileFilters.open = false;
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

  // 2. Compact List vs Card View Switcher
  const viewToggle = document.querySelector("[data-view-toggle]");
  const materialList = document.getElementById?.("material-results-list");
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
    const presetStorageKey = userId ? `${PRESET_KEY}:u${userId}` : PRESET_KEY;

    const SAVED_FILTER_KEYS = [
      "q",
      "type",
      "category",
      "group",
      "folder",
      "recursive",
      "uploader",
      "after",
      "before",
      "document_after",
      "document_before",
      "collection",
      "record_type",
      "tags",
      "starred",
      "has_file",
      "status",
      "author",
      "author_role",
      "journal",
      "year",
      "volume",
      "issue",
      "doi",
      "sort",
    ];

    const normalizeFilterQuery = (rawQuery) => {
      const source = new URLSearchParams(String(rawQuery || "").replace(/^\?/, ""));
      const cleaned = new URLSearchParams();
      SAVED_FILTER_KEYS.forEach((key) => {
        const values = source.getAll(key);
        const raw = values.length ? values[values.length - 1] : "";
        const trimmed = raw.trim();
        if (trimmed) {
          cleaned.set(key, trimmed.slice(0, 255));
        }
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

    const renderPresets = () => {
      presetList.replaceChildren();
      presetBar.hidden = false;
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
        link.href = `${window.location?.pathname || "/"}?${preset.query}`;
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
                window.TeamInfoUI?.showToast(`已重命名为“${currentPresets[idx].label}”`, { level: "success" });
                return;
              } catch (err) {
                window.TeamInfoUI?.showToast(err.message || "重命名失败", { level: "error" });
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
            if (event.isComposing || event.keyCode === 229) return;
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
        removeBtn.textContent = "×";
        removeBtn.setAttribute("aria-label", `删除已存筛选 ${preset.label}`);
        removeBtn.addEventListener("click", async () => {
          const target = currentPresets[idx];
          currentPresets.splice(idx, 1);
          saveLocalPresets(currentPresets);
          renderPresets();
          if (target?.id) {
            const deleteUrl = target.deleteUrl || `/filters/saved/${target.id}/delete/`;
            try {
              await postServerFilter(deleteUrl, {});
            } catch {
              // Keep local state consistent even if offline
            }
          }
          window.TeamInfoUI?.announce(`已删除筛选组合 ${target?.label || ""}`);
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
        if (event.isComposing || event.keyCode === 229) return;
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
        saving = true;
        try {
          const data = await postServerFilter(saveUrl, {
            name: customName,
            query_string: queryStr,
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
            window.TeamInfoUI?.showToast(`已保存筛选组合“${savedPreset.label}”`, { level: "success" });
            saveSummary?.focus({ preventScroll: true });
          }
        } catch (err) {
          if (err && typeof err.status === "number" && err.status >= 400 && err.status < 500) {
            window.TeamInfoUI?.showToast(err.message || "保存失败", { level: "error" });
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
            window.TeamInfoUI?.showToast(`已保存筛选组合“${customName}”`, { level: "success" });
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
    let lastPointerOptionAt = 0;

    document.addEventListener(
      "pointerdown",
      (event) => {
        const opt = event.target instanceof Element ? event.target.closest(".ui-select-option") : null;
        if (!opt) return;
        const pop = opt.closest(".ui-select-popover");
        if (pop && sortSelect.closest(".ui-select-wrap")?.querySelector(".ui-select-trigger")?.getAttribute("aria-controls") === pop.querySelector('[role="listbox"]')?.id) {
          lastPointerOptionAt = Date.now();
        }
      },
      true
    );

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
      if (sortApplyBtn) sortApplyBtn.hidden = !changed;
      if (changed && Date.now() - lastPointerOptionAt < 400) {
        submitSortForm();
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
      const params = new URLSearchParams();
      if (recordTypeSelect.value) params.set("record_type", recordTypeSelect.value);
      const groupVal = groupSelect?.value || "";
      if (groupVal) params.set("group", groupVal);

      try {
        const resp = await fetch(`${facetsUrl}?${params.toString()}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          signal: facetController.signal,
        });
        if (!resp.ok) return;
        const data = await resp.json();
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
        } else {
          contextualSelect.name = "legal_status";
          contextualSelect.value = "";
          contextualWrap.hidden = true;
        }

        if (contextualTagsWrap && Array.isArray(data.tags)) {
          const titleSpan = document.createElement("span");
          titleSpan.className = "contextual-facet-title";
          titleSpan.textContent = "标签分面：";
          const children = [titleSpan];
          data.tags.slice(0, 12).forEach((tagItem) => {
            const link = document.createElement("a");
            link.className = "tag tag-link facet-tag-link";
            link.href = `?tags=${encodeURIComponent(tagItem.name)}`;
            link.textContent = `${tagItem.name} (${tagItem.count})`;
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
  }
})();
