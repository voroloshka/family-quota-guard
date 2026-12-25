/**
 * Family Quota Guard v5.0 ("Zero-Drift Edition")
 * Single-page responsive Russian Web PWA Dashboard served at `/`.
 * Zero external CDN dependencies. Real-time updates via native WebSocket (`/api/v5/ws`).
 */

export const WEB_UI_HTML = `<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#0d1117" />
  <title>Family Quota Guard</title>
  <style>
    :root {
      --bg: #0b0f17;
      --card: #131926;
      --card-2: #192233;
      --border: #253147;
      --text: #e8eef7;
      --muted: #8ea0bb;
      --accent: #4f8cff;
      --green: #22c55e;
      --amber: #f59e0b;
      --red: #ef4444;
      --unattr: #64748b;
      --radius: 14px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.4;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 1120px; margin: 0 auto; padding: 16px; }
    header.top {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; padding: 12px 16px; margin-bottom: 16px;
      background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; }
    .brand .dot-logo {
      width: 30px; height: 30px; border-radius: 9px;
      background: linear-gradient(135deg, #4f8cff, #22c55e);
      display: grid; place-items: center; font-size: 15px; color: #fff; font-weight: 800;
    }
    .sub-muted { font-size: 12px; color: var(--muted); font-weight: 400; }
    .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .pill {
      display: inline-flex; align-items: center; gap: 5px;
      padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--card-2); color: var(--muted);
    }
    .pill.live { color: #86efac; border-color: rgba(34,197,94,.4); background: rgba(34,197,94,.12); }
    .pill.warn { color: #fcd34d; border-color: rgba(245,158,11,.45); background: rgba(245,158,11,.12); }
    .pill.err { color: #fca5a5; border-color: rgba(239,68,68,.45); background: rgba(239,68,68,.12); }
    .live-dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; display: inline-block; }
    .pill.live .live-dot { box-shadow: 0 0 8px var(--green); }
    .tabs { display: flex; gap: 6px; margin-bottom: 16px; flex-wrap: wrap; }
    .tab-btn {
      padding: 8px 14px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--card); color: var(--muted); font-weight: 600; font-size: 13px; cursor: pointer;
    }
    .tab-btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      padding: 7px 12px; border-radius: 9px; border: 1px solid var(--border);
      background: var(--card-2); color: var(--text); font-size: 13px; font-weight: 600;
      cursor: pointer; transition: .15s;
    }
    .btn:hover { border-color: #3d5278; background: #202c42; }
    .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn.primary:hover { filter: brightness(1.08); }
    .btn.green { background: rgba(34,197,94,.16); border-color: rgba(34,197,94,.45); color: #86efac; }
    .btn.amber { background: rgba(245,158,11,.14); border-color: rgba(245,158,11,.45); color: #fcd34d; }
    .btn.danger { background: rgba(239,68,68,.14); border-color: rgba(239,68,68,.4); color: #fca5a5; }
    .btn.sm { padding: 5px 9px; font-size: 12px; border-radius: 8px; }
    .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    .grid-members { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 14px; }
    @media (max-width: 780px) { .grid-2 { grid-template-columns: 1fr; } .wrap { padding: 10px; } }
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
      padding: 16px;
    }
    .card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 10px; }
    .pool-title { font-weight: 700; font-size: 15px; }
    .big-num { font-size: 26px; font-weight: 800; letter-spacing: -.5px; line-height: 1.1; }
    .big-num.ok { color: var(--green); }
    .big-num.mid { color: var(--amber); }
    .big-num.low { color: var(--red); }
    .pie-bar {
      height: 18px; width: 100%; background: #0c1320; border: 1px solid var(--border);
      border-radius: 999px; overflow: hidden; display: flex; margin: 10px 0 8px;
    }
    .pie-seg { height: 100%; transition: width .35s ease; }
    .pie-seg.unattr {
      background: repeating-linear-gradient(
        -45deg, #475569, #475569 5px, #334155 5px, #334155 10px
      );
    }
    .legend { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
    .leg-item {
      display: inline-flex; align-items: center; gap: 5px; font-size: 12px;
      background: var(--card-2); border: 1px solid var(--border); border-radius: 999px; padding: 3px 8px;
    }
    .swatch { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }
    .swatch.striped {
      background: repeating-linear-gradient(-45deg, #64748b, #64748b 2px, #334155 2px, #334155 4px);
    }
    .meta-line {
      display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px;
      font-size: 12px; color: var(--muted); margin-top: 8px;
    }
    .dist-box {
      margin-top: 12px; padding: 12px; border-radius: 11px;
      background: rgba(245,158,11,.08); border: 1px solid rgba(245,158,11,.3);
    }
    .login-card { max-width: 430px; margin: 54px auto; padding: 24px; }
    label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 4px; font-weight: 600; }
    input, select {
      width: 100%; padding: 9px 11px; border-radius: 9px;
      border: 1px solid var(--border); background: #0c1320; color: var(--text); font-size: 14px;
    }
    input[type="range"] { padding: 0; background: transparent; border: none; accent-color: var(--accent); }
    .code-pill {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      background: #0c1320; border: 1px solid var(--border); color: #93c5fd;
      padding: 4px 8px; border-radius: 7px; font-size: 13px; font-weight: 700; letter-spacing: .5px;
    }
    .meter { height: 10px; border-radius: 999px; background: #0c1320; overflow: hidden; margin: 8px 0; border: 1px solid var(--border); }
    .meter > div { height: 100%; background: var(--accent); transition: width .35s ease; }
    .meter > div.warn { background: var(--amber); }
    .meter > div.danger { background: var(--red); }
    .toast {
      position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%);
      padding: 10px 16px; border-radius: 10px; background: #1e293b; border: 1px solid #3b82f6;
      color: #fff; font-size: 13px; font-weight: 600; z-index: 99; box-shadow: 0 10px 30px rgba(0,0,0,.45);
    }
    .toast.err { border-color: var(--red); background: #2b1418; }
    .modal-bg {
      position: fixed; inset: 0; background: rgba(0,0,0,.65); display: grid; place-items: center;
      padding: 16px; z-index: 50;
    }
    .modal { width: 100%; max-width: 480px; max-height: 90vh; overflow: auto; }
    .audit-row {
      display: flex; justify-content: space-between; gap: 10px; padding: 7px 0;
      border-bottom: 1px solid rgba(37,49,71,.6); font-size: 12px;
    }
    .audit-row:last-child { border-bottom: none; }
    .hint { font-size: 12px; color: var(--muted); }
    .sep { height: 1px; background: var(--border); margin: 12px 0; }
    .mode-seg { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-bottom: 14px; }
    .slider-row { display: grid; grid-template-columns: 115px 1fr 48px; align-items: center; gap: 8px; margin: 6px 0; font-size: 12px; }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div id="app" class="wrap"></div>
  <div id="toast" class="toast hidden"></div>

  <script>
  (function () {
    const STORAGE_KEY = "fqg_v5_session";
    const POOL_KEYS = ["gemini_5h", "gemini_7d", "claudeGpt_5h", "claudeGpt_7d"];
    const MODE_RU = {
      hard_block: "Жёсткий стоп",
      heavy_only_block: "Только лёгкие (Helium/Flash)",
      warn_only: "Только предупреждать"
    };

    const S = {
      token: "",
      adminToken: "",
      isAdmin: false,
      login: "",
      tab: "overview",
      loginMode: "invite",
      wsOk: false,
      ws: null,
      reconnectTimer: null,
      clientData: null,
      adminData: null,
      distPool: null,
      editAccId: null,
      showAdd: false,
      loading: false,
      err: ""
    };

    function loadSession() {
      try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return;
        const obj = JSON.parse(raw);
        if (obj && typeof obj === "object") {
          S.token = obj.token || "";
          S.adminToken = obj.adminToken || "";
          S.isAdmin = Boolean(obj.isAdmin);
          S.login = obj.login || "";
        }
      } catch {}
    }

    function saveSession() {
      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify({
          token: S.token, adminToken: S.adminToken, isAdmin: S.isAdmin, login: S.login
        }));
      } catch {}
    }

    function clearSession() {
      S.token = ""; S.adminToken = ""; S.isAdmin = false; S.login = "";
      S.clientData = null; S.adminData = null;
      if (S.ws) { try { S.ws.close(); } catch {} S.ws = null; }
      clearTimeout(S.reconnectTimer);
      try { localStorage.removeItem(STORAGE_KEY); } catch {}
      render();
    }

    function esc(s) {
      return String(s ?? "").replace(/[&<>"']/g, (c) => (
        { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
      ));
    }

    function toast(msg, isErr) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.className = "toast" + (isErr ? " err" : "");
      clearTimeout(el._t);
      el._t = setTimeout(() => { el.className = "toast hidden"; }, 3200);
    }

    function fmtDur(sec) {
      sec = Math.max(0, Math.floor(sec || 0));
      if (!sec) return "—";
      const d = Math.floor(sec / 86400);
      const h = Math.floor((sec % 86400) / 3600);
      const m = Math.floor((sec % 3600) / 60);
      const s = sec % 60;
      if (d) return d + "д " + h + "ч";
      if (h) return h + "ч " + m + "м";
      if (m) return m + "м " + s + "с";
      return s + "с";
    }

    function fmtAge(isoOrSec) {
      let sec = null;
      if (typeof isoOrSec === "number") sec = isoOrSec;
      else if (isoOrSec) {
        const ts = Date.parse(isoOrSec);
        if (Number.isFinite(ts)) sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
      }
      if (sec === null) return "нет данных";
      if (sec < 5) return "только что";
      if (sec < 60) return sec + " сек назад";
      if (sec < 3600) return Math.floor(sec / 60) + " мин назад";
      return Math.floor(sec / 3600) + " ч назад";
    }

    function remColor(rem) {
      if (rem <= 15) return "low";
      if (rem <= 35) return "mid";
      return "ok";
    }

    function liveResetSec(pool) {
      if (!pool || !pool.resetIso) return 0;
      const ts = Date.parse(pool.resetIso);
      if (!Number.isFinite(ts)) return 0;
      return Math.max(0, Math.floor((ts - Date.now()) / 1000));
    }

    async function api(method, path, body, useAdmin) {
      const hdrs = { "Content-Type": "application/json" };
      if (useAdmin && (S.adminToken || S.token)) hdrs["X-Admin-Token"] = S.adminToken || S.token;
      else if (S.token) hdrs["X-Account-Token"] = S.token;
      const res = await fetch(path, {
        method, headers: hdrs, body: body !== undefined ? JSON.stringify(body) : undefined
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
      return data;
    }

    function connectWs() {
      if (S.ws) { try { S.ws.close(); } catch {} S.ws = null; }
      clearTimeout(S.reconnectTimer);
      const tok = S.isAdmin ? (S.adminToken || S.token) : S.token;
      if (!tok) return;
      const role = S.isAdmin ? "admin" : "client";
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const url = proto + "//" + location.host + "/api/v5/ws?role=" + role + "&token=" + encodeURIComponent(tok) + "&deviceId=web";
      let ws;
      try { ws = new WebSocket(url); } catch { scheduleReconnect(); return; }
      S.ws = ws;
      ws.onopen = () => { S.wsOk = true; renderStatusDot(); };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "admin_overview") {
            S.adminData = msg;
            S.wsOk = true;
            render();
          } else if (msg.type === "state") {
            S.clientData = msg;
            S.wsOk = true;
            render();
          }
        } catch {}
      };
      ws.onclose = () => {
        S.wsOk = false;
        renderStatusDot();
        scheduleReconnect();
      };
      ws.onerror = () => { try { ws.close(); } catch {} };
    }

    function scheduleReconnect() {
      clearTimeout(S.reconnectTimer);
      if (!S.token && !S.adminToken) return;
      S.reconnectTimer = setTimeout(async () => {
        await refreshHttp();
        connectWs();
      }, 3000);
    }

    async function refreshHttp() {
      try {
        if (S.isAdmin) {
          S.adminData = await api("GET", "/api/v5/admin/overview", undefined, true);
        } else if (S.token) {
          S.clientData = await api("GET", "/api/v5/client/status", undefined, false);
        }
        render();
      } catch (e) {
        if (String(e.message).includes("401") || String(e.message).includes("авторизац") || String(e.message).includes("сессия")) {
          clearSession();
        }
      }
    }

    function renderStatusDot() {
      const el = document.getElementById("ws-pill");
      if (!el) return;
      if (S.wsOk) {
        el.className = "pill live";
        el.innerHTML = '<span class="live-dot"></span>Live';
      } else {
        el.className = "pill warn";
        el.innerHTML = '<span class="live-dot"></span>Переподключение...';
      }
    }

    function renderPieCard(pool, isAdmin) {
      if (!pool) return "";
      const rem = Number(pool.googleRemainingPct ?? 100);
      const used = Number(pool.googleUsedPct ?? 0);
      const unattr = Number(pool.unattributedPct ?? 0);
      const rstSec = liveResetSec(pool);
      const slices = Array.isArray(pool.slices) ? pool.slices : [];
      const barSegs = slices.map((sl) =>
        '<div class="pie-seg" style="width:' + Math.max(0, Math.min(100, sl.spentPct)) + '%;background:' + esc(sl.color) + '" title="' + esc(sl.displayName + ": " + sl.spentPct + "%") + '"></div>'
      ).join("") + (unattr > 0.05
        ? '<div class="pie-seg unattr" style="width:' + Math.max(0, Math.min(100, unattr)) + '%" title="Вне плагина: ' + unattr + '%"></div>'
        : "");

      const legend = slices.map((sl) =>
        '<span class="leg-item"><span class="swatch" style="background:' + esc(sl.color) + '"></span>' + esc(sl.displayName) + ' <b>' + sl.spentPct + '%</b></span>'
      ).join("") + (unattr > 0.05
        ? '<span class="leg-item"><span class="swatch striped"></span>Вне плагина <b>' + unattr + '%</b></span>'
        : "") + '<span class="leg-item"><span class="swatch" style="background:#1e293b;border:1px solid #475569"></span>Свободно <b>' + rem + '%</b></span>';

      const freshBadge = !pool.hasLive
        ? '<span class="pill">Ожидание Agy</span>'
        : pool.stale
          ? '<span class="pill warn">Устарело · ' + esc(fmtAge(pool.updatedAt)) + '</span>'
          : '<span class="pill live"><span class="live-dot"></span>Agy · ' + esc(fmtAge(pool.updatedAt)) + '</span>';

      const distBanner = isAdmin && unattr >= 0.1
        ? '<div class="dist-box"><div class="row" style="justify-content:space-between"><div><b>Вне плагина: ' + unattr + '%</b><div class="hint">Потрачено с телефона, браузера или до установки плагина</div></div><button class="btn amber sm" data-dist-pool="' + esc(pool.poolKey) + '">Распределить вручную</button></div></div>'
        : "";

      return '<div class="card">'
        + '<div class="card-head"><div><div class="pool-title">' + esc(pool.label) + '</div>'
        + '<div class="hint">Сброс через: <b data-rst="' + esc(pool.resetIso || "") + '">' + esc(fmtDur(rstSec)) + '</b></div></div>'
        + '<div style="text-align:right"><div class="big-num ' + remColor(rem) + '">' + rem.toFixed(1) + '%</div><div class="hint">осталось в Agy</div></div></div>'
        + '<div class="pie-bar">' + barSegs + '</div>'
        + '<div class="legend">' + legend + '</div>'
        + '<div class="meta-line"><span>Потрачено Google: <b>' + used.toFixed(1) + '%</b></span>' + freshBadge + '</div>'
        + (pool.sourceDeviceName ? '<div class="hint" style="margin-top:4px">Источник: ПК ' + esc(pool.sourceDeviceName) + '</div>' : '')
        + distBanner
        + '</div>';
    }

    function renderMemberGauge(label, ms, pool) {
      if (!ms || !pool) return "";
      const pPct = Math.max(0, Number(ms.personalPct || 0));
      const cls = pPct >= 100 ? "danger" : (pPct >= 80 ? "warn" : "");
      return '<div class="card">'
        + '<div class="card-head"><div><div class="pool-title">' + esc(label) + '</div>'
        + '<div class="hint">Доля: <b>' + ms.sharePct + '%</b>' + (ms.bonusPct > 0 ? ' + <span style="color:#86efac">бонус ' + ms.bonusPct + '%</span>' : '') + '</div></div>'
        + '<div style="text-align:right"><div class="big-num ' + remColor(100 - pPct) + '">' + pPct.toFixed(1) + '%</div><div class="hint">вашей квоты</div></div></div>'
        + '<div class="meter"><div class="' + cls + '" style="width:' + Math.min(100, pPct) + '%"></div></div>'
        + '<div class="meta-line"><span>Потрачено: <b>' + ms.spentPlanPct + '%</b> подписки</span><span>Доступно: <b style="color:#86efac">' + ms.effectiveAvailablePlanPct + '%</b> подписки</span></div>'
        + '<div class="meta-line"><span>В общем пуле Agy: <b>' + pool.googleRemainingPct.toFixed(1) + '%</b></span><span>Сброс: <b data-rst="' + esc(pool.resetIso || "") + '">' + esc(fmtDur(liveResetSec(pool))) + '</b></span></div>'
        + '</div>';
    }

    function renderMemberCard(acc) {
      const act = acc.activeTurn;
      const actBadge = act
        ? '<span class="pill live"><span class="live-dot"></span>' + (act.status === "active" ? "Сейчас: " : "Завершил: ") + esc(act.modelName || act.bucket) + '</span>'
        : '<span class="pill">' + esc(fmtAge(acc.lastSeenAt)) + '</span>';

      const poolMini = POOL_KEYS.map((pk) => {
        const ms = acc.pools?.[pk] || {};
        const lbl = pk === "gemini_5h" ? "G 5ч" : pk === "gemini_7d" ? "G 7д" : pk === "claudeGpt_5h" ? "C 5ч" : "C 7д";
        const pct = Number(ms.personalPct || 0);
        return '<div style="background:#0c1320;border:1px solid var(--border);border-radius:9px;padding:6px 8px;font-size:12px">'
          + '<div class="row" style="justify-content:space-between"><span class="hint">' + lbl + '</span><b>' + pct.toFixed(0) + '%</b></div>'
          + '<div class="hint">' + (ms.spentPlanPct ?? 0) + ' / ' + (ms.totalQuotaPct ?? 0) + '%' + (ms.bonusPct > 0 ? ' (+' + ms.bonusPct + ')' : '') + '</div></div>';
      }).join("");

      return '<div class="card">'
        + '<div class="card-head"><div class="row"><span class="swatch" style="width:14px;height:14px;background:' + esc(acc.color) + '"></span>'
        + '<div><div style="font-weight:700;font-size:15px">' + esc(acc.displayName) + (acc.isAdmin ? ' <span class="pill" style="padding:1px 6px;font-size:10px">админ</span>' : '') + '</div>'
        + '<div class="hint">@' + esc(acc.login) + ' · ПК: ' + acc.deviceCount + '</div></div></div>'
        + (acc.enabled ? actBadge : '<span class="pill err">Пауза</span>') + '</div>'
        + '<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:10px 0">' + poolMini + '</div>'
        + '<div class="row" style="justify-content:space-between;margin:8px 0">'
        + '<div class="row"><span class="hint">Код:</span><span class="code-pill">' + esc(acc.inviteCode || "—") + '</span>'
        + '<button class="btn sm" data-copy="' + esc(acc.inviteCode || "") + '">Копир.</button>'
        + '<button class="btn sm" title="Новый код" data-regen="' + esc(acc.id) + '">↻</button></div>'
        + '<span class="hint">' + esc(MODE_RU[acc.enforcementMode] || acc.enforcementMode) + '</span></div>'
        + '<div class="sep"></div>'
        + '<div class="row">'
        + '<button class="btn sm green" data-bonus="' + esc(acc.id) + '">+10% бонус</button>'
        + '<button class="btn sm" data-toggle="' + esc(acc.id) + '" data-en="' + (acc.enabled ? "0" : "1") + '">' + (acc.enabled ? "Пауза" : "Включить") + '</button>'
        + '<button class="btn sm primary" data-edit="' + esc(acc.id) + '">Настроить</button>'
        + (acc.isAdmin ? '' : '<button class="btn sm danger" data-del="' + esc(acc.id) + '">Удалить</button>')
        + '</div></div>';
    }

    function renderDistModal() {
      if (!S.distPool || !S.adminData) return "";
      const pool = S.adminData.pools[S.distPool];
      if (!pool) return "";
      const opts = (S.adminData.accounts || []).map((a) =>
        '<option value="' + esc(a.id) + '">' + esc(a.displayName) + ' (@' + esc(a.login) + ')</option>'
      ).join("");
      return '<div class="modal-bg" id="modal-bg"><div class="card modal">'
        + '<div class="card-head"><div><div class="pool-title">Распределить «Вне плагина»: ' + esc(pool.label) + '</div>'
        + '<div class="hint">Не распределено сейчас: <b>' + pool.unattributedPct + '%</b> подписки</div></div>'
        + '<button class="btn sm" id="close-modal">✕</button></div>'
        + '<label>Сколько процентов распределить (пусто = всё)</label>'
        + '<input id="dist-amt" type="number" step="0.1" min="0.1" max="' + pool.unattributedPct + '" value="' + pool.unattributedPct + '" />'
        + '<div class="sep"></div>'
        + '<div class="row"><button class="btn primary" id="dist-even">Поровну всем</button>'
        + '<button class="btn green" id="dist-share">По долям</button></div>'
        + '<label>Или записать конкретному участнику</label>'
        + '<div class="row"><select id="dist-acc" style="flex:1">' + opts + '</select>'
        + '<button class="btn amber" id="dist-one">Назначить</button></div>'
        + '<div class="sep"></div>'
        + '<div class="row" style="justify-content:space-between"><span class="hint">Сбросить распределение (вернёт в «Вне плагина»)</span>'
        + '<button class="btn sm danger" id="dist-reset">Сбросить</button></div>'
        + '</div></div>';
    }

    function renderEditModal() {
      if (!S.editAccId || !S.adminData) return "";
      const acc = (S.adminData.accounts || []).find((a) => a.id === S.editAccId);
      if (!acc) return "";
      return '<div class="modal-bg" id="modal-bg"><div class="card modal">'
        + '<div class="card-head"><div class="pool-title">Настройки: ' + esc(acc.displayName) + '</div>'
        + '<button class="btn sm" id="close-modal">✕</button></div>'
        + '<label>Имя</label><input id="ed-name" value="' + esc(acc.displayName) + '" />'
        + '<label>Режим ограничения</label>'
        + '<select id="ed-mode">'
        + '<option value="hard_block"' + (acc.enforcementMode === "hard_block" ? " selected" : "") + '>Жёсткий стоп (блокировать все модели на 100%)</option>'
        + '<option value="heavy_only_block"' + (acc.enforcementMode === "heavy_only_block" ? " selected" : "") + '>Только лёгкие (Neon/Carbon/Claude стоп, Helium/Flash OK)</option>'
        + '<option value="warn_only"' + (acc.enforcementMode === "warn_only" ? " selected" : "") + '>Только предупреждать</option>'
        + '</select>'
        + '<div class="sep"></div><div class="hint" style="margin-bottom:6px"><b>Доли подписки (%)</b></div>'
        + sliderHtml("g5", "Gemini 5ч", acc.gemini5hPct)
        + sliderHtml("g7", "Gemini 7д", acc.gemini7dPct)
        + sliderHtml("c5", "Claude/GPT 5ч", acc.claude5hPct)
        + sliderHtml("c7", "Claude/GPT 7д", acc.claude7dPct)
        + '<div class="sep"></div><div class="hint" style="margin-bottom:6px"><b>Ручная правка уже потраченного (%)</b></div>'
        + spentRow("gemini_5h", "Gemini 5ч", acc.pools?.gemini_5h?.spentPlanPct || 0)
        + spentRow("gemini_7d", "Gemini 7д", acc.pools?.gemini_7d?.spentPlanPct || 0)
        + spentRow("claudeGpt_5h", "Claude/GPT 5ч", acc.pools?.claudeGpt_5h?.spentPlanPct || 0)
        + spentRow("claudeGpt_7d", "Claude/GPT 7д", acc.pools?.claudeGpt_7d?.spentPlanPct || 0)
        + '<label>Новый пароль (необязательно, мин. 4 символа)</label>'
        + '<input id="ed-pw" type="password" placeholder="Оставить без изменений" />'
        + '<div class="row" style="justify-content:flex-end;margin-top:14px">'
        + '<button class="btn" id="close-modal-2">Отмена</button>'
        + '<button class="btn primary" id="save-acc">Сохранить</button></div>'
        + '</div></div>';
    }

    function sliderHtml(id, lbl, val) {
      return '<div class="slider-row"><span>' + lbl + '</span><input type="range" min="0" max="100" step="1" id="sl-' + id + '" data-sl="sv-' + id + '" value="' + Number(val ?? 50) + '" /><b id="sv-' + id + '">' + Number(val ?? 50) + '%</b></div>';
    }

    function spentRow(pk, lbl, val) {
      return '<div class="row" style="justify-content:space-between;margin:5px 0"><span class="hint">' + lbl + '</span>'
        + '<div class="row"><input id="sp-' + pk + '" type="number" step="0.1" min="0" max="100" value="' + Number(val || 0) + '" style="width:90px;padding:5px 8px" />'
        + '<button class="btn sm" data-set-spent="' + pk + '">OK</button></div></div>';
    }

    function renderAddModal() {
      if (!S.showAdd) return "";
      return '<div class="modal-bg" id="modal-bg"><div class="card modal">'
        + '<div class="card-head"><div class="pool-title">Новый участник семьи</div>'
        + '<button class="btn sm" id="close-modal">✕</button></div>'
        + '<label>Имя (как отображать)</label><input id="na-name" placeholder="Например: Маша" />'
        + '<label>Логин (латиница)</label><input id="na-login" placeholder="masha" />'
        + '<label>Пароль (необязательно — можно входить по коду FQG-XXXX)</label><input id="na-pw" type="password" />'
        + '<label>Доля подписки по умолчанию (%)</label><input id="na-share" type="number" min="0" max="100" value="25" />'
        + '<div class="row" style="justify-content:flex-end;margin-top:14px">'
        + '<button class="btn" id="close-modal-2">Отмена</button>'
        + '<button class="btn primary" id="create-acc">Создать</button></div>'
        + '</div></div>';
    }

    function renderLogin() {
      const m = S.loginMode;
      let fields = "";
      if (m === "invite") {
        fields = '<label>Код приглашения</label><input id="lg-code" placeholder="FQG-XXXX" autocomplete="off" style="text-transform:uppercase;letter-spacing:1.5px;font-weight:700;text-align:center" />';
      } else if (m === "password") {
        fields = '<label>Логин</label><input id="lg-user" placeholder="admin" autocomplete="username" />'
          + '<label>Пароль</label><input id="lg-pw" type="password" autocomplete="current-password" />';
      } else {
        fields = '<label>Admin Token (из настроек Cloudflare)</label><input id="lg-admtok" type="password" placeholder="fqg_adm_..." />';
      }
      return '<div class="card login-card">'
        + '<div class="brand" style="margin-bottom:14px"><span class="dot-logo">Q</span><div><div>Family Quota Guard</div><div class="sub-muted">v5.0 · Zero-Drift Edition</div></div></div>'
        + '<div class="mode-seg">'
        + '<button class="tab-btn ' + (m === "invite" ? "active" : "") + '" data-lmode="invite">Код</button>'
        + '<button class="tab-btn ' + (m === "password" ? "active" : "") + '" data-lmode="password">Пароль</button>'
        + '<button class="tab-btn ' + (m === "token" ? "active" : "") + '" data-lmode="token">Токен</button>'
        + '</div>'
        + '<form id="login-form">' + fields
        + (S.err ? '<div style="color:#fca5a5;font-size:12px;margin-top:8px">' + esc(S.err) + '</div>' : '')
        + '<button class="btn primary" style="width:100%;margin-top:14px;padding:10px" type="submit">Войти</button>'
        + '</form></div>';
    }

    function renderSettingsTab() {
      const meta = S.adminData?.meta || {};
      const pu = meta.pluginUpdate || {};
      const audit = S.adminData?.audit || [];
      return '<div class="grid-2">'
        + '<div class="card"><div class="pool-title" style="margin-bottom:10px">Параметры подписки</div>'
        + '<label>Тариф</label>'
        + '<select id="st-plan">'
        + ['ultra_5x','ultra_20x','pro','team_premium','team_standard','custom'].map((k) =>
            '<option value="' + k + '"' + (meta.plan === k ? " selected" : "") + '>' + k + '</option>'
          ).join("")
        + '</select>'
        + '<label>Основной Google email подписки (защита от чужих аккаунтов)</label>'
        + '<input id="st-email" value="' + esc(meta.primaryGoogleEmail || "") + '" placeholder="owner@gmail.com" />'
        + '<label>Поведение при офлайне плагина</label>'
        + '<select id="st-off">'
        + '<option value="use_cache"' + (meta.offlineBehavior === "use_cache" ? " selected" : "") + '>Использовать последний снимок</option>'
        + '<option value="fail_open"' + (meta.offlineBehavior === "fail_open" ? " selected" : "") + '>Разрешать (fail_open)</option>'
        + '<option value="fail_closed"' + (meta.offlineBehavior === "fail_closed" ? " selected" : "") + '>Блокировать (fail_closed)</option>'
        + '</select>'
        + '<button class="btn primary" id="save-settings" style="margin-top:12px">Сохранить настройки</button>'
        + '<div class="sep"></div>'
        + '<div class="hint">OTA-обновление плагина: <b>' + (pu.enabled ? ("вкл · v" + esc(pu.latestVersion)) : "выкл") + '</b></div>'
        + '<div class="hint">Миграция из старой D1: <b>' + (meta.migratedV4 ? "выполнена" : "не требовалась") + '</b></div>'
        + '</div>'
        + '<div class="card"><div class="pool-title" style="margin-bottom:10px">Журнал событий</div>'
        + (audit.slice(0, 14).map((e) =>
            '<div class="audit-row"><span><b>' + esc(e.eventType) + '</b> <span class="hint">' + esc(e.accountId || "") + '</span></span>'
            + '<span class="hint">' + esc(fmtAge(e.ts)) + '</span></div>'
          ).join("") || '<div class="hint">Пока пусто</div>')
        + '</div></div>';
    }

    function render() {
      const root = document.getElementById("app");
      if (!S.token && !S.adminToken) {
        root.innerHTML = renderLogin();
        bindLogin();
        return;
      }

      const d = S.isAdmin ? S.adminData : S.clientData;
      const planLabel = S.isAdmin ? (d?.meta?.planLabel || "Google AI Ultra") : (d?.plan?.label || "Google AI Ultra");
      const titleWho = S.isAdmin ? "Админ-панель" : (d?.account?.displayName || S.login || "Участник");

      let body = "";
      if (!d) {
        body = '<div class="card" style="text-align:center;padding:40px"><div class="hint">Подключение к Family Quota Hub...</div></div>';
      } else if (S.isAdmin) {
        const tabs = '<div class="tabs">'
          + '<button class="tab-btn ' + (S.tab === "overview" ? "active" : "") + '" data-tab="overview">Пулы Agy</button>'
          + '<button class="tab-btn ' + (S.tab === "members" ? "active" : "") + '" data-tab="members">Участники (' + (d.accounts?.length || 0) + ')</button>'
          + '<button class="tab-btn ' + (S.tab === "settings" ? "active" : "") + '" data-tab="settings">Настройки и журнал</button>'
          + '</div>';
        if (S.tab === "overview") {
          body = tabs + '<div class="grid-2">' + POOL_KEYS.map((pk) => renderPieCard(d.pools?.[pk], true)).join("") + '</div>';
        } else if (S.tab === "members") {
          body = tabs + '<div class="row" style="justify-content:space-between;margin-bottom:12px">'
            + '<div class="hint">Добавляйте участников и отправляйте им короткий код <b>FQG-XXXX</b></div>'
            + '<div class="row"><button class="btn" id="btn-eq">Поровну всем</button><button class="btn primary" id="btn-add">+ Участник</button></div></div>'
            + '<div class="grid-members">' + (d.accounts || []).map(renderMemberCard).join("") + '</div>';
        } else {
          body = tabs + renderSettingsTab();
        }
      } else {
        const acc = d.account;
        body = '<div class="grid-2" style="margin-bottom:14px">'
          + renderMemberGauge("Gemini (5ч)", acc?.pools?.gemini_5h, d.pools?.gemini_5h)
          + renderMemberGauge("Gemini (7д)", acc?.pools?.gemini_7d, d.pools?.gemini_7d)
          + renderMemberGauge("Claude / GPT (5ч)", acc?.pools?.claudeGpt_5h, d.pools?.claudeGpt_5h)
          + renderMemberGauge("Claude / GPT (7д)", acc?.pools?.claudeGpt_7d, d.pools?.claudeGpt_7d)
          + '</div>'
          + '<div class="card"><div class="pool-title" style="margin-bottom:8px">Общие пулы семьи (точное зеркало Agy)</div>'
          + '<div class="grid-2">' + POOL_KEYS.map((pk) => renderPieCard(d.pools?.[pk], false)).join("") + '</div></div>';
      }

      root.innerHTML = '<header class="top">'
        + '<div class="brand"><span class="dot-logo">Q</span><div><div>Family Quota Guard <span class="hint">v' + esc(d?.version || "5.0") + '</span></div>'
        + '<div class="sub-muted">' + esc(planLabel) + ' · ' + esc(titleWho) + '</div></div></div>'
        + '<div class="row"><span id="ws-pill" class="pill ' + (S.wsOk ? "live" : "warn") + '"><span class="live-dot"></span>' + (S.wsOk ? "Live" : "Переподключение...") + '</span>'
        + '<button class="btn sm" id="btn-refresh">Обновить</button>'
        + '<button class="btn sm" id="btn-logout">Выйти</button></div></header>'
        + body + renderDistModal() + renderEditModal() + renderAddModal();

      bindApp();
    }

    function bindLogin() {
      document.querySelectorAll("[data-lmode]").forEach((b) => {
        b.onclick = () => { S.loginMode = b.dataset.lmode; S.err = ""; render(); };
      });
      const form = document.getElementById("login-form");
      if (!form) return;
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        S.err = "";
        try {
          if (S.loginMode === "token") {
            const tok = document.getElementById("lg-admtok").value.trim();
            if (!tok) throw new Error("Введите Admin Token");
            S.adminToken = tok; S.token = tok; S.isAdmin = true; S.login = "admin";
            S.adminData = await api("GET", "/api/v5/admin/overview", undefined, true);
            saveSession(); connectWs(); render();
            return;
          }
          const payload = S.loginMode === "invite"
            ? { inviteCode: document.getElementById("lg-code").value.trim() }
            : { login: document.getElementById("lg-user").value.trim(), password: document.getElementById("lg-pw").value };
          const res = await api("POST", "/api/v5/auth/login", payload, false);
          S.token = res.sessionToken;
          S.isAdmin = Boolean(res.isAdmin);
          S.adminToken = S.isAdmin ? res.sessionToken : "";
          S.login = res.login || "";
          if (S.isAdmin && res.overview) S.adminData = res.overview;
          else S.clientData = res;
          saveSession(); connectWs(); render();
        } catch (e) {
          S.err = String(e.message || e);
          render();
        }
      };
    }

    function bindApp() {
      const btnRef = document.getElementById("btn-refresh");
      if (btnRef) btnRef.onclick = () => { refreshHttp(); toast("Обновлено"); };
      const btnOut = document.getElementById("btn-logout");
      if (btnOut) btnOut.onclick = clearSession;

      document.querySelectorAll("[data-tab]").forEach((b) => {
        b.onclick = () => { S.tab = b.dataset.tab; render(); };
      });
      document.querySelectorAll("[data-dist-pool]").forEach((b) => {
        b.onclick = () => { S.distPool = b.dataset.distPool; render(); };
      });
      document.querySelectorAll("[data-copy]").forEach((b) => {
        b.onclick = async () => {
          try { await navigator.clipboard.writeText(b.dataset.copy); toast("Код скопирован: " + b.dataset.copy); }
          catch { toast(b.dataset.copy); }
        };
      });
      document.querySelectorAll("[data-regen]").forEach((b) => {
        b.onclick = async () => {
          try {
            const res = await api("POST", "/api/v5/admin/accounts", { id: b.dataset.regen, regenerateInvite: true }, true);
            S.adminData = res.overview; toast("Новый код создан"); render();
          } catch (e) { toast(e.message, true); }
        };
      });
      document.querySelectorAll("[data-bonus]").forEach((b) => {
        b.onclick = async () => {
          const pk = prompt("На какой пул дать +10% до сброса? (gemini_5h, gemini_7d, claudeGpt_5h, claudeGpt_7d)", "gemini_5h");
          if (!pk) return;
          try {
            const res = await api("POST", "/api/v5/admin/accounts", { id: b.dataset.bonus, bonusAdd: { poolKey: pk.trim(), pct: 10 } }, true);
            S.adminData = res.overview; toast("+10% добавлено до сброса"); render();
          } catch (e) { toast(e.message, true); }
        };
      });
      document.querySelectorAll("[data-toggle]").forEach((b) => {
        b.onclick = async () => {
          try {
            const res = await api("POST", "/api/v5/admin/accounts", { id: b.dataset.toggle, enabled: b.dataset.en === "1" }, true);
            S.adminData = res.overview; toast(b.dataset.en === "1" ? "Включён" : "На паузе"); render();
          } catch (e) { toast(e.message, true); }
        };
      });
      document.querySelectorAll("[data-edit]").forEach((b) => {
        b.onclick = () => { S.editAccId = b.dataset.edit; render(); };
      });
      document.querySelectorAll("[data-del]").forEach((b) => {
        b.onclick = async () => {
          if (!confirm("Удалить участника?")) return;
          try {
            const res = await api("DELETE", "/api/v5/admin/accounts/" + encodeURIComponent(b.dataset.del), undefined, true);
            S.adminData = res.overview; toast("Удалён"); render();
          } catch (e) { toast(e.message, true); }
        };
      });

      const btnEq = document.getElementById("btn-eq");
      if (btnEq) btnEq.onclick = async () => {
        try {
          const res = await api("POST", "/api/v5/admin/equalize", {}, true);
          S.adminData = res.overview; toast("Доли выровнены поровну"); render();
        } catch (e) { toast(e.message, true); }
      };
      const btnAdd = document.getElementById("btn-add");
      if (btnAdd) btnAdd.onclick = () => { S.showAdd = true; render(); };

      const closeModal = () => { S.distPool = null; S.editAccId = null; S.showAdd = false; render(); };
      const cm = document.getElementById("close-modal"); if (cm) cm.onclick = closeModal;
      const cm2 = document.getElementById("close-modal-2"); if (cm2) cm2.onclick = closeModal;
      const mbg = document.getElementById("modal-bg");
      if (mbg) mbg.onclick = (e) => { if (e.target === mbg) closeModal(); };

      const doDist = async (mode) => {
        const amt = parseFloat(document.getElementById("dist-amt").value);
        const body = { poolKey: S.distPool, mode, amountPct: Number.isFinite(amt) ? amt : undefined };
        if (mode === "to_account") body.targetAccountId = document.getElementById("dist-acc").value;
        try {
          const res = await api("POST", "/api/v5/admin/distribute", body, true);
          S.adminData = res.overview; S.distPool = null; toast("Распределено!"); render();
        } catch (e) { toast(e.message, true); }
      };
      const de = document.getElementById("dist-even"); if (de) de.onclick = () => doDist("even");
      const ds = document.getElementById("dist-share"); if (ds) ds.onclick = () => doDist("by_share");
      const d1 = document.getElementById("dist-one"); if (d1) d1.onclick = () => doDist("to_account");
      const dr = document.getElementById("dist-reset"); if (dr) dr.onclick = async () => {
        if (!confirm("Сбросить распределение для этого пула?")) return;
        try {
          const res = await api("POST", "/api/v5/admin/distribute", { action: "reset_pool", poolKey: S.distPool }, true);
          S.adminData = res.overview; S.distPool = null; toast("Сброшено"); render();
        } catch (e) { toast(e.message, true); }
      };

      const saveAcc = document.getElementById("save-acc");
      document.querySelectorAll("[data-sl]").forEach((el) => {
        el.oninput = () => {
          const out = document.getElementById(el.dataset.sl);
          if (out) out.textContent = el.value + "%";
        };
      });
      if (saveAcc) saveAcc.onclick = async () => {
        const payload = {
          id: S.editAccId,
          displayName: document.getElementById("ed-name").value.trim(),
          enforcementMode: document.getElementById("ed-mode").value,
          gemini5hPct: Number(document.getElementById("sl-g5").value),
          gemini7dPct: Number(document.getElementById("sl-g7").value),
          claude5hPct: Number(document.getElementById("sl-c5").value),
          claude7dPct: Number(document.getElementById("sl-c7").value)
        };
        const pw = document.getElementById("ed-pw").value;
        if (pw) payload.password = pw;
        try {
          const res = await api("POST", "/api/v5/admin/accounts", payload, true);
          S.adminData = res.overview; S.editAccId = null; toast("Сохранено"); render();
        } catch (e) { toast(e.message, true); }
      };

      document.querySelectorAll("[data-set-spent]").forEach((b) => {
        b.onclick = async () => {
          const pk = b.dataset.setSpent;
          const val = parseFloat(document.getElementById("sp-" + pk).value);
          try {
            const res = await api("POST", "/api/v5/admin/distribute", {
              action: "set_spent", poolKey: pk, accountId: S.editAccId, spentPct: val
            }, true);
            S.adminData = res.overview; toast("Обновлено: " + res.result.actualSpentPct + "%"); render();
          } catch (e) { toast(e.message, true); }
        };
      });

      const createAcc = document.getElementById("create-acc");
      if (createAcc) createAcc.onclick = async () => {
        const share = Number(document.getElementById("na-share").value || 25);
        try {
          const res = await api("POST", "/api/v5/admin/accounts", {
            displayName: document.getElementById("na-name").value.trim(),
            login: document.getElementById("na-login").value.trim(),
            password: document.getElementById("na-pw").value,
            gemini5hPct: share, gemini7dPct: share, claude5hPct: share, claude7dPct: share
          }, true);
          S.adminData = res.overview; S.showAdd = false;
          toast("Создан! Код: " + (res.account?.inviteCode || ""));
          render();
        } catch (e) { toast(e.message, true); }
      };

      const saveSt = document.getElementById("save-settings");
      if (saveSt) saveSt.onclick = async () => {
        try {
          const res = await api("PATCH", "/api/v5/admin/settings", {
            plan: document.getElementById("st-plan").value,
            primaryGoogleEmail: document.getElementById("st-email").value.trim(),
            offlineBehavior: document.getElementById("st-off").value
          }, true);
          S.adminData = res.overview; toast("Настройки сохранены"); render();
        } catch (e) { toast(e.message, true); }
      };
    }

    // Live 1s countdown ticks with zero server traffic
    setInterval(() => {
      document.querySelectorAll("[data-rst]").forEach((el) => {
        const iso = el.getAttribute("data-rst");
        if (!iso) return;
        const ts = Date.parse(iso);
        if (!Number.isFinite(ts)) return;
        el.textContent = fmtDur(Math.max(0, Math.floor((ts - Date.now()) / 1000)));
      });
    }, 1000);

    loadSession();
    render();
    if (S.token || S.adminToken) {
      refreshHttp();
      connectWs();
    }
  })();
  </script>
</body>
</html>`;
