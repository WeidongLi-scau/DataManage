document.addEventListener("DOMContentLoaded", () => {
  const form = document.querySelector(".material-fields-form");
  if (!form) return;

  // Prevent accidental Enter submission on single-line metadata inputs (including during IME composition)
  form.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) return;
    if (["submit", "button", "reset", "file", "checkbox", "radio", "image"].includes(target.type)) return;
    event.preventDefault();
  });

  const queueApi = window.TeamInfoUploadQueue?.init(form) || null;
  window.TeamInfoBibtex?.init(form, {
    onTitleParsed(title) {
      queueApi?.syncSingleParsedTitle(title);
    },
  });
});
