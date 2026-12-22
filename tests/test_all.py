#!/usr/bin/env python3
"""Comprehensive v4.0 test suite for Family Quota Guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.shared.client_sync import (  # noqa: E402
    compute_ls_deltas,
    load_client_config,
    parse_quota_summary,
    probe_antigravity_ls,
    sync_with_server,
)
from server.db import QuotaDatabase  # noqa: E402
from server.server import create_server  # noqa: E402
from shared.quota_core import (  # noqa: E402
    classify_bucket,
    clean_reset_iso,
    compute_google_sync_deltas,
    evaluate_policy,
    is_cycle_expired,
    is_heavy_model,
    parse_usage_text,
    utc_iso,
)


def _http(method: str, url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": "FamilyQuotaGuard/4.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw else {})


def _make_mock_ls(state: dict[str, Any], *, use_summary: bool = True, snake_case: bool = False):
    class MockLSHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length) if length else b""
            if self.path.endswith("/GetUserStatus"):
                rem_g = state.get("gemini5h", 0.90)
                reset_g = state.get("gemini5hReset", utc_iso(time.time() + 4 * 3600))
                rem_c = state.get("claude5h", 1.0)
                reset_c = state.get("claude5hReset", utc_iso(time.time() + 4 * 3600))
                g_qi: dict[str, Any] = {"resetTime": reset_g}
                if rem_g > 0.0:
                    g_qi["remainingFraction"] = rem_g
                c_qi: dict[str, Any] = {"resetTime": reset_c}
                if rem_c > 0.0:
                    c_qi["remainingFraction"] = rem_c
                payload: dict[str, Any] = {
                    "userStatus": {
                        "email": state.get("email", "owner@gmail.com"),
                        "userTier": {"id": "g1-ultra-lite-tier", "name": "Google AI Ultra"},
                        "cascadeModelConfigData": {
                            "clientModelConfigs": [
                                {"label": "Gemini 4 Neon (Medium)", "quotaInfo": g_qi},
                                {"label": "Claude Opus 5.5", "quotaInfo": c_qi},
                            ]
                        },
                    }
                }
            elif self.path.endswith("/RetrieveUserQuotaSummary") and use_summary:
                g5 = state.get("gemini5h", 0.90)
                g7 = state.get("gemini7d", 0.80)
                c5 = state.get("claude5h", 1.0)
                c7 = state.get("claude7d", 0.95)
                r5 = state.get("gemini5hReset", utc_iso(time.time() + 4 * 3600))
                r7 = state.get("gemini7dReset", utc_iso(time.time() + 5 * 86400))
                rc5 = state.get("claude5hReset", utc_iso(time.time() + 4 * 3600))
                rc7 = state.get("claude7dReset", utc_iso(time.time() + 5 * 86400))

                def b(bid: str, win: str, rem: float, rst: str) -> dict[str, Any]:
                    if snake_case:
                        obj: dict[str, Any] = {"id": bid, "window": win, "reset_time": rst}
                        if rem > 0.0:
                            obj["remaining_fraction"] = rem
                        return obj
                    obj = {"id": bid, "window": win, "resetTime": rst}
                    if rem > 0.0:
                        obj["remainingFraction"] = rem
                    return obj

                payload = {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                b("gemini-5h", "5h", g5, r5),
                                b("gemini-weekly", "weekly", g7, r7),
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                b("3p-5h", "5h", c5, rc5),
                                b("3p-weekly", "weekly", c7, rc7),
                            ],
                        },
                    ]
                }
            else:
                self.send_response(404)
                self.end_headers()
                return

            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), MockLSHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, srv.server_address[1], th


class TestQuotaCoreV4(unittest.TestCase):
    def test_bucket_heavy_and_helpers(self) -> None:
        self.assertEqual(classify_bucket("gemini-4-neon"), "gemini")
        self.assertEqual(classify_bucket("claude-opus-5.5"), "claudeGpt")
        self.assertEqual(classify_bucket("gpt-4o"), "claudeGpt")
        self.assertTrue(is_heavy_model("gemini-4-neon"))
        self.assertTrue(is_heavy_model("claude-sonnet-5.5"))
        self.assertFalse(is_heavy_model("gemini-flash"))
        self.assertFalse(is_heavy_model("flash_lite"))

        self.assertEqual(clean_reset_iso("1970-01-01T00:00:00Z"), "")
        self.assertTrue(clean_reset_iso("2026-12-25T10:00:00Z"))
        self.assertTrue(is_cycle_expired("2020-01-01T00:00:00Z"))
        self.assertFalse(is_cycle_expired(utc_iso(time.time() + 3600)))

    def test_usage_text_parser(self) -> None:
        sample = """
        Gemini Models:
          5h session: 72% remaining (resets in 3h 40m)
          7d weekly: 88% remaining (resets in 4d 2h)
        Claude / GPT:
          5h session: 15% used (resets in 1ч 20м)
        """
        parsed = parse_usage_text(sample)
        self.assertEqual(parsed["gemini"]["rem5hPct"], 72.0)
        self.assertEqual(parsed["gemini"]["reset5hSec"], 3 * 3600 + 40 * 60)
        self.assertEqual(parsed["gemini"]["rem7dPct"], 88.0)
        self.assertEqual(parsed["gemini"]["reset7dSec"], 4 * 86400 + 2 * 3600)
        self.assertEqual(parsed["claudeGpt"]["rem5hPct"], 85.0)
        self.assertEqual(parsed["claudeGpt"]["reset5hSec"], 3600 + 20 * 60)

    def test_policy_enforcement_modes_and_google_exhaustion(self) -> None:
        base = {
            "id": "dellsin",
            "displayName": "DELLSIN",
            "enabled": True,
            "enforcementMode": "hard_block",
            "warnPct1": 80.0,
            "warnPct2": 95.0,
            "blockHeavySubagents": True,
            "gemini": {
                "session5h": {"personalPct": 102.0, "planPct": 51.0, "sharePct": 50.0, "familyPct": 51.0, "resetInSec": 3600},
                "weekly7d": {"personalPct": 20.0, "planPct": 10.0, "sharePct": 50.0, "familyPct": 10.0, "resetInSec": 86400},
            },
            "claudeGpt": {
                "session5h": {"personalPct": 85.0, "planPct": 42.5, "sharePct": 50.0, "familyPct": 42.5, "resetInSec": 3600},
                "weekly7d": {"personalPct": 10.0, "planPct": 5.0, "sharePct": 50.0, "familyPct": 5.0, "resetInSec": 86400},
            },
        }
        self.assertEqual(evaluate_policy(base, "gemini-flash")["action"], "block")
        base["enforcementMode"] = "heavy_only_block"
        self.assertEqual(evaluate_policy(base, "gemini-flash")["action"], "warn")
        self.assertEqual(evaluate_policy(base, "gemini-4-neon")["action"], "block")
        base["enforcementMode"] = "warn_only"
        self.assertEqual(evaluate_policy(base, "gemini-4-neon")["action"], "warn")
        self.assertEqual(evaluate_policy(base, "claude-opus-5.5")["thresholdBucket"], "w1")

        # Google pool 100% exhausted blocks under hard_block and warns under warn_only
        exhausted = json.loads(json.dumps(base))
        exhausted["enforcementMode"] = "hard_block"
        exhausted["gemini"]["session5h"]["quotaSource"] = "google_ls"
        exhausted["gemini"]["session5h"]["familyRemainingPct"] = 0.0
        exhausted["gemini"]["session5h"]["familyPct"] = 100.0
        exhausted["gemini"]["session5h"]["personalPct"] = 40.0
        self.assertEqual(evaluate_policy(exhausted, "gemini-flash")["action"], "block")
        exhausted["enforcementMode"] = "warn_only"
        self.assertEqual(evaluate_policy(exhausted, "gemini-flash")["action"], "warn")

    def test_google_sync_deltas_and_foreign_email(self) -> None:
        now_ts = time.time()
        r5 = utc_iso(now_ts + 4 * 3600)
        r7 = utc_iso(now_ts + 5 * 86400)
        sub = {"primaryGoogleEmail": "", "gemini": {}, "claudeGpt": {}}

        snap1 = {
            "googleEmail": "owner@gmail.com",
            "buckets": {
                "gemini": {
                    "5h": {"remainingFraction": 0.90, "resetTime": r5},
                    "7d": {"remainingFraction": 0.80, "resetTime": r7},
                }
            },
        }
        res1 = compute_google_sync_deltas(sub, snap1, "admin", True, now_ts=now_ts)
        self.assertTrue(res1["applied"])
        self.assertTrue(all(d["deltaPlanPct"] == 0.0 for d in res1["deltas"]))
        self.assertEqual(sub["gemini"]["initialBaseline5hPct"], 10.0)

        # Foreign email ignored
        res_foreign = compute_google_sync_deltas(
            sub,
            {"googleEmail": "other@gmail.com", "buckets": {"gemini": {"5h": {"remainingFraction": 0.2, "resetTime": r5}}}},
            "dellsin",
            False,
            now_ts=now_ts + 5,
        )
        self.assertFalse(res_foreign["applied"])
        self.assertEqual(res_foreign["ignored"], "non_primary_email")

        # Active turn drops remaining 0.90 -> 0.84 (+6.0% delta attributed to dellsin)
        snap2 = {
            "googleEmail": "owner@gmail.com",
            "buckets": {
                "gemini": {
                    "5h": {"remainingFraction": 0.84, "resetTime": r5},
                    "7d": {"remainingFraction": 0.78, "resetTime": r7},
                }
            },
        }
        res2 = compute_google_sync_deltas(
            sub,
            snap2,
            "dellsin",
            False,
            client_deltas={"gemini": {"5h": 6.0, "7d": 2.0}},
            client_pre_ts=now_ts + 1,
            is_turn_sync=True,
            active_bucket="gemini",
            now_ts=now_ts + 10,
        )
        self.assertTrue(res2["applied"])
        by_win = {d["window"]: d["deltaPlanPct"] for d in res2["deltas"]}
        self.assertAlmostEqual(by_win["5h"], 6.0, places=2)
        self.assertAlmostEqual(by_win["7d"], 2.0, places=2)

        # Cycle reset detected when resetIso shifts past old window
        r5_new = utc_iso(now_ts + 9 * 3600)
        snap3 = {
            "googleEmail": "owner@gmail.com",
            "buckets": {"gemini": {"5h": {"remainingFraction": 1.0, "resetTime": r5_new}}},
        }
        res3 = compute_google_sync_deltas(sub, snap3, "dellsin", False, now_ts=now_ts + 20)
        self.assertTrue(any(w[0] == "gemini" and w[1] == "5h" for w in res3["resetWindows"]))


class TestServerHooksMcpAndClusterV4(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.tmp.name) / "server_data"
        self.srv = create_server("127.0.0.1", 0, self.data_dir)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.db.close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _setup_admin_and_dellsin(self) -> tuple[str, str, str, str]:
        c, st = _http("GET", f"{self.base}/api/v1/auth/status")
        self.assertEqual(c, 200)
        self.assertTrue(st["needsAdminSetup"])

        c, setup = _http("POST", f"{self.base}/api/v1/auth/setup", {"login": "admin", "password": "AdminPassword1!"})
        self.assertEqual(c, 200)
        self.assertTrue(setup["isAdmin"])
        adm_tok = setup["sessionToken"]

        # Duplicate setup rejected
        c, _ = _http("POST", f"{self.base}/api/v1/auth/setup", {"login": "admin2", "password": "OtherPassword1!"})
        self.assertEqual(c, 409)

        # Login returns deterministic session token across devices
        c, login1 = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "admin", "password": "AdminPassword1!"})
        c2, login2 = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "admin", "password": "AdminPassword1!"})
        self.assertEqual(c, 200)
        self.assertEqual(c2, 200)
        self.assertEqual(login1["sessionToken"], login2["sessionToken"])
        self.assertEqual(login1["sessionToken"], adm_tok)

        # Create dellsin with login + password
        c, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "DELLSIN", "login": "dellsin", "password": "DellsinPassword1!", "gemini5hPct": 50.0, "gemini7dPct": 50.0},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 201)
        dell_id = created["account"]["id"]
        c, d_login = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "dellsin", "password": "DellsinPassword1!"})
        self.assertEqual(c, 200)
        self.assertFalse(d_login["isAdmin"])
        dell_tok = d_login["sessionToken"]
        return adm_tok, dell_id, dell_tok, d_login["account"]["login"]

    def test_auth_multidevice_manual_override_reset_and_cycle_reset(self) -> None:
        # Both health endpoints work
        for ep in ("/healthz", "/api/v1/health"):
            c, h = _http("GET", f"{self.base}{ep}")
            self.assertEqual(c, 200)
            self.assertEqual(h["version"], "4.0.0")

        # Unauthenticated blocked
        self.assertEqual(_http("GET", f"{self.base}/api/v1/admin/overview")[0], 401)
        self.assertEqual(_http("GET", f"{self.base}/api/v1/client/status")[0], 401)

        adm_tok, dell_id, dell_tok, dell_login = self._setup_admin_and_dellsin()
        self.assertEqual(dell_login, "dellsin")

        now_ts = time.time()
        r5 = utc_iso(now_ts + 4 * 3600)
        r7 = utc_iso(now_ts + 5 * 86400)

        # Initial baseline sync from admin (90% rem -> 10% baseline, 0% attributed)
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "dev_adm_1",
                "hostname": "PC-ADMIN",
                "modelName": "gemini-4-neon",
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"5h": {"remainingFraction": 0.90, "resetTime": r5}, "7d": {"remainingFraction": 0.90, "resetTime": r7}}},
                },
            },
            headers={"X-Account-Token": adm_tok},
        )
        self.assertEqual(c, 200)

        # dellsin spends 12% on dev_1 and 8% on dev_2
        for dev_id, host, rem5, delta5 in [("dev_d1", "PC-DELL-1", 0.78, 12.0), ("dev_d2", "LAPTOP-DELL-2", 0.70, 8.0)]:
            c, r = _http(
                "POST",
                f"{self.base}/api/v1/client/sync",
                {
                    "deviceId": dev_id,
                    "hostname": host,
                    "modelName": "gemini-4-neon",
                    "isTurnSync": True,
                    "clientDeltas": {"gemini": {"5h": delta5}},
                    "clientPreTs": now_ts,
                    "lsSnapshot": {
                        "googleEmail": "owner@gmail.com",
                        "buckets": {"gemini": {"5h": {"remainingFraction": rem5, "resetTime": r5}, "7d": {"remainingFraction": 0.90, "resetTime": r7}}},
                    },
                },
                headers={"X-Account-Token": dell_tok},
            )
            self.assertEqual(c, 200)
            self.assertEqual(r["decision"]["action"], "allow")

        _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": adm_tok})
        dell_ov = next(a for a in ov["overview"]["accounts"] if a["id"] == dell_id)
        self.assertAlmostEqual(dell_ov["gemini"]["session5h"]["planPct"], 20.0, delta=0.2)
        self.assertAlmostEqual(dell_ov["gemini"]["session5h"]["personalPct"], 40.0, delta=0.4)
        self.assertEqual(dell_ov["deviceCount"], 2)

        # Disable dev_d2 -> blocks dev_d2 while allowing dev_d1
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/accounts/{dell_id}/devices/dev_d2",
            {"enabled": False},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        _, d2_res = _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {"deviceId": "dev_d2", "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": dell_tok},
        )
        self.assertEqual(d2_res["decision"]["action"], "block")
        self.assertEqual(d2_res["decision"]["thresholdBucket"], "device_disabled")
        _, d1_res = _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {"deviceId": "dev_d1", "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": dell_tok},
        )
        self.assertEqual(d1_res["decision"]["action"], "allow")

        # Manual set-usage with auto-rebalance
        c, su = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts/{dell_id}/set-usage",
            {"gemini5hPlanPct": 15.0, "rebalance": True},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        self.assertAlmostEqual(su["account"]["gemini"]["session5h"]["planPct"], 15.0, delta=0.2)

        # Non-destructive reset-usage shifts into initialBaseline (Google live pool stays 30%)
        c, rst = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts/{dell_id}/reset-usage",
            {"bucket": "gemini", "window": "5h"},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(rst["account"]["gemini"]["session5h"]["planPct"], 0.0)
        self.assertAlmostEqual(rst["overview"]["familyPool"]["gemini"]["session5h"]["familyPct"], 30.0, delta=0.2)

        # Re-add usage then trigger Google cycle reset -> clears ledger & device counters to 0%
        _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "dev_d1",
                "isTurnSync": True,
                "clientDeltas": {"gemini": {"5h": 5.0}},
                "clientPreTs": time.time(),
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"5h": {"remainingFraction": 0.65, "resetTime": r5}}},
                },
            },
            headers={"X-Account-Token": dell_tok},
        )
        r5_next = utc_iso(now_ts + 9 * 3600)
        _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "dev_d1",
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"5h": {"remainingFraction": 1.0, "resetTime": r5_next}}},
                },
            },
            headers={"X-Account-Token": dell_tok},
        )
        _, ov_after_rst = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": adm_tok})
        dell_rst = next(a for a in ov_after_rst["overview"]["accounts"] if a["id"] == dell_id)
        self.assertEqual(dell_rst["gemini"]["session5h"]["planPct"], 0.0)

        # Password change revokes old session token
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/accounts/{dell_id}",
            {"password": "NewDellsinPassword2!"},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(_http("GET", f"{self.base}/api/v1/client/status", headers={"X-Account-Token": dell_tok})[0], 401)
        c, d_new = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "dellsin", "password": "NewDellsinPassword2!"})
        self.assertEqual(c, 200)
        self.assertNotEqual(d_new["sessionToken"], dell_tok)

    def test_silent_ls_discovery_hooks_zero_pre_http_and_stop_dedup(self) -> None:
        adm_tok, _dell_id, dell_tok, _ = self._setup_admin_and_dellsin()

        # Counting reverse proxy in front of self.base to assert 0 HTTP calls on PreInvocation / PreToolUse / deduped Stop
        hit_paths: list[str] = []
        target_base = self.base

        class ProxyHandler(BaseHTTPRequestHandler):
            def _fwd(self) -> None:
                hit_paths.append(f"{self.command} {self.path}")
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length else None
                hdrs = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
                req = urllib.request.Request(f"{target_base}{self.path}", data=raw_body, headers=hdrs, method=self.command)
                try:
                    with urllib.request.urlopen(req, timeout=8) as r:
                        data = r.read()
                        self.send_response(r.status)
                        self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                except urllib.error.HTTPError as exc:
                    data = exc.read()
                    self.send_response(exc.code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            def do_GET(self) -> None:
                self._fwd()

            def do_POST(self) -> None:
                self._fwd()

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        proxy = HTTPServer(("127.0.0.1", 0), ProxyHandler)
        proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
        threading.Thread(target=proxy.serve_forever, daemon=True).start()

        now_ts = time.time()
        ls_state = {
            "email": "owner@gmail.com",
            "gemini5h": 0.90,
            "gemini7d": 0.85,
            "claude5h": 1.0,
            "claude7d": 0.95,
            "gemini5hReset": utc_iso(now_ts + 4 * 3600),
            "gemini7dReset": utc_iso(now_ts + 5 * 86400),
        }
        ls_srv, ls_port, _ = _make_mock_ls(ls_state, use_summary=True, snake_case=True)
        try:
            fake_home = Path(self.tmp.name) / "fake_home"
            daemon_dir = fake_home / ".gemini" / "antigravity" / "daemon"
            daemon_dir.mkdir(parents=True)
            (daemon_dir / "hub_1234.json").write_text(
                json.dumps({"httpPort": ls_port, "csrfToken": "hub-secret"}),
                encoding="utf-8",
            )
            pdata = Path(self.tmp.name) / "pdata_hooks"
            pdata.mkdir(parents=True)
            (pdata / "client-config.json").write_text(
                json.dumps({"serverUrl": proxy_url, "accountToken": dell_tok, "offlineBehavior": "use_cache"}),
                encoding="utf-8",
            )

            # Verify snake_case + proto3 omitted zero fraction parsing
            parsed_zero = parse_quota_summary(
                {"groups": [{"name": "Gemini", "buckets": [{"window": "5h", "reset_time": ls_state["gemini5hReset"]}]}]}
            )
            self.assertEqual(parsed_zero["gemini"]["5h"]["remainingFraction"], 0.0)

            env = dict(os.environ)
            env["HOME"] = str(fake_home)
            env["USERPROFILE"] = str(fake_home)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(pdata)
            env.pop("ANTIGRAVITY_LS_ADDRESS", None)
            env.pop("ANTIGRAVITY_CSRF_TOKEN", None)

            # Seed initial state-cache.json once so PreInvocation runs 100% locally
            sync_res = sync_with_server(pdata, model_name="gemini-4-neon", ls_snapshot=None, timeout=4.0)
            self.assertTrue(sync_res.get("online"), sync_res)
            hit_paths.clear()

            # 1. PreInvocation -> discovers hub_*.json silently, writes pre-turn-ls.json, makes 0 HTTP calls!
            p_pre = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_invocation"],
                input=json.dumps({"conversationId": "c-hooks", "modelName": "gemini-4-neon"}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
            self.assertEqual(hit_paths, [], f"PreInvocation must make 0 HTTP calls, got: {hit_paths}")
            pre_file = json.loads((pdata / "pre-turn-ls.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(pre_file["buckets"]["gemini"]["5h"]["remainingFraction"], 0.90, places=3)

            # 2. PreToolUse -> 0 HTTP calls
            p_tool = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_tool_use"],
                input=json.dumps({"toolCall": {"name": "invoke_subagent", "args": {"Model": "pro"}}}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_tool.returncode, 0)
            self.assertEqual(json.loads(p_tool.stdout)["decision"], "allow")
            self.assertEqual(hit_paths, [])

            # Seed server baseline (0.90 rem) before turn delta
            _http(
                "POST",
                f"{self.base}/api/v1/client/sync",
                {
                    "deviceId": "dev_seed",
                    "lsSnapshot": {
                        "googleEmail": "owner@gmail.com",
                        "buckets": {"gemini": {"5h": {"remainingFraction": 0.90, "resetTime": ls_state["gemini5hReset"]}}},
                    },
                },
                headers={"X-Account-Token": adm_tok},
            )

            # 3. PostInvocation after model spent 7% -> sends 1 sync with delta
            ls_state["gemini5h"] = 0.83
            hit_paths.clear()
            p_post = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "post_invocation"],
                input=json.dumps({"conversationId": "c-hooks", "modelName": "gemini-4-neon"}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_post.returncode, 0, p_post.stderr)
            self.assertEqual(len(hit_paths), 1)
            _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": adm_tok})
            dell_ov = next(a for a in ov["overview"]["accounts"] if a["login"] == "dellsin")
            self.assertAlmostEqual(dell_ov["gemini"]["session5h"]["planPct"], 7.0, delta=0.2)

            # 4. Stop within 5s with 0 delta -> deduplicated (0 HTTP calls!)
            hit_paths.clear()
            p_stop_dedup = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "stop"],
                input=json.dumps({"conversationId": "c-hooks", "modelName": "gemini-4-neon"}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_stop_dedup.returncode, 0)
            self.assertEqual(hit_paths, [], f"Stop 0-delta within 5s must skip HTTP, got: {hit_paths}")

            # 5. Stop with RESOURCE_EXHAUSTED -> bypasses dedup and notifies server
            p_stop_err = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "stop"],
                input=json.dumps({"conversationId": "c-hooks", "modelName": "gemini-4-neon", "error": "429 RESOURCE_EXHAUSTED"}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_stop_err.returncode, 0)
            self.assertEqual(len(hit_paths), 1)
        finally:
            ls_srv.shutdown()
            ls_srv.server_close()
            proxy.shutdown()
            proxy.server_close()

        # Also test GetUserStatus fallback when RetrieveUserQuotaSummary returns 404
        ls_fb, ls_fb_port, _ = _make_mock_ls({"email": "fb@gmail.com", "gemini5h": 0.65}, use_summary=False)
        try:
            pdata_fb = Path(self.tmp.name) / "pdata_fb"
            pdata_fb.mkdir(parents=True)
            old_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
            old_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{ls_fb_port}"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "fb-csrf"
            try:
                snap_fb = probe_antigravity_ls(pdata_fb, force=True)
                self.assertIsNotNone(snap_fb)
                self.assertEqual(snap_fb["googleEmail"], "fb@gmail.com")
                self.assertAlmostEqual(snap_fb["buckets"]["gemini"]["5h"]["remainingFraction"], 0.65, places=3)
            finally:
                if old_addr is None:
                    os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
                else:
                    os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
                if old_csrf is None:
                    os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
                else:
                    os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_csrf
        finally:
            ls_fb.shutdown()
            ls_fb.server_close()

    def test_mcp_login_logout_cluster_and_bundle(self) -> None:
        adm_tok, _, _, _ = self._setup_admin_and_dellsin()
        pdata = Path(self.tmp.name) / "pdata_mcp"
        pdata.mkdir(parents=True)
        (pdata / "client-config.json").write_text(
            json.dumps({"serverUrl": self.base, "offlineBehavior": "use_cache"}),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["PLUGIN_DATA"] = str(pdata)
        env["FQG_DISABLE_LS"] = "1"

        reqs = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://family-quota-guard/app.html"}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "client_login", "arguments": {"serverUrl": self.base, "login": "admin", "password": "AdminPassword1!"}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "open_quota_guard", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "admin_export_bundle", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "client_logout", "arguments": {}}}),
            ]
        ) + "\n"
        pmcp = subprocess.run(
            [sys.executable, "-u", str(PLUGIN_ROOT / "mcp" / "quota_mcp.py"), f"--data-dir={pdata}"],
            input=reqs,
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(pmcp.returncode, 0, pmcp.stderr)
        lines = [json.loads(line) for line in pmcp.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 7)
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        for expected in ("client_login", "client_logout", "admin_update_cluster", "admin_export_bundle", "admin_import_bundle", "admin_pull_from_server"):
            self.assertIn(expected, tool_names)
        html = lines[2]["result"]["contents"][0]["text"]
        self.assertIn("Family Quota Guard", html)
        self.assertLess(len(html.encode("utf-8")), 1_048_576)
        self.assertTrue(lines[3]["result"]["structuredContent"]["ok"])
        self.assertNotIn(adm_tok, lines[3]["result"]["content"][0]["text"])
        self.assertNotIn(adm_tok, lines[4]["result"]["content"][0]["text"])
        bundle = lines[5]["result"]["structuredContent"]["bundle"]
        self.assertEqual(bundle["version"], "4.0.0")
        self.assertEqual(len(bundle["accounts"]), 2)
        self.assertTrue(lines[6]["result"]["structuredContent"]["ok"])

    def test_python_to_python_pull_and_redirect(self) -> None:
        adm_tok, _, dell_tok, _ = self._setup_admin_and_dellsin()
        vm_dir = Path(self.tmp.name) / "vm_data"
        vm_srv = create_server("127.0.0.1", 0, vm_dir)
        vm_url = f"http://127.0.0.1:{vm_srv.server_address[1]}"
        threading.Thread(target=vm_srv.serve_forever, daemon=True).start()
        try:
            # First pull into empty VM using login + password
            c, _ = _http("POST", f"{vm_url}/api/v1/auth/setup", {"login": "temp", "password": "TempPassword1!"})
            self.assertEqual(c, 200)
            _, temp_login = _http("POST", f"{vm_url}/api/v1/auth/login", {"login": "temp", "password": "TempPassword1!"})
            c, pulled = _http(
                "POST",
                f"{vm_url}/api/v1/admin/pull-from-server",
                {"sourceServerUrl": self.base, "login": "admin", "password": "AdminPassword1!"},
                headers={"X-Admin-Token": temp_login["sessionToken"]},
            )
            self.assertEqual(c, 200, pulled)
            self.assertEqual(pulled["importedAccounts"], 2)

            # Set redirect on primary -> VM
            c, _ = _http(
                "PATCH",
                f"{self.base}/api/v1/admin/cluster",
                {"redirectServerUrl": vm_url},
                headers={"X-Admin-Token": adm_tok},
            )
            self.assertEqual(c, 200)

            # Client sync auto-jumps to vm_url and persists it in client-config.json
            pdata = Path(self.tmp.name) / "pdata_redir"
            pdata.mkdir(parents=True)
            (pdata / "client-config.json").write_text(
                json.dumps({"serverUrl": self.base, "login": "dellsin", "accountToken": dell_tok}),
                encoding="utf-8",
            )
            res = sync_with_server(pdata, model_name="gemini-4-neon", timeout=5.0)
            self.assertTrue(res.get("online"), res)
            cfg_after = load_client_config(pdata)
            self.assertEqual(cfg_after["serverUrl"], vm_url)

            # Both users can log in on VM with original passwords
            c, dl = _http("POST", f"{vm_url}/api/v1/auth/login", {"login": "dellsin", "password": "DellsinPassword1!"})
            self.assertEqual(c, 200)
            self.assertEqual(dl["sessionToken"], dell_tok)
        finally:
            vm_srv.shutdown()
            vm_srv.server_close()
            vm_srv.db.close()

    def test_ls_delta_computation(self) -> None:
        r5 = utc_iso(time.time() + 3600)
        pre = {"buckets": {"gemini": {"5h": {"remainingFraction": 0.90, "resetTime": r5}}}}
        post = {"buckets": {"gemini": {"5h": {"remainingFraction": 0.82, "resetTime": r5}}}}
        deltas, any_nz = compute_ls_deltas(pre, post)
        self.assertTrue(any_nz)
        self.assertAlmostEqual(deltas["gemini"]["5h"], 8.0, places=2)

    def test_7d_protojson_parsing_cli_parser_and_404_failover(self) -> None:
        from plugin.shared.client_sync import _is_failover_response, parse_agy_usage_output

        now_ts = time.time()
        r7_sec = int(now_ts + 5 * 86400)
        r5_sec = int(now_ts + 3 * 3600)
        parsed = parse_quota_summary(
            {
                "summary": {
                    "groups": [
                        {
                            "displayName": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "7_day", "remainingFraction": 0.6013, "resetTime": {"seconds": str(r7_sec)}},
                                {"id": "gemini-5h", "window": "5h", "remainingFraction": 0.9019, "resetTime": {"seconds": r5_sec}},
                            ],
                        }
                    ]
                }
            }
        )
        self.assertAlmostEqual(parsed["gemini"]["7d"]["remainingFraction"], 0.6013, places=4)
        self.assertAlmostEqual(parsed["gemini"]["5h"]["remainingFraction"], 0.9019, places=4)
        self.assertTrue(parsed["gemini"]["7d"]["resetTime"].endswith("Z"))

        cli_parsed = parse_agy_usage_output(
            json.dumps(
                {
                    "command": {
                        "data": {
                            "groups": [
                                {
                                    "name": "Gemini Models",
                                    "buckets": [
                                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.55, "reset_time": utc_iso(r7_sec)},
                                    ],
                                }
                            ]
                        }
                    }
                }
            )
        )
        self.assertAlmostEqual(cli_parsed["gemini"]["7d"]["remainingFraction"], 0.55, places=3)
        self.assertEqual(cli_parsed["gemini"]["7d"]["source"], "agy_cli")

        self.assertTrue(_is_failover_response(404, {"error": "Not found: /api/v1/client/sync"}))
        self.assertFalse(_is_failover_response(404, {"error": "Account not found"}))

    def test_baseline_reconciliation_unattributed_and_stale_flags(self) -> None:
        adm_tok, dell_id, dell_tok, _ = self._setup_admin_and_dellsin()
        now_ts = time.time()
        r5 = utc_iso(now_ts + 4 * 3600)

        # Seed Google 5h at 90% remaining (10% used -> 10% baseline)
        _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "dev_adm",
                "lsSnapshot": {"googleEmail": "owner@gmail.com", "buckets": {"gemini": {"5h": {"remainingFraction": 0.90, "resetTime": r5}}}},
            },
            headers={"X-Account-Token": adm_tok},
        )
        # Send inflated clientDelta (15% > actual server drop 2%) -> must cap to 2% and reconcile baseline exactly!
        _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "dev_d1",
                "isTurnSync": True,
                "clientDeltas": {"gemini": {"5h": 15.0}},
                "clientPreTs": now_ts - 10,
                "lsSnapshot": {"googleEmail": "owner@gmail.com", "buckets": {"gemini": {"5h": {"remainingFraction": 0.88, "resetTime": r5}}}},
            },
            headers={"X-Account-Token": dell_tok},
        )
        _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": adm_tok})
        dell_ov = next(a for a in ov["overview"]["accounts"] if a["id"] == dell_id)
        pool5 = ov["overview"]["familyPool"]["gemini"]["session5h"]
        sub_g = ov["overview"]["subscription"]["gemini"]
        self.assertAlmostEqual(dell_ov["gemini"]["session5h"]["planPct"], 2.0, delta=0.1)
        self.assertAlmostEqual(sub_g["initialBaseline5hPct"], 10.0, delta=0.1)
        self.assertAlmostEqual(pool5["sumAccountsPlanPct"], 2.0, delta=0.1)
        self.assertAlmostEqual(pool5["unattributedPlanPct"], 10.0, delta=0.1)
        self.assertFalse(pool5["stale"])

        # Clear usage with null -> shifts 2% into baseline without losing it
        c, su = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts/{dell_id}/set-usage",
            {"gemini5hPlanPct": None, "rebalance": False},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        self.assertAlmostEqual(su["overview"]["subscription"]["gemini"]["initialBaseline5hPct"], 12.0, delta=0.1)

    def test_remote_plugin_updater_and_server_manifest(self) -> None:
        import hashlib, io, zipfile
        from plugin.shared.updater import (
            ALLOWED_DOWNLOAD_PREFIX,
            apply_update_from_manifest,
            is_newer_version,
            safe_extract_zip,
            validate_update_manifest,
        )

        # Semver checks
        self.assertTrue(is_newer_version("4.1.0", "4.0.3"))
        self.assertFalse(is_newer_version("4.0.3", "4.1.0"))
        self.assertFalse(is_newer_version("v4.1.0", "4.1.0"))

        # URL allowlist & SHA-256 validation
        good_url = f"{ALLOWED_DOWNLOAD_PREFIX}download/v4.2.0/family-quota-guard.zip"
        fake_sha = "a" * 64
        self.assertTrue(validate_update_manifest({"latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": fake_sha})[0])
        self.assertFalse(validate_update_manifest({"latestVersion": "4.2.0", "downloadUrl": "https://evil.example/p.zip", "sha256": fake_sha})[0])
        self.assertFalse(validate_update_manifest({"latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": "short"})[0])

        # Zip-Slip rejection
        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with self.assertRaises(ValueError):
            safe_extract_zip(bad_buf.getvalue(), Path(self.tmp.name) / "zip_stage")

        # Prepare fake installed plugin and data dir
        inst = Path(self.tmp.name) / "inst_plugin"
        pdata = Path(self.tmp.name) / "inst_data"
        (inst / "shared").mkdir(parents=True)
        (inst / "hooks").mkdir(parents=True)
        (inst / "mcp").mkdir(parents=True)
        pdata.mkdir(parents=True)
        (inst / "plugin.json").write_text(json.dumps({"name": "family-quota-guard", "version": "4.1.0"}), encoding="utf-8")
        (inst / "shared" / "client_sync.py").write_text("X = 1\n", encoding="utf-8")
        (inst / "hooks" / "quota_hook.py").write_text("Y = 1\n", encoding="utf-8")
        (inst / "mcp" / "quota_mcp.py").write_text("Z = 1\n", encoding="utf-8")
        (inst / "mcp_config.json").write_text(json.dumps({"localCustomPython": "C:\\Py\\python.exe"}), encoding="utf-8")
        (inst / "hooks.json").write_text(
            json.dumps({"g": {"Stop": [{"type": "command", "command": '"C:\\Py\\python.exe" hooks\\quota_hook.py stop'}]}}),
            encoding="utf-8",
        )
        (pdata / "client-config.json").write_text(json.dumps({"login": "dellsin"}), encoding="utf-8")

        def _make_zip(ver: str, sync_code: str) -> bytes:
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as zf:
                zf.writestr("plugin.json", json.dumps({"name": "family-quota-guard", "version": ver}))
                zf.writestr("shared/client_sync.py", sync_code)
                zf.writestr("hooks/quota_hook.py", "Y = 2\n")
                zf.writestr("mcp/quota_mcp.py", "Z = 2\n")
                zf.writestr("mcp_config.json", json.dumps({"localCustomPython": "OVERWRITE_ME"}))
                zf.writestr("hooks.json", json.dumps({"g": {"Stop": [{"type": "command", "command": "python hooks\\quota_hook.py stop"}]}}))
            return b.getvalue()

        # SHA mismatch must fail without touching files
        good_zip = _make_zip("4.2.0", "X = 2\n")
        good_sha = hashlib.sha256(good_zip).hexdigest()
        res_bad_sha = apply_update_from_manifest(
            pdata, inst, {"enabled": True, "latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": "0" * 64},
            force=True, zip_bytes_override=good_zip,
        )
        self.assertFalse(res_bad_sha["ok"])
        self.assertEqual(json.loads((inst / "plugin.json").read_text(encoding="utf-8"))["version"], "4.1.0")

        # Corrupted Python syntax must roll back cleanly
        broken_zip = _make_zip("4.2.0", "def broken(:\n")
        broken_sha = hashlib.sha256(broken_zip).hexdigest()
        res_broken = apply_update_from_manifest(
            pdata, inst, {"enabled": True, "latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": broken_sha},
            force=True, zip_bytes_override=broken_zip,
        )
        self.assertFalse(res_broken["ok"])
        self.assertEqual(json.loads((inst / "plugin.json").read_text(encoding="utf-8"))["version"], "4.1.0")
        self.assertEqual((inst / "shared" / "client_sync.py").read_text(encoding="utf-8"), "X = 1\n")

        # Valid update applies, preserves mcp_config.json + hooks python prefix + client-config.json
        res_ok = apply_update_from_manifest(
            pdata, inst, {"enabled": True, "latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": good_sha},
            force=True, zip_bytes_override=good_zip,
        )
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertTrue(res_ok["updated"])
        self.assertTrue(res_ok["restartRequired"])
        self.assertEqual(json.loads((inst / "plugin.json").read_text(encoding="utf-8"))["version"], "4.2.0")
        self.assertEqual(json.loads((inst / "mcp_config.json").read_text(encoding="utf-8"))["localCustomPython"], "C:\\Py\\python.exe")
        hooks_after = json.loads((inst / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("C:\\Py\\python.exe", hooks_after["g"]["Stop"][0]["command"])
        self.assertEqual(json.loads((pdata / "client-config.json").read_text(encoding="utf-8"))["login"], "dellsin")

        # Server API validation & propagation on /api/v1/client/sync
        adm_tok, _dell_id, dell_tok, _ = self._setup_admin_and_dellsin()
        c, _ = _http(
            "PATCH", f"{self.base}/api/v1/admin/cluster",
            {"pluginUpdate": {"enabled": True, "latestVersion": "4.2.0", "downloadUrl": "https://bad.example/x.zip", "sha256": good_sha}},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 400)
        c, up_ok = _http(
            "PATCH", f"{self.base}/api/v1/admin/cluster",
            {"pluginUpdate": {"enabled": True, "latestVersion": "4.2.0", "downloadUrl": good_url, "sha256": good_sha}},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(up_ok["cluster"]["pluginUpdate"]["latestVersion"], "4.2.0")
        c, sync_r = _http("POST", f"{self.base}/api/v1/client/sync", {"deviceId": "dev_upd_1"}, headers={"X-Account-Token": dell_tok})
        self.assertEqual(c, 200)
        self.assertEqual(sync_r["pluginUpdate"]["latestVersion"], "4.2.0")
        self.assertTrue(sync_r["pluginUpdate"]["enabled"])


if __name__ == "__main__":
    unittest.main()
