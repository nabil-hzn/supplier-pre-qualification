// Workhead / Description / Grade are resolved server-side via a Gemini +
// Google Search grounded lookup against BCA (see /lookup, main.py,
// bca_lookup.py). Entity Name / BizSAFE / ACRA Status / Address come from a
// small local directory on the server for now.

const form = document.getElementById("searchForm");
const uenInput = document.getElementById("uenInput");
const statusMsg = document.getElementById("statusMsg");
const resultWrap = document.getElementById("resultWrap");
const resultBody = document.getElementById("resultBody");
const resultCount = document.getElementById("resultCount");
const downloadBtn = document.getElementById("downloadBtn");
const searchBtn = document.getElementById("searchBtn");
const loadingOverlay = document.getElementById("loadingOverlay");
const progressFill = document.getElementById("progressFill");
const progressLabel = document.getElementById("progressLabel");
const tenderingLimitValue = document.getElementById("tenderingLimitValue");
const descriptionFilter = document.getElementById("descriptionFilter");
const clearFiltersBtn = document.getElementById("clearFiltersBtn");

let lastSearchedUens = [];
let lastRecords = [];
let progressTimer = null;

function showStatus(text, isError = false) {
  statusMsg.textContent = text;
  statusMsg.classList.toggle("status-error", isError);
  statusMsg.hidden = false;
}

function hideStatus() {
  statusMsg.hidden = true;
}

function acraBadge(status) {
  const normalized = (status || "").toLowerCase();
  const cls =
    normalized === "live" ? "live" : normalized === "n/a" || normalized === "error" ? "notfound" : "struck";
  return `<span class="badge ${cls}">${status}</span>`;
}

// Splits free-form input on commas, semicolons, spaces and newlines,
// trims/uppercases each token, drops blanks, and removes duplicates
// while preserving the order the user typed them in.
function parseUenList(raw) {
  const tokens = raw
    .split(/[\n,;\s]+/)
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean);

  const seen = new Set();
  const unique = [];
  for (const t of tokens) {
    if (!seen.has(t)) {
      seen.add(t);
      unique.push(t);
    }
  }
  return unique;
}

// Groups consecutive rows that share the same UEN, so a company with
// several BCA workheads (e.g. 198205221M) renders as one merged block
// instead of repeating its UEN / Entity Name / BizSAFE / ACRA / Address
// on every workhead line.
function groupByUen(records) {
  const groups = [];
  for (const r of records) {
    const last = groups[groups.length - 1];
    if (last && last.uen === r.uen) {
      last.rows.push(r);
    } else {
      groups.push({ uen: r.uen, rows: [r] });
    }
  }
  return groups;
}

// Rebuilds the description filter's <option> list from the values actually
// present in the latest results (rather than a fixed list), so it only ever
// offers choices that exist in the current search. Keeps the user's current
// selection if it's still a valid option, otherwise falls back to "All".
function populateFilterOptions(records) {
  const previous = descriptionFilter.value;
  const unique = [...new Set(records.map((r) => r.description).filter((v) => v && v !== "—"))].sort((a, b) =>
    a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" })
  );
  descriptionFilter.innerHTML =
    `<option value="">All</option>` + unique.map((v) => `<option value="${v}">${v}</option>`).join("");
  descriptionFilter.value = unique.includes(previous) ? previous : "";
}

// Tendering limits are displayed as free text like "S$8 million" or
// "Unlimited" (see tendering_limits.py) rather than a plain number, so they
// need parsing before a numeric comparison can be run against them. Returns
// the limit in raw dollars, Infinity for "Unlimited", or null if the text
// doesn't look like a limit at all (e.g. "—" for an unresolved grade).
function parseTenderingLimit(text) {
  if (!text) return null;
  if (/unlimited/i.test(text)) return Infinity;
  const match = text.match(/([\d.]+)\s*(million|billion|thousand)?/i);
  if (!match) return null;
  const num = parseFloat(match[1]);
  if (Number.isNaN(num)) return null;
  const unit = (match[2] || "").toLowerCase();
  const multiplier = unit === "billion" ? 1e9 : unit === "thousand" ? 1e3 : unit === "million" ? 1e6 : 1;
  return num * multiplier;
}

// The BCA filter box takes a raw S$ amount (e.g. 2000000, not "2 million").
// A row's BCA-grade tendering limit qualifies it only when that limit is at
// or above the entered project value — except "Unlimited" grades, which
// always qualify regardless of the value entered.
// Rows are only ever removed (never reordered), so records sharing the same
// UEN stay contiguous after filtering — groupByUen's rowspan grouping still
// works correctly on the filtered subset.
function applyFilters() {
  const rawValue = tenderingLimitValue.value.replace(/,/g, "");
  const descriptionValue = descriptionFilter.value;
  const compareTo = rawValue === "" ? null : parseFloat(rawValue);
  const tenderingActive = compareTo !== null && !Number.isNaN(compareTo);

  const filtered = lastRecords.filter((r) => {
    if (descriptionValue && r.description !== descriptionValue) return false;
    if (!tenderingActive) return true;

    const limit = parseTenderingLimit(r.tenderingLimit);
    if (limit === null) return false;
    if (limit === Infinity) return true;
    return limit >= compareTo;
  });

  clearFiltersBtn.hidden = !tenderingActive && !descriptionValue;
  renderResults(filtered);
}

function renderResults(records) {
  resultBody.innerHTML = "";

  if (records.length === 0 && lastRecords.length > 0) {
    resultBody.innerHTML = `<tr><td class="no-match-row" colspan="11">No rows match the selected filters.</td></tr>`;
    resultCount.textContent = "0 rows match the current filters";
    resultWrap.hidden = false;
    return;
  }

  const groups = groupByUen(records);

  groups.forEach((group, groupIndex) => {
    const stripeClass = groupIndex % 2 === 0 ? "group-even" : "group-odd";
    const span = group.rows.length;

    group.rows.forEach((r, i) => {
      const tr = document.createElement("tr");
      tr.classList.add(stripeClass);
      if (!r.found) tr.classList.add("not-found-row");

      const leadingCells =
        i === 0
          ? `<td class="rowspan-cell" rowspan="${span}">${r.uen}</td><td class="rowspan-cell" rowspan="${span}">${r.entityName}</td>`
          : "";
      const trailingCells =
        i === 0
          ? `<td class="rowspan-cell" rowspan="${span}">${r.bizsafe}</td><td class="rowspan-cell" rowspan="${span}">${acraBadge(r.acraStatus)}</td><td class="rowspan-cell" rowspan="${span}">${r.sgbc}</td><td class="rowspan-cell" rowspan="${span}">${r.green100}</td>`
          : "";

      tr.innerHTML = `
        ${leadingCells}
        <td class="col-center">${r.workhead}</td>
        <td class="col-center">${r.description}</td>
        <td class="col-center">${r.grade}</td>
        <td class="col-center">${r.tenderingLimit}</td>
        <td class="col-center">${r.expiryDate}</td>
        ${trailingCells}
      `;
      resultBody.appendChild(tr);
    });
  });

  const foundUens = new Set(records.filter((r) => r.found).map((r) => r.uen));
  resultCount.textContent =
    `${foundUens.size} of ${lastSearchedUens.length} UEN${lastSearchedUens.length !== 1 ? "s" : ""} found` +
    ` · ${records.length} row${records.length !== 1 ? "s" : ""}`;
  resultWrap.hidden = false;
}

function setLoading(isLoading) {
  searchBtn.disabled = isLoading;
  searchBtn.textContent = isLoading ? "Searching…" : "Search";
}

function setProgress(pct) {
  progressFill.style.width = `${pct}%`;
  progressLabel.textContent = `${Math.round(pct)}%`;
}

// Real progress isn't available (the lookup is a single request/response),
// so this fakes a steady pace instead: a plain linear climb to 85% over the
// first ~12s (no early burst), then a slow, never-ending creep toward 97%
// so it keeps visibly moving instead of parking on one number while the
// real request is still in flight. Only reaches 100% once the response
// actually arrives.
function startProgress() {
  setProgress(0);
  loadingOverlay.hidden = false;
  clearInterval(progressTimer);
  const rampSeconds = 12;
  const rampTarget = 85;
  const creepCeiling = 97;
  const creepSeconds = 20;
  const start = performance.now();
  progressTimer = setInterval(() => {
    const elapsed = (performance.now() - start) / 1000;
    let pct;
    if (elapsed <= rampSeconds) {
      pct = (elapsed / rampSeconds) * rampTarget;
    } else {
      const extra = elapsed - rampSeconds;
      pct = rampTarget + (creepCeiling - rampTarget) * (1 - Math.exp(-extra / creepSeconds));
    }
    setProgress(Math.min(pct, creepCeiling));
  }, 200);
}

function finishProgress() {
  clearInterval(progressTimer);
  progressTimer = null;
  setProgress(100);
  setTimeout(() => {
    loadingOverlay.hidden = true;
    setProgress(0);
  }, 300);
}

function cancelProgress() {
  clearInterval(progressTimer);
  progressTimer = null;
  loadingOverlay.hidden = true;
  setProgress(0);
}

async function handleSearch(rawInput) {
  const uenList = parseUenList(rawInput);
  if (uenList.length === 0) {
    resultWrap.hidden = true;
    showStatus("Enter at least one UEN.", true);
    return;
  }

  lastSearchedUens = uenList;
  setLoading(true);
  showStatus(
    `Looking up ${uenList.length} UEN${uenList.length !== 1 ? "s" : ""} against BCA via Gemini — this can take a little while…`
  );
  startProgress();

  try {
    const res = await fetch("lookup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ uens: uenList }),
    });

    const data = await res.json().catch(() => ({}));

    if (!res.ok) {
      throw new Error(data.error || `Request failed (HTTP ${res.status})`);
    }

    hideStatus();
    finishProgress();
    lastRecords = data.results || [];
    tenderingLimitValue.value = "";
    descriptionFilter.value = "";
    populateFilterOptions(lastRecords);
    applyFilters();
  } catch (err) {
    resultWrap.hidden = true;
    showStatus(`Lookup failed: ${err.message}`, true);
    cancelProgress();
  } finally {
    setLoading(false);
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  handleSearch(uenInput.value);
});

// Ctrl/Cmd+Enter submits from inside the textarea without needing the button.
uenInput.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    handleSearch(uenInput.value);
  }
});

// Reformats the typed digits with thousands separators as the user types
// (e.g. 2000000 -> 2,000,000), preserving caret position relative to the
// digits already entered, then re-applies the filter on the plain digits.
tenderingLimitValue.addEventListener("input", (e) => {
  const input = e.target;
  const caret = input.selectionStart;
  const digitsBeforeCaret = input.value.slice(0, caret).replace(/[^\d]/g, "").length;

  const digits = input.value.replace(/[^\d]/g, "");
  const formatted = digits === "" ? "" : Number(digits).toLocaleString("en-US");
  input.value = formatted;

  let pos = 0;
  let count = 0;
  while (pos < formatted.length && count < digitsBeforeCaret) {
    if (/\d/.test(formatted[pos])) count++;
    pos++;
  }
  input.setSelectionRange(pos, pos);

  applyFilters();
});
descriptionFilter.addEventListener("change", applyFilters);
clearFiltersBtn.addEventListener("click", () => {
  tenderingLimitValue.value = "";
  descriptionFilter.value = "";
  applyFilters();
});

// Shared PDF export (also used by extract.js): renders the on-screen table
// (so active filters / edits are respected, rowspans kept) into a landscape
// A4 PDF with a title line, generated time and page numbers.
function exportTablePdf(table, title, subtitle, filePrefix) {
  if (!window.jspdf) {
    alert("PDF library failed to load — please refresh and try again.");
    return;
  }
  const doc = new window.jspdf.jsPDF({ orientation: "landscape", unit: "pt", format: "a4" });
  const generated = new Date().toLocaleString("en-SG", { dateStyle: "medium", timeStyle: "short" });
  doc.setFontSize(14);
  doc.setTextColor(0, 26, 113);
  doc.text(title, 40, 36);
  doc.setFontSize(9);
  doc.setTextColor(100);
  doc.text([subtitle, `Generated ${generated}`].filter(Boolean).join("  ·  "), 40, 52);
  doc.autoTable({
    html: table,
    startY: 64,
    margin: { left: 40, right: 40 },
    theme: "grid",
    styles: { fontSize: 7.5, cellPadding: 4, valign: "middle", overflow: "linebreak", lineColor: [220, 224, 230], lineWidth: 0.5 },
    headStyles: { fillColor: [15, 23, 43], textColor: 255, fontStyle: "bold" },
    didDrawPage: () => {
      const h = doc.internal.pageSize.getHeight();
      const w = doc.internal.pageSize.getWidth();
      doc.setFontSize(8);
      doc.setTextColor(140);
      doc.text(`Page ${doc.internal.getNumberOfPages()}`, w - 40, h - 20, { align: "right" });
    },
  });
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
  doc.save(`${filePrefix}_${stamp}.pdf`);
}

document.getElementById("pdfBtn").addEventListener("click", () => {
  const parts = [resultCount.textContent];
  const epv = tenderingLimitValue.value.trim();
  if (epv) parts.push(`Estimated Project Value: S$${epv}`);
  if (descriptionFilter.value) parts.push(`BCA Description: ${descriptionFilter.value}`);
  exportTablePdf(
    document.getElementById("resultTable"),
    "Supplier Pre-Qualification — UEN Results",
    parts.join("  ·  "),
    "UEN_results"
  );
});

downloadBtn.addEventListener("click", () => {
  const table = document.getElementById("resultTable");
  const wb = XLSX.utils.table_to_book(table, { sheet: "UEN Results" });
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
  const filename = `UEN_results_${stamp}.xlsx`;
  XLSX.writeFile(wb, filename);
});
