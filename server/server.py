#!/usr/bin/env python3
"""Central HTTP server for Family Quota Guard v4.0 (REST API + Web Admin UI).

Pure Python 3.11+ stdlib (ThreadingHTTPServer + SQLite WAL).
100% API-compatible with Cloudflare Workers backend for instant VM migration.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.db import APP_VERSION, QuotaDatabase  # noqa: E402
from shared.quota_core import evaluate_policy, parse_usage_text, utc_iso  # noqa: E402

WEB_ADMIN_HTML_PATH = Path(__file__).resolve().parent / "web_admin.html"


def _read_json_body(handler: BaseHTTPRequestHandler, max_bytes: int = 4_194_304) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return {}
    if length > max_bytes:
        raise ValueError("Payload too large")
    raw = handler.rfile.read(length)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def _extract_bearer(headers: Any, header_name: str) -> str:
    direct = str(headers.get(header_name) or "").strip()
    if direct:
        return direct
    auth = str(headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": f"FamilyQuotaGuard/{APP_VERSION}"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw else {}
            return resp.status, (obj if isinstance(obj, dict) else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw else {"error": str(exc)}
        except Exception:
            obj = {"error": str(exc)}
        return exc.code, obj
    except Exception as exc:
        return 0, {"error": str(exc)}


class QuotaRequestHandler(BaseHTTPRequestHandler):
    server_version = f"FamilyQuotaGuard/{APP_VERSION}"

    @property
    def db(self) -> QuotaDatabase:
        return self.server.db  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("QUOTA_VERBOSE"):
            super().log_message(fmt, *args)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Account-Token, X-Admin-Token, X-Cluster-Secret")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def _require_account(self) -> dict[str, Any] | None:
        tok = _extract_bearer(self.headers, "X-Account-Token")
        acc = self.db.authenticate_account(tok)
        if not acc:
            self._send_json(401, {"error": "Требуется повторный вход (недействительная сессия)"})
            return None
        return acc

    def _require_admin(self) -> bool:
        cred = _extract_bearer(self.headers, "X-Admin-Token")
        if not self.db.verify_admin(cred):
            self._send_json(401, {"error": "Требуются права администратора"})
            return False
        return True

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path in ("/healthz", "/api/v1/health"):
            sub = self.db.get_subscription()
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "runtime": "python-sqlite",
                    "plan": sub.get("plan", "ultra_5x"),
                    "planLabel": sub.get("planLabel", "Google AI Ultra (5x)"),
                    "time": utc_iso(),
                },
            )
            return

        if path in ("/", "/admin", "/index.html"):
            if WEB_ADMIN_HTML_PATH.is_file():
                self._send_html(200, WEB_ADMIN_HTML_PATH.read_text(encoding="utf-8"))
            else:
                self._send_html(404, "<h1>web_admin.html not found</h1>")
            return

        if path == "/api/v1/auth/status":
            cl = self.db.public_cluster()
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "needsAdminSetup": self.db.needs_admin_setup(),
                    "hasAccounts": self.db.has_any_accounts(),
                    "requireSetupToken": bool(os.environ.get("QUOTA_ADMIN_TOKEN", "").strip()) and self.db.has_any_accounts(),
                    "redirectServerUrl": cl["redirectServerUrl"],
                    "backupServerUrl": cl["backupServerUrl"],
                },
            )
            return

        if path == "/api/v1/client/status":
            acc = self._require_account()
            if not acc:
                return
            cl = self.db.public_cluster()
            self._send_json(
                200,
                {
                    "ok": True,
                    "account": self.db.build_account_status(acc),
                    "redirectServerUrl": cl["redirectServerUrl"],
                    "backupServerUrl": cl["backupServerUrl"],
                },
            )
            return

        if path == "/api/v1/admin/state-bundle":
            adm_ok = self.db.verify_admin(_extract_bearer(self.headers, "X-Admin-Token"))
            cl_ok = self.db.verify_cluster_secret(str(self.headers.get("X-Cluster-Secret") or ""))
            if not adm_ok and not cl_ok:
                self._send_json(401, {"error": "Требуются права администратора"})
                return
            self._send_json(200, {"ok": True, "bundle": self.db.export_state_bundle()})
            return

        if path == "/api/v1/admin/overview":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "overview": self.db.build_admin_overview()})
            return

        self._send_json(404, {"error": f"Not found: {path}"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = _read_json_body(self)
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        if path == "/api/v1/auth/setup":
            try:
                res = self.db.setup_admin(
                    str(body.get("login") or "admin"),
                    str(body.get("password") or ""),
                    str(body.get("displayName") or "Администратор"),
                    str(body.get("setupToken") or _extract_bearer(self.headers, "X-Admin-Token") or ""),
                )
            except PermissionError as exc:
                self._send_json(409, {"error": str(exc)})
                return
            except ValueError as exc:
                if str(exc) == "auth_required":
                    self._send_json(401, {"error": "Введите текущий QUOTA_ADMIN_TOKEN"})
                else:
                    self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, res)
            return

        if path == "/api/v1/auth/login":
            try:
                res = self.db.login_with_password(str(body.get("login") or ""), str(body.get("password") or ""))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except PermissionError as exc:
                self._send_json(401, {"error": str(exc)})
                return
            self._send_json(200, res)
            return

        if path in ("/api/v1/client/sync", "/api/v1/client/check"):
            acc = self._require_account()
            if not acc:
                return
            device_id = str(body.get("deviceId") or "").strip() or f"legacy_{str(body.get('hostname') or 'default').lower()}"
            device_name = str(body.get("deviceName") or "")
            hostname = str(body.get("hostname") or "")
            platform_name = str(body.get("platform") or "")
            plugin_ver = str(body.get("pluginVersion") or APP_VERSION)
            model_name = str(body.get("modelName") or "")
            is_sub_heavy = bool(body.get("isSubagentHeavy", False))

            dev_enabled = self.db.touch_device(
                acc["id"],
                device_id=device_id,
                device_name=device_name,
                hostname=hostname,
                platform=platform_name,
                plugin_version=plugin_ver,
                model_name=model_name,
            )

            mutated = False
            if isinstance(body.get("lsSnapshot"), dict):
                sres = self.db.apply_google_sync(
                    acc,
                    device_id,
                    body["lsSnapshot"],
                    is_turn_sync=bool(body.get("isTurnSync", False)),
                    client_deltas=body.get("clientDeltas") if isinstance(body.get("clientDeltas"), dict) else None,
                    client_pre_ts=float(body.get("clientPreTs") or 0.0),
                    active_bucket=str(body.get("activeBucket") or ""),
                )
                mutated = bool(sres.get("applied"))

            if body.get("exhaustedBucket"):
                self.db.record_exhausted(acc["id"], str(body["exhaustedBucket"]), model_name, device_id)
                mutated = True

            if mutated:
                self.db.schedule_mirror()

            status = self.db.build_account_status(acc)
            if not dev_enabled:
                decision = {
                    "action": "block",
                    "bucket": "gemini",
                    "window": None,
                    "usedPctOfPersonal": 100.0,
                    "usedPctOfPlan": 0.0,
                    "resetInSec": 0,
                    "thresholdBucket": "device_disabled",
                    "reason": f"⛔ Устройство «{device_name or hostname or device_id}» отключено администратором.",
                }
            else:
                decision = evaluate_policy(status, model_name, is_sub_heavy)
            cl = self.db.public_cluster()
            self._send_json(
                200,
                {
                    "ok": True,
                    "decision": decision,
                    "account": status,
                    "defaults": self.db.get_defaults(),
                    "redirectServerUrl": cl["redirectServerUrl"],
                    "backupServerUrl": cl["backupServerUrl"],
                    "pluginUpdate": cl.get("pluginUpdate"),
                },
            )
            return

        if path == "/api/v1/client/report-event":
            acc = self._require_account()
            if not acc:
                return
            self.db.record_client_event(acc["id"], str(body.get("eventType") or "info"), body.get("details") if isinstance(body.get("details"), dict) else {})
            self._send_json(200, {"ok": True})
            return

        if path == "/api/v1/admin/state-bundle":
            adm_ok = self.db.verify_admin(_extract_bearer(self.headers, "X-Admin-Token"))
            cl_ok = self.db.verify_cluster_secret(str(self.headers.get("X-Cluster-Secret") or ""))
            if not adm_ok and not cl_ok:
                self._send_json(401, {"error": "Требуются права администратора"})
                return
            bundle = body["bundle"] if isinstance(body.get("bundle"), dict) else body
            cnt = self.db.import_state_bundle(bundle, apply_cluster=bool(body.get("applyCluster", False)))
            out: dict[str, Any] = {"ok": True, "importedAccounts": cnt}
            if adm_ok:
                out["overview"] = self.db.build_admin_overview()
            self._send_json(200, out)
            return

        if path == "/api/v1/admin/bootstrap":
            if not self._require_admin():
                return
            self._send_json(200, self.db.bootstrap_admin(body))
            return

        if path == "/api/v1/admin/verify":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/pull-from-server":
            if not self._require_admin():
                return
            src = str(body.get("sourceServerUrl") or "").strip().rstrip("/")
            if not src:
                self._send_json(400, {"error": "Укажите sourceServerUrl"})
                return
            adm_tok = str(body.get("adminToken") or "").strip()
            cl_sec = str(body.get("clusterSecret") or "").strip()
            if not adm_tok and not cl_sec and body.get("login") and body.get("password"):
                lc, lr = _http_json("POST", f"{src}/api/v1/auth/login", {"login": body["login"], "password": body["password"]})
                if lc != 200 or not lr.get("sessionToken") or not lr.get("isAdmin"):
                    self._send_json(400, {"error": lr.get("error") or "Не удалось войти администратором на исходном сервере"})
                    return
                adm_tok = str(lr["sessionToken"])
            hdrs: dict[str, str] = {}
            if adm_tok:
                hdrs["X-Admin-Token"] = adm_tok
            if cl_sec:
                hdrs["X-Cluster-Secret"] = cl_sec
            bc, br = _http_json("GET", f"{src}/api/v1/admin/state-bundle", headers=hdrs)
            if bc != 200 or not isinstance(br.get("bundle"), dict):
                self._send_json(400, {"error": br.get("error") or f"Ошибка загрузки снимка (HTTP {bc})"})
                return
            cnt = self.db.import_state_bundle(br["bundle"], apply_cluster=False)
            self._send_json(200, {"ok": True, "importedAccounts": cnt, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/accounts":
            if not self._require_admin():
                return
            try:
                account, token = self.db.create_account(body)
            except ValueError as exc:
                self._send_json(409 if "занят" in str(exc) else 400, {"error": str(exc)})
                return
            self.db.schedule_mirror()
            self._send_json(201, {"ok": True, "account": account, "accountToken": token, "overview": self.db.build_admin_overview()})
            return

        if path.startswith("/api/v1/admin/accounts/") and path.endswith("/rotate-token"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) != 6:
                self._send_json(400, {"error": "Invalid account path"})
                return
            try:
                account, token = self.db.rotate_account_token(unquote(parts[4]))
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            self._send_json(200, {"ok": True, "account": account, "accountToken": token})
            return

        if path.startswith("/api/v1/admin/accounts/") and path.endswith("/reset-usage"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) != 6:
                self._send_json(400, {"error": "Invalid account path"})
                return
            try:
                account = self.db.reset_account_usage(unquote(parts[4]), str(body.get("bucket") or "both"))
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
            return

        if path.startswith("/api/v1/admin/accounts/") and path.endswith("/set-usage"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) != 6:
                self._send_json(400, {"error": "Invalid account path"})
                return
            try:
                account, applied, rebalanced = self.db.set_account_usage(unquote(parts[4]), body)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "applied": applied, "rebalanced": rebalanced, "account": account, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/parse-usage":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "parsed": parse_usage_text(str(body.get("text") or ""))})
            return

        if path == "/api/v1/admin/calibrate":
            if not self._require_admin():
                return
            if body.get("usageText"):
                parsed = parse_usage_text(str(body["usageText"]))
                if body.get("parseOnly"):
                    self._send_json(200, {"ok": True, "parsed": parsed})
                    return
                for bkey in ("gemini", "claudeGpt"):
                    bp = parsed.get(bkey) or {}
                    if any(bp.get(k) is not None for k in ("rem5hPct", "rem7dPct")):
                        self.db.calibrate_subscription(
                            {
                                "bucket": bkey,
                                "remaining5hPct": bp.get("rem5hPct"),
                                "remaining7dPct": bp.get("rem7dPct"),
                                "reset5hInSec": bp.get("reset5hSec"),
                                "reset7dInSec": bp.get("reset7dSec"),
                            }
                        )
                self.db.schedule_mirror()
                self._send_json(200, {"ok": True, "parsed": parsed, "overview": self.db.build_admin_overview()})
                return
            sub = self.db.calibrate_subscription(body)
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "subscription": sub, "overview": self.db.build_admin_overview()})
            return

        self._send_json(404, {"error": f"Not found: {path}"})

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        try:
            body = _read_json_body(self)
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        if path == "/api/v1/admin/subscription":
            if not self._require_admin():
                return
            sub = self.db.update_subscription(body)
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "subscription": sub, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/cluster":
            if not self._require_admin():
                return
            try:
                self.db.update_cluster(body)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            mirror_res = self.db.mirror_to_backup(force=True) if body.get("syncNow") else None
            self._send_json(200, {"ok": True, "cluster": self.db.public_cluster(), "mirrorResult": mirror_res, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/plugin-update/from-github":
            if not self._require_admin():
                return
            try:
                req = urllib.request.Request(
                    "https://api.github.com/repos/voroloshka/family-quota-guard/releases/latest",
                    headers={"Accept": "application/vnd.github+json", "User-Agent": f"FamilyQuotaGuard/{APP_VERSION}"},
                )
                with urllib.request.urlopen(req, timeout=12.0) as resp:
                    rel = json.loads(resp.read().decode("utf-8"))
                tag = str(rel.get("tag_name") or "").strip().lstrip("vV")
                assets = rel.get("assets") or []
                zip_asset = next((a for a in assets if a.get("name") == "family-quota-guard.zip"), None)
                if not tag or not zip_asset:
                    raise ValueError("В последнем релизе GitHub нет family-quota-guard.zip")
                dl_url = str(zip_asset.get("browser_download_url") or "")
                sha = ""
                digest = str(zip_asset.get("digest") or "").strip().lower()
                if digest.startswith("sha256:") and len(digest[7:]) == 64:
                    sha = digest[7:]
                if not sha:
                    sha_asset = next((a for a in assets if a.get("name") == "family-quota-guard.zip.sha256"), None)
                    if sha_asset and sha_asset.get("browser_download_url"):
                        sreq = urllib.request.Request(str(sha_asset["browser_download_url"]), headers={"User-Agent": f"FamilyQuotaGuard/{APP_VERSION}"})
                        with urllib.request.urlopen(sreq, timeout=10.0) as sr:
                            sha = sr.read().decode("utf-8", errors="ignore").strip().split()[0].lower()
                if len(sha) != 64:
                    raise ValueError("В релизе отсутствует валидный SHA-256 (family-quota-guard.zip.sha256)")
                self.db.update_cluster(
                    {
                        "pluginUpdate": {
                            "enabled": bool(body.get("enabled", True)),
                            "latestVersion": tag,
                            "downloadUrl": dl_url,
                            "sha256": sha,
                            "notes": str(rel.get("name") or f"v{tag}")[:200],
                        }
                    }
                )
                self.db.schedule_mirror()
                self._send_json(200, {"ok": True, "cluster": self.db.public_cluster(), "overview": self.db.build_admin_overview()})
            except Exception as exc:
                self._send_json(400, {"error": f"Не удалось получить релиз с GitHub: {exc}"})
            return

        if path.startswith("/api/v1/admin/accounts/"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) == 7 and parts[5] == "devices":
                try:
                    account = self.db.update_device(unquote(parts[4]), unquote(parts[6]), body)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self.db.schedule_mirror()
                self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
                return
            if len(parts) != 5:
                self._send_json(400, {"error": "Invalid account path"})
                return
            try:
                account = self.db.update_account(unquote(parts[4]), body)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            except ValueError as exc:
                self._send_json(409 if "занят" in str(exc) else 400, {"error": str(exc)})
                return
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
            return

        self._send_json(404, {"error": f"Not found: {path}"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/v1/admin/accounts/"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) == 7 and parts[5] == "devices":
                try:
                    account = self.db.delete_device(unquote(parts[4]), unquote(parts[6]))
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self.db.schedule_mirror()
                self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
                return
            if len(parts) != 5:
                self._send_json(400, {"error": "Invalid account path"})
                return
            try:
                self.db.delete_account(unquote(parts[4]))
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self.db.schedule_mirror()
            self._send_json(200, {"ok": True, "overview": self.db.build_admin_overview()})
            return

        self._send_json(404, {"error": f"Not found: {path}"})


def create_server(host: str, port: int, data_dir: Path) -> ThreadingHTTPServer:
    db = QuotaDatabase(data_dir)
    srv = ThreadingHTTPServer((host, port), QuotaRequestHandler)
    srv.db = db  # type: ignore[attr-defined]
    return srv


def main() -> None:
    parser = argparse.ArgumentParser(description="Family Quota Guard Server v4.0")
    parser.add_argument("--host", default=os.environ.get("QUOTA_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("QUOTA_PORT", "8787")))
    parser.add_argument("--data-dir", default=os.environ.get("QUOTA_DATA_DIR", str(Path(__file__).resolve().parent / "data")))
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    srv = create_server(args.host, args.port, data_dir)
    actual_port = srv.server_address[1]

    def _shutdown(signum: int, frame: Any) -> None:
        srv.shutdown()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    print(f"Family Quota Guard v{APP_VERSION} listening on http://{args.host}:{actual_port}")
    print(f"Data directory: {data_dir}")
    try:
        srv.serve_forever()
    finally:
        srv.db.close()  # type: ignore[attr-defined]


if __name__ == "__main__":
    main()
