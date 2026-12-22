import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const DEFAULT_PRIMARY_URL = "https://family-quota-guard.bc1aude4mee.workers.dev";
const DEFAULT_BACKUP_URL = "https://family-quota-guard.b14meequota.workers.dev";

const app = new App({ name: "Family Quota Guard", version: "4.1.0" }, {});

const state = {
  tab: "member",
  snapshot: null,
  adminAuthed: false,
  adminOverview: null,
  editingId: null,
  showAddForm: false,
  statusMsg: "",
  errMsg: "",
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  if (!sec) return "—";
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return [d ? `${d}д` : "", h ? `${h}ч` : "", m || (!d && !h) ? `${m}м` : ""].filter(Boolean).join(" ");
}

function barCls(pct) {
  if (pct >= 100) return "danger";
  if (pct >= 80) return "warn";
  return "";
}

function modeText(m) {
  return {
    hard_block: "Жёсткий блок",
    heavy_only_block: "Только лёгкие",
    warn_only: "Предупреждения",
  }[m] || m;
}

async function callTool(name, args = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  return res?.structuredContent || {};
}

async function refreshMember() {
  try {
    const data = await callTool("get_member_snapshot", {});
    if (data && data.generatedAt) {
      state.snapshot = data;
      state.errMsg = "";
      if (data.connection?.isAdmin && state.tab === "admin" && !state.adminAuthed) {
        await tryAdminSession();
      }
      render();
    }
  } catch (e) {
    state.errMsg = String(e?.message || e);
    render();
  }
}

async function tryAdminSession() {
  const data = await callTool("admin_auth", {});
  if (data.authenticated) {
    state.adminAuthed = true;
    state.adminOverview = data.overview;
    state.errMsg = "";
  } else {
    state.adminAuthed = false;
  }
  render();
}

function renderQuotaCard(title, win, isAdminPool = false) {
  if (!win) return "";
  const pct = isAdminPool ? (win.familyPct ?? 0) : (win.personalPct ?? 0);
  const rem = isAdminPool ? (win.familyRemainingPct ?? 100) : (win.personalRemainingPct ?? 100);
  const isLive = win.quotaSource === "google_ls";
  const isStale = isLive && Boolean(win.stale);
  const badgeCls = barCls(isAdminPool ? pct : Math.max(pct, win.familyPct ?? 0));
  const updShort = win.liveUpdatedAt ? String(win.liveUpdatedAt).slice(5, 16).replace("T", " ") : "";
  const unattr = Number(win.unattributedPlanPct ?? 0);
  const statusPill = isStale
    ? `<span class="pill warn">Устарело</span>`
    : (isLive ? `<span class="pill live">Google Live</span>` : `<span class="pill">Ожидание LS</span>`);
  const footerLeft = isLive
    ? (isAdminPool && unattr > 0.1
        ? `Нераспр.: ${unattr}%${updShort ? ` · ${esc(updShort)}` : ""}`
        : (updShort ? `Обн.: ${esc(updShort)} UTC` : "Прямой съём Google"))
    : "Откройте Antigravity IDE";
  return `
    <div class="card">
      <div class="row between">
        <strong>${esc(title)}</strong>
        <div class="row" style="gap:4px">
          ${statusPill}
          <span class="pill ${badgeCls}">${isAdminPool ? `${rem}% ост.` : `Пул: ${win.familyRemainingPct ?? 100}% ост.`}</span>
        </div>
      </div>
      <div class="kpi-val mt6">${isAdminPool ? `${win.familyPct ?? 0}%` : `${win.planPct ?? 0}% <span class="sub">из ${win.sharePct ?? 50}% доли</span>`}</div>
      <div class="sub">${isAdminPool ? "израсходовано семьёй (Google)" : `личный лимит: ${win.personalPct ?? 0}% · общий пул Google: ${win.familyPct ?? 0}% исп.`}</div>
      <div class="bar-bg"><div class="bar-fill ${barCls(pct)}" style="width:${Math.min(100, pct)}%"></div></div>
      <div class="row between sub">
        <span>${footerLeft}</span>
        <span>Сброс: ${fmtDur(win.resetInSec)}</span>
      </div>
    </div>
  `;
}

function renderMemberTab() {
  const snap = state.snapshot;
  if (!snap) return `<div class="loading">Загрузка данных...</div>`;
  const acc = snap.account;
  if (!acc) {
    return `
      <div class="card">
        <div class="card-title">Вход в Family Quota Guard</div>
        <p class="sub mb8">${esc(snap.serverError || "Войдите по логину и паролю, который выдал администратор.")}</p>
        <button class="btn primary" id="goSetupBtn">Войти по логину и паролю</button>
      </div>
    `;
  }

  const devices = acc.devices || [];
  return `
    <div class="card">
      <div class="row between">
        <div>
          <strong>${esc(acc.displayName)}</strong> <span class="sub">(@${esc(acc.login || acc.id)})</span>
          <span class="pill ${acc.enabled ? "ok" : "danger"}">${acc.enabled ? "Активен" : "Пауза"}</span>
          <span class="pill">${modeText(acc.enforcementMode)}</span>
        </div>
        <div class="sub">${esc(acc.subscription?.planLabel || "Google AI Ultra (5x)")}</div>
      </div>
    </div>
    <div class="grid-2">
      ${renderQuotaCard("Gemini · 5 часов", acc.gemini?.session5h)}
      ${renderQuotaCard("Gemini · 7 дней", acc.gemini?.weekly7d)}
      ${renderQuotaCard("Claude / GPT · 5 часов", acc.claudeGpt?.session5h)}
      ${renderQuotaCard("Claude / GPT · 7 дней", acc.claudeGpt?.weekly7d)}
    </div>
    ${devices.length ? `
      <div class="card">
        <div class="card-title">Устройства аккаунта (${devices.length})</div>
        <table>
          <thead><tr><th>ПК</th><th>Gemini (5ч / 7д)</th><th>Claude (5ч / 7д)</th><th>Статус</th></tr></thead>
          <tbody>
            ${devices.map(d => `
              <tr>
                <td><strong>${esc(d.deviceName || d.hostname)}</strong><div class="sub">${esc(d.lastModel || "")}</div></td>
                <td>${d.gemini5h?.planPct ?? 0}% / ${d.gemini7d?.planPct ?? 0}%</td>
                <td>${d.claude5h?.planPct ?? 0}% / ${d.claude7d?.planPct ?? 0}%</td>
                <td><span class="pill ${d.enabled ? "ok" : "danger"}">${d.enabled ? "Активен" : "Пауза"}</span></td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    ` : ""}
  `;
}

function renderAdminTab() {
  if (!state.adminAuthed) {
    return `
      <div class="card">
        <div class="card-title">Вход администратора</div>
        <div class="mb8"><label>Логин</label><input id="admLoginIn" placeholder="admin" value="${esc(state.snapshot?.connection?.login || "admin")}" /></div>
        <div class="mb8"><label>Пароль</label><input id="admPassIn" type="password" placeholder="Пароль администратора" /></div>
        <button class="btn primary" id="admLoginBtn">Войти</button>
      </div>
    `;
  }

  const ov = state.adminOverview;
  if (!ov) return `<div class="loading">Загрузка админ-данных...</div>`;
  const fp = ov.familyPool || {};
  const sub = ov.subscription || {};
  const cl = ov.cluster || {};
  const accounts = ov.accounts || [];
  const editing = state.editingId ? accounts.find(a => a.id === state.editingId) : null;

  return `
    <div class="card">
      <div class="row between">
        <div>
          <strong>Общий пул семьи · ${esc(sub.planLabel || sub.plan)}</strong>
          <div class="sub">${sub.lastLsSyncAt ? `Google Live: ${esc(sub.lastLsSyncAt.slice(0,19).replace("T"," "))}` : "Ожидает синхронизации LS"}${sub.primaryGoogleEmail ? ` · ${esc(sub.primaryGoogleEmail)}` : ""}</div>
        </div>
        <div class="row">
          <button class="btn sm primary" id="admAddToggle">+ Участник</button>
          <button class="btn sm" id="admAutoLsBtn">Считать с Google</button>
          <button class="btn sm" id="admRefreshBtn">Обновить</button>
        </div>
      </div>
    </div>

    <div class="grid-2">
      ${renderQuotaCard("Семья Gemini · 5ч", fp.gemini?.session5h, true)}
      ${renderQuotaCard("Семья Gemini · 7д", fp.gemini?.weekly7d, true)}
      ${renderQuotaCard("Семья Claude/GPT · 5ч", fp.claudeGpt?.session5h, true)}
      ${renderQuotaCard("Семья Claude/GPT · 7д", fp.claudeGpt?.weekly7d, true)}
    </div>

    ${state.showAddForm ? `
      <div class="card">
        <div class="card-title">Новый участник семьи</div>
        <div class="grid-2 mb8">
          <div><label>Имя</label><input id="newAccName" placeholder="Напр. DELLSIN" /></div>
          <div><label>Логин</label><input id="newAccLogin" placeholder="dellsin" /></div>
          <div><label>Пароль</label><input id="newAccPass" type="text" placeholder="Минимум 4 символа" /></div>
          <div><label>Доля подписки (%)</label><input id="newAccPct" type="number" value="50" min="1" max="100" /></div>
          <div>
            <label>Режим</label>
            <select id="newAccMode">
              <option value="hard_block">Жёсткий блок (100%)</option>
              <option value="heavy_only_block">Только лёгкие модели</option>
              <option value="warn_only">Предупреждения</option>
            </select>
          </div>
        </div>
        <div class="row">
          <button class="btn primary sm" id="newAccSubmit">Создать</button>
          <button class="btn sm" id="newAccCancel">Отмена</button>
        </div>
      </div>
    ` : ""}

    ${editing ? `
      <div class="card">
        <div class="card-title">Настройка: ${esc(editing.displayName)} (@${esc(editing.login || editing.id)})</div>
        <div class="grid-2 mb8">
          <div><label>Логин</label><input id="edLogin" value="${esc(editing.login || editing.id)}" /></div>
          <div><label>Новый пароль (пусто = не менять)</label><input id="edPass" type="password" placeholder="Новый пароль" /></div>
          <div><label>Gemini 5ч (%)</label><input id="edG5" type="number" value="${editing.gemini5hPct}" min="0" max="100" /></div>
          <div><label>Gemini 7д (%)</label><input id="edG7" type="number" value="${editing.gemini7dPct}" min="0" max="100" /></div>
          <div><label>Claude 5ч (%)</label><input id="edC5" type="number" value="${editing.claude5hPct}" min="0" max="100" /></div>
          <div><label>Claude 7д (%)</label><input id="edC7" type="number" value="${editing.claude7dPct}" min="0" max="100" /></div>
          <div>
            <label>Режим</label>
            <select id="edMode">
              <option value="hard_block" ${editing.enforcementMode==="hard_block"?"selected":""}>Жёсткий блок</option>
              <option value="heavy_only_block" ${editing.enforcementMode==="heavy_only_block"?"selected":""}>Только лёгкие</option>
              <option value="warn_only" ${editing.enforcementMode==="warn_only"?"selected":""}>Предупреждения</option>
            </select>
          </div>
          <div>
            <label>Статус</label>
            <select id="edEnabled">
              <option value="1" ${editing.enabled?"selected":""}>Активен</option>
              <option value="0" ${!editing.enabled?"selected":""}>Пауза</option>
            </select>
          </div>
        </div>
        <div class="mb8" style="padding:8px;border:1px solid var(--border);border-radius:8px;">
          <div class="sub mb8"><strong>Потрачено вручную (% от общей подписки Google)</strong></div>
          <div class="grid-2 mb8">
            <div><label>G 5ч (%)</label><input id="edUsedG5" type="number" min="0" max="100" step="0.1" value="${editing.gemini?.session5h?.planPct ?? 0}" /></div>
            <div><label>G 7д (%)</label><input id="edUsedG7" type="number" min="0" max="100" step="0.1" value="${editing.gemini?.weekly7d?.planPct ?? 0}" /></div>
            <div><label>C 5ч (%)</label><input id="edUsedC5" type="number" min="0" max="100" step="0.1" value="${editing.claudeGpt?.session5h?.planPct ?? 0}" /></div>
            <div><label>C 7д (%)</label><input id="edUsedC7" type="number" min="0" max="100" step="0.1" value="${editing.claudeGpt?.weekly7d?.planPct ?? 0}" /></div>
          </div>
          <button class="btn sm primary" id="edSetUsageBtn">Задать расход %</button>
        </div>
        <div class="row between">
          <div class="row">
            <button class="btn sm" id="edResetBtn">Сбросить %</button>
            ${!editing.isAdmin ? `<button class="btn sm danger" id="edDeleteBtn">Удалить</button>` : ""}
          </div>
          <div class="row">
            <button class="btn sm" id="edCancelBtn">Отмена</button>
            <button class="btn sm primary" id="edSaveBtn">Сохранить</button>
          </div>
        </div>
        ${(editing.devices && editing.devices.length) ? `
          <div class="mt8">
            <div class="card-title">Устройства (${editing.devices.length})</div>
            <table>
              <thead><tr><th>ПК</th><th>G 5ч/7д</th><th>C 5ч/7д</th><th></th></tr></thead>
              <tbody>
                ${editing.devices.map(d => `
                  <tr>
                    <td><strong>${esc(d.deviceName || d.hostname)}</strong> ${!d.enabled ? '<span class="pill danger">Пауза</span>' : ""}</td>
                    <td>${d.gemini5h?.planPct ?? 0}% / ${d.gemini7d?.planPct ?? 0}%</td>
                    <td>${d.claude5h?.planPct ?? 0}% / ${d.claude7d?.planPct ?? 0}%</td>
                    <td class="row">
                      <button class="btn sm" data-dev-toggle="${esc(d.deviceId)}" data-dev-en="${d.enabled ? "0" : "1"}">${d.enabled ? "Пауза" : "Вкл"}</button>
                      <button class="btn sm danger" data-dev-del="${esc(d.deviceId)}">Удал.</button>
                    </td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        ` : ""}
      </div>
    ` : ""}

    <div class="card">
      <div class="card-title">Участники (${accounts.length})</div>
      <table>
        <thead><tr><th>Имя / Логин</th><th>Gemini (5ч · 7д)</th><th>Claude/GPT (5ч · 7д)</th><th>Режим</th><th></th></tr></thead>
        <tbody>
          ${accounts.map(a => {
            const g5 = a.gemini.session5h, g7 = a.gemini.weekly7d;
            const c5 = a.claudeGpt.session5h, c7 = a.claudeGpt.weekly7d;
            return `
            <tr>
              <td><strong>${esc(a.displayName)}</strong> ${!a.enabled ? '<span class="pill danger">Пауза</span>' : ""}<div class="sub">@${esc(a.login || a.id)} · ${a.deviceCount ?? 0} ПК</div></td>
              <td>
                <div class="w-block"><div>5ч: <strong>${g5.planPct}%</strong> <span class="sub">(${g5.personalPct}% личн.)</span></div><div class="bar-bg sm"><div class="bar-fill ${barCls(g5.personalPct)}" style="width:${Math.min(100, g5.personalPct)}%"></div></div></div>
                <div class="w-block"><div>7д: <strong>${g7.planPct}%</strong> <span class="sub">(${g7.personalPct}% личн.)</span></div><div class="bar-bg sm"><div class="bar-fill ${barCls(g7.personalPct)}" style="width:${Math.min(100, g7.personalPct)}%"></div></div></div>
              </td>
              <td>
                <div class="w-block"><div>5ч: <strong>${c5.planPct}%</strong> <span class="sub">(${c5.personalPct}% личн.)</span></div><div class="bar-bg sm"><div class="bar-fill ${barCls(c5.personalPct)}" style="width:${Math.min(100, c5.personalPct)}%"></div></div></div>
                <div class="w-block"><div>7д: <strong>${c7.planPct}%</strong> <span class="sub">(${c7.personalPct}% личн.)</span></div><div class="bar-bg sm"><div class="bar-fill ${barCls(c7.personalPct)}" style="width:${Math.min(100, c7.personalPct)}%"></div></div></div>
              </td>
              <td><span class="pill">${modeText(a.enforcementMode)}</span></td>
              <td><button class="btn sm" data-edit-id="${esc(a.id)}">Изм.</button></td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    </div>

    <div class="card">
      <div class="card-title">Резервный сервер и быстрый перескок на ВМ</div>
      <div class="mb8"><label>1 Резервный сервер (URL зеркала)</label><input id="clBackupUrl" value="${esc(cl.backupServerUrl || "")}" placeholder="${DEFAULT_BACKUP_URL}" /></div>
      <div class="mb8"><label>Перенаправить всех клиентов на новый сервер / ВМ (redirectServerUrl)</label><input id="clRedirectUrl" value="${esc(cl.redirectServerUrl || "")}" placeholder="Оставьте пустым или укажите https://vm.example.com" /></div>
      <div class="row between">
        <span class="sub">${cl.lastMirrorAt ? `Зеркало: ${esc(cl.lastMirrorStatus || "ok")} (${esc(cl.lastMirrorAt.slice(0,19).replace("T"," "))})` : "Зеркало ещё не отправлялось"}</span>
        <div class="row">
          <button class="btn sm" id="clSaveBtn">Сохранить</button>
          <button class="btn sm primary" id="clSyncNowBtn">Синхронизировать резерв</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">Дистанционное обновление плагина (v4.1+)</div>
      <div class="sub mb8">${cl.pluginUpdate?.latestVersion ? `Целевая версия: <strong>v${esc(cl.pluginUpdate.latestVersion)}</strong> · ${cl.pluginUpdate.enabled ? "Раздаётся всем" : "На паузе"} · SHA: <code>${esc((cl.pluginUpdate.sha256||"—").slice(0,12))}…</code>` : "Ещё не опубликовано — нажмите кнопку ниже."}</div>
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <button class="btn sm primary" id="puPublishBtn">Выкатить свежий релиз с GitHub</button>
        <button class="btn sm" id="puToggleBtn">${cl.pluginUpdate?.enabled ? "Пауза" : "Включить"}</button>
      </div>
    </div>
  `;
}

function renderSetupTab() {
  const conn = state.snapshot?.connection || {};
  const upd = state.snapshot?.updateStatus || {};
  const primaryUrl = conn.primaryServerUrl || conn.serverUrl || DEFAULT_PRIMARY_URL;
  const backupUrl = conn.backupServerUrl || DEFAULT_BACKUP_URL;
  return `
    <div class="card">
      <div class="card-title">${conn.login ? `Вход выполнен: @${esc(conn.login)}` : "Вход по логину и паролю"}</div>
      <div class="sub mb8">Активный сервер: <code>${esc(conn.serverUrl || primaryUrl)}</code> · Версия: <strong>v${esc(conn.pluginVersion || upd.installedVersion || "4.1.0")}</strong></div>
      <div class="mb8"><label>Логин</label><input id="loginUserIn" value="${esc(conn.login || "")}" placeholder="Например: admin или dellsin" /></div>
      <div class="mb8"><label>Пароль</label><input id="loginPassIn" type="password" placeholder="Введите пароль" /></div>
      <details class="mb8">
        <summary class="sub">Серверы (Основной + 1 Резервный) и обновления</summary>
        <div class="mt6 mb8"><label>Основной сервер</label><input id="cfgUrl" value="${esc(primaryUrl)}" /></div>
        <div class="mb8"><label>Резервный сервер</label><input id="cfgBackup" value="${esc(backupUrl)}" /></div>
        <div class="mb8">
          <label>При недоступности сервера</label>
          <select id="cfgOffline">
            <option value="use_cache" ${conn.offlineBehavior==="use_cache"?"selected":""}>Локальный кэш (рекомендуется)</option>
            <option value="fail_closed" ${conn.offlineBehavior==="fail_closed"?"selected":""}>Блокировать</option>
            <option value="fail_open" ${conn.offlineBehavior==="fail_open"?"selected":""}>Разрешать</option>
          </select>
        </div>
        <div class="row between mb8">
          <label style="margin:0"><input type="checkbox" id="cfgAutoUpdate" ${conn.autoUpdate!==false?"checked":""} /> Автообновление по команде админа</label>
          <button class="btn sm" id="updNowBtn">${upd.updateAvailable ? `Обновить до v${esc(upd.latestVersion)}` : "Проверить обновление"}</button>
        </div>
      </details>
      <div class="row between">
        <button class="btn primary" id="clientLoginBtn">Войти и подключить</button>
        ${conn.hasAccountToken ? `<button class="btn sm danger" id="clientLogoutBtn">Выйти</button>` : ""}
      </div>
      <p class="sub mt8">Web-панель в браузере: <code>${esc(conn.serverUrl || primaryUrl)}/</code></p>
    </div>
  `;
}

function render() {
  const root = document.getElementById("root");
  const online = Boolean(state.snapshot?.online);
  const upd = state.snapshot?.updateStatus || {};
  const conn = state.snapshot?.connection || {};
  let body = "";
  if (state.tab === "member") body = renderMemberTab();
  else if (state.tab === "admin") body = renderAdminTab();
  else body = renderSetupTab();

  const updBanner = upd.restartRequired
    ? `<div class="card" style="border-color:#22c55e;color:#22c55e">Плагин обновлён до <strong>v${esc(upd.installedVersion)}</strong> — перезапустите Antigravity, чтобы применить новый UI.</div>`
    : (upd.updateAvailable
      ? `<div class="card row between" style="border-color:#eab308"><span>Доступно обновление <strong>v${esc(upd.latestVersion)}</strong> (сейчас v${esc(upd.installedVersion)})</span><button class="btn sm primary" id="updBannerBtn">Обновить</button></div>`
      : "");

  root.innerHTML = `
    <div class="header">
      <div class="title-wrap">
        <span class="pulse ${online ? "" : "off"}"></span>
        <div>
          <div class="title">Family Quota Guard v${esc(conn.pluginVersion || "4.1.0")}</div>
          <div class="sub">${online ? "Google Live · на связи" : "Офлайн / не выполнен вход"}</div>
        </div>
      </div>
      <div class="row">
        <button class="btn sm" id="refNowBtn">Обновить</button>
      </div>
    </div>

    <div class="tabs">
      <button class="tab ${state.tab==="member"?"active":""}" data-tab="member">Мой лимит</button>
      <button class="tab ${state.tab==="admin"?"active":""}" data-tab="admin">Админ-панель</button>
      <button class="tab ${state.tab==="setup"?"active":""}" data-tab="setup">Вход</button>
    </div>

    ${updBanner}
    ${state.errMsg ? `<div class="card" style="border-color:#ef4444;color:#ef4444">${esc(state.errMsg)}</div>` : ""}
    ${state.statusMsg ? `<div class="card" style="border-color:#22c55e;color:#22c55e">${esc(state.statusMsg)}</div>` : ""}
    ${body}
  `;

  root.querySelectorAll("[data-tab]").forEach((el) => {
    el.onclick = async () => {
      state.tab = el.dataset.tab;
      state.statusMsg = "";
      state.errMsg = "";
      if (state.tab === "admin" && state.snapshot?.connection?.isAdmin && !state.adminAuthed) {
        await tryAdminSession();
        return;
      }
      render();
    };
  });

  const refBtn = document.getElementById("refNowBtn");
  if (refBtn) refBtn.onclick = () => refreshMember();
  const goSetup = document.getElementById("goSetupBtn");
  if (goSetup) goSetup.onclick = () => { state.tab = "setup"; render(); };

  const clLoginBtn = document.getElementById("clientLoginBtn");
  if (clLoginBtn) {
    clLoginBtn.onclick = async () => {
      const login = document.getElementById("loginUserIn").value.trim();
      const password = document.getElementById("loginPassIn").value;
      const serverUrl = document.getElementById("cfgUrl")?.value.trim() || DEFAULT_PRIMARY_URL;
      const backupServerUrl = document.getElementById("cfgBackup")?.value.trim() || "";
      const res = await callTool("client_login", { login, password, serverUrl, backupServerUrl });
      if (res.ok) {
        state.snapshot = res.snapshot;
        state.statusMsg = "Вход выполнен";
        state.errMsg = "";
        if (res.isAdmin && res.overview) {
          state.adminAuthed = true;
          state.adminOverview = res.overview;
        }
        state.tab = "member";
      } else {
        state.errMsg = res.error || "Ошибка входа";
      }
      render();
    };
  }
  const clLogoutBtn = document.getElementById("clientLogoutBtn");
  if (clLogoutBtn) {
    clLogoutBtn.onclick = async () => {
      const res = await callTool("client_logout", {});
      state.snapshot = res.snapshot;
      state.adminAuthed = false;
      state.adminOverview = null;
      state.statusMsg = "Выход выполнен";
      render();
    };
  }

  const admLoginBtn = document.getElementById("admLoginBtn");
  if (admLoginBtn) {
    admLoginBtn.onclick = async () => {
      const login = document.getElementById("admLoginIn").value.trim();
      const password = document.getElementById("admPassIn").value;
      const res = await callTool("admin_auth", { login, password });
      if (res.authenticated) {
        state.adminAuthed = true;
        state.adminOverview = res.overview;
        state.errMsg = "";
      } else {
        state.errMsg = res.error || "Ошибка входа";
      }
      render();
    };
  }
  const admRefreshBtn = document.getElementById("admRefreshBtn");
  if (admRefreshBtn) {
    admRefreshBtn.onclick = async () => {
      const res = await callTool("admin_get_overview", {});
      if (res.overview) state.adminOverview = res.overview;
      render();
    };
  }
  const admAutoLsBtn = document.getElementById("admAutoLsBtn");
  if (admAutoLsBtn) {
    admAutoLsBtn.onclick = async () => {
      const res = await callTool("admin_auto_calibrate_ls", {});
      if (res.ok && res.overview) {
        state.adminOverview = res.overview;
        state.statusMsg = "Актуальные % получены напрямую от Google";
        state.errMsg = "";
      } else {
        state.errMsg = res.error || "Не удалось прочитать Google LS";
      }
      render();
    };
  }
  const admAddToggle = document.getElementById("admAddToggle");
  if (admAddToggle) admAddToggle.onclick = () => { state.showAddForm = !state.showAddForm; render(); };
  const newAccCancel = document.getElementById("newAccCancel");
  if (newAccCancel) newAccCancel.onclick = () => { state.showAddForm = false; render(); };
  const newAccSubmit = document.getElementById("newAccSubmit");
  if (newAccSubmit) {
    newAccSubmit.onclick = async () => {
      const pct = Number(document.getElementById("newAccPct").value || 50);
      const res = await callTool("admin_create_account", {
        displayName: document.getElementById("newAccName").value.trim(),
        login: document.getElementById("newAccLogin").value.trim(),
        password: document.getElementById("newAccPass").value,
        gemini5hPct: pct, gemini7dPct: pct, claude5hPct: pct, claude7dPct: pct,
        enforcementMode: document.getElementById("newAccMode").value,
      });
      if (res.ok) {
        state.adminOverview = res.overview;
        state.showAddForm = false;
        state.statusMsg = `Создан @${res.account?.login}`;
        state.errMsg = "";
      } else {
        state.errMsg = res.error || "Ошибка создания";
      }
      render();
    };
  }

  root.querySelectorAll("[data-edit-id]").forEach((b) => {
    b.onclick = () => { state.editingId = b.dataset.editId; render(); };
  });
  const edCancelBtn = document.getElementById("edCancelBtn");
  if (edCancelBtn) edCancelBtn.onclick = () => { state.editingId = null; render(); };
  const edSaveBtn = document.getElementById("edSaveBtn");
  if (edSaveBtn) {
    edSaveBtn.onclick = async () => {
      const payload = {
        accountId: state.editingId,
        login: document.getElementById("edLogin").value.trim(),
        gemini5hPct: Number(document.getElementById("edG5").value),
        gemini7dPct: Number(document.getElementById("edG7").value),
        claude5hPct: Number(document.getElementById("edC5").value),
        claude7dPct: Number(document.getElementById("edC7").value),
        enforcementMode: document.getElementById("edMode").value,
        enabled: document.getElementById("edEnabled").value === "1",
      };
      const pw = document.getElementById("edPass").value;
      if (pw) payload.password = pw;
      const res = await callTool("admin_update_account", payload);
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      state.statusMsg = res.ok ? "Сохранено" : "";
      if (!res.ok) state.errMsg = res.error || "Ошибка";
      render();
    };
  }
  const edSetUsageBtn = document.getElementById("edSetUsageBtn");
  if (edSetUsageBtn) {
    edSetUsageBtn.onclick = async () => {
      const parseOpt = (id) => {
        const raw = document.getElementById(id).value.trim();
        return raw === "" ? null : Number(raw);
      };
      const res = await callTool("admin_set_usage", {
        accountId: state.editingId,
        gemini5hPlanPct: parseOpt("edUsedG5"),
        gemini7dPlanPct: parseOpt("edUsedG7"),
        claude5hPlanPct: parseOpt("edUsedC5"),
        claude7dPlanPct: parseOpt("edUsedC7"),
      });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = res.ok ? "Расход % обновлён" : "";
      if (!res.ok) state.errMsg = res.error || "Ошибка";
      state.editingId = null;
      render();
    };
  }
  const edResetBtn = document.getElementById("edResetBtn");
  if (edResetBtn) {
    edResetBtn.onclick = async () => {
      const res = await callTool("admin_reset_usage", { accountId: state.editingId, bucket: "both" });
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      render();
    };
  }
  const edDeleteBtn = document.getElementById("edDeleteBtn");
  if (edDeleteBtn) {
    edDeleteBtn.onclick = async () => {
      const res = await callTool("admin_delete_account", { accountId: state.editingId });
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      render();
    };
  }
  root.querySelectorAll("[data-dev-toggle]").forEach((btn) => {
    btn.onclick = async () => {
      const res = await callTool("admin_update_device", {
        accountId: state.editingId,
        deviceId: btn.dataset.devToggle,
        enabled: btn.dataset.devEn === "1",
      });
      if (res.overview) state.adminOverview = res.overview;
      render();
    };
  });
  root.querySelectorAll("[data-dev-del]").forEach((btn) => {
    btn.onclick = async () => {
      const res = await callTool("admin_delete_device", {
        accountId: state.editingId,
        deviceId: btn.dataset.devDel,
      });
      if (res.overview) state.adminOverview = res.overview;
      render();
    };
  });
  const clSaveBtn = document.getElementById("clSaveBtn");
  if (clSaveBtn) {
    clSaveBtn.onclick = async () => {
      const res = await callTool("admin_update_cluster", {
        backupServerUrl: document.getElementById("clBackupUrl").value.trim(),
        redirectServerUrl: document.getElementById("clRedirectUrl").value.trim(),
        syncNow: false,
      });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = res.ok ? "Настройки серверов сохранены" : "";
      if (!res.ok) state.errMsg = res.error || "Ошибка";
      render();
    };
  }
  const clSyncNowBtn = document.getElementById("clSyncNowBtn");
  if (clSyncNowBtn) {
    clSyncNowBtn.onclick = async () => {
      const res = await callTool("admin_update_cluster", {
        backupServerUrl: document.getElementById("clBackupUrl").value.trim(),
        redirectServerUrl: document.getElementById("clRedirectUrl").value.trim(),
        syncNow: true,
      });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = res.mirrorResult?.ok ? "Резервный сервер синхронизирован" : (res.mirrorResult?.status || "Сохранено");
      render();
    };
  }
  const doApplyUpdate = async () => {
    state.statusMsg = "Проверка и загрузка обновления...";
    state.errMsg = "";
    render();
    const res = await callTool("check_and_apply_update", { force: true });
    if (res.updateStatus && state.snapshot) state.snapshot.updateStatus = res.updateStatus;
    if (res.updated) {
      state.statusMsg = `Обновлено до v${res.installedVersion} — перезапустите Antigravity!`;
      state.errMsg = "";
    } else if (res.ok) {
      state.statusMsg = res.skipped === "up_to_date" ? "У вас уже установлена последняя версия" : "Обновление не требуется";
      state.errMsg = "";
    } else {
      state.statusMsg = "";
      state.errMsg = res.error || "Ошибка обновления";
    }
    render();
  };
  const updNowBtn = document.getElementById("updNowBtn");
  if (updNowBtn) updNowBtn.onclick = doApplyUpdate;
  const updBannerBtn = document.getElementById("updBannerBtn");
  if (updBannerBtn) updBannerBtn.onclick = doApplyUpdate;
  const cfgAutoUpdate = document.getElementById("cfgAutoUpdate");
  if (cfgAutoUpdate) {
    cfgAutoUpdate.onchange = async () => {
      const res = await callTool("save_client_config", { autoUpdate: cfgAutoUpdate.checked });
      if (res?.generatedAt) state.snapshot = res;
      state.statusMsg = cfgAutoUpdate.checked ? "Автообновление включено" : "Автообновление выключено";
      render();
    };
  }
  const puPublishBtn = document.getElementById("puPublishBtn");
  if (puPublishBtn) {
    puPublishBtn.onclick = async () => {
      state.statusMsg = "Загружаю последний релиз с GitHub...";
      state.errMsg = "";
      render();
      const res = await callTool("admin_publish_plugin_update", { enabled: true });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = res.ok ? `Обновление v${res.cluster?.pluginUpdate?.latestVersion || ""} опубликовано для всех!` : "";
      if (!res.ok) state.errMsg = res.error || "Ошибка публикации";
      render();
    };
  }
  const puToggleBtn = document.getElementById("puToggleBtn");
  if (puToggleBtn) {
    puToggleBtn.onclick = async () => {
      const curEn = Boolean(state.adminOverview?.cluster?.pluginUpdate?.enabled);
      const res = await callTool("admin_publish_plugin_update", { pluginUpdate: { enabled: !curEn } });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = res.ok ? (!curEn ? "Автообновление включено" : "Автообновление на паузе") : "";
      if (!res.ok) state.errMsg = res.error || "Ошибка";
      render();
    };
  }
}

app.ontoolinput = ({ arguments: args }) => {
  if (args?.tab && ["member", "admin", "setup"].includes(args.tab)) state.tab = args.tab;
};
app.ontoolresult = (res) => {
  const sc = res?.structuredContent;
  if (sc && sc.generatedAt) {
    state.snapshot = sc;
    render();
  }
};
app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function boot() {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!state.snapshot) await refreshMember();
}

boot();
