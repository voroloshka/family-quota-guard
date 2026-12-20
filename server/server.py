#!/usr/bin/env python3
"""Central HTTP server for Family Quota Guard (REST API + Web Admin UI).

Pure Python 3.11 stdlib (ThreadingHTTPServer + SQLite).
"""

from __future__ import annotations

import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.db import QuotaDatabase  # noqa: E402
from shared.quota_core import evaluate_policy, parse_usage_text, utc_iso  # noqa: E402

WEB_ADMIN_HTML_PATH = Path(__file__).resolve().parent / "web_admin.html"


def _read_json_body(handler: BaseHTTPRequestHandler, max_bytes: int = 2_097_152) -> dict[str, Any]:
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


class QuotaRequestHandler(BaseHTTPRequestHandler):
    server_version = "FamilyQuotaGuard/1.0"

    @property
    def db(self) -> QuotaDatabase:
        return self.server.db  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Quiet concise logs to stderr
        if os.environ.get("QUOTA_VERBOSE"):
            super().log_message(fmt, *args)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Account-Token, X-Admin-Token")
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
        token = self.headers.get("X-Account-Token") or ""
        acc = self.db.authenticate_account(token)
        if not acc:
            self._send_json(401, {"error": "Invalid or missing X-Account-Token"})
            return None
        return acc

    def _require_admin(self) -> bool:
        cred = self.headers.get("X-Admin-Token") or ""
        if not self.db.verify_admin(cred):
            self._send_json(401, {"error": "Invalid or missing X-Admin-Token"})
            return False
        return True

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path == "/healthz":
            sub = self.db.get_subscription()
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": "1.0.0",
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

        if path == "/api/v1/client/status":
            acc = self._require_account()
            if not acc:
                return
            status = self.db.build_account_status(acc)
            self._send_json(200, {"ok": True, "account": status})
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

        if path == "/api/v1/client/check":
            acc = self._require_account()
            if not acc:
                return
            device_id = str(body.get("deviceId") or "")
            device_name = str(body.get("deviceName") or "")
            hostname = str(body.get("hostname") or "")
            platform_name = str(body.get("platform") or "")
            plugin_ver = str(body.get("pluginVersion") or "")
            model_name = str(body.get("modelName") or "")
            is_sub_heavy = bool(body.get("isSubagentHeavy", False))

            events = body.get("events") or []
            if isinstance(events, list) and events:
                self.db.ingest_events(acc["id"], events, device_id=device_id, hostname=hostname)

            dev_enabled = self.db.touch_device(
                acc["id"],
                device_id=device_id,
                device_name=device_name,
                hostname=hostname,
                platform=platform_name,
                plugin_version=plugin_ver,
                model_name=model_name,
            )

            if isinstance(body.get("lsSnapshot"), dict):
                self.db.apply_ls_snapshot(acc, body["lsSnapshot"])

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
            self._send_json(
                200,
                {
                    "ok": True,
                    "decision": decision,
                    "account": status,
                    "defaults": self.db.get_defaults(),
                },
            )
            return

        if path == "/api/v1/client/report-event":
            acc = self._require_account()
            if not acc:
                return
            ev_type = str(body.get("eventType") or "info")
            details = body.get("details") if isinstance(body.get("details"), dict) else {}
            self.db.record_client_event(acc["id"], ev_type, details)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/v1/admin/verify":
            if not self._require_admin():
                return
            self._send_json(200, {"ok": True, "overview": self.db.build_admin_overview()})
            return

        if path == "/api/v1/admin/accounts":
            if not self._require_admin():
                return
            try:
                account, token = self.db.create_account(body)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(
                201,
                {
                    "ok": True,
                    "account": account,
                    "accountToken": token,
                    "overview": self.db.build_admin_overview(),
                },
            )
            return

        if path.startswith("/api/v1/admin/accounts/") and path.endswith("/rotate-token"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) != 6:
                self._send_json(400, {"error": "Invalid account path"})
                return
            acc_id = parts[4]
            try:
                account, token = self.db.rotate_account_token(acc_id)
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
            acc_id = parts[4]
            bucket = str(body.get("bucket") or "both")
            try:
                account = self.db.reset_account_usage(acc_id, bucket)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
            return

        if path.startswith("/api/v1/admin/accounts/") and path.endswith("/set-usage"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) != 6:
                self._send_json(400, {"error": "Invalid account path"})
                return
            acc_id = parts[4]
            try:
                account, applied, rebalanced = self.db.set_account_usage(acc_id, body)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "applied": applied,
                    "rebalanced": rebalanced,
                    "account": account,
                    "overview": self.db.build_admin_overview(),
                },
            )
            return

        if path == "/api/v1/admin/parse-usage":
            if not self._require_admin():
                return
            parsed = parse_usage_text(str(body.get("text") or ""))
            self._send_json(200, {"ok": True, "parsed": parsed})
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
                    b_parsed = parsed.get(bkey) or {}
                    if any(b_parsed.get(k) is not None for k in ("rem5hPct", "rem7dPct", "reset5hSec", "reset7dSec")):
                        self.db.calibrate_subscription(
                            {
                                "bucket": bkey,
                                "remaining5hPct": b_parsed.get("rem5hPct"),
                                "remaining7dPct": b_parsed.get("rem7dPct"),
                                "reset5hInSec": b_parsed.get("reset5hSec"),
                                "reset7dInSec": b_parsed.get("reset7dSec"),
                            }
                        )
                self._send_json(200, {"ok": True, "parsed": parsed, "overview": self.db.build_admin_overview()})
                return

            sub = self.db.calibrate_subscription(body)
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
            self._send_json(200, {"ok": True, "subscription": sub, "overview": self.db.build_admin_overview()})
            return

        if path.startswith("/api/v1/admin/accounts/"):
            if not self._require_admin():
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) == 7 and parts[5] == "devices":
                acc_id = parts[4]
                dev_id = parts[6]
                try:
                    account = self.db.update_device(acc_id, dev_id, body)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
                return
            if len(parts) != 5:
                self._send_json(400, {"error": "Invalid account path"})
                return
            acc_id = parts[4]
            try:
                account = self.db.update_account(acc_id, body)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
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
                acc_id = parts[4]
                dev_id = parts[6]
                try:
                    account = self.db.delete_device(acc_id, dev_id)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(200, {"ok": True, "account": account, "overview": self.db.build_admin_overview()})
                return
            if len(parts) != 5:
                self._send_json(400, {"error": "Invalid account path"})
                return
            acc_id = parts[4]
            try:
                self.db.delete_account(acc_id)
            except KeyError:
                self._send_json(404, {"error": "Account not found"})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "overview": self.db.build_admin_overview()})
            return

        self._send_json(404, {"error": f"Not found: {path}"})


def create_server(host: str, port: int, data_dir: Path) -> ThreadingHTTPServer:
    db = QuotaDatabase(data_dir)
    srv = ThreadingHTTPServer((host, port), QuotaRequestHandler)
    srv.db = db  # type: ignore[attr-defined]
    return srv


def main() -> None:
    host = os.environ.get("QUOTA_HOST", "0.0.0.0")
    port = int(os.environ.get("QUOTA_PORT", "8787"))
    default_data = Path(__file__).resolve().parent / "data"
    data_dir = Path(os.environ.get("QUOTA_DATA_DIR", str(default_data)))

    srv = create_server(host, port, data_dir)
    actual_port = srv.server_address[1]

    def _shutdown(signum: int, frame: Any) -> None:
        srv.shutdown()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    print(f"Family Quota Guard Server listening on http://{host}:{actual_port}")
    print(f"Data directory: {data_dir}")
    bootstrap = data_dir / "admin-bootstrap.json"
    if bootstrap.is_file():
        print(f"Bootstrap credentials: {bootstrap}")
    try:
        srv.serve_forever()
    finally:
        srv.db.close()  # type: ignore[attr-defined]


if __name__ == "__main__":
    main()
