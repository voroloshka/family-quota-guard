#!/usr/bin/env python3
"""End-to-end test against real local Cloudflare Worker (wrangler dev --local + D1) and plugin hooks."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

CF_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CF_DIR.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {
        "Content-Type": "application/json",
        "User-Agent": "FamilyQuotaGuard/1.0",
    }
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


class TestCloudflareWorkerE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.persist_dir = Path(self.tmp.name) / "d1_persist"
        self.persist_dir.mkdir(parents=True)
        self.admin_token = "fqg_adm_e2e_secret_1234"
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"

        # 1. Apply schema.sql to local D1
        mig = subprocess.run(
            f'npx wrangler d1 execute family-quota-guard-db --local --file=schema.sql --persist-to "{self.persist_dir}"',
            cwd=str(CF_DIR),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if mig.returncode != 0:
            raise RuntimeError(f"D1 local migration failed:\n{mig.stdout}\n{mig.stderr}")

        # 2. Start wrangler dev --local
        self.proc = subprocess.Popen(
            f'npx wrangler dev --local --port {self.port} --persist-to "{self.persist_dir}" --var QUOTA_ADMIN_TOKEN:{self.admin_token}',
            cwd=str(CF_DIR),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        # Wait for /healthz
        deadline = time.time() + 25.0
        ready = False
        while time.time() < deadline:
            try:
                c, h = _http("GET", f"{self.base}/healthz")
                if c == 200 and h.get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            if self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"wrangler dev exited early:\n{out}")
            time.sleep(0.4)
        if not ready:
            raise TimeoutError("wrangler dev --local did not become ready within 25s")

    def tearDown(self) -> None:
        if getattr(self, "proc", None) is not None and self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                    capture_output=True,
                )
            else:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
            time.sleep(0.3)
        self.tmp.cleanup()

    def test_full_worker_and_plugin_hooks_e2e(self) -> None:
        # 1. Healthz & Web Admin HTML
        c, h = _http("GET", f"{self.base}/healthz")
        self.assertEqual(c, 200)
        self.assertEqual(h["runtime"], "cloudflare-workers")

        req = urllib.request.Request(f"{self.base}/", headers={"User-Agent": "FamilyQuotaGuard/1.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("Family Quota Guard", r.read().decode("utf-8"))

        # 2. Auth guards
        c, _ = _http("GET", f"{self.base}/api/v1/admin/overview")
        self.assertEqual(c, 401)
        c, _ = _http("GET", f"{self.base}/api/v1/client/status")
        self.assertEqual(c, 401)

        # 3. Bootstrap admin account
        c, boot = _http(
            "POST",
            f"{self.base}/api/v1/admin/bootstrap",
            {},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertTrue(boot["created"])
        adm_acct_tok = boot["adminAccountToken"]

        # 4. Create family member (default 50% Ultra 5x, hard_block)
        c, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "Sister"},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 201)
        sis_tok = created["accountToken"]
        self.assertEqual(created["account"]["gemini5hPct"], 50.0)
        self.assertEqual(created["account"]["enforcementMode"], "hard_block")

        # 5. Client check with 50.0 Gemini units -> block (>48.0u)
        ev = {
            "event_id": "cf_ev_1",
            "conv_id": "c1",
            "ts": time.time() - 10,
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
            {"events": [ev], "modelName": "gemini-4-neon", "hostname": "PC-SIS", "deviceId": "dev_sis_1"},
            headers={"X-Account-Token": sis_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(chk["decision"]["action"], "block")

        # Idempotent duplicate & second device on same account
        c, chk2 = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [ev], "modelName": "gemini-4-neon", "hostname": "PC-SIS-2", "deviceId": "dev_sis_2"},
            headers={"X-Account-Token": sis_tok},
        )
        self.assertEqual(chk2["account"]["gemini"]["session5h"]["usedUnits"], 50.0)
        self.assertEqual(chk2["account"]["deviceCount"], 2)

        # Admin account independent at 0.0 units, familyUsedUnits == 50.0
        c, adm_chk = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [], "modelName": "gemini-4-neon"},
            headers={"X-Account-Token": adm_acct_tok},
        )
        self.assertEqual(c, 200)
        self.assertEqual(adm_chk["decision"]["action"], "allow")
        self.assertEqual(adm_chk["account"]["gemini"]["session5h"]["usedUnits"], 0.0)
        self.assertEqual(adm_chk["account"]["gemini"]["session5h"]["familyUsedUnits"], 50.0)

        # Disable dev_sis_2 -> blocks dev_sis_2 specifically
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/accounts/{created['account']['id']}/devices/dev_sis_2",
            {"enabled": False},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        c, d2_chk = _http(
            "POST",
            f"{self.base}/api/v1/client/check",
            {"events": [], "modelName": "gemini-4-neon", "deviceId": "dev_sis_2"},
            headers={"X-Account-Token": sis_tok},
        )
        self.assertEqual(d2_chk["decision"]["thresholdBucket"], "device_disabled")

        # 6. Calibrate manual + usageText (40% used = 50.0u -> limit5h = 125.0u)
        c, cal = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {"bucket": "gemini", "remaining5hPct": 60.0},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(cal["subscription"]["gemini"]["limit5h"], 125.0)

        c, cal_txt = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {"usageText": "Gemini: 60% remaining (resets in 3h 30m)", "parseOnly": True},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        self.assertEqual(cal_txt["parsed"]["gemini"]["rem5hPct"], 60.0)
        self.assertEqual(cal_txt["parsed"]["gemini"]["reset5hSec"], 3 * 3600 + 30 * 60)

        # 7. Admin PIN auth
        c, _ = _http(
            "PATCH",
            f"{self.base}/api/v1/admin/subscription",
            {"newAdminPin": "7788"},
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        c, _ = _http("POST", f"{self.base}/api/v1/admin/verify", {}, headers={"X-Admin-Token": "7788"})
        self.assertEqual(c, 200)

        # 8. Real plugin hooks talking to local Cloudflare Worker
        pdata = Path(self.tmp.name) / "pdata"
        pdata.mkdir(parents=True)
        (pdata / "client-config.json").write_text(
            json.dumps({"serverUrl": self.base, "accountToken": sis_tok, "offlineBehavior": "use_cache"}),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["HOME"] = str(self.tmp.name)
        env["USERPROFILE"] = str(self.tmp.name)
        env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["PLUGIN_DATA"] = str(pdata)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
        env["FQG_DISABLE_LS"] = "1"

        # Sister has 50.0 / 62.5 = 80% -> warn!
        p_warn = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "quota_hook.py"), "pre_invocation"],
            input=json.dumps({"conversationId": "conv-cf-1", "modelName": "gemini-4-neon"}),
            text=True,
            capture_output=True,
            env=env,
            encoding="utf-8",
        )
        self.assertEqual(p_warn.returncode, 0)
        out_warn = json.loads(p_warn.stdout)
        self.assertIn("injectSteps", out_warn)
        self.assertNotIn("terminationBehavior", out_warn)

        # 9. LS auto-calibration + 5h/7d planPct + MCP resetCalibration
        reset_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 4 * 3600))
        c, cal_ls = _http(
            "POST",
            f"{self.base}/api/v1/admin/calibrate",
            {
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"remainingFraction": 0.60, "resetTime": reset_iso}},
                }
            },
            headers={"X-Admin-Token": self.admin_token},
        )
        self.assertEqual(c, 200)
        sis_ov = next(a for a in cal_ls["overview"]["accounts"] if a["id"] == created["account"]["id"])
        self.assertEqual(sis_ov["gemini"]["session5h"]["quotaSource"], "google_ls")
        self.assertEqual(sis_ov["gemini"]["session5h"]["planPct"], 40.0)
        self.assertGreater(sis_ov["gemini"]["weekly7d"]["planPct"], 0.0)

        (pdata / "client-config.json").write_text(
            json.dumps({"serverUrl": self.base, "accountToken": sis_tok, "adminToken": self.admin_token}),
            encoding="utf-8",
        )
        req_line = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "calibrate_quota", "arguments": {"resetCalibration": True}},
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
        mcp_res = json.loads(pmcp.stdout.strip())
        self.assertTrue(mcp_res["result"]["structuredContent"]["ok"])
        self.assertEqual(mcp_res["result"]["structuredContent"]["subscription"]["gemini"]["limit5h"], 96.0)


if __name__ == "__main__":
    unittest.main()
