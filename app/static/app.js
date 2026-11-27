const byId = (id) => document.getElementById(id);
const pages = ["meetings", "meeting", "prompts", "settings"];
const statusLabels = {
  upload: "Получение файла", extract: "Извлечение аудио", transcribe: "Распознавание речи",
  summary: "AI-анализ", ready: "Готово", error: "Ошибка",
};
const summaryLabels = {
  content: "Содержание встречи", decisions: "Принятые решения",
  tasks: "Задачи", open_questions: "Открытые вопросы",
};
let page = "meetings";
let selected = null;
let uploading = false;
let polling = false;
let listRequest = 0;
let meetingRequest = 0;
let navigation = 0;
let savedTranscript = "";
let dirtyTranscript = false;
let reviewState = null;
let reviewRequest = 0;

async function api(path, options) {
  const response = await fetch("/api/" + path, options);
  if (!response.ok) {
    let detail;
    try { detail = (await response.json()).detail; } catch { /* HTTP error without JSON */ }
    throw new Error(typeof detail === "string" ? detail : "Не удалось выполнить запрос.");
  }
  return response.status === 204 ? null : response.json();
}

function notice(message = "", error = false) {
  const node = byId("notice");
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle("error", error);
}

function report(error) {
  notice(error.message, true);
}

function syncNavigation() {
  for (const button of document.querySelectorAll("[data-page], [data-meeting]")) {
    const active = button.dataset.meeting ? button.dataset.meeting === selected
      : button.dataset.page === page || (page === "meeting" && button.dataset.page === "meetings");
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

function show(next, id = null) {
  if (dirtyTranscript && (next !== "meeting" || selected !== id)) {
    if (!window.confirm("Есть несохранённые изменения транскрипции. Продолжить?")) return false;
    dirtyTranscript = false;
  }
  if (next !== "meeting" || selected !== id) {
    const audio = byId("meeting-audio");
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    delete audio.dataset.version;
    byId("audio-panel").hidden = true;
  }
  page = next;
  selected = id;
  const url = new URL(window.location.href);
  if (next === "meeting" && id) url.searchParams.set("meeting", id);
  else url.searchParams.delete("meeting");
  history.replaceState(null, "", url);
  navigation++;
  if (page === "meetings") resetExternalFiles();
  notice();
  for (const name of pages) byId(name).hidden = name !== page;
  syncNavigation();
  return true;
}

function jsonOptions(method, body) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

function rowAction(symbol, title, action, disabled = false) {
  const button = document.createElement("button");
  button.className = "icon-button";
  button.textContent = symbol;
  button.title = title;
  button.setAttribute("aria-label", title);
  button.disabled = disabled;
  button.addEventListener("click", () => action().catch(report));
  return button;
}

async function refreshList() {
  const request = ++listRequest;
  const meetings = await api("meetings");
  if (request !== listRequest) return;
  const list = byId("meeting-list");
  const rows = meetings.map((meeting) => {
    const row = document.createElement("li");
    const open = document.createElement("button");
    open.className = "nav-button";
    open.dataset.meeting = meeting.id;
    const title = document.createElement("strong");
    title.textContent = meeting.title;
    const info = document.createElement("small");
    const date = new Date(meeting.created_at);
    info.textContent = (meeting.source === "cloud" ? "Из облака" : "Загружено вручную") +
      " · " + date.toLocaleString("ru-RU") + " · " + (statusLabels[meeting.status] || meeting.status);
    open.append(title, info);
    if (meeting.summary_excerpt) {
      const excerpt = document.createElement("small");
      excerpt.textContent = meeting.summary_excerpt;
      open.append(excerpt);
    }
    open.title = meeting.title;
    open.addEventListener("click", () => openMeeting(meeting.id, meeting.title).catch(report));
    row.append(open, rowAction("✎", "Переименовать: " + meeting.title, async () => {
      const title = window.prompt("Название встречи", meeting.title)?.trim();
      if (!title) return;
      await api("meetings/" + meeting.id, jsonOptions("PATCH", { title }));
      await refreshList();
      if (selected === meeting.id) await refreshMeeting(meeting.id);
    }), rowAction("×", "Удалить: " + meeting.title, async () => {
      if (!window.confirm("Удалить встречу «" + meeting.title + "» и её аудиозапись?")) return;
      await api("meetings/" + meeting.id, { method: "DELETE" });
      if (selected === meeting.id) show("meetings");
      await refreshList();
    }, !["ready", "error"].includes(meeting.status)));
    return row;
  });
  const signature = JSON.stringify(meetings);
  if (list.dataset.signature !== signature) {
    list.replaceChildren(...rows);
    list.dataset.signature = signature;
  }
  syncNavigation();
}

function formatCost(cost) {
  const units = BigInt(cost.units);
  const kopecks = (units + 500000n) / 1000000n;
  const rubles = kopecks / 100n;
  const pennies = String(kopecks % 100n).padStart(2, "0");
  return rubles.toLocaleString("ru-RU") + "," + pennies + " ₽" +
    (cost.unknown ? " · есть запросы без стоимости" : "");
}

async function refreshMeeting(id) {
  const request = ++meetingRequest;
  const meeting = await api("meetings/" + id);
  if (selected !== id || request !== meetingRequest) return;
  byId("meeting-title").textContent = meeting.title;
  byId("meeting-info").textContent = (meeting.source === "cloud" ? "Из облака" : "Загружено вручную") +
    " · " + new Date(meeting.created_at).toLocaleString("ru-RU");
  byId("meeting-cost").textContent = "Стоимость встречи  " + formatCost(meeting.cost);
  const status = byId("meeting-status");
  const label = (statusLabels[meeting.status] || meeting.status) + (meeting.error ? " · " + meeting.error : "");
  if (status.textContent !== label) status.textContent = label;
  status.classList.toggle("error", meeting.status === "error");
  byId("replace-drop").hidden = meeting.status !== "ready";
  const audio = byId("meeting-audio");
  byId("audio-panel").hidden = !meeting.audio_version;
  if (meeting.audio_version && audio.dataset.version !== meeting.audio_version) {
    audio.src = "/api/meetings/" + id + "/audio?v=" + encodeURIComponent(meeting.audio_version);
    audio.dataset.version = meeting.audio_version;
    audio.load();
  } else if (!meeting.audio_version && audio.hasAttribute("src")) {
    audio.pause();
    audio.removeAttribute("src");
    delete audio.dataset.version;
    audio.load();
  }
  byId("summary-panel").hidden = !meeting.summary;
  byId("transcript-panel").hidden = meeting.transcript === null;
  byId("transcript-download").hidden = meeting.status !== "ready";
  if (!dirtyTranscript) {
    savedTranscript = meeting.transcript || "";
    byId("transcript").textContent = savedTranscript;
  }
  byId("edit-transcript").disabled = meeting.status !== "ready";
  const summaryKey = JSON.stringify(meeting.summary);
  if (meeting.summary && byId("summary").dataset.rendered !== summaryKey) {
    const nodes = Object.entries(summaryLabels).flatMap(([key, label]) => {
      const heading = document.createElement("h3");
      heading.textContent = label;
      const value = meeting.summary[key];
      const content = document.createElement(Array.isArray(value) && value.length ? "ul" : "p");
      if (Array.isArray(value) && value.length) {
        for (const item of value) {
          const line = document.createElement("li");
          line.textContent = item;
          content.append(line);
        }
      } else {
        content.textContent = Array.isArray(value) ? "—" : value;
        content.className = "prose";
      }
      return [heading, content];
    });
    byId("summary").replaceChildren(...nodes);
    byId("summary").dataset.rendered = summaryKey;
  }
  byId("summary-download").href = "/api/meetings/" + id + "/export/md";
  byId("transcript-download").href = "/api/meetings/" + id + "/export/txt";
  return meeting.status;
}

async function refreshCostDisplays(id) {
  const results = await Promise.allSettled([refreshMeeting(id), api("settings")]);
  const errors = results.filter(result => result.status === "rejected");
  const settings = results[1];
  if (settings.status === "fulfilled" && settings.value.cost) {
    byId("total-cost").textContent = formatCost(settings.value.cost);
  }
  if (errors.length) report(errors[0].reason);
}

let activeMeeting = false;
async function openMeeting(id, title = "Новая встреча") {
  if (!show("meeting", id)) return;
  activeMeeting = true;
  byId("meeting-title").textContent = title;
  byId("meeting-status").textContent = "Загрузка…";
  byId("meeting-status").classList.remove("error");
  byId("summary-panel").hidden = true;
  byId("transcript-panel").hidden = true;
  await updateMeeting(id);
}

async function updateMeeting(id) {
  const status = await refreshMeeting(id);
  if (status && selected === id) activeMeeting = !["ready", "error"].includes(status);
}

async function upload(file, input, replacementId = null) {
  if (!file || uploading) return;
  if (replacementId && dirtyTranscript && !window.confirm("Есть несохранённые изменения транскрипции. Продолжить?")) return;
  if (replacementId && !window.confirm("Заменить запись и заново обработать встречу?")) {
    input.value = "";
    return;
  }
  const format = file.name.split(".").pop()?.toLowerCase();
  const origin = navigation;
  uploading = input.disabled = true;
  notice("Получение файла…");
  try {
    if (!["mp4", "webm", "mp3", "wav", "m4a", "flac", "ogg"].includes(format)) throw new Error("Выберите аудио- или видеофайл поддерживаемого формата.");
    const result = await api((replacementId ? "meetings/" + replacementId + "/video" : "meetings") + "?format=" + format, {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
    });
    if (navigation === origin) {
      if (replacementId) dirtyTranscript = false;
      if (result.duplicate) {
        notice("Файл уже связан со встречей «" + result.title + "».");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = result.has_result ? "Открыть результат" : "Открыть встречу";
        button.onclick = () => openMeeting(result.id, result.title).catch(report);
        byId("notice").append(" ", button);
      } else await openMeeting(result.id);
    }
  } catch (error) {
    if (navigation === origin) report(error);
  } finally {
    input.value = "";
    uploading = input.disabled = false;
    await refreshList();
  }
}

function fillForm(name, form, values) {
  for (const [key, value] of Object.entries(values)) {
    if (form.elements[key]) form.elements[key].value = value;
  }
  if (name === "settings") {
    form.elements.api_key.value = "";
    byId("total-cost").textContent = formatCost(values.cost);
    byId("key-status").textContent = values.has_api_key
      ? "Ключ сохранён. Заполните поле, чтобы заменить его." : "Ключ ещё не указан.";
  }
}

async function openForm(name) {
  if (!show(name)) return;
  const origin = navigation;
  const form = byId(name).querySelector("form");
  form.hidden = true;
  const values = await api(name);
  if (navigation !== origin) return;
  fillForm(name, form, values);
  form.hidden = false;
  if (name === "settings") await refreshLogs();
}

for (const name of ["prompts", "settings"]) {
  const form = byId(name).querySelector("form");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const origin = navigation;
    const button = form.querySelector('button[type="submit"]');
    const data = Object.fromEntries(new FormData(form));
    if (name === "settings" && !data.api_key.trim()) delete data.api_key;
    button.disabled = true;
    try {
      const values = await api(name, jsonOptions("PUT", data));
      if (origin === navigation) {
        fillForm(name, form, values);
        notice("Сохранено.");
      }
    } catch (error) {
      if (origin === navigation) report(error);
    } finally {
      button.disabled = false;
    }
  });
}
byId("new-meeting").addEventListener("click", () => { if (show("meetings")) byId("video").focus(); });

function resetExternalFiles(message = "") {
  byId("external-status").textContent = message;
  for (const id of ["external-files", "external-errors"]) {
    const list = byId(id);
    list.replaceChildren();
    list.hidden = true;
  }
}

const diskLabels = { google: "Google Drive", yandex: "Яндекс.Диск" };
byId("refresh-external").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const origin = navigation;
  button.disabled = true;
  resetExternalFiles("Получаем списки файлов…");
  let createdMeeting = null;
  try {
    const result = await api("external-files");
    if (origin !== navigation) return;
    let message = `Доступно файлов: ${result.files.length}.`;
    if (!result.sources.length) message = "Добавьте публичную ссылку на папку в настройках.";
    else if (Object.keys(result.errors).length === result.sources.length) message = "Не удалось обновить список.";
    else if (!result.files.length) message = "В доступных папках нет новых аудио или видео.";
    byId("external-status").textContent = message;
    const files = byId("external-files");
    for (const file of result.files) {
      const row = document.createElement("li");
      const name = document.createElement("strong");
      const source = document.createElement("small");
      name.textContent = file.name;
      source.textContent = diskLabels[file.provider] + (file.path === file.name ? "" : " · " + file.path);
      const importButton = document.createElement("button");
      importButton.type = "button";
      importButton.textContent = "Создать встречу";
      importButton.addEventListener("click", async () => {
        importButton.disabled = true;
        byId("external-status").textContent = "Скачиваем файл и запускаем обработку…";
        try {
          createdMeeting = await api("external-files/" + encodeURIComponent(file.provider) + "/" +
            encodeURIComponent(file.id), { method: "POST" });
          await refreshList();
          if (origin === navigation) await openMeeting(createdMeeting.id);
        } catch (error) {
          importButton.disabled = false;
          if (origin === navigation) notice(error.message, true);
        }
      });
      row.append(name, source, importButton);
      files.append(row);
    }
    files.hidden = !files.childElementCount;
    const errors = byId("external-errors");
    for (const [provider, message] of Object.entries(result.errors)) {
      const row = document.createElement("li");
      row.textContent = diskLabels[provider] + " · " + message;
      errors.append(row);
    }
    errors.hidden = !errors.childElementCount;
  } catch (error) {
    if (origin === navigation) resetExternalFiles(error.message);
  } finally {
    button.disabled = false;
    if (createdMeeting) await refreshList();
  }
});
for (const [zoneId, inputId, replacement] of [
  ["new-drop", "video", false], ["replace-drop", "replacement-video", true],
]) {
  const zone = byId(zoneId);
  const input = byId(inputId);
  const submit = (file) => upload(file, input, replacement ? selected : null).catch(report);
  input.addEventListener("change", () => submit(input.files[0]));
  zone.addEventListener("dragover", (event) => { event.preventDefault(); zone.classList.add("drag-over"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    zone.classList.remove("drag-over");
    submit(event.dataTransfer.files[0]);
  });
}
for (const button of document.querySelectorAll("[data-page]")) {
  button.addEventListener("click", () => {
    const next = button.dataset.page;
    if (next === "meetings") show(next);
    else openForm(next).catch(report);
  });
}
refreshList().catch(report);
const initialMeeting = new URL(window.location.href).searchParams.get("meeting");
if (initialMeeting) openMeeting(initialMeeting).catch(error => { show("meetings"); report(error); });
setInterval(async () => {
  if (polling) return;
  polling = true;
  try {
    await refreshList();
    if (selected) await updateMeeting(selected);
  } catch (error) {
    if (!byId("notice").textContent) report(error);
  } finally {
    polling = false;
  }
}, 1500);

byId("check-connection").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const status = byId("connection-status");
  const key = byId("settings").querySelector('[name="api_key"]').value.trim();
  button.disabled = true;
  status.textContent = "Проверка подключения…";
  try {
    const result = await api("settings/check", jsonOptions("POST", { api_key: key || null }));
    status.textContent = result.message;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

async function refreshLogs() {
  const result = await api("logs");
  byId("logs").textContent = result.text || "Записей пока нет.";
}
byId("refresh-logs").addEventListener("click", () => refreshLogs().catch(report));

let editOriginal = "";
let editingBusy = false;
const dialog = byId("review-dialog");

function reviewText() {
  let text = reviewState.original;
  const edits = [...reviewState.edits.values()].sort((a, b) => b.start - a.start);
  for (const edit of edits) text = text.slice(0, edit.start) + edit.text + text.slice(edit.end);
  return text;
}

function setTab(manual) {
  byId("manual-tab").setAttribute("aria-selected", String(manual));
  byId("review-tab").setAttribute("aria-selected", String(!manual));
  byId("manual-transcript").hidden = !manual;
  byId("review-layout").hidden = manual;
  byId("review-loading").hidden = true;
  byId("review-message").textContent = "";
}

byId("edit-transcript").onclick = () => {
  editOriginal = savedTranscript;
  byId("manual-transcript").value = savedTranscript;
  dirtyTranscript = false;
  reviewState = null;
  setTab(true);
  byId("review-save").hidden = false;
  byId("review-save").disabled = false;
  dialog.showModal();
};
byId("manual-transcript").oninput = () => {
  dirtyTranscript = byId("manual-transcript").value !== editOriginal;
};
window.addEventListener("beforeunload", event => {
  if (dirtyTranscript) event.preventDefault();
});
byId("manual-tab").onclick = () => {
  if (editingBusy) return;
  if (reviewState) {
    if (byId("review-save").disabled) {
      byId("review-message").textContent = "Устраните пересечение исправлений.";
      return;
    }
    byId("manual-transcript").value = reviewText();
    dirtyTranscript = byId("manual-transcript").value !== editOriginal;
    reviewState = null;
  }
  setTab(true);
};
function renderReview(focusField = false) {
  const state = reviewState;
  const list = byId("review-list");
  const preview = byId("review-preview");
  list.replaceChildren();
  preview.replaceChildren();
  const edits = [...state.edits.values()].sort((a, b) => a.start - b.start);
  const conflict = edits.some((edit, index) => index > 0 && edits[index - 1].end > edit.start);
  byId("review-message").textContent = conflict ? "Выбранные исправления пересекаются." : "";
  byId("review-save").disabled = conflict;
  const current = state.matches[state.index];
  const pieces = edits.map(edit => ({ ...edit }));
  if (current && !pieces.some(edit => edit.start === current.start && edit.end === current.end)) {
    pieces.push({ start: current.start, end: current.end, text: state.original.slice(current.start, current.end) });
  }
  pieces.sort((a, b) => a.start - b.start);
  let position = 0;
  let currentMark = null;
  for (const piece of pieces) {
    if (piece.start < position) continue;
    preview.append(document.createTextNode(state.original.slice(position, piece.start)));
    if (current && piece.start === current.start && piece.end === current.end) {
      const mark = document.createElement("mark");
      mark.textContent = piece.text;
      preview.append(mark);
      currentMark = mark;
    } else {
      preview.append(document.createTextNode(piece.text));
    }
    position = piece.end;
  }
  preview.append(document.createTextNode(state.original.slice(position)));
  if (currentMark && state.scroll) {
    requestAnimationFrame(() => currentMark.scrollIntoView({ block: "center" }));
    state.scroll = false;
  }
  if (current) {
    const card = document.createElement("section");
    card.className = "review-card";
    const title = document.createElement("strong");
    title.textContent = current.original;
    const nav = document.createElement("div");
    const back = document.createElement("button");
    const next = document.createElement("button");
    back.type = next.type = "button";
    back.textContent = "Назад";
    next.textContent = "Вперёд";
    back.disabled = state.index === 0;
    next.disabled = state.index === state.matches.length - 1;
    back.onclick = () => { state.index--; state.scroll = true; renderReview(); };
    next.onclick = () => { state.index++; state.scroll = true; renderReview(); };
    const counter = document.createElement("span");
    counter.textContent = ` ${state.index + 1} из ${state.matches.length} `;
    nav.append(back, counter, next);
    const reason = document.createElement("p");
    reason.textContent = current.options.map(option => option.reason).join(" ");
    const select = document.createElement("select");
    const unchanged = document.createElement("option");
    unchanged.value = "";
    unchanged.textContent = "Оставить без изменений";
    select.append(unchanged);
    for (const option of current.options) {
      const node = document.createElement("option");
      node.value = option.corrected;
      node.textContent = option.corrected;
      select.append(node);
    }
    const key = current.start + ":" + current.end;
    const field = document.createElement("textarea");
    field.rows = 3;
    field.setAttribute("aria-label", "Итоговый вариант");
    field.value = state.edits.get(key)?.text ?? current.original;
    if (current.options.some(option => option.corrected === field.value)) select.value = field.value;
    select.onchange = () => {
      field.value = select.value || current.original;
      field.dispatchEvent(new Event("input"));
    };
    field.oninput = () => {
      if (field.value === current.original) state.edits.delete(key);
      else state.edits.set(key, { start: current.start, end: current.end, text: field.value });
      const cursor = field.selectionStart;
      renderReview(true);
      const newField = list.querySelector("textarea");
      newField.setSelectionRange(cursor, cursor);
    };
    card.append(title, nav, reason, select, field);
    list.append(card);
    if (focusField) field.focus();
  } else if (!state.missing.length) {
    byId("review-message").textContent = "Возможных ошибок не найдено.";
  }
  for (const original of state.missing) {
    const missing = document.createElement("p");
    missing.textContent = "Фрагмент не найден: " + original;
    list.append(missing);
  }
}

byId("review-tab").addEventListener("click", async () => {
  if (editingBusy || byId("review-tab").getAttribute("aria-selected") === "true") return;
  setTab(false);
  byId("review-layout").hidden = true;
  const requestMeeting = selected;
  const requestId = ++reviewRequest;
  reviewState = null;
  byId("review-message").textContent = "";
  byId("review-list").replaceChildren();
  byId("review-preview").replaceChildren();
  byId("review-loading").hidden = false;
  byId("review-save").disabled = true;
  byId("manual-tab").disabled = true;
  editingBusy = true;
  try {
    const result = await api("meetings/" + requestMeeting + "/review",
      jsonOptions("POST", { transcript: byId("manual-transcript").value }));
    if (!dialog.open || selected !== requestMeeting || requestId !== reviewRequest) return;
    const groups = [];
    for (const item of result.suggestions) {
      let group = groups.find(entry => entry.original === item.original);
      if (!group) {
        group = { original: item.original, options: [] };
        groups.push(group);
      }
      if (!group.options.some(option => option.corrected === item.corrected)) group.options.push(item);
    }
    const matches = [];
    const missing = [];
    for (const group of groups) {
      let pos = 0;
      let found = false;
      while ((pos = result.original.indexOf(group.original, pos)) !== -1) {
        matches.push({ ...group, start: pos, end: pos + group.original.length });
        found = true;
        pos += 1;
      }
      if (!found) missing.push(group.original);
    }
    matches.sort((a, b) => a.start - b.start || a.end - b.end);
    reviewState = { original: result.original, matches, missing, index: 0, edits: new Map(), scroll: true };
    byId("review-loading").hidden = true;
    byId("review-layout").hidden = false;
    renderReview();
  } catch (error) {
    if (dialog.open && requestId === reviewRequest) {
      byId("review-loading").hidden = true;
      byId("review-message").textContent = error.message;
      byId("review-save").disabled = false;
    }
  } finally {
    if (requestId === reviewRequest) {
      editingBusy = false;
      byId("manual-tab").disabled = false;
    }
  }
});
async function closeEditor() {
  if (editingBusy) return;
  if (dirtyTranscript || (reviewState && reviewState.edits.size)) {
    if (!window.confirm("Отбросить несохранённые изменения?")) return;
  }
  const id = selected;
  dirtyTranscript = false;
  reviewRequest++;
  dialog.close();
  if (id) await refreshCostDisplays(id);
}
byId("review-close").onclick = closeEditor;
dialog.addEventListener("cancel", event => { event.preventDefault(); closeEditor(); });
byId("review-save").onclick = async () => {
  const text = reviewState ? reviewText() : byId("manual-transcript").value;
  const id = selected;
  try {
    editingBusy = true;
    byId("review-save").disabled = true;
    byId("review-message").textContent = "Создаём конспект…";
    await api("meetings/" + id + "/transcript", jsonOptions("POST", { transcript: text, original: editOriginal }));
    dirtyTranscript = false;
    reviewState = null;
    dialog.close();
    await refreshCostDisplays(id);
    notice("Транскрипция и конспект обновлены.");
  } catch (error) { byId("review-message").textContent = error.message; }
  finally { editingBusy = false; byId("review-save").disabled = false; }
};
