// "Extract PDF" menu: uploads contract PDFs to POST /extract-pdf (main.py ->
// extract_pdf.py, Gemini native-PDF extraction) and shows the rows in the
// GP_MPPL R&M cost-database template. Rows from several PDFs accumulate in
// one table; cells are editable before downloading as Excel.

(() => {
  // ---------- menu / view switching ----------
  const tabs = document.querySelectorAll(".menu-tab");
  const views = ["lookupView", "extractView"].map((id) => document.getElementById(id));

  function showView(hash) {
    const target = hash === "#extract" ? "extractView" : "lookupView";
    views.forEach((v) => (v.hidden = v.id !== target));
    tabs.forEach((t) => t.classList.toggle("active", t.dataset.view === target));
  }
  window.addEventListener("hashchange", () => showView(location.hash));
  showView(location.hash);

  // ---------- extract view ----------
  const COLUMNS = [
    ["year", "Year"], ["validity", "Validity"], ["site", "Site"],
    ["typeOfEquipment", "Type of Equipment"], ["subcategory", "Subcategory of Equipment"],
    ["classification", "Equipment Classification"], ["category", "Category"],
    ["unitRate", "Unit Rate"], ["uom", "UOM"], ["perSqft", "$/sqft"], ["frequency", "Frequency"],
    ["qty", "QTY"], ["supplier", "Appointed Supplier"], ["remarks", "Remarks"],
  ];

  const form = document.getElementById("extractForm");
  const pdfInput = document.getElementById("pdfInput");
  const dropZone = document.getElementById("dropZone");
  const dropText = document.getElementById("dropText");
  const modelSelect = document.getElementById("modelSelect");
  const typeInput = document.getElementById("typeInput");
  const extractBtn = document.getElementById("extractBtn");
  const statusEl = document.getElementById("extractStatus");
  const wrap = document.getElementById("extractWrap");
  const head = document.getElementById("extractHead");
  const body = document.getElementById("extractBody");
  const countEl = document.getElementById("extractCount");
  const downloadBtn = document.getElementById("extractDownloadBtn");
  const clearBtn = document.getElementById("clearExtractBtn");
  const overlay = document.getElementById("loadingOverlay");
  const fill = document.getElementById("progressFill");
  const label = document.getElementById("progressLabel");
  const loadingText = document.getElementById("loadingText");
  const defaultLoadingText = loadingText.textContent;

  let files = [];
  let rows = []; // [{...row, _file}]
  let timer = null;

  head.innerHTML = COLUMNS.map(([k, h]) => `<th class="${k === "unitRate" ? "col-right" : ""}">${h}</th>`).join("");

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const money = (n) => (typeof n === "number" && isFinite(n) ? "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : esc(n));

  function setFiles(list) {
    files = [...list].filter((f) => /\.pdf$/i.test(f.name) || f.type === "application/pdf");
    dropText.textContent = files.length
      ? files.map((f) => f.name).join(", ")
      : "Click or drop contract PDF(s) here";
    dropZone.classList.toggle("has-files", files.length > 0);
    extractBtn.disabled = files.length === 0;
  }

  pdfInput.addEventListener("change", () => setFiles(pdfInput.files));
  ["dragenter", "dragover"].forEach((ev) =>
    dropZone.addEventListener(ev, (e) => { e.preventDefault(); dropZone.classList.add("drag"); })
  );
  ["dragleave", "drop"].forEach((ev) =>
    dropZone.addEventListener(ev, (e) => { e.preventDefault(); dropZone.classList.remove("drag"); })
  );
  dropZone.addEventListener("drop", (e) => setFiles(e.dataTransfer.files));

  function status(text, isError = false) {
    statusEl.textContent = text;
    statusEl.classList.toggle("status-error", isError);
    statusEl.hidden = !text;
  }

  // Single request/response, so progress is simulated: ramps to 85% over the
  // model's typical time for a ~40-page contract, then creeps toward 97%.
  function startProgress(text, expectSeconds) {
    loadingText.textContent = text;
    fill.style.width = "0%"; label.textContent = "0%";
    overlay.hidden = false;
    clearInterval(timer);
    const start = performance.now();
    timer = setInterval(() => {
      const t = (performance.now() - start) / 1000;
      const pct = t <= expectSeconds ? (t / expectSeconds) * 85 : 85 + 12 * (1 - Math.exp(-(t - expectSeconds) / 40));
      fill.style.width = `${Math.min(pct, 97)}%`;
      label.textContent = `${Math.round(Math.min(pct, 97))}%`;
    }, 250);
  }
  function stopProgress() {
    clearInterval(timer);
    overlay.hidden = true;
    loadingText.textContent = defaultLoadingText;
    fill.style.width = "0%"; label.textContent = "0%";
  }

  function render() {
    body.innerHTML = rows
      .map((r, i) =>
        `<tr data-i="${i}" class="${(r._fileIdx % 2) ? "group-odd" : "group-even"}">` +
        COLUMNS.map(([k]) =>
          `<td contenteditable="true" data-k="${k}" class="${k === "unitRate" ? "col-right" : ""}${k === "remarks" || k === "classification" ? " col-wide" : ""}">${k === "unitRate" ? money(r[k]) : esc(r[k])}</td>`
        ).join("") + "</tr>"
      )
      .join("");
    const nFiles = new Set(rows.map((r) => r._file)).size;
    countEl.textContent = `${rows.length} row${rows.length !== 1 ? "s" : ""} from ${nFiles} PDF${nFiles !== 1 ? "s" : ""}`;
    wrap.hidden = rows.length === 0;
  }

  // Keep edits in the data model so Download reflects corrections.
  body.addEventListener("blur", (e) => {
    const td = e.target.closest("td[data-k]");
    if (!td) return;
    const r = rows[+td.parentElement.dataset.i];
    const k = td.dataset.k;
    const text = td.textContent.trim();
    if (k === "unitRate") {
      const n = parseFloat(text.replace(/[^0-9.\-]/g, ""));
      r[k] = isNaN(n) ? text : n;
      td.innerHTML = money(r[k]);
    } else {
      r[k] = text;
    }
  }, true);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!files.length) return;
    const model = modelSelect.value;
    const modelName = modelSelect.options[modelSelect.selectedIndex].text.replace(/\s*\(.*\)$/, "");
    const expect = model.includes("pro") ? 110 : 55;
    extractBtn.disabled = true;
    status("");
    const done = [];
    const failed = [];
    let fileIdx = rows.length ? Math.max(...rows.map((r) => r._fileIdx)) + 1 : 0;

    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      startProgress(`Extracting ${f.name} with ${modelName}… (${i + 1}/${files.length})`, expect);
      try {
        const fd = new FormData();
        fd.append("file", f);
        fd.append("model", model);
        fd.append("type", typeInput.value.trim());
        const res = await fetch("extract-pdf", { method: "POST", body: fd });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        const got = (data.rows || []).map((r) => ({ ...r, _file: f.name, _fileIdx: fileIdx }));
        fileIdx++;
        rows = rows.concat(got);
        done.push(`${f.name}: ${got.length} rows in ${data.meta?.seconds ?? "?"}s`);
        render();
      } catch (err) {
        failed.push(`${f.name}: ${err.message}`);
      }
    }
    stopProgress();
    extractBtn.disabled = false;
    const msg = [...done.map((d) => "✓ " + d), ...failed.map((d) => "✗ " + d)].join("   ·   ");
    status(msg, failed.length > 0 && done.length === 0);
  });

  clearBtn.addEventListener("click", () => {
    rows = [];
    render();
    status("");
  });

  document.getElementById("extractPdfBtn").addEventListener("click", () => {
    exportTablePdf(document.getElementById("extractTable"), "Contract PDF Extract — R&M Cost Schedule", countEl.textContent, "PDF_extract");
  });

  downloadBtn.addEventListener("click", () => {
    const aoa = [COLUMNS.map(([, h]) => h)];
    rows.forEach((r) => aoa.push(COLUMNS.map(([k]) => (k === "year" && /^\d{4}$/.test(r[k]) ? Number(r[k]) : r[k]))));
    const ws = XLSX.utils.aoa_to_sheet(aoa);
    const rateCol = COLUMNS.findIndex(([k]) => k === "unitRate");
    for (let i = 1; i < aoa.length; i++) {
      const cell = ws[XLSX.utils.encode_cell({ r: i, c: rateCol })];
      if (cell && cell.t === "n") cell.z = '"$"#,##0.00';
    }
    ws["!cols"] = COLUMNS.map(([k]) => ({ wch: k === "remarks" ? 60 : k === "classification" ? 40 : 14 }));
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Extract");
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    XLSX.writeFile(wb, `PDF_extract_${stamp}.xlsx`);
  });
})();
