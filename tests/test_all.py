#!/usr/bin/env python3
"""Comprehensive test suite for Family Quota Guard."""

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
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server.db import QuotaDatabase  # noqa: E402
from server.server import create_server  # noqa: E402
from shared.quota_core import (  # noqa: E402
    SUBSCRIPTION_PRESETS,
    apply_smart_calibration,
    classify_bucket,
    estimate_quota_units,
    evaluate_policy,
    is_heavy_model,
    parse_usage_text,
    scan_transcripts_incremental,
    utc_iso,
)


def _http(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw else {})


class TestQuotaCore(unittest.TestCase):
    def test_bucket_and_heavy_classification(self) -> None:
        self.assertEqual(classify_bucket("gemini-4-neon"), "gemini")
        self.assertEqual(classify_bucket("claude-opus-5.5"), "claudeGpt")
        self.assertEqual(classify_bucket("gpt-4o"), "claudeGpt")

        self.assertTrue(is_heavy_model("gemini-4-neon"))
        self.assertTrue(is_heavy_model("claude-sonnet-5.5"))
        self.assertFalse(is_heavy_model("gemini-4-hydrogen"))
        self.assertFalse(is_heavy_model("gemini-flash"))
        self.assertFalse(is_heavy_model("flash_lite"))

    def test_ultra_5x_50_percent_and_enforcement_modes(self) -> None:
        ultra = SUBSCRIPTION_PRESETS["ultra_5x"]
        self.assertEqual(ultra["limit5h"], 96.0)
        self.assertEqual(ultra["limit7d"], 320.0)

        base_status = {
            "id": "member1",
            "displayName": "Member 1",
            "enabled": True,
            "enforcementMode": "hard_block",
            "warnPct1": 80.0,
            "warnPct2": 95.0,
            "gemini": {
                "session5h": {"personalPct": 100.5, "planPct": 50.25, "sharePct": 50.0, "resetInSec": 3600},
                "weekly7d": {"personalPct": 25.0, "planPct": 12.5, "sharePct": 50.0, "resetInSec": 86400},
            },
            "claudeGpt": {
                "session5h": {"personalPct": 85.0, "planPct": 42.5, "sharePct": 50.0, "resetInSec": 3600},
                "weekly7d": {"personalPct": 10.0, "planPct": 5.0, "sharePct": 50.0, "resetInSec": 86400},
            },
        }

        # hard_block blocks even light model when >= 100%
        d1 = evaluate_policy(base_status, "gemini-flash")
        self.assertEqual(d1["action"], "block")

        # heavy_only_block allows light model, blocks heavy model
        base_status["enforcementMode"] = "heavy_only_block"
        d2_light = evaluate_policy(base_status, "gemini-flash")
        self.assertEqual(d2_light["action"], "warn")
        d2_heavy = evaluate_policy(base_status, "gemini-4-neon")
        self.assertEqual(d2_heavy["action"], "block")

        # warn_only warns even on heavy model
        base_status["enforcementMode"] = "warn_only"
        d3 = evaluate_policy(base_status, "gemini-4-neon")
        self.assertEqual(d3["action"], "warn")

        # warning threshold 85% -> warn on claudeGpt
        d4 = evaluate_policy(base_status, "claude-opus-5.5")
        self.assertEqual(d4["action"], "warn")
        self.assertEqual(d4["thresholdBucket"], "w1")

    def test_incremental_transcript_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "brain"
            logs = bdir / "conv-abc" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tpath = logs / "transcript.jsonl"
            now_iso = utc_iso()
            row1 = {
                "model": "gemini-4-neon",
                "input_tokens": 100000,
                "cache_read_tokens": 50000,
                "output_tokens": 10000,
                "created_at": now_iso,
            }
            tpath.write_text(json.dumps(row1) + "\n", encoding="utf-8")

            evs1, state1 = scan_transcripts_incremental({}, [bdir])
            self.assertEqual(len(evs1), 1)
            self.assertEqual(evs1[0]["bucket"], "gemini")

            # Second scan with no changes -> 0 events
            evs2, state2 = scan_transcripts_incremental(state1, [bdir])
            self.assertEqual(len(evs2), 0)

            # Append second row -> only 1 new event
            row2 = {
                "model": "claude-opus-5.5",
                "input_tokens": 50000,
                "cache_read_tokens": 0,
                "output_tokens": 5000,
                "created_at": now_iso,
            }
            with tpath.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row2) + "\n")
            evs3, _ = scan_transcripts_incremental(state2, [bdir])
            self.assertEqual(len(evs3), 1)
            self.assertEqual(evs3[0]["bucket"], "claudeGpt")

    def test_usage_parser(self) -> None:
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

    def test_smart_delta_and_noise_calibration(self) -> None:
        b_sub = {"limit5h": 47.6, "limit7d": 247.1}
        cycle_iso = "2026-12-11T10:00:00Z"
        now = time.time()

        # 1. Tiny-usage noise (98% remaining -> 2% used < 5%): aligns baseline without corrupting limit5h
        r_noise = apply_smart_calibration(b_sub, "5h", 0.2, cycle_iso, 98.0, now)
        self.assertFalse(r_noise["updatedCapacity"])
        self.assertEqual(b_sub["limit5h"], 47.6)
        self.assertGreater(r_noise["baselineOffset"], 0.0)

        # 2. Delta calibration with untracked prior usage:
        # Obs 1: 10.0 tracked units, real remaining = 65%
        b_sub2 = {"limit5h": 47.6, "limit7d": 247.1}
        apply_smart_calibration(b_sub2, "5h", 10.0, cycle_iso, 65.0, now - 1800)
        # Obs 2: 24.3 tracked units (+14.3u), real remaining = 35% (-30%) -> implied = 14.3 / 0.30 = 47.667
        r_delta = apply_smart_calibration(b_sub2, "5h", 24.3, cycle_iso, 35.0, now)
        self.assertEqual(r_delta["method"], "delta")
        self.assertTrue(r_delta["updatedCapacity"])
        self.assertAlmostEqual(r_delta["impliedLimit"], 47.667, places=2)
        # Baseline offset aligns total effective usage to 65% of newLimit
        eff_used = 24.3 + r_delta["baselineOffset"]
        self.assertAlmostEqual((eff_used / b_sub2["limit5h"]) * 100.0, 65.0, delta=0.5)


class TestServerAndHooksAndMcp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.tmp.name) / "server_data"
        self.srv = create_server("127.0.0.1", 0, self.data_dir)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        boot = json.loads((self.data_dir / "admin-bootstrap.json").read_text(encoding="utf-8"))
        self.admin_token = boot["adminToken"]
        self.admin_acct_token = boot["adminAccountToken"]

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.db.close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def test_auth_crud_multiaccount_and_calibration(self) -> None:
        # Unauthenticated rejected
        c, _ = _http("GET", f"{self.base}/api/v1/admin/overview")
        self.assertEqual(c, 401)
        c, _ = _http("GET", f"{self.base}/api/v1/client/status")
        self.assertEqual(c, 401)

        # Healthz & Web Admin HTML
        c, h = _http("GET", f"{self.base}/healthz")
        self.assertEqual(c, 200)
        self.assertTrue(h["ok"])
        with urllib.request.urlopen(f"{self.base}/", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("Family Quota Guard", r.read().decode("utf-8"))

        # Create family member (default 50% Ultra 5x, hard_block)
        c, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "Brother"},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 201)
        bro_id = created["account"]["id"]
        bro_tok = created["accountToken"]
        self.assertEqual(created["account"]["gemini5hPct"], 50.0)
        self.assertEqual(created["account"]["enforcementMode"], "hard_block")

        # Ingest 50.0 units for Brother (> 50% of 96.0 = 48.0 units!)
        now_ts = time.time()
        ev = {
            "event_id": "ev_bro_1",
            "conv_id": "c1",
            "ts": now_ts - 10,
            "raw_model": "gemini-4-neon",
            "model_label": "Gemini 4 Neon",
            "bucket": "gemini",
            "input_tokens": 1000000,
            "cache_read_tokens": 0,
            "output_tokens": 4800000,
            "quota_units": 50.0,
        }
        c, chk = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [ev], "modelName": "gemini-4-neon", "hostname": "PC-BRO", "deviceId": "dev_bro_1"},
            headers={"X-Account-Token": bro_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(chk["decision"]["action"], "block")

        # Duplicate event_id is idempotent
        c, chk2 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [ev], "modelName": "gemini-4-neon", "deviceId": "dev_bro_1"},
            headers={"X-Account-Token": bro_tok},
        )
        self.assertEqual(chk2["account"]["gemini"]["session5h"]["usedUnits"], 50.0)

        # Admin account has its own independent 0% counter!
        c, adm_chk = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [], "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": self.admin_acct_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(adm_chk["decision"]["action"], "allow")
        self.assertEqual(adm_chk["account"]["gemini"]["session5h"]["usedUnits"], 0.0)
        # Combined family usage is 50.0 units
        self.assertEqual(adm_chk["account"]["gemini"]["session5h"]["familyUsedUnits"], 50.0)

        # Calibrate: real remaining 5h = 60% (so 40% used = 50.0 units -> real limit5h = 125.0)
        c, cal = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {"bucket": "gemini", "remaining5hPct": 60.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(cal["subscription"]["gemini"]["limit5h"], 125.0)

        # Now Brother's 50% share is 62.5 units, so 50.0 units = 80% -> warn, not block!
        c, chk3 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [], "modelName": "gemini-4-neon", "deviceId": "dev_bro_1"},
            headers={"X-Account-Token": bro_tok},
        )
        self.assertEqual(chk3["decision"]["action"], "warn")

        # Set Admin PIN and verify PIN auth
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/subscription",
            {"newAdminPin": "4321"},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        c, _ = _http("POST", f"{self.base}/api/v1/admin/verify", {}, headers={"X-Admin-Token": "4321"})
        self.assertEqual(c, 200)

        # Delete Brother
        c, _ = _http("DELETE", f"{self.base}/api/v1/admin/accounts/{bro_id}", headers={"X-Admin-Token": "4321"})
        self.assertEqual(c, 200)

    def test_hooks_strict_protojson_and_mcp_server(self) -> None:
        # Prepare isolated plugin data dir
        pdata = Path(self.tmp.name) / "pdata"
        pdata.mkdir(parents=True)
        # Create a member over 100%
        _, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "HookUser", "gemini5hPct": 10.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        tok = created["accountToken"]
        _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {
                "events": [
                    {
                        "event_id": "ev_hook_1",
                        "conv_id": "c1",
                        "ts": time.time() - 5,
                        "raw_model": "gemini-4-neon",
                        "model_label": "Gemini 4 Neon",
                        "bucket": "gemini",
                        "input_tokens": 1000000,
                        "cache_read_tokens": 0,
                        "output_tokens": 1000000,
                        "quota_units": 10.0,
                    }
                ],
                "modelName": "gemini-4-neon",
            },
            headers={"X-Account-Token": tok},
        )
        (pdata / "client-config.json").write_text(
            json.dumps({"serverUrl": self.base, "accountToken": tok, "offlineBehavior": "use_cache"}),
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["PLUGIN_DATA"] = str(pdata)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        env["FQG_DISABLE_LS"] = "1"

        # 1. PreInvocation -> block
        p = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_invocation"],
            input=json.dumps({"conversationId": "conv1", "modelName": "gemini-4-neon"}),
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(p.returncode, 0)
        out = json.loads(p.stdout)
        self.assertEqual(set(out.keys()), {"injectSteps", "terminationBehavior"})
        self.assertEqual(out["terminationBehavior"], "terminate")

        # 2. PreToolUse (invoke_subagent) -> deny
        p2 = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_tool_use"],
            input=json.dumps({"toolCall": {"name": "invoke_subagent", "args": {"Model": "pro"}}}),
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(p2.returncode, 0)
        out2 = json.loads(p2.stdout)
        self.assertEqual(out2["decision"], "deny")

        # 3. Stop with quota error -> {} and records quota_exhausted in audit
        p3 = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "stop"],
            input=json.dumps({"terminationReason": "ERROR", "error": "429 RESOURCE_EXHAUSTED quota", "modelName": "gemini-4-neon"}),
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(p3.returncode, 0)
        self.assertEqual(json.loads(p3.stdout), {})

        # 4. MCP stdio JSON-RPC 2.0 handshake
        requests_ndjson = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://family-quota-guard/app.html"}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_quota_guard", "arguments": {}}}),
            ]
        ) + "\n"
        pmcp = subprocess.run(
            [sys.executable, "-u", str(PLUGIN_ROOT / "mcp" / "quota_mcp.py"), f"--data-dir={pdata}"],
            input=requests_ndjson,
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(pmcp.returncode, 0)
        lines = [json.loads(line) for line in pmcp.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "family-quota-guard")
        html = lines[2]["result"]["contents"][0]["text"]
        self.assertIn("Family Quota Guard", html)
        self.assertLess(len(html.encode("utf-8")), 1_048_576)
        self.assertNotIn(tok, lines[3]["result"]["content"][0]["text"])

    def test_auto_calibrate_on_exhausted_and_mcp_calibrate_tool(self) -> None:
        _, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "AutoCalUser"},
            headers={"X-Admin-Token": self.admin_token},
        )
        tok = created["accountToken"]

        # Spurious 429 at 0 units -> must NOT corrupt limit5h
        _http(
            "POST",
            f"{self.base}/api/v1/client/report-event",
            {"eventType": "quota_exhausted", "details": {"bucket": "gemini", "rawModel": "gemini-4-neon"}},
            headers={"X-Account-Token": tok},
        )
        _, ov0 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        self.assertEqual(ov0["overview"]["subscription"]["gemini"]["limit5h"], 96.0)

        # Ingest 70.0 units (>= 65% of 96.0) and report LS-confirmed quota_exhausted -> auto-calibrates!
        _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {
                "events": [
                    {
                        "event_id": "ev_autocal_1",
                        "conv_id": "c_ac",
                        "ts": time.time() - 5,
                        "raw_model": "gemini-4-neon",
                        "model_label": "Gemini 4 Neon",
                        "bucket": "gemini",
                        "input_tokens": 1000000,
                        "cache_read_tokens": 0,
                        "output_tokens": 6800000,
                        "quota_units": 70.0,
                    }
                ],
                "modelName": "gemini-4-neon",
            },
            headers={"X-Account-Token": tok},
        )
        _http(
            "POST",
            f"{self.base}/api/v1/client/report-event",
            {"eventType": "quota_exhausted", "details": {"bucket": "gemini", "rawModel": "gemini-4-neon", "lsConfirmed": True}},
            headers={"X-Account-Token": tok},
        )
        _, ov1 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        self.assertAlmostEqual(ov1["overview"]["subscription"]["gemini"]["limit5h"], 70.0, delta=0.2)
        self.assertGreater(ov1["overview"]["familyPool"]["gemini"]["session5h"]["confidence"], 80)

        # Test calibrate_quota MCP tool with stored adminToken (no token leaked in text!)
        pdata = Path(self.tmp.name) / "pdata_cal"
        pdata.mkdir(parents=True)
        (pdata / "client-config.json").write_text(
            json.dumps({"serverUrl": self.base, "accountToken": tok, "adminToken": self.admin_token}),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["PLUGIN_DATA"] = str(pdata)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        env["FQG_DISABLE_LS"] = "1"
        req_line = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "calibrate_quota", "arguments": {"usageText": "Gemini: 50% 2ч 30м"}},
            }
        ) + "\n"
        pmcp = subprocess.run(
            [sys.executable, "-u", str(PLUGIN_ROOT / "mcp" / "quota_mcp.py"), f"--data-dir={pdata}"],
            input=req_line,
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(pmcp.returncode, 0)
        res = json.loads(pmcp.stdout.strip())
        self.assertTrue(res["result"]["structuredContent"]["ok"])
        self.assertNotIn(self.admin_token, res["result"]["content"][0]["text"])

    def test_v2_multidevice_dedup_and_non_destructive_reset(self) -> None:
        # 1. Offset-invariant event_id across CRLF / prepended lines
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "brain"
            tpath = bdir / "conv-md" / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True)
            row = {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 7,
                "created_at": utc_iso(time.time() - 60),
                "model": "gemini-4-neon-medium",
                "input_tokens": 20000,
                "cache_read_tokens": 10000,
                "output_tokens": 500,
            }
            tpath.write_text(json.dumps(row) + "\n", encoding="utf-8")
            ev1, _ = scan_transcripts_incremental({}, [bdir])
            self.assertEqual(len(ev1), 1)
            tpath.write_bytes((json.dumps({"type": "USER_INPUT", "text": "hi"}) + "\r\n" + json.dumps(row) + "\r\n").encode("utf-8"))
            ev2, _ = scan_transcripts_incremental({}, [bdir])
            self.assertEqual(len(ev2), 1)
            self.assertEqual(ev1[0]["event_id"], ev2[0]["event_id"])

        # 2. Multi-device sync on single accountToken
        _, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "MultiPC", "gemini5hPct": 50.0, "gemini7dPct": 50.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        acc_id = created["account"]["id"]
        tok = created["accountToken"]
        now_ts = time.time()

        for idx, (did, host, units) in enumerate([("dev_1", "PC-1", 12.0), ("dev_2", "PC-2", 18.0), ("dev_3", "LAPTOP-3", 6.0)]):
            c, r = _http(
                "POST",
                f"{self.base}/api/v1/client/check",
                {
                    "deviceId": did,
                    "deviceName": host,
                    "hostname": host,
                    "modelName": "gemini-4-neon",
                    "events": [
                        {
                            "event_id": f"md_ev_{idx}",
                            "conv_id": f"c_{idx}",
                            "ts": now_ts - 30 + idx,
                            "raw_model": "gemini-4-neon",
                            "model_label": "Gemini 4 Neon",
                            "bucket": "gemini",
                            "input_tokens": 500000,
                            "cache_read_tokens": 0,
                            "output_tokens": 500000,
                            "quota_units": units,
                        }
                    ],
                },
                headers={"X-Account-Token": tok},
            )
            self.assertEqual(c, 200)
            self.assertEqual(r["decision"]["action"], "allow")

        _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        acc_ov = next(a for a in ov["overview"]["accounts"] if a["id"] == acc_id)
        self.assertEqual(acc_ov["deviceCount"], 3)
        self.assertEqual(acc_ov["gemini"]["session5h"]["usedUnits"], 36.0)
        self.assertAlmostEqual(acc_ov["gemini"]["session5h"]["planPct"], 37.5, delta=0.2)
        self.assertAlmostEqual(acc_ov["gemini"]["weekly7d"]["planPct"], 11.3, delta=0.2)
        by_dev_id = {d["deviceId"]: d for d in acc_ov["devices"]}
        self.assertEqual(by_dev_id["dev_2"]["gemini5h"]["units"], 18.0)

        # Disable dev_2 -> blocks dev_2, dev_1 still allowed
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/accounts/{acc_id}/devices/dev_2",
            {"enabled": False},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        _, chk_d2 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"deviceId": "dev_2", "hostname": "PC-2", "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": tok},
        )
        self.assertEqual(chk_d2["decision"]["action"], "block")
        self.assertEqual(chk_d2["decision"]["thresholdBucket"], "device_disabled")
        _, chk_d1 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"deviceId": "dev_1", "hostname": "PC-1", "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": tok},
        )
        self.assertEqual(chk_d1["decision"]["action"], "allow")

        # Non-destructive reset-usage: account becomes 0, familyPool keeps 36.0!
        c, rst = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts/{acc_id}/reset-usage",
            {"bucket": "both"},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(rst["account"]["gemini"]["session5h"]["usedUnits"], 0.0)
        self.assertEqual(rst["overview"]["familyPool"]["gemini"]["session5h"]["familyUsedUnits"], 36.0)

    def test_v2_ls_auto_calibration_and_500pct_protection(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        now_ts = time.time()
        reset_iso = utc_iso(now_ts + 4 * 3600)
        ls_state = {"rem": 0.90}

        class MockLSHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length) if length else b""
                payload = {
                    "userStatus": {
                        "email": "owner@gmail.com",
                        "userTier": {"id": "g1-ultra-lite-tier", "name": "Google AI Ultra"},
                        "cascadeModelConfigData": {
                            "clientModelConfigs": [
                                {
                                    "label": "Gemini 4 Neon (Medium)",
                                    "quotaInfo": {"remainingFraction": ls_state["rem"], "resetTime": reset_iso},
                                }
                            ]
                        },
                    }
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        ls_srv = HTTPServer(("127.0.0.1", 0), MockLSHandler)
        ls_port = ls_srv.server_address[1]
        ls_thread = threading.Thread(target=ls_srv.serve_forever, daemon=True)
        ls_thread.start()
        try:
            _, created = _http(
                "POST",
                f"{self.base}/api/v1/admin/accounts",
                {"displayName": "MemberLS", "gemini5hPct": 50.0},
                headers={"X-Admin-Token": self.admin_token},
            )
            mem_tok = created["accountToken"]

            pdata = Path(self.tmp.name) / "pdata_ls"
            pdata.mkdir(parents=True)
            (pdata / "client-config.json").write_text(
                json.dumps({"serverUrl": self.base, "accountToken": self.admin_acct_token, "offlineBehavior": "use_cache"}),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["HOME"] = str(self.tmp.name)
            env["USERPROFILE"] = str(self.tmp.name)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(pdata)
            env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{ls_port}"
            env["ANTIGRAVITY_CSRF_TOKEN"] = "mock-csrf"
            env["FQG_DISABLE_WEEKLY_CLI"] = "1"

            p_hook = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "post_invocation"],
                input=json.dumps({"conversationId": "conv-ls", "modelName": "gemini-4-neon"}),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p_hook.returncode, 0)

            # 2. Delta calibration first: +5.0 units and LS remainingFraction drops 0.90 -> 0.85 (5% delta => implied 100.0)
            _http(
                "POST",
                f"{self.base}/api/v1/client/check",
                {
                    "deviceId": "dev_adm_ls",
                    "events": [
                        {
                            "event_id": "ev_ls_delta",
                            "conv_id": "c_d",
                            "ts": now_ts - 2,
                            "raw_model": "gemini-4-neon",
                            "model_label": "Gemini 4 Neon",
                            "bucket": "gemini",
                            "input_tokens": 500000,
                            "cache_read_tokens": 0,
                            "output_tokens": 400000,
                            "quota_units": 5.0,
                        }
                    ],
                    "lsSnapshot": {
                        "googleEmail": "owner@gmail.com",
                        "buckets": {"gemini": {"remainingFraction": 0.85, "resetTime": reset_iso}},
                    },
                },
                headers={"X-Account-Token": self.admin_acct_token},
            )
            _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
            self.assertEqual(ov["overview"]["subscription"]["primaryGoogleEmail"], "owner@gmail.com")
            self.assertEqual(ov["overview"]["subscription"]["gemini"]["limit5h"], 96.0)
            self.assertAlmostEqual(ov["overview"]["familyPool"]["gemini"]["session5h"]["pctPerUnit"], 1.0, delta=0.1)

            # 3. Member uploads inflated 240.0 units + guest@gmail.com LS (ignored!): LS-anchored protection keeps familyPct=15%
            c, mem_chk = _http(
                "POST",
                f"{self.base}/api/v1/client/check",
                {
                    "deviceId": "dev_mem_ls",
                    "events": [
                        {
                            "event_id": "ev_ls_big",
                            "conv_id": "c_big",
                            "ts": now_ts - 10,
                            "raw_model": "gemini-4-neon",
                            "model_label": "Gemini 4 Neon",
                            "bucket": "gemini",
                            "input_tokens": 1000000,
                            "cache_read_tokens": 0,
                            "output_tokens": 23800000,
                            "quota_units": 240.0,
                        }
                    ],
                    "modelName": "gemini-4-neon",
                    "lsSnapshot": {
                        "googleEmail": "guest@gmail.com",
                        "buckets": {"gemini": {"remainingFraction": 0.20, "resetTime": reset_iso}},
                    },
                },
                headers={"X-Account-Token": mem_tok},
            )
            self.assertEqual(c, 200)
            g5 = mem_chk["account"]["gemini"]["session5h"]
            self.assertEqual(g5["quotaSource"], "google_ls")
            self.assertEqual(g5["familyPct"], 15.0)
            self.assertAlmostEqual(g5["planPct"], 14.7, delta=0.2)
            self.assertAlmostEqual(g5["personalPct"], 29.4, delta=0.4)
        finally:
            ls_srv.shutdown()
            ls_srv.server_close()

    def test_agy_usage_parser_and_nested_weekly_ls(self) -> None:
        from plugin.shared.client_sync import parse_agy_usage_output

        raw_agy = json.dumps({
            "conversation_id": "",
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.37782878,
                                    "reset_time": "2026-12-18T08:03:09Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.79291767,
                                    "reset_time": "2026-12-17T00:45:27Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "id": "3p-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                            ],
                        },
                    ]
                },
            },
        })
        parsed = parse_agy_usage_output(raw_agy)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["gemini"]["7d"]["remainingFraction"], 0.37782878, places=6)
        self.assertEqual(parsed["gemini"]["7d"]["resetTime"], "2026-12-18T08:03:09Z")
        self.assertEqual(parsed["claudeGpt"]["7d"]["resetTime"], "1970-01-01T00:00:00Z")

        # Test HTTP /api/v1/admin/calibrate with nested 4-window snapshot + idle_100
        now_ts = time.time()
        reset_5h = utc_iso(now_ts + 3 * 3600)
        reset_7d = utc_iso(now_ts + 36 * 3600)
        c, cal = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {
                        "gemini": {
                            "5h": {"remainingFraction": 0.79, "resetTime": reset_5h},
                            "7d": {"remainingFraction": 0.37782878, "resetTime": reset_7d},
                        },
                        "claudeGpt": {
                            "5h": {"remainingFraction": 1.0, "resetTime": "1970-01-01T00:00:00Z"},
                            "7d": {"remainingFraction": 1.0, "resetTime": "1970-01-01T00:00:00Z"},
                        },
                    },
                }
            },
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        _, ov = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        g7 = ov["overview"]["familyPool"]["gemini"]["weekly7d"]
        c7 = ov["overview"]["familyPool"]["claudeGpt"]["weekly7d"]
        self.assertEqual(g7["quotaSource"], "google_ls")
        self.assertEqual(g7["familyRemainingPct"], 37.8)
        self.assertAlmostEqual(g7["resetInSec"], 36 * 3600, delta=10)
        self.assertEqual(c7["quotaSource"], "google_ls")
        self.assertEqual(c7["familyRemainingPct"], 100.0)
        self.assertEqual(c7["resetInSec"], 0)

    def test_weekly_baseline_50_50_split_and_auto_reset(self) -> None:
        # 1. Two 50% accounts: Admin + Friend
        c, fr = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "Friend", "gemini5hPct": 50.0, "gemini7dPct": 50.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 201)
        fr_id = fr["account"]["id"]

        now_ts = time.time()
        reset_5h = utc_iso(now_ts + 3 * 3600)
        reset_7d = utc_iso(now_ts + 36 * 3600)

        # 2. Live 7d remaining = 36.0% (64.0% used)
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {
                        "gemini": {
                            "5h": {"remainingFraction": 0.80, "resetTime": reset_5h},
                            "7d": {"remainingFraction": 0.36, "resetTime": reset_7d},
                        }
                    },
                }
            },
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)

        # 3. Seed 50/50 baseline split for 7d
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {"seedBaselineSplit": {"bucket": "gemini", "window": "7d", "accountIds": ["admin", fr_id]}},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)

        _, ov1 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        adm1 = next(a for a in ov1["overview"]["accounts"] if a["id"] == "admin")
        fr1 = next(a for a in ov1["overview"]["accounts"] if a["id"] == fr_id)
        self.assertAlmostEqual(adm1["gemini"]["weekly7d"]["planPct"], 32.0, delta=0.1)
        self.assertAlmostEqual(adm1["gemini"]["weekly7d"]["personalPct"], 64.0, delta=0.1)
        self.assertAlmostEqual(fr1["gemini"]["weekly7d"]["planPct"], 32.0, delta=0.1)
        self.assertAlmostEqual(fr1["gemini"]["weekly7d"]["personalPct"], 64.0, delta=0.1)

        # 4. Post-anchor usage by Admin (+3.2u / 320u = +1.0% of plan) with LS dropping 36.0% -> 35.0%
        time.sleep(0.1)
        ev_ts = time.time()
        time.sleep(0.05)
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {
                "deviceId": "dev_adm_w7",
                "events": [
                    {
                        "event_id": "ev_w7_post_1",
                        "conv_id": "c_w7",
                        "ts": ev_ts,
                        "raw_model": "gemini-4-neon",
                        "model_label": "Gemini 4 Neon",
                        "bucket": "gemini",
                        "input_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 320000,
                        "quota_units": 3.2,
                    }
                ],
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {
                        "gemini": {
                            "5h": {"remainingFraction": 0.78, "resetTime": reset_5h},
                            "7d": {"remainingFraction": 0.35, "resetTime": reset_7d},
                        }
                    },
                },
            },
            headers={"X-Account-Token": self.admin_acct_token},
        )
        self.assertEqual(c, 200)
        _, ov2 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        adm2 = next(a for a in ov2["overview"]["accounts"] if a["id"] == "admin")
        fr2 = next(a for a in ov2["overview"]["accounts"] if a["id"] == fr_id)
        self.assertAlmostEqual(adm2["gemini"]["weekly7d"]["planPct"], 33.0, delta=0.2)
        self.assertAlmostEqual(fr2["gemini"]["weekly7d"]["planPct"], 32.0, delta=0.1)

        # 5. Next weekly cycle starts (new resetTime, remainingFraction = 1.0) -> auto-resets both to 0.0%
        next_reset_7d = utc_iso(now_ts + 7 * 86400)
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {
                        "gemini": {
                            "5h": {"remainingFraction": 1.0, "resetTime": "1970-01-01T00:00:00Z"},
                            "7d": {"remainingFraction": 1.0, "resetTime": next_reset_7d},
                        }
                    },
                }
            },
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        _, ov3 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        adm3 = next(a for a in ov3["overview"]["accounts"] if a["id"] == "admin")
        fr3 = next(a for a in ov3["overview"]["accounts"] if a["id"] == fr_id)
        self.assertEqual(adm3["gemini"]["weekly7d"]["planPct"], 0.0)
        self.assertEqual(adm3["gemini"]["weekly7d"]["personalPct"], 0.0)
        self.assertEqual(fr3["gemini"]["weekly7d"]["planPct"], 0.0)
        self.assertEqual(fr3["gemini"]["weekly7d"]["personalPct"], 0.0)

    def test_local_pre_task_token_estimator(self) -> None:
        from shared.quota_core import estimate_task_cost

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            tpath = Path(td) / "transcript.jsonl"
            tpath.write_text(
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 5000,
                    "cache_read_tokens": 120000,
                    "output_tokens": 1500,
                }) + "\n",
                encoding="utf-8",
            )
            est = estimate_task_cost(
                "gemini-4-neon-high",
                user_prompt="Сделай рефакторинг и прогони все тесты",
                transcript_path=tpath,
                pct_per_unit_5h=1.2,
                pct_per_unit_7d=0.4,
            )
            self.assertEqual(est["bucket"], "gemini")
            self.assertEqual(est["complexity"], "high")
            self.assertGreaterEqual(est["contextTokens"], 126500)
            self.assertGreater(est["estUncachedTokens"], 15000)
            self.assertGreater(est["estPlanPct5h"], 0.0)
            self.assertGreater(est["estPlanPct7d"], 0.0)

            # Test pre-flight block when projected task % exceeds remaining Google pool
            c, cr = _http(
                "POST",
                f"{self.base}/api/v1/admin/accounts",
                {"displayName": "PreflightUser", "enforcementMode": "hard_block"},
                headers={"X-Admin-Token": self.admin_token},
            )
            self.assertEqual(c, 201)
            tok = cr["accountToken"]
            now_ts = time.time()
            _http(
                "POST",
                f"{self.base}/api/v1/admin/calibrate",
                {
                    "lsSnapshot": {
                        "googleEmail": "owner@gmail.com",
                        "buckets": {
                            "gemini": {
                                "5h": {"remainingFraction": 0.001, "resetTime": utc_iso(now_ts + 3600)},
                                "7d": {"remainingFraction": 0.50, "resetTime": utc_iso(now_ts + 86400)},
                            }
                        },
                    }
                },
                headers={"X-Admin-Token": self.admin_token},
            )
            pdata = Path(td) / "pdata"
            pdata.mkdir(parents=True)
            (pdata / "client-config.json").write_text(
                json.dumps({"serverUrl": self.base, "accountToken": tok, "offlineBehavior": "use_cache"}),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["HOME"] = td
            env["USERPROFILE"] = td
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(pdata)
            env["FQG_DISABLE_LS"] = "1"
            p = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_invocation"],
                input=json.dumps({
                    "conversationId": "conv-pf",
                    "modelName": "gemini-4-neon-high",
                    "lastUserInput": "Сделай рефакторинг и деплой всех модулей",
                    "transcriptPath": str(tpath),
                }),
                text=True,
                capture_output=True,
                env=env,
                encoding="utf-8",
            )
            self.assertEqual(p.returncode, 0)
            out = json.loads(p.stdout)
            self.assertEqual(out.get("terminationBehavior"), "terminate")
            self.assertTrue((pdata / "last-task-estimate.json").is_file())


if __name__ == "__main__":
    unittest.main()
