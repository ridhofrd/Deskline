// Deskline dashboard. Plain JavaScript, no dependencies.
// Security: every piece of text from the server goes into the page with textContent,
// never innerHTML, because task results and step notes can contain words from web pages.
"use strict";

const $ = (id) => document.getElementById(id);
const ACTIVE = new Set(["queued", "running"]);
const STATUS_WORDS = {
  queued: "Waiting",
  running: "Working",
  done: "Done",
  failed: "Failed",
  cancelled: "Stopped",
};

const state = {
  selected: null, // task id shown in the main card
  follow: true, // jump to the running task automatically
  events: null,
  frameUrl: null,
  frameLoading: false,
  framePending: null,
  lastFrameAt: 0,
};

function show(view) {
  for (const id of ["view-loading", "view-off", "view-login", "view-dash"]) {
    $(id).hidden = id !== view;
  }
}

async function api(path, options = {}) {
  const init = { credentials: "same-origin", ...options };
  if (options.body !== undefined) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(options.body);
  }
  const res = await fetch(path, init);
  if (res.status === 401 && path !== "/api/login") {
    signedOut();
    throw new Error("signed out");
  }
  return res;
}

function clock(unixSeconds) {
  return new Date(unixSeconds * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function debounce(fn, ms) {
  let timer = null;
  return () => {
    clearTimeout(timer);
    timer = setTimeout(fn, ms);
  };
}

// --- sign in / out ---

function signedOut() {
  if (state.events) state.events.close();
  state.events = null;
  $("password").value = "";
  show("view-login");
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  $("login-error").textContent = "";
  try {
    const res = await api("/api/login", { method: "POST", body: { password: $("password").value } });
    if (res.ok) {
      $("password").value = "";
      await startDashboard();
    } else if (res.status === 429) {
      $("login-error").textContent = "Too many attempts. Try again in a few minutes.";
    } else {
      $("login-error").textContent = "Wrong password.";
    }
  } catch {
    $("login-error").textContent = "Couldn't reach Deskline.";
  } finally {
    button.disabled = false;
  }
});

$("logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  signedOut();
});

// --- tasks ---

async function refreshTasks() {
  const tasks = await (await api("/api/tasks")).json();
  const running = tasks.find((t) => t.status === "running") || tasks.find((t) => t.status === "queued");

  const status = $("agent-status");
  status.textContent = running ? `${STATUS_WORDS[running.status]} · task ${running.id}` : "Idle";
  status.classList.toggle("working", Boolean(running));

  if (state.follow && running) state.selected = running.id;
  if (state.selected === null && tasks.length) state.selected = tasks[0].id;

  const list = $("tasks");
  list.replaceChildren();
  for (const task of tasks) {
    const button = el("button");
    button.type = "button";
    button.setAttribute("aria-current", String(task.id === state.selected));
    button.append(
      el("span", `dot s-${task.status}`),
      el("span", "desc", task.description),
      el("span", "when", clock(task.created_at)),
    );
    button.title = `${STATUS_WORDS[task.status] || task.status}: ${task.description}`;
    button.addEventListener("click", () => {
      state.selected = task.id;
      state.follow = ACTIVE.has(task.status);
      refreshTasks();
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
    const item = el("li");
    item.append(button);
    list.append(item);
  }
  $("no-tasks").hidden = tasks.length > 0;
  await refreshSelected();
}

async function refreshSelected() {
  const card = $("current");
  if (state.selected === null) {
    card.hidden = true;
    return;
  }
  const res = await api(`/api/tasks/${state.selected}`);
  if (!res.ok) {
    card.hidden = true;
    return;
  }
  const task = await res.json();
  card.hidden = false;

  const word = STATUS_WORDS[task.status] || task.status;
  const steps = task.steps.length;
  $("task-meta").textContent =
    `Task ${task.id} · ${word} · ${steps} step${steps === 1 ? "" : "s"} · ${clock(task.created_at)}`;
  $("task-title").textContent = task.description;

  const result = $("task-result");
  result.textContent = task.result;
  result.hidden = !task.result;

  const stop = $("stop");
  stop.hidden = !ACTIVE.has(task.status);
  stop.disabled = false;
  stop.textContent = "Stop task";
  stop.dataset.taskId = String(task.id);

  const list = $("steps");
  list.replaceChildren();
  for (const step of [...task.steps].reverse()) {
    const item = el("li");
    item.append(el("time", "", clock(step.at)), el("span", "", step.note));
    list.append(item);
  }
}

$("stop").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = "Stopping…";
  try {
    await api(`/api/tasks/${button.dataset.taskId}/stop`, { method: "POST" });
  } finally {
    await refreshTasks();
  }
});

$("new-task").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  const input = $("task-input");
  const description = input.value.trim();
  if (!description) return;
  button.disabled = true;
  $("task-error").textContent = "";
  try {
    const res = await api("/api/tasks", { method: "POST", body: { description } });
    if (!res.ok) throw new Error(String(res.status));
    const task = await res.json();
    input.value = "";
    state.selected = task.id;
    state.follow = true;
    await refreshTasks();
  } catch {
    $("task-error").textContent = "Couldn't send the task. Try again.";
  } finally {
    button.disabled = false;
  }
});

// --- live screen ---

async function loadFrame() {
  if (state.frameLoading) return;
  state.frameLoading = true;
  try {
    while (state.framePending !== null) {
      const seq = state.framePending;
      state.framePending = null;
      const res = await api(`/api/frame.jpg?seq=${seq}`);
      if (res.status !== 200) continue;
      const url = URL.createObjectURL(await res.blob());
      const img = $("frame");
      img.src = url;
      img.hidden = false;
      $("screen-empty").hidden = true;
      if (state.frameUrl) URL.revokeObjectURL(state.frameUrl);
      state.frameUrl = url;
    }
  } finally {
    state.frameLoading = false;
  }
}

function requestFrame(seq) {
  state.framePending = seq;
  loadFrame();
}

setInterval(() => {
  $("live-badge").hidden = Date.now() - state.lastFrameAt > 3000;
}, 1000);

// --- live events ---

const tasksChanged = debounce(() => refreshTasks().catch(() => {}), 250);
const stepAdded = debounce(() => refreshSelected().catch(() => {}), 150);

function connectEvents() {
  if (state.events) state.events.close();
  const source = new EventSource("/api/events");
  source.onmessage = (message) => {
    const event = JSON.parse(message.data);
    if (event.type === "frame") {
      state.lastFrameAt = Date.now();
      requestFrame(event.seq);
    } else if (event.type === "task") {
      tasksChanged();
    } else if (event.type === "step" && event.task_id === state.selected) {
      stepAdded();
    }
  };
  source.onerror = async () => {
    // EventSource reconnects by itself; only stop if the session has ended.
    const me = await fetch("/api/me").then((r) => r.json()).catch(() => null);
    if (me && !me.logged_in) signedOut();
  };
  state.events = source;
}

// --- start ---

async function startDashboard() {
  show("view-dash");
  await refreshTasks();
  connectEvents();
  requestFrame(0); // the last screen, if there is one
}

async function boot() {
  try {
    const me = await (await fetch("/api/me")).json();
    $("agent-name").textContent = me.agent_name;
    document.title = me.agent_name;
    if (!me.enabled) show("view-off");
    else if (me.logged_in) await startDashboard();
    else show("view-login");
  } catch {
    $("view-loading").querySelector("p").textContent = "Couldn't reach Deskline. Retrying…";
    setTimeout(boot, 3000);
  }
}

boot();
