(function () {
  const TITLES = {
    status: "Статус",
    mailboxes: "Ящики",
    archives: "Архивы",
    logs: "Журнал",
    llm: "LLM-аналитика",
    settings: "Настройки",
  };

  const CAT_LABELS = {
    all: "Все категории",
    error: "Ошибка",
    warning: "Предупреждение",
    report: "Штатный отчёт",
    junk: "Мусор",
    unknown: "Не определено",
  };

  const state = {
    route: "status",
    status: null,
    metrics: null,
    authRequired: true,
    liveLogs: [],
    wsConnected: false,
    wsPaused: false,
    logLevelFilter: "ALL",
    logSearch: "",
    logsFilter: { level: "", component: "", since: "", until: "", search: "", page: 0 },
    llmFilter: { category: "all", severity_min: 0, mailbox: "" },
  };

  function getToken() {
    return sessionStorage.getItem("pmail_admin_token") || "";
  }

  function getAuthUser() {
    return sessionStorage.getItem("pmail_admin_user") || "";
  }

  function setAuthSession(token, username) {
    if (token) sessionStorage.setItem("pmail_admin_token", token);
    else sessionStorage.removeItem("pmail_admin_token");
    if (username) sessionStorage.setItem("pmail_admin_user", username);
    else sessionStorage.removeItem("pmail_admin_user");
    updateAuthButton();
    // Reconnect WebSocket with the new (or empty) token so live logs
    // appear only after a successful login and stop after logout.
    if (window.__pmailSock) {
      try {
        window.__pmailSock.close();
      } catch (_) {}
      // Allow a new connection after close.
      window.__pmailSock.closed = false;
      window.__pmailSock.delay = 1000;
      window.__pmailSock.connect();
    }
  }

  function isLatin1Safe(str) {
    // HTTP header values must be ISO-8859-1. A stale token with Cyrillic
    // (stored before the server switched to ASCII-safe tokens) would make
    // fetch throw 'String contains non ISO-8859-1 code point' before the
    // request is even sent - detect it and force a clean re-login.
    return /^[\x00-\xFF]*$/.test(str);
  }

  function authHeaders(extra = {}) {
    const headers = Object.assign({}, extra);
    const tok = getToken();
    if (tok) {
      if (!isLatin1Safe(tok)) {
        // Drop the broken session and ask the user to log in again; the
        // request itself goes out without a token (server answers 401).
        setAuthSession("", "");
        openLoginModal();
        return headers;
      }
      headers["X-Admin-Token"] = tok;
    }
    return headers;
  }

  function updateAuthButton() {
    const btn = document.getElementById("btn-token-modal");
    if (!btn) return;
    const user = getAuthUser();
    btn.textContent = user ? `Выйти (${user})` : "Авторизация";
  }

  function toast(text, kind = "info") {
    const stack = document.getElementById("toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = text;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(bytes) {
    if (!bytes) return "0 Б";
    const u = ["Б", "КБ", "МБ", "ГБ"];
    let i = 0;
    let v = bytes;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${i === 0 ? v : v.toFixed(1)} ${u[i]}`;
  }

  function sevInfo(sev) {
    const n = Number(sev || 0);
    if (n >= 5) return { cls: "err", label: "5 - Критическая" };
    if (n === 4) return { cls: "orange", label: "4 - Высокая" };
    if (n === 3) return { cls: "warn", label: "3 - Средняя" };
    if (n >= 1) return { cls: "accent-text", label: `${n} - Низкая` };
    return { cls: "muted", label: "0 - Нет" };
  }

  async function api(url, opts = {}) {
    const headers = authHeaders(opts.headers || {});
    if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const res = await fetch(url, Object.assign({}, opts, { headers }));
    if (res.status === 401) {
      openLoginModal();
      throw new Error("Требуется авторизация");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    return data;
  }

  async function downloadWithToken(name) {
    const res = await fetch(`/api/archives/${encodeURIComponent(name)}`, { headers: authHeaders() });
    if (!res.ok) throw new Error("Не удалось скачать архив");
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function showModal(html, onBind) {
    const root = document.getElementById("modal-root");
    root.innerHTML = `<div class="modal">${html}</div>`;
    root.classList.remove("hidden");
    onBind(() => {
      root.classList.add("hidden");
      root.innerHTML = "";
    });
  }

  async function fetchHealth() {
    // /api/health is public: tells whether the login window should offer
    // DB users, the local config password, or no authorization at all.
    try {
      const res = await fetch("/api/health");
      return await res.json();
    } catch (_) {
      return { auth_mode: "none", auth_required: false, auth_enabled: true };
    }
  }

  async function openLoginModal(hint) {
    const modalEl = document.getElementById("login-modal");
    // Already visible (e.g. opened by a failed request) - do not re-render.
    if (!modalEl.classList.contains("hidden")) return;
    const errEl = document.getElementById("login-error");
    errEl.classList.add("hidden");
    const info = await fetchHealth();
    const mode = info.auth_mode;
    const hintEl = document.getElementById("login-hint");
    hintEl.textContent = hint || (
      info.auth_enabled === false
        ? "Авторизация отключена в настройках (webui.auth_enabled = false) - свободный доступ."
        : mode === "db"
          ? "Вход по учётным данным из БД (таблица «пользователи»): доступ у роли «Администратор» и у ролей с правом P_Mail_Server (users_roles_data, Status = 1)."
          : mode === "local"
            ? "БД недоступна - вход по логину и паролю из config (webui.admin_login / webui.admin_password)."
            : "Авторизация не настроена: пароль и БД не заданы - открытый доступ."
    );
    // Выбор пользователя доступен в обоих режимах (БД и локальный config).
    document.getElementById("login-user-row").hidden = false;
    document.getElementById("login-modal").classList.remove("hidden");
    setTimeout(() => document.getElementById("login-user").focus(), 0);
  }

  function closeLoginModal() {
    document.getElementById("login-modal").classList.add("hidden");
    document.getElementById("login-pass").value = "";
    document.getElementById("login-error").classList.add("hidden");
  }

  document.getElementById("btn-login-cancel").onclick = closeLoginModal;
  document.getElementById("login-modal").addEventListener("click", (e) => {
    if (e.target.id === "login-modal") closeLoginModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const modal = document.getElementById("login-modal");
      if (modal && !modal.classList.contains("hidden")) closeLoginModal();
    }
  });

  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-login-submit");
    const errEl = document.getElementById("login-error");
    btn.disabled = true;
    errEl.classList.add("hidden");
    try {
      const username = document.getElementById("login-user").value.trim();
      const password = document.getElementById("login-pass").value;
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.mode === "none") {
        setAuthSession("", "");
        toast(
          data.auth_disabled
            ? "Авторизация отключена в настройках - свободный доступ"
            : "Авторизация не настроена (пароль и БД не заданы) - открытый доступ",
          "info"
        );
      } else {
        setAuthSession(data.token, data.username || username);
        toast(`Вход выполнен: ${data.username || username} (${data.role || data.mode})`, "success");
      }
      closeLoginModal();
      refreshStatus();
      renderRoute();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  });

  function logout() {
    setAuthSession("", "");
    toast("Вы вышли из системы");
    refreshStatus();
    renderRoute();
  }

  function updatePowerButton() {
    const btn = document.getElementById("btn-global-power");
    if (!btn) return;
    const running = state.status && state.status.state === "RUNNING";
    const authenticated = !!getToken() || !state.authRequired;
    if (authenticated) {
      btn.disabled = false;
      btn.textContent = running ? "Остановить сервер" : "Запустить сервер";
      btn.className = running ? "btn btn-danger" : "btn btn-primary";
      btn.onclick = () => (running ? confirmStop() : startServer());
    } else {
      btn.disabled = false;
      btn.textContent = "Требуется авторизация";
      btn.className = "btn btn-ghost";
      btn.onclick = () => openLoginModal();
    }
  }

  async function refreshStatus() {
    try {
      // /api/status is public (read-only view of the main screen).
      // Control actions (start/stop) still require a token - unless the
      // authorization is switched off in the settings (webui.auth_enabled).
      const health = await fetchHealth();
      state.authRequired = !!health.auth_required;
      // Update the power button BEFORE /api/status: the login state must be
      // reflected even when the status request itself fails (e.g. 401) -
      // otherwise the "Требуется авторизация" button gets stuck forever.
      updatePowerButton();
      const statusData = await api("/api/status");
      state.status = statusData;
      // Telemetry is optional and public; a failure must not break the status.
      try {
        state.metrics = await api("/api/metrics");
      } catch (_) {
        state.metrics = null;
      }
      updatePowerButton();
      if (state.route === "status") renderStatus();
    } catch (_) {
      // Keep the power button in sync with the session even when the
      // status request fails.
      updatePowerButton();
    }
  }

  async function startServer() {
    try {
      await api("/api/server/start", { method: "POST" });
      toast("Серверы SMTP и POP3 запущены", "success");
      await refreshStatus();
    } catch (e) { toast(e.message, "error"); }
  }

  function confirmStop() {
    showModal(
      `<div class="panel-header"><h2>Остановка сервера</h2></div>
       <div class="panel-body">Остановить службы SMTP и POP3?</div>
       <div class="modal-footer">
         <button class="btn btn-ghost" id="m-cancel">Отмена</button>
         <button class="btn btn-danger" id="m-stop">Остановить</button>
       </div>`,
      (close) => {
        document.getElementById("m-cancel").onclick = close;
        document.getElementById("m-stop").onclick = async () => {
          close();
          try {
            await api("/api/server/stop", { method: "POST" });
            toast("Сервер остановлен");
            await refreshStatus();
          } catch (e) { toast(e.message, "error"); }
        };
      }
    );
  }

  function telemetryBar(label, percent, sub) {
    const v = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
    const cls = v >= 85 ? "err" : v >= 60 ? "warn" : "";
    return `
      <div class="telemetry-item">
        <div class="telemetry-head">
          <span>${esc(label)}</span>
          <span class="mono ${cls}">${v}%</span>
        </div>
        <div class="meter"><div class="meter-fill ${cls}" style="width:${v}%"></div></div>
        ${sub ? `<div class="stat-sub mono">${esc(sub)}</div>` : ""}
      </div>`;
  }

  function telemetryBody(m) {
    const mem = m.memory || {};
    const disk = m.disk || {};
    const proc = m.process || {};
    const swap = m.swap || {};
    const cores = m.cpu && m.cpu.cores ? m.cpu.cores + " ядер" : "";
    const perCore = m.cpu && Array.isArray(m.cpu.per_core)
      ? m.cpu.per_core.map((v, i) => i + ": " + Math.round(v) + "%").join(" - ")
      : "";
    const cpuSub = [cores, perCore].filter(Boolean).join(" - ");
    return `
      <div class="panel-body telemetry-grid">
        ${telemetryBar("Процессор", m.cpu ? m.cpu.percent : 0, cpuSub)}
        ${telemetryBar("Оперативная память", mem.percent, fmtBytes(mem.used || 0) + " из " + fmtBytes(mem.total || 0))}
        ${swap.total ? telemetryBar("Файл подкачки", swap.percent, fmtBytes(swap.used || 0) + " из " + fmtBytes(swap.total || 0)) : ""}
        ${disk.total ? telemetryBar("Диск (хранилище писем)", disk.percent, fmtBytes(disk.used || 0) + " занято - свободно " + fmtBytes(disk.free || 0)) : ""}
        <div class="telemetry-item">
          <div class="telemetry-head">
            <span>Процесс сервера</span>
            <span class="mono ok">${fmtBytes(proc.rss || 0)} RAM</span>
          </div>
          <div class="stat-sub">Потоков: ${proc.threads != null ? proc.threads : "-"} - консоль работает ${m.uptime != null ? m.uptime : 0} с</div>
        </div>
      </div>`;
  }

  function renderStatus() {
    const s = state.status;
    const m = state.metrics;
    const boxes = s ? s.storage.mailboxes : [];
    const totalLetters = boxes.reduce((a, b) => a + b.letters, 0);
    const totalBytes = boxes.reduce((a, b) => a + b.bytes, 0);
    const q = state.logSearch.trim().toLowerCase();
    const rows = state.liveLogs
      .filter((r) => {
        if (state.logLevelFilter !== "ALL" && r.level !== state.logLevelFilter) return false;
        if (q) {
          return (
            String(r.component).toLowerCase().includes(q) ||
            String(r.event).toLowerCase().includes(q) ||
            String(r.details).toLowerCase().includes(q)
          );
        }
        return true;
      })
      .slice()
      .reverse()
      .map(
        (r) => `<div class="log-row">
          <span class="muted tabular">${esc(r.ts)}</span>
          <span class="${r.level === "ERROR" ? "err" : r.level === "WARN" ? "warn" : "ok"}">${esc(r.level)}</span>
          <span class="accent-text">${esc(r.component)}</span>
          <span>${esc(r.event)}</span>
          <span class="muted">${esc(r.details)}</span>
        </div>`
      )
      .join("");

    document.getElementById("view-root").innerHTML = `
      <section class="panel">
        <div class="panel-header">
          <h2>Состояние служб</h2>
          <button class="btn btn-ghost" id="btn-refresh-st">Обновить</button>
        </div>
        <div class="stat-grid">
          <div class="stat-cell">
            <div class="stat-label">SMTP</div>
            <div class="stat-value ${s && s.smtp.running ? "ok" : "muted"}">${s && s.smtp.running ? "Работает" : "Остановлен"}</div>
            <div class="stat-sub mono">${s ? esc(s.smtp.host + ":" + s.smtp.port) : "-"}</div>
          </div>
          <div class="stat-cell">
            <div class="stat-label">POP3</div>
            <div class="stat-value ${s && s.pop3.running ? "ok" : "muted"}">${s && s.pop3.running ? "Работает" : "Остановлен"}</div>
            <div class="stat-sub mono">${s ? esc(s.pop3.host + ":" + s.pop3.port) : "-"}</div>
          </div>
          <div class="stat-cell">
            <div class="stat-label">Uptime</div>
            <div class="stat-value mono">${s ? s.uptime + " с" : "0 с"}</div>
            <div class="stat-sub">Ящиков: ${s ? s.mailboxes : 0}</div>
          </div>
          <div class="stat-cell">
            <div class="stat-label">Хранилище</div>
            <div class="stat-value mono">${totalLetters} писем</div>
            <div class="stat-sub mono">${fmtBytes(totalBytes)}</div>
          </div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Телеметрия системы</h2>
          <span class="muted">${m && m.available ? "обновляется каждые 5 с" : m ? "нет psutil" : "-"}</span>
        </div>
        ${m && m.available
          ? telemetryBody(m)
          : '<div class="panel-body muted">Телеметрия недоступна: установите psutil (pip install psutil) и перезапустите сервер.</div>'}
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Живая консоль логов - ${
            !getToken() && state.authRequired
              ? "требуется авторизация"
              : state.wsConnected
                ? "WebSocket подключён"
                : "переподключение"
          }</h2>
          <div class="toolbar">
            <select id="sel-ws-lvl">
              <option value="ALL">Все</option><option value="INFO">INFO</option><option value="WARN">WARN</option><option value="ERROR">ERROR</option>
            </select>
            <input id="inp-ws-search" type="text" placeholder="Фильтр..." value="${esc(state.logSearch)}" />
            <button type="button" class="btn btn-ghost" id="btn-ws-pause">${state.wsPaused ? "Продолжить" : "Пауза"}</button>
            <button type="button" class="btn btn-ghost" id="btn-ws-clear">Очистить</button>
          </div>
        </div>
        <div class="log-console">${
          rows ||
          (getToken() || !state.authRequired
            ? '<div class="panel-body muted">Ожидание событий...</div>'
            : '<div class="panel-body muted">Войдите, чтобы видеть живые логи и управлять сервером.</div>')
        }</div>
      </section>`;
    document.getElementById("btn-refresh-st").onclick = refreshStatus;
    const sel = document.getElementById("sel-ws-lvl");
    sel.value = state.logLevelFilter;
    sel.onchange = () => { state.logLevelFilter = sel.value; renderStatus(); };
    document.getElementById("inp-ws-search").oninput = (e) => { state.logSearch = e.target.value; renderStatus(); };
    document.getElementById("btn-ws-pause").onclick = () => { state.wsPaused = !state.wsPaused; renderStatus(); };
    document.getElementById("btn-ws-clear").onclick = () => { state.liveLogs = []; renderStatus(); };
  }
