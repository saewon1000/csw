"use strict";

const $ = (selector) => document.querySelector(selector);
const won = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 0 });
let previewFile = null;
let previewItems = [];
let legacyFiles = null;
let legacyPreview = null;

function formatWon(amount) {
  return `${won.format(amount)}원`;
}

function setMessage(text, kind = "") {
  const message = $("#import-message");
  message.textContent = text;
  message.className = `message ${kind}`;
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  const data = response.headers.get("content-type")?.includes("application/json")
    ? await response.json()
    : {};
  if (!response.ok) throw new Error(data.error || `요청에 실패했습니다 (${response.status}).`);
  return data;
}

function postJson(path, data) {
  return request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

async function fileToBase64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  const chunkSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function renderSummary(data) {
  const imports = data.imports;
  const periods = [...new Set(imports.map((record) => record.period))].sort().reverse();
  const latest = periods[0];
  $("#latest-period").textContent = latest || "-";
  const latestTotal = latest
    ? imports.filter((record) => record.period === latest).reduce((sum, record) => sum + record.total, 0)
    : null;
  $("#latest-total").textContent = latest ? formatWon(latestTotal) : "기록이 없습니다";

  const currentYear = String(new Date().getFullYear());
  const yearTotal = imports
    .filter((record) => record.period.startsWith(`${currentYear}-`))
    .reduce((sum, record) => sum + record.total, 0);
  $("#year-total").textContent = formatWon(yearTotal);

  const history = [...data.compensation].sort((a, b) => a.effective_date.localeCompare(b.effective_date));
  const current = history.at(-1);
  const previous = history.at(-2);
  $("#current-salary").textContent = current ? formatWon(current.annual_salary) : "-";
  $("#current-salary-date").textContent = current ? `${current.effective_date} 적용` : "연봉 이력을 등록하세요";
  if (current && previous) {
    const change = ((current.annual_salary - previous.annual_salary) / previous.annual_salary) * 100;
    $("#latest-raise").textContent = `${change > 0 ? "+" : ""}${change.toFixed(1)}%`;
  } else {
    $("#latest-raise").textContent = "-";
  }
}

function renderChart(imports) {
  const chart = $("#monthly-chart");
  chart.replaceChildren();
  const totals = new Map();
  for (const record of imports) {
    totals.set(record.period, (totals.get(record.period) || 0) + record.total);
  }
  const months = [...totals.entries()].sort(([a], [b]) => a.localeCompare(b)).slice(-12);
  const max = Math.max(0, ...months.map(([, total]) => total));
  for (const [period, total] of months) {
    const wrap = node("div", "chart-bar-wrap");
    const bar = node("div", "chart-bar");
    bar.style.height = `${max ? Math.max(3, (total / max) * 100) : 3}%`;
    bar.title = `${period}: ${formatWon(total)}`;
    const label = node("span", "chart-label", period.slice(2));
    wrap.append(bar, label);
    chart.append(wrap);
  }
}

function renderImports(imports) {
  const list = $("#imports-list");
  list.replaceChildren();
  if (!imports.length) {
    list.textContent = "아직 등록된 급여가 없습니다.";
    list.className = "record-list empty-state";
    return;
  }
  list.className = "record-list";
  for (const record of imports) {
    const card = node("article", "record-card");
    const head = node("div", "record-head");
    const title = node("span", "record-title", `${record.period} · ${record.kind === "bonus" ? "보너스" : "급여명세서"}`);
    const total = node("span", "record-total", formatWon(record.total));
    const deleteButton = node("button", "delete-button", "삭제");
    deleteButton.type = "button";
    deleteButton.addEventListener("click", async () => {
      if (!window.confirm(`${record.period} ${record.kind === "bonus" ? "보너스" : "급여명세서"} 기록을 삭제할까요?`)) return;
      try {
        await request(`/api/imports/${record.id}`, { method: "DELETE" });
        await refresh();
      } catch (error) {
        window.alert(error.message);
      }
    });
    const titleGroup = node("div");
    titleGroup.append(title, node("div", "record-sub", record.filename));
    head.append(titleGroup, total, deleteButton);
    card.append(head);
    const items = node("ul", "record-items");
    for (const item of record.items) {
      const line = node("li");
      line.append(node("span", "", item.label), node("span", "", formatWon(item.amount)));
      items.append(line);
    }
    card.append(items);
    list.append(card);
  }
}

function renderCompensation(records) {
  const list = $("#compensation-list");
  list.replaceChildren();
  if (!records.length) {
    list.textContent = "아직 등록된 연봉 이력이 없습니다.";
    list.className = "record-list empty-state";
    return;
  }
  list.className = "record-list";
  const chronological = [...records].sort((a, b) => a.effective_date.localeCompare(b.effective_date));
  for (let index = chronological.length - 1; index >= 0; index -= 1) {
    const record = chronological[index];
    const previous = chronological[index - 1];
    const card = node("article", "compensation-record");
    const main = node("div", "compensation-main");
    const date = node("span", "", record.effective_date);
    const amount = node("span", "compensation-amount", formatWon(record.annual_salary));
    const deleteButton = node("button", "delete-button", "삭제");
    deleteButton.type = "button";
    deleteButton.addEventListener("click", async () => {
      if (!window.confirm(`${record.effective_date} 연봉 이력을 삭제할까요?`)) return;
      try {
        await request(`/api/compensation/${record.id}`, { method: "DELETE" });
        await refresh();
      } catch (error) {
        window.alert(error.message);
      }
    });
    main.append(date, amount, deleteButton);
    card.append(main);
    if (previous) {
      const change = ((record.annual_salary - previous.annual_salary) / previous.annual_salary) * 100;
      const label = `${change > 0 ? "+" : ""}${change.toFixed(1)}% · 직전 기록 대비`;
      card.append(node("div", `raise ${change >= 0 ? "positive" : "negative"}`, label));
    }
    if (record.description) card.append(node("div", "record-sub", record.description));
    list.append(card);
  }
}

async function refresh() {
  const data = await request("/api/data");
  renderSummary(data);
  renderChart(data.imports);
  renderImports(data.imports);
  renderCompensation(data.compensation);
}

function drawPreviewItems() {
  const body = $("#preview-items");
  body.replaceChildren();
  for (const [index, item] of previewItems.entries()) {
    const row = node("tr");
    const labelCell = node("td");
    const label = document.createElement("input");
    label.type = "text";
    label.maxLength = 120;
    label.required = true;
    label.value = item.label;
    label.setAttribute("aria-label", `항목 ${index + 1} 이름`);
    label.addEventListener("input", () => { previewItems[index].label = label.value; });
    labelCell.append(label);

    const amountCell = node("td", "amount-cell");
    const amount = document.createElement("input");
    amount.type = "number";
    amount.step = "1";
    amount.required = true;
    amount.value = String(item.amount);
    amount.setAttribute("aria-label", `항목 ${index + 1} 금액`);
    amount.addEventListener("input", () => {
      previewItems[index].amount = amount.value === "" ? "" : Number(amount.value);
    });
    amountCell.append(amount);

    const actionCell = node("td", "action-cell");
    const remove = node("button", "row-delete", "삭제");
    remove.type = "button";
    remove.addEventListener("click", () => {
      previewItems.splice(index, 1);
      drawPreviewItems();
    });
    actionCell.append(remove);
    row.append(labelCell, amountCell, actionCell);
    body.append(row);
  }
  $("#preview-count").textContent = `${previewItems.length}개 항목`;
  $("#save-import-button").disabled = previewItems.length === 0;
}

function drawUnparsedRows(rows, total, truncated) {
  const details = $("#unparsed-details");
  const container = $("#unparsed-rows");
  container.replaceChildren();
  details.hidden = total === 0;
  if (truncated) {
    container.append(node("div", "unparsed-row", `전체 ${total}개 중 처음 200개만 표시합니다. 파일을 나누어 확인하세요.`));
  }
  for (const row of rows) {
    container.append(node("div", "unparsed-row", row.join(" | ")));
  }
}

function drawLegacyPreview(preview) {
  const panel = $("#legacy-preview");
  panel.hidden = false;
  const summary = $("#legacy-summary");
  summary.replaceChildren();
  const summaryItems = [
    `새로 가져올 월 ${preview.records.length}개`,
    `기존과 동일해 건너뛸 월 ${preview.skipped_periods.length}개`,
    `연도 파일 간 동일 중복 ${preview.duplicate_months}개 제거`,
    `내용이 다른 중복 ${preview.overlap_conflicts.length}개월`,
    `새 연봉 이력 ${preview.compensation.length}개`,
    `연도 간 동일 연봉 ${preview.duplicate_salaries}개 제거`,
    `연봉 충돌 ${preview.salary_conflicts.length}건`,
  ];
  for (const text of summaryItems) summary.append(node("span", "", text));

  const body = $("#legacy-months");
  body.replaceChildren();
  for (const record of preview.records) {
    const row = node("tr");
    row.append(
      node("td", "", record.period),
      node("td", "", String(record.item_count)),
      node("td", "amount-cell", formatWon(record.total)),
      node("td", "", record.filename),
    );
    body.append(row);
  }
  if (!preview.records.length) {
    const row = node("tr");
    const cell = node("td", "muted", "새로 가져올 월별 급여가 없습니다.");
    cell.colSpan = 4;
    row.append(cell);
    body.append(row);
  }

  const compensation = $("#legacy-compensation");
  compensation.replaceChildren();
  if (preview.compensation.length) {
    compensation.append(node("strong", "", "연봉 이력 미리보기"));
    for (const record of preview.compensation) {
      compensation.append(
        node("div", "", `${record.effective_date} · ${formatWon(record.annual_salary)} · ${record.filename}`),
      );
    }
  } else {
    compensation.textContent = "새로 가져올 연봉 이력이 없습니다.";
  }

  const overlaps = $("#legacy-overlaps");
  overlaps.replaceChildren();
  if (preview.overlap_conflicts.length || preview.salary_conflicts.length) {
    overlaps.append(
      node(
        "strong",
        "",
        "주의: 겹치는 자료의 값이 다릅니다. 파일명상 최신 연도 파일의 값을 선택합니다.",
      ),
    );
    for (const conflict of preview.overlap_conflicts) {
      overlaps.append(
        node(
          "div",
          "",
          `${conflict.period}: 적용 ${conflict.selected}; 다른 파일 ${conflict.alternatives.join(", ")}`,
        ),
      );
    }
    for (const conflict of preview.salary_conflicts) {
      overlaps.append(
        node(
          "div",
          "",
          `${conflict.effective_date} 연봉: 적용 ${conflict.selected}; 다른 파일 ${conflict.alternatives.join(", ")}`,
        ),
      );
    }
  }

  const conflicts = $("#legacy-conflicts");
  conflicts.textContent = preview.conflicts.length
    ? `기존 데이터와 충돌: ${preview.conflicts.join(", ")}. 충돌을 해결해야 이관할 수 있습니다.`
    : "";
  conflicts.className = preview.conflicts.length ? "legacy-conflict" : "muted";
  $("#legacy-import-button").disabled =
    preview.conflicts.length > 0 || (preview.records.length === 0 && preview.compensation.length === 0);
}

$("#legacy-files").addEventListener("change", () => {
  legacyFiles = null;
  legacyPreview = null;
  $("#legacy-preview").hidden = true;
});

$("#legacy-preview-button").addEventListener("click", async () => {
  const selected = Array.from($("#legacy-files").files);
  if (!selected.length) {
    const message = $("#legacy-message");
    message.textContent = "기존 매크로 엑셀 파일을 선택하세요.";
    message.className = "message error";
    return;
  }
  const totalSize = selected.reduce((sum, file) => sum + file.size, 0);
  if (selected.length > 10 || selected.some((file) => file.size > 5 * 1024 * 1024) || totalSize > 20 * 1024 * 1024) {
    const message = $("#legacy-message");
    message.textContent = "엑셀은 개별 5MB, 전체 20MB 이내로 최대 10개까지 선택하세요.";
    message.className = "message error";
    return;
  }
  try {
    legacyFiles = null;
    legacyPreview = null;
    $("#legacy-preview").hidden = true;
    const message = $("#legacy-message");
    message.textContent = "엑셀 시트를 분석하고 있습니다.";
    message.className = "message";
    legacyFiles = await Promise.all(
      selected.map(async (file) => ({ name: file.name, content_base64: await fileToBase64(file) })),
    );
    legacyPreview = await postJson("/api/legacy/preview", { files: legacyFiles });
    drawLegacyPreview(legacyPreview);
    message.textContent = legacyPreview.conflicts.length
      ? "분석 완료. 충돌 기간을 확인한 뒤 다시 분석하세요."
      : "분석 완료. 월별 합계와 연봉 이력을 확인한 뒤 이관하세요.";
    message.className = `message ${legacyPreview.conflicts.length ? "error" : "success"}`;
  } catch (error) {
    const message = $("#legacy-message");
    message.textContent = error.message;
    message.className = "message error";
  }
});

$("#legacy-import-button").addEventListener("click", async () => {
  if (!legacyFiles || !legacyPreview) return;
  const periodCount = legacyPreview.records.length;
  const salaryCount = legacyPreview.compensation.length;
  if (!window.confirm(`${periodCount}개월 급여와 ${salaryCount}건의 연봉 이력을 이관할까요?`)) return;
  try {
    const result = await postJson("/api/legacy/import", { files: legacyFiles });
    $("#legacy-preview").hidden = true;
    $("#legacy-files").value = "";
    legacyFiles = null;
    legacyPreview = null;
    const skipped = result.skipped_periods.length;
    const message = $("#legacy-message");
    message.textContent =
      `이관 완료: 급여 ${result.imported_periods.length}개월, 연봉 ${result.imported_compensation}건` +
      `${skipped ? `, 기존과 동일한 ${skipped}개월 건너뜀` : ""}.`;
    message.className = "message success";
    await refresh();
  } catch (error) {
    const message = $("#legacy-message");
    message.textContent = error.message;
    message.className = "message error";
  }
});

$("#preview-button").addEventListener("click", async () => {
  const file = $("#import-file").files[0];
  previewFile = null;
  previewItems = [];
  $("#preview-panel").hidden = true;
  if (!file) return setMessage("HTML 첨부파일을 선택하세요.", "error");
  if (file.size > 2 * 1024 * 1024) return setMessage("2MB 이하의 HTML 파일만 가져올 수 있습니다.", "error");
  $("#preview-button").disabled = true;
  try {
    setMessage("파일을 분석하고 있습니다.");
    const candidate = { name: file.name, contentBase64: await fileToBase64(file) };
    const parsed = await postJson("/api/preview", { content_base64: candidate.contentBase64 });
    if ($("#import-file").files[0] !== file) return;
    previewFile = candidate;
    previewItems = parsed.items;
    $("#preview-metadata").textContent =
      `자동 인식: ${parsed.period} · ${parsed.kind === "bonus" ? "상여 명세서 (보너스)" : "급여 명세서"}`;
    $("#preview-filename").textContent = file.name;
    $("#preview-panel").hidden = false;
    drawPreviewItems();
    drawUnparsedRows(parsed.unparsed_rows, parsed.unparsed_count, parsed.unparsed_truncated);
    const warning = parsed.unparsed_count
      ? `자동 인식 ${previewItems.length}개, 확인이 필요한 표 행 ${parsed.unparsed_count}개입니다.`
      : `자동 인식한 항목 ${previewItems.length}개를 확인하세요.`;
    setMessage(warning, parsed.items.length ? "" : "error");
    if (!parsed.items.length) setMessage("금액 항목을 자동 인식하지 못했습니다. 표 행을 확인하고 항목을 직접 추가하세요.", "error");
  } catch (error) {
    if ($("#import-file").files[0] === file) setMessage(error.message, "error");
  } finally {
    $("#preview-button").disabled = false;
  }
});

$("#import-file").addEventListener("change", () => {
  previewFile = null;
  previewItems = [];
  $("#preview-panel").hidden = true;
  setMessage("");
});

$("#add-item-button").addEventListener("click", () => {
  previewItems.push({ label: "", amount: "" });
  drawPreviewItems();
  $("#preview-items tr:last-child input").focus();
});

$("#save-import-button").addEventListener("click", async () => {
  if (!previewFile) return setMessage("먼저 HTML 파일 미리보기를 실행하세요.", "error");
  const items = previewItems.map((item) => ({
    label: String(item.label).trim(),
    amount: Number(item.amount),
  }));
  if (items.some((item) => !item.label || !Number.isSafeInteger(item.amount) || Math.abs(item.amount) > 1_000_000_000_000)) {
    return setMessage("항목명과 정수 금액을 확인하세요. 금액은 ±1조 이내여야 합니다.", "error");
  }
  try {
    await postJson("/api/imports", {
      filename: previewFile.name,
      content_base64: previewFile.contentBase64,
      items,
    });
    $("#preview-panel").hidden = true;
    $("#import-file").value = "";
    previewFile = null;
    previewItems = [];
    setMessage("급여 기록을 저장했습니다.", "success");
    await refresh();
  } catch (error) {
    setMessage(error.message, "error");
  }
});

$("#compensation-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const salary = Number($("#annual-salary").value);
  if (!Number.isSafeInteger(salary) || salary <= 0) return window.alert("연봉을 정수로 입력하세요.");
  try {
    await postJson("/api/compensation", {
      effective_date: $("#effective-date").value,
      annual_salary: salary,
      description: $("#compensation-description").value,
    });
    $("#annual-salary").value = "";
    $("#compensation-description").value = "";
    await refresh();
  } catch (error) {
    window.alert(error.message);
  }
});

const now = new Date();
$("#effective-date").value = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-01`;
refresh().catch((error) => {
  window.alert(`앱 데이터를 불러오지 못했습니다: ${error.message}`);
});
