(() => {
  "use strict";
  const root = document.querySelector(".dispatch");
  const tools = root?.querySelector("[data-batch-tools]");
  if (!tools) return;
  const picks = Array.from(root.querySelectorAll("select[data-suggestion]"));
  const people = Array.from(root.querySelectorAll("[data-person]"));
  const date = root.querySelector("#dispatch-date");
  const replace = root.querySelector("input[name=replace]");
  const shortcuts = root.querySelector("[data-quick-dates]");
  const summary = root.querySelector(".dispatch-summary");
  const preview = root.querySelector("button[value=preview]");
  const update = () => {
    const totals = new Map();
    let count = 0, dated = 0, overdue = 0;
    replace.disabled = !date.value;
    if (replace.disabled) replace.checked = false;
    for (const {value, dataset} of picks) {
      if (!value) continue;
      totals.set(value, (totals.get(value) || 0) + 1);
      count++;
      const deadline = replace.checked ? date.value : dataset.originalDate || date.value;
      if (deadline) dated++;
      if (deadline && deadline < date.min) overdue++;
    }
    summary.querySelector("[data-pick-count]").textContent = String(count);
    summary.querySelector("[data-dated]").textContent = String(dated);
    summary.querySelector("[data-undated]").textContent = String(count - dated);
    summary.querySelector("[data-skipped]").textContent = String(Number(summary.dataset.total) - count);
    summary.querySelector("[data-overdue]").textContent = String(overdue);
    summary.querySelector("[data-undated-hint]").hidden = count === dated;
    summary.querySelector("[data-overdue-hint]").hidden = !overdue;
    root.querySelector("[data-recap-picks]").textContent = String(count);
    root.querySelector("[data-recap-dated]").textContent = String(dated);
    preview.disabled = !count;
    for (const button of shortcuts.querySelectorAll("[data-date]")) {
      if (button.dataset.date) button.setAttribute("aria-pressed", String(button.dataset.date === date.value));
      else button.disabled = !date.value;
    }
    const scale = Math.max(1, ...people.map(el => Number(el.dataset.current) + (totals.get(el.dataset.person) || 0)));
    for (const person of people) {
      const added = totals.get(person.dataset.person) || 0;
      const after = Number(person.dataset.current) + added;
      const delta = person.querySelector("[data-added]");
      delta.hidden = !added;
      delta.textContent = "+" + added;
      person.querySelector("[data-after]").textContent = String(after);
      const bar = person.querySelector("progress");
      bar.max = scale;
      bar.value = after;
    }
  };
  tools.hidden = false;
  shortcuts.hidden = false;
  root.querySelector(".dispatch-recap").hidden = false;
  shortcuts.addEventListener("click", event => {
    const button = event.target.closest("[data-date]");
    if (!button) return;
    date.value = button.dataset.date;
    update();
  });
  date.addEventListener("input", update);
  replace.addEventListener("change", update);
  tools.addEventListener("click", event => {
    const fill = event.target.closest("[data-fill]")?.dataset.fill;
    if (!fill) return;
    for (const select of picks) select.value = fill === "suggest" ? select.dataset.suggestion : "";
    update();
  });
  for (const select of picks) select.addEventListener("change", update);
  window.addEventListener("pageshow", update);
  update();
})();
