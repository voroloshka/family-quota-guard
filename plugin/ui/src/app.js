import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const DEFAULT_SERVER_URL = "https://family-quota-guard.bc1aude4mee.workers.dev";
const POOL_KEYS = ["gemini_5h", "gemini_7d", "claudeGpt_5h", "claudeGpt_7d"];
const MODE_RU = {
  hard_block: "Жёсткий стоп",
  heavy_only_block: "Только лёгкие",
  warn_only: "Предупреждения",
};

const app = new App({ name: "Family Quota Guard", version: "5.0.1" }, {});

const S = {
  tab: "member",
  loginMode: "invite",
  ui: null,
  adminOverview: null,
  distPool: null,
  editId: null,
  showAdd: false,
  statusMsg: "",
  errMsg: "",
  pollTimer: null,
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
  const s = sec % 60;
  if (d) return `${d}д ${h}ч`;
  if (h) return `${h}ч ${m}м`;
  if (m) return `${m}м ${s}с`;
  return `${s}с`;
}

function fmtAge(iso) {
  if (!iso) return "нет данных";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "нет данных";
  const sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (sec < 5) return "только что";
  if (sec < 60) return `${sec} сек назад`;
  if (sec < 3600) return `${Math.floor(sec / 60)} мин назад`;
  return `${Math.floor(sec / 3600)} ч назад`;
}

function liveResetSec(pool) {
  if (!pool?.resetIso) return 0;
  const ts = Date.parse(pool.resetIso);
  return Number.isFinite(ts) ? Math.max(0, Math.floor((ts - Date.now()) / 1000)) : 0;
}

function remCls(rem) {
  if (rem <= 15) return "low";
  if (rem <= 35) return "mid";
  return "ok";
}

async function callTool(name, args = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  return res?.structuredContent || {};
}

async function refreshLocal() {
  try {
    const data = await callTool("get_live_state", {});
    if (data && data.generatedAt) {
      S.ui = data;
      render();
    }
  } catch (e) {
    S.errMsg = String(e?.message || e);
    render();
  }
}

async function loadAdminOverview() {
  try {
    const res = await callTool("admin_action", { action: "overview" });
    if (res.ok) {
      S.adminOverview = res;
      S.errMsg = "";
    } else {
      S.errMsg = res.error || "Ошибка админ-доступа";
    }
    render();
  } catch (e) {
    S.errMsg = String(e?.message || e);
    render();
  }
}

function renderPieCard(pool, isAdmin = false) {
  if (!pool) return "";
  const rem = Number(pool.googleRemainingPct ?? 100);
  const used = Number(pool.googleUsedPct ?? 0);
  const unattr = Number(pool.unattributedPct ?? 0);
  const slices = Array.isArray(pool.slices) ? pool.slices : [];
  const segs = slices.map((sl) =>
    `<div class="seg" style="width:${Math.max(0, Math.min(100, sl.spentPct))}%;background:${esc(sl.color)}" title="${esc(sl.displayName)}: ${sl.spentPct}%"></div>`
  ).join("") + (unattr > 0.05
    ? `<div class="seg unattr" style="width:${Math.max(0, Math.min(100, unattr))}%" title="Вне плагина: ${unattr}%"></div>`
    : "");
  const legend = slices.map((sl) =>
    `<span class="leg"><span class="sw" style="background:${esc(sl.color)}"></span>${esc(sl.displayName)} <b>${sl.spentPct}%</b></span>`
  ).join("") + (unattr > 0.05
    ? `<span class="leg"><span class="sw striped"></span>Вне плагина <b>${unattr}%</b></span>`
    : "") + `<span class="leg"><span class="sw" style="background:#1e293b;border:1px solid #475569"></span>Свободно <b>${rem.toFixed(1)}%</b></span>`;
  const fresh = !pool.hasLive
    ? `<span class="pill">Ожидание Agy</span>`
    : pool.stale
      ? `<span class="pill warn">Устарело · ${esc(fmtAge(pool.updatedAt))}</span>`
      : `<span class="pill live"><span class="dot"></span>Agy · ${esc(fmtAge(pool.updatedAt))}</span>`;
  const distBtn = isAdmin && unattr >= 0.1
    ? `<div class="dist"><div class="row" style="justify-content:space-between"><span><b>Вне плагина: ${unattr}%</b></span><button class="btn amber" data-dist="${esc(pool.poolKey)}">Распределить вручную</button></div></div>`
    : "";
  return `<div class="card">
    <div class="card-hdr">
      <div><div class="title">${esc(pool.label)}</div><div class="muted">Сброс: <b data-rst="${esc(pool.resetIso || "")}">${esc(fmtDur(liveResetSec(pool)))}</b></div></div>
      <div style="text-align:right"><div class="big ${remCls(rem)}">${rem.toFixed(1)}%</div><div class="muted">в Agy</div></div>
    </div>
    <div class="pie">${segs}</div>
    <div class="legend">${legend}</div>
    <div class="row" style="justify-content:space-between"><span class="muted">Потрачено: <b>${used.toFixed(1)}%</b></span>${fresh}</div>
    ${distBtn}
  </div>`;
}

function renderMemberView() {
  const st = S.ui?.state;
  if (!st || !st.account) {
    return `<div class="card"><b>Ожидание данных от Family Quota Hub...</b><div class="muted" style="margin-top:4px">Фоновый синхронизатор подключается к серверу и читает локальный Agy.</div><div style="margin-top:10px"><button class="btn primary" id="btn-sync">Сверить с Agy сейчас</button></div></div>`;
  }
  const acc = st.account;
  const pools = st.pools || {};
  const gauges = [
    ["gemini_5h", "Gemini (5ч)"],
    ["gemini_7d", "Gemini (7д)"],
    ["claudeGpt_5h", "Claude / GPT (5ч)"],
    ["claudeGpt_7d", "Claude / GPT (7д)"],
  ].map(([pk, lbl]) => {
    const ms = acc.pools?.[pk] || {};
    const p = pools[pk] || {};
    const pct = Number(ms.personalPct || 0);
    const barCls = pct >= 100 ? "danger" : (pct >= 80 ? "warn" : "");
    return `<div class="card">
      <div class="card-hdr">
        <div><div class="title">${lbl}</div><div class="muted">Доля: <b>${ms.sharePct ?? 0}%</b>${ms.bonusPct > 0 ? ` + бонус <b>${ms.bonusPct}%</b>` : ""}</div></div>
        <div style="text-align:right"><div class="big ${remCls(100 - pct)}">${pct.toFixed(1)}%</div><div class="muted">квоты</div></div>
      </div>
      <div class="meter"><div class="${barCls}" style="width:${Math.min(100, pct)}%"></div></div>
      <div class="row" style="justify-content:space-between"><span class="muted">Доступно: <b style="color:#86efac">${ms.effectiveAvailablePlanPct ?? 0}%</b></span><span class="muted">Сброс: <b data-rst="${esc(p.resetIso || "")}">${esc(fmtDur(liveResetSec(p)))}</b></span></div>
    </div>`;
  }).join("");
  return `<div class="grid" style="margin-bottom:10px">${gauges}</div>
    <div class="card"><div class="title" style="margin-bottom:8px">Общие пулы семьи (точное зеркало Agy)</div>
    <div class="grid">${POOL_KEYS.map((pk) => renderPieCard(pools[pk], false)).join("")}</div></div>`;
}

function renderAdminView() {
  if (!S.adminOverview) {
    return `<div class="card"><div class="muted">Загрузка панели администратора...</div></div>`;
  }
  const ov = S.adminOverview;
  const poolsHtml = `<div class="grid" style="margin-bottom:10px">${POOL_KEYS.map((pk) => renderPieCard(ov.pools?.[pk], true)).join("")}</div>`;

  let distBox = "";
  if (S.distPool && ov.pools?.[S.distPool]) {
    const p = ov.pools[S.distPool];
    const opts = (ov.accounts || []).map((a) => `<option value="${esc(a.id)}">${esc(a.displayName)}</option>`).join("");
    distBox = `<div class="card" style="margin-bottom:10px;border-color:rgba(245,158,11,.55)">
      <div class="card-hdr"><div class="title">Распределить «Вне плагина»: ${esc(p.label)} (${p.unattributedPct}%)</div><button class="btn" id="close-dist">✕</button></div>
      <label>Сколько % распределить</label>
      <input id="dist-amt" type="number" step="0.1" min="0.1" max="${p.unattributedPct}" value="${p.unattributedPct}" />
      <div class="row" style="margin-top:8px">
        <button class="btn primary" id="dist-even">Поровну</button>
        <button class="btn green" id="dist-share">По долям</button>
      </div>
      <div class="row" style="margin-top:8px">
        <select id="dist-acc" style="flex:1">${opts}</select>
        <button class="btn amber" id="dist-one">Назначить</button>
      </div>
    </div>`;
  }

  let addBox = "";
  if (S.showAdd) {
    addBox = `<div class="card" style="margin-bottom:10px">
      <div class="card-hdr"><div class="title">Новый участник</div><button class="btn" id="close-add">✕</button></div>
      <label>Имя</label><input id="na-name" placeholder="Маша" />
      <label>Логин</label><input id="na-login" placeholder="masha" />
      <label>Пароль (необязательно)</label><input id="na-pw" type="password" />
      <label>Доля (%)</label><input id="na-share" type="number" min="0" max="100" value="25" />
      <div style="margin-top:8px"><button class="btn primary" id="do-add">Создать</button></div>
    </div>`;
  }

  let editBox = "";
  if (S.editId) {
    const acc = (ov.accounts || []).find((a) => a.id === S.editId);
    if (acc) {
      editBox = `<div class="card" style="margin-bottom:10px;border-color:var(--accent)">
        <div class="card-hdr"><div class="title">Редактирование: ${esc(acc.displayName)}</div><button class="btn" id="close-ed">✕</button></div>
        <label>Режим</label>
        <select id="ed-mode">
          <option value="hard_block"${acc.enforcementMode === "hard_block" ? " selected" : ""}>Жёсткий стоп</option>
          <option value="heavy_only_block"${acc.enforcementMode === "heavy_only_block" ? " selected" : ""}>Только лёгкие (Helium/Flash)</option>
          <option value="warn_only"${acc.enforcementMode === "warn_only" ? " selected" : ""}>Только предупреждения</option>
        </select>
        <div class="grid">
          <div><label>Gemini 5ч (%)</label><input id="ed-g5" type="number" min="0" max="100" value="${acc.gemini5hPct}" /></div>
          <div><label>Gemini 7д (%)</label><input id="ed-g7" type="number" min="0" max="100" value="${acc.gemini7dPct}" /></div>
          <div><label>Claude 5ч (%)</label><input id="ed-c5" type="number" min="0" max="100" value="${acc.claude5hPct}" /></div>
          <div><label>Claude 7д (%)</label><input id="ed-c7" type="number" min="0" max="100" value="${acc.claude7dPct}" /></div>
        </div>
        <div style="margin-top:8px"><button class="btn primary" id="do-ed">Сохранить</button></div>
      </div>`;
    }
  }

  const membersHtml = `<div class="row" style="justify-content:space-between;margin-bottom:8px">
      <div class="title">Участники (${ov.accounts?.length || 0})</div>
      <div class="row"><button class="btn" id="btn-eq">Поровну всем</button><button class="btn primary" id="btn-add">+ Участник</button></div>
    </div>
    <div class="grid">${(ov.accounts || []).map((a) => {
      const minis = POOL_KEYS.map((pk) => {
        const ms = a.pools?.[pk] || {};
        const lbl = pk === "gemini_5h" ? "G5ч" : pk === "gemini_7d" ? "G7д" : pk === "claudeGpt_5h" ? "C5ч" : "C7д";
        return `<div class="mini-box"><div class="muted">${lbl}</div><b>${Number(ms.personalPct || 0).toFixed(0)}%</b></div>`;
      }).join("");
      return `<div class="card">
        <div class="card-hdr">
          <div class="row"><span class="sw" style="width:11px;height:11px;background:${esc(a.color)}"></span><div><b>${esc(a.displayName)}</b><div class="muted">@${esc(a.login)} · ${esc(MODE_RU[a.enforcementMode] || a.enforcementMode)}</div></div></div>
          <span class="pill ${a.enabled ? "live" : "err"}">${a.enabled ? "Активен" : "Пауза"}</span>
        </div>
        <div class="mini-grid">${minis}</div>
        <div class="row" style="justify-content:space-between;margin-bottom:6px">
          <span class="code-pill">${esc(a.inviteCode || "—")}</span>
          <button class="btn" data-regen="${esc(a.id)}">Новый код</button>
        </div>
        <div class="row">
          <button class="btn green" data-bonus="${esc(a.id)}">+10%</button>
          <button class="btn" data-toggle="${esc(a.id)}" data-en="${a.enabled ? "0" : "1"}">${a.enabled ? "Пауза" : "Вкл."}</button>
          <button class="btn primary" data-edit="${esc(a.id)}">Доли</button>
          ${a.isAdmin ? "" : `<button class="btn danger" data-del="${esc(a.id)}">Уд.</button>`}
        </div>
      </div>`;
    }).join("")}</div>`;

  return distBox + addBox + editBox + poolsHtml + membersHtml;
}

function renderLoginView() {
  const conn = S.ui?.connection || {};
  return `<div class="card" style="max-width:420px;margin:20px auto">
    <div class="brand" style="margin-bottom:10px"><span class="logo">Q</span><div><div>Family Quota Guard v5.0.1</div><div class="muted">0% расхода подписки Agy · Real-time</div></div></div>
    <div class="tabs">
      <button class="tab ${S.loginMode === "invite" ? "active" : ""}" data-lm="invite">Код FQG-XXXX</button>
      <button class="tab ${S.loginMode === "password" ? "active" : ""}" data-lm="password">Логин и пароль</button>
    </div>
    <label>Сервер</label>
    <input id="lg-srv" value="${esc(conn.serverUrl || DEFAULT_SERVER_URL)}" />
    ${S.loginMode === "invite"
      ? `<label>Код приглашения</label><input id="lg-code" placeholder="FQG-XXXX" style="text-transform:uppercase;font-weight:700;text-align:center;letter-spacing:1.2px" />`
      : `<label>Логин</label><input id="lg-user" placeholder="admin" /><label>Пароль</label><input id="lg-pw" type="password" />`}
    ${S.errMsg ? `<div class="msg err" style="margin-top:8px">${esc(S.errMsg)}</div>` : ""}
    <button class="btn primary" id="do-login" style="width:100%;margin-top:12px;padding:8px">Войти</button>
  </div>`;
}

function render() {
  const root = document.getElementById("root");
  if (!S.ui) {
    root.innerHTML = `<div class="loading">Загрузка Family Quota Guard...</div>`;
    return;
  }
  const conn = S.ui.connection || {};
  if (!S.ui.configured) {
    root.innerHTML = renderLoginView();
    bind();
    return;
  }

  const wsBadge = conn.wsConnected
    ? `<span class="pill live"><span class="dot"></span>WS Live</span>`
    : `<span class="pill warn"><span class="dot"></span>${esc(conn.transport || "sync")}</span>`;

  const msgs = (S.statusMsg ? `<div class="msg">${esc(S.statusMsg)}</div>` : "")
    + (S.errMsg ? `<div class="msg err">${esc(S.errMsg)}</div>` : "");

  const tabs = `<div class="tabs">
    <button class="tab ${S.tab === "member" ? "active" : ""}" data-tab="member">Мои квоты</button>
    ${conn.isAdmin ? `<button class="tab ${S.tab === "admin" ? "active" : ""}" data-tab="admin">Админ</button>` : ""}
    <button class="tab ${S.tab === "setup" ? "active" : ""}" data-tab="setup">Статус</button>
  </div>`;

  let content = "";
  if (S.tab === "admin" && conn.isAdmin) {
    content = renderAdminView();
  } else if (S.tab === "setup") {
    const upd = S.ui.updateStatus || {};
    content = `<div class="card">
      <div class="title" style="margin-bottom:8px">Подключение и диагностика</div>
      <div class="muted">Сервер: <b>${esc(conn.serverUrl)}</b></div>
      <div class="muted">Аккаунт: <b>@${esc(conn.login)}</b> · ПК: <b>${esc(conn.deviceName)}</b></div>
      <div class="muted">Транспорт: <b>${esc(conn.transport)}</b> · Локальный Agy LS: <b>${conn.lsConnected ? "подключён" : "не найден"}</b></div>
      <div class="muted">Версия плагина: <b>v${esc(conn.pluginVersion)}</b>${upd.updateAvailable ? ` (доступна v${esc(upd.latestVersion)})` : ""}</div>
      ${conn.lastError ? `<div class="msg err" style="margin-top:8px">${esc(conn.lastError)}</div>` : ""}
      <div class="row" style="margin-top:10px">
        <button class="btn primary" id="btn-sync">Сверить с Agy сейчас</button>
        <button class="btn danger" id="btn-logout">Выйти</button>
      </div>
    </div>`;
  } else {
    content = renderMemberView();
  }

  root.innerHTML = `<div class="hdr">
    <div class="brand"><span class="logo">Q</span><div><div>Family Quota Guard <span class="muted">v${esc(conn.pluginVersion)}</span></div><div class="muted">@${esc(conn.login || "—")} · ${esc(conn.deviceName || "")}</div></div></div>
    <div class="row">${wsBadge}<button class="btn" id="btn-sync-top">Сверить с Agy</button></div>
  </div>${msgs}${tabs}${content}`;
  bind();
}

function bind() {
  document.querySelectorAll("[data-lm]").forEach((b) => {
    b.onclick = () => { S.loginMode = b.dataset.lm; S.errMsg = ""; render(); };
  });
  const doLogin = document.getElementById("do-login");
  if (doLogin) doLogin.onclick = async () => {
    S.errMsg = "";
    const serverUrl = document.getElementById("lg-srv").value.trim() || DEFAULT_SERVER_URL;
    const args = S.loginMode === "invite"
      ? { serverUrl, inviteCode: document.getElementById("lg-code").value.trim() }
      : { serverUrl, login: document.getElementById("lg-user").value.trim(), password: document.getElementById("lg-pw").value };
    const res = await callTool("client_login", args);
    if (!res.ok) { S.errMsg = res.error || "Ошибка входа"; render(); return; }
    S.ui = res.ui;
    if (res.overview) S.adminOverview = res.overview;
    S.statusMsg = "Вход выполнен!";
    render();
  };

  document.querySelectorAll("[data-tab]").forEach((b) => {
    b.onclick = async () => {
      S.tab = b.dataset.tab;
      S.statusMsg = "";
      if (S.tab === "admin") await loadAdminOverview();
      else render();
    };
  });

  const doSync = async () => {
    S.statusMsg = "Синхронизация с Agy...";
    render();
    const res = await callTool("force_ls_sync", {});
    S.ui = res;
    if (res.syncResult?.ok) { S.statusMsg = "Синхронизировано с Agy!"; S.errMsg = ""; }
    else { S.errMsg = res.syncResult?.error || "Ошибка"; S.statusMsg = ""; }
    render();
  };
  const bs1 = document.getElementById("btn-sync"); if (bs1) bs1.onclick = doSync;
  const bs2 = document.getElementById("btn-sync-top"); if (bs2) bs2.onclick = doSync;

  const bo = document.getElementById("btn-logout");
  if (bo) bo.onclick = async () => {
    const res = await callTool("client_logout", {});
    S.ui = res.ui; S.adminOverview = null; S.tab = "member"; S.statusMsg = ""; render();
  };

  document.querySelectorAll("[data-dist]").forEach((b) => {
    b.onclick = () => { S.distPool = b.dataset.dist; render(); };
  });
  const cd = document.getElementById("close-dist"); if (cd) cd.onclick = () => { S.distPool = null; render(); };
  const doDist = async (mode) => {
    const amt = parseFloat(document.getElementById("dist-amt").value);
    const payload = { poolKey: S.distPool, mode, amountPct: Number.isFinite(amt) ? amt : undefined };
    if (mode === "to_account") payload.targetAccountId = document.getElementById("dist-acc").value;
    const res = await callTool("admin_action", { action: "distribute", payload });
    if (res.ok) { S.adminOverview = res.overview; S.distPool = null; S.statusMsg = "Распределено!"; S.errMsg = ""; }
    else S.errMsg = res.error || "Ошибка";
    render();
  };
  const de = document.getElementById("dist-even"); if (de) de.onclick = () => doDist("even");
  const ds = document.getElementById("dist-share"); if (ds) ds.onclick = () => doDist("by_share");
  const d1 = document.getElementById("dist-one"); if (d1) d1.onclick = () => doDist("to_account");

  const ba = document.getElementById("btn-add"); if (ba) ba.onclick = () => { S.showAdd = true; render(); };
  const ca = document.getElementById("close-add"); if (ca) ca.onclick = () => { S.showAdd = false; render(); };
  const da = document.getElementById("do-add"); if (da) da.onclick = async () => {
    const sh = Number(document.getElementById("na-share").value || 25);
    const res = await callTool("admin_action", {
      action: "save_account",
      payload: {
        displayName: document.getElementById("na-name").value.trim(),
        login: document.getElementById("na-login").value.trim(),
        password: document.getElementById("na-pw").value,
        gemini5hPct: sh, gemini7dPct: sh, claude5hPct: sh, claude7dPct: sh,
      },
    });
    if (res.ok) { S.adminOverview = res.overview; S.showAdd = false; S.statusMsg = `Создан! Код: ${res.account?.inviteCode || ""}`; }
    else S.errMsg = res.error || "Ошибка";
    render();
  };

  const eq = document.getElementById("btn-eq"); if (eq) eq.onclick = async () => {
    const res = await callTool("admin_action", { action: "equalize" });
    if (res.ok) { S.adminOverview = res.overview; S.statusMsg = "Выровнено поровну"; }
    else S.errMsg = res.error || "Ошибка";
    render();
  };

  document.querySelectorAll("[data-edit]").forEach((b) => { b.onclick = () => { S.editId = b.dataset.edit; render(); }; });
  const ce = document.getElementById("close-ed"); if (ce) ce.onclick = () => { S.editId = null; render(); };
  const deBtn = document.getElementById("do-ed"); if (deBtn) deBtn.onclick = async () => {
    const res = await callTool("admin_action", {
      action: "save_account",
      payload: {
        id: S.editId,
        enforcementMode: document.getElementById("ed-mode").value,
        gemini5hPct: Number(document.getElementById("ed-g5").value),
        gemini7dPct: Number(document.getElementById("ed-g7").value),
        claude5hPct: Number(document.getElementById("ed-c5").value),
        claude7dPct: Number(document.getElementById("ed-c7").value),
      },
    });
    if (res.ok) { S.adminOverview = res.overview; S.editId = null; S.statusMsg = "Сохранено"; }
    else S.errMsg = res.error || "Ошибка";
    render();
  };

  document.querySelectorAll("[data-regen]").forEach((b) => {
    b.onclick = async () => {
      const res = await callTool("admin_action", { action: "save_account", payload: { id: b.dataset.regen, regenerateInvite: true } });
      if (res.ok) { S.adminOverview = res.overview; S.statusMsg = "Новый код создан"; }
      render();
    };
  });
  document.querySelectorAll("[data-bonus]").forEach((b) => {
    b.onclick = async () => {
      const res = await callTool("admin_action", { action: "save_account", payload: { id: b.dataset.bonus, bonusAdd: { poolKey: "gemini_5h", pct: 10 } } });
      if (res.ok) { S.adminOverview = res.overview; S.statusMsg = "+10% добавлено к Gemini 5ч"; }
      render();
    };
  });
  document.querySelectorAll("[data-toggle]").forEach((b) => {
    b.onclick = async () => {
      const res = await callTool("admin_action", { action: "save_account", payload: { id: b.dataset.toggle, enabled: b.dataset.en === "1" } });
      if (res.ok) S.adminOverview = res.overview;
      render();
    };
  });
  document.querySelectorAll("[data-del]").forEach((b) => {
    b.onclick = async () => {
      const res = await callTool("admin_action", { action: "delete_account", accountId: b.dataset.del });
      if (res.ok) { S.adminOverview = res.overview; S.statusMsg = "Удалён"; }
      render();
    };
  });
}

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

app.ontoolresult = (result) => {
  const sc = result?.structuredContent;
  if (sc && sc.generatedAt) {
    S.ui = sc;
    if (sc.initialTab) S.tab = sc.initialTab;
    render();
    if (S.tab === "admin" && sc.connection?.isAdmin) loadAdminOverview();
  }
};

// Local 1.5s refresh (0 Cloudflare traffic — reads local-state.json written by sync daemon!)
setInterval(() => {
  const onLogin = !S.ui || !S.ui.configured;
  const ae = document.activeElement;
  const isTyping = ae && (ae.tagName === "INPUT" || ae.tagName === "TEXTAREA" || ae.tagName === "SELECT");
  if (!onLogin && !isTyping && !S.distPool && !S.editId && !S.showAdd && S.tab !== "admin") {
    refreshLocal();
  }
}, 1500);

// Smooth 1s reset countdown tick
setInterval(() => {
  document.querySelectorAll("[data-rst]").forEach((el) => {
    const iso = el.getAttribute("data-rst");
    if (!iso) return;
    const ts = Date.parse(iso);
    if (Number.isFinite(ts)) el.textContent = fmtDur(Math.max(0, Math.floor((ts - Date.now()) / 1000)));
  });
}, 1000);

app.connect().then(() => refreshLocal()).catch(() => render());
