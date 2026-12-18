import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "Family Quota Guard", version: "1.0.0" }, {});

const state = {
  tab: "member",
  autoRefresh: true,
  snapshot: null,
  adminAuthed: false,
  adminTokenDraft: "",
  adminOverview: null,
  editingId: null,
  showAddForm: false,
  createdTokenInfo: null,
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
      if (data.connection?.hasStoredAdminToken && state.tab === "admin" && !state.adminAuthed) {
        await tryAdminLogin("", false);
      }
      render();
    }
  } catch (e) {
    state.errMsg = String(e?.message || e);
    render();
  }
}

async function tryAdminLogin(token, remember) {
  const data = await callTool("admin_auth", { adminToken: token, remember });
  if (data.authenticated) {
    state.adminAuthed = true;
    state.adminOverview = data.overview;
    if (token) state.adminTokenDraft = token;
    state.errMsg = "";
  } else {
    state.adminAuthed = false;
    state.errMsg = data.error || "Ошибка авторизации";
  }
  render();
}

function renderQuotaCard(title, win, isAdminPool = false) {
  if (!win) return "";
  const pct = isAdminPool ? win.familyPct : win.personalPct;
  const rem = isAdminPool ? win.familyRemainingPct : win.personalRemainingPct;
  const used = isAdminPool ? win.familyUsedUnits : win.usedUnits;
  const lim = isAdminPool ? win.familyLimitUnits : win.personalLimitUnits;
  return `
    <div class="card">
      <div class="row between">
        <strong>${esc(title)}</strong>
        <span class="pill ${barCls(pct)}">${rem}% ост.</span>
      </div>
      <div class="kpi-val mt6">${pct}% <span class="sub">использовано</span></div>
      <div class="bar-bg"><div class="bar-fill ${barCls(pct)}" style="width:${Math.min(100, pct)}%"></div></div>
      <div class="row between sub">
        <span>${used} / ${lim} u ${!isAdminPool ? `(квота ${win.sharePct}%)` : ""}</span>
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
        <div class="card-title">Плагин ещё не подключён</div>
        <p class="sub mb8">${esc(snap.serverError || "Укажите URL сервера и Account Token во вкладке «Подключение».")}</p>
        <button class="btn primary" id="goSetupBtn">Перейти к подключению</button>
      </div>
    `;
  }

  const models = [
    ...(acc.gemini?.session5h?.byModel || []),
    ...(acc.claudeGpt?.session5h?.byModel || []),
  ].sort((a, b) => b.units - a.units).slice(0, 6);

  return `
    <div class="card">
      <div class="row between">
        <div>
          <strong>${esc(acc.displayName)}</strong>
          <span class="pill ${acc.enabled ? "ok" : "danger"}">${acc.enabled ? "Активен" : "Приостановлен"}</span>
          <span class="pill">${modeText(acc.enforcementMode)}</span>
        </div>
        <div class="sub">${esc(acc.subscription?.planLabel || "Ultra 5x")}</div>
      </div>
    </div>
    <div class="grid-2">
      ${renderQuotaCard("Gemini · 5 часов", acc.gemini?.session5h)}
      ${renderQuotaCard("Gemini · 7 дней", acc.gemini?.weekly7d)}
      ${renderQuotaCard("Claude / GPT · 5 часов", acc.claudeGpt?.session5h)}
      ${renderQuotaCard("Claude / GPT · 7 дней", acc.claudeGpt?.weekly7d)}
    </div>
    ${models.length ? `
      <div class="card">
        <div class="card-title">Расход по моделям (текущее окно 5ч)</div>
        <table>
          <thead><tr><th>Модель</th><th>Вызовы</th><th>Токены</th><th>Units</th></tr></thead>
          <tbody>
            ${models.map(m => `<tr><td>${esc(m.model)}</td><td>${m.calls}</td><td>${m.tokens.toLocaleString()}</td><td>${m.units}</td></tr>`).join("")}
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
        <div class="card-title">Вход в Админ-панель</div>
        <p class="sub mb8">Введите Admin Token (из <code>admin-bootstrap.json</code>) или настроенный PIN-код.</p>
        <div class="mb8"><input id="admTokenIn" type="password" placeholder="fqg_adm_... или PIN" value="${esc(state.adminTokenDraft)}" /></div>
        <div class="row between">
          <label class="row" style="margin:0"><input id="admRemChk" type="checkbox" style="width:auto" checked /> Запомнить на этом ПК</label>
          <button class="btn primary" id="admLoginBtn">Войти</button>
        </div>
      </div>
    `;
  }

  const ov = state.adminOverview;
  if (!ov) return `<div class="loading">Загрузка админ-данных...</div>`;
  const fp = ov.familyPool || {};
  const sub = ov.subscription || {};
  const accounts = ov.accounts || [];
  const editing = state.editingId ? accounts.find(a => a.id === state.editingId) : null;

  return `
    <div class="card">
      <div class="row between">
        <div>
          <strong>Общий пул семьи (${esc(sub.planLabel || sub.plan)})</strong>
          <div class="sub">Калибровка: ${sub.calibrated ? "По реальным данным" : "Базовая (Ultra 5x)"}</div>
        </div>
        <div class="row">
          <button class="btn sm primary" id="admAddToggle">+ Участник</button>
          <button class="btn sm" id="admRefreshBtn">Обновить</button>
          <button class="btn sm danger" id="admLogoutBtn">Выйти</button>
        </div>
      </div>
    </div>

    <div class="grid-2">
      ${renderQuotaCard("Семья Gemini · 5ч", fp.gemini?.session5h, true)}
      ${renderQuotaCard("Семья Claude/GPT · 5ч", fp.claudeGpt?.session5h, true)}
    </div>

    ${state.createdTokenInfo ? `
      <div class="card" style="border-color:#22c55e">
        <div class="row between"><strong style="color:#22c55e">Новый токен (${esc(state.createdTokenInfo.id)})</strong><button class="btn sm" id="closeTokBtn">Скрыть</button></div>
        <div class="code mt6">${esc(state.createdTokenInfo.token)}</div>
      </div>
    ` : ""}

    ${state.showAddForm ? `
      <div class="card">
        <div class="card-title">Новый участник семьи</div>
        <div class="grid-2 mb8">
          <div><label>Имя</label><input id="newAccName" placeholder="Напр. Брат" /></div>
          <div><label>Доля подписки (%)</label><input id="newAccPct" type="number" value="50" min="1" max="100" /></div>
          <div>
            <label>Режим ограничения</label>
            <select id="newAccMode">
              <option value="hard_block">Жёсткий блок (100%)</option>
              <option value="heavy_only_block">Только лёгкие модели</option>
              <option value="warn_only">Только предупреждения</option>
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
        <div class="card-title">Настройка: ${esc(editing.displayName)}</div>
        <div class="grid-2 mb8">
          <div><label>Gemini 5ч (%)</label><input id="edG5" type="number" value="${editing.gemini5hPct}" min="0" max="100" /></div>
          <div><label>Gemini 7д (%)</label><input id="edG7" type="number" value="${editing.gemini7dPct}" min="0" max="100" /></div>
          <div><label>Claude 5ч (%)</label><input id="edC5" type="number" value="${editing.claude5hPct}" min="0" max="100" /></div>
          <div><label>Claude 7д (%)</label><input id="edC7" type="number" value="${editing.claude7dPct}" min="0" max="100" /></div>
          <div>
            <label>Режим</label>
            <select id="edMode">
              <option value="hard_block" ${editing.enforcementMode==="hard_block"?"selected":""}>Жёсткий блок</option>
              <option value="heavy_only_block" ${editing.enforcementMode==="heavy_only_block"?"selected":""}>Только лёгкие модели</option>
              <option value="warn_only" ${editing.enforcementMode==="warn_only"?"selected":""}>Только предупреждения</option>
            </select>
          </div>
          <div>
            <label>Статус</label>
            <select id="edEnabled">
              <option value="1" ${editing.enabled?"selected":""}>Активен</option>
              <option value="0" ${!editing.enabled?"selected":""}>Приостановлен</option>
            </select>
          </div>
        </div>
        <div class="row between">
          <div class="row">
            <button class="btn sm" id="edResetBtn">Сбросить счётчик</button>
            <button class="btn sm" id="edRotateBtn">Новый токен</button>
            ${!editing.isAdmin ? `<button class="btn sm danger" id="edDeleteBtn">Удалить</button>` : ""}
          </div>
          <div class="row">
            <button class="btn sm" id="edCancelBtn">Отмена</button>
            <button class="btn sm primary" id="edSaveBtn">Сохранить</button>
          </div>
        </div>
      </div>
    ` : ""}

    <div class="card">
      <div class="card-title">Участники (${accounts.length})</div>
      <table>
        <thead><tr><th>Имя</th><th>Gemini 5ч</th><th>Claude 5ч</th><th>Режим</th><th></th></tr></thead>
        <tbody>
          ${accounts.map(a => `
            <tr>
              <td><strong>${esc(a.displayName)}</strong> ${!a.enabled ? '<span class="pill danger">Пауза</span>' : ""}</td>
              <td>${a.gemini.session5h.personalPct}% / ${a.gemini5hPct}%</td>
              <td>${a.claudeGpt.session5h.personalPct}% / ${a.claude5hPct}%</td>
              <td><span class="pill">${modeText(a.enforcementMode)}</span></td>
              <td><button class="btn sm" data-edit-id="${esc(a.id)}">Изм.</button></td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    </div>

    <div class="card">
      <div class="card-title">Калибровка по реальному остатку (Settings / /usage)</div>
      <div class="row mb8" style="gap:6px">
        <span class="pill">Gemini 5ч: точность ${fp.gemini?.session5h?.confidence ?? 0}% (${fp.gemini?.session5h?.sampleCount ?? 0} зам.)</span>
        <span class="pill">Claude 5ч: точность ${fp.claudeGpt?.session5h?.confidence ?? 0}% (${fp.claudeGpt?.session5h?.sampleCount ?? 0} зам.)</span>
        ${(fp.gemini?.session5h?.baselineOffsetUnits > 0 || fp.claudeGpt?.session5h?.baselineOffsetUnits > 0) ? `<span class="pill warn">Смещение: G +${fp.gemini?.session5h?.baselineOffsetUnits ?? 0}u · C +${fp.claudeGpt?.session5h?.baselineOffsetUnits ?? 0}u</span>` : ""}
      </div>
      <div class="mb8">
        <label class="row" style="margin:0"><input id="admAutoCalChk" type="checkbox" style="width:auto" ${(sub.autoCalibrateOnExhausted ?? true) ? "checked" : ""} /> Автокалибровка при реальном лимите Google (429)</label>
      </div>
      <div class="mb8">
        <textarea id="admUsageText" rows="2" placeholder="Вставьте вывод /usage или напишите: Gemini: 72% 3ч 40м, Claude: 95% 4ч 50м"></textarea>
      </div>
      <div class="row mb8">
        <button class="btn sm primary" id="admCalTextBtn">Откалибровать по тексту</button>
        <select id="admPlanSel" style="width:auto">
          <option value="ultra_5x" ${sub.plan==="ultra_5x"?"selected":""}>Ultra 5x</option>
          <option value="ultra_20x" ${sub.plan==="ultra_20x"?"selected":""}>Ultra 20x</option>
          <option value="pro" ${sub.plan==="pro"?"selected":""}>Pro</option>
          <option value="custom" ${sub.plan==="custom"?"selected":""}>Custom</option>
        </select>
        <button class="btn sm" id="admPlanBtn">Применить план</button>
      </div>
      <div class="grid-2 mb8">
        <div>
          <label>Пул</label>
          <select id="admCalBucket"><option value="gemini">Gemini</option><option value="claudeGpt">Claude / GPT</option></select>
        </div>
        <div><label>Остаток 5ч (%)</label><input id="admCalRem5" type="number" min="0" max="99.9" step="0.1" placeholder="напр. 72" /></div>
        <div><label>Сброс 5ч (напр. 3ч 40м)</label><input id="admCalRes5" placeholder="3ч 40м" /></div>
        <div><label>Остаток 7д (%)</label><input id="admCalRem7" type="number" min="0" max="99.9" step="0.1" placeholder="напр. 88" /></div>
      </div>
      <div class="row">
        <button class="btn sm primary" id="admCalManBtn">Откалибровать</button>
        <button class="btn sm danger" id="admCalResetBtn">Сбросить калибровку</button>
      </div>
    </div>
  `;
}

function renderSetupTab() {
  const conn = state.snapshot?.connection || {};
  return `
    <div class="card">
      <div class="card-title">Подключение к серверу Family Quota Guard</div>
      <div class="mb8">
        <label>URL сервера</label>
        <input id="cfgUrl" value="${esc(conn.serverUrl || "http://127.0.0.1:8787")}" placeholder="http://192.168.1.10:8787" />
      </div>
      <div class="mb8">
        <label>Account Token (текущий: ${esc(conn.accountTokenPreview || "не задан")})</label>
        <input id="cfgTok" type="password" placeholder="Оставьте пустым, чтобы не менять" />
      </div>
      <div class="mb8">
        <label>Поведение при недоступности сервера</label>
        <select id="cfgOffline">
          <option value="use_cache" ${conn.offlineBehavior==="use_cache"?"selected":""}>Локальный кэш (рекомендуется)</option>
          <option value="fail_closed" ${conn.offlineBehavior==="fail_closed"?"selected":""}>Блокировать без сервера</option>
          <option value="fail_open" ${conn.offlineBehavior==="fail_open"?"selected":""}>Разрешать без сервера</option>
        </select>
      </div>
      <button class="btn primary" id="cfgSaveBtn">Сохранить и проверить</button>
      <p class="sub mt8">Web Админ-панель для браузера: <code>${esc(conn.serverUrl || "http://127.0.0.1:8787")}/</code></p>
    </div>
  `;
}

function render() {
  const root = document.getElementById("root");
  const online = Boolean(state.snapshot?.online);
  let body = "";
  if (state.tab === "member") body = renderMemberTab();
  else if (state.tab === "admin") body = renderAdminTab();
  else body = renderSetupTab();

  root.innerHTML = `
    <div class="header">
      <div class="title-wrap">
        <span class="pulse ${online ? "" : "off"}"></span>
        <div>
          <div class="title">Family Quota Guard</div>
          <div class="sub">${online ? "Сервер подключён" : "Офлайн / не настроено"}</div>
        </div>
      </div>
      <div class="row">
        <button class="btn sm" id="autoRefBtn">${state.autoRefresh ? "Авто: ВКЛ" : "Авто: ВЫКЛ"}</button>
        <button class="btn sm" id="refNowBtn">Обновить</button>
      </div>
    </div>

    <div class="tabs">
      <button class="tab ${state.tab==="member"?"active":""}" data-tab="member">Мой лимит</button>
      <button class="tab ${state.tab==="admin"?"active":""}" data-tab="admin">Админ-панель</button>
      <button class="tab ${state.tab==="setup"?"active":""}" data-tab="setup">Подключение</button>
    </div>

    ${state.errMsg ? `<div class="card" style="border-color:#ef4444;color:#ef4444">${esc(state.errMsg)}</div>` : ""}
    ${state.statusMsg ? `<div class="card" style="border-color:#22c55e;color:#22c55e">${esc(state.statusMsg)}</div>` : ""}
    ${body}
  `;

  root.querySelectorAll("[data-tab]").forEach((el) => {
    el.onclick = async () => {
      state.tab = el.dataset.tab;
      state.statusMsg = "";
      state.errMsg = "";
      if (state.tab === "admin" && state.snapshot?.connection?.hasStoredAdminToken && !state.adminAuthed) {
        await tryAdminLogin("", false);
        return;
      }
      render();
    };
  });

  const autoBtn = document.getElementById("autoRefBtn");
  if (autoBtn) autoBtn.onclick = () => { state.autoRefresh = !state.autoRefresh; render(); };
  const refBtn = document.getElementById("refNowBtn");
  if (refBtn) refBtn.onclick = () => refreshMember();
  const goSetup = document.getElementById("goSetupBtn");
  if (goSetup) goSetup.onclick = () => { state.tab = "setup"; render(); };

  const cfgSave = document.getElementById("cfgSaveBtn");
  if (cfgSave) {
    cfgSave.onclick = async () => {
      const payload = {
        serverUrl: document.getElementById("cfgUrl").value.trim(),
        offlineBehavior: document.getElementById("cfgOffline").value,
      };
      const tok = document.getElementById("cfgTok").value.trim();
      if (tok) payload.accountToken = tok;
      state.snapshot = await callTool("save_client_config", payload);
      state.statusMsg = state.snapshot.online ? "Подключение успешно" : (state.snapshot.serverError || "Сохранено");
      render();
    };
  }

  const admLoginBtn = document.getElementById("admLoginBtn");
  if (admLoginBtn) {
    admLoginBtn.onclick = () => {
      const tok = document.getElementById("admTokenIn").value.trim();
      const rem = document.getElementById("admRemChk").checked;
      tryAdminLogin(tok, rem);
    };
  }
  const admLogoutBtn = document.getElementById("admLogoutBtn");
  if (admLogoutBtn) {
    admLogoutBtn.onclick = async () => {
      await callTool("admin_auth", { logout: true });
      state.adminAuthed = false;
      state.adminOverview = null;
      state.adminTokenDraft = "";
      render();
    };
  }
  const admRefreshBtn = document.getElementById("admRefreshBtn");
  if (admRefreshBtn) {
    admRefreshBtn.onclick = async () => {
      const res = await callTool("admin_get_overview", { adminToken: state.adminTokenDraft });
      if (res.overview) state.adminOverview = res.overview;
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
        adminToken: state.adminTokenDraft,
        displayName: document.getElementById("newAccName").value.trim(),
        gemini5hPct: pct, gemini7dPct: pct, claude5hPct: pct, claude7dPct: pct,
        enforcementMode: document.getElementById("newAccMode").value,
      });
      if (res.ok) {
        state.adminOverview = res.overview;
        state.showAddForm = false;
        state.createdTokenInfo = { id: res.account?.id, token: res.accountToken };
      } else {
        state.errMsg = res.error || "Ошибка создания";
      }
      render();
    };
  }
  const closeTokBtn = document.getElementById("closeTokBtn");
  if (closeTokBtn) closeTokBtn.onclick = () => { state.createdTokenInfo = null; render(); };

  root.querySelectorAll("[data-edit-id]").forEach((b) => {
    b.onclick = () => { state.editingId = b.dataset.editId; render(); };
  });
  const edCancelBtn = document.getElementById("edCancelBtn");
  if (edCancelBtn) edCancelBtn.onclick = () => { state.editingId = null; render(); };
  const edSaveBtn = document.getElementById("edSaveBtn");
  if (edSaveBtn) {
    edSaveBtn.onclick = async () => {
      const res = await callTool("admin_update_account", {
        adminToken: state.adminTokenDraft,
        accountId: state.editingId,
        gemini5hPct: Number(document.getElementById("edG5").value),
        gemini7dPct: Number(document.getElementById("edG7").value),
        claude5hPct: Number(document.getElementById("edC5").value),
        claude7dPct: Number(document.getElementById("edC7").value),
        enforcementMode: document.getElementById("edMode").value,
        enabled: document.getElementById("edEnabled").value === "1",
      });
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      render();
    };
  }
  const edResetBtn = document.getElementById("edResetBtn");
  if (edResetBtn) {
    edResetBtn.onclick = async () => {
      const res = await callTool("admin_reset_usage", { adminToken: state.adminTokenDraft, accountId: state.editingId, bucket: "both" });
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      render();
    };
  }
  const edRotateBtn = document.getElementById("edRotateBtn");
  if (edRotateBtn) {
    edRotateBtn.onclick = async () => {
      const res = await callTool("admin_rotate_token", { adminToken: state.adminTokenDraft, accountId: state.editingId });
      if (res.accountToken) state.createdTokenInfo = { id: state.editingId, token: res.accountToken };
      state.editingId = null;
      render();
    };
  }
  const edDeleteBtn = document.getElementById("edDeleteBtn");
  if (edDeleteBtn) {
    edDeleteBtn.onclick = async () => {
      const res = await callTool("admin_delete_account", { adminToken: state.adminTokenDraft, accountId: state.editingId });
      if (res.overview) state.adminOverview = res.overview;
      state.editingId = null;
      render();
    };
  }
  const admAutoCalChk = document.getElementById("admAutoCalChk");
  if (admAutoCalChk) {
    admAutoCalChk.onchange = async () => {
      const res = await callTool("admin_update_subscription", {
        adminToken: state.adminTokenDraft,
        autoCalibrateOnExhausted: admAutoCalChk.checked,
      });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = admAutoCalChk.checked ? "Автокалибровка включена" : "Автокалибровка выключена";
      render();
    };
  }
  const admCalTextBtn = document.getElementById("admCalTextBtn");
  if (admCalTextBtn) {
    admCalTextBtn.onclick = async () => {
      const txt = document.getElementById("admUsageText").value;
      if (!txt.trim()) return;
      const res = await callTool("admin_calibrate", { adminToken: state.adminTokenDraft, usageText: txt });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = "Калибровка применена";
      render();
    };
  }
  const admCalManBtn = document.getElementById("admCalManBtn");
  if (admCalManBtn) {
    admCalManBtn.onclick = async () => {
      const payload = {
        adminToken: state.adminTokenDraft,
        bucket: document.getElementById("admCalBucket").value,
      };
      const r5 = document.getElementById("admCalRem5").value.trim();
      const r7 = document.getElementById("admCalRem7").value.trim();
      const t5 = document.getElementById("admCalRes5").value.trim();
      if (r5 !== "") payload.remaining5hPct = Number(r5);
      if (r7 !== "") payload.remaining7dPct = Number(r7);
      if (t5 !== "") payload.reset5hText = t5;
      const res = await callTool("admin_calibrate", payload);
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = "Калибровка применена";
      render();
    };
  }
  const admCalResetBtn = document.getElementById("admCalResetBtn");
  if (admCalResetBtn) {
    admCalResetBtn.onclick = async () => {
      const res = await callTool("admin_calibrate", { adminToken: state.adminTokenDraft, resetCalibration: true });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = "Калибровка сброшена";
      render();
    };
  }
  const admPlanBtn = document.getElementById("admPlanBtn");
  if (admPlanBtn) {
    admPlanBtn.onclick = async () => {
      const plan = document.getElementById("admPlanSel").value;
      const res = await callTool("admin_update_subscription", { adminToken: state.adminTokenDraft, plan });
      if (res.overview) state.adminOverview = res.overview;
      state.statusMsg = "План обновлён";
      render();
    };
  }
}

// Register handlers BEFORE connect()
app.ontoolinput = ({ arguments: args }) => {
  if (args?.tab && ["member", "admin", "setup"].includes(args.tab)) {
    state.tab = args.tab;
  }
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
  window.setInterval(() => {
    if (state.autoRefresh && state.tab === "member") refreshMember();
  }, 5000);
}

boot();
