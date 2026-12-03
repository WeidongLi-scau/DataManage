(() => {
  // 0. Responsive mobile directory tree disclosure (open on desktop & No-JS, collapsed on narrow mobile)
  const mobileTreeDisclosure = document.querySelector("details[data-mobile-tree]");
  if (mobileTreeDisclosure && typeof window.matchMedia === "function") {
    const narrowMql = window.matchMedia("(max-width: 48rem)");
    const syncTreeDisclosure = (matches) => {
      mobileTreeDisclosure.open = !matches;
    };
    syncTreeDisclosure(narrowMql.matches);
    if (typeof narrowMql.addEventListener === "function") {
      narrowMql.addEventListener("change", (ev) => syncTreeDisclosure(ev.matches));
    }
  }

  // 1. Folder tree branch collapse / expand all
  const tree = document.querySelector("#project-folder-tree");
  const button = document.querySelector(".tree-expand-all");
  const toggles = Array.from(tree?.querySelectorAll(".directory-branch-toggle") || []);
  if (button && toggles.length) {
    const setExpanded = (toggle, expanded) => {
      const children = document.getElementById(toggle.getAttribute("aria-controls"));
      if (!children) return;
      children.hidden = !expanded;
      toggle.setAttribute("aria-expanded", String(expanded));
    };
    const sync = () => {
      const expanded = toggles.every((toggle) => toggle.getAttribute("aria-expanded") === "true");
      button.setAttribute("aria-expanded", String(expanded));
      button.textContent = expanded ? "收起全部" : "展开全部";
    };
    toggles.forEach((toggle) => {
      setExpanded(toggle, toggle.dataset.initialExpanded === "true");
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        setExpanded(toggle, toggle.getAttribute("aria-expanded") !== "true");
        sync();
      });
    });
    button.hidden = false;
    button.addEventListener("click", () => {
      const expand = button.getAttribute("aria-expanded") !== "true";
      toggles.forEach((toggle) => setExpanded(toggle, expand));
      sync();
    });
    sync();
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
      if (event.isComposing || event.keyCode === 229) return;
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
  if (folderToolbar && folderBoxes.length) {
    const syncFolderBatch = () => {
      const selected = folderBoxes.filter((box) => box.checked).length;
      folderToolbar.hidden = selected === 0;
      folderToolbar.toggleAttribute("data-folder-batch-open", selected > 0);
      if (folderCount) folderCount.textContent = `已选 ${selected} 个文件夹`;
    };
    folderBoxes.forEach((box) => box.addEventListener("change", syncFolderBatch));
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
  if (dropContainer && dropOverlay && dropProgress && window.XMLHttpRequest) {
    let dragDepth = 0;
    let activeXhr = null;
    let lastPayload = null;
    const isFileDrag = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");

    const uploadDroppedFiles = (files, paths) => {
      if (!files.length) return;
      lastPayload = { files, paths };
      const fd = new FormData();
      fd.append("csrfmiddlewaretoken", dropContainer.dataset.csrfToken || "");
      fd.append("folder", dropContainer.dataset.dropFolderId || "");
      fd.append("groups", dropContainer.dataset.dropGroupId || "");
      fd.append("record_type", "material");
      fd.append("relative_paths", JSON.stringify(paths));
      files.forEach((file) => fd.append("files", file));

      dropProgress.hidden = false;
      if (dropRetry) dropRetry.hidden = true;
      if (dropCancel) dropCancel.hidden = false;
      if (dropBar) dropBar.value = 0;
      if (dropLabel) dropLabel.textContent = `正在上传 ${files.length} 个文件到当前目录（0%）…`;

      const xhr = new XMLHttpRequest();
      activeXhr = xhr;
      xhr.open("POST", dropContainer.dataset.dropUploadUrl, true);
      xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
      xhr.setRequestHeader("Accept", "application/json");

      xhr.upload.addEventListener("progress", (ev) => {
        if (!ev.lengthComputable || !dropBar || !dropLabel) return;
        const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
        dropBar.value = pct;
        dropLabel.textContent =
          pct >= 100 ? "文件已发送，正在保存记录…" : `正在上传 ${files.length} 个文件（${pct}%）…`;
      });

      xhr.addEventListener("load", () => {
        activeXhr = null;
        if (dropCancel) dropCancel.hidden = true;
        try {
          const data = JSON.parse(xhr.responseText || "{}");
          if (xhr.status >= 200 && xhr.status < 300 && data.success_count > 0 && !data.failed_count) {
            if (dropLabel) {
              dropLabel.textContent = `上传完成：${data.success_count} 个成功，正在刷新目录…`;
            }
            window.location.reload();
            return;
          }
          if (xhr.status >= 200 && xhr.status < 300 && data.success_count > 0 && data.failed_count > 0) {
            if (dropLabel) {
              dropLabel.textContent = `部分完成：${data.success_count} 个成功，${data.failed_count} 个失败，请刷新目录或查看批次详情。`;
            }
            if (dropRetry) dropRetry.hidden = false;
            return;
          }
          const msg = (data.errors || []).join("；") || "上传未完成，请重试。";
          if (dropLabel) dropLabel.textContent = msg;
          if (dropRetry) dropRetry.hidden = false;
        } catch {
          if (dropLabel) dropLabel.textContent = `上传失败（HTTP ${xhr.status}），请重试。`;
          if (dropRetry) dropRetry.hidden = false;
        }
      });

      xhr.addEventListener("error", () => {
        activeXhr = null;
        if (dropCancel) dropCancel.hidden = true;
        if (dropLabel) dropLabel.textContent = "网络中断，点击重试重新上传。";
        if (dropRetry) dropRetry.hidden = false;
      });

      xhr.addEventListener("abort", () => {
        activeXhr = null;
        if (dropCancel) dropCancel.hidden = true;
        if (dropLabel) dropLabel.textContent = "已取消拖拽上传。";
        if (dropRetry) dropRetry.hidden = false;
      });

      xhr.send(fd);
    };

    dropCancel?.addEventListener("click", () => {
      activeXhr?.abort();
    });
    dropRetry?.addEventListener("click", () => {
      if (lastPayload) uploadDroppedFiles(lastPayload.files, lastPayload.paths);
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
      if (activeXhr) {
        window.TeamInfoUI?.showToast("已有拖拽上传正在进行，请等待当前上传完成或先取消。", { level: "warning" });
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
          uploadDroppedFiles(files, paths);
        }
      } catch {
        window.TeamInfoUI?.showToast("无法读取拖入的文件夹，请使用“上传到此目录”按钮。", { level: "error" });
      }
    });
  }
})();
