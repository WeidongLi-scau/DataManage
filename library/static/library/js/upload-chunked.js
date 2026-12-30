(() => {
  const CHUNK_SESSION_TTL_MS = 24 * 60 * 60 * 1000;
  const MAX_PERSISTED_CHUNK_SESSIONS = 20;

  const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const getChunkSessionStorageKey = (form) => {
    const uid = String(form?.dataset?.userId || "").trim() || "anon";
    return `teaminfo:chunk-sessions:u${uid}`;
  };

  const readPersistedChunkSessions = (form) => {
    try {
      const storage = typeof window !== "undefined" ? window.localStorage : null;
      if (!storage) return {};
      const keyName = getChunkSessionStorageKey(form);
      const raw = storage.getItem(keyName);
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
      const now = Date.now();
      const cleaned = {};
      let pruned = false;
      for (const [key, rec] of Object.entries(parsed)) {
        if (!rec || typeof rec !== "object" || !rec.uploadId || !rec.urls?.status_url) {
          pruned = true;
          continue;
        }
        const parsedExp = rec.expiresAt ? Date.parse(rec.expiresAt) : Number.NaN;
        const expMs = Number.isFinite(parsedExp) ? parsedExp : (Number(rec.savedAt) || 0) + CHUNK_SESSION_TTL_MS;
        if (expMs <= now) {
          pruned = true;
          continue;
        }
        cleaned[key] = rec;
      }
      if (pruned) {
        storage.setItem(keyName, JSON.stringify(cleaned));
      }
      return cleaned;
    } catch {
      return {};
    }
  };

  const writePersistedChunkSessions = (form, map) => {
    try {
      const storage = typeof window !== "undefined" ? window.localStorage : null;
      if (!storage) return;
      const keyName = getChunkSessionStorageKey(form);
      const entries = Object.entries(map || {}).filter(
        ([, rec]) => rec && typeof rec === "object" && rec.uploadId && rec.urls?.status_url,
      );
      entries.sort((a, b) => (Number(b[1].savedAt) || 0) - (Number(a[1].savedAt) || 0));
      const capped = Object.fromEntries(entries.slice(0, MAX_PERSISTED_CHUNK_SESSIONS));
      if (Object.keys(capped).length === 0) {
        storage.removeItem(keyName);
      } else {
        storage.setItem(keyName, JSON.stringify(capped));
      }
    } catch {
      // Ignore storage quota or private browsing errors
    }
  };

  const getFormDestination = (form, folderSelect) => {
    const formAction = form?.getAttribute("action") || "/upload/";
    const folderRaw = folderSelect ? folderSelect.value : form?.querySelector('[name="folder"]')?.value || "";
    const folderNum = Number.parseInt(String(folderRaw || ""), 10);
    const folderId = Number.isFinite(folderNum) && folderNum > 0 ? folderNum : null;
    const groupInputs = Array.from(form?.querySelectorAll('[name="groups"]') || []);
    const groupIds = Array.from(
      new Set(
        groupInputs
          .filter((el) => (el.type === "checkbox" || el.type === "radio" ? el.checked : Boolean(el.value)))
          .map((el) => Number.parseInt(String(el.value), 10))
          .filter((n) => Number.isFinite(n) && n > 0),
      ),
    ).sort((a, b) => a - b);
    const matRaw = Number.parseInt(String(form?.querySelector('[name="material_id"]')?.value || ""), 10);
    const replaceMaterialId = Number.isFinite(matRaw) && matRaw > 0 ? matRaw : null;
    return { formAction, folderId, groupIds, replaceMaterialId };
  };

  const getChunkSessionSignature = (entry, dest) => {
    const sortedGroups = [...(dest?.groupIds || [])].sort((a, b) => a - b).join(",");
    const path = entry.path || entry.file.name;
    return `${dest?.formAction || "/upload/"}|${dest?.folderId || ""}|${sortedGroups}|${path}|${entry.file.size}|${entry.file.lastModified || 0}`;
  };

  const persistChunkSession = (form, entry, sessionInfo, dest) => {
    if (!entry || !sessionInfo?.upload_id || !sessionInfo?.urls?.status_url) return;
    const sig = getChunkSessionSignature(entry, dest);
    const record = {
      uploadId: sessionInfo.upload_id,
      urls: { ...(sessionInfo.urls || {}) },
      totalChunks: sessionInfo.total_chunks,
      chunkSize: sessionInfo.chunk_size,
      expiresAt: sessionInfo.expires_at || entry.chunkSession?.expiresAt || null,
      savedAt: Date.now(),
      folderId: dest.folderId ?? null,
      groupIds: [...(dest.groupIds || [])].sort((a, b) => a - b),
      replaceMaterialId: dest.replaceMaterialId ?? null,
    };
    const map = readPersistedChunkSessions(form);
    const previous = entry.chunkSessionSignature;
    if (previous && previous !== sig && map[previous]?.uploadId === record.uploadId) delete map[previous];
    entry.chunkSession = record;
    entry.chunkSessionSignature = sig;
    map[sig] = record;
    writePersistedChunkSessions(form, map);
  };

  const removePersistedChunkSession = (form, entry, folderSelect) => {
    if (!entry) return;
    const map = readPersistedChunkSessions(form);
    let changed = false;
    if (entry.chunkSessionSignature && entry.chunkSessionSignature in map) {
      delete map[entry.chunkSessionSignature];
      changed = true;
    }
    const curSig = getChunkSessionSignature(entry, getFormDestination(form, folderSelect));
    if (curSig in map) {
      delete map[curSig];
      changed = true;
    }
    if (changed) writePersistedChunkSessions(form, map);
    entry.chunkSessionSignature = "";
  };

  const isChunkSessionDestinationValid = (sessionRecord, currentDest) => {
    if (!sessionRecord) return false;
    if ("folderId" in sessionRecord && (sessionRecord.folderId || null) !== (currentDest.folderId || null)) {
      return false;
    }
    if (Array.isArray(sessionRecord.groupIds)) {
      const savedGroups = [...sessionRecord.groupIds].map(Number).sort((a, b) => a - b).join(",");
      const curGroups = [...(currentDest.groupIds || [])].map(Number).sort((a, b) => a - b).join(",");
      if (savedGroups !== curGroups) return false;
    }
    if (
      "replaceMaterialId" in sessionRecord &&
      (sessionRecord.replaceMaterialId || null) !== (currentDest.replaceMaterialId || null)
    ) {
      return false;
    }
    return true;
  };

  const sendChunkPartXhr = (url, blob, chunkSha256, { csrfToken = "", activeXhrs = null, onProgress } = {}) =>
    new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      activeXhrs?.add(xhr);
      xhr.open("PUT", url, true);
      xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
      xhr.setRequestHeader("Accept", "application/json");
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      if (csrfToken) xhr.setRequestHeader("X-CSRFToken", csrfToken);
      if (chunkSha256) xhr.setRequestHeader("X-Chunk-Sha256", chunkSha256);

      xhr.upload.addEventListener("progress", (progressEvent) => {
        if (!progressEvent.lengthComputable) return;
        onProgress?.(Math.min(blob.size, progressEvent.loaded));
      });
      xhr.addEventListener("load", () => {
        activeXhrs?.delete(xhr);
        let payload = null;
        try {
          payload = JSON.parse(xhr.responseText || "{}");
        } catch {
          payload = null;
        }
        resolve({ kind: "load", status: xhr.status, retryAfter: xhr.getResponseHeader("Retry-After"), payload });
      });
      xhr.addEventListener("error", () => {
        activeXhrs?.delete(xhr);
        resolve({ kind: "error", status: xhr.status || 0, retryAfter: null, payload: null });
      });
      xhr.addEventListener("abort", () => {
        activeXhrs?.delete(xhr);
        resolve({ kind: "abort", status: 0, retryAfter: null, payload: null });
      });
      xhr.send(blob);
    });

  const abortChunkSessionRequest = (abortUrl, csrfToken = "") => {
    if (!abortUrl || typeof window.fetch !== "function") return;
    window.fetch(abortUrl, {
      method: "POST",
      headers: {
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
      },
      keepalive: true,
    }).catch(() => {});
  };

  const uploadLargeEntry = async (ctx, entry) => {
    const {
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
      getAbortReason,
      setActiveChunkAbortUrl,
      getCompletedBytes,
      setCompletedBytes,
      setLargeInFlightBytes,
      getBatchState,
      setBatchState,
      updateTelemetry,
    } = ctx;

    const csrfToken = getCsrfToken();
    const headersJson = {
      "Content-Type": "application/json",
      "Accept": "application/json",
      "X-Requested-With": "XMLHttpRequest",
      ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
    };

    entry.status = "uploading";
    entry.row.classList.remove("is-failed", "is-done", "is-paused");

    const currentDest = getFormDestination(form, folderSelect);
    if (entry.chunkSession && !isChunkSessionDestinationValid(entry.chunkSession, currentDest)) {
      removePersistedChunkSession(form, entry, folderSelect);
      entry.chunkSession = null;
    }

    const markCompletedFromSession = (data) => {
      removePersistedChunkSession(form, entry, folderSelect);
      entry.chunkSession = null;
      entry.status = "done";
      entry.row.classList.add("is-done");
      entry.row.classList.remove("is-failed", "is-paused");
      if (entry.statusEl) entry.statusEl.textContent = "已入库";
      const fallbackMatUrl = data?.material_id ? `/materials/${data.material_id}/` : "";
      const { currentBatchUrl } = getBatchState();
      const serverUrl = data?.redirect_url || data?.batch_url || data?.material_url || fallbackMatUrl;
      entry.batchUrl = entry.batchUrl || (fallbackMatUrl || serverUrl || currentBatchUrl);
      const nextState = {};
      if (data?.batch_id) nextState.batchId = data.batch_id;
      if (!currentBatchUrl && (serverUrl || entry.batchUrl)) {
        nextState.batchUrl = serverUrl || entry.batchUrl;
      }
      if (Object.keys(nextState).length) setBatchState(nextState);
    };

    const markPausedNetwork = (msg = "网络波动已暂停，保留断点会话") => {
      entry.status = "paused";
      entry.row.classList.add("is-paused");
      entry.row.classList.remove("is-failed", "is-done");
      if (entry.statusEl) entry.statusEl.textContent = msg;
      return { halted: "network", errorMeta: null };
    };

    const markAbortedByUser = () => {
      entry.status = "queued";
      entry.row.classList.remove("is-failed", "is-paused");
      if (entry.statusEl) entry.statusEl.textContent = "已取消";
      return { halted: "user", errorMeta: null };
    };

    const requireReview = (message) => {
      entry.status = "failed";
      entry.row.classList.add("is-failed");
      if (entry.statusEl) entry.statusEl.textContent = message;
      return { halted: "validation", errorMeta: { status: 0, payload: { errors: [message] } } };
    };

    // A matching name, size and mtime only locate a *candidate* saved session.
    // Bind the server's assembly check to the bytes the user actually selected.
    if (!entry.sha256) {
      try {
        entry.sha256 = await computeSha256Hex(entry.file, {
          onProgress: (done, total) => {
            if (getAbortReason()) throw new Error("cancelled");
            if (entry.statusEl) entry.statusEl.textContent = `核对文件内容 ${Math.round(100 * done / total)}%`;
          },
        });
        if (!entry.sha256) throw new Error("unreadable");
      } catch {
        if (getAbortReason() === "user") return markAbortedByUser();
        if (getAbortReason()) return markPausedNetwork();
        return requireReview("无法核对文件内容，请移除后重新选择原文件。");
      }
    }
    let sessionInfo = null;
    if (entry.chunkSession?.urls?.status_url) {
      const statusUrl = entry.chunkSession.urls.status_url;
      try {
        const statusResp = await fetchWithAbort(statusUrl, {
          method: "GET",
          headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
        });
        if (statusResp.redirected || statusResp.status === 401 || statusResp.status === 403) {
          return requireReview("请在新标签页核对登录状态和项目权限，再回到此页重试。");
        }
        if (statusResp.ok) {
          const statusData = await statusResp.json().catch(() => null);
          if (!statusData?.status) return requireReview("无法读取断点状态，请检查登录状态后重试。");
          const stored = statusData.status === "completed" || statusData.status === "completing";
          if (stored && !statusData.expected_sha256) {
            removePersistedChunkSession(form, entry, folderSelect);
            entry.chunkSession = null;
            return requireReview("旧会话已完成传输，缺少文件摘要。请先在“我的上传”核对入库结果，确认缺失后再重试。");
          }
          if (statusData.expected_sha256 !== entry.sha256 || statusData.total_size !== entry.file.size ||
              statusData.upload_id !== entry.chunkSession.uploadId ||
              (statusData.folder_id || null) !== currentDest.folderId ||
              !currentDest.groupIds.includes(statusData.group_id) ||
              (statusData.status !== "completed" && (statusData.material_id || null) !== currentDest.replaceMaterialId)) {
            // Never append to a different file, or to legacy partial uploads without a digest.
            removePersistedChunkSession(form, entry, folderSelect);
            entry.chunkSession = null;
          } else if (!statusData.relative_path) {
            return requireReview("无法核对原上传目录，请刷新页面后重试。");
          } else if (statusData.relative_path !== (entry.path || entry.file.name).trim()) {
            // Keep the other directory's saved session available for its original file.
            entry.chunkSessionSignature = "";
            entry.chunkSession = null;
          } else if (statusData.status === "active") {
            sessionInfo = statusData;
          } else if (statusData?.status === "completed") {
            setCompletedBytes(getCompletedBytes() + (entry.file.size || 0));
            markCompletedFromSession(statusData);
            return { halted: null, errorMeta: null };
          } else if (statusData?.status === "completing") {
            const pollDelays = [500, 750, 1000, 1250, 1500];
            for (let pIdx = 0; pIdx < pollDelays.length; pIdx += 1) {
              if (getAbortReason() === "user") return markAbortedByUser();
              await sleepMs(pollDelays[pIdx]);
              if (getAbortReason() === "user") return markAbortedByUser();
              const pollResp = await fetchWithAbort(statusUrl, {
                method: "GET",
                headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
              });
              if (!pollResp.ok) {
                if (pollResp.status === 404 || pollResp.status === 403 || pollResp.status === 410) {
                  removePersistedChunkSession(form, entry, folderSelect);
                  entry.chunkSession = null;
                  break;
                }
                if (pollResp.status >= 500 || pollResp.status === 429) {
                  return markPausedNetwork();
                }
                break;
              }
              const pollData = await pollResp.json().catch(() => null);
              if (pollData?.status === "completed") {
                setCompletedBytes(getCompletedBytes() + (entry.file.size || 0));
                markCompletedFromSession(pollData);
                return { halted: null, errorMeta: null };
              }
              if (pollData?.status === "active") {
                sessionInfo = pollData;
                break;
              }
              if (
                pollData?.status === "aborted" ||
                pollData?.status === "expired" ||
                pollData?.status === "failed"
              ) {
                removePersistedChunkSession(form, entry, folderSelect);
                entry.chunkSession = null;
                break;
              }
              if (pIdx === pollDelays.length - 1) {
                return markPausedNetwork();
              }
            }
          } else {
            removePersistedChunkSession(form, entry, folderSelect);
            entry.chunkSession = null;
          }
        } else if (statusResp.status === 404 || statusResp.status === 410) {
          removePersistedChunkSession(form, entry, folderSelect);
          entry.chunkSession = null;
        } else if (statusResp.status >= 500 || statusResp.status === 429) {
          return markPausedNetwork();
        } else {
          removePersistedChunkSession(form, entry, folderSelect);
          entry.chunkSession = null;
        }
      } catch (err) {
        if (err?.name === "AbortError" && getAbortReason() === "user") {
          return markAbortedByUser();
        }
        return markPausedNetwork();
      }
    }

    if (!sessionInfo) {
      const initPayload = buildLargeEntryMetadata(entry);
      let initResp;
      try {
        initResp = await fetchWithAbort(limits.chunkedInitUrl, {
          method: "POST",
          headers: headersJson,
          body: JSON.stringify({
            filename: entry.file.name,
            total_size: entry.file.size,
            expected_sha256: entry.sha256,
            chunk_size: limits.chunkedPartSize,
            ...initPayload,
          }),
        });
      } catch (err) {
        if (err?.name === "AbortError" && getAbortReason() === "user") {
          return markAbortedByUser();
        }
        return markPausedNetwork("网络中断已暂停");
      }
      let initData = null;
      try {
        initData = await initResp.json();
      } catch {
        initData = null;
      }
      if (!initResp.ok || !initData?.upload_id) {
        entry.status = "failed";
        entry.row.classList.add("is-failed");
        const initErrMsg = initData?.error || `初始化失败（HTTP ${initResp.status}）`;
        if (entry.statusEl) entry.statusEl.textContent = initErrMsg;
        const initFieldErrors =
          initData?.field_errors && typeof initData.field_errors === "object"
            ? initData.field_errors
            : initData?.field
              ? { [initData.field]: [initErrMsg] }
              : {};
        const initErrors =
          Array.isArray(initData?.errors) && initData.errors.length
            ? initData.errors
            : [initData?.error || `大文件分片初始化失败（HTTP ${initResp.status}）。`];
        return {
          halted: "http",
          errorMeta: {
            status: initResp.status,
            payload: {
              code: initData?.code,
              errors: initErrors,
              field_errors: initFieldErrors,
            },
          },
        };
      }
      sessionInfo = initData;
      persistChunkSession(form, entry, initData, currentDest);
    }

    const urls = sessionInfo.urls || {};
    setActiveChunkAbortUrl(urls.abort_url || "");
    const totalChunksForFile = Math.max(1, Number(sessionInfo.total_chunks || 1));
    const partSize = Math.max(1, Number(sessionInfo.chunk_size || limits.chunkedPartSize));
    const missingChunks = Array.isArray(sessionInfo.missing_chunks)
      ? sessionInfo.missing_chunks
      : Array.from({ length: totalChunksForFile }, (_, i) => i);
    let fileAckBytes = Math.min(entry.file.size, Number(sessionInfo.received_bytes || 0));
    const baseCompletedBytes = getCompletedBytes();
    setCompletedBytes(baseCompletedBytes + fileAckBytes);

    for (let mIdx = 0; mIdx < missingChunks.length; mIdx += 1) {
      if (getAbortReason() === "user") {
        setCompletedBytes(baseCompletedBytes);
        setLargeInFlightBytes(0);
        return markAbortedByUser();
      }
      const chunkIndex = missingChunks[mIdx];
      const start = chunkIndex * partSize;
      const end = Math.min(entry.file.size, start + partSize);
      const blob = entry.file.slice(start, end);
      const partSha = canClientHash ? await computeSha256Hex(blob) : "";
      if (getAbortReason() === "user") {
        setCompletedBytes(baseCompletedBytes);
        setLargeInFlightBytes(0);
        return markAbortedByUser();
      }
      const partUrl = String(urls.part_url_template || "").replace("{chunk_index}", String(chunkIndex));
      const doneCount = totalChunksForFile - missingChunks.length + mIdx;

      if (entry.statusEl) {
        entry.statusEl.textContent = `分片续传 ${doneCount + 1}/${totalChunksForFile}…`;
      }

      let partResult = null;
      for (let attempt = 0; attempt < 4; attempt += 1) {
        if (getAbortReason() === "user") break;
        partResult = await sendChunkPartXhr(partUrl, blob, partSha, {
          csrfToken: getCsrfToken(),
          activeXhrs,
          onProgress: (loaded) => {
            setLargeInFlightBytes(loaded);
            updateTelemetry(
              Math.max(0, totalChunks - 1),
              `大文件分片 ${doneCount + 1} / ${totalChunksForFile}`,
              `正在分片续传 ${entry.file.name}（第 ${doneCount + 1}/${totalChunksForFile} 片）…`,
            );
          },
        });
        setLargeInFlightBytes(0);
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
        if (entry.statusEl) {
          entry.statusEl.textContent = `分片 ${chunkIndex + 1} 重试中（第 ${attempt + 1} 次）…`;
        }
        await sleepMs(backoffMs);
      }

      if (!partResult || partResult.kind === "abort") {
        setCompletedBytes(baseCompletedBytes);
        if (getAbortReason() === "network") {
          return markPausedNetwork("已暂停待续传");
        }
        return markAbortedByUser();
      }

      if (partResult.kind !== "load" || partResult.status < 200 || partResult.status >= 300) {
        setCompletedBytes(baseCompletedBytes);
        const isNetworkLike =
          partResult.kind === "error" ||
          partResult.status === 429 ||
          (partResult.status >= 500 && partResult.status !== 507);
        if (isNetworkLike) {
          return markPausedNetwork("已暂停待续传");
        }
        if (partResult.status === 404 || partResult.status === 403 || partResult.status === 410) {
          removePersistedChunkSession(form, entry, folderSelect);
          entry.chunkSession = null;
        }
        entry.status = "failed";
        entry.row.classList.add("is-failed");
        const errMsg = partResult.payload?.error || `分片 ${chunkIndex + 1} 上传失败（HTTP ${partResult.status}）`;
        if (entry.statusEl) entry.statusEl.textContent = errMsg;
        return {
          halted: "http",
          errorMeta: { status: partResult.status, payload: { code: partResult.payload?.code, errors: [errMsg] } },
        };
      }

      fileAckBytes = Math.min(entry.file.size, Number(partResult.payload?.received_bytes || fileAckBytes + blob.size));
      setCompletedBytes(baseCompletedBytes + fileAckBytes);
      persistChunkSession(form, entry, sessionInfo, currentDest);
      updateTelemetry(
        Math.max(0, totalChunks - 1),
        `大文件分片 ${doneCount + 1} / ${totalChunksForFile}`,
        `正在分片续传 ${entry.file.name}（第 ${doneCount + 1}/${totalChunksForFile} 片）…`,
      );
    }

    updateTelemetry(
      Math.max(0, totalChunks - 1),
      "合并校验中…",
      `所有分片已传输，正在校验并入库 ${entry.file.name}…`,
    );
    let dupMode = "";
    let dupTargetId = null;
    if (entry.duplicateResolution) {
      if (entry.duplicateResolution === "separate") {
        dupMode = "separate";
      } else if (entry.duplicateResolution.startsWith("new_version:")) {
        dupMode = "new_version";
        dupTargetId = Number.parseInt(entry.duplicateResolution.split(":")[1], 10) || null;
      }
    }
    const completeBody = JSON.stringify({
      expected_sha256: entry.sha256,
      allow_duplicate: dupMode === "separate",
      duplicate_resolution: dupMode,
      duplicate_target_material_id: dupTargetId,
      confirm_public: buildLargeEntryMetadata(entry).confirm_public,
    });

    let compResp = null;
    let compData = null;
    for (let compAttempt = 0; compAttempt <= 3; compAttempt += 1) {
      if (getAbortReason() === "user") {
        setCompletedBytes(baseCompletedBytes);
        return markAbortedByUser();
      }
      compResp = null;
      compData = null;
      let retryableError = false;
      try {
        compResp = await fetchWithAbort(urls.complete_url, {
          method: "POST",
          headers: headersJson,
          body: completeBody,
        });
        try {
          compData = await compResp.json();
        } catch {
          compData = null;
        }
        if (compResp.status === 502 || compResp.status === 503 || compResp.status === 504) {
          retryableError = true;
        }
      } catch (err) {
        if (err?.name === "AbortError") {
          setCompletedBytes(baseCompletedBytes);
          if (getAbortReason() === "user") {
            return markAbortedByUser();
          }
          return markPausedNetwork("待完成校验");
        }
        retryableError = true;
      }

      if (retryableError) {
        if (urls.status_url) {
          try {
            let stResp = await fetchWithAbort(urls.status_url, {
              method: "GET",
              headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
            });
            let stData = stResp.ok ? await stResp.json().catch(() => null) : null;
            if (stResp.ok && stData?.status === "completed") {
              setCompletedBytes(baseCompletedBytes + (entry.file.size || 0));
              markCompletedFromSession(stData);
              return { halted: null, errorMeta: null };
            }
            if (stResp.ok && stData?.status === "completing") {
              for (let p = 0; p < 4; p += 1) {
                if (getAbortReason() === "user") {
                  setCompletedBytes(baseCompletedBytes);
                  return markAbortedByUser();
                }
                await sleepMs(Math.min(2000, 500 * Math.pow(2, p)));
                if (getAbortReason() === "user") {
                  setCompletedBytes(baseCompletedBytes);
                  return markAbortedByUser();
                }
                stResp = await fetchWithAbort(urls.status_url, {
                  method: "GET",
                  headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
                });
                stData = stResp.ok ? await stResp.json().catch(() => null) : null;
                if (stResp.ok && stData?.status === "completed") {
                  setCompletedBytes(baseCompletedBytes + (entry.file.size || 0));
                  markCompletedFromSession(stData);
                  return { halted: null, errorMeta: null };
                }
                if (stResp.ok && stData?.status !== "completing") {
                  break;
                }
              }
              if (stResp.ok && stData?.status === "completing") {
                setCompletedBytes(baseCompletedBytes);
                return markPausedNetwork("待完成校验");
              }
            }
            if (
              (stResp.ok &&
                (stData?.status === "aborted" || stData?.status === "expired" || stData?.status === "failed")) ||
              stResp.status === 404 ||
              stResp.status === 403 ||
              stResp.status === 410
            ) {
              removePersistedChunkSession(form, entry, folderSelect);
              entry.chunkSession = null;
              entry.status = "failed";
              entry.row.classList.add("is-failed");
              const stErr = stData?.error || "分片上传会话已失效，请重试";
              if (entry.statusEl) entry.statusEl.textContent = stErr;
              return {
                halted: "http",
                errorMeta: { status: stResp.status || 410, payload: { errors: [stErr] } },
              };
            }
          } catch (stErr) {
            if (stErr?.name === "AbortError" && getAbortReason() === "user") {
              setCompletedBytes(baseCompletedBytes);
              return markAbortedByUser();
            }
          }
        }
        if (compAttempt < 3) {
          const delayMs = Math.min(5000, 600 * Math.pow(2, compAttempt));
          if (entry.statusEl) {
            entry.statusEl.textContent = `完成校验重试中（第 ${compAttempt + 1} 次）…`;
          }
          await sleepMs(delayMs);
          continue;
        }
        setCompletedBytes(baseCompletedBytes);
        return markPausedNetwork("待完成校验");
      }
      break;
    }

    if (!compResp) {
      setCompletedBytes(baseCompletedBytes);
      return markPausedNetwork("待完成校验");
    }
    if (compResp.status === 409 && compData?.duplicate_confirmation_required && Array.isArray(compData.duplicates)) {
      entry.status = "queued";
      entry.row.classList.remove("is-failed", "is-done", "is-paused");
      if (entry.statusEl) entry.statusEl.textContent = "待确认重复项";
      const dupItems = compData.duplicates.map((d) => ({
        entry,
        matches: d.matches || [],
        filename: d.filename || entry.file.name,
        sha256: d.sha256 || "",
      }));
      return { halted: "duplicate", errorMeta: { status: 409, payload: compData, duplicateItems: dupItems } };
    }
    if (!compResp.ok || !compData?.ok) {
      if (compResp.status === 404 || compResp.status === 403 || compResp.status === 410) {
        removePersistedChunkSession(form, entry, folderSelect);
        entry.chunkSession = null;
      }
      entry.status = "failed";
      entry.row.classList.add("is-failed");
      const compErr = compData?.error || `文件校验合并失败（HTTP ${compResp.status}）`;
      if (entry.statusEl) entry.statusEl.textContent = compErr;
      const compFieldErrors =
        compData?.field_errors && typeof compData.field_errors === "object"
          ? compData.field_errors
          : compData?.field
            ? { [compData.field]: [compErr] }
            : {};
      const compErrors =
        Array.isArray(compData?.errors) && compData.errors.length ? compData.errors : [compErr];
      return {
        halted: "http",
        errorMeta: {
          status: compResp.status,
          payload: { code: compData?.code, errors: compErrors, field_errors: compFieldErrors },
        },
      };
    }

    setCompletedBytes(baseCompletedBytes + (entry.file.size || 0));
    markCompletedFromSession(compData);
    return { halted: null, errorMeta: null };
  };

  window.TeamInfoUploadChunked = {
    CHUNK_SESSION_TTL_MS,
    MAX_PERSISTED_CHUNK_SESSIONS,
    getChunkSessionStorageKey,
    readPersistedChunkSessions,
    writePersistedChunkSessions,
    getFormDestination,
    getChunkSessionSignature,
    persistChunkSession,
    removePersistedChunkSession,
    isChunkSessionDestinationValid,
    sendChunkPartXhr,
    abortChunkSessionRequest,
    uploadLargeEntry,
  };
})();
