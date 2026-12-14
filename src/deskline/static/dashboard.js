// Deskline dashboard. Plain JavaScript, no dependencies.
// Security: every piece of text from the server goes into the page with textContent,
// never innerHTML, because task results and step notes can contain words from web pages.
"use strict";

const $ = (id) => document.getElementById(id);
const ACTIVE = new Set(["queued", "running", "waiting"]);
const STATUS_WORDS = {
  queued: "Queued",
  running: "Working",
  waiting: "Needs your OK",
  done: "Done",
  failed: "Failed",
  cancelled: "Stopped",
};

const RISK_WORDS = {
  change: "Changes something · needs your OK",
  send: "Sends or commits to something · needs your OK",
  read: "Needs your OK",
};

const APP_NAMES = { browser: "Browser", files: "Files", terminal: "Terminal" };

const state = {
  apps: ["browser"], // apps the owner enabled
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
  endCallSession();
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
      await startDashboard(await (await fetch("/api/me")).json());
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
  const running =
    tasks.find((t) => t.status === "waiting") ||
    tasks.find((t) => t.status === "running") ||
    tasks.find((t) => t.status === "queued");

  const status = $("agent-status");
  status.textContent = running ? `${STATUS_WORDS[running.status]} · task ${running.id}` : "Idle";
  status.classList.toggle("working", Boolean(running) && running.status !== "waiting");
  status.classList.toggle("waiting", Boolean(running) && running.status === "waiting");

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
  const apps = (task.apps || []).map((a) => APP_NAMES[a] || a).join(", ");
  $("task-meta").textContent =
    `Task ${task.id} · ${word} · ${steps} step${steps === 1 ? "" : "s"} · ${apps} · ${clock(task.created_at)}`;
  $("task-title").textContent = task.description;

  const result = $("task-result");
  result.textContent = task.result;
  result.hidden = !task.result;

  const box = $("approval");
  const approval = task.approval;
  box.hidden = !approval;
  if (approval) {
    const login = approval.action === "ask_owner_to_log_in";
    $("approval-risk").textContent = login
      ? "Needs you to log in · use Take over below the screen"
      : RISK_WORDS[approval.risk] || RISK_WORDS.read;
    $("approve").textContent = login ? "I've logged in" : "Approve";
    $("decline").textContent = login ? "Skip" : "Decline";
    $("approval-summary").textContent = approval.summary;
    if (box.dataset.approvalId !== String(approval.id)) {
      box.dataset.approvalId = String(approval.id);
      $("approval-error").textContent = "";
      for (const id of ["approve", "decline"]) $(id).disabled = false;
    }
  } else {
    delete box.dataset.approvalId;
  }

  const stop = $("stop");
  stop.hidden = !ACTIVE.has(task.status);
  stop.disabled = false;
  stop.textContent = "Stop task";
  stop.dataset.taskId = String(task.id);

  // Live updates re-render this card; keep a pending "click again" for the same task.
  const remove = $("delete");
  remove.hidden = ACTIVE.has(task.status);
  if (remove.dataset.taskId !== String(task.id)) {
    remove.dataset.taskId = String(task.id);
    remove.disabled = false;
    remove.textContent = "Delete task";
    delete remove.dataset.confirm;
  }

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

// Two clicks: the first asks to confirm, the second deletes.
$("delete").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (!button.dataset.confirm) {
    button.dataset.confirm = "1";
    button.textContent = "Delete for good? Click again";
    return;
  }
  button.disabled = true;
  button.textContent = "Deleting…";
  const res = await api(`/api/tasks/${button.dataset.taskId}`, { method: "DELETE" });
  delete button.dataset.taskId; // render it afresh next time
  if (res.ok) {
    state.selected = null;
    state.follow = true;
  }
  await refreshTasks();
});

async function decideApproval(approve) {
  const box = $("approval");
  const id = box.dataset.approvalId;
  if (!id) return;
  for (const button of ["approve", "decline"]) $(button).disabled = true;
  $("approval-error").textContent = "";
  try {
    const res = await api(`/api/approvals/${id}`, { method: "POST", body: { approve } });
    if (res.status === 409) $("approval-error").textContent = "This was already answered.";
    else if (!res.ok) throw new Error(String(res.status));
  } catch {
    $("approval-error").textContent = "Couldn't send your answer. Try again.";
    for (const button of ["approve", "decline"]) $(button).disabled = false;
    return;
  }
  await refreshTasks();
}

$("approve").addEventListener("click", () => decideApproval(true));
$("decline").addEventListener("click", () => decideApproval(false));

$("new-task").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  const input = $("task-input");
  const description = input.value.trim();
  if (!description) return;
  button.disabled = true;
  $("task-error").textContent = "";
  try {
    const apps = [...document.querySelectorAll("#app-options input:checked")].map((i) => i.value);
    const res = await api("/api/tasks", {
      method: "POST",
      body: { description, apps: apps.length ? apps : ["browser"] },
    });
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

// --- calling from the browser (Twilio Voice SDK) ---
// The SDK is served from this server and only loaded when the first call starts.
// Its ring and hang-up sounds come from sdk.twilio.com, which the page's policy allows.

const call = { sdk: null, device: null, active: null, timer: null, startedAt: 0, attempt: 0 };
const TOKEN_ERRORS = new Set([20101, 20104, 31204, 31205]); // bad or expired access token

function loadVoiceSdk() {
  if (!call.sdk) {
    call.sdk = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "/static/twilio-voice.min.js";
      script.onload = () =>
        window.Twilio && window.Twilio.Device ? resolve(window.Twilio) : reject(new Error("no SDK"));
      script.onerror = () => reject(new Error("no SDK"));
      document.head.append(script);
    }).catch((error) => {
      call.sdk = null; // try again on the next click
      throw error;
    });
  }
  return call.sdk;
}

async function voiceToken() {
  const res = await api("/api/voice-token", { method: "POST" });
  if (!res.ok) throw new Error(`token ${res.status}`);
  return (await res.json()).token;
}

async function voiceDevice() {
  if (call.device) return call.device;
  const Twilio = await loadVoiceSdk();
  const device = new Twilio.Device(await voiceToken(), { closeProtection: true, logLevel: "error" });
  device.on("tokenWillExpire", async () => {
    try {
      device.updateToken(await voiceToken());
    } catch {
      // the next call fetches a fresh device and token
    }
  });
  device.on("error", (error) => {
    if (!call.active) callError(error);
    if (TOKEN_ERRORS.has(error && error.code) && call.device === device) {
      // The SDK leaves the pending call waiting forever here, so give up on it ourselves.
      // The next press starts over with a fresh token.
      call.attempt += 1;
      device.destroy();
      call.device = null;
      if (!call.active) callEnded();
    }
  });
  call.device = device;
  return device;
}

function callError(error) {
  const code = error && error.code;
  // A failed call can report several errors; keep the first one that says what went wrong.
  if (!code && $("call-error").textContent) return;
  const name = error && (error.name || (error.originalError && error.originalError.name));
  let text = "Couldn't connect the call. Try again.";
  if (code === 31401 || code === 31208 || name === "NotAllowedError") {
    text = "Allow microphone access for this page, then call again.";
  } else if (code === 31402 || name === "NotFoundError") {
    text = "No microphone found on this device.";
  } else if (TOKEN_ERRORS.has(code)) {
    text = "The call key was refused. Check the Twilio API key settings.";
  } else if (code) {
    text = `Couldn't connect the call (Twilio error ${code}).`;
  }
  $("call-error").textContent = text;
}

function setCallUi(phase) {
  const button = $("call-button");
  const mute = $("mute");
  button.classList.toggle("hangup", phase === "connecting" || phase === "talking");
  button.classList.toggle("busy", phase === "loading");
  button.disabled = phase === "loading";
  button.textContent = { idle: "Call", loading: "…", connecting: "Cancel", talking: "Hang up" }[phase];
  mute.hidden = phase !== "talking";
  if (phase !== "talking") {
    mute.setAttribute("aria-pressed", "false");
    mute.textContent = "Mute";
  }
  clearInterval(call.timer);
  if (phase === "talking") {
    call.startedAt = Date.now();
    const tick = () => {
      const seconds = Math.floor((Date.now() - call.startedAt) / 1000);
      const mm = String(Math.floor(seconds / 60));
      const ss = String(seconds % 60).padStart(2, "0");
      $("call-status").textContent = `On the call · ${mm}:${ss}`;
    };
    tick();
    call.timer = setInterval(tick, 1000);
  } else {
    $("call-status").textContent = {
      idle: "Uses this device's microphone. No phone needed.",
      loading: "Getting ready…",
      connecting: "Connecting…",
    }[phase];
  }
}

function callEnded() {
  call.active = null;
  setCallUi("idle");
}

function endCallSession() {
  call.attempt += 1;
  if (call.active) call.active.disconnect();
  if (call.device) call.device.destroy();
  call.active = null;
  call.device = null;
  clearInterval(call.timer);
}

$("call-button").addEventListener("click", async () => {
  if (call.active) {
    call.active.disconnect();
    return;
  }
  $("call-error").textContent = "";
  setCallUi("loading");
  const attempt = ++call.attempt;
  try {
    const device = await voiceDevice();
    const active = await device.connect();
    if (attempt !== call.attempt) {
      active.disconnect(); // given up on while it was connecting
      return;
    }
    call.active = active;
    setCallUi("connecting");
    active.on("accept", () => setCallUi("talking"));
    active.on("disconnect", callEnded);
    active.on("cancel", callEnded);
    active.on("reject", callEnded);
    active.on("error", (error) => {
      callError(error);
      callEnded();
    });
  } catch (error) {
    if (attempt !== call.attempt) return;
    callError(error);
    callEnded();
  }
});

$("mute").addEventListener("click", () => {
  if (!call.active) return;
  const muted = !call.active.isMuted();
  call.active.mute(muted);
  $("mute").setAttribute("aria-pressed", String(muted));
  $("mute").textContent = muted ? "Unmute" : "Mute";
});

function setUpCalling(me) {
  const card = $("call");
  card.hidden = false;
  $("call-name").textContent = me.agent_name;
  if (!me.calling) {
    $("call-button").hidden = true;
    $("call-status").textContent =
      "Calling from the browser isn't set up. Add the Twilio API key and TwiML App to .env (see the README).";
  } else if (!window.isSecureContext) {
    $("call-button").hidden = true;
    $("call-status").textContent = "Calling needs HTTPS. Open this page through your tunnel address.";
  } else {
    $("call-button").hidden = false;
    setCallUi(call.active ? "talking" : "idle");
  }
}

// --- live screen ---

async function loadFrame() {
  if (state.frameLoading) return;
  state.frameLoading = true;
  try {
    while (state.framePending !== null) {
      const seq = state.framePending;
      state.framePending = null;
      if (takeover.yours) continue; // take-over shows its own, fresher pictures
      const res = await api(`/api/frame.jpg?seq=${seq}`);
      if (res.status !== 200) continue;
      showFrame(await res.blob());
    }
  } finally {
    state.frameLoading = false;
  }
}

function showFrame(blob) {
  const url = URL.createObjectURL(blob);
  const img = $("frame");
  img.src = url;
  img.hidden = false;
  $("screen-empty").hidden = true;
  if (state.frameUrl) URL.revokeObjectURL(state.frameUrl);
  state.frameUrl = url;
}

function requestFrame(seq) {
  state.framePending = seq;
  loadFrame();
}

setInterval(() => {
  $("live-badge").hidden = Date.now() - state.lastFrameAt > 3000;
}, 1000);

// --- live events ---

// --- apps and files ---

function setUpApps(me) {
  state.apps = me.apps || ["browser"];
  const options = $("app-options");
  options.replaceChildren();
  for (const app of state.apps) {
    const label = el("label");
    const box = el("input");
    box.type = "checkbox";
    box.value = app;
    box.checked = app === "browser";
    label.append(box, document.createTextNode(APP_NAMES[app] || app));
    options.append(label);
  }
  $("app-picker").hidden = state.apps.length < 2;
  $("files").hidden = !state.apps.includes("files");
  $("terminal").hidden = !state.apps.includes("terminal");
}

function size(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

async function showFolder(folder) {
  const list = $(folder);
  const res = await api(`/api/files?path=${encodeURIComponent(folder)}`);
  if (!res.ok) throw new Error(String(res.status));
  const files = (await res.json()).entries.filter((e) => e.type === "file");
  list.replaceChildren();
  for (const file of files) {
    const path = `${folder}/${file.name}`;
    const link = el("a", "", file.name);
    link.href = `/api/files/download?path=${encodeURIComponent(path)}`;
    link.setAttribute("download", file.name);
    const remove = el("button", "remove", "Remove");
    remove.type = "button";
    remove.title = `Move ${file.name} to the trash`;
    remove.addEventListener("click", async () => {
      remove.disabled = true;
      await api(`/api/files?path=${encodeURIComponent(path)}`, { method: "DELETE" });
      await refreshFiles();
    });
    const item = el("li");
    item.append(link, el("span", "size", size(file.size)), remove);
    list.append(item);
  }
  $(`${folder}-empty`).hidden = files.length > 0;
}

async function refreshFiles() {
  if (!state.apps.includes("files")) return;
  $("files-error").textContent = "";
  try {
    await Promise.all([showFolder("to-phone"), showFolder("from-phone")]);
  } catch {
    $("files-error").textContent = "Couldn't load the files.";
  }
}

$("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("upload-input");
  const file = input.files[0];
  if (!file) return;
  const button = event.submitter;
  const status = $("upload-status");
  button.disabled = true;
  status.textContent = `Uploading ${file.name}…`;
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/files/upload", {
      method: "POST",
      body: form,
      credentials: "same-origin",
    });
    if (res.status === 413) throw new Error("That file is larger than the upload limit.");
    if (!res.ok) throw new Error("The upload failed. Try again.");
    status.textContent = `Uploaded ${file.name}.`;
    input.value = "";
    await refreshFiles();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

// --- browser take-over and logins ---

const takeover = { yours: false, timer: null };

function setScreenControl(yours) {
  takeover.yours = yours;
  $("screen-take").hidden = yours;
  $("screen-controls").hidden = !yours;
  $("frame").classList.toggle("clickable", yours);
  clearTimeout(takeover.timer);
  if (yours) pollScreen();
}

async function pollScreen() {
  clearTimeout(takeover.timer);
  if (!takeover.yours) return;
  try {
    const res = await api("/api/screen/now.jpg");
    if (res.status === 200) showFrame(await res.blob());
  } catch {
    // the next poll tries again
  }
  takeover.timer = setTimeout(pollScreen, 700);
}

async function screenAct(body) {
  $("screen-error").textContent = "";
  const res = await api("/api/screen/act", { method: "POST", body });
  if (res.status === 409) {
    setScreenControl(false);
    throw new Error("The agent has the browser again (you were idle). Take over again.");
  }
  if (!res.ok) throw new Error("That didn't work in the browser.");
  const data = await res.json();
  $("screen-url").value = data.url || "";
  pollScreen();
}

function screenError(error) {
  $("screen-error").textContent = error.message;
}

$("screen-take-open").addEventListener("click", () => {
  $("screen-take-form").hidden = false;
  $("screen-password").focus();
});

$("screen-take-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("screen-error").textContent = "";
  const input = $("screen-password");
  const res = await api("/api/screen/take", { method: "POST", body: { password: input.value } });
  input.value = "";
  if (res.status === 401) return screenError(new Error("Wrong password."));
  if (res.status === 429) return screenError(new Error("Too many wrong passwords. Try later."));
  if (!res.ok) return screenError(new Error("Couldn't take over the browser."));
  const data = await res.json();
  $("screen-url").value = data.url || "";
  $("screen-take-form").hidden = true;
  setScreenControl(true);
});

$("frame").addEventListener("click", (event) => {
  if (!takeover.yours) return;
  const img = event.currentTarget;
  const box = img.getBoundingClientRect();
  // The picture is scaled to fit (object-fit: contain): find where it actually is.
  const scale = Math.min(box.width / img.naturalWidth, box.height / img.naturalHeight);
  const width = img.naturalWidth * scale;
  const height = img.naturalHeight * scale;
  const x = (event.clientX - box.left - (box.width - width) / 2) / width;
  const y = (event.clientY - box.top - (box.height - height) / 2) / height;
  if (x < 0 || x > 1 || y < 0 || y > 1) return;
  screenAct({ op: "click", x, y }).catch(screenError);
});

$("screen-type-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("screen-text");
  try {
    await screenAct({ op: "type", text: input.value });
    input.value = "";
  } catch (error) {
    screenError(error);
  }
});

$("screen-go-form").addEventListener("submit", (event) => {
  event.preventDefault();
  screenAct({ op: "goto", url: $("screen-url").value }).catch(screenError);
});

for (const button of document.querySelectorAll("#screen-controls [data-key]")) {
  button.addEventListener("click", () => {
    screenAct({ op: "key", key: button.dataset.key }).catch(screenError);
  });
}
for (const button of document.querySelectorAll("#screen-controls [data-scroll]")) {
  button.addEventListener("click", () => {
    screenAct({ op: "scroll", dy: Number(button.dataset.scroll) }).catch(screenError);
  });
}
$("screen-back").addEventListener("click", () => screenAct({ op: "back" }).catch(screenError));

$("screen-give").addEventListener("click", async () => {
  await api("/api/screen/give", { method: "POST", body: {} });
  setScreenControl(false);
  refreshLogins();
});

async function refreshLogins() {
  if (!state.apps.includes("browser")) return;
  const res = await api("/api/logins");
  if (!res.ok) return;
  const hosts = (await res.json()).hosts || [];
  const list = $("logins");
  list.replaceChildren();
  for (const host of hosts) {
    const forget = el("button", "remove", "Forget");
    forget.type = "button";
    forget.title = `Log out of ${host} and forget it`;
    forget.addEventListener("click", async () => {
      forget.disabled = true;
      await api(`/api/logins?host=${encodeURIComponent(host)}`, { method: "DELETE" });
      refreshLogins();
    });
    const item = el("li");
    item.append(el("span", "host", host), forget);
    list.append(item);
  }
  $("logins-empty").hidden = hosts.length > 0;
}

async function setUpScreen() {
  if (!state.apps.includes("browser")) return;
  $("screen-tools").hidden = false;
  $("logins-card").hidden = false;
  const res = await api("/api/screen");
  if (res.ok) setScreenControl(Boolean((await res.json()).yours));
  refreshLogins();
}

// --- terminal and take-over ---

const term = { open: false, yours: false, timer: null };

function showTerminal(data) {
  const screen = $("term-screen");
  const atBottom = screen.scrollTop + screen.clientHeight >= screen.scrollHeight - 4;
  screen.textContent = data.screen || "";
  if (atBottom) screen.scrollTop = screen.scrollHeight;
  term.yours = Boolean(data.yours);
  $("term-who").textContent = term.yours ? "You" : "Agent";
  $("term-who").classList.toggle("live", term.yours);
  $("take-form").hidden = term.yours;
  $("term-controls").hidden = !term.yours;
}

async function terminalCall(path, body) {
  $("term-error").textContent = "";
  const res = await api(path, body === undefined ? {} : { method: "POST", body });
  if (res.status === 409) {
    term.yours = false;
    throw new Error("The agent has the terminal again (you were idle). Take over again.");
  }
  if (res.status === 429) throw new Error("Too many wrong passwords. Try again later.");
  if (res.status === 401) throw new Error("Wrong password.");
  if (!res.ok) throw new Error("The terminal didn't answer.");
  const data = await res.json();
  showTerminal(data);
  return data;
}

async function pollTerminal() {
  clearTimeout(term.timer);
  if (!term.open) return;
  try {
    await terminalCall("/api/terminal");
  } catch (error) {
    $("term-error").textContent = error.message;
  }
  term.timer = setTimeout(pollTerminal, term.yours ? 800 : 2000);
}

$("term-toggle").addEventListener("click", () => {
  term.open = !term.open;
  $("term-body").hidden = !term.open;
  $("term-toggle").textContent = term.open ? "Hide" : "Show";
  $("term-toggle").setAttribute("aria-expanded", String(term.open));
  pollTerminal();
});

$("take-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("take-password");
  try {
    await terminalCall("/api/terminal/take", { password: input.value });
    input.value = "";
    $("term-line").focus();
  } catch (error) {
    $("term-error").textContent = error.message;
  }
  pollTerminal();
});

$("type-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("term-line");
  try {
    await terminalCall("/api/terminal/type", { text: input.value, enter: true });
    input.value = "";
  } catch (error) {
    $("term-error").textContent = error.message;
  }
});

for (const button of document.querySelectorAll("#term-controls [data-key]")) {
  button.addEventListener("click", async () => {
    const input = $("term-line");
    try {
      if (input.value) {
        // Type what's in the box first, so Tab completes it and Enter runs it.
        await terminalCall("/api/terminal/type", { text: input.value, enter: false });
        input.value = "";
      }
      await terminalCall("/api/terminal/key", { key: button.dataset.key });
    } catch (error) {
      $("term-error").textContent = error.message;
    }
  });
}

$("hand-back").addEventListener("click", async () => {
  try {
    await terminalCall("/api/terminal/give", {});
  } catch (error) {
    $("term-error").textContent = error.message;
  }
});

const filesChanged = debounce(() => refreshFiles().catch(() => {}), 500);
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
    } else if (event.type === "task" || event.type === "approval") {
      tasksChanged();
      filesChanged();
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

async function startDashboard(me) {
  show("view-dash");
  setUpCalling(me);
  setUpApps(me);
  await refreshTasks();
  refreshFiles();
  setUpScreen();
  connectEvents();
  requestFrame(0); // the last screen, if there is one
}

async function boot() {
  try {
    const me = await (await fetch("/api/me")).json();
    $("agent-name").textContent = me.agent_name;
    document.title = me.agent_name;
    if (!me.enabled) show("view-off");
    else if (me.logged_in) await startDashboard(me);
    else show("view-login");
  } catch {
    $("view-loading").querySelector("p").textContent = "Couldn't reach Deskline. Retrying…";
    setTimeout(boot, 3000);
  }
}

boot();
