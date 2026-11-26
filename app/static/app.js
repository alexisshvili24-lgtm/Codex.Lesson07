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
  page = next;
  selected = id;
  navigation++;
  notice();
  for (const name of pages) byId(name).hidden = name !== page;
  syncNavigation();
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

async function refreshMeeting(id) {
  const request = ++meetingRequest;
  const meeting = await api("meetings/" + id);
  if (selected !== id || request !== meetingRequest) return;
  byId("meeting-title").textContent = meeting.title;
  const status = byId("meeting-status");
  const label = meeting.error ? "Ошибка · " + meeting.error : statusLabels[meeting.status];
  if (status.textContent !== label) status.textContent = label;
  status.classList.toggle("error", meeting.status === "error");
  byId("summary-panel").hidden = !meeting.summary;
  byId("transcript-panel").hidden = meeting.transcript === null;
  byId("transcript-download").hidden = meeting.status !== "ready";
  if (byId("transcript").textContent !== meeting.transcript) {
    byId("transcript").textContent = meeting.transcript || "";
  }
  if (meeting.summary && byId("summary").dataset.rendered !== id) {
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
    byId("summary").dataset.rendered = id;
  }
  byId("summary-download").href = "/api/meetings/" + id + "/export/md";
  byId("transcript-download").href = "/api/meetings/" + id + "/export/txt";
  return meeting.status;
}

let activeMeeting = false;
async function openMeeting(id, title = "Новая встреча") {
  show("meeting", id);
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

async function upload(event) {
  const input = event.currentTarget;
  const file = input.files[0];
  if (!file || uploading) return;
  const format = file.name.split(".").pop()?.toLowerCase();
  const origin = navigation;
  uploading = input.disabled = true;
  notice("Загрузка видео…");
  try {
    if (!["mp4", "webm"].includes(format)) throw new Error("Выберите файл MP4 или WebM.");
    const result = await api("meetings?format=" + format, {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
    });
    if (navigation === origin) await openMeeting(result.id);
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
    byId("key-status").textContent = values.has_api_key
      ? "Ключ сохранён. Заполните поле, чтобы заменить его." : "Ключ ещё не указан.";
  }
}

async function openForm(name) {
  show(name);
  const origin = navigation;
  const form = byId(name).querySelector("form");
  form.hidden = true;
  const values = await api(name);
  if (navigation !== origin) return;
  fillForm(name, form, values);
  form.hidden = false;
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
byId("new-meeting").addEventListener("click", () => { show("meetings"); byId("video").focus(); });
byId("video").addEventListener("change", (event) => upload(event).catch(report));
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
