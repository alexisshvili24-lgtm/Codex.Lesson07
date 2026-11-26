const byId = (id) => document.getElementById(id);
const pages = ["meetings", "meeting", "prompts", "settings"];
const statusLabels = {
  upload: "Загрузка", extract: "Извлечение аудио", transcribe: "Распознавание речи",
  summary: "Создание конспекта", ready: "Готово", error: "Ошибка",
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
  navigation++;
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
    open.textContent = meeting.title;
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
  byId("meeting-cost").textContent = "Стоимость встречи  " + formatCost(meeting.cost);
  const status = byId("meeting-status");
  const label = meeting.error ? "Ошибка · " + meeting.error : statusLabels[meeting.status];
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
    byId("transcript").value = savedTranscript;
  }
  for (const id of ["save-transcript", "review-transcript", "retranscribe"]) {
    byId(id).disabled = meeting.status !== "ready";
  }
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
  notice("Загрузка файла…");
  try {
    if (!["mp4", "webm", "mp3", "wav", "m4a", "flac", "ogg"].includes(format)) throw new Error("Выберите аудио- или видеофайл поддерживаемого формата.");
    const result = await api((replacementId ? "meetings/" + replacementId + "/video" : "meetings") + "?format=" + format, {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
    });
    if (navigation === origin) {
      if (replacementId) dirtyTranscript = false;
      await openMeeting(result.id);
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
    const button = form.querySelector("button");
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
setInterval(async () => {
  if (polling) return;
  polling = true;
  try {
    await refreshList();
    if (selected && activeMeeting) await updateMeeting(selected);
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

byId("transcript").addEventListener("input", () => {
  dirtyTranscript = byId("transcript").value !== savedTranscript;
});
window.addEventListener("beforeunload", (event) => {
  if (dirtyTranscript) event.preventDefault();
});

async function saveTranscript(text, original) {
  const id = selected;
  await api("meetings/" + id + "/transcript", jsonOptions("POST", { transcript: text, original }));
  dirtyTranscript = false;
  await refreshMeeting(id);
  notice("Транскрипция и конспект обновлены.");
}
byId("save-transcript").addEventListener("click", async () => {
  try {
    await saveTranscript(byId("transcript").value, savedTranscript);
  } catch (error) { report(error); }
});
byId("retranscribe").addEventListener("click", async () => {
  if (dirtyTranscript && !window.confirm("Есть несохранённые изменения транскрипции. Продолжить?")) return;
  if (!window.confirm("Распознать аудиозапись заново? Запрос оплачивается.")) return;
  const id = selected;
  try {
    notice("Повторное распознавание…");
    await api("meetings/" + id + "/retranscribe", { method: "POST" });
    dirtyTranscript = false;
    await refreshMeeting(id);
    notice("Распознавание завершено.");
  } catch (error) { report(error); }
});

function renderReview() {
  const state = reviewState;
  const preview = byId("review-preview");
  const list = byId("review-list");
  list.replaceChildren();
  const edits = [...state.edits.values()].sort((a, b) => a.start - b.start);
  const conflict = edits.some((edit, index) => index && edits[index - 1].end > edit.start);
  byId("review-message").textContent = conflict ? "Выбранные исправления пересекаются." : "";
  byId("review-save").disabled = conflict;
  preview.replaceChildren();
  const active = state.active;
  const activeStart = active?.matches[active.index];
  const activeEnd = activeStart === undefined ? -1 : activeStart + active.original.length;
  const pieces = edits.map(edit => ({ ...edit, replacement: true }));
  if (activeStart !== undefined && !edits.some(edit => edit.start < activeEnd && edit.end > activeStart)) {
    pieces.push({ start: activeStart, end: activeEnd, text: state.original.slice(activeStart, activeEnd), replacement: false });
  }
  pieces.sort((a, b) => a.start - b.start);
  let position = 0;
  let activeMark = null;
  for (const piece of pieces) {
    if (piece.start < position) continue;
    preview.append(document.createTextNode(state.original.slice(position, piece.start)));
    const mark = document.createElement("mark");
    mark.textContent = piece.text;
    if (piece.start === activeStart && piece.end === activeEnd) activeMark = mark;
    preview.append(mark);
    position = piece.end;
  }
  preview.append(document.createTextNode(state.original.slice(position)));
  if (activeMark && state.scroll) {
    requestAnimationFrame(() => activeMark.scrollIntoView({ block: "center" }));
    state.scroll = false;
  }
  for (const group of state.groups) {
    const card = document.createElement("section");
    card.className = "review-card";
    const heading = document.createElement("strong");
    heading.textContent = group.original;
    card.append(heading);
    if (!group.matches.length) {
      const missing = document.createElement("p");
      missing.textContent = "Фрагмент не найден";
      card.append(missing);
      list.append(card);
      continue;
    }
    const nav = document.createElement("div");
    const back = document.createElement("button");
    const next = document.createElement("button");
    back.textContent = "Назад"; next.textContent = "Вперёд";
    back.type = next.type = "button";
    const counter = document.createElement("span");
    counter.textContent = ` ${group.index + 1} / ${group.matches.length} `;
    back.disabled = group.index === 0;
    next.disabled = group.index === group.matches.length - 1;
    back.onclick = () => { group.index--; state.active = group; state.scroll = true; renderReview(); };
    next.onclick = () => { group.index++; state.active = group; state.scroll = true; renderReview(); };
    nav.append(back, counter, next);
    card.append(nav);
    const start = group.matches[group.index];
    const key = start + ":" + (start + group.original.length);
    const reason = document.createElement("p");
    reason.textContent = group.options.map(option => option.reason).join(" ");
    card.append(reason);
    const select = document.createElement("select");
    const unchanged = document.createElement("option");
    unchanged.textContent = "Оставить без изменений";
    unchanged.value = "";
    select.append(unchanged);
    for (const option of group.options) {
      const node = document.createElement("option");
      node.value = option.corrected;
      node.textContent = option.corrected;
      select.append(node);
    }
    const field = document.createElement("textarea");
    field.rows = 3;
    field.setAttribute("aria-label", "Итоговый вариант");
    field.value = state.edits.get(key)?.text ?? group.original;
    select.onchange = () => {
      field.value = select.value || group.original;
      field.dispatchEvent(new Event("input"));
    };
    field.oninput = () => {
      if (field.value === group.original) state.edits.delete(key);
      else state.edits.set(key, { start, end: start + group.original.length, text: field.value });
      const selectionStart = field.selectionStart;
      renderReview();
      const replacement = byId("review-list").querySelectorAll("textarea")[state.groups.filter(g => g.matches.length).indexOf(group)];
      replacement.focus();
      replacement.setSelectionRange(selectionStart, selectionStart);
    };
    card.append(select, field);
    list.append(card);
    heading.onclick = () => { state.active = group; state.scroll = true; renderReview(); };
    card.addEventListener("focusin", () => {
      if (state.active !== group) { state.active = group; state.scroll = true; }
    });
  }
}

byId("review-transcript").addEventListener("click", async () => {
  if (dirtyTranscript && !window.confirm("Есть несохранённые изменения. Проверить сохранённый текст?")) return;
  try {
    notice("Проверка транскрипции…");
    const result = await api("meetings/" + selected + "/review", { method: "POST" });
    const groups = [];
    for (const item of result.suggestions) {
      let group = groups.find(entry => entry.original === item.original);
      if (!group) {
        group = { original: item.original, options: [], matches: [], index: 0 };
        let pos = 0;
        while ((pos = result.original.indexOf(item.original, pos)) !== -1) {
          group.matches.push(pos);
          pos += 1;
        }
        groups.push(group);
      }
      if (!group.options.some(option => option.corrected === item.corrected)) group.options.push(item);
    }
    reviewState = { original: result.original, groups, edits: new Map(),
      active: groups.find(group => group.matches.length), scroll: true };
    renderReview();
    if (!groups.length) byId("review-message").textContent = "Замечаний не найдено.";
    byId("review-dialog").showModal();
    notice();
  } catch (error) { report(error); }
});
byId("review-close").onclick = () => byId("review-dialog").close();
byId("review-save").onclick = async () => {
  let text = reviewState.original;
  const edits = [...reviewState.edits.values()].sort((a, b) => b.start - a.start);
  for (const edit of edits) text = text.slice(0, edit.start) + edit.text + text.slice(edit.end);
  try {
    byId("review-save").disabled = true;
    await saveTranscript(text, reviewState.original);
    byId("review-dialog").close();
  } catch (error) { byId("review-message").textContent = error.message; }
  finally { byId("review-save").disabled = false; }
};
