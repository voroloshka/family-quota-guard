/**
 * Family Quota Guard v5.0 ("Zero-Drift Edition") — Cloudflare Worker Entrypoint.
 * Routes `/` to the live Web PWA dashboard and `/api/*` to the single global
 * `FamilyQuotaHub` SQLite Durable Object.
 */

export { FamilyQuotaHub } from "./hub.js";
import { WEB_UI_HTML } from "./web_ui.js";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Account-Token, X-Admin-Token",
          "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
        },
      });
    }

    if (path.startsWith("/api/")) {
      const id = env.HUB.idFromName("global");
      const stub = env.HUB.get(id);
      return stub.fetch(request);
    }

    if (path === "/" || path === "/index.html") {
      return new Response(WEB_UI_HTML, {
        status: 200,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }

    return new Response("Not Found", { status: 404 });
  },
};
