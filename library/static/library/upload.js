document.addEventListener("DOMContentLoaded", () => {
  const fileInput = document.querySelector("#id_files");
  const fileSummary = document.querySelector("#selected-files");
  const fileMetadata = document.querySelector("#per-file-metadata");
  const typeSelect = document.querySelector("#id_record_type");
  const publicationFields = document.querySelector("#publication-fields");
  const form = document.querySelector(".material-fields-form");
  const parseButton = document.querySelector("[data-parse-bibtex]");
  const parseStatus = document.querySelector("[data-bibtex-status]");
  const journalOptions = JSON.parse(document.querySelector("#journal-catalog-data")?.textContent || "[]");
  const categories = JSON.parse(document.querySelector("#category-options")?.textContent || "[]");
  const journalNameInput = document.querySelector("[data-journal-name]");
  const journalIdInput = document.querySelector("#id_journal");
  const dateSummary = document.querySelector("[data-publication-date-summary]");
  const exactDateInput = document.querySelector("#id_publication_date");
  const yearInput = document.querySelector("#id_publication_year");
  const monthInput = document.querySelector("#id_publication_month");

  const updateDateSummary = () => {
    if (!dateSummary) return;
    if (exactDateInput?.value) {
      dateSummary.textContent = `已识别完整日期：${exactDateInput.value}`;
      return;
    }
    const year = yearInput?.value;
    const month = monthInput?.value;
    dateSummary.textContent = year
      ? `已识别：${year} 年${month ? ` ${month.padStart(2, "0")} 月` : ""}（原文未提供具体日期）`
      : "";
  };
  [exactDateInput, yearInput, monthInput].forEach((input) => input?.addEventListener("input", updateDateSummary));
  [yearInput, monthInput].forEach((input) => input?.addEventListener("change", updateDateSummary));
  updateDateSummary();

  const matchJournal = (name) => {
    const normalized = name.trim().replace(/\s+/g, " ").toLocaleLowerCase();
    const match = journalOptions.find((journal) => {
      const candidates = [journal.name, journal.abbreviation].filter(Boolean);
      return candidates.some((candidate) => candidate.trim().replace(/\s+/g, " ").toLocaleLowerCase() === normalized);
    });
    if (journalIdInput) journalIdInput.value = match?.id || "";
    if (match && journalNameInput) journalNameInput.value = match.name;
  };

  journalNameInput?.addEventListener("input", () => {
    if (journalIdInput) journalIdInput.value = "";
    const typedValue = journalNameInput.value.trim();
    const match = journalOptions.find((journal) =>
      [journal.name, journal.abbreviation]
        .filter(Boolean)
        .some((candidate) => candidate.trim().replace(/\s+/g, " ").toLocaleLowerCase() === typedValue.replace(/\s+/g, " ").toLocaleLowerCase())
    );
    if (match && journalIdInput) journalIdInput.value = match.id;
  });
  journalNameInput?.addEventListener("change", () => matchJournal(journalNameInput.value));
  if (journalNameInput?.value) matchJournal(journalNameInput.value);

  // FE-18: Prevent accidental Enter submission on single-line metadata inputs (including during IME composition)
  form?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) return;
    if (["submit", "button", "reset", "file", "checkbox", "radio", "image"].includes(target.type)) return;
    event.preventDefault();
  });

  const queue = [];
  const commonTitle = document.querySelector("#id_title");
  const titleField = commonTitle?.closest("[data-field='title']");
  const dropZone = document.querySelector("#upload-drop-zone");
  const selectionError = document.querySelector("#file-selection-error");
  const clearFiles = document.querySelector("#clear-files");
  const directoryInput = document.querySelector("#id_directory_files");
  const pathInput = document.querySelector("#relative-paths");
  const folderSelect = document.querySelector("#upload-folder");
  const progressWrap = document.querySelector("#upload-progress-wrap");
  const progressEl = document.querySelector("#upload-progress");
  const progressLabel = document.querySelector("#upload-progress-label");

  const syncFolderGroup = () => {
    const groupId = folderSelect?.selectedOptions[0]?.dataset.group;
    if (!groupId) return;
    document.querySelectorAll('[name="groups"]').forEach((input) => {
      input.checked = input.value === groupId;
      input.dispatchEvent(new Event("change"));
    });
  };
  folderSelect?.addEventListener("change", syncFolderGroup);

  const formatSize = (size) =>
    size < 1024 ? `${size} B` : size < 1048576 ? `${(size / 1024).toFixed(1)} KB` : `${(size / 1048576).toFixed(1)} MB`;

  // FE-25: Batched read/write textarea sizing to prevent O(N) layout thrashing
  const fitTitles = (inputs) => {
    const targets = inputs.filter((el) => el && el.isConnected);
    if (!targets.length) return;
    for (const input of targets) {
      input.style.height = "auto";
    }
    const heights = targets.map((input) => input.scrollHeight);
    for (let i = 0; i < targets.length; i += 1) {
      targets[i].style.height = `${heights[i] + 2}px`;
    }
  };
  const fitTitle = (input) => fitTitles([input]);

  // Keep the picker separate from the submitted FileList, so later selections append
  // and the same file can be selected again without losing previous metadata.
  let submittedFiles;
  if (fileInput && typeof DataTransfer !== "undefined") {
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

  const syncQueue = () => {
    if (submittedFiles) {
      const transfer = new DataTransfer();
      queue.forEach((entry) => transfer.items.add(entry.file));
      submittedFiles.files = transfer.files;
      // FE-18: Clear custom validity here; validate empty queue on submit instead of prematurely on load.
      fileInput.setCustomValidity("");
      if (queue.length > 0 && selectionError && selectionError.textContent === "请选择至少一个文件。") {
        selectionError.hidden = true;
        selectionError.textContent = "";
      }
    }
    queue.forEach((entry, index) => {
      entry.row.querySelectorAll("[data-file-field]").forEach((control) => {
        control.name = `file_${index}_${control.dataset.fileField}`;
      });
    });
    if (fileSummary) {
      fileSummary.textContent = queue.length
        ? `已选择 ${queue.length} 个文件 · 共 ${formatSize(queue.reduce((sum, entry) => sum + entry.file.size, 0))}`
        : "尚未选择文件";
    }
    if (clearFiles) clearFiles.hidden = !queue.length || !submittedFiles;
    if (titleField) titleField.hidden = queue.length > 0;
    if (queue.length === 1 && commonTitle) commonTitle.value = queue[0].title.value;
    if (pathInput) pathInput.value = JSON.stringify(queue.map((entry) => entry.path || entry.file.name));
  };

  let nextFileId = 0;
  const addFiles = (files, paths = []) => {
    if (!dropZone || !fileMetadata) return;
    const maxFileMb = Number(dropZone.dataset.maxFileSize || 100);
    const maxBatchMb = Number(dropZone.dataset.maxBatchSizeMb || 1024);
    const maxFiles = Number(dropZone.dataset.maxFiles || 500);
    const maxFileBytes = maxFileMb * 1048576;
    const maxBatchBytes = maxBatchMb * 1048576;
    let runningBytes = queue.reduce((sum, entry) => sum + entry.file.size, 0);

    const oversized = [];
    const countExceeded = [];
    const batchExceeded = [];
    const fragment = document.createDocumentFragment();
    const newTitleInputs = [];

    Array.from(files).forEach((file, fileIndex) => {
      if (file.size > maxFileBytes) {
        oversized.push(file.name);
        return;
      }
      if (queue.length >= maxFiles) {
        countExceeded.push(file.name);
        return;
      }
      if (runningBytes + file.size > maxBatchBytes) {
        batchExceeded.push(file.name);
        return;
      }
      runningBytes += file.size;

      const entry = { file, path: paths[fileIndex] || file.webkitRelativePath || file.name };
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
      header.append(heading, size);
      if (submittedFiles) {
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "button ghost remove-file";
        remove.textContent = "移除";
        remove.setAttribute("aria-label", `移除 ${file.name}`);
        remove.addEventListener("click", () => {
          const index = queue.indexOf(entry);
          queue.splice(index, 1);
          row.remove();
          syncQueue();
          (queue[index]?.row.querySelector("button") || queue[index - 1]?.row.querySelector("button") || fileInput)?.focus();
        });
        header.append(remove);
      }
      row.append(header);
      [
        { name: "title", label: "标题（可编辑）", type: "textarea", value: file.name.replace(/\.[^.]+$/, "").slice(0, 255) },
        { name: "description", label: "资料说明", type: "text" },
        { name: "category", label: "分类", type: "select" },
        { name: "tags", label: "标签", type: "text" },
        { name: "document_date", label: "资料日期", type: "date" },
      ].forEach((field) => {
        const controlId = `id_file_${nextFileId}_${field.name}`;
        const label = document.createElement("label");
        if (field.name === "title") label.className = "file-title-field";
        label.htmlFor = controlId;
        label.append(document.createTextNode(field.label));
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
          control.rows = 2;
          control.maxLength = 255;
          control.value = field.value;
          entry.title = control;
          newTitleInputs.push(control);
          control.addEventListener("input", () => {
            fitTitle(control);
            if (queue.length === 1 && commonTitle) commonTitle.value = control.value;
          });
        } else {
          control.type = field.type;
          if (field.name === "tags") control.maxLength = 500;
          if (field.type === "text") control.placeholder = "留空使用公共信息";
        }
        label.append(control);
        row.append(label);
      });
      fragment.append(row);
      queue.push(entry);
      nextFileId += 1;
    });

    fileMetadata.append(fragment);
    if (newTitleInputs.length) {
      requestAnimationFrame(() => fitTitles(newTitleInputs));
    }

    if (selectionError) {
      const errorParts = [];
      if (oversized.length) {
        errorParts.push(`以下文件超过 ${maxFileMb} MB，未加入列表：${oversized.join("；")}。`);
      }
      if (countExceeded.length) {
        errorParts.push(`单批最多上传 ${maxFiles} 个文件，以下文件未加入列表：${countExceeded.join("；")}。`);
      }
      if (batchExceeded.length) {
        const batchLabel = maxBatchMb >= 1024 ? "1 GB" : `${maxBatchMb} MB`;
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

  fileInput?.addEventListener("change", () => {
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
    queue.splice(0);
    fileMetadata?.replaceChildren();
    if (selectionError) {
      selectionError.hidden = true;
      selectionError.textContent = "";
    }
    syncQueue();
    fileInput?.focus();
  });

  let resizeRaf = 0;
  window.addEventListener("resize", () => {
    if (!queue.length) return;
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => {
      resizeRaf = 0;
      fitTitles(queue.map((entry) => entry.title));
    });
  });

  if (submittedFiles && dropZone) {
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
      // Entries must be captured during the drop event before the data store closes.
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
            for (const child of children) await visit(child, path + "/");
          } while (children.length);
        }
      };
      try {
        if (entries.length && entries.every(Boolean)) {
          for (const entry of entries) await visit(entry);
          addFiles(files, paths);
          if (!files.length && selectionError) {
            selectionError.hidden = false;
            selectionError.textContent = "选择的文件夹没有文件。空目录请在项目目录中新建。";
          }
        } else {
          addFiles(fallback);
        }
      } catch {
        if (selectionError) {
          selectionError.hidden = false;
          selectionError.textContent = "读取文件夹失败，请使用“选择文件夹”按钮重试。";
        }
      }
    });
  }

  // FE-18: Dynamic aria-describedby & deferred validation for #upload-groups
  const groupSet = document.querySelector("#upload-groups");
  let syncGroupError = () => true;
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
          if (customMessage) {
            groupError.textContent = customMessage;
          } else if (!groupError.textContent.trim()) {
            groupError.textContent = "请至少选择一个所属项目/课题组。";
          }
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
      });
    });
  }
  syncFolderGroup();

  // FE-09 + FE-18: Unified upload form submit validation & inline <progress> upload
  if (form && dropZone) {
    const clearServerValidationErrors = () => {
      form.querySelectorAll(".alert.error").forEach((el) => el.remove());
      form.querySelectorAll("[data-server-field-error]").forEach((el) => el.remove());
      form.querySelectorAll("[data-server-invalid]").forEach((el) => {
        el.removeAttribute("data-server-invalid");
        if (el.getAttribute("aria-invalid") === "true" && !el.closest("#upload-groups")) {
          el.setAttribute("aria-invalid", "false");
        }
      });
    };

    const syncServerValidationErrors = (doc) => {
      clearServerValidationErrors();
      const errorMessages = [];
      const seen = new Set();
      const pushMessage = (msg) => {
        const clean = msg?.trim();
        if (clean && !seen.has(clean)) {
          seen.add(clean);
          errorMessages.push(clean);
        }
      };

      const docAlert = doc.querySelector(".alert.error");
      if (docAlert) {
        const items = Array.from(docAlert.querySelectorAll("li"));
        if (items.length) {
          items.forEach((li) => pushMessage(li.textContent));
        } else {
          const clone = docAlert.cloneNode(true);
          clone.querySelectorAll("p").forEach((p) => {
            if (p.textContent.includes("重新选择待上传文件")) p.remove();
          });
          pushMessage(clone.textContent);
        }
      }

      const docGroupError = doc.querySelector("#group-error");
      const docGroupText = docGroupError && !docGroupError.hidden ? docGroupError.textContent.trim() : "";
      if (docGroupText) {
        syncGroupError(true, docGroupText);
        pushMessage(docGroupText);
      } else if (groupSet) {
        const choices = Array.from(groupSet.querySelectorAll('input[type="checkbox"]'));
        if (choices.some((choice) => choice.checked)) {
          syncGroupError(false);
        }
      }

      doc.querySelectorAll("form.upload-layout small.field-error").forEach((docError) => {
        const msg = docError.textContent.trim();
        if (!msg) return;
        pushMessage(msg);
        const docBox = docError.closest(".field, .bibtex-input, fieldset.manage-checks");
        const fieldName = docBox?.querySelector("[name]")?.getAttribute("name");
        const liveControl = fieldName ? form.querySelector(`[name="${CSS.escape(fieldName)}"]`) : null;
        const liveBox = liveControl?.closest(".field, .bibtex-input, fieldset.manage-checks");
        if (liveBox) {
          const errEl = document.createElement("small");
          errEl.className = "field-error";
          errEl.setAttribute("data-server-field-error", "");
          errEl.textContent = msg;
          liveBox.append(errEl);
          liveBox.querySelectorAll("input, select, textarea").forEach((ctrl) => {
            ctrl.setAttribute("aria-invalid", "true");
            ctrl.setAttribute("data-server-invalid", "");
          });
        }
      });

      return errorMessages;
    };

    const showFormErrorBanner = (message) => {
      let alertBox = form.querySelector(".alert.error[data-upload-alert]");
      if (!alertBox) {
        alertBox = document.createElement("div");
        alertBox.className = "alert error";
        alertBox.setAttribute("role", "alert");
        alertBox.setAttribute("data-upload-alert", "");
        alertBox.tabIndex = -1;
        form.prepend(alertBox);
      }
      alertBox.textContent = message;
      alertBox.focus();
    };

    form.addEventListener("change", (event) => {
      const target = event.target;
      if (!(target instanceof HTMLElement)) return;
      const box = target.closest(".field, .bibtex-input, fieldset.manage-checks");
      if (!box || box.id === "upload-groups") return;
      box.querySelectorAll("[data-server-field-error]").forEach((el) => el.remove());
      box.querySelectorAll("[data-server-invalid]").forEach((ctrl) => {
        ctrl.removeAttribute("data-server-invalid");
        ctrl.setAttribute("aria-invalid", "false");
      });
    });

    form.addEventListener("submit", (event) => {
      if (submittedFiles && queue.length === 0) {
        event.preventDefault();
        if (selectionError) {
          selectionError.hidden = false;
          selectionError.textContent = "请选择至少一个文件。";
        }
        const picker = document.querySelector("[data-file-picker]:not([hidden])");
        if (picker) {
          document.getElementById(picker.getAttribute("for"))?.focus();
        } else {
          fileInput?.focus();
        }
        return;
      }

      if (groupSet) {
        const choices = Array.from(groupSet.querySelectorAll('input[type="checkbox"]'));
        if (!choices.some((choice) => choice.checked)) {
          event.preventDefault();
          syncGroupError(true, "请至少选择一个所属项目/课题组。");
          if (choices.length) {
            choices[0].focus();
          } else {
            groupSet.tabIndex = -1;
            groupSet.focus();
          }
          return;
        }
      }

      if (!form.checkValidity()) {
        event.preventDefault();
        form.reportValidity();
        return;
      }

      if (!window.XMLHttpRequest || !window.FormData || !progressWrap || !progressEl || !progressLabel) {
        return;
      }

      event.preventDefault();
      clearServerValidationErrors();
      const submitBtn = form.querySelector('button[type="submit"]');
      if (submitBtn) submitBtn.disabled = true;
      progressWrap.hidden = false;
      progressEl.max = 100;
      progressEl.value = 0;
      progressEl.textContent = "0%";
      progressLabel.textContent = "正在上传文件（0%）…";

      const resetProgress = () => {
        progressWrap.hidden = true;
        progressEl.value = 0;
        if (submitBtn) submitBtn.disabled = false;
      };

      const xhr = new XMLHttpRequest();
      xhr.open("POST", form.getAttribute("action") || window.location.href, true);
      xhr.upload.addEventListener("progress", (progressEvent) => {
        if (!progressEvent.lengthComputable) return;
        const pct = Math.min(100, Math.round((progressEvent.loaded / progressEvent.total) * 100));
        if (pct >= 100) {
          progressEl.removeAttribute("value");
          progressEl.textContent = "100%";
          progressLabel.textContent = "文件已发送，正在等待服务器处理…";
        } else {
          progressEl.value = pct;
          progressEl.textContent = `${pct}%`;
          progressLabel.textContent = `正在上传文件（${pct}%）…`;
        }
      });

      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 400) {
          let targetPath = "";
          try {
            targetPath = xhr.responseURL ? new URL(xhr.responseURL, window.location.origin).pathname : "";
          } catch {
            targetPath = "";
          }
          if (xhr.responseURL && /\/batches\/\d+\/?$/.test(targetPath)) {
            const doc = new DOMParser().parseFromString(xhr.responseText, "text/html");
            const nextMain = doc.querySelector("main#main-content");
            const curMain = document.querySelector("main#main-content");
            if (nextMain && curMain) {
              const nextHeader = doc.querySelector("header.topbar");
              const curHeader = document.querySelector("header.topbar");
              if (nextHeader && curHeader) curHeader.replaceWith(nextHeader);
              curMain.replaceWith(nextMain);
              if (doc.title) document.title = doc.title;
              history.pushState({ uploadBatchSwap: true }, "", xhr.responseURL);
              window.addEventListener("popstate", () => window.location.reload(), { once: true });
              window.scrollTo(0, 0);
              document.querySelector("main#main-content")?.focus();
              return;
            }
            window.location.assign(xhr.responseURL);
            return;
          }
          if (targetPath && targetPath !== window.location.pathname) {
            window.location.assign(xhr.responseURL);
            return;
          }
          const doc = new DOMParser().parseFromString(xhr.responseText, "text/html");
          const errorMessages = syncServerValidationErrors(doc);
          resetProgress();
          showFormErrorBanner(
            errorMessages.length
              ? `${errorMessages.join("；")}（已选文件仍保留。）`
              : "上传信息校验未通过，请检查下方字段；已选文件仍保留。"
          );
          return;
        }
        resetProgress();
        if (xhr.status === 413) {
          showFormErrorBanner("请求体过大（HTTP 413），请减少单批文件总量后重试；已选文件仍保留。");
        } else {
          showFormErrorBanner(`上传失败（HTTP ${xhr.status}），已选文件仍保留，请稍后重试。`);
        }
      });

      xhr.addEventListener("error", () => {
        resetProgress();
        showFormErrorBanner("网络异常导致上传中断，已选文件仍保留，请检查网络后重试。");
      });
      xhr.addEventListener("abort", () => {
        resetProgress();
        showFormErrorBanner("上传已取消，已选文件仍保留。");
      });

      xhr.send(new FormData(form));
    });
  }

  const updateRecordFields = () => {
    const isPublication = typeSelect?.value === "publication";
    if (publicationFields) {
      publicationFields.hidden = !isPublication;
      publicationFields.querySelectorAll("input, select, textarea, button").forEach((el) => {
        el.disabled = !isPublication;
      });
    }
    const documentDate = document.querySelector('[data-field="document_date"]');
    if (documentDate) {
      documentDate.hidden = isPublication;
      documentDate.querySelectorAll("input, select, textarea, button").forEach((el) => {
        el.disabled = isPublication;
      });
    }
  };
  typeSelect?.addEventListener("change", updateRecordFields);
  updateRecordFields();

  parseButton?.addEventListener("click", async () => {
    const bibtex = document.querySelector("#id_bibtex_raw");
    const csrf = form?.querySelector('[name="csrfmiddlewaretoken"]')?.value;
    if (!bibtex?.value.trim()) {
      parseStatus.textContent = "请先粘贴 BibTeX 内容。";
      return;
    }
    parseButton.disabled = true;
    parseStatus.textContent = "正在解析…";
    try {
      const response = await fetch("/bibliography/parse/", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", "X-CSRFToken": csrf },
        body: new URLSearchParams({ bibtex: bibtex.value, csrfmiddlewaretoken: csrf }),
        credentials: "same-origin",
      });
      const values = await response.json();
      if (!response.ok) throw new Error(values.error || "解析失败。");
      if (values.title && commonTitle) {
        commonTitle.value = values.title;
        if (queue.length === 1) {
          queue[0].title.value = values.title.slice(0, 255);
          fitTitle(queue[0].title);
        }
      }
      const fields = {
        authors: "authors",
        publication_date: "publication_date",
        publication_year: "publication_year",
        publication_month: "publication_month",
        publication_day: "publication_day",
        journal_name: "journal_name",
        volume: "volume",
        issue: "issue",
        pages: "pages",
        doi: "doi",
        url: "url",
      };
      Object.entries(fields).forEach(([source, target]) => {
        const input = document.querySelector(`#id_${target}`);
        if (input && values[source] !== null && values[source] !== undefined && values[source] !== "") {
          input.value = values[source];
        }
      });
      if (journalNameInput && values.journal_name) journalNameInput.value = values.journal_name;
      if (journalIdInput) journalIdInput.value = values.journal_id || "";
      if (journalNameInput && !values.journal_id && values.journal_name) matchJournal(values.journal_name);
      updateDateSummary();
      parseStatus.textContent = values.publication_date
        ? "已读取完整发表日期，并匹配期刊目录；请核对字段后提交。原始 BibTeX 会保留。"
        : values.publication_year
          ? "已读取发表年份和可识别月份；BibTeX 未提供完整日期时，日期会保留为空。请核对后提交。"
          : "字段已读取；请核对日期、期刊等信息后提交。原始 BibTeX 会保留。";
    } catch (error) {
      parseStatus.textContent = error.message;
    } finally {
      parseButton.disabled = false;
    }
  });
});
