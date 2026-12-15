(() => {
  window.TeamInfoBibtex = {
    init(form, { onTitleParsed } = {}) {
      const typeSelect = document.querySelector("#id_record_type");
      const publicationFields = document.querySelector("#publication-fields");
      const parseButton = document.querySelector("[data-parse-bibtex]");
      const parseStatus = document.querySelector("[data-bibtex-status]");
      const previewBox = document.querySelector("[data-bibtex-preview]");
      const journalOptions = JSON.parse(document.querySelector("#journal-catalog-data")?.textContent || "[]");
      const journalNameInput = document.querySelector("[data-journal-name]");
      const journalIdInput = document.querySelector("#id_journal");
      const dateSummary = document.querySelector("[data-publication-date-summary]");
      const exactDateInput = document.querySelector("#id_publication_date");
      const yearInput = document.querySelector("#id_publication_year");
      const monthInput = document.querySelector("#id_publication_month");
      const commonTitle = document.querySelector("#id_title");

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
        const match = journalOptions.find((journal) =>
          [journal.name, journal.abbreviation]
            .filter(Boolean)
            .some((candidate) => candidate.trim().replace(/\s+/g, " ").toLocaleLowerCase() === normalized)
        );
        if (journalIdInput) journalIdInput.value = match?.id || "";
        if (match && journalNameInput) journalNameInput.value = match.name;
      };

      journalNameInput?.addEventListener("input", () => {
        if (journalIdInput) journalIdInput.value = "";
        const typedValue = journalNameInput.value.trim().replace(/\s+/g, " ").toLocaleLowerCase();
        const match = journalOptions.find((journal) =>
          [journal.name, journal.abbreviation]
            .filter(Boolean)
            .some((candidate) => candidate.trim().replace(/\s+/g, " ").toLocaleLowerCase() === typedValue)
        );
        if (match && journalIdInput) journalIdInput.value = match.id;
      });
      journalNameInput?.addEventListener("change", () => matchJournal(journalNameInput.value));
      if (journalNameInput?.value) matchJournal(journalNameInput.value);

      const updateRecordFields = () => {
        const currentType = typeSelect?.value || "material";
        const isPublication = currentType === "publication";
        if (publicationFields) {
          publicationFields.hidden = !isPublication;
          publicationFields.dataset.recordReady = "1";
          publicationFields.querySelectorAll("input, select, textarea, button").forEach((el) => {
            el.disabled = !isPublication;
            if (el instanceof HTMLSelectElement) {
              window.TeamInfoUIControls?.refreshSelect(el);
            }
          });
        }
        const documentDate = document.querySelector('[data-field="document_date"]');
        if (documentDate) {
          documentDate.hidden = isPublication;
          documentDate.querySelectorAll("input, select, textarea, button").forEach((el) => {
            el.disabled = isPublication;
            if (el instanceof HTMLSelectElement) {
              window.TeamInfoUIControls?.refreshSelect(el);
            }
          });
        }
        document.querySelectorAll("[data-extra-record-type]").forEach((section) => {
          const isMatch = section.dataset.extraRecordType === currentType;
          section.hidden = !isMatch;
          section.dataset.extraReady = "1";
          const disclosure = section.querySelector("details");
          if (disclosure && isMatch) {
            disclosure.open = true;
          }
          section.querySelectorAll("input, select, textarea, button").forEach((el) => {
            el.disabled = !isMatch;
            if (el instanceof HTMLSelectElement) {
              window.TeamInfoUIControls?.refreshSelect(el);
            }
          });
        });
      };
      typeSelect?.addEventListener("change", updateRecordFields);
      updateRecordFields();

      const renderPreview = (values) => {
        if (!previewBox) return;
        previewBox.replaceChildren();
        const head = document.createElement("strong");
        const metaTag = values.entry_type ? `@${values.entry_type}` : "BibTeX";
        head.textContent = `解析预览（${metaTag}${values.citation_key ? ` · ${values.citation_key}` : ""}）— 点击任意字段可跳转核对`;
        previewBox.append(head);

        const grid = document.createElement("div");
        grid.className = "bibtex-preview-grid";
        const previewRows = [
          ["标题", values.title, "id_title"],
          ["作者", values.authors, "id_authors"],
          ["期刊 / 来源", values.journal_name, "id_journal_name"],
          [
            "发表时间",
            values.publication_date ||
              (values.publication_year
                ? `${values.publication_year}${values.publication_month ? `-${String(values.publication_month).padStart(2, "0")}` : ""}`
                : ""),
            "id_publication_year",
          ],
          ["卷 / 期 / 页", [values.volume, values.issue, values.pages].filter(Boolean).join(" / "), "id_volume"],
          ["DOI", values.doi, "id_doi"],
        ];

        previewRows.forEach(([label, val, targetId]) => {
          const item = document.createElement("div");
          item.className = "bibtex-preview-item";
          const sm = document.createElement("small");
          sm.textContent = label;
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "button sm ghost bibtex-preview-jump";
          btn.textContent = val || "未识别（点击补充）";
          btn.addEventListener("click", () => {
            const target = document.getElementById(targetId);
            if (target && !target.disabled) {
              target.focus();
              target.scrollIntoView({ behavior: "smooth", block: "center" });
            }
          });
          item.append(sm, btn);
          grid.append(item);
        });
        previewBox.append(grid);

        if (Array.isArray(values.warnings) && values.warnings.length) {
          const ul = document.createElement("ul");
          ul.className = "bibtex-warnings";
          values.warnings.forEach((msg) => {
            const li = document.createElement("li");
            li.textContent = msg;
            ul.append(li);
          });
          previewBox.append(ul);
        }
        previewBox.hidden = false;
      };

      parseButton?.addEventListener("click", async () => {
        const bibtex = document.querySelector("#id_bibtex_raw");
        const csrf =
          window.TeamInfoCore?.getCsrfToken?.() ||
          form?.querySelector('[name="csrfmiddlewaretoken"]')?.value ||
          "";
        if (!bibtex?.value.trim()) {
          if (parseStatus) parseStatus.textContent = "请先粘贴 BibTeX 内容。";
          return;
        }
        parseButton.disabled = true;
        if (parseStatus) parseStatus.textContent = "正在解析…";
        try {
          const response = await fetch("/bibliography/parse/", {
            method: "POST",
            headers: {
              "Content-Type": "application/x-www-form-urlencoded",
              ...(csrf ? { "X-CSRFToken": csrf } : {}),
            },
            body: new URLSearchParams({ bibtex: bibtex.value, csrfmiddlewaretoken: csrf }),
            credentials: "same-origin",
          });
          const values = await response.json();
          if (!response.ok) throw new Error(values.error || "解析失败。");
          if (values.title && commonTitle) {
            commonTitle.value = values.title;
            onTitleParsed?.(values.title);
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
              if (input instanceof HTMLSelectElement) {
                window.TeamInfoUIControls?.refreshSelect(input);
              }
            }
          });
          if (journalNameInput && values.journal_name) journalNameInput.value = values.journal_name;
          if (journalIdInput) journalIdInput.value = values.journal_id || "";
          if (journalNameInput && !values.journal_id && values.journal_name) matchJournal(values.journal_name);
          updateDateSummary();
          renderPreview(values);
          if (parseStatus) {
            parseStatus.textContent = values.publication_date
              ? "已读取完整发表日期，并匹配期刊目录；请核对字段后提交。原始 BibTeX 会保留。"
              : values.publication_year
                ? "已读取发表年份和可识别月份；BibTeX 未提供完整日期时，日期会保留为空。请核对后提交。"
                : "字段已读取；请核对日期、期刊等信息后提交。原始 BibTeX 会保留。";
          }
        } catch (error) {
          if (parseStatus) parseStatus.textContent = error.message;
          if (previewBox) previewBox.hidden = true;
        } finally {
          parseButton.disabled = false;
        }
      });
    },
  };
})();
