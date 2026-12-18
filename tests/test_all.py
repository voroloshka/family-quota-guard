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
        self.assertEqual(ultra["limit5h"], 47.6)
        self.assertEqual(ultra["limit7d"], 247.1)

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
        self.tmp = tempfile.TemporaryDirectory()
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

        # Ingest 24.0 units for Brother (> 50% of 47.6 = 23.8 units!)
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
            "output_tokens": 2200000,
            "quota_units": 24.0,
        }
        c, chk = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [ev], "modelName": "gemini-4-neon", "hostname": "PC-BRO"},
            headers={"X-Account-Token": bro_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(chk["decision"]["action"], "block")

        # Duplicate event_id is idempotent
        c, chk2 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [ev], "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": bro_tok},
        )
        self.assertEqual(chk2["account"]["gemini"]["session5h"]["usedUnits"], 24.0)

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
        # Combined family usage is 24.0 units
        self.assertEqual(adm_chk["account"]["gemini"]["session5h"]["familyUsedUnits"], 24.0)

        # Calibrate: real remaining 5h = 60% (so 40% used = 24.0 units -> real limit5h = 60.0)
        c, cal = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {"bucket": "gemini", "remaining5hPct": 60.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(cal["subscription"]["gemini"]["limit5h"], 60.0)

        # Now Brother's 50% share is 30.0 units, so 24.0 units = 80% -> warn, not block!
        c, chk3 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [], "modelName": "gemini-4-neon"},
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
        self.assertEqual(ov0["overview"]["subscription"]["gemini"]["limit5h"], 47.6)

        # Ingest 40.0 units (>= 20% of 47.6 and within 20%..300%) and report quota_exhausted -> auto-calibrates!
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
                        "output_tokens": 3800000,
                        "quota_units": 40.0,
                    }
                ],
                "modelName": "gemini-4-neon",
            },
            headers={"X-Account-Token": tok},
        )
        _http(
            "POST",
            f"{self.base}/api/v1/client/report-event",
            {"eventType": "quota_exhausted", "details": {"bucket": "gemini", "rawModel": "gemini-4-neon"}},
            headers={"X-Account-Token": tok},
        )
        _, ov1 = _http("GET", f"{self.base}/api/v1/admin/overview", headers={"X-Admin-Token": self.admin_token})
        self.assertAlmostEqual(ov1["overview"]["subscription"]["gemini"]["limit5h"], 40.04, delta=0.1)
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


if __name__ == "__main__":
    unittest.main()
