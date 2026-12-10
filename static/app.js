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
      toast("Серверы SMTP, POP3 и IMAP запущены", "success");
      await refreshStatus();
    } catch (e) { toast(e.message, "error"); }
  }

  function confirmStop() {
    showModal(
      `<div class="panel-header"><h2>Остановка сервера</h2></div>
       <div class="panel-body">Остановить службы SMTP, POP3 и IMAP?</div>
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
            <div class="stat-label">IMAP</div>
            <div class="stat-value ${s && s.imap && s.imap.running ? "ok" : "muted"}">${s && s.imap && s.imap.running ? "Работает" : "Остановлен"}</div>
            <div class="stat-sub mono">${s && s.imap ? esc(s.imap.host + ":" + s.imap.port) : "-"}</div>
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

  async function renderMailboxes() {
    const data = await api("/api/mailboxes");
    const rows = data.mailboxes.map((b) => `
      <tr>
        <td class="mono">${esc(b.login)}</td>
        <td>${esc(b.func) || '<span class="muted">-</span>'}</td>
        <td>${esc(b.domain)}</td>
        <td class="${b.has_password ? "ok" : "warn"}">${b.has_password ? "Установлен" : "Без пароля"}</td>
        <td>${esc(b.description) || '<span class="muted">-</span>'}</td>
        <td class="right mono">${b.letters}</td>
        <td class="right mono">${fmtBytes(b.bytes)}</td>
        <td class="right">
          <button class="btn btn-ghost" data-msgs="${esc(b.login)}">Письма</button>
          <button class="btn btn-danger" data-del="${esc(b.login)}">Удалить</button>
        </td>
      </tr>`).join("");
    document.getElementById("view-root").innerHTML = `
      <section class="panel">
        <div class="panel-header"><h2>Добавить ящик</h2></div>
        <div class="panel-body">
          <form id="form-add-box" class="form-grid">
            <div class="field"><label>Имя ящика (логин)</label><input id="box-login" required placeholder="operator-01" /></div>
            <div class="field"><label>Функция</label><input id="box-func" placeholder="назначение ящика" /></div>
            <div class="field"><label>Домен</label><input id="box-domain" value="example.local" required /></div>
            <div class="field"><label>Пароль</label><input id="box-pass" type="password" /></div>
            <div class="field"><label>Описание</label><input id="box-desc" placeholder="свободное описание" /></div>
            <button type="submit" class="btn btn-primary">Добавить</button>
          </form>
          <div id="box-login-hint" class="muted" style="margin-top:8px;font-size:12px;">Допустимы: a-z, 0-9, точка, подчёркивание, дефис. Ящик также записывается в таблицу mail_server_mailboxes в БД (имя / функция / домен / пароль / описание).</div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Почтовые ящики (${data.mailboxes.length})</h2>
          <div class="toolbar">
            <button class="btn btn-ghost" id="btn-ensure-system" title="Зарегистрировать служебные ящики log / warnings / errors (конфиг + таблица в БД, описания через LLM)">Системные ящики (log / warnings / errors)</button>
            <button class="btn btn-ghost" id="btn-db-table" title="Просмотреть таблицу mail_server_mailboxes в БД">Таблица в БД</button>
            <button class="btn btn-ghost" id="btn-import-users" title="Заполнить таблицу mail_server_mailboxes из «пользователи» (по запросу)">Импорт из «пользователи»</button>
            <button class="btn btn-ghost" id="btn-sync-db" title="Загрузить ящики из таблицы mail_server_mailboxes внешней БД">Синхронизировать из БД</button>
          </div>
        </div>
        <div class="table-wrap"><table><thead><tr><th>Имя ящика</th><th>Функция</th><th>Домен</th><th>Пароль</th><th>Описание</th><th class="right">Писем</th><th class="right">Размер</th><th class="right">Действия</th></tr></thead><tbody>${rows || '<tr><td colspan="8" class="muted">Нет ящиков</td></tr>'}</tbody></table></div>
      </section>`;

    const loginInput = document.getElementById("box-login");
    const hint = document.getElementById("box-login-hint");
    loginInput.oninput = () => {
      const val = loginInput.value.trim().toLowerCase();
      if (!val) { hint.className = "muted"; hint.textContent = "Допустимы: a-z, 0-9, точка, подчёркивание, дефис"; return; }
      if (val === "." || val === ".." || !/^[a-z0-9._-]+$/.test(val)) {
        hint.className = "err";
        hint.textContent = "Недопустимые символы в логине (разрешены a-z 0-9 . _ -)";
      } else {
        hint.className = "ok";
        hint.textContent = "Логин корректен";
      }
    };

    document.getElementById("form-add-box").onsubmit = async (e) => {
      e.preventDefault();
      const val = loginInput.value.trim().toLowerCase();
      if (val === "." || val === ".." || !/^[a-z0-9._-]+$/.test(val)) {
        return toast("Некорректный логин ящика", "error");
      }
      try {
        await api("/api/mailboxes", {
          method: "POST",
          body: JSON.stringify({
            login: val,
            func: document.getElementById("box-func").value.trim(),
            domain: document.getElementById("box-domain").value,
            password: document.getElementById("box-pass").value,
            description: document.getElementById("box-desc").value.trim(),
          }),
        });
        toast("Ящик добавлен", "success");
        renderMailboxes();
      } catch (err) { toast(err.message, "error"); }
    };

    document.getElementById("btn-ensure-system").onclick = async () => {
      try {
        const res = await api("/api/mailboxes/ensure-system", { method: "POST" });
        const added = res.added_local || [];
        if (added.length) {
          toast(`Системные ящики зарегистрированы: ${added.join(", ")}`, "success");
        } else {
          toast("Системные ящики уже зарегистрированы (log / warnings / errors)", "info");
        }
        renderMailboxes();
      } catch (e) { toast(e.message, "error"); }
    };

    document.getElementById("btn-import-users").onclick = async () => {
      try {
        const res = await api("/api/mailboxes/import-users", { method: "POST" });
        if (!res.added.length) {
          toast(`Из «пользователи» новых ящиков нет (пользователей: ${res.total_users}, уже есть: ${res.skipped_existing}, некорректных: ${res.skipped_invalid})`, "info");
        } else {
          toast(`Импортировано из «пользователи»: ${res.added.length} (${res.added.map((b) => b.login).join(", ")})`, "success");
        }
        renderMailboxes();
      } catch (e) { toast(e.message, "error"); }
    };

    document.getElementById("btn-sync-db").onclick = async () => {
      try {
        const res = await api("/api/mailboxes/sync", { method: "POST" });
        if (!res.connected) {
          toast(`БД недоступна (${res.source_table}), используются локальные ящики`, "error");
        } else if (!res.added.length) {
          toast(`${res.source_table}: ящиков ${res.total_remote}, новых нет (всего ${res.mailboxes_total})`, "info");
        } else {
          toast(`Импортировано из ${res.source_table}: ${res.added.length} (${res.added.map((b) => b.login).join(", ")})`, "success");
        }
        renderMailboxes();
      } catch (e) { toast(e.message, "error"); }
    };

    document.getElementById("btn-db-table").onclick = async () => {
      try {
        const res = await api("/api/mailboxes/db-table");
        const rows = res.rows.map((r) => `
          <tr>
            <td class="mono muted">${r.id}</td>
            <td class="mono">${esc(r.login)}</td>
            <td>${esc(r.func) || '<span class="muted">-</span>'}</td>
            <td class="mono">${esc(r.domain)}</td>
            <td class="mono">${r.password ? esc(r.password) : '<span class="muted">-</span>'}</td>
            <td>${esc(r.description) || '<span class="muted">-</span>'}</td>
            <td class="mono muted">${esc(r.email || "-")}</td>
            <td class="${r.enabled ? "ok" : "warn"}">${r.enabled ? "да" : "нет"}</td>
            <td class="mono muted">${esc(r.created_at || "-")}</td>
            <td class="mono muted">${esc(r.source || "-")}</td>
          </tr>`).join("");
        showModal(
          `<div class="panel-header"><h2>Таблица ${esc(res.table)} (${res.count})</h2></div>
           <div class="panel-body table-wrap" style="max-height:65vh;overflow-y:auto;">
             <table><thead><tr><th>ID</th><th>Имя ящика</th><th>Функция</th><th>Домен</th><th>Пароль</th><th>Описание</th><th>Email</th><th>Вкл</th><th>Создан</th><th>Источник</th></tr></thead>
             <tbody>${rows || '<tr><td colspan="10" class="muted">Таблица пуста</td></tr>'}</tbody></table>
             <div class="muted" style="margin-top:8px;font-size:12px;">Структура: имя ящика / функция / домен / пароль / описание (+ служебные колонки). Таблица создаётся автоматически при отсутствии; заполнение из «пользователи» - только по запросу кнопкой «Импорт из пользователи» (source = import), ящики из веб-интерфейса пишутся с source = web.</div>
           </div>
           <div class="modal-footer"><button class="btn btn-ghost" id="m-close">Закрыть</button></div>`,
          (close) => { document.getElementById("m-close").onclick = close; }
        );
      } catch (e) { toast(e.message, "error"); }
    };

    document.querySelectorAll("[data-msgs]").forEach((btn) => {
      btn.onclick = async () => {
        const login = btn.getAttribute("data-msgs");
        const res = await api(`/api/mailboxes/${encodeURIComponent(login)}/messages`);
        const items = res.messages.map((m) => `
          <div style="padding:12px 0;border-bottom:1px solid var(--border);">
            <div style="display:flex;justify-content:space-between;gap:8px;"><strong>${esc(m.subject)}</strong><span class="mono muted">${fmtBytes(m.size)}</span></div>
            <div class="mono muted" style="font-size:12px;margin-top:4px;">UID: ${esc(m.uid)}</div>
            <pre class="mono" style="margin-top:6px;white-space:pre-wrap;font-size:12px;color:#cbd5e1;">${esc(m.bodyPreview)}</pre>
          </div>`).join("");
        showModal(
          `<div class="panel-header"><h2>Письма ящика ${esc(login)}</h2></div>
           <div class="panel-body" style="max-height:60vh;overflow-y:auto;">${items || '<div class="muted">Ящик пуст</div>'}</div>
           <div class="modal-footer"><button class="btn btn-ghost" id="m-close">Закрыть</button></div>`,
          (close) => { document.getElementById("m-close").onclick = close; }
        );
      };
    });

    document.querySelectorAll("[data-del]").forEach((btn) => {
      btn.onclick = () => {
        const login = btn.getAttribute("data-del");
        showModal(
          `<div class="panel-header"><h2>Удаление ящика ${esc(login)}</h2></div>
           <div class="panel-body"><div class="field"><label>Введите логин ${esc(login)} для подтверждения</label><input id="del-confirm" /></div></div>
           <div class="modal-footer">
             <button class="btn btn-ghost" id="m-c">Отмена</button>
             <button class="btn btn-danger" id="m-noarc">Удалить без архива</button>
             <button class="btn btn-primary" id="m-arc">Архивировать и удалить</button>
           </div>`,
          (close) => {
            document.getElementById("m-c").onclick = close;
            const run = async (arc) => {
              if (document.getElementById("del-confirm").value.trim().toLowerCase() !== login) return toast("Неверное подтверждение", "error");
              close();
              try {
                await api(`/api/mailboxes/${encodeURIComponent(login)}?archive=${arc}`, {
                  method: "DELETE",
                  body: arc ? undefined : JSON.stringify({ confirm: login }),
                });
                toast("Ящик удалён", "success");
                renderMailboxes();
              } catch (e) { toast(e.message, "error"); }
            };
            document.getElementById("m-noarc").onclick = () => run(false);
            document.getElementById("m-arc").onclick = () => run(true);
          }
        );
      };
    });
  }

  async function renderArchives() {
    const [arch, boxes] = await Promise.all([api("/api/archives"), api("/api/mailboxes")]);
    const opts = boxes.mailboxes.map((b) => `<option value="${esc(b.login)}">${esc(b.login)}</option>`).join("");
    const rows = arch.archives.map((a) => `
      <tr>
        <td class="mono">${esc(a.name)}</td>
        <td class="mono">${esc(a.mailbox)}</td>
        <td class="right mono">${a.letters}</td>
        <td class="right mono">${fmtBytes(a.size)}</td>
        <td class="mono muted">${esc(a.created_at)}</td>
        <td class="right">
          <button class="btn btn-ghost" data-dl-arch="${esc(a.name)}">Скачать</button>
          <button class="btn btn-danger" data-del-arch="${esc(a.name)}">Удалить</button>
        </td>
      </tr>`).join("");
    document.getElementById("view-root").innerHTML = `
      <section class="panel">
        <div class="panel-header"><h2>Создать ZIP-архив</h2><span class="muted">Автоархив: ${esc(arch.meta.auto_daily_time || "выкл")} - Retention: ${arch.meta.retention_days} дн.</span></div>
        <div class="panel-body">
          <form id="form-arch" class="form-grid">
            <div class="field"><label>Ящик</label><select id="arch-box"><option value="all">Все ящики</option>${opts}</select></div>
            <div class="field"><label>С</label><input id="arch-since" type="datetime-local" /></div>
            <div class="field"><label>По</label><input id="arch-until" type="datetime-local" /></div>
            <button type="submit" class="btn btn-primary">Создать архив</button>
          </form>
          <label style="display:inline-flex;align-items:center;gap:8px;margin-top:12px;font-size:12px;color:var(--muted);cursor:pointer;">
            <input type="checkbox" id="arch-del-src" /> Удалить исходные письма из хранилища после архивации
          </label>
        </div>
      </section>
      <section class="panel">
        <div class="panel-header"><h2>Архивы (${arch.archives.length})</h2></div>
        <div class="table-wrap"><table><thead><tr><th>Имя</th><th>Ящик</th><th class="right">Писем</th><th class="right">Размер</th><th>Создан</th><th class="right">Действия</th></tr></thead><tbody>${rows || '<tr><td colspan="6" class="muted">Архивов пока нет</td></tr>'}</tbody></table></div>
      </section>`;
    document.getElementById("form-arch").onsubmit = async (e) => {
      e.preventDefault();
      try {
        await api("/api/archives", {
          method: "POST",
          body: JSON.stringify({
            mailbox: document.getElementById("arch-box").value,
            since: document.getElementById("arch-since").value || undefined,
            until: document.getElementById("arch-until").value || undefined,
            delete_source: document.getElementById("arch-del-src").checked,
          }),
        });
        toast("Архив создан", "success");
        renderArchives();
      } catch (err) { toast(err.message, "error"); }
    };
    document.querySelectorAll("[data-dl-arch]").forEach((btn) => {
      btn.onclick = () => downloadWithToken(btn.getAttribute("data-dl-arch")).catch((e) => toast(e.message, "error"));
    });
    document.querySelectorAll("[data-del-arch]").forEach((btn) => {
      btn.onclick = () => {
        const name = btn.getAttribute("data-del-arch");
        showModal(
          `<div class="panel-header"><h2>Удаление архива</h2></div>
           <div class="panel-body">Удалить файл <span class="mono">${esc(name)}</span>?</div>
           <div class="modal-footer">
             <button class="btn btn-ghost" id="m-c">Отмена</button>
             <button class="btn btn-danger" id="m-d">Удалить</button>
           </div>`,
          (close) => {
            document.getElementById("m-c").onclick = close;
            document.getElementById("m-d").onclick = async () => {
              close();
              try {
                await api(`/api/archives/${encodeURIComponent(name)}`, { method: "DELETE" });
                toast("Архив удалён", "success");
                renderArchives();
              } catch (err) { toast(err.message, "error"); }
            };
          }
        );
      };
    });
  }

  async function renderLogs() {
    const f = state.logsFilter;
    const qs = new URLSearchParams({ limit: "50", offset: String(f.page * 50) });
    if (f.level) qs.set("level", f.level);
    if (f.component) qs.set("component", f.component);
    if (f.since) qs.set("since", f.since);
    if (f.until) qs.set("until", f.until);
    if (f.search) qs.set("search", f.search);

    const data = await api(`/api/logs?${qs.toString()}`);
    const rows = data.items.map((r) => `
      <tr>
        <td class="mono muted">${esc(r.ts)}</td>
        <td class="mono ${r.level === "ERROR" ? "err" : r.level === "WARN" ? "warn" : "ok"}">${esc(r.level)}</td>
        <td class="mono accent-text">${esc(r.component)}</td>
        <td class="mono">${esc(r.event)}</td>
        <td class="mono muted">${esc(r.details)}</td>
      </tr>`).join("");
    const totalPages = Math.max(1, Math.ceil(data.total / 50));

    document.getElementById("view-root").innerHTML = `
      <section class="panel">
        <div class="panel-header"><h2>Фильтры журнала</h2><button class="btn btn-ghost" id="btn-log-ref">Обновить</button></div>
        <div class="panel-body form-grid">
          <div class="field"><label>Уровень</label><select id="lf-lvl"><option value="">Все</option><option value="INFO">INFO</option><option value="WARN">WARN</option><option value="ERROR">ERROR</option></select></div>
          <div class="field"><label>Компонент</label><select id="lf-comp"><option value="">Все</option><option value="serve">serve</option><option value="smtp">smtp</option><option value="pop3">pop3</option><option value="imap">imap</option><option value="storage">storage</option><option value="web">web</option><option value="llm">llm</option><option value="archive">archive</option><option value="db">db</option></select></div>
          <div class="field"><label>С</label><input id="lf-since" type="datetime-local" value="${esc(f.since)}" /></div>
          <div class="field"><label>По</label><input id="lf-until" type="datetime-local" value="${esc(f.until)}" /></div>
          <div class="field"><label>Поиск</label><input id="lf-q" value="${esc(f.search)}" placeholder="Событие или детали" /></div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Журнал mail_server_log (Всего: ${data.total} - Стр. ${f.page + 1}/${totalPages})</h2>
          <div class="toolbar">
            <button class="btn btn-ghost" id="lf-prev" ${f.page === 0 ? "disabled" : ""}>Назад</button>
            <button class="btn btn-ghost" id="lf-next" ${f.page + 1 >= totalPages ? "disabled" : ""}>Вперёд</button>
          </div>
        </div>
        <div class="table-wrap"><table><thead><tr><th>Время</th><th>Уровень</th><th>Компонент</th><th>Событие</th><th>Детали</th></tr></thead><tbody>${rows || '<tr><td colspan="5" class="muted">Записей нет</td></tr>'}</tbody></table></div>
      </section>`;

    document.getElementById("lf-lvl").value = f.level;
    document.getElementById("lf-comp").value = f.component;
    document.getElementById("lf-lvl").onchange = (e) => { f.level = e.target.value; f.page = 0; renderLogs(); };
    document.getElementById("lf-comp").onchange = (e) => { f.component = e.target.value; f.page = 0; renderLogs(); };
    document.getElementById("lf-since").onchange = (e) => { f.since = e.target.value; f.page = 0; renderLogs(); };
    document.getElementById("lf-until").onchange = (e) => { f.until = e.target.value; f.page = 0; renderLogs(); };
    document.getElementById("lf-q").onchange = (e) => { f.search = e.target.value; f.page = 0; renderLogs(); };
    document.getElementById("btn-log-ref").onclick = renderLogs;
    document.getElementById("lf-prev").onclick = () => { if (f.page > 0) { f.page--; renderLogs(); } };
    document.getElementById("lf-next").onclick = () => { if (f.page + 1 < totalPages) { f.page++; renderLogs(); } };
  }

  async function renderLlm() {
    const lf = state.llmFilter;
    const qs = new URLSearchParams();
    if (lf.category !== "all") qs.set("category", lf.category);
    if (lf.severity_min > 0) qs.set("severity_min", String(lf.severity_min));

    const [stats, grp, boxes, msgs] = await Promise.all([
      api("/api/llm/stats"),
      api(`/api/llm/groups?${qs.toString()}`),
      api("/api/mailboxes"),
      api(`/api/llm/messages?${new URLSearchParams({
        ...(lf.category !== "all" ? { category: lf.category } : {}),
        ...(lf.mailbox ? { mailbox: lf.mailbox } : {}),
      }).toString()}`),
    ]);
    const boxOpts = boxes.mailboxes.map((b) => `<option value="${esc(b.login)}">${esc(b.login)}</option>`).join("");
    const msgRows = msgs.messages.map((m, idx) => {
      const si = sevInfo(m.severity);
      return `<tr data-msg-idx="${idx}" style="cursor:pointer;">
        <td class="mono muted">${esc(m.ts)}</td>
        <td class="mono">${esc(m.mailbox)}</td>
        <td>${esc(m.subject)}</td>
        <td>${esc(CAT_LABELS[m.category] || m.category)}</td>
        <td class="mono ${si.cls}">${si.label}</td>
        <td class="mono muted">${esc(m.model)}</td>
      </tr>`;
    }).join("");
    const rows = grp.groups.map((g, idx) => {
      const si = sevInfo(g.max_severity);
      return `<tr data-grp-idx="${idx}" style="cursor:pointer;">
        <td class="mono">${esc(g.signature)}</td>
        <td>${esc(CAT_LABELS[g.category] || g.category)}</td>
        <td class="right mono">${g.count}</td>
        <td class="mono ${si.cls}">${si.label}</td>
        <td class="mono muted">${esc(g.last_ts)}</td>
      </tr>`;
    }).join("");

    document.getElementById("view-root").innerHTML = `
      <section class="panel">
        <div class="panel-header">
          <h2>LLM-аналитика - ${stats.enabled ? esc(stats.model) : "выключена"}</h2>
          <button class="btn btn-primary" id="btn-reclass">Реклассифицировать unknown</button>
        </div>
        <div class="stat-grid">
          <div class="stat-cell"><div class="stat-label">Ошибки</div><div class="stat-value err mono">${stats.counts.error}</div></div>
          <div class="stat-cell"><div class="stat-label">Предупреждения</div><div class="stat-value warn mono">${stats.counts.warning}</div></div>
          <div class="stat-cell"><div class="stat-label">Отчёты</div><div class="stat-value ok mono">${stats.counts.report}</div></div>
          <div class="stat-cell"><div class="stat-label">Мусор / Unknown</div><div class="stat-value mono">${stats.counts.junk} / ${stats.counts.unknown}</div></div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Группы сигнатур (${grp.groups.length})</h2>
          <div class="toolbar">
            <select id="llm-cat">
              <option value="all">Все категории</option>
              <option value="error">Ошибки</option>
              <option value="warning">Предупреждения</option>
              <option value="report">Отчёты</option>
              <option value="junk">Мусор</option>
              <option value="unknown">Unknown</option>
            </select>
            <select id="llm-sev">
              <option value="0">Критичность: все (0+)</option>
              <option value="1">1+ Низкая и выше</option>
              <option value="3">3+ Важные</option>
              <option value="4">4+ Высокая</option>
              <option value="5">5 - Критическая</option>
            </select>
          </div>
        </div>
        <div class="table-wrap"><table><thead><tr><th>Сигнатура</th><th>Категория</th><th class="right">Писем</th><th>Макс. критичность</th><th>Последнее</th></tr></thead><tbody>${rows || '<tr><td colspan="5" class="muted">Групп пока нет</td></tr>'}</tbody></table></div>
      </section>
      <section class="panel">
        <div class="panel-header">
          <h2>Результаты анализа (${msgs.messages.length})</h2>
          <div class="toolbar">
            <select id="llm-msg-box">
              <option value="">Все ящики</option>
              ${boxOpts}
            </select>
            <button class="btn btn-ghost" id="btn-llm-msgs-ref">Обновить</button>
          </div>
        </div>
        <div class="table-wrap" style="max-height:52vh;overflow-y:auto;"><table><thead><tr><th>Время</th><th>Ящик</th><th>Тема</th><th>Категория</th><th>Критичность</th><th>Модель</th></tr></thead><tbody>${msgRows || '<tr><td colspan="6" class="muted">Результатов анализа пока нет - включите LLM и пришлите письмо</td></tr>'}</tbody></table></div>
        <div class="panel-body muted" style="font-size:12px;">Клик по строке - сводка письма от LLM. Письма с категориями error / warning / report также копируются в служебные ящики errors / warnings / log.</div>
      </section>`;

    document.getElementById("llm-cat").value = lf.category;
    document.getElementById("llm-sev").value = String(lf.severity_min);
    document.getElementById("llm-msg-box").value = lf.mailbox || "";
    document.getElementById("llm-cat").onchange = (e) => { lf.category = e.target.value; renderLlm(); };
    document.getElementById("llm-sev").onchange = (e) => { lf.severity_min = Number(e.target.value); renderLlm(); };
    document.getElementById("llm-msg-box").onchange = (e) => { lf.mailbox = e.target.value; renderLlm(); };
    document.getElementById("btn-llm-msgs-ref").onclick = renderLlm;
    document.getElementById("btn-reclass").onclick = async () => {
      try {
        const res = await api("/api/llm/reclassify", { method: "POST", body: JSON.stringify({}) });
        toast(`Обработано: ${res.processed}, обновлено: ${res.updated}`, "success");
        renderLlm();
      } catch (e) { toast(e.message, "error"); }
    };

    document.querySelectorAll("[data-msg-idx]").forEach((tr) => {
      tr.onclick = () => {
        const m = msgs.messages[Number(tr.getAttribute("data-msg-idx"))];
        const si = sevInfo(m.severity);
        showModal(
          `<div class="panel-header"><h2>Результат LLM-анализа</h2></div>
           <div class="panel-body" style="max-height:65vh;overflow-y:auto;">
             <div style="display:flex;justify-content:space-between;gap:8px;"><strong>${esc(m.subject)}</strong><span class="mono ${si.cls}">${si.label}</span></div>
             <div class="mono muted" style="font-size:12px;margin-top:6px;">Время: ${esc(m.ts)} - Ящик: ${esc(m.mailbox)} - UID: ${esc(m.uid)} - Модель: ${esc(m.model || "-")}</div>
             <div style="margin-top:10px;"><span class="muted">Категория:</span> ${esc(CAT_LABELS[m.category] || m.category)} - <span class="muted">Критичность:</span> ${m.severity}</div>
             ${m.summary ? `<div style="margin-top:10px;"><div class="muted" style="font-size:12px;margin-bottom:4px;">Сводка LLM:</div>${esc(m.summary)}</div>` : ""}
             ${m.signature ? `<div style="margin-top:10px;"><div class="muted" style="font-size:12px;margin-bottom:4px;">Сигнатура:</div><div class="mono" style="font-size:12px;">${esc(m.signature)}</div></div>` : ""}
           </div>
           <div class="modal-footer"><button class="btn btn-ghost" id="m-close">Закрыть</button></div>`,
          (close) => { document.getElementById("m-close").onclick = close; }
        );
      };
    });

    document.querySelectorAll("[data-grp-idx]").forEach((tr) => {
      tr.onclick = async () => {
        const g = grp.groups[Number(tr.getAttribute("data-grp-idx"))];
        const mqs = new URLSearchParams({ signature: g.signature, category: g.category });
        if (lf.severity_min > 0) mqs.set("severity_min", String(lf.severity_min));
        const res = await api(`/api/llm/messages?${mqs.toString()}`);
        const listHtml = res.messages.map((m) => {
          const si = sevInfo(m.severity);
          return `<div style="padding:12px 0;border-bottom:1px solid var(--border);">
            <div style="display:flex;justify-content:space-between;gap:8px;"><strong>${esc(m.subject)}</strong><span class="mono ${si.cls}">${si.label}</span></div>
            <div class="mono muted" style="font-size:12px;margin-top:4px;">Ящик: ${esc(m.mailbox)} - UID: ${esc(m.uid)} - ${esc(m.ts)}</div>
            ${m.summary ? `<div style="font-size:12px;margin-top:6px;">${esc(m.summary)}</div>` : ""}
          </div>`;
        }).join("");
        showModal(
          `<div class="panel-header"><h2>Письма группы</h2></div>
           <div class="panel-body" style="max-height:65vh;overflow-y:auto;">
             <div class="mono accent-text" style="font-size:12px;margin-bottom:10px;">${esc(g.signature)}</div>
             ${listHtml || '<div class="muted">Письма не найдены</div>'}
           </div>
           <div class="modal-footer"><button class="btn btn-ghost" id="m-close">Закрыть</button></div>`,
          (close) => { document.getElementById("m-close").onclick = close; }
        );
      };
    });
  }

  async function renderSettings() {
    const cfg = await api("/api/settings");
    document.getElementById("view-root").innerHTML = `
      <form id="form-cfg" style="display:flex;flex-direction:column;gap:18px;">
        <div class="panel">
          <div class="panel-header">
            <h2>Конфигурация (${esc(cfg.config_path || "config.json")})</h2>
            <div class="toolbar">
              <button type="button" class="btn btn-ghost" id="btn-reload-cfg">Перезагрузить из файла</button>
              <button type="submit" class="btn btn-primary">Сохранить</button>
            </div>
          </div>
          <div id="restart-banner" class="hidden" style="padding:12px 22px;background:rgba(245,158,11,0.12);color:#fcd34d;font-size:12px;border-top:1px solid var(--border);"></div>
        </div>
        <div class="panel">
          <div class="panel-header"><h2>Почтовые службы (settings)</h2></div>
          <div class="panel-body form-grid">
            <div class="field"><label>SMTP Host</label><input id="c-smtp-h" value="${esc(cfg.settings.smtp_host)}" /></div>
            <div class="field"><label>SMTP Port</label><input id="c-smtp-p" type="number" value="${cfg.settings.smtp_port}" /></div>
            <div class="field"><label>POP3 Host</label><input id="c-pop3-h" value="${esc(cfg.settings.pop3_host)}" /></div>
            <div class="field"><label>POP3 Port</label><input id="c-pop3-p" type="number" value="${cfg.settings.pop3_port}" /></div>
            <div class="field"><label>IMAP Host</label><input id="c-imap-h" value="${esc(cfg.settings.imap_host || "127.0.0.1")}" /></div>
            <div class="field"><label>IMAP Port</label><input id="c-imap-p" type="number" value="${cfg.settings.imap_port || 8143}" /></div>
            <div class="field"><label>Каталог писем (storage_root)</label><input id="c-storage" value="${esc(cfg.settings.storage_root)}" /></div>
            <div class="field"><label><input type="checkbox" id="c-smtp-auth" ${cfg.settings.smtp_auth_required ? "checked" : ""} /> SMTP AUTH обязателен</label></div>
            <div class="field"><label><input type="checkbox" id="c-pop3-auth" ${cfg.settings.pop3_auth_required ? "checked" : ""} /> POP3 пароль обязателен</label></div>
            <div class="field"><label><input type="checkbox" id="c-imap-auth" ${cfg.settings.imap_auth_required ? "checked" : ""} /> IMAP пароль обязателен</label></div>
            <div class="field">
              <label>Проверка соединения</label>
              <button type="button" class="btn btn-ghost" id="btn-check-srv">Проверить SMTP/POP3/IMAP</button>
            </div>
            <div class="field full" style="grid-column:1/-1;">
              <div id="srv-check-result" class="mono muted" style="font-size:12px;white-space:pre-wrap;" hidden></div>
            </div>
          </div>
        </div>
        <div class="panel">
          <div class="panel-header"><h2>Веб-интерфейс (webui)</h2></div>
          <div class="panel-body form-grid">
            <div class="field"><label><input type="checkbox" id="c-web-en" ${cfg.webui.enabled ? "checked" : ""} /> WebUI включён</label></div>
            <div class="field"><label><input type="checkbox" id="c-web-auth" ${cfg.webui.auth_enabled ? "checked" : ""} /> Авторизация при входе (webui.auth_enabled)</label></div>
            <div class="field"><label>Web Host</label><input id="c-web-h" value="${esc(cfg.webui.host)}" /></div>
            <div class="field"><label>Web Port</label><input id="c-web-p" type="number" value="${cfg.webui.port}" /></div>
            <div class="field"><label>Логин администратора (webui.admin_login, вход без БД)</label><input id="c-web-login" value="${esc(cfg.webui.admin_login)}" /></div>
            <div class="field"><label>Пароль администратора (webui.admin_password)</label><input id="c-web-pw" type="password" value="${esc(cfg.webui.admin_password)}" /></div>
          </div>
        </div>
        <div class="panel">
          <div class="panel-header"><h2>База данных и LLM (database / llm / archive)</h2></div>
          <div class="panel-body form-grid">
            <div class="field"><label><input type="checkbox" id="c-db-en" ${cfg.database.enabled ? "checked" : ""} /> БД журнала включена</label></div>
            <div class="field"><label>Database URL</label><input id="c-db-url" value="${esc(cfg.database.url)}" /></div>
            <div class="field"><label>Таймаут БД (с)</label><input id="c-db-to" type="number" value="${cfg.database.connect_timeout_seconds}" /></div>
            <div class="field"><label>Интервал пакета БД (с)</label><input id="c-db-iv" type="number" value="${cfg.database.write_interval_seconds}" /></div>
            <div class="field"><label><input type="checkbox" id="c-llm-en" ${cfg.llm.enabled ? "checked" : ""} /> LLM включён</label></div>
            <div class="field"><label>LLM Base URL</label><input id="c-llm-url" value="${esc(cfg.llm.base_url)}" /></div>
            <div class="field"><label>LLM API Key</label><input id="c-llm-key" type="password" value="${esc(cfg.llm.api_key)}" /></div>
            <div class="field"><label>LLM Model</label><input id="c-llm-model" value="${esc(cfg.llm.model)}" /></div>
            <div class="field"><label>LLM Timeout (с)</label><input id="c-llm-to" type="number" value="${cfg.llm.timeout_seconds}" /></div>
            <div class="field"><label>LLM Max Text Length</label><input id="c-llm-max" type="number" value="${cfg.llm.max_text_length}" /></div>
            <div class="field">
              <label>Проверка LLM</label>
              <button type="button" class="btn btn-ghost" id="btn-check-llm">Проверить соединение с LLM</button>
            </div>
            <div class="field full" style="grid-column:1/-1;">
              <div id="llm-check-result" class="mono muted" style="font-size:12px;white-space:pre-wrap;" hidden></div>
            </div>
            <div class="field"><label>Каталог архивов</label><input id="c-arch-root" value="${esc(cfg.archive.root)}" /></div>
            <div class="field"><label>Автоархив (ЧЧ:ММ)</label><input id="c-arch-time" value="${esc(cfg.archive.auto_daily_time)}" /></div>
            <div class="field"><label>Retention (дней)</label><input id="c-arch-ret" type="number" value="${cfg.archive.retention_days}" /></div>
          </div>
        </div>
        <div class="panel">
          <div class="panel-header"><h2>Оповещения в чат-бот (alert → RoketBot)</h2></div>
          <div class="panel-body form-grid">
            <div class="field"><label><input type="checkbox" id="c-alert-en" ${cfg.alert.enabled ? "checked" : ""} /> Отправлять предупреждения и ошибки в чат-бот</label></div>
            <div class="field"><label>Alert URL (RoketBot POST /alert)</label><input id="c-alert-url" value="${esc(cfg.alert.url)}" placeholder="ip-робота:8085/alert" /></div>
            <div class="field"><label>Token (X-Alert-Token, если задан на боте; только латиница/цифры)</label><input id="c-alert-token" type="password" value="${esc(cfg.alert.token)}" placeholder="change-me-secret" /></div>
            <div class="field"><label>Имя отправителя (source)</label><input id="c-alert-source" value="${esc(cfg.alert.source)}" /></div>
            <div class="field">
              <label>Порог собственных событий (min_level)</label>
              <select id="c-alert-min-level">
                <option value="info" ${cfg.alert.min_level === "info" ? "selected" : ""}>info — все события</option>
                <option value="warning" ${cfg.alert.min_level === "warning" ? "selected" : ""}>warning — предупреждения и ошибки</option>
                <option value="error" ${cfg.alert.min_level === "error" ? "selected" : ""}>error — только ошибки</option>
              </select>
            </div>
            <div class="field">
              <label>Категории писем от LLM (llm_categories)</label>
              <div style="display:flex;gap:16px;">
                <label><input type="checkbox" id="c-alert-cat-error" ${(cfg.alert.llm_categories || []).includes("error") ? "checked" : ""} /> error</label>
                <label><input type="checkbox" id="c-alert-cat-warning" ${(cfg.alert.llm_categories || []).includes("warning") ? "checked" : ""} /> warning</label>
              </div>
            </div>
            <div class="field"><label>Минимальная серьёзность LLM (0-5)</label><input id="c-alert-sev" type="number" min="0" max="5" value="${cfg.alert.llm_min_severity}" /></div>
            <div class="field"><label>Таймаут запроса (с)</label><input id="c-alert-timeout" type="number" min="1" value="${cfg.alert.timeout_seconds}" /></div>
            <div class="field"><label>Повторы при ошибке</label><input id="c-alert-retries" type="number" min="0" value="${cfg.alert.retries}" /></div>
            <div class="field"><label>Подавление дублей (с)</label><input id="c-alert-dedup" type="number" min="0" value="${cfg.alert.dedup_seconds}" /></div>
            <div class="field"><label>Лимит сообщений в минуту</label><input id="c-alert-rate" type="number" min="1" value="${cfg.alert.rate_limit_per_minute}" /></div>
            <div class="field">
              <label>Проверка alert-сервера</label>
              <button type="button" class="btn btn-ghost" id="btn-check-alert">Отправить тестовое сообщение</button>
              <div class="muted" style="font-size:11px;margin-top:4px;">Проверка использует сохранённые настройки: при изменениях сначала нажмите «Сохранить».</div>
            </div>
            <div class="field full" style="grid-column:1/-1;">
              <div id="alert-check-result" class="mono muted" style="font-size:12px;white-space:pre-wrap;" hidden></div>
            </div>
          </div>
        </div>
      </form>`;

    const showRestart = (fields) => {
      const b = document.getElementById("restart-banner");
      if (fields && fields.length) {
        b.classList.remove("hidden");
        b.textContent = `Требуется перезапуск сервера для применения: ${fields.join(", ")}`;
      } else {
        b.classList.add("hidden");
      }
    };

    document.getElementById("btn-reload-cfg").onclick = async () => {
      try {
        const res = await api("/api/config/reload", { method: "POST" });
        toast("Конфиг перечитан с диска");
        renderSettings().then(() => showRestart(res.requires_restart));
      } catch (e) { toast(e.message, "error"); }
    };

    const setCheckResult = (id, ok, text) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = text;
      el.className = `mono ${ok ? "ok" : "err"}`;
      el.style.fontSize = "12px";
      el.style.whiteSpace = "pre-wrap";
      el.hidden = false;
    };

    document.getElementById("btn-check-srv").onclick = async () => {
      const btn = document.getElementById("btn-check-srv");
      btn.disabled = true;
      try {
        const res = await api("/api/server/healthcheck", {
          method: "POST",
          body: JSON.stringify({
            smtp_host: document.getElementById("c-smtp-h").value,
            smtp_port: Number(document.getElementById("c-smtp-p").value),
            pop3_host: document.getElementById("c-pop3-h").value,
            pop3_port: Number(document.getElementById("c-pop3-p").value),
            imap_host: document.getElementById("c-imap-h").value,
            imap_port: Number(document.getElementById("c-imap-p").value),
          }),
        });
        const line = (r) => `${r.ok ? "OK" : "FAIL"}  ${r.host}:${r.port} - ${r.detail}`;
        setCheckResult(
          "srv-check-result",
          res.smtp.ok && res.pop3.ok && res.imap && res.imap.ok,
          `SMTP: ${line(res.smtp)}\nPOP3: ${line(res.pop3)}${res.imap ? `\nIMAP: ${line(res.imap)}` : ""}`
        );
      } catch (e) {
        setCheckResult("srv-check-result", false, `ошибка: ${e.message}`);
      } finally { btn.disabled = false; }
    };

    document.getElementById("btn-check-llm").onclick = async () => {
      const btn = document.getElementById("btn-check-llm");
      btn.disabled = true;
      try {
        const res = await api("/api/llm/healthcheck", {
          method: "POST",
          body: JSON.stringify({
            base_url: document.getElementById("c-llm-url").value,
            api_key: document.getElementById("c-llm-key").value,
            model: document.getElementById("c-llm-model").value,
            timeout_seconds: Number(document.getElementById("c-llm-to").value),
          }),
        });
        setCheckResult(
          "llm-check-result",
          res.ok,
          res.ok
            ? `LLM соединение установлено (моделей: ${res.models}, модель: ${res.model})`
            : `LLM недоступен: ${res.error}`
        );
      } catch (e) {
        setCheckResult("llm-check-result", false, `ошибка: ${e.message}`);
      } finally { btn.disabled = false; }
    };

    document.getElementById("btn-check-alert").onclick = async () => {
      const btn = document.getElementById("btn-check-alert");
      btn.disabled = true;
      try {
        // The test endpoint uses the SAVED alert settings: press «Сохранить»
        // first if the form values were changed but not saved.
        const res = await api("/api/alert/test", {
          method: "POST",
          body: JSON.stringify({ level: "info" }),
        });
        setCheckResult(
          "alert-check-result",
          res.ok,
          res.ok ? res.detail : `${res.error}${res.hint ? `\nПодсказка: ${res.hint}` : ""}`
        );
      } catch (e) {
        setCheckResult("alert-check-result", false, `ошибка: ${e.message}`);
      } finally { btn.disabled = false; }
    };

    document.getElementById("form-cfg").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({
            settings: {
              smtp_host: document.getElementById("c-smtp-h").value,
              smtp_port: Number(document.getElementById("c-smtp-p").value),
              pop3_host: document.getElementById("c-pop3-h").value,
              pop3_port: Number(document.getElementById("c-pop3-p").value),
              imap_host: document.getElementById("c-imap-h").value,
              imap_port: Number(document.getElementById("c-imap-p").value),
              storage_root: document.getElementById("c-storage").value,
              smtp_auth_required: document.getElementById("c-smtp-auth").checked,
              pop3_auth_required: document.getElementById("c-pop3-auth").checked,
              imap_auth_required: document.getElementById("c-imap-auth").checked,
            },
            webui: {
              enabled: document.getElementById("c-web-en").checked,
              auth_enabled: document.getElementById("c-web-auth").checked,
              host: document.getElementById("c-web-h").value,
              port: Number(document.getElementById("c-web-p").value),
              admin_login: document.getElementById("c-web-login").value,
              admin_password: document.getElementById("c-web-pw").value,
            },
            database: {
              enabled: document.getElementById("c-db-en").checked,
              url: document.getElementById("c-db-url").value,
              connect_timeout_seconds: Number(document.getElementById("c-db-to").value),
              write_interval_seconds: Number(document.getElementById("c-db-iv").value),
            },
            llm: {
              enabled: document.getElementById("c-llm-en").checked,
              base_url: document.getElementById("c-llm-url").value,
              api_key: document.getElementById("c-llm-key").value,
              model: document.getElementById("c-llm-model").value,
              timeout_seconds: Number(document.getElementById("c-llm-to").value),
              max_text_length: Number(document.getElementById("c-llm-max").value),
            },
            archive: {
              root: document.getElementById("c-arch-root").value,
              auto_daily_time: document.getElementById("c-arch-time").value,
              retention_days: Number(document.getElementById("c-arch-ret").value),
            },
            alert: {
              enabled: document.getElementById("c-alert-en").checked,
              url: document.getElementById("c-alert-url").value,
              token: document.getElementById("c-alert-token").value,
              source: document.getElementById("c-alert-source").value,
              min_level: document.getElementById("c-alert-min-level").value,
              llm_categories: [
                ...(document.getElementById("c-alert-cat-error").checked ? ["error"] : []),
                ...(document.getElementById("c-alert-cat-warning").checked ? ["warning"] : []),
              ],
              llm_min_severity: Number(document.getElementById("c-alert-sev").value),
              timeout_seconds: Number(document.getElementById("c-alert-timeout").value),
              retries: Number(document.getElementById("c-alert-retries").value),
              dedup_seconds: Number(document.getElementById("c-alert-dedup").value),
              rate_limit_per_minute: Number(document.getElementById("c-alert-rate").value),
            },
          }),
        });
        toast("Настройки сохранены", "success");
        showRestart(res.requires_restart);
      } catch (err) { toast(err.message, "error"); }
    };
  }

  async function renderRoute() {
    const hash = location.hash.replace(/^#\/?/, "") || "status";
    state.route = TITLES[hash] ? hash : "status";
    document.getElementById("page-title").textContent = TITLES[state.route];
    document.querySelectorAll(".nav-item").forEach((el) => {
      el.classList.toggle("active", el.getAttribute("data-route") === state.route);
    });
    // Main screen (status) is view-only without login; all other screens require auth
    // - unless the authorization is switched off (webui.auth_enabled = false).
    if (state.route !== "status" && !getToken()) {
      const info = await fetchHealth();
      if (info.auth_required) {
        openLoginModal();
        // Still attempt render so a successful login can refresh; 401 will re-prompt.
      }
    }
    try {
      if (state.route === "status") renderStatus();
      else if (state.route === "mailboxes") await renderMailboxes();
      else if (state.route === "archives") await renderArchives();
      else if (state.route === "logs") await renderLogs();
      else if (state.route === "llm") await renderLlm();
      else if (state.route === "settings") await renderSettings();
    } catch (e) { toast(e.message, "error"); }
  }

  window.addEventListener("hashchange", renderRoute);
  document.getElementById("btn-token-modal").onclick = () => {
    if (getToken()) logout();
    else openLoginModal();
  };
  updateAuthButton();
  if (!location.hash) location.hash = "#/status";

  const sock = new window.PMailWS(
    (msg) => {
      if (state.wsPaused) return;
      if (msg.type === "snapshot") state.liveLogs = msg.items || [];
      else if (msg.type === "log") state.liveLogs = state.liveLogs.concat([msg.record]).slice(-400);
      if (state.route === "status") renderStatus();
    },
    (up) => {
      state.wsConnected = up;
      if (state.route === "status") renderStatus();
    }
  );
  window.__pmailSock = sock;
  sock.connect();
  refreshStatus();
  setInterval(refreshStatus, 5000);
  renderRoute();
})();
