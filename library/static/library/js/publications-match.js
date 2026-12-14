(function () {
  "use strict";

  var dropZone = document.getElementById("match-pdf-drop-zone");
  var fileInput = document.getElementById("match-pdf-files");
  var selectedSummary = document.getElementById("match-pdf-selected-summary");
  var selectedList = document.getElementById("match-pdf-selected-list");

  function renderSelectedFiles(files) {
    if (!selectedSummary || !selectedList) return;
    while (selectedList.firstChild) {
      selectedList.removeChild(selectedList.firstChild);
    }
    if (!files || !files.length) {
      selectedSummary.textContent = "尚未选择 PDF 文件";
      selectedList.hidden = true;
      return;
    }
    var totalBytes = 0;
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      totalBytes += f.size || 0;
      var li = document.createElement("li");
      li.className = "match-pdf-preview-item";
      var nameSpan = document.createElement("span");
      nameSpan.textContent = f.name;
      var sizeSpan = document.createElement("small");
      sizeSpan.className = "muted tabular";
      var kb = Math.max(1, Math.round((f.size || 0) / 1024));
      sizeSpan.textContent = kb >= 1024 ? (kb / 1024).toFixed(1) + " MB" : kb + " KB";
      li.appendChild(nameSpan);
      li.appendChild(sizeSpan);
      selectedList.appendChild(li);
    }
    var mbText = totalBytes >= 1048576 ? (totalBytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(totalBytes / 1024)) + " KB";
    selectedSummary.textContent = "已选择 " + files.length + " 份 PDF（共 " + mbText + "）";
    selectedList.hidden = false;
  }

  if (fileInput) {
    fileInput.addEventListener("change", function () {
      renderSelectedFiles(fileInput.files);
    });
  }

  if (dropZone && fileInput) {
    dropZone.addEventListener("dragover", function (evt) {
      evt.preventDefault();
      dropZone.classList.add("is-dragging");
    });
    dropZone.addEventListener("dragleave", function () {
      dropZone.classList.remove("is-dragging");
    });
    dropZone.addEventListener("drop", function (evt) {
      evt.preventDefault();
      dropZone.classList.remove("is-dragging");
      var dropped = evt.dataTransfer && evt.dataTransfer.files;
      if (!dropped || !dropped.length) return;
      if (typeof DataTransfer !== "undefined") {
        var dt = new DataTransfer();
        for (var i = 0; i < dropped.length; i++) {
          dt.items.add(dropped[i]);
        }
        fileInput.files = dt.files;
      }
      renderSelectedFiles(fileInput.files);
    });
  }

  var confirmForm = document.querySelector("[data-match-confirm-form]");
  if (confirmForm) {
    var selects = Array.prototype.slice.call(confirmForm.querySelectorAll("[data-match-target-select]"));
    var dupAlert = document.getElementById("match-pdf-dup-target-alert");
    var submitBtn = confirmForm.querySelector("[data-match-confirm-submit]");

    function checkDuplicateTargets() {
      var counts = Object.create(null);
      for (var i = 0; i < selects.length; i++) {
        var val = (selects[i].value || "").trim();
        if (!val) continue;
        counts[val] = (counts[val] || 0) + 1;
      }
      var hasDup = false;
      for (var j = 0; j < selects.length; j++) {
        var v = (selects[j].value || "").trim();
        var isDup = Boolean(v && counts[v] > 1);
        selects[j].classList.toggle("is-invalid-match", isDup);
        if (isDup) {
          selects[j].setAttribute("aria-invalid", "true");
          hasDup = true;
        } else {
          selects[j].removeAttribute("aria-invalid");
        }
      }
      if (dupAlert) dupAlert.hidden = !hasDup;
      if (submitBtn) submitBtn.disabled = hasDup;
    }

    for (var k = 0; k < selects.length; k++) {
      selects[k].addEventListener("change", checkDuplicateTargets);
    }
    checkDuplicateTargets();
  }
})();
