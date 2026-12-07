(() => {
  document.addEventListener("DOMContentLoaded", () => {
    // §11 Client-side Table Search/Filter (/manage/* & /system/)
    document.querySelectorAll("[data-table-filter]").forEach((input) => {
      const tableId = input.dataset.tableFilter;
      const table = tableId ? document.getElementById(tableId) : null;
      const countEl = document.querySelector(`[data-table-count="${tableId}"]`);
      if (!table) return;
      const serverQuery = (input.dataset.serverQuery || "").trim();
      const totalCountRaw = Number.parseInt(countEl?.dataset.totalCount || "", 10);
      const hasServerTotal = Number.isFinite(totalCountRaw) && totalCountRaw >= 0;
      const initialCountText = countEl ? countEl.textContent.trim() : "";
      const rows = Array.from(table.querySelectorAll("tbody tr")).filter((row) => !row.dataset.emptyRow);
      let emptyRow = table.querySelector("tbody tr[data-filter-empty]");
      if (!emptyRow && rows.length) {
        const colSpan = table.querySelectorAll("thead th").length || 1;
        emptyRow = document.createElement("tr");
        emptyRow.dataset.filterEmpty = "1";
        emptyRow.hidden = true;
        const td = document.createElement("td");
        td.colSpan = colSpan;
        td.className = "muted";
        td.textContent = "没有匹配当前筛选条件的记录。";
        emptyRow.append(td);
        table.querySelector("tbody")?.append(emptyRow);
      }
      const applyFilter = () => {
        const qRaw = input.value.trim();
        const q = qRaw.toLocaleLowerCase();
        if (serverQuery && qRaw === serverQuery) {
          rows.forEach((row) => {
            row.hidden = false;
          });
          if (emptyRow) emptyRow.hidden = true;
          if (countEl && initialCountText) {
            countEl.textContent = initialCountText;
          }
          return;
        }
        let shown = 0;
        rows.forEach((row) => {
          const match = !q || (row.textContent || "").toLocaleLowerCase().includes(q);
          row.hidden = !match;
          if (match) shown += 1;
        });
        if (emptyRow) emptyRow.hidden = shown > 0 || !rows.length;
        if (countEl) {
          if (!q && hasServerTotal) {
            countEl.textContent = initialCountText || `共 ${totalCountRaw} 项`;
          } else if (q && hasServerTotal && totalCountRaw > rows.length) {
            countEl.textContent = `本页匹配 ${shown} / ${rows.length} 项（共 ${totalCountRaw} 项，回车可全库搜索）`;
          } else {
            countEl.textContent = q ? `匹配 ${shown} / ${rows.length} 项` : `共 ${rows.length} 项`;
          }
        }
      };
      input.addEventListener("input", applyFilter);
      applyFilter();
    });
  });
})();
