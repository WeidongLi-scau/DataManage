(() => {
  "use strict";
  const root = document.querySelector(".dispatch");
  const tools = root?.querySelector("[data-batch-tools]");
  if (!tools) return;
  const picks = Array.from(root.querySelectorAll("select[data-suggestion]"));
  const people = Array.from(root.querySelectorAll("[data-person]"));
  const update = () => {
    const totals = new Map();
    let count = 0;
    for (const {value} of picks) {
      if (!value) continue;
      totals.set(value, (totals.get(value) || 0) + 1);
      count++;
    }
    root.querySelector("[data-pick-count]").textContent = String(count);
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
