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
    if (moveFallbackBtn) moveFallbackBtn.hidden = true;
    moveModalBtn.hidden = false;
    moveModalBtn.addEventListener("click", () => {
      const checked = Array.from(materialsForm.querySelectorAll('input[name="materials"]:checked'));
      if (!checked.length) return;
      moveInputsWrap.replaceChildren(
        ...checked.map((box) => {
          const hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = "materials";
          hidden.value = box.value;
          return hidden;
        })
      );
      if (moveSummary) {
        moveSummary.textContent = `已选择 ${checked.length} 份资料，选择目标文件夹后立即移动（版本历史保留）。`;
      }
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

  if (dropContainer && dropOverlay && dropProgress && window.XMLHttpRequest) {
    let dragDepth = 0;
    let activeXhr = null;
    let isUploading = false;
    let userCancelled = false;
    let lastPayload = null;
    let activeBatchLink = null;
    const isFileDrag = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");

    const getCsrfToken = () =>
      dropContainer.dataset.csrfToken || window.TeamInfoCore?.getCsrfToken?.() || "";

    const getDropConfig = () => {
      const rawMaxFiles = Number.parseInt(dropContainer.dataset.chunkMaxFiles || "", 10);
      const rawMaxSizeMb = Number.parseInt(dropContainer.dataset.chunkMaxSizeMb || "", 10);
      const chunkMaxFiles = Number.isFinite(rawMaxFiles) && rawMaxFiles > 0 ? rawMaxFiles : 50;
      const chunkMaxSizeMb = Number.isFinite(rawMaxSizeMb) && rawMaxSizeMb > 0 ? rawMaxSizeMb : 200;
      return {
        isPublicGroup: dropContainer.dataset.groupIsPublic === "1",
        hasPrivateGroups: dropContainer.dataset.hasPrivateGroups === "1",
        chunkMaxFiles,
        chunkMaxBytes: chunkMaxSizeMb * 1024 * 1024,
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

    const uploadDroppedFiles = async (files, paths, { confirmedPublic = false } = {}) => {
      if (!files.length || isUploading) return;
      const config = getDropConfig();
      if (config.isPublicGroup && config.hasPrivateGroups && !confirmedPublic) {
        const ok = await requestPublicConfirmation();
        if (!ok) {
          lastPayload = { files, paths, confirmedPublic: false };
          return;
        }
        confirmedPublic = true;
      }

      lastPayload = { files, paths, confirmedPublic };
      const items = files.map((file, idx) => ({ file, path: paths[idx] ?? file.name }));
      const chunks = planChunks(items, config.chunkMaxFiles, config.chunkMaxBytes);
      const totalChunks = chunks.length;
      const totalBytes = Math.max(
        1,
        items.reduce((sum, item) => sum + (Number(item.file?.size) || 0), 0)
      );

      isUploading = true;
      userCancelled = false;
      clearBatchLink();
      dropProgress.hidden = false;
      if (dropRetry) dropRetry.hidden = true;
      if (dropCancel) dropCancel.hidden = false;
      if (dropBar) dropBar.value = 0;
      if (dropLabel) {
        dropLabel.textContent =
          totalChunks > 1
            ? `正在分片上传 ${items.length} 个文件（第 1/${totalChunks} 批，0%）…`
            : `正在上传 ${items.length} 个文件到当前${dropContainer.dataset.dropFolderId ? "目录" : "项目"}（0%）…`;
      }

      let currentBatchId = null;
      let currentBatchUrl = "";
      let completedBytes = 0;
      let totalSuccess = 0;
      let totalFailed = 0;
      let haltedReason = null;
      let lastErrorMessage = "";
      let needsPublicConfirmRetry = false;

      for (let chunkIndex = 0; chunkIndex < totalChunks; chunkIndex += 1) {
        if (userCancelled) {
          haltedReason = "abort";
          break;
        }
        const outcome = await sendChunk(chunks[chunkIndex], {
          chunkIndex,
          totalChunks,
          totalFiles: items.length,
          totalBytes,
          completedBytes,
          batchId: currentBatchId,
          confirmedPublic,
        });

        if (outcome.kind === "abort") {
          haltedReason = "abort";
          break;
        }
        if (outcome.kind === "error") {
          haltedReason = "network";
          break;
        }
        const { status, data, chunkBytes } = outcome;
        if (!data || typeof data !== "object") {
          haltedReason = "error";
          lastErrorMessage = `上传失败（HTTP ${status}），请重试。`;
          break;
        }
        if (data.batch_id) {
          currentBatchId = data.batch_id;
        }
        if (data.batch_url) {
          currentBatchUrl = data.batch_url;
        }
        if (status >= 200 && status < 300) {
          completedBytes += chunkBytes;
          totalSuccess += Number(data.success_count || 0);
          totalFailed += Number(data.failed_count || 0);
          if (dropBar) {
            dropBar.value = Math.min(100, Math.round((completedBytes / totalBytes) * 100));
          }
          continue;
        }
        if (data.confirm_public_required && !confirmedPublic) {
          needsPublicConfirmRetry = true;
          haltedReason = "confirm_public";
          break;
        }
        totalSuccess += Number(data.success_count || 0);
        totalFailed += Number(data.failed_count || 0);
        haltedReason = "error";
        lastErrorMessage = (Array.isArray(data.errors) ? data.errors : []).join("；") || `上传失败（HTTP ${status}），请重试。`;
        break;
      }

      isUploading = false;
      activeXhr = null;
      if (dropCancel) dropCancel.hidden = true;

      if (needsPublicConfirmRetry) {
        const ok = await requestPublicConfirmation();
        if (ok) {
          await uploadDroppedFiles(files, paths, { confirmedPublic: true });
          return;
        }
        if (dropLabel) dropLabel.textContent = "已取消上传至公共资料组。";
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "abort") {
        if (dropLabel) dropLabel.textContent = "已取消拖拽上传。";
        if (currentBatchUrl) renderBatchLink(currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "network") {
        if (dropLabel) dropLabel.textContent = "网络中断，点击重试重新上传。";
        if (currentBatchUrl) renderBatchLink(currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (haltedReason === "error") {
        if (dropLabel) dropLabel.textContent = lastErrorMessage || "上传未完成，请重试。";
        if (currentBatchUrl) renderBatchLink(currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (totalSuccess > 0 && totalFailed === 0) {
        if (dropBar) dropBar.value = 100;
        if (dropLabel) {
          dropLabel.textContent = `上传完成：${totalSuccess} 个成功，正在刷新目录…`;
        }
        if (currentBatchUrl) renderBatchLink(currentBatchUrl);
        window.location.reload();
        return;
      }

      if (totalSuccess > 0 && totalFailed > 0) {
        if (dropBar) dropBar.value = 100;
        if (dropLabel) {
          dropLabel.textContent = `部分完成：${totalSuccess} 个成功，${totalFailed} 个失败，请刷新目录或查看批次详情。`;
        }
        if (currentBatchUrl) renderBatchLink(currentBatchUrl);
        if (dropRetry) dropRetry.hidden = false;
        return;
      }

      if (dropLabel) {
        dropLabel.textContent = lastErrorMessage || "上传未完成，请重试。";
      }
      if (currentBatchUrl) renderBatchLink(currentBatchUrl);
      if (dropRetry) dropRetry.hidden = false;
    };

    dropCancel?.addEventListener("click", () => {
      userCancelled = true;
      activeXhr?.abort();
    });
    dropRetry?.addEventListener("click", () => {
      if (lastPayload) {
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
      if (dragData.updatedToken) {
        fd.append("expected_updated_at", dragData.updatedToken);
      }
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
            showToast(result.data.error || "资料状态已变更，请刷新目录后重试。", { level: "warning" });
            return;
          }
          if (!result.ok || !result.data?.ok) {
            showToast(result.data?.error || "移动资料失败，请重试。", { level: "error" });
            return;
          }
          showToast(`已将“${dragData.title}”移入“${result.data.target_folder_name || targetName}”。`, {
            level: "success",
          });
          const targetCountEl = targetRow.querySelector(".tree-folder-count");
          if (targetCountEl) {
            const cur = Number.parseInt(targetCountEl.textContent || "0", 10);
            if (Number.isFinite(cur)) targetCountEl.textContent = String(cur + 1);
          }
          if (dragData.currentFolderId) {
            const srcRow = tree.querySelector(`[data-drop-target-folder="${CSS.escape(dragData.currentFolderId)}"]`);
            const srcCountEl = srcRow?.querySelector(".tree-folder-count");
            if (srcCountEl) {
              const cur = Number.parseInt(srcCountEl.textContent || "0", 10);
              if (Number.isFinite(cur) && cur > 0) srcCountEl.textContent = String(cur - 1);
            }
          }
          const pageFolderId = mainPanel.dataset.dropFolderId || "";
          if (!dragData.currentFolderId || dragData.currentFolderId === pageFolderId) {
            dragData.row.remove();
          } else {
            dragData.row.dataset.currentFolderId = targetId;
            if (result.data.expected_updated_at) {
              dragData.row.dataset.updatedToken = result.data.expected_updated_at;
            }
          }
        } catch {
          showToast("网络异常，移动资料失败，请重试。", { level: "error" });
        }
      });
    });
  }
})();
