export function startPolling(banners, showToast) {
  banners.forEach((banner) => {
    if (banner.dataset.pollReady === "1") return;
    const pollUrl = (banner.dataset.processingPollUrl || "").trim();
    if (!pollUrl) return;
    banner.dataset.pollReady = "1";
    const mode = banner.dataset.pollMode === "batch" ? "batch" : "material";

    let timerId = null;
    let abortCtrl = null;
    let attempts = 0;
    let stopped = false;
    let paused = document.hidden;
    let lastFetchAt = 0;
    let currentDelay = 4000;
    const MAX_ATTEMPTS = 60;

    const clearTimer = () => {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };

    const stopPolling = () => {
      stopped = true;
      clearTimer();
      abortCtrl?.abort();
      abortCtrl = null;
    };

    const scheduleNext = (delayMs = currentDelay) => {
      clearTimer();
      if (stopped || document.hidden || attempts >= MAX_ATTEMPTS) return;
      timerId = setTimeout(pollOnce, delayMs);
    };

    const applyMaterialPayload = (data) => {
      const status = typeof data?.status === "string" ? data.status : "";
      const label = typeof data?.status_label === "string" && data.status_label ? data.status_label : status;
      document.querySelectorAll("[data-processing-pill]").forEach((pill) => {
        if (label) pill.textContent = label;
        if (status) pill.className = `processing-pill ${status}`;
      });
      if (data?.is_terminal === true) {
        stopPolling();
        window.location.reload();
        return true;
      }
      return false;
    };

    const applyBatchPayload = (data) => {
      if (typeof data?.ready_count === "number") {
        document.querySelectorAll("[data-batch-ready-count]").forEach((el) => {
          el.textContent = String(data.ready_count);
        });
      }
      if (typeof data?.pending_count === "number") {
        document.querySelectorAll("[data-batch-pending-count]").forEach((el) => {
          el.textContent = String(data.pending_count);
        });
      }
      if (typeof data?.failed_count === "number") {
        document.querySelectorAll("[data-batch-failed-count]").forEach((el) => {
          el.textContent = String(data.failed_count);
        });
      }
      if (Array.isArray(data?.items)) {
        data.items.forEach((item) => {
          if (item?.id == null) return;
          const row = document.querySelector(`[data-batch-item-id="${CSS.escape(String(item.id))}"]`);
          if (!row) return;
          const pill = row.querySelector(".processing-pill");
          if (pill) {
            if (item.status_label || item.status) {
              pill.textContent = item.status_label || item.status;
            }
            if (item.status) {
              pill.className = `processing-pill ${item.status}`;
            }
          }
          const errCell = row.querySelector('[data-label="说明"]');
          if (errCell && typeof item.error_message === "string") {
            errCell.textContent = item.error_message || "—";
          }
        });
      }
      if (data?.is_terminal === true) {
        stopPolling();
        showToast("上传批次处理完成，正在刷新明细…", {
          level: data.failed_count > 0 ? "warning" : "success",
        });
        window.location.reload();
        return true;
      }
      return false;
    };

    const pollOnce = async () => {
      if (stopped || document.hidden || attempts >= MAX_ATTEMPTS) return;
      attempts += 1;
      lastFetchAt = Date.now();
      currentDelay = Math.min(10000, 4000 + Math.floor(attempts / 3) * 1000);
      abortCtrl?.abort();
      abortCtrl = new AbortController();
      try {
        const resp = await fetch(pollUrl, {
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
          },
          credentials: "same-origin",
          signal: abortCtrl.signal,
        });
        if (stopped || !resp.ok) {
          if (resp.status === 404 || resp.status === 403) {
            stopPolling();
            return;
          }
          scheduleNext();
          return;
        }
        const data = await resp.json();
        if (stopped) return;
        const finished = mode === "batch" ? applyBatchPayload(data) : applyMaterialPayload(data);
        if (!finished) {
          scheduleNext();
        }
      } catch (err) {
        if (err?.name === "AbortError" || stopped) return;
        scheduleNext();
      }
    };

    document.addEventListener("visibilitychange", () => {
      if (stopped) return;
      if (document.hidden) {
        paused = true;
        clearTimer();
        abortCtrl?.abort();
      } else if (paused) {
        paused = false;
        const elapsed = Date.now() - lastFetchAt;
        if (elapsed >= currentDelay) {
          pollOnce();
        } else {
          scheduleNext(Math.max(250, currentDelay - elapsed));
        }
      }
    });

    window.addEventListener("pagehide", stopPolling);
    if (!document.hidden) {
      scheduleNext(4000);
    }
  });
}
