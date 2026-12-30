(() => {
  const fallbackYieldMainThread = () => {
    if (typeof scheduler !== "undefined" && typeof scheduler.yield === "function") {
      return scheduler.yield();
    }
    return new Promise((resolve) => setTimeout(resolve, 0));
  };

  window.TeamInfoUploadQueue = {
    init(form) {
      const core = (typeof window !== "undefined" && window.TeamInfoCore) || {};
      const announce = core.announce || ((msg) => window.TeamInfoUI?.announce?.(msg));
      const fileInput = document.querySelector("#id_files");
      const fileSummary = document.querySelector("#selected-files");
      const stickyBar = document.querySelector("[data-upload-sticky-bar]");
      const stickySummary = document.querySelector("#upload-sticky-summary");
      const extractZipWrap = document.querySelector("[data-extract-zip-wrap]");
      const extractZipInput = document.querySelector("#id_extract_zip");
      const fileMetadata = document.querySelector("#per-file-metadata");
      const dropZone = document.querySelector("#upload-drop-zone");
      if (!form || !dropZone || !fileInput) return null;

      const categories = JSON.parse(document.querySelector("#category-options")?.textContent || "[]");
      const commonTitle = document.querySelector("#id_title");
      const titleField = commonTitle?.closest("[data-field='title']");
      const selectionError = document.querySelector("#file-selection-error");
      const queueWarnings = document.querySelector("#queue-warnings");
      const clearFiles = document.querySelector("#clear-files");
      const batchControls = document.querySelector("#queue-batch-controls");
      const batchCategory = document.querySelector("#batch-apply-category");
      const batchTags = document.querySelector("#batch-apply-tags");
      const batchDate = document.querySelector("#batch-apply-date");
      const applyBatchBtn = document.querySelector("#apply-batch-metadata");
      const batchStatus = document.querySelector("#batch-metadata-status");
      const directoryInput = document.querySelector("#id_directory_files");
      const pathInput = document.querySelector("#relative-paths");
      const folderSelect = document.querySelector("#upload-folder");
      const progressWrap = document.querySelector("#upload-progress-wrap");
      const progressEl = document.querySelector("#upload-progress");
      const progressLabel = document.querySelector("#upload-progress-label");
      const progressMeta = document.querySelector("#upload-progress-meta");
      const chunkStatusEl = document.querySelector("#upload-chunk-status");
      const transferredEl = document.querySelector("#upload-transferred");
      const speedEl = document.querySelector("#upload-speed");
      const etaEl = document.querySelector("#upload-eta");
      const cancelBtn = document.querySelector("#cancel-upload");
      const retryBtn = document.querySelector("#retry-failed-uploads");
      const groupSet = document.querySelector("#upload-groups");
      const submitBtn = document.querySelector("#upload-submit-btn") || form.querySelector('button[type="submit"]');
      const duplicatePanel = document.querySelector("#upload-duplicate-panel");
      const duplicateList = document.querySelector("#upload-duplicate-list");
      const checkHashUrl = (form.dataset?.checkHashUrl || "").trim();
      const hasher = typeof window !== "undefined" ? window.TeamInfoUploadHasher : null;
      const chunked = typeof window !== "undefined" ? window.TeamInfoUploadChunked : null;
      const yieldMainThread = hasher?.yieldMainThread || fallbackYieldMainThread;
      const canClientHash = Boolean(
        hasher?.canClientHash
          ? hasher.canClientHash()
          : typeof window !== "undefined" &&
              window.isSecureContext &&
              window.crypto &&
              window.crypto.subtle &&
              typeof window.crypto.subtle.digest === "function"
      );

      const canChunkXhr = Boolean(window.XMLHttpRequest && window.FormData);
      const getLimits = () => {
        const maxFileMb = Math.max(1, Number(dropZone.dataset.maxFileSize || 100));
        const maxBatchBytes = Math.max(1, Number(dropZone.dataset.maxBatchBytes || Number(dropZone.dataset.maxBatchSizeMb || 1024) * 1048576));
        const maxFiles = Math.max(1, Number(dropZone.dataset.maxFiles || 500));
        const chunkMaxFiles = Math.max(1, Number(dropZone.dataset.chunkMaxFiles || 50));
        const chunkMaxSizeMb = Math.max(1, Number(dropZone.dataset.chunkMaxSizeMb || 200));
        const chunkConcurrency = Math.max(1, Math.min(2, Number(dropZone.dataset.chunkConcurrency || 1)));
        const singleRequestMaxBytes = Math.max(
          1,
          Number(dropZone.dataset.singleRequestMaxBytes || maxFileMb * 1048576),
        );
        const maxChunkedFileBytes = Math.max(
          singleRequestMaxBytes,
          Number(dropZone.dataset.maxChunkedFileBytes || 2147483648),
        );
        const maxChunkedSizeLabel = (dropZone.dataset.maxChunkedSizeLabel || "2 GB").trim();
        const chunkedPartSize = Math.max(
          1048576,
          Number(dropZone.dataset.chunkedPartSize || 20 * 1048576),
        );
        const chunkedInitUrl = (form.dataset?.chunkedInitUrl || "").trim();
        return {
          maxFileMb,
          maxFiles,
          maxFileBytes: maxFileMb * 1048576,
          maxBatchBytes,
          singleRequestMaxBytes,
          maxChunkedFileBytes,
          maxChunkedSizeLabel,
          chunkedPartSize,
          chunkedInitUrl,
          chunkMaxFiles,
          chunkMaxSizeMb,
          chunkMaxBytes: Math.min(maxBatchBytes, chunkMaxSizeMb * 1048576),
          chunkConcurrency,
        };
      };

      const queue = [];
      let nextFileId = 0;
      let currentBatchId = null;
      let currentBatchUrl = "";
      let isUploading = false;
      let abortReason = null;
      let activeChunkAbortUrl = "";
      const activeXhrs = new Set();
      const activeFetchControllers = new Set();

      const readPersistedChunkSessions = () => (chunked ? chunked.readPersistedChunkSessions(form) : {});
      const getFormDestination = () => (chunked ? chunked.getFormDestination(form, folderSelect) : {});
      const getChunkSessionSignature = (entry, dest = getFormDestination()) =>
        chunked ? chunked.getChunkSessionSignature(entry, dest) : "";
      const removePersistedChunkSession = (entry) => {
        chunked?.removePersistedChunkSession(form, entry, folderSelect);
      };

      const getCsrfToken = () =>
        window.TeamInfoCore?.getCsrfToken?.() ||
        form.querySelector('input[name="csrfmiddlewaretoken"]')?.value ||
        "";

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

      const formatSize =
        typeof core.formatBytes === "function"
          ? core.formatBytes
          : (size) =>
              size < 1024
                ? `${size} B`
                : size < 1048576
                  ? `${(size / 1024).toFixed(1)} KB`
                  : `${(size / 1048576).toFixed(1)} MB`;

      const inferMetadataFromFilename = (rawName) => {
        const stem = String(rawName || "").replace(/\.[^.]+$/, "");
        const dateMatch = stem.match(/^((?:19|20)\d{2})[-_./]?(0[1-9]|1[0-2])[-_./]?(0[1-9]|[12]\d|3[01])(?:[\s_-]+(.*))?$/);
        let inferredDate = "";
        let remainder = stem;
        if (dateMatch) {
          const yyyy = Number.parseInt(dateMatch[1], 10);
          const mm = Number.parseInt(dateMatch[2], 10);
          const dd = Number.parseInt(dateMatch[3], 10);
          const probe = new Date(Date.UTC(yyyy, mm - 1, dd));
          if (probe.getUTCFullYear() === yyyy && probe.getUTCMonth() === mm - 1 && probe.getUTCDate() === dd) {
            inferredDate = `${dateMatch[1]}-${dateMatch[2]}-${dateMatch[3]}`;
            remainder = dateMatch[4] ? dateMatch[4] : stem;
          }
        }
        const cleaned = inferredDate
          ? remainder
              .replace(/[_]+/g, " ")
              .replace(/\s*-\s*/g, " - ")
              .replace(/\s{2,}/g, " ")
              .trim()
          : stem.replace(/\s{2,}/g, " ").trim();
        return {
          rawStem: stem.slice(0, 255),
          cleanedTitle: (cleaned || stem).slice(0, 255),
          inferredDate,
        };
      };

      const formatSpeed = (bps) =>
        bps < 1024
          ? `${Math.round(bps)} B/s`
          : bps < 1048576
            ? `${(bps / 1024).toFixed(1)} KB/s`
            : `${(bps / 1048576).toFixed(2)} MB/s`;

      const formatEta = (seconds) => {
        if (!Number.isFinite(seconds) || seconds < 0) return "剩余时间计算中";
        if (seconds < 60) return `剩余约 ${Math.max(1, Math.round(seconds))} 秒`;
        const mins = Math.floor(seconds / 60);
        const secs = Math.round(seconds % 60);
        return `剩余约 ${mins} 分 ${secs} 秒`;
      };

      const planChunks = (entries, chunkMaxFiles, chunkMaxBytes) => {
        const chunks = [];
        let current = [];
        let currentBytes = 0;
        entries.forEach((entry) => {
          const size = entry.file.size || 0;
          if (
            current.length > 0 &&
            (current.length >= chunkMaxFiles || currentBytes + size > chunkMaxBytes)
          ) {
            chunks.push(current);
            current = [];
            currentBytes = 0;
          }
          current.push(entry);
          currentBytes += size;
        });
        if (current.length) chunks.push(current);
        return chunks;
      };

      const computeTitleRows = (el) => {
        const cols = 42;
        const text = String(el?.value || "");
        const lines = text.split("\n");
        let totalRows = 0;
        for (const line of lines) {
          totalRows += Math.max(1, Math.ceil(Math.max(1, line.length) / cols));
        }
        return Math.max(2, Math.min(6, totalRows));
      };
      const fitTitles = (inputs) => {
        const targets = inputs.filter((el) => el && el.isConnected);
        for (const input of targets) {
          input.rows = computeTitleRows(input);
        }
      };
      const fitTitle = (input) => fitTitles([input]);

      const syncFolderGroup = () => {
        const groupId = folderSelect?.selectedOptions[0]?.dataset.group;
        if (!groupId) return;
        document.querySelectorAll('[name="groups"]').forEach((input) => {
          input.checked = input.value === groupId;
          input.dispatchEvent(new Event("change"));
        });
      };
      folderSelect?.addEventListener("change", syncFolderGroup);

      let submittedFiles;
      if (typeof DataTransfer !== "undefined") {
        submittedFiles = document.createElement("input");
        submittedFiles.type = "file";
        submittedFiles.name = "files";
        submittedFiles.multiple = true;
        submittedFiles.hidden = true;
        fileInput.after(submittedFiles);
        fileInput.removeAttribute("name");
        fileInput.required = false;
        fileInput.classList.add("file-picker-enhanced");
        const filePicker = document.querySelector("[data-file-picker]");
        const dropHint = document.querySelector("[data-drop-hint]");
        if (filePicker) filePicker.hidden = false;
        if (dropHint) dropHint.hidden = false;
        const directoryPicker = document.querySelector("[data-directory-picker]");
        if (directoryInput && "webkitdirectory" in directoryInput && directoryPicker) {
          directoryPicker.hidden = false;
        }
      }

      const updateQueueWarnings = () => {
        if (!queueWarnings) return;
        const counts = new Map();
        const zeroByte = [];
        queue.forEach((entry) => {
          const key = (entry.path || entry.file.name).toLocaleLowerCase();
          counts.set(key, (counts.get(key) || 0) + 1);
          if (entry.file.size === 0) zeroByte.push(entry.file.name);
        });
        const dupes = Array.from(counts.entries())
          .filter(([, count]) => count > 1)
          .map(([name]) => name);
        const notes = [];
        if (dupes.length) {
          notes.push(`队列中存在重名文件（${dupes.slice(0, 4).join("、")}），提交后会各自建立独立资料记录，不覆盖原件。`);
        }
        if (zeroByte.length) {
          notes.push(`检测到空文件（0 B）：${zeroByte.slice(0, 4).join("、")}，请确认是否为预期文件。`);
        }
        const pending = queue.filter((entry) => entry.status !== "done");
        const limits = getLimits();
        const standardPending = pending.filter(
          (entry) => !canChunkXhr || !limits.chunkedInitUrl || (entry.file?.size || 0) <= limits.singleRequestMaxBytes,
        );
        const largePending = pending.filter(
          (entry) => canChunkXhr && limits.chunkedInitUrl && (entry.file?.size || 0) > limits.singleRequestMaxBytes,
        );
        const standardBytes = standardPending.reduce((sum, entry) => sum + entry.file.size, 0);
        if (
          standardPending.length > limits.chunkMaxFiles ||
          standardBytes > limits.chunkMaxBytes ||
          standardPending.length > limits.maxFiles ||
          standardBytes > limits.maxBatchBytes
        ) {
          const planned = planChunks(standardPending, limits.chunkMaxFiles, limits.chunkMaxBytes);
          const totalMb = (standardBytes / 1048576).toFixed(1);
          notes.push(
            `当前队列共 ${standardPending.length} 个文件（${totalMb} MB），已超过单批安全阈值（${limits.chunkMaxFiles} 个 / ${limits.chunkMaxSizeMb} MB），提交时将自动拆分为 ${planned.length} 个分片批次上传，避免触碰服务器与 Nginx 上限。`
          );
        }
        if (largePending.length > 0) {
          const partMb = Math.max(1, Math.round(limits.chunkedPartSize / 1048576));
          notes.push(
            `检测到 ${largePending.length} 个大文件超过单次请求上限，提交时将自动启用字节级分片断点续传（每片 ${partMb} MB，最高支持 ${limits.maxChunkedSizeLabel}）。`
          );
        }
        if (typeof navigator !== "undefined" && navigator.onLine === false && queue.length > 0) {
          notes.push("当前处于离线状态，恢复网络连接后可继续上传。");
        }
        queueWarnings.hidden = notes.length === 0;
        queueWarnings.textContent = notes.join(" ");
      };

      const getSelectedGroupCount = () => {
        if (groupSet) {
          return groupSet.querySelectorAll('input[type="checkbox"]:checked').length;
        }
        return Array.from(document.querySelectorAll('[name="groups"]')).filter((el) =>
          el.type === "checkbox" || el.type === "radio" ? el.checked : Boolean(el.value)
        ).length;
      };

      const syncExtractZipState = () => {
        if (!extractZipWrap || !extractZipInput) return;
        const singleArchive =
          queue.length === 1 && /\.(?:zip|tar\.gz|tgz|7z)$/i.test(queue[0]?.file?.name || "");
        const canExtractZip = singleArchive && getSelectedGroupCount() === 1;
        extractZipWrap.hidden = !canExtractZip;
        extractZipInput.disabled = !canExtractZip;
        if (!canExtractZip) {
          extractZipInput.checked = false;
        }
      };

      const syncQueue = () => {
        if (submittedFiles) {
          try {
            const transfer = new DataTransfer();
            queue.forEach((entry) => transfer.items.add(entry.file));
            submittedFiles.files = transfer.files;
          } catch {
            // Large queues (> browser DataTransfer cap) are still submitted via XHR FormData chunks
          }
          fileInput.setCustomValidity("");
          if (queue.length > 0 && selectionError && selectionError.textContent === "请选择至少一个文件。") {
            selectionError.hidden = true;
            selectionError.textContent = "";
          }
        }
        if (queue.length === 0) {
          currentBatchId = null;
          currentBatchUrl = "";
          if (duplicatePanel) duplicatePanel.hidden = true;
          if (duplicateList) duplicateList.replaceChildren();
          if (batchStatus) {
            batchStatus.hidden = true;
            batchStatus.textContent = "";
          }
        }
        queue.forEach((entry, index) => {
          entry.row.querySelectorAll("[data-file-field]").forEach((control) => {
            control.name = `file_${index}_${control.dataset.fileField}`;
          });
        });
        const summaryText = queue.length
          ? `已选择 ${queue.length} 个文件 · 共 ${formatSize(queue.reduce((sum, entry) => sum + entry.file.size, 0))}`
          : "尚未选择文件";
        if (fileSummary) {
          fileSummary.textContent = summaryText;
        }
        if (stickyBar) {
          stickyBar.classList.toggle("is-floating", queue.length > 0);
        }
        if (stickySummary) {
          stickySummary.textContent = summaryText;
        }
        syncExtractZipState();
        const shouldCollapseRows = queue.length > 3;
        queue.forEach((entry) => {
          if (entry.details && !entry.userToggledDetails) {
            entry.details.open = !shouldCollapseRows;
          }
        });
        if (batchControls) batchControls.hidden = queue.length === 0;
        if (clearFiles) clearFiles.hidden = !queue.length || !submittedFiles;
        if (titleField) titleField.hidden = queue.length > 0;
        if (queue.length === 1 && commonTitle) commonTitle.value = queue[0].title.value;
        if (pathInput) pathInput.value = JSON.stringify(queue.map((entry) => entry.path || entry.file.name));
        updateQueueWarnings();
        if (retryBtn) {
          retryBtn.hidden = !queue.some((entry) => entry.status === "failed" || entry.status === "paused");
        }
        if (submitBtn && submittedFiles) {
          const isEmpty = queue.length === 0;
          submitBtn.classList.toggle("is-queue-empty", isEmpty);
          submitBtn.setAttribute("aria-disabled", String(isEmpty));
        }
      };

      const setUploadingState = (uploading) => {
        isUploading = Boolean(uploading);
        if (submitBtn) submitBtn.disabled = isUploading;
        if (clearFiles) clearFiles.disabled = isUploading;
        if (fileInput) fileInput.disabled = isUploading;
        if (directoryInput) directoryInput.disabled = isUploading;
        if (applyBatchBtn) applyBatchBtn.disabled = isUploading;
        form.querySelectorAll(".remove-file").forEach((btn) => {
          btn.disabled = isUploading;
        });
      };

      applyBatchBtn?.addEventListener("click", () => {
        if (isUploading) return;
        const catVal = batchCategory?.value || "";
        const tagsVal = batchTags?.value.trim() || "";
        const dateVal = batchDate?.value || "";
        if (!catVal && !tagsVal && !dateVal) {
          if (batchStatus) {
            batchStatus.hidden = false;
            batchStatus.textContent = "请先选择或填写至少一项要批量应用的属性。";
          }
          return;
        }
        const targets = queue.filter((entry) => entry.status !== "done");
        if (!targets.length) {
          if (batchStatus) {
            batchStatus.hidden = false;
            batchStatus.textContent = "当前队列中没有待上传文件可更新。";
          }
          return;
        }
        targets.forEach((entry) => {
          if (catVal) {
            const catEl = entry.row.querySelector('[data-file-field="category"]');
            if (catEl) {
              catEl.value = catVal === "__clear__" ? "" : catVal;
              window.TeamInfoUIControls?.refreshSelect(catEl);
            }
          }
          if (tagsVal) {
            const tagsEl = entry.row.querySelector('[data-file-field="tags"]');
            if (tagsEl) tagsEl.value = tagsVal;
          }
          if (dateVal) {
            const dateEl = entry.row.querySelector('[data-file-field="document_date"]');
            if (dateEl) dateEl.value = dateVal;
          }
        });
        if (batchStatus) {
          batchStatus.hidden = false;
          batchStatus.textContent = `已将所选属性应用到 ${targets.length} 个待传文件。`;
        }
      });

      const addFiles = async (files, paths = []) => {
        if (!fileMetadata || isUploading) return;
        const limits = getLimits();
        const {
          maxFileMb,
          maxFiles,
          maxBatchBytes,
          singleRequestMaxBytes,
          maxChunkedFileBytes,
          maxChunkedSizeLabel,
          chunkedInitUrl,
        } = limits;
        const canResumableChunk = Boolean(canChunkXhr && chunkedInitUrl);
        const effectivePerFileMax = canResumableChunk ? maxChunkedFileBytes : singleRequestMaxBytes;
        const effectivePerFileLabel = canResumableChunk ? maxChunkedSizeLabel : `${maxFileMb} MB`;
        let runningBytes = queue.reduce((sum, entry) => sum + entry.file.size, 0);

        const oversized = [];
        const countExceeded = [];
        const batchExceeded = [];
        const fileArray = Array.from(files);
        const fragment = typeof document.createDocumentFragment === "function" ? document.createDocumentFragment() : null;
        const pendingRows = [];
        const newTitleInputs = [];

        for (let fileIndex = 0; fileIndex < fileArray.length; fileIndex += 1) {
          const file = fileArray[fileIndex];
          if (fileIndex > 0 && fileIndex % 40 === 0) {
            await yieldMainThread();
          }
          if (file.size > effectivePerFileMax) {
            oversized.push(`${file.name}（${formatSize(file.size)}）`);
            continue;
          }
          if (!canChunkXhr) {
            if (queue.length >= maxFiles) {
              countExceeded.push(file.name);
              continue;
            }
            if (runningBytes + file.size > maxBatchBytes) {
              batchExceeded.push(file.name);
              continue;
            }
          }
          runningBytes += file.size;

          const isLargeChunked = canResumableChunk && file.size > singleRequestMaxBytes;
          const entry = {
            file,
            path: paths[fileIndex] || file.webkitRelativePath || file.name,
            status: "queued",
            isLargeChunked,
            chunkSession: null,
            chunkSessionSignature: "",
          };
          if (isLargeChunked) {
            const savedSessions = readPersistedChunkSessions();
            const pathKey = getChunkSessionSignature(entry);
            // Older keys used only the filename. Verify the actual path with the server before resuming.
            const sig = savedSessions[pathKey] ? pathKey : getChunkSessionSignature({ file });
            if (savedSessions[sig]) {
              entry.chunkSession = savedSessions[sig];
              entry.chunkSessionSignature = sig;
            }
          }
          const row = document.createElement("article");
          row.className = "file-metadata-row";
          entry.row = row;

          const header = document.createElement("div");
          header.className = "file-metadata-header";
          const heading = document.createElement("h3");
          heading.id = `file-heading-${nextFileId}`;
          heading.textContent = entry.path;
          row.setAttribute("aria-labelledby", heading.id);
          const size = document.createElement("span");
          size.className = "file-size";
          size.textContent = formatSize(file.size);
          const statusEl = document.createElement("span");
          statusEl.className = "file-row-status muted";
          statusEl.textContent = entry.chunkSession
            ? "检测到断点会话 · 将尝试续传"
            : isLargeChunked
              ? "大文件 · 将启用分片断点续传"
              : "待上传";
          entry.statusEl = statusEl;
          header.append(heading, size, statusEl);

          if (submittedFiles) {
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "button sm ghost remove-file";
            remove.textContent = "移除";
            remove.setAttribute("aria-label", `移除 ${file.name}`);
            remove.addEventListener("click", () => {
              if (isUploading) return;
              const index = queue.indexOf(entry);
              if (index === -1) return;
              queue.splice(index, 1);
              row.remove();
              syncQueue();
              (
                queue[index]?.row.querySelector("button") ||
                queue[index - 1]?.row.querySelector("button") ||
                fileInput
              )?.focus();
            });
            header.append(remove);
          }
          row.append(header);

          const inferred = inferMetadataFromFilename(file.name);
          const details = document.createElement("details");
          details.className = "file-row-details";
          details.open = true;
          entry.details = details;

          const detailsSummary = document.createElement("summary");
          detailsSummary.className = "file-row-summary";
          detailsSummary.textContent = "展开编辑此文件元数据（标题、分类、标签、日期）";
          detailsSummary.addEventListener("click", () => {
            entry.userToggledDetails = true;
          });
          details.append(detailsSummary);

          const fieldsGrid = document.createElement("div");
          fieldsGrid.className = "file-row-fields-grid";
          let titleCtrl = null;
          let dateCtrl = null;

          [
            { name: "title", label: "标题（可编辑）", type: "textarea", value: inferred.cleanedTitle },
            { name: "description", label: "资料说明", type: "text" },
            { name: "category", label: "分类", type: "select" },
            { name: "tags", label: "标签", type: "text" },
            { name: "document_date", label: "资料日期", type: "date", value: inferred.inferredDate },
          ].forEach((field) => {
            const controlId = `id_file_${nextFileId}_${field.name}`;
            const label = document.createElement("label");
            if (field.name === "title") label.className = "file-title-field";
            label.htmlFor = controlId;
            label.append(typeof document.createTextNode === "function" ? document.createTextNode(field.label) : field.label);
            const control = document.createElement(["select", "textarea"].includes(field.type) ? field.type : "input");
            control.id = controlId;
            control.dataset.fileField = field.name;
            if (field.type === "select") {
              const empty = document.createElement("option");
              empty.value = "";
              empty.textContent = "使用公共分类";
              control.append(empty);
              categories.forEach((category) => {
                const option = document.createElement("option");
                option.value = category.id;
                option.textContent = category.name;
                control.append(option);
              });
            } else if (field.type === "textarea") {
              control.cols = 42;
              control.rows = 2;
              control.maxLength = 255;
              control.value = field.value;
              control.dataset.userEdited = "0";
              entry.title = control;
              titleCtrl = control;
              newTitleInputs.push(control);
              control.addEventListener("input", () => {
                control.dataset.userEdited = "1";
                fitTitle(control);
                if (queue.length === 1 && commonTitle) commonTitle.value = control.value;
              });
            } else {
              control.type = field.type;
              if (field.name === "document_date") {
                control.dataset.userEdited = "0";
                if (field.value) control.value = field.value;
                dateCtrl = control;
                const markDateEdited = () => {
                  control.dataset.userEdited = "1";
                };
                control.addEventListener("input", markDateEdited);
                control.addEventListener("change", markDateEdited);
              }
              if (field.name === "tags") control.maxLength = 500;
              if (field.type === "text") control.placeholder = "留空使用公共信息";
            }
            label.append(control);
            fieldsGrid.append(label);
          });

          const titleChangedByClean = inferred.cleanedTitle !== inferred.rawStem;
          if (titleChangedByClean || inferred.inferredDate) {
            const inferHint = document.createElement("div");
            inferHint.className = "file-infer-hint";
            const hintParts = [];
            if (titleChangedByClean) hintParts.push("已清理文件名标题");
            if (inferred.inferredDate) hintParts.push(`已识别日期 ${inferred.inferredDate}`);
            const hintSpan = document.createElement("span");
            hintSpan.textContent = hintParts.join(" · ");
            const undoInferBtn = document.createElement("button");
            undoInferBtn.type = "button";
            undoInferBtn.className = "button sm ghost file-infer-undo";
            undoInferBtn.textContent = "撤销智能填充";
            undoInferBtn.addEventListener("click", () => {
              if (titleCtrl) {
                titleCtrl.value = inferred.rawStem;
                titleCtrl.dataset.userEdited = "0";
                fitTitle(titleCtrl);
                if (queue.length === 1 && commonTitle) commonTitle.value = titleCtrl.value;
              }
              if (dateCtrl && inferred.inferredDate && dateCtrl.value === inferred.inferredDate) {
                dateCtrl.value = "";
                dateCtrl.dataset.userEdited = "0";
              }
              inferHint.remove();
              announce("已撤销文件名智能填充");
            });
            inferHint.append(hintSpan, undoInferBtn);
            fieldsGrid.append(inferHint);
          }

          details.append(fieldsGrid);
          row.append(details);
          if (fragment) {
            fragment.append(row);
          } else {
            pendingRows.push(row);
          }
          queue.push(entry);
          nextFileId += 1;
        }

        if (fragment) {
          fileMetadata.append(fragment);
        } else if (pendingRows.length) {
          fileMetadata.append(...pendingRows);
        }
        window.TeamInfoUIControls?.enhanceAll(fileMetadata);
        if (newTitleInputs.length) {
          if (typeof requestAnimationFrame === "function") {
            requestAnimationFrame(() => fitTitles(newTitleInputs));
          } else {
            fitTitles(newTitleInputs);
          }
        }

        if (selectionError) {
          const errorParts = [];
          if (oversized.length) {
            errorParts.push(`以下文件超过 ${effectivePerFileLabel}，未加入列表：${oversized.join("；")}。`);
          }
          if (countExceeded.length) {
            errorParts.push(`单批最多上传 ${maxFiles} 个文件，以下文件未加入列表：${countExceeded.join("；")}。`);
          }
          if (batchExceeded.length) {
            const batchLabel = dropZone.dataset.maxBatchLabel || formatSize(maxBatchBytes);
            errorParts.push(`单批总大小不能超过 ${batchLabel}，以下文件未加入列表：${batchExceeded.join("；")}。`);
          }
          if (errorParts.length) {
            errorParts.push("已有队列文件已保留。");
            selectionError.hidden = false;
            selectionError.textContent = errorParts.join(" ");
          } else {
            selectionError.hidden = true;
            selectionError.textContent = "";
          }
        }
        syncQueue();
      };

      fileInput.addEventListener("change", () => {
        if (!submittedFiles) {
          queue.splice(0);
          fileMetadata?.replaceChildren();
        }
        addFiles(fileInput.files);
        if (submittedFiles) fileInput.value = "";
      });
      directoryInput?.addEventListener("change", () => {
        addFiles(directoryInput.files);
        directoryInput.value = "";
      });
      clearFiles?.addEventListener("click", () => {
        if (isUploading) return;
        queue.splice(0);
        fileMetadata?.replaceChildren();
        if (selectionError) {
          selectionError.hidden = true;
          selectionError.textContent = "";
        }
        syncQueue();
        fileInput.focus();
      });

      // Drag and drop on upload page
      if (submittedFiles) {
        syncQueue();
        let dragDepth = 0;
        const isFileDrag = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");
        document.addEventListener("dragover", (event) => {
          if (isFileDrag(event)) event.preventDefault();
        });
        document.addEventListener("drop", (event) => {
          if (!isFileDrag(event)) return;
          event.preventDefault();
          dragDepth = 0;
          dropZone.classList.remove("is-dragging");
        });
        dropZone.addEventListener("dragenter", (event) => {
          if (!isFileDrag(event)) return;
          event.preventDefault();
          dragDepth += 1;
          dropZone.classList.add("is-dragging");
        });
        dropZone.addEventListener("dragleave", () => {
          dragDepth = Math.max(0, dragDepth - 1);
          if (!dragDepth) dropZone.classList.remove("is-dragging");
        });
        dropZone.addEventListener("dragover", (event) => {
          if (isFileDrag(event)) event.dataTransfer.dropEffect = "copy";
        });
        dropZone.addEventListener("drop", async (event) => {
          if (!isFileDrag(event)) return;
          event.preventDefault();
          const files = [];
          const paths = [];
          const entries = Array.from(event.dataTransfer.items || [])
            .filter((item) => item.kind === "file")
            .map((item) => item.webkitGetAsEntry?.());
          const fallback = Array.from(event.dataTransfer.files);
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
              await addFiles(files, paths);
              if (!files.length && selectionError) {
                selectionError.hidden = false;
                selectionError.textContent = "选择的文件夹没有文件。空目录请在项目目录中新建。";
              }
            } else {
              await addFiles(fallback);
            }
          } catch {
            if (selectionError) {
              selectionError.hidden = false;
              selectionError.textContent = "读取文件夹失败，请使用“选择文件夹”按钮重试。";
            }
          }
        });
      }

      // Group validation sync
      let syncGroupError = () => true;
      const publicConfirmBox = document.querySelector("#public-confirm-box");
      const publicConfirmInput = document.querySelector("#id_confirm_public");
      const publicGroupIds = new Set(
        (groupSet?.dataset.publicGroupIds || "")
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean)
      );
      const hasPrivateGroups = groupSet?.dataset.hasPrivateGroups === "1";
      const syncPublicConfirm = () => {
        if (!groupSet || !publicConfirmBox || !publicConfirmInput) return false;
        const choices = Array.from(groupSet.querySelectorAll('input[type="checkbox"]'));
        const needsConfirm =
          hasPrivateGroups && choices.some((choice) => choice.checked && publicGroupIds.has(choice.value));
        publicConfirmBox.hidden = !needsConfirm;
        if (!needsConfirm) {
          publicConfirmInput.checked = false;
          publicConfirmBox.querySelectorAll("[data-server-field-error]").forEach((el) => el.remove());
        }
        return needsConfirm;
      };
      publicConfirmInput?.addEventListener("change", () => {
        if (publicConfirmInput.checked) {
          publicConfirmBox?.querySelectorAll("[data-server-field-error]").forEach((el) => el.remove());
        }
      });
      if (groupSet) {
        const choices = Array.from(groupSet.querySelectorAll('input[type="checkbox"]'));
        const groupError = document.querySelector("#group-error");
        syncGroupError = (isError, customMessage = "") => {
          const desc = isError ? "group-help group-error" : "group-help";
          groupSet.setAttribute("aria-describedby", desc);
          choices.forEach((choice) => {
            choice.setAttribute("aria-describedby", desc);
            choice.setAttribute("aria-invalid", isError ? "true" : "false");
          });
          if (groupError) {
            if (isError) {
              groupError.textContent = customMessage || groupError.textContent.trim() || "请至少选择一个所属项目/课题组。";
              groupError.hidden = false;
            } else {
              groupError.hidden = true;
              groupError.textContent = "";
            }
          }
          return !isError;
        };
        const initialGroupError = groupError && !groupError.hidden ? groupError.textContent.trim() : "";
        syncGroupError(Boolean(initialGroupError), initialGroupError);
        choices.forEach((choice) => {
          choice.addEventListener("change", () => {
            const valid = choices.some((item) => item.checked);
            syncGroupError(!valid, valid ? "" : "请至少选择一个所属项目/课题组。");
            syncPublicConfirm();
            syncExtractZipState();
          });
        });
      }
      syncFolderGroup();
      syncPublicConfirm();
      syncExtractZipState();

      const clearServerErrors = () => {
        form.querySelectorAll(".alert.error").forEach((el) => el.remove());
        form.querySelectorAll("[data-server-field-error]").forEach((el) => el.remove());
      };

      const renderFieldErrors = (fieldErrors) => {
        if (!fieldErrors || typeof fieldErrors !== "object") return;
        const escapeName =
          typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? CSS.escape
            : (val) => String(val).replace(/([^a-zA-Z0-9_-])/g, "\\$1");
        Object.entries(fieldErrors).forEach(([fieldName, msgs]) => {
          if (fieldName === "confirm_public" && publicConfirmBox) {
            publicConfirmBox.hidden = false;
          }
          const target = form.querySelector(`[name="${escapeName(fieldName)}"]`);
          const parentDetails = target?.closest("details");
          if (parentDetails) parentDetails.open = true;
          const container = target?.closest("#public-confirm-box, fieldset, .field, .form-card") || form;
          (Array.isArray(msgs) ? msgs : [msgs]).forEach((msg) => {
            const err = document.createElement("small");
            err.className = "field-error";
            err.setAttribute("data-server-field-error", "1");
            err.setAttribute("role", "alert");
            err.textContent = String(msg);
            container.append(err);
          });
        });
      };

      const validateBeforeUpload = (entries) => {
        if (submittedFiles && (!entries || entries.length === 0)) {
          if (selectionError) {
            selectionError.hidden = false;
            selectionError.textContent = "请选择至少一个文件。";
          }
          const picker = document.querySelector("[data-file-picker]:not([hidden])");
          if (picker) {
            document.getElementById(picker.getAttribute("for"))?.focus();
          } else {
            fileInput.focus();
          }
          return false;
        }
        if (groupSet) {
          const choices = Array.from(groupSet.querySelectorAll('input[type="checkbox"]'));
          if (!choices.some((choice) => choice.checked)) {
            syncGroupError(true, "请至少选择一个所属项目/课题组。");
            if (choices.length) choices[0].focus();
            else {
              groupSet.tabIndex = -1;
              groupSet.focus();
            }
            return false;
          }
          if (syncPublicConfirm() && publicConfirmInput && !publicConfirmInput.checked) {
            clearServerErrors();
            const container = publicConfirmBox;
            if (container) {
              const err = document.createElement("small");
              err.className = "field-error";
              err.setAttribute("data-server-field-error", "1");
              err.setAttribute("role", "alert");
              err.textContent = "请勾选确认框后再上传至公共资料组。";
              container.append(err);
            }
            publicConfirmInput.focus();
            return false;
          }
        }
        if (!form.checkValidity()) {
          form.reportValidity();
          return false;
        }
        return true;
      };

      const showBanner = (message, { level = "error", batchUrl = "" } = {}) => {
        let alertBox = form.querySelector("[data-upload-alert]");
        if (!alertBox) {
          alertBox = document.createElement("div");
          alertBox.setAttribute("role", "alert");
          alertBox.setAttribute("data-upload-alert", "");
          alertBox.tabIndex = -1;
          form.prepend(alertBox);
        }
        alertBox.className = `alert ${level}`;
        alertBox.replaceChildren();
        const span = document.createElement("span");
        span.textContent = message;
        alertBox.append(span);
        if (batchUrl) {
          const link = document.createElement("a");
          link.className = "button sm secondary";
          link.href = batchUrl;
          link.textContent = "查看本次批次详情";
          alertBox.append(link);
        }
        alertBox.focus();
      };

      const clearDuplicatePanel = () => {
        if (duplicatePanel) duplicatePanel.hidden = true;
        if (duplicateList) duplicateList.replaceChildren();
      };

      const renderDuplicateChoices = (duplicateItems) => {
        if (!duplicatePanel || !duplicateList || !duplicateItems.length) return false;
        duplicateList.replaceChildren();
        duplicateItems.forEach(({ entry, matches, filename, sha256 }) => {
          const itemEl = document.createElement("article");
          itemEl.className = "upload-duplicate-item";

          const head = document.createElement("div");
          head.className = "upload-duplicate-head";
          const titleEl = document.createElement("strong");
          titleEl.textContent = filename || entry?.path || entry?.file?.name || "重复文件";
          head.append(titleEl);
          if (sha256) {
            const hashEl = document.createElement("code");
            hashEl.className = "tabular";
            hashEl.textContent = `${sha256.slice(0, 12)}…`;
            head.append(hashEl);
          }
          itemEl.append(head);

          const linksWrap = document.createElement("ul");
          linksWrap.className = "upload-duplicate-match-links";
          matches.forEach((m) => {
            const li = document.createElement("li");
            const link = document.createElement("a");
            link.className = "table-action";
            link.href = m.detail_url || `/materials/${m.material_id}/`;
            link.target = "_blank";
            link.rel = "noopener";
            link.textContent = `查看现有资料：${m.title}（v${m.version_number}）`;
            li.append(link);
            linksWrap.append(li);
          });
          itemEl.append(linksWrap);

          const fieldset = document.createElement("fieldset");
          fieldset.className = "upload-duplicate-choices";
          const legend = document.createElement("legend");
          legend.textContent = `选择处理方式（${titleEl.textContent}）`;
          fieldset.append(legend);

          const radioGroupName = `dup_choice_${nextFileId}_${Math.random().toString(36).slice(2, 7)}`;
          const manageableMatches = matches.filter((m) => Boolean(m.can_manage));
          if (!entry.duplicateResolution) {
            entry.duplicateResolution = manageableMatches.length
              ? `new_version:${manageableMatches[0].material_id}`
              : "separate";
          }

          manageableMatches.forEach((m) => {
            const val = `new_version:${m.material_id}`;
            const label = document.createElement("label");
            label.className = "radio-choice";
            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = radioGroupName;
            radio.value = val;
            radio.checked = entry.duplicateResolution === val;
            radio.addEventListener("change", () => {
              if (radio.checked) entry.duplicateResolution = val;
            });
            const span = document.createElement("span");
            span.textContent = `作为新版本上传 (v+1) → ${m.title}（当前 v${m.version_number}，将升级为 v${m.version_number + 1}）`;
            label.append(radio, span);
            fieldset.append(label);
          });

          const sepLabel = document.createElement("label");
          sepLabel.className = "radio-choice";
          const sepRadio = document.createElement("input");
          sepRadio.type = "radio";
          sepRadio.name = radioGroupName;
          sepRadio.value = "separate";
          sepRadio.checked = entry.duplicateResolution === "separate";
          sepRadio.addEventListener("change", () => {
            if (sepRadio.checked) entry.duplicateResolution = "separate";
          });
          const sepSpan = document.createElement("span");
          sepSpan.textContent = "创建独立条目（仍保留为新的资料记录）";
          sepLabel.append(sepRadio, sepSpan);
          fieldset.append(sepLabel);

          itemEl.append(fieldset);
          duplicateList.append(itemEl);
        });
        duplicatePanel.hidden = false;
        duplicatePanel.tabIndex = -1;
        duplicatePanel.focus?.();
        announce("检测到内容相同的已有资料，请选择处理方式后重新点击开始上传。");
        return true;
      };

      const computeSha256Hex = async (blobOrFile, { signal, onProgress } = {}) => {
        if (!hasher?.computeSha256Hex) return "";
        const limits = getLimits();
        const fastPathLimit = Math.max(24 * 1024 * 1024, limits.chunkedPartSize);
        return await hasher.computeSha256Hex(blobOrFile, { signal, onProgress, fastPathLimit });
      };

      const precheckDuplicatesIfSecure = async (entriesToCheck) => {
        if (!canClientHash || !checkHashUrl || typeof window.fetch !== "function") {
          return false;
        }
        const limits = getLimits();
        const unchecked = entriesToCheck.filter(
          (entry) =>
            !entry.duplicateChecked &&
            !entry.duplicateResolution &&
            (entry.file?.size || 0) <= limits.singleRequestMaxBytes,
        );
        if (!unchecked.length) return false;
        const csrfToken = getCsrfToken();
        const hashes = [];
        const entryByIndex = [];
        const precheckCtrl = typeof AbortController === "function" ? new AbortController() : null;
        if (precheckCtrl) activeFetchControllers.add(precheckCtrl);
        abortReason = null;
        if (progressWrap) progressWrap.hidden = false;
        if (progressEl) {
          progressEl.max = 100;
          progressEl.value = 0;
          progressEl.textContent = "0%";
        }
        if (cancelBtn) cancelBtn.hidden = false;

        try {
          for (let idx = 0; idx < unchecked.length; idx += 1) {
            const entry = unchecked[idx];
            if (precheckCtrl?.signal?.aborted || abortReason === "user") {
              return true;
            }
            const prevStatusText = entry.statusEl?.textContent || "";
            if (entry.statusEl) entry.statusEl.textContent = "计算校验和…";
            if (progressLabel) {
              progressLabel.textContent = `正在校验文件指纹 (${idx + 1}/${unchecked.length}, 0%)…`;
            }
            try {
              const hex =
                entry.sha256 ||
                (await computeSha256Hex(entry.file, {
                  signal: precheckCtrl?.signal,
                  onProgress: (done, total) => {
                    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 100;
                    if (progressEl) {
                      progressEl.value = pct;
                      progressEl.textContent = `${pct}%`;
                    }
                    if (progressLabel) {
                      progressLabel.textContent = `正在校验文件指纹 (${idx + 1}/${unchecked.length}, ${pct}%)…`;
                    }
                  },
                }));
              if (hex) {
                entry.sha256 = hex;
                hashes.push(hex);
                entryByIndex.push(entry);
              } else {
                entry.duplicateChecked = true;
              }
            } catch (err) {
              if (err?.name === "AbortError" || abortReason === "user") {
                if (entry.statusEl && entry.statusEl.textContent === "计算校验和…") {
                  entry.statusEl.textContent = prevStatusText || "已取消";
                }
                return true;
              }
              entry.duplicateChecked = true;
            }
            if (entry.statusEl && entry.statusEl.textContent === "计算校验和…") {
              entry.statusEl.textContent = prevStatusText || "待上传";
            }
          }
          if (!hashes.length) return false;
          const resp = await fetchWithAbort(checkHashUrl, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Accept": "application/json",
              "X-Requested-With": "XMLHttpRequest",
              ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
            },
            body: JSON.stringify({ hashes }),
          });
          if (!resp.ok) return false;
          const data = await resp.json();
          const dupItems = [];
          entryByIndex.forEach((entry, idx) => {
            entry.duplicateChecked = true;
            const res = Array.isArray(data?.results) ? data.results[idx] : null;
            const hits = res?.matches || data?.matches?.[entry.sha256] || [];
            if (Array.isArray(hits) && hits.length > 0) {
              dupItems.push({
                entry,
                matches: hits,
                filename: entry.path || entry.file.name,
                sha256: entry.sha256,
              });
            }
          });
          if (dupItems.length > 0) {
            return renderDuplicateChoices(dupItems);
          }
        } catch (err) {
          if (err?.name === "AbortError" || abortReason === "user") {
            return true;
          }
          return false;
        } finally {
          if (precheckCtrl) activeFetchControllers.delete(precheckCtrl);
          if (progressWrap) progressWrap.hidden = true;
          if (cancelBtn) cancelBtn.hidden = true;
        }
        return false;
      };

      const sendUpload = (entriesToSend) => {
        if (!canChunkXhr || !progressWrap || !progressEl || !progressLabel) {
          return false;
        }
        if (isUploading) return true;
        clearServerErrors();

        if (typeof navigator !== "undefined" && navigator.onLine === false) {
          entriesToSend.forEach((entry) => {
            entry.status = "paused";
            entry.row.classList.remove("is-failed", "is-done");
            entry.row.classList.add("is-paused");
            if (entry.statusEl) entry.statusEl.textContent = "网络中断已暂停";
          });
          if (retryBtn) retryBtn.hidden = false;
          updateQueueWarnings();
          showBanner("当前网络已断开，已选文件已保留，恢复网络后请点击“重试失败项”继续上传。");
          return true;
        }

        const limits = getLimits();
        const canResumableChunk = Boolean(canChunkXhr && limits.chunkedInitUrl && typeof window.fetch === "function");
        const standardEntries = entriesToSend.filter(
          (entry) => !canResumableChunk || (entry.file?.size || 0) <= limits.singleRequestMaxBytes,
        );
        const largeEntries = entriesToSend.filter(
          (entry) => canResumableChunk && (entry.file?.size || 0) > limits.singleRequestMaxBytes,
        );
        const chunks = planChunks(standardEntries, limits.chunkMaxFiles, limits.chunkMaxBytes);
        const totalChunks = chunks.length;
        const batchTotalBytes = Math.max(
          1,
          entriesToSend.reduce((sum, entry) => sum + entry.file.size, 0)
        );
        const chunkBytesList = chunks.map((chunk) =>
          Math.max(
            1,
            chunk.reduce((sum, entry) => sum + entry.file.size, 0)
          )
        );

        standardEntries.forEach((entry) => {
          entry.status = "queued";
          entry.row.classList.remove("is-failed", "is-done", "is-paused");
          if (entry.statusEl) entry.statusEl.textContent = totalChunks > 1 ? "等待分片上传…" : "上传中…";
        });
        largeEntries.forEach((entry) => {
          entry.status = "queued";
          entry.row.classList.remove("is-failed", "is-done", "is-paused");
          if (entry.statusEl) entry.statusEl.textContent = "等待分片断点续传…";
        });

        setUploadingState(true);
        abortReason = null;
        activeChunkAbortUrl = "";
        if (retryBtn) retryBtn.hidden = true;
        if (cancelBtn) cancelBtn.hidden = false;
        progressWrap.hidden = false;
        if (progressMeta) progressMeta.hidden = false;
        progressEl.max = 100;
        progressEl.value = 0;
        progressEl.textContent = "0%";
        progressLabel.textContent =
          largeEntries.length > 0 && totalChunks === 0
            ? `正在准备大文件分片续传 ${largeEntries.length} 个文件（0%）…`
            : totalChunks > 1
              ? `正在分片上传 ${entriesToSend.length} 个文件（第 1/${totalChunks} 批，0%）…`
              : `正在上传 ${entriesToSend.length} 个文件（0%）…`;

        let completedBytes = 0;
        let smoothedBps = 0;
        let lastSampleTime = performance.now();
        let lastSampleBytes = 0;
        const chunkLoadedBytes = new Array(totalChunks).fill(0);
        let largeInFlightBytes = 0;

        const updateTelemetry = (chunkIndex, customStatusText = "", customLabel = "") => {
          const inFlightBytes = chunkLoadedBytes.reduce((sum, val) => sum + val, 0) + largeInFlightBytes;
          const loadedTotal = Math.min(batchTotalBytes, completedBytes + inFlightBytes);
          const pct = Math.min(100, Math.round((loadedTotal / batchTotalBytes) * 100));
          const now = performance.now();
          if (now - lastSampleTime >= 250 && loadedTotal >= lastSampleBytes) {
            const dt = (now - lastSampleTime) / 1000;
            if (dt > 0) {
              const instantBps = (loadedTotal - lastSampleBytes) / dt;
              smoothedBps = smoothedBps > 0 ? 0.3 * instantBps + 0.7 * smoothedBps : instantBps;
            }
            lastSampleTime = now;
            lastSampleBytes = loadedTotal;
          }
          if (customLabel) {
            progressEl.value = pct;
            progressEl.textContent = `${pct}%`;
            progressLabel.textContent = customLabel;
          } else if (pct >= 100 && chunkIndex >= totalChunks - 1 && largeEntries.length === 0) {
            progressEl.removeAttribute("value");
            progressEl.textContent = "100%";
            progressLabel.textContent = "文件已发送，正在等待服务器保存与入队…";
          } else {
            progressEl.value = pct;
            progressEl.textContent = `${pct}%`;
            progressLabel.textContent =
              totalChunks > 1
                ? `正在分片上传 ${entriesToSend.length} 个文件（第 ${chunkIndex + 1}/${totalChunks} 批，${pct}%）…`
                : `正在上传 ${entriesToSend.length} 个文件（${pct}%）…`;
          }
          if (chunkStatusEl) {
            chunkStatusEl.textContent =
              customStatusText || (totalChunks > 1 ? `分片 ${chunkIndex + 1} / ${totalChunks}` : "单批直传");
          }
          if (transferredEl) {
            transferredEl.textContent = `${formatSize(loadedTotal)} / ${formatSize(batchTotalBytes)}`;
          }
          if (speedEl) {
            speedEl.textContent = smoothedBps > 0 ? formatSpeed(smoothedBps) : "计算速率中…";
          }
          if (etaEl) {
            etaEl.textContent =
              smoothedBps > 0 ? formatEta(Math.max(0, batchTotalBytes - loadedTotal) / smoothedBps) : "剩余时间计算中";
          }
        };

        updateTelemetry(0);

        const finishUi = (keepProgressVisible = false) => {
          setUploadingState(false);
          activeXhrs.clear();
          activeFetchControllers.clear();
          activeChunkAbortUrl = "";
          if (!keepProgressVisible) {
            progressWrap.hidden = true;
            if (progressMeta) progressMeta.hidden = true;
          }
          if (cancelBtn) cancelBtn.hidden = true;
          if (retryBtn) {
            retryBtn.hidden = !queue.some((entry) => entry.status === "failed" || entry.status === "paused");
          }
          updateQueueWarnings();
        };

        const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

        const buildLargeEntryMetadata = (entry) => {
          const fd = new FormData(form);
          const groupIds = fd
            .getAll("groups")
            .map((v) => Number.parseInt(String(v), 10))
            .filter((n) => Number.isFinite(n) && n > 0);
          const folderRaw = Number.parseInt(String(fd.get("folder") || ""), 10);
          const folderId = Number.isFinite(folderRaw) && folderRaw > 0 ? folderRaw : null;
          const collectionIds = fd
            .getAll("collections")
            .map((v) => Number.parseInt(String(v), 10))
            .filter((n) => Number.isFinite(n) && n > 0);
          const fieldVal = (name) => entry.row.querySelector(`[data-file-field="${name}"]`)?.value || "";
          const catRaw = Number.parseInt(String(fieldVal("category") || fd.get("category") || ""), 10);
          const categoryId = Number.isFinite(catRaw) && catRaw > 0 ? catRaw : null;
          const extraMeta = {};
          for (const [k, v] of fd.entries()) {
            if (k.startsWith("extra_") && typeof v === "string" && v.trim()) {
              extraMeta[k.slice(6)] = v;
            }
          }
          const metadata = {
            title: String(fieldVal("title") || fd.get("title") || entry.file.name).trim().slice(0, 255),
            description: String(fieldVal("description") || fd.get("description") || "").trim(),
            tags: String(fieldVal("tags") || fd.get("tags") || "").trim().slice(0, 500),
            change_note: String(fieldVal("change_note") || fd.get("change_note") || "").trim().slice(0, 300),
            version_label: String(fieldVal("version_label") || fd.get("version_label") || "").trim().slice(0, 64),
            record_type: String(fd.get("record_type") || "material"),
            lifecycle_status: String(fd.get("lifecycle_status") || ""),
            relative_path: entry.path || entry.file.name,
            content_type: entry.file.type || "application/octet-stream",
            collection_ids: collectionIds,
          };
          if (categoryId !== null) metadata.category_id = categoryId;
          const docDate = String(fieldVal("document_date") || fd.get("document_date") || "").trim();
          if (docDate) metadata.document_date = docDate;
          if (Object.keys(extraMeta).length) metadata.extra_metadata = extraMeta;
          if (currentBatchId !== null) metadata.batch_id = currentBatchId;
          if (metadata.record_type === "publication") {
            const pub = {};
            const jId = Number.parseInt(String(fd.get("journal") || ""), 10);
            if (Number.isFinite(jId) && jId > 0) pub.journal_id = jId;
            [
              "journal_name",
              "authors",
              "author_role",
              "corresponding_authors",
              "publication_date",
              "publication_year",
              "publication_month",
              "bibtex_raw",
              "volume",
              "issue",
              "pages",
              "doi",
              "url",
            ].forEach((pf) => {
              const pv = fd.get(pf);
              if (typeof pv === "string" && pv.trim()) pub[pf] = pv.trim();
            });
            metadata.publication = pub;
          }
          return {
            group_ids: groupIds,
            folder_id: folderId,
            confirm_public: fd.get("confirm_public") === "yes",
            metadata,
          };
        };

        const uploadLargeEntry = async (entry) => {
          if (!chunked?.uploadLargeEntry) {
            entry.status = "failed";
            entry.row.classList.add("is-failed");
            if (entry.statusEl) entry.statusEl.textContent = "分片上传模块未加载";
            return {
              halted: "http",
              errorMeta: { status: 0, payload: { errors: ["分片上传模块未加载，请刷新页面后重试。"] } },
            };
          }
          return await chunked.uploadLargeEntry(
            {
              form,
              folderSelect,
              limits,
              totalChunks,
              getCsrfToken,
              fetchWithAbort,
              computeSha256Hex,
              canClientHash,
              buildLargeEntryMetadata,
              activeXhrs,
              getAbortReason: () => abortReason,
              setActiveChunkAbortUrl: (url) => {
                activeChunkAbortUrl = url;
              },
              getCompletedBytes: () => completedBytes,
              setCompletedBytes: (val) => {
                completedBytes = val;
              },
              setLargeInFlightBytes: (val) => {
                largeInFlightBytes = val;
              },
              getBatchState: () => ({ currentBatchId, currentBatchUrl }),
              setBatchState: ({ batchId, batchUrl }) => {
                if (batchId !== undefined) currentBatchId = batchId;
                if (batchUrl !== undefined) currentBatchUrl = batchUrl;
              },
              updateTelemetry,
            },
            entry,
          );
        };

        const uploadSingleChunk = (chunkEntries, chunkIndex) =>
          new Promise((resolve) => {
            const fd = new FormData(form);
            fd.delete("files");
            fd.delete("directory_files");
            for (const key of Array.from(fd.keys())) {
              if (/^file_\d+_/.test(key)) fd.delete(key);
            }
            const relPaths = [];
            chunkEntries.forEach((entry, idx) => {
              fd.append("files", entry.file);
              relPaths.push(entry.path || entry.file.name);
              entry.row.querySelectorAll("[data-file-field]").forEach((ctrl) => {
                fd.set(`file_${idx}_${ctrl.dataset.fileField}`, ctrl.value);
              });
              if (entry.duplicateResolution) {
                fd.set(`file_${idx}_duplicate_resolution`, entry.duplicateResolution);
              }
              entry.status = "uploading";
              entry.row.classList.remove("is-failed", "is-done", "is-paused");
              if (entry.statusEl) entry.statusEl.textContent = "上传中…";
            });
            fd.set("relative_paths", JSON.stringify(relPaths));
            if (currentBatchId !== null) {
              fd.set("batch_id", String(currentBatchId));
            }

            const xhr = new XMLHttpRequest();
            activeXhrs.add(xhr);
            xhr.open("POST", form.getAttribute("action") || window.location.href, true);
            xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
            xhr.setRequestHeader("Accept", "application/json");

            xhr.upload.addEventListener("progress", (progressEvent) => {
              if (!progressEvent.lengthComputable || !progressEvent.total) return;
              const ratio = Math.min(1, progressEvent.loaded / progressEvent.total);
              chunkLoadedBytes[chunkIndex] = Math.round(chunkBytesList[chunkIndex] * ratio);
              updateTelemetry(chunkIndex);
            });

            xhr.addEventListener("load", () => {
              activeXhrs.delete(xhr);
              chunkLoadedBytes[chunkIndex] = 0;
              let payload = null;
              try {
                payload = JSON.parse(xhr.responseText || "{}");
              } catch {
                payload = null;
              }
              resolve({ kind: "load", status: xhr.status, payload, chunkEntries, chunkIndex });
            });

            xhr.addEventListener("error", () => {
              activeXhrs.delete(xhr);
              chunkLoadedBytes[chunkIndex] = 0;
              resolve({ kind: "error", status: xhr.status, payload: null, chunkEntries, chunkIndex });
            });

            xhr.addEventListener("abort", () => {
              activeXhrs.delete(xhr);
              chunkLoadedBytes[chunkIndex] = 0;
              resolve({ kind: "abort", status: 0, payload: null, chunkEntries, chunkIndex });
            });

            xhr.send(fd);
          });

        (async () => {
          let haltedReason = null;
          let lastErrorMeta = null;

          const processChunkOutcome = (outcome) => {
            const { kind, status, payload, chunkEntries, chunkIndex } = outcome;
            if (kind === "abort") {
              if (abortReason === "network") {
                chunkEntries.forEach((entry) => {
                  entry.status = "failed";
                  entry.row.classList.add("is-failed");
                  if (entry.statusEl) entry.statusEl.textContent = "网络中断";
                });
                haltedReason = "network";
              } else {
                chunkEntries.forEach((entry) => {
                  entry.status = "queued";
                  entry.row.classList.remove("is-failed", "is-paused");
                  if (entry.statusEl) entry.statusEl.textContent = "已取消";
                });
                haltedReason = "user";
              }
              return;
            }
            if (kind === "error") {
              chunkEntries.forEach((entry) => {
                entry.status = "failed";
                entry.row.classList.add("is-failed");
                if (entry.statusEl) entry.statusEl.textContent = "网络中断";
              });
              haltedReason = "network";
              return;
            }

            if (payload && payload.batch_id) {
              currentBatchId = payload.batch_id;
              if (payload.batch_url) currentBatchUrl = payload.batch_url;
            } else if (payload && (payload.redirect_url || payload.batch_url)) {
              currentBatchUrl = payload.redirect_url || payload.batch_url;
            }

            if (status === 409 && payload && payload.duplicate_confirmation_required && Array.isArray(payload.duplicates)) {
              const dupItems = [];
              payload.duplicates.forEach((dup) => {
                const entry = chunkEntries[dup.index];
                if (!entry) return;
                entry.status = "queued";
                entry.row.classList.remove("is-failed", "is-done", "is-paused");
                if (entry.statusEl) entry.statusEl.textContent = "待确认重复项";
                dupItems.push({
                  entry,
                  matches: dup.matches || [],
                  filename: dup.filename || entry.file.name,
                  sha256: dup.sha256 || "",
                });
              });
              chunkEntries.forEach((entry) => {
                if (entry.status === "uploading") {
                  entry.status = "queued";
                  entry.row.classList.remove("is-failed", "is-done", "is-paused");
                  if (entry.statusEl) entry.statusEl.textContent = "待上传";
                }
              });
              lastErrorMeta = { status, payload, duplicateItems: dupItems };
              haltedReason = "duplicate";
              return;
            }

            if (payload && Array.isArray(payload.items) && payload.items.length) {
              payload.items.forEach((result) => {
                const entry = chunkEntries[result.index];
                if (!entry) return;
                if (result.ok) {
                  completedBytes += entry.file.size || 0;
                  entry.status = "done";
                  entry.row.classList.add("is-done");
                  entry.row.classList.remove("is-failed", "is-paused");
                  if (entry.statusEl) entry.statusEl.textContent = "已入库";
                } else {
                  entry.status = "failed";
                  entry.row.classList.add("is-failed");
                  entry.row.classList.remove("is-done", "is-paused");
                  if (entry.statusEl) entry.statusEl.textContent = `失败：${result.error || "请重试"}`;
                }
              });
              return;
            }

            if (status === 200 && payload && payload.ok) {
              chunkEntries.forEach((entry) => {
                completedBytes += entry.file.size || 0;
                entry.status = "done";
                entry.row.classList.add("is-done");
                entry.row.classList.remove("is-failed", "is-paused");
                if (entry.statusEl) entry.statusEl.textContent = "已入库";
              });
              return;
            }

            chunkEntries.forEach((entry) => {
              entry.status = "failed";
              entry.row.classList.add("is-failed");
              entry.row.classList.remove("is-done", "is-paused");
              if (entry.statusEl) {
                entry.statusEl.textContent = status === 413 ? "请求体过大" : "上传未通过";
              }
            });
            lastErrorMeta = { status, payload };
            if (payload && payload.field_errors && typeof payload.field_errors === "object" && Object.keys(payload.field_errors).length) {
              haltedReason = "validation";
            } else if (
              status === 401 ||
              status === 403 ||
              currentBatchId === null ||
              (status !== 413 && (status >= 500 || status === 429))
            ) {
              haltedReason = haltedReason || "http";
            }
          };

          if (totalChunks > 0) {
            // Chunk 0 always runs first so currentBatchId is established cleanly
            const firstOutcome = await uploadSingleChunk(chunks[0], 0);
            processChunkOutcome(firstOutcome);
            let nextChunkIdx = 1;

            if (!haltedReason && nextChunkIdx < totalChunks) {
              const workerCount = currentBatchId !== null ? Math.min(limits.chunkConcurrency, totalChunks - 1) : 1;
              const runWorker = async () => {
                while (!haltedReason) {
                  const myIdx = nextChunkIdx;
                  if (myIdx >= totalChunks) break;
                  nextChunkIdx += 1;
                  const outcome = await uploadSingleChunk(chunks[myIdx], myIdx);
                  processChunkOutcome(outcome);
                }
              };
              await Promise.all(Array.from({ length: workerCount }, () => runWorker()));
            }

            // Mark any unsent entries after halt
            if (haltedReason) {
              for (let idx = nextChunkIdx; idx < totalChunks; idx += 1) {
                chunks[idx].forEach((entry) => {
                  if (entry.status === "done" || entry.status === "failed") return;
                  if (haltedReason === "duplicate") {
                    entry.status = "queued";
                    entry.row.classList.remove("is-failed", "is-paused");
                    if (entry.statusEl) entry.statusEl.textContent = "待上传";
                  } else if (haltedReason === "user") {
                    entry.status = "queued";
                    entry.row.classList.remove("is-failed", "is-paused");
                    if (entry.statusEl) entry.statusEl.textContent = "已取消";
                  } else {
                    entry.status = "paused";
                    entry.row.classList.add("is-paused");
                    entry.row.classList.remove("is-failed", "is-done");
                    if (entry.statusEl) {
                      entry.statusEl.textContent = haltedReason === "network" ? "网络中断已暂停" : "已暂停待重试";
                    }
                  }
                });
              }
            }
          }

          if (!haltedReason && largeEntries.length > 0) {
            for (const largeEntry of largeEntries) {
              if (abortReason === "user") {
                haltedReason = "user";
                break;
              }
              const outcome = await uploadLargeEntry(largeEntry);
              if (outcome.halted) {
                haltedReason = outcome.halted;
                lastErrorMeta = outcome.errorMeta || lastErrorMeta;
                if (outcome.halted === "duplicate" || outcome.halted === "user" || outcome.halted === "network") {
                  break;
                }
              }
            }
            if (haltedReason) {
              largeEntries.forEach((largeEntry) => {
                if (largeEntry.status !== "queued") return;
                if (haltedReason === "user") {
                  if (largeEntry.statusEl) largeEntry.statusEl.textContent = "已取消";
                } else if (haltedReason !== "duplicate") {
                  largeEntry.status = "paused";
                  largeEntry.row.classList.add("is-paused");
                  if (largeEntry.statusEl) largeEntry.statusEl.textContent = "已暂停待续传";
                }
              });
            }
          }

          if (haltedReason === "duplicate") {
            finishUi(false);
            if (lastErrorMeta?.duplicateItems?.length) {
              renderDuplicateChoices(lastErrorMeta.duplicateItems);
            }
            showBanner("检测到内容相同的已有资料，请在下方选择处理方式后重新点击“开始上传”。", {
              level: "warning",
            });
            return;
          }

          if (haltedReason === "user") {
            finishUi(false);
            showBanner("上传已取消，已选文件仍保留。", { level: "warning", batchUrl: currentBatchUrl });
            return;
          }

          if (haltedReason === "network") {
            finishUi(true);
            progressLabel.textContent = "网络中断，已选文件已保留。";
            if (etaEl) etaEl.textContent = "等待网络恢复";
            showBanner("网络异常导致上传中断，未发送分片已暂停并保留，恢复网络后请点击“重试失败项”。", {
              level: "error",
              batchUrl: currentBatchUrl,
            });
            return;
          }

          const totalSuccess = entriesToSend.filter((entry) => entry.status === "done").length;
          const totalFailed = entriesToSend.filter((entry) => entry.status === "failed").length;
          const anyRemainingUnsent = queue.some((entry) => entry.status !== "done");

          if (totalFailed === 0 && !anyRemainingUnsent && currentBatchUrl) {
            entriesToSend.forEach((entry) => {
              entry.status = "done";
              entry.row.classList.add("is-done");
              if (entry.statusEl) entry.statusEl.textContent = "已入库";
            });
            window.location.assign(currentBatchUrl);
            return;
          }

          if (lastErrorMeta && totalSuccess === 0 && (totalChunks <= 1 || haltedReason === "http" || haltedReason === "validation")) {
            const { status, payload } = lastErrorMeta;
            finishUi(false);
            const hasFieldErrors = Boolean(
              payload &&
                payload.field_errors &&
                typeof payload.field_errors === "object" &&
                Object.keys(payload.field_errors).length,
            );
            let errorBannerMsg = "";
            if (payload?.code === "QUOTA_EXCEEDED") {
              errorBannerMsg = "分片暂存配额不足。请先完成其他上传，或等待旧会话到期后重试。";
            } else if (payload?.code === "INSUFFICIENT_STORAGE") {
              errorBannerMsg = "服务器可用空间不足，请联系管理员检查存储后再重试。";
            } else if (status === 401 || status === 403) {
              errorBannerMsg = "请在新标签页核对登录状态和项目权限，确认后再回到此页重试。";
            } else if (status === 413) {
              errorBannerMsg = "请求体过大（HTTP 413），请减少单批文件总量后重试；已选文件仍保留。";
            } else if (hasFieldErrors) {
              renderFieldErrors(payload.field_errors);
              if (Array.isArray(payload.errors) && payload.errors.length) {
                errorBannerMsg = `${payload.errors.join("；")}（已选文件仍保留。）`;
              } else {
                errorBannerMsg = "表单校验未通过，请检查下方提示后重试。（已选文件仍保留。）";
              }
            } else if (payload && Array.isArray(payload.errors) && payload.errors.length) {
              errorBannerMsg = `${payload.errors.join("；")}（已选文件仍保留。）`;
            } else if (payload && payload.error) {
              errorBannerMsg = `${payload.error}（已选文件仍保留。）`;
            } else {
              errorBannerMsg = `上传失败（HTTP ${status}），已选文件仍保留，可点击重试。`;
            }
            progressEl.value = 0;
            progressEl.textContent = "0%";
            progressLabel.textContent = errorBannerMsg;
            showBanner(errorBannerMsg);
            return;
          }

          finishUi(true);
          const completedPct = Math.min(100, Math.round((completedBytes / batchTotalBytes) * 100));
          progressEl.value = haltedReason ? completedPct : 100;
          progressEl.textContent = `${progressEl.value}%`;
          progressLabel.textContent =
            totalChunks > 1
              ? `分片处理完成：${totalSuccess} 个成功，${totalFailed} 个失败。`
              : `部分完成：${totalSuccess} 个成功，${totalFailed} 个失败。`;
          if (etaEl) etaEl.textContent = haltedReason ? "已暂停" : "已完成";

          renderFieldErrors(lastErrorMeta?.payload?.field_errors);

          showBanner(
            `本次上传 ${totalSuccess} 个成功，${totalFailed} 个失败。可点击“重试失败项”补传失败文件。`,
            { level: totalSuccess > 0 ? "warning" : "error", batchUrl: currentBatchUrl }
          );
        })();

        return true;
      };

      cancelBtn?.addEventListener("click", () => {
        abortReason = "user";
        activeXhrs.forEach((xhr) => xhr.abort());
        activeFetchControllers.forEach((ctrl) => ctrl.abort());
        activeFetchControllers.clear();
        queue.forEach((entry) => {
          if (entry.status === "uploading" && entry.chunkSession) {
            removePersistedChunkSession(entry);
            if (!activeChunkAbortUrl && entry.chunkSession.urls?.abort_url) {
              activeChunkAbortUrl = entry.chunkSession.urls.abort_url;
            }
            entry.chunkSession = null;
          }
        });
        if (activeChunkAbortUrl) {
          chunked?.abortChunkSessionRequest(activeChunkAbortUrl, getCsrfToken());
          queue.forEach((entry) => {
            if (entry.chunkSession?.urls?.abort_url === activeChunkAbortUrl) {
              removePersistedChunkSession(entry);
              entry.chunkSession = null;
            }
          });
          activeChunkAbortUrl = "";
        }
      });

      retryBtn?.addEventListener("click", () => {
        const failedOrPaused = queue.filter((entry) => entry.status === "failed" || entry.status === "paused");
        if (!failedOrPaused.length) return;
        if (!validateBeforeUpload(failedOrPaused)) return;
        sendUpload(failedOrPaused);
      });

      window.addEventListener("offline", () => {
        updateQueueWarnings();
        if (isUploading) {
          abortReason = "network";
          activeXhrs.forEach((xhr) => xhr.abort());
          activeFetchControllers.forEach((ctrl) => ctrl.abort());
          activeFetchControllers.clear();
        } else if (queue.length > 0) {
          showBanner("网络连接已断开，恢复连接后可继续上传。");
        }
      });

      window.addEventListener("online", () => {
        updateQueueWarnings();
        if (!isUploading && queue.some((entry) => entry.status === "failed" || entry.status === "paused")) {
          if (retryBtn) retryBtn.hidden = false;
          showBanner("网络已恢复连接，请点击“重试失败项”继续上传未完成文件。", {
            level: "warning",
            batchUrl: currentBatchUrl,
          });
        }
      });

      form.addEventListener("submit", (event) => {
        const pendingEntries = queue.filter((entry) => entry.status !== "done");
        const targetEntries = pendingEntries.length ? pendingEntries : queue;
        if (!validateBeforeUpload(targetEntries)) {
          event.preventDefault();
          return;
        }
        if (canClientHash && checkHashUrl && canChunkXhr && targetEntries.some((e) => !e.duplicateChecked && !e.duplicateResolution)) {
          event.preventDefault();
          (async () => {
            setUploadingState(true);
            let blockedByDup = false;
            try {
              blockedByDup = await precheckDuplicatesIfSecure(targetEntries);
            } finally {
              setUploadingState(false);
            }
            if (!blockedByDup) {
              clearDuplicatePanel();
              sendUpload(targetEntries);
            }
          })();
          return;
        }
        if (sendUpload(targetEntries)) {
          event.preventDefault();
        }
      });

      syncQueue();

      return {
        syncSingleParsedTitle(parsedTitle) {
          if (queue.length === 1 && queue[0].title) {
            queue[0].title.value = parsedTitle.slice(0, 255);
            fitTitle(queue[0].title);
          }
        },
      };
    },
  };
})();

(() => {
  const destination = document.querySelector("[data-upload-destination]");
  const groups = document.querySelector("#upload-groups");
  const folder = document.querySelector("#upload-folder");
  if (!destination || !groups) return;
  const publicIds = new Set((groups.dataset.publicGroupIds || "").split(","));
  function describeDestination() {
    const selected = Array.from(groups.querySelectorAll('input[name="groups"]:checked'));
    const names = selected.map((input) => input.labels?.[0]?.textContent.trim() || input.value);
    const path = folder?.value ? folder.selectedOptions[0].textContent.trim() : "待整理资料";
    const audience = selected.some((input) => publicIds.has(input.value)) ? "全站启用成员可见" : "所选项目成员可见";
    destination.textContent = selected.length
      ? "归档至 " + path + " · " + names.join("、") + " · " + audience
      : "请选择归档项目，提交前请核对访问范围。";
    destination.hidden = false;
  }
  groups.addEventListener("change", describeDestination);
  folder?.addEventListener("change", describeDestination);
  describeDestination();
})();
