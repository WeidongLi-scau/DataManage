(() => {
  const core = window.TeamInfoCore || {};
  const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));
  const announce = core.announce || (() => {});
  const showToast = (msg, opts = {}) => {
    if (typeof core.showToast === "function") return core.showToast(msg, opts);
    if (typeof window.TeamInfoUI?.showToast === "function") return window.TeamInfoUI.showToast(msg, opts);
    return null;
  };
  const confirmAction = async (opts) => {
    if (typeof core.confirmAction === "function") return core.confirmAction(opts);
    return typeof window.confirm === "function" ? window.confirm(opts.message || "确认执行此操作？") : false;
  };

  // 0. Responsive mobile directory tree disclosure (open on desktop >= 900px, collapsed < 900px)
  const mobileTreeDisclosure = document.querySelector("details[data-mobile-tree]");
  if (mobileTreeDisclosure && typeof window.matchMedia === "function") {
    const narrowMql = window.matchMedia("(max-width: 56.1875rem)");
    const syncTreeDisclosure = (matches) => {
      mobileTreeDisclosure.open = !matches;
    };
    syncTreeDisclosure(narrowMql.matches);
    if (typeof narrowMql.addEventListener === "function") {
      narrowMql.addEventListener("change", (ev) => syncTreeDisclosure(ev.matches));
    }
  }

  // 0b. CSP-clean resizable split pane (discrete presets, localStorage + keyboard + drag snap)
  const layoutEl = document.querySelector(".directory-layout");
  const splitterEl = document.querySelector("[data-tree-splitter]");
  const TREE_SIZE_PRESETS = ["compact", "default", "wide", "extra"];
  const TREE_SIZE_LABELS = {
    compact: "紧凑宽度",
    default: "默认宽度",
    wide: "加宽宽度",
    extra: "超宽宽度",
  };
  const TREE_SIZE_STORAGE_KEY = "teaminfo:dir-tree-size";
  if (layoutEl) {
    const applyTreeSize = (preset, persist = true) => {
      const normalized = TREE_SIZE_PRESETS.includes(preset) ? preset : "default";
      layoutEl.dataset.treeSize = normalized;
      if (splitterEl) {
        const idx = TREE_SIZE_PRESETS.indexOf(normalized);
        splitterEl.setAttribute("aria-valuenow", String(idx));
        splitterEl.setAttribute("aria-valuetext", TREE_SIZE_LABELS[normalized] || normalized);
      }
      if (persist) {
        try {
          window.localStorage?.setItem(TREE_SIZE_STORAGE_KEY, normalized);
        } catch {}
      }
    };
    try {
      const savedPreset = window.localStorage?.getItem(TREE_SIZE_STORAGE_KEY);
      if (savedPreset && TREE_SIZE_PRESETS.includes(savedPreset)) {
        applyTreeSize(savedPreset, false);
      }
    } catch {}

    if (splitterEl) {
      const stepTreeSize = (delta) => {
        const current = layoutEl.dataset.treeSize || "default";
        const idx = Math.max(0, TREE_SIZE_PRESETS.indexOf(current));
        const nextIdx = Math.max(0, Math.min(TREE_SIZE_PRESETS.length - 1, idx + delta));
        if (nextIdx !== idx) {
          applyTreeSize(TREE_SIZE_PRESETS[nextIdx]);
          announce(`目录树宽度已切换为${TREE_SIZE_LABELS[TREE_SIZE_PRESETS[nextIdx]]}`);
        }
      };

      splitterEl.addEventListener("keydown", (event) => {
        if (isImeEvent(event)) return;
        if (event.key === "ArrowLeft" || event.key === "-" || event.key === "_") {
          event.preventDefault();
          stepTreeSize(-1);
        } else if (event.key === "ArrowRight" || event.key === "+" || event.key === "=") {
          event.preventDefault();
          stepTreeSize(1);
        } else if (event.key === "Home") {
          event.preventDefault();
          applyTreeSize("default");
          announce("目录树宽度已重置为默认宽度");
        } else if (event.key === "End") {
          event.preventDefault();
          applyTreeSize("extra");
          announce("目录树宽度已调整为超宽宽度");
        }
      });

      splitterEl.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        splitterEl.classList.add("is-resizing");
        splitterEl.setPointerCapture?.(event.pointerId);

        const snapForX = (clientX) => {
          const rect = layoutEl.getBoundingClientRect();
          const widthPx = clientX - rect.left;
          if (widthPx < 245) return "compact";
          if (widthPx < 315) return "default";
          if (widthPx < 395) return "wide";
          return "extra";
        };

        const onMove = (moveEvent) => {
          applyTreeSize(snapForX(moveEvent.clientX), false);
        };
        const onUp = (upEvent) => {
          splitterEl.classList.remove("is-resizing");
          splitterEl.releasePointerCapture?.(upEvent.pointerId);
          applyTreeSize(snapForX(upEvent.clientX), true);
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
        };
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      });
    }
  }

  // 1. Folder tree branch collapse / expand all + real-time tree filter
  const tree = document.querySelector("#project-folder-tree");
  const button = document.querySelector(".tree-expand-all");
  const toggles = Array.from(tree?.querySelectorAll(".directory-branch-toggle") || []);
  const setExpanded = (toggle, expanded) => {
    const children = document.getElementById(toggle.getAttribute("aria-controls"));
    if (!children) return;
    children.hidden = !expanded;
    toggle.setAttribute("aria-expanded", String(expanded));
  };
  const syncExpandButton = () => {
    if (!button || !toggles.length) return;
    const expanded = toggles.every((toggle) => toggle.getAttribute("aria-expanded") === "true");
    button.setAttribute("aria-expanded", String(expanded));
    button.textContent = expanded ? "收起全部" : "展开全部";
  };
  if (button && toggles.length) {
    toggles.forEach((toggle) => {
      setExpanded(toggle, toggle.dataset.initialExpanded === "true");
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        setExpanded(toggle, toggle.getAttribute("aria-expanded") !== "true");
        syncExpandButton();
      });
    });
    button.hidden = false;
    button.addEventListener("click", () => {
      const expand = button.getAttribute("aria-expanded") !== "true";
      toggles.forEach((toggle) => setExpanded(toggle, expand));
      syncExpandButton();
    });
    syncExpandButton();
  }

  const treeFilterInput = document.querySelector("[data-tree-filter-input]");
  const treeFilterStatus = document.querySelector("[data-tree-filter-status]");
  if (tree && treeFilterInput) {
    const allTreeNodes = Array.from(tree.querySelectorAll("[data-tree-node]"));
    let isComposingTreeFilter = false;

    const applyTreeFilter = () => {
      const q = (treeFilterInput.value || "").trim().toLowerCase();
      if (!q) {
        allTreeNodes.forEach((node) => {
          node.hidden = false;
        });
        toggles.forEach((toggle) => setExpanded(toggle, toggle.dataset.initialExpanded === "true"));
        syncExpandButton();
        if (treeFilterStatus) {
          treeFilterStatus.hidden = true;
          treeFilterStatus.textContent = "";
        }
        return;
      }

      if (mobileTreeDisclosure && !mobileTreeDisclosure.open) {
        mobileTreeDisclosure.open = true;
      }

      let matchCount = 0;
      const walk = (ul) => {
        if (!ul) return false;
        let anyVisible = false;
        Array.from(ul.children).forEach((li) => {
          if (!(li instanceof HTMLElement) || !li.hasAttribute("data-tree-node")) return;
          const nameEl = li.querySelector(":scope > .directory-tree-row .tree-folder-name");
          const nameText = (nameEl?.textContent || "").trim().toLowerCase();
          const selfMatch = nameText.includes(q);
          if (selfMatch) matchCount += 1;

          const childrenWrap = li.querySelector(":scope > .directory-tree-children");
          const childUl = childrenWrap?.querySelector(":scope > ul.directory-tree-list");
          const hasMatchingDescendant = walk(childUl);

          const visible = selfMatch || hasMatchingDescendant;
          li.hidden = !visible;
          if (childrenWrap) {
            const toggle = li.querySelector(":scope > .directory-tree-row .directory-branch-toggle");
            if (toggle) {
              setExpanded(toggle, hasMatchingDescendant);
            } else {
              childrenWrap.hidden = !hasMatchingDescendant;
            }
          }
          if (visible) anyVisible = true;
        });
        return anyVisible;
      };

      const rootUl = tree.querySelector(":scope > ul.directory-tree-list");
      walk(rootUl);
      syncExpandButton();

      if (treeFilterStatus) {
        treeFilterStatus.hidden = false;
        treeFilterStatus.textContent = matchCount ? `匹配 ${matchCount} 个文件夹` : "未找到匹配的文件夹";
      }
    };

    treeFilterInput.addEventListener("compositionstart", () => {
      isComposingTreeFilter = true;
    });
    treeFilterInput.addEventListener("compositionend", () => {
      isComposingTreeFilter = false;
      applyTreeFilter();
    });
    treeFilterInput.addEventListener("input", (event) => {
      if (isComposingTreeFilter || isImeEvent(event)) return;
      applyTreeFilter();
    });
  }

  // 2. Light-dismiss for toolbar-disclosure dropdown menu
  const toolbarDisclosures = Array.from(document.querySelectorAll("details.toolbar-disclosure"));
  if (toolbarDisclosures.length) {
    document.addEventListener("click", (event) => {
      toolbarDisclosures.forEach((details) => {
        if (details.open && !details.contains(event.target)) {
          details.open = false;
        }
      });
    });
    document.addEventListener("keydown", (event) => {
      if (isImeEvent(event)) return;
      if (event.key !== "Escape") return;
      toolbarDisclosures.forEach((details) => {
        if (details.open) {
          details.open = false;
          details.querySelector("summary")?.focus();
        }
      });
    });
  }

  // 3. Progressive reveal of folder batch toolbar only when >= 1 folder is checked
  const folderForm = document.querySelector(".folder-select-form");
  const folderToolbar = folderForm?.querySelector("[data-folder-batch-toolbar]");
  const folderCount = folderForm?.querySelector("[data-folder-selection-count]");
  const folderBoxes = Array.from(folderForm?.querySelectorAll('input[name="folders"]') || []);
  const folderSelectAll = folderForm?.querySelector("[data-select-folders]");
  const folderClearBtn = folderForm?.querySelector("[data-clear-selection]");
  if (folderToolbar && folderBoxes.length) {
    const syncFolderBatch = () => {
      const selected = folderBoxes.filter((box) => box.checked).length;
      folderToolbar.hidden = selected === 0;
      folderToolbar.toggleAttribute("data-folder-batch-open", selected > 0);
      if (folderCount) folderCount.textContent = `已选 ${selected} 个文件夹`;
    };
    folderBoxes.forEach((box) => box.addEventListener("change", syncFolderBatch));
    folderSelectAll?.addEventListener("change", () => {
      window.setTimeout(syncFolderBatch, 0);
    });
    folderClearBtn?.addEventListener("click", () => {
      window.setTimeout(syncFolderBatch, 0);
    });
    syncFolderBatch();
  }

  // 3. In-page Move Materials <dialog>
  const moveModalBtn = document.querySelector("[data-open-move-materials-dialog]");
  const moveFallbackBtn = document.querySelector("[data-fallback-move-materials]");
  const moveDialog = document.getElementById("move-materials-dialog");
  const moveInputsWrap = moveDialog?.querySelector("[data-move-materials-inputs]");
  const moveSummary = moveDialog?.querySelector("[data-move-materials-summary]");
  const materialsForm = document.getElementById("directory-materials-form");
  if (moveModalBtn && moveDialog && moveInputsWrap && materialsForm && typeof moveDialog.showModal === "function") {
    window.TeamInfoCore?.bindLightDismiss?.(moveDialog);
    let lastMoveTrigger = null;
    moveDialog.addEventListener("close", () => {
      if (
        lastMoveTrigger &&
        lastMoveTrigger.isConnected &&
        (!document.activeElement || document.activeElement === document.body || moveDialog.contains(document.activeElement))
      ) {
        lastMoveTrigger.focus();
      }
      lastMoveTrigger = null;
    });
    if (moveFallbackBtn) moveFallbackBtn.hidden = true;
    moveModalBtn.hidden = false;
    moveModalBtn.addEventListener("click", () => {
      const checked = Array.from(materialsForm.querySelectorAll('input[name="materials"]:checked'));
      if (!checked.length) return;
      const hiddenInput = (name, value) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = name;
        input.value = value;
        return input;
      };
      moveInputsWrap.replaceChildren(
        ...checked.flatMap((box) => [
          hiddenInput("materials", box.value),
          hiddenInput(`expected_updated_at_${box.value}`, box.closest("[data-material-id]")?.dataset.updatedToken || ""),
        ])
      );
      if (moveSummary) {
        moveSummary.textContent = `已选择 ${checked.length} 份资料，选择目标文件夹后立即移动（版本历史保留）。`;
      }
      lastMoveTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : moveModalBtn;
      moveDialog.showModal();
    });
  }

  // 4. Direct Drag-and-Drop Files/Folders Upload onto Directory Page
  const dropContainer = document.querySelector("[data-drop-upload-url]");
  const dropOverlay = dropContainer?.querySelector("[data-drop-overlay]");
  const dropProgress = dropContainer?.querySelector("[data-drop-progress]");
  const dropLabel = dropContainer?.querySelector("[data-drop-progress-label]");
  const dropBar = dropContainer?.querySelector("[data-drop-progress-bar]");
  const dropCancel = dropContainer?.querySelector("[data-drop-cancel]");
  const dropRetry = dropContainer?.querySelector("[data-drop-retry]");
  const publicDialog = document.getElementById("drop-public-confirm-dialog");
  const publicForm =
    publicDialog?.querySelector("[data-drop-public-form]") || publicDialog?.querySelector("form[method='dialog']");
  const publicCheckbox = publicDialog?.querySelector("[data-drop-public-checkbox], input[type='checkbox']");
  const publicError = publicDialog?.querySelector("[data-drop-public-error]");

  let isUploading = false;
  if (dropContainer && dropOverlay && dropProgress && window.XMLHttpRequest) {
    let dragDepth = 0;
    let activeXhr = null;
    const activeFetchControllers = new Set();
    let userCancelled = false;
    let lastPayload = null;
    let dropUploadState = null;
    let activeBatchLink = null;
    const isFileDrag = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");

    const getCsrfToken = () =>
      dropContainer.dataset.csrfToken || window.TeamInfoCore?.getCsrfToken?.() || "";

    const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

    const fetchWithAbort = async (url, options = {}) => {
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      if (ctrl) activeFetchControllers.add(ctrl);
      try {
        return await window.fetch(url, {
          ...options,
          ...(ctrl ? { signal: ctrl.signal } : {}),
        });
      } finally {
        if (ctrl) activeFetchControllers.delete(ctrl);
      }
    };

    const computePartSha256 = async (blob) => {
      if (
        typeof window === "undefined" ||
        !window.isSecureContext ||
        !window.crypto?.subtle?.digest ||
        typeof blob?.arrayBuffer !== "function"
      ) {
        return "";
      }
      try {
        const buf = await blob.arrayBuffer();
        const digestBuf = await window.crypto.subtle.digest("SHA-256", buf);
        return Array.from(new Uint8Array(digestBuf))
          .map((b) => b.toString(16).padStart(2, "0"))
          .join("");
      } catch {
        return "";
      }
    };

    const getDropConfig = () => {
      const rawMaxFiles = Number.parseInt(dropContainer.dataset.chunkMaxFiles || "", 10);
      const rawMaxSizeMb = Number.parseInt(dropContainer.dataset.chunkMaxSizeMb || "", 10);
      const rawSingleMax = Number.parseInt(dropContainer.dataset.singleRequestMaxBytes || "", 10);
      const rawMaxChunked = Number.parseInt(dropContainer.dataset.maxChunkedFileBytes || "", 10);
      const rawPartSize = Number.parseInt(dropContainer.dataset.chunkedPartSize || "", 10);
      const chunkMaxFiles = Number.isFinite(rawMaxFiles) && rawMaxFiles > 0 ? rawMaxFiles : 50;
      const chunkMaxSizeMb = Number.isFinite(rawMaxSizeMb) && rawMaxSizeMb > 0 ? rawMaxSizeMb : 200;
      const singleRequestMaxBytes =
        Number.isFinite(rawSingleMax) && rawSingleMax > 0 ? rawSingleMax : 100 * 1024 * 1024;
      const maxChunkedFileBytes =
        Number.isFinite(rawMaxChunked) && rawMaxChunked >= singleRequestMaxBytes
          ? rawMaxChunked
          : 2 * 1024 * 1024 * 1024;
      const chunkedPartSize =
        Number.isFinite(rawPartSize) && rawPartSize >= 1024 * 1024 ? rawPartSize : 20 * 1024 * 1024;
      return {
        isPublicGroup: dropContainer.dataset.groupIsPublic === "1",
        hasPrivateGroups: dropContainer.dataset.hasPrivateGroups === "1",
        chunkMaxFiles,
        chunkMaxBytes: chunkMaxSizeMb * 1024 * 1024,
        singleRequestMaxBytes,
        maxChunkedFileBytes,
        chunkedPartSize,
        chunkedInitUrl: (dropContainer.dataset.chunkedInitUrl || "").trim(),
      };
    };

    const planChunks = (items, chunkMaxFiles, chunkMaxBytes) => {
      const chunks = [];
      let current = [];
      let currentBytes = 0;
      for (const item of items) {
        const fileSize = Math.max(0, Number(item.file?.size) || 0);
        const exceedsCount = current.length >= chunkMaxFiles;
        const exceedsBytes = current.length > 0 && currentBytes + fileSize > chunkMaxBytes;
        if (exceedsCount || exceedsBytes) {
          chunks.push(current);
          current = [];
          currentBytes = 0;
        }
        current.push(item);
        currentBytes += fileSize;
      }
      if (current.length) chunks.push(current);
      return chunks;
    };

    const sanitizeBatchUrl = (rawUrl) => {
      if (typeof rawUrl !== "string") return "";
      const trimmed = rawUrl.trim();
      if (!trimmed) return "";
      if (trimmed.startsWith("/") && !trimmed.startsWith("//")) {
        return trimmed;
      }
      try {
        const base = window.location?.origin || window.location?.href;
        if (!base) return "";
        const parsed = new URL(trimmed, base);
        if (
          (parsed.protocol === "http:" || parsed.protocol === "https:") &&
          parsed.origin === new URL(base).origin
        ) {
          return `${parsed.pathname}${parsed.search}${parsed.hash}`;
        }
      } catch {
        return "";
      }
      return "";
    };

    const clearBatchLink = () => {
      if (activeBatchLink && typeof activeBatchLink.remove === "function") {
        activeBatchLink.remove();
      }
      activeBatchLink = null;
    };

    const renderBatchLink = (batchUrl) => {
      const safeUrl = sanitizeBatchUrl(batchUrl);
      if (!safeUrl || !dropProgress) return;
      clearBatchLink();
      const link = document.createElement("a");
      link.className = "button sm secondary";
      link.href = safeUrl;
      link.setAttribute("href", safeUrl);
      link.setAttribute("data-drop-batch-link", "1");
      link.textContent = "查看批次详情";
      dropProgress.append(link);
      activeBatchLink = link;
    };

    const requestPublicConfirmation = () => {
      if (!publicDialog || typeof publicDialog.showModal !== "function") {
        const confirmed =
          typeof window.confirm === "function"
            ? window.confirm("当前目录属于公共资料组，上传后将对全站所有启用成员公开。确认继续上传？")
            : false;
        return Promise.resolve(Boolean(confirmed));
      }

      if (publicCheckbox) publicCheckbox.checked = false;
      if (publicError) publicError.hidden = true;
      publicDialog.returnValue = "";

      return new Promise((resolve) => {
        let settled = false;
        let confirmedByUser = false;

        const cleanup = () => {
          publicForm?.removeEventListener("submit", onSubmit);
          publicCheckbox?.removeEventListener("change", onCheckboxChange);
          publicDialog.removeEventListener("cancel", onCancel);
          publicDialog.removeEventListener("close", onClose);
        };

        const finish = (value) => {
          if (settled) return;
          settled = true;
          cleanup();
          resolve(value);
        };

        const onCheckboxChange = () => {
          if (publicCheckbox?.checked && publicError) {
            publicError.hidden = true;
          }
        };

        const onSubmit = (ev) => {
          const submitter = ev.submitter;
          if (submitter && submitter.value === "cancel") {
            confirmedByUser = false;
            return;
          }
          if (publicCheckbox && !publicCheckbox.checked) {
            ev.preventDefault();
            if (publicError) publicError.hidden = false;
            publicCheckbox.focus();
            return;
          }
          if (publicError) publicError.hidden = true;
          confirmedByUser = true;
          publicDialog.returnValue = "confirm";
        };

        const onCancel = () => {
          confirmedByUser = false;
        };

        const onClose = () => {
          const approved =
            (confirmedByUser || publicDialog.returnValue === "confirm") &&
            (!publicCheckbox || publicCheckbox.checked);
          publicDialog.returnValue = "";
          finish(approved);
        };

        publicForm?.addEventListener("submit", onSubmit);
        publicCheckbox?.addEventListener("change", onCheckboxChange);
        publicDialog.addEventListener("cancel", onCancel);
        publicDialog.addEventListener("close", onClose);
        publicDialog.showModal();
      });
    };

    const sendChunk = (chunk, { chunkIndex, totalChunks, totalFiles, totalBytes, completedBytes, batchId, confirmedPublic }) =>
      new Promise((resolve) => {
        const fd = new FormData();
        fd.append("csrfmiddlewaretoken", getCsrfToken());
        fd.append("folder", dropContainer.dataset.dropFolderId || "");
        fd.append("groups", dropContainer.dataset.dropGroupId || "");
        fd.append("record_type", "material");
        fd.append("relative_paths", JSON.stringify(chunk.map((item) => item.path)));
        if (confirmedPublic) {
          fd.append("confirm_public", "yes");
        }
        if (batchId !== null && batchId !== undefined && batchId !== "") {
          fd.append("batch_id", String(batchId));
        }
        chunk.forEach((item) => fd.append("files", item.file));

        const chunkBytes = Math.max(
          1,
          chunk.reduce((sum, item) => sum + (Number(item.file?.size) || 0), 0)
        );
        const xhr = new XMLHttpRequest();
        activeXhr = xhr;
        xhr.open("POST", dropContainer.dataset.dropUploadUrl, true);
        xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
        xhr.setRequestHeader("Accept", "application/json");

        xhr.upload.addEventListener("progress", (ev) => {
          if (!ev.lengthComputable || !ev.total || !dropBar || !dropLabel) return;
          const loadedChunk = Math.round((ev.loaded / ev.total) * chunkBytes);
          const overallLoaded = Math.min(totalBytes, completedBytes + loadedChunk);
          const pct = Math.min(100, Math.round((overallLoaded / totalBytes) * 100));
          dropBar.value = pct;
          if (pct >= 100 && chunkIndex >= totalChunks - 1) {
            dropLabel.textContent = "文件已发送，正在保存记录…";
          } else {
            dropLabel.textContent =
              totalChunks > 1
                ? `正在分片上传 ${totalFiles} 个文件（第 ${chunkIndex + 1}/${totalChunks} 批，${pct}%）…`
                : `正在上传 ${totalFiles} 个文件（${pct}%）…`;
          }
        });

        xhr.addEventListener("load", () => {
          activeXhr = null;
          let data = {};
          try {
            data = JSON.parse(xhr.responseText || "{}");
          } catch {
            data = null;
          }
          resolve({ kind: "load", status: xhr.status, data, chunkBytes });
        });

        xhr.addEventListener("error", () => {
          activeXhr = null;
          resolve({ kind: "error", status: xhr.status, data: null, chunkBytes });
        });

        xhr.addEventListener("abort", () => {
          activeXhr = null;
          resolve({ kind: "abort", status: 0, data: null, chunkBytes });
        });

        xhr.send(fd);
      });

    const sendChunkPartXhr = (url, blob, chunkSha256, onProgress) =>
      new Promise((resolve) => {
        const xhr = new XMLHttpRequest();
        activeXhr = xhr;
        xhr.open("PUT", url, true);
        xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
        xhr.setRequestHeader("Accept", "application/json");
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        const csrfToken = getCsrfToken();
        if (csrfToken) xhr.setRequestHeader("X-CSRFToken", csrfToken);
        if (chunkSha256) xhr.setRequestHeader("X-Chunk-Sha256", chunkSha256);

        xhr.upload.addEventListener("progress", (ev) => {
          if (!ev.lengthComputable) return;
          onProgress(Math.min(blob.size || 0, ev.loaded));
        });
        xhr.addEventListener("load", () => {
          if (activeXhr === xhr) activeXhr = null;
          let payload = null;
          try {
            payload = JSON.parse(xhr.responseText || "{}");
          } catch {
            payload = null;
          }
          resolve({ kind: "load", status: xhr.status, retryAfter: xhr.getResponseHeader("Retry-After"), payload });
        });
        xhr.addEventListener("error", () => {
          if (activeXhr === xhr) activeXhr = null;
          resolve({ kind: "error", status: xhr.status || 0, retryAfter: null, payload: null });
        });
        xhr.addEventListener("abort", () => {
          if (activeXhr === xhr) activeXhr = null;
          resolve({ kind: "abort", status: 0, retryAfter: null, payload: null });
        });
        xhr.send(blob);
      });

    const uploadLargeDropEntry = async (largeEntry, state, config) => {
      const csrfToken = getCsrfToken();
      const headersJson = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
      };
      const fileSize = Math.max(0, Number(largeEntry.file?.size) || 0);
      let sessionInfo = null;

      if (largeEntry.chunkSession?.urls?.status_url) {
        try {
          const stResp = await fetchWithAbort(largeEntry.chunkSession.urls.status_url, {
            method: "GET",
            headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
          });
          if (stResp.ok) {
            const stData = await stResp.json().catch(() => null);
            if (stData?.status === "active") {
              sessionInfo = stData;
            } else if (stData?.status === "completed") {
              largeEntry.status = "done";
              largeEntry.chunkSession = null;
              state.totalSuccess += 1;
              state.completedLargeBytes += fileSize;
              if (stData.batch_id) state.currentBatchId = stData.batch_id;
              if (stData.redirect_url || stData.batch_url || stData.material_url) {
                state.currentBatchUrl = stData.redirect_url || stData.batch_url || stData.material_url;
              }
              return { halted: null };
            } else if (stData?.status === "completing") {
              return { halted: "network", message: "分片合并处理中，请稍后重试。" };
            } else {
              largeEntry.chunkSession = null;
            }
          } else if (stResp.status === 404 || stResp.status === 403 || stResp.status === 410) {
            largeEntry.chunkSession = null;
          } else if (stResp.status >= 500 || stResp.status === 429) {
            return { halted: "network" };
          } else {
            largeEntry.chunkSession = null;
          }
        } catch (err) {
          if (err?.name === "AbortError" && userCancelled) return { halted: "abort" };
          return { halted: "network" };
        }
      }

      if (!sessionInfo) {
        const dropFolderId = Number.parseInt(dropContainer.dataset.dropFolderId || "", 10);
        const dropGroupId = Number.parseInt(dropContainer.dataset.dropGroupId || "", 10);
        const metadata = {
          relative_path: largeEntry.path,
          content_type: largeEntry.file?.type || "application/octet-stream",
        };
        if (state.currentBatchId !== null && state.currentBatchId !== undefined) {
          metadata.batch_id = state.currentBatchId;
        }
        const initBody = {
          filename: largeEntry.file.name,
          total_size: fileSize,
          chunk_size: config.chunkedPartSize,
          confirm_public: Boolean(state.confirmedPublic),
          metadata,
        };
        if (Number.isFinite(dropFolderId) && dropFolderId > 0) {
          initBody.folder_id = dropFolderId;
        }
        if (Number.isFinite(dropGroupId) && dropGroupId > 0) {
          initBody.group_id = dropGroupId;
        }
        let initResp;
        try {
          initResp = await fetchWithAbort(config.chunkedInitUrl, {
            method: "POST",
            headers: headersJson,
            body: JSON.stringify(initBody),
          });
        } catch (err) {
          if (err?.name === "AbortError" && userCancelled) return { halted: "abort" };
          return { halted: "network" };
        }
        const initData = await initResp.json().catch(() => null);
        if (!initResp.ok || !initData?.upload_id) {
          if (
            !state.confirmedPublic &&
            (initData?.confirm_public_required ||
              initData?.reason === "public_exposure_confirmation_required" ||
              initData?.field === "confirm_public")
          ) {
            return { halted: "confirm_public" };
          }
          return {
            halted: "error",
            message: initData?.error || `大文件分片初始化失败（HTTP ${initResp.status}），请重试。`,
          };
        }
        sessionInfo = initData;
        largeEntry.chunkSession = {
          uploadId: initData.upload_id,
          urls: initData.urls || {},
          totalChunks: initData.total_chunks,
          chunkSize: initData.chunk_size,
        };
      }

      const urls = sessionInfo.urls || {};
      const totalChunksForFile = Math.max(1, Number(sessionInfo.total_chunks || 1));
      const partSize = Math.max(1, Number(sessionInfo.chunk_size || config.chunkedPartSize));
      const missingChunks = Array.isArray(sessionInfo.missing_chunks)
        ? sessionInfo.missing_chunks
        : Array.from({ length: totalChunksForFile }, (_, i) => i);
      let fileAckBytes = Math.min(fileSize, Number(sessionInfo.received_bytes || 0));

      for (let mIdx = 0; mIdx < missingChunks.length; mIdx += 1) {
        if (userCancelled) return { halted: "abort" };
        const chunkIndex = missingChunks[mIdx];
        const start = chunkIndex * partSize;
        const end = Math.min(fileSize, start + partSize);
        const blob = typeof largeEntry.file.slice === "function" ? largeEntry.file.slice(start, end) : largeEntry.file;
        const partSha = await computePartSha256(blob);
        if (userCancelled) return { halted: "abort" };
        const partUrl = String(urls.part_url_template || "").replace("{chunk_index}", String(chunkIndex));
        const doneCount = totalChunksForFile - missingChunks.length + mIdx;

        let partResult = null;
        for (let attempt = 0; attempt < 4; attempt += 1) {
          if (userCancelled) break;
          partResult = await sendChunkPartXhr(partUrl, blob, partSha, (loaded) => {
            const overall = Math.min(
              state.totalBytes,
              state.completedStandardBytes + state.completedLargeBytes + fileAckBytes + loaded,
            );
            const pct = Math.min(100, Math.round((overall / state.totalBytes) * 100));
            if (dropBar) dropBar.value = pct;
            if (dropLabel) {
              dropLabel.textContent = `正在分片上传 ${largeEntry.file.name}（第 ${doneCount + 1}/${totalChunksForFile} 片，${pct}%）…`;
            }
          });
          if (partResult.kind === "abort") break;
          if (partResult.kind === "load" && partResult.status >= 200 && partResult.status < 300) {
            break;
          }
          const transient =
            partResult.kind === "error" ||
            partResult.status === 429 ||
            partResult.status === 502 ||
            partResult.status === 503 ||
            partResult.status === 504;
          if (!transient || attempt >= 3) break;
          const retryAfterSec = Number.parseInt(String(partResult.retryAfter || ""), 10);
          const backoffMs =
            partResult.status === 429 && Number.isFinite(retryAfterSec) && retryAfterSec > 0
              ? Math.min(10000, retryAfterSec * 1000)
              : Math.min(8000, 600 * Math.pow(2, attempt));
          await sleepMs(backoffMs);
        }

        if (!partResult || partResult.kind === "abort" || userCancelled) {
          return { halted: "abort" };
        }
        if (partResult.kind !== "load" || partResult.status < 200 || partResult.status >= 300) {
          if (partResult.kind === "error" || partResult.status === 429 || partResult.status >= 500) {
            return { halted: "network" };
          }
          if (partResult.status === 404 || partResult.status === 403 || partResult.status === 410) {
            largeEntry.chunkSession = null;
          }
          return {
            halted: "error",
            message: partResult.payload?.error || `分片 ${chunkIndex + 1} 上传失败（HTTP ${partResult.status}），请重试。`,
          };
        }
        fileAckBytes = Math.min(
          fileSize,
          Number(partResult.payload?.received_bytes || fileAckBytes + (blob.size || 0)),
        );
      }

      if (dropLabel) {
        dropLabel.textContent = `所有分片已发送，正在校验并入库 ${largeEntry.file.name}…`;
      }

      const sendCompleteWithRetry = async () => {
        const dupMode = largeEntry.duplicateResolution === "separate" ? "separate" : "";
        const completeBody = JSON.stringify({
          allow_duplicate: dupMode === "separate",
          duplicate_resolution: dupMode,
          confirm_public: Boolean(state.confirmedPublic),
        });
        for (let attempt = 0; attempt <= 3; attempt += 1) {
          if (userCancelled) return { kind: "abort" };
          let resp = null;
          let data = null;
          let retryable = false;
          try {
            resp = await fetchWithAbort(urls.complete_url, {
              method: "POST",
              headers: headersJson,
              body: completeBody,
            });
            data = await resp.json().catch(() => null);
            if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
              retryable = true;
            }
          } catch (err) {
            if (err?.name === "AbortError" && userCancelled) return { kind: "abort" };
            retryable = true;
          }
          if (!retryable) {
            return { kind: "response", resp, data };
          }
          if (urls.status_url) {
            try {
              const stResp = await fetchWithAbort(urls.status_url, {
                method: "GET",
                headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
              });
              const stData = stResp.ok ? await stResp.json().catch(() => null) : null;
              if (stResp.ok && stData?.status === "completed") {
                return { kind: "completed_via_status", data: stData };
              }
              if (stResp.ok && stData?.status === "completing") {
                await sleepMs(600);
                continue;
              }
            } catch (stErr) {
              if (stErr?.name === "AbortError" && userCancelled) return { kind: "abort" };
            }
          }
          if (attempt < 3) {
            await sleepMs(Math.min(5000, 600 * Math.pow(2, attempt)));
            continue;
          }
          return { kind: "network" };
        }
        return { kind: "network" };
      };

      let compOutcome = await sendCompleteWithRetry();
      if (
        compOutcome.kind === "response" &&
        compOutcome.resp?.status === 409 &&
        compOutcome.data?.duplicate_confirmation_required
      ) {
        const dupTitles = (Array.isArray(compOutcome.data.duplicates) ? compOutcome.data.duplicates : [])
          .flatMap((d) => (Array.isArray(d.matches) ? d.matches.map((m) => m.title) : []))
          .filter(Boolean)
          .slice(0, 3);
        const dupPrompt = dupTitles.length
          ? `文件“${largeEntry.file.name}”与已有资料（${dupTitles.join("、")}）内容相同，是否仍作为独立条目继续上传？`
          : `文件“${largeEntry.file.name}”与仓库中已有资料内容相同，是否仍作为独立条目继续上传？`;
        const approved = await confirmAction({
          title: "检测到内容相同的已有资料",
          message: dupPrompt,
          confirmLabel: "创建独立条目并继续",
        });
        if (!approved) {
          largeEntry.status = "duplicate";
          return {
            halted: "duplicate",
            message: compOutcome.data.error || `检测到重复文件“${largeEntry.file.name}”，已暂停入库，点击重试可确认处理。`,
          };
        }
        largeEntry.duplicateResolution = "separate";
        compOutcome = await sendCompleteWithRetry();
      }

      if (compOutcome.kind === "abort") return { halted: "abort" };
      if (compOutcome.kind === "network") return { halted: "network" };

      const finalData = compOutcome.data;
      if (compOutcome.kind === "completed_via_status") {
        largeEntry.status = "done";
        largeEntry.chunkSession = null;
        state.totalSuccess += 1;
        state.completedLargeBytes += fileSize;
        if (finalData?.batch_id) state.currentBatchId = finalData.batch_id;
        if (finalData?.redirect_url || finalData?.batch_url || finalData?.material_url) {
          state.currentBatchUrl = finalData.redirect_url || finalData.batch_url || finalData.material_url;
        }
        return { halted: null };
      }

      const compResp = compOutcome.resp;
      if (!compResp || !compResp.ok || !finalData?.ok) {
        if (
          !state.confirmedPublic &&
          (finalData?.confirm_public_required ||
            finalData?.reason === "public_exposure_confirmation_required" ||
            finalData?.field === "confirm_public")
        ) {
          return { halted: "confirm_public" };
        }
        if (compResp?.status === 404 || compResp?.status === 403 || compResp?.status === 410) {
          largeEntry.chunkSession = null;
        }
        return {
          halted: "error",
          message: finalData?.error || `文件校验合并失败（HTTP ${compResp?.status || 0}），请重试。`,
        };
      }

      largeEntry.status = "done";
      largeEntry.chunkSession = null;
      state.totalSuccess += 1;
      state.completedLargeBytes += fileSize;
      if (finalData.batch_id) state.currentBatchId = finalData.batch_id;
      if (finalData.redirect_url || finalData.batch_url || finalData.material_url) {
        state.currentBatchUrl = finalData.redirect_url || finalData.batch_url || finalData.material_url;
      }
      return { halted: null };
    };

    const uploadDroppedFiles = async (files, paths, { confirmedPublic = false, isRetry = false } = {}) => {
      if (isUploading) return;
      const config = getDropConfig();
      const canResumableChunk = Boolean(config.chunkedInitUrl && typeof window.fetch === "function");

      if (!isRetry) {
        if (!files.length) return;
        dropUploadState = null;

        const effectivePerFileMax = canResumableChunk ? config.maxChunkedFileBytes : config.singleRequestMaxBytes;
        const accepted = [];
        const rejectedNames = [];
        files.forEach((file, idx) => {
          const fileSize = Math.max(0, Number(file?.size) || 0);
          if (fileSize > effectivePerFileMax) {
            rejectedNames.push(file.name);
          } else {
            accepted.push({ file, path: paths[idx] ?? file.name });
          }
        });
        if (rejectedNames.length > 0) {
          const rejectMsg = `以下文件超过单文件大小上限，已跳过：${rejectedNames.slice(0, 4).join("、")}`;
          showToast(rejectMsg, { level: "error" });
          dropProgress.hidden = false;
          if (dropCancel) dropCancel.hidden = true;
          if (dropRetry) dropRetry.hidden = true;
          if (dropLabel) dropLabel.textContent = rejectMsg;
          if (!accepted.length) return;
        }

        if (config.isPublicGroup && config.hasPrivateGroups && !confirmedPublic) {
          const ok = await requestPublicConfirmation();
          if (!ok) {
            lastPayload = {
              files: accepted.map((i) => i.file),
              paths: accepted.map((i) => i.path),
              confirmedPublic: false,
            };
            return;
          }
          confirmedPublic = true;
        }

        const standardItems = accepted.filter(
          (item) =>
            !canResumableChunk ||
            config.singleRequestMaxBytes <= 0 ||
            (Number(item.file?.size) || 0) <= config.singleRequestMaxBytes,
        );
        const largeItems = accepted.filter(
          (item) =>
            canResumableChunk &&
            config.singleRequestMaxBytes > 0 &&
            (Number(item.file?.size) || 0) > config.singleRequestMaxBytes,
        );

        dropUploadState = {
          files: accepted.map((i) => i.file),
          paths: accepted.map((i) => i.path),
          standardChunks: planChunks(standardItems, config.chunkMaxFiles, config.chunkMaxBytes),
          nextStandardIdx: 0,
          failedChunkIndices: new Set(),
          largeEntries: largeItems.map((item) => ({
            file: item.file,
            path: item.path,
            status: "queued",
            chunkSession: null,
            duplicateResolution: "",
          })),
          currentBatchId: null,
          currentBatchUrl: "",
          totalFiles: accepted.length,
          totalBytes: Math.max(
            1,
            accepted.reduce((sum, item) => sum + (Number(item.file?.size) || 0), 0),
          ),
          completedStandardBytes: 0,
          completedLargeBytes: 0,
          totalSuccess: 0,
          totalFailed: 0,
          confirmedPublic,
        };
        lastPayload = {
          files: dropUploadState.files,
          paths: dropUploadState.paths,
          confirmedPublic,
        };
      } else {
        if (!dropUploadState) {
          await uploadDroppedFiles(files, paths, { confirmedPublic, isRetry: false });
          return;
        }
        if (confirmedPublic) {
          dropUploadState.confirmedPublic = true;
        }
      }

      const state = dropUploadState;
      const totalChunks = state.standardChunks.length;

      isUploading = true;
      userCancelled = false;
      clearBatchLink();
      dropProgress.hidden = false;
      if (dropRetry) dropRetry.hidden = true;
      if (dropCancel) dropCancel.hidden = false;
      const initialPct = Math.min(
        100,
        Math.round(((state.completedStandardBytes + state.completedLargeBytes) / state.totalBytes) * 100),
      );
      if (dropBar) dropBar.value = initialPct;
      if (dropLabel) {
        dropLabel.textContent =
          totalChunks > 1
            ? `正在分片上传 ${state.totalFiles} 个文件（第 ${Math.min(state.nextStandardIdx + 1, totalChunks)}/${totalChunks} 批，${initialPct}%）…`
            : state.largeEntries.length > 0 && totalChunks === 0
              ? `正在准备大文件分片上传 ${state.largeEntries.length} 个文件（${initialPct}%）…`
              : `正在上传 ${state.totalFiles} 个文件到当前${dropContainer.dataset.dropFolderId ? "目录" : "项目"}（${initialPct}%）…`;
      }

      let haltedReason = null;
      let lastErrorMessage = "";
      let needsPublicConfirmRetry = false;

      const indicesToRun = [];
      for (let idx = 0; idx < totalChunks; idx += 1) {
        if (state.failedChunkIndices.has(idx) || idx >= state.nextStandardIdx) {
          indicesToRun.push(idx);
        }
      }

      for (const chunkIndex of indicesToRun) {
        if (userCancelled) {
          haltedReason = "abort";
          break;
        }
        const outcome = await sendChunk(state.standardChunks[chunkIndex], {
          chunkIndex,
          totalChunks,
          totalFiles: state.totalFiles,
          totalBytes: state.totalBytes,
          completedBytes: state.completedStandardBytes + state.completedLargeBytes,
          batchId: state.currentBatchId,
          confirmedPublic: state.confirmedPublic,
        });

        state.nextStandardIdx = Math.max(state.nextStandardIdx, chunkIndex + 1);

        if (outcome.kind === "abort") {
          state.failedChunkIndices.add(chunkIndex);
          haltedReason = "abort";
          break;
        }
        if (outcome.kind === "error") {
          state.failedChunkIndices.add(chunkIndex);
          haltedReason = "network";
          break;
        }
        const { status, data, chunkBytes } = outcome;
        if (!data || typeof data !== "object") {
          state.failedChunkIndices.add(chunkIndex);
          haltedReason = "error";
          lastErrorMessage = `上传失败（HTTP ${status}），请重试。`;
          break;
        }
        if (data.batch_id) {
          state.currentBatchId = data.batch_id;
        }
        if (data.batch_url) {
          state.currentBatchUrl = data.batch_url;
        }
        if (status >= 200 && status < 300) {
          state.failedChunkIndices.delete(chunkIndex);
          state.completedStandardBytes += chunkBytes;
          state.totalSuccess += Number(data.success_count || 0);
          state.totalFailed += Number(data.failed_count || 0);
          if (dropBar) {
            dropBar.value = Math.min(
              100,
              Math.round(((state.completedStandardBytes + state.completedLargeBytes) / state.totalBytes) * 100),
            );
          }
          continue;
        }
        state.failedChunkIndices.add(chunkIndex);
        if (data.confirm_public_required && !state.confirmedPublic) {
          needsPublicConfirmRetry = true;
          haltedReason = "confirm_public";
          break;
        }
        state.totalSuccess += Number(data.success_count || 0);
        state.totalFailed += Number(data.failed_count || 0);
        haltedReason = "error";
        lastErrorMessage = (Array.isArray(data.errors) ? data.errors : []).join("；") || `上传失败（HTTP ${status}），请重试。`;
        break;
      }

      if (!haltedReason && state.largeEntries.length > 0) {
        for (const largeEntry of state.largeEntries) {
          if (largeEntry.status === "done") continue;
          if (userCancelled) {
            haltedReason = "abort";
            break;
          }
          const largeOutcome = await uploadLargeDropEntry(largeEntry, state, config);
          if (largeOutcome.halted) {
            if (largeOutcome.halted === "confirm_public") {
              needsPublicConfirmRetry = true;
              haltedReason = "confirm_public";
            } else {
              haltedReason = largeOutcome.halted;
              if (largeOutcome.message) lastErrorMessage = largeOutcome.message;
            }
            break;
          }
        }
      }

      isUploading = false;
      activeXhr = null;
      activeFetchControllers.clear();
      if (dropCancel) dropCancel.hidden = true;

      if (needsPublicConfirmRetry) {
        const ok = await requestPublicConfirmation();
        if (ok) {
          await uploadDroppedFiles(state.files, state.paths, { confirmedPublic: true, isRetry: true });
          return;
        }
        if (dropLabel) dropLabel.textContent = "已取消上传至公共资料组。";
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "abort") {
        if (dropLabel) dropLabel.textContent = "已取消拖拽上传。";
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "network") {
        if (dropLabel) dropLabel.textContent = lastErrorMessage || "网络中断，点击重试重新上传。";
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "duplicate") {
        const dupMsg = lastErrorMessage || "检测到内容相同的已有资料，请确认后重试。";
        if (dropLabel) dropLabel.textContent = dupMsg;
        showToast(dupMsg, { level: "warning" });
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "error") {
        if (dropLabel) dropLabel.textContent = lastErrorMessage || "上传未完成，请重试。";
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (state.totalSuccess > 0 && state.totalFailed === 0) {
        if (dropBar) dropBar.value = 100;
        if (dropLabel) {
          dropLabel.textContent = `上传完成：${state.totalSuccess} 个成功，正在刷新目录…`;
        }
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        dropUploadState = null;
        window.location.reload();
        return;
      }

      if (state.totalSuccess > 0 && state.totalFailed > 0) {
        if (dropBar) dropBar.value = 100;
        if (dropLabel) {
          dropLabel.textContent = `部分完成：${state.totalSuccess} 个成功，${state.totalFailed} 个失败，请刷新目录或查看批次详情。`;
        }
        if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (dropLabel) {
        dropLabel.textContent = lastErrorMessage || "上传未完成，请重试。";
      }
      if (state.currentBatchUrl) renderBatchLink(state.currentBatchUrl);
      if (dropRetry) dropRetry.hidden = false;
    };

    dropCancel?.addEventListener("click", () => {
      userCancelled = true;
      activeXhr?.abort();
      activeFetchControllers.forEach((ctrl) => ctrl.abort());
      activeFetchControllers.clear();
    });
    dropRetry?.addEventListener("click", () => {
      if (dropUploadState) {
        uploadDroppedFiles(dropUploadState.files, dropUploadState.paths, {
          confirmedPublic: Boolean(dropUploadState.confirmedPublic),
          isRetry: true,
        });
      } else if (lastPayload) {
        uploadDroppedFiles(lastPayload.files, lastPayload.paths, {
          confirmedPublic: Boolean(lastPayload.confirmedPublic),
        });
      }
    });

    dropContainer.addEventListener("dragenter", (event) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      dragDepth += 1;
      dropOverlay.hidden = false;
    });
    dropContainer.addEventListener("dragover", (event) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    });
    dropContainer.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropOverlay.hidden = true;
    });
    dropContainer.addEventListener("drop", async (event) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      dragDepth = 0;
      dropOverlay.hidden = true;
      if (isUploading || activeXhr) {
        showToast("已有拖拽上传正在进行，请等待当前上传完成或先取消。", { level: "warning" });
        return;
      }

      const files = [];
      const paths = [];
      const entries = Array.from(event.dataTransfer.items || [])
        .filter((item) => item.kind === "file")
        .map((item) => item.webkitGetAsEntry?.());
      const fallback = Array.from(event.dataTransfer.files || []);
      const visit = async (entry, parent = "") => {
        const path = parent + entry.name;
        if (entry.isFile) {
          const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
          files.push(file);
          paths.push(path);
        } else if (entry.isDirectory) {
          const reader = entry.createReader();
          let children;
          do {
            children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
            for (const child of children) await visit(child, `${path}/`);
          } while (children.length);
        }
      };

      try {
        if (entries.length && entries.every(Boolean)) {
          for (const entry of entries) await visit(entry);
        } else {
          fallback.forEach((f) => {
            files.push(f);
            paths.push(f.webkitRelativePath || f.name);
          });
        }
        if (files.length) {
          await uploadDroppedFiles(files, paths);
        }
      } catch {
        showToast("无法读取拖入的文件夹，请使用上传按钮。", { level: "error" });
      }
    });

    // Root & folder quick file/folder picker buttons
    const pickFilesBtn = dropContainer.querySelector("[data-dir-pick-files]");
    const pickFolderBtn = dropContainer.querySelector("[data-dir-pick-folder]");
    const filePickerInput = dropContainer.querySelector("[data-dir-file-input]");
    const folderPickerInput = dropContainer.querySelector("[data-dir-folder-input]");
    if (pickFilesBtn && filePickerInput) {
      pickFilesBtn.addEventListener("click", () => filePickerInput.click());
      filePickerInput.addEventListener("change", async () => {
        const files = Array.from(filePickerInput.files || []);
        filePickerInput.value = "";
        if (files.length) {
          await uploadDroppedFiles(files, files.map((f) => f.name));
        }
      });
    }
    if (pickFolderBtn && folderPickerInput) {
      pickFolderBtn.addEventListener("click", () => folderPickerInput.click());
      folderPickerInput.addEventListener("change", async () => {
        const files = Array.from(folderPickerInput.files || []);
        const paths = files.map((f) => f.webkitRelativePath || f.name);
        folderPickerInput.value = "";
        if (files.length) {
          await uploadDroppedFiles(files, paths);
        }
      });
    }
  }

  // 5. Drag-and-Drop Material Move onto Tree Folder Targets
  const mainPanel = document.querySelector(".directory-main[data-move-url]");
  const moveUrl = mainPanel?.dataset.moveUrl || "";
  if (mainPanel && moveUrl && tree) {
    let activeDragData = null;
    const MATERIAL_DRAG_MIME = "application/x-teaminfo-material";
    const isMaterialDrag = (event) => Array.from(event.dataTransfer?.types || []).includes(MATERIAL_DRAG_MIME);
    const getMoveCsrf = () => mainPanel.dataset.csrfToken || window.TeamInfoCore?.getCsrfToken?.() || "";

    mainPanel.querySelectorAll('li[draggable="true"][data-material-id]').forEach((row) => {
      row.addEventListener("dragstart", (event) => {
        if (!event.dataTransfer) return;
        activeDragData = {
          id: row.dataset.materialId || "",
          title: row.dataset.materialTitle || "资料",
          currentFolderId: row.dataset.currentFolderId || "",
          updatedToken: row.dataset.updatedToken || "",
          row,
        };
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData(MATERIAL_DRAG_MIME, JSON.stringify({ id: activeDragData.id }));
        row.classList.add("is-dragging");
      });
      row.addEventListener("dragend", () => {
        row.classList.remove("is-dragging");
        activeDragData = null;
        tree.querySelectorAll(".is-drop-over, .is-drop-forbidden").forEach((el) => {
          el.classList.remove("is-drop-over", "is-drop-forbidden");
        });
      });
    });

    const postMaterialMove = async (dragData, targetFolderId, { confirmPublic = false } = {}) => {
      const fd = new FormData();
      fd.append("csrfmiddlewaretoken", getMoveCsrf());
      fd.append("confirmed", "yes");
      fd.append("folder", targetFolderId);
      fd.append("materials", dragData.id);
      fd.append("expected_updated_at", dragData.updatedToken);
      if (confirmPublic) {
        fd.append("confirm_public", "yes");
      }
      const response = await fetch(moveUrl, {
        method: "POST",
        body: fd,
        headers: {
          Accept: "application/json",
          "X-Requested-With": "XMLHttpRequest",
          ...(getMoveCsrf() ? { "X-CSRFToken": getMoveCsrf() } : {}),
        },
        credentials: "same-origin",
      });
      let data = {};
      try {
        data = await response.json();
      } catch {
        data = {};
      }
      return { status: response.status, ok: response.ok, data };
    };

    const getAncestorTreeRows = (row) => {
      const rows = [];
      let current = row;
      while (current instanceof Element) {
        rows.push(current);
        const parentChildren = current.closest(".directory-tree-children");
        const parentNode = parentChildren?.closest("[data-tree-node]");
        const parentRow = parentNode?.querySelector(":scope > .directory-tree-row") || null;
        current = parentRow && parentRow !== current ? parentRow : null;
      }
      return rows;
    };

    const updateFolderCardBadge = (folderId, subtreeDelta, directDelta) => {
      if (!folderId || (!subtreeDelta && !directDelta)) return;
      const card = mainPanel.querySelector(`.directory-folders li[data-folder-card-id="${CSS.escape(folderId)}"]`);
      const badge = card?.querySelector(".folder-count-badge");
      if (!badge) return;
      const titleText = badge.getAttribute("title") || "";
      const titleMatch = titleText.match(/直接资料\s+(\d+)\s*项.*?含子目录共\s+(\d+)\s*项/);
      let curDirect = 0;
      let curSubtree = 0;
      if (titleMatch) {
        curDirect = Number.parseInt(titleMatch[1], 10) || 0;
        curSubtree = Number.parseInt(titleMatch[2], 10) || 0;
      } else {
        const text = badge.textContent || "";
        const subMatch = text.match(/(\d+)\s*项/);
        const dirMatch = text.match(/直属\s*(\d+)/);
        curSubtree = subMatch ? Number.parseInt(subMatch[1], 10) || 0 : 0;
        curDirect = dirMatch ? Number.parseInt(dirMatch[1], 10) || 0 : curSubtree;
      }
      const nextSubtree = Math.max(0, curSubtree + subtreeDelta);
      const nextDirect = Math.max(0, curDirect + directDelta);
      badge.setAttribute("title", `直接资料 ${nextDirect} 项，含子目录共 ${nextSubtree} 项`);
      badge.textContent =
        nextDirect !== nextSubtree ? `${nextSubtree} 项（含子目录，直属 ${nextDirect}）` : `${nextSubtree} 项`;
    };

    tree.querySelectorAll("[data-drop-target-folder]").forEach((targetRow) => {
      targetRow.addEventListener("dragover", (event) => {
        if (!isMaterialDrag(event) || !activeDragData) return;
        event.preventDefault();
        const targetId = targetRow.dataset.dropTargetFolder || "";
        const canWrite = targetRow.dataset.dropCanWrite === "1";
        const isSameFolder = targetId === activeDragData.currentFolderId;
        if (!canWrite || isSameFolder) {
          event.dataTransfer.dropEffect = "none";
          targetRow.classList.add("is-drop-forbidden");
          targetRow.classList.remove("is-drop-over");
          return;
        }
        event.dataTransfer.dropEffect = "move";
        targetRow.classList.add("is-drop-over");
        targetRow.classList.remove("is-drop-forbidden");
      });

      targetRow.addEventListener("dragleave", () => {
        targetRow.classList.remove("is-drop-over", "is-drop-forbidden");
      });

      targetRow.addEventListener("drop", async (event) => {
        if (!isMaterialDrag(event) || !activeDragData) return;
        event.preventDefault();
        targetRow.classList.remove("is-drop-over", "is-drop-forbidden");
        const targetId = targetRow.dataset.dropTargetFolder || "";
        const targetName = targetRow.dataset.dropFolderName || "目标文件夹";
        const canWrite = targetRow.dataset.dropCanWrite === "1";
        const dragData = activeDragData;
        if (!canWrite) {
          showToast("目标文件夹已锁定或无写入权限。", { level: "warning" });
          return;
        }
        if (targetId === dragData.currentFolderId) return;

        try {
          let result = await postMaterialMove(dragData, targetId);
          if (result.status === 409 && result.data?.confirm_public_required) {
            const approved = await confirmAction({
              title: "确认移动至公共资料组",
              message: result.data.error || "移动后该资料将对公共资料组成员可见，确认继续？",
              confirmLabel: "确认移动",
            });
            if (!approved) return;
            result = await postMaterialMove(dragData, targetId, { confirmPublic: true });
          }
          if (result.status === 409 && result.data?.conflict) {
            showToast(result.data.error || "资料状态已变更，请刷新目录后重试。", {
              level: "warning",
              actionLabel: "刷新目录",
              onUndo: () => window.location.reload(),
            });
            return;
          }
          if (!result.ok || !result.data?.ok) {
            showToast(result.data?.error || "移动资料失败，请重试。", { level: "error" });
            return;
          }
          const srcFolderId = dragData.currentFolderId || "";
          // Search results may stay in scope, change paths or leave the list.
          // Rebuild derived views, pagination and empty states from the server.
          const refreshNeeded =
            !srcFolderId ||
            srcFolderId !== mainPanel.dataset.dropFolderId ||
            document.getElementById("directory-query")?.defaultValue ||
            mainPanel.querySelector(".pagination, .deliverable-checklist-bar") ||
            materialsForm?.querySelectorAll('input[name="materials"]').length === 1;
          if (refreshNeeded) {
            if (isUploading) {
              showToast("资料已移动，请在上传完成后刷新目录。", { level: "success" });
            } else {
              window.location.reload();
            }
            return;
          }
          showToast(`已将“${dragData.title}”移入“${result.data.target_folder_name || targetName}”。`, {
            level: "success",
          });
          const srcRow = tree.querySelector(`[data-drop-target-folder="${CSS.escape(srcFolderId)}"]`);
          const srcAncestors = srcRow ? new Set(getAncestorTreeRows(srcRow)) : new Set();
          const targetAncestors = new Set(getAncestorTreeRows(targetRow));
          new Set([...srcAncestors, ...targetAncestors]).forEach((row) => {
            const subDelta = Number(targetAncestors.has(row)) - Number(srcAncestors.has(row));
            const dirDelta = Number(row === targetRow) - Number(row === srcRow);
            const countEl = row.querySelector(".tree-folder-count");
            if (countEl) {
              const subtree = Math.max(0, Number(countEl.textContent) + subDelta);
              const direct = countEl.getAttribute("title")?.match(/直接\s+(\d+)/);
              countEl.textContent = String(subtree);
              if (direct) {
                countEl.setAttribute("title", `直接 ${Math.max(0, Number(direct[1]) + dirDelta)} · 含子目录 ${subtree}`);
              }
            }
            updateFolderCardBadge(row.dataset.dropTargetFolder, subDelta, dirDelta);
          });

          dragData.row.remove();
          dragData.row.querySelectorAll('input[type="checkbox"]').forEach((box) => {
            box.checked = false;
            box.dispatchEvent(new Event("change", { bubbles: true }));
          });
          const pageCount = materialsForm?.querySelector("[data-directory-material-count]");
          const remaining = materialsForm?.querySelectorAll('input[name="materials"]').length;
          if (pageCount) {
            pageCount.textContent = String(remaining);
          } else {
            const label = materialsForm?.querySelector("[data-select-page]")?.nextSibling;
            if (label?.nodeType === 3) label.textContent = label.textContent.replace(/（\d+）/, `（${remaining}）`);
          }
        } catch {
          showToast("网络异常，移动资料失败，请重试。", { level: "error" });
        }
      });
    });
  }
})();
