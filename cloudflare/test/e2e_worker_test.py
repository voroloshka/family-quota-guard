#!/usr/bin/env python3
"""End-to-end test against real local Cloudflare Worker (wrangler dev --local + D1) and Python VM jump."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CF_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CF_DIR.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.shared.client_sync import load_client_config, sync_with_server  # noqa: E402
from server.server import create_server  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(method: str, url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": "FamilyQuotaGuard/4.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw else {})


class TestCloudflareWorkerV4E2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.persist_dir = Path(self.tmp.name) / "d1_persist"
        self.persist_dir.mkdir(parents=True)
        self.admin_token = "fqg_adm_e2e_v4_secret"
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"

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

        deadline = time.time() + 30.0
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
            out = ""
            if self.proc.poll() is not None and self.proc.stdout:
                out = self.proc.stdout.read()
            raise TimeoutError(f"wrangler dev --local did not become ready within 30s\n{out}")

    def tearDown(self) -> None:
        if getattr(self, "proc", None) is not None and self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], capture_output=True)
            else:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
            time.sleep(0.3)
        self.tmp.cleanup()

    def test_worker_v4_auth_quota_and_vm_jump_e2e(self) -> None:
        # 1. Health endpoints (zero D1 reads) & Web Admin HTML
        for ep in ("/healthz", "/api/v1/health"):
            c, h = _http("GET", f"{self.base}{ep}")
            self.assertEqual(c, 200)
            self.assertEqual(h["runtime"], "cloudflare-workers")
            self.assertEqual(h["version"], "4.0.0")

        req = urllib.request.Request(f"{self.base}/", headers={"User-Agent": "FamilyQuotaGuard/4.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("Family Quota Guard", r.read().decode("utf-8"))

        # 2. First-time setup (login + password) & login parity
        c, st = _http("GET", f"{self.base}/api/v1/auth/status")
        self.assertEqual(c, 200)
        self.assertTrue(st["needsAdminSetup"])

        c, setup = _http(
            "POST",
            f"{self.base}/api/v1/auth/setup",
            {"login": "admin", "password": "CfAdminPassword1!", "setupToken": self.admin_token},
        )
        self.assertEqual(c, 200, setup)
        adm_tok = setup["sessionToken"]

        c, adm_login = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "admin", "password": "CfAdminPassword1!"})
        self.assertEqual(c, 200)
        self.assertEqual(adm_login["sessionToken"], adm_tok)

        # Create dellsin with login + password
        c, created = _http(
            "POST",
            f"{self.base}/api/v1/admin/accounts",
            {"displayName": "DELLSIN", "login": "dellsin", "password": "CfDellsinPassword1!", "gemini5hPct": 50.0, "gemini7dPct": 50.0},
            headers={"X-Admin-Token": adm_tok},
        )
        self.assertEqual(c, 201, created)
        dell_id = created["account"]["id"]

        c, d_login = _http("POST", f"{self.base}/api/v1/auth/login", {"login": "dellsin", "password": "CfDellsinPassword1!"})
        self.assertEqual(c, 200)
        dell_tok = d_login["sessionToken"]

        # 3. Direct Google 4-window sync & delta attribution
        now_ts = time.time()
        r5 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts + 4 * 3600))
        r7 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts + 5 * 86400))

        # Baseline 10% used (0.90 rem)
        c, _ = _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "cf_adm_1",
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"5h": {"remainingFraction": 0.90, "resetTime": r5}, "7d": {"remainingFraction": 0.85, "resetTime": r7}}},
                },
            },
            headers={"X-Account-Token": adm_tok},
        )
        self.assertEqual(c, 200)

        # dellsin spends 14% 5h + 4% 7d
        c, sres = _http(
            "POST",
            f"{self.base}/api/v1/client/sync",
            {
                "deviceId": "cf_dell_1",
                "hostname": "PC-DELLSIN",
                "modelName": "gemini-4-neon",
                "isTurnSync": True,
                "clientDeltas": {"gemini": {"5h": 14.0, "7d": 4.0}},
                "clientPreTs": now_ts,
                "lsSnapshot": {
                    "googleEmail": "owner@gmail.com",
                    "buckets": {"gemini": {"5h": {"remainingFraction": 0.76, "resetTime": r5}, "7d": {"remainingFraction": 0.81, "resetTime": r7}}},
                },
            },
            headers={"X-Account-Token": dell_tok},
        )
        self.assertEqual(c, 200)
        self.assertAlmostEqual(sres["account"]["gemini"]["session5h"]["planPct"], 14.0, delta=0.2)
        self.assertAlmostEqual(sres["account"]["gemini"]["weekly7d"]["planPct"], 4.0, delta=0.2)

        # 4. Cloudflare Worker -> Python VM instant jump E2E!
        c, b_resp = _http("GET", f"{self.base}/api/v1/admin/state-bundle", headers={"X-Admin-Token": adm_tok})
        self.assertEqual(c, 200)
        bundle = b_resp["bundle"]
        self.assertEqual(bundle["version"], "4.0.0")

        vm_dir = Path(self.tmp.name) / "vm_data"
        vm_srv = create_server("127.0.0.1", 0, vm_dir)
        vm_url = f"http://127.0.0.1:{vm_srv.server_address[1]}"
        threading.Thread(target=vm_srv.serve_forever, daemon=True).start()
        try:
            # Import bundle into Python VM directly (matching install-linux.sh --import-from)
            imported = vm_srv.db.import_state_bundle(bundle, apply_cluster=False)
            self.assertEqual(imported, 2)

            # Verify identical PBKDF2 login & deterministic session tokens on Python VM!
            c, vm_adm_login = _http("POST", f"{vm_url}/api/v1/auth/login", {"login": "admin", "password": "CfAdminPassword1!"})
            self.assertEqual(c, 200, vm_adm_login)
            self.assertEqual(vm_adm_login["sessionToken"], adm_tok)

            c, vm_dell_login = _http("POST", f"{vm_url}/api/v1/auth/login", {"login": "dellsin", "password": "CfDellsinPassword1!"})
            self.assertEqual(c, 200, vm_dell_login)
            self.assertEqual(vm_dell_login["sessionToken"], dell_tok)
            self.assertAlmostEqual(vm_dell_login["account"]["gemini"]["session5h"]["planPct"], 14.0, delta=0.2)
            self.assertAlmostEqual(vm_dell_login["account"]["gemini"]["weekly7d"]["planPct"], 4.0, delta=0.2)

            # Also verify pull-from-server (Worker -> Python VM HTTP pull)
            vm_dir2 = Path(self.tmp.name) / "vm_data2"
            vm_srv2 = create_server("127.0.0.1", 0, vm_dir2)
            vm_url2 = f"http://127.0.0.1:{vm_srv2.server_address[1]}"
            threading.Thread(target=vm_srv2.serve_forever, daemon=True).start()
            try:
                _http("POST", f"{vm_url2}/api/v1/auth/setup", {"login": "tmp", "password": "TmpPassword1!"})
                _, tmp_l = _http("POST", f"{vm_url2}/api/v1/auth/login", {"login": "tmp", "password": "TmpPassword1!"})
                c, pr = _http(
                    "POST",
                    f"{vm_url2}/api/v1/admin/pull-from-server",
                    {"sourceServerUrl": self.base, "login": "admin", "password": "CfAdminPassword1!"},
                    headers={"X-Admin-Token": tmp_l["sessionToken"]},
                )
                self.assertEqual(c, 200, pr)
                self.assertEqual(pr["importedAccounts"], 2)
            finally:
                vm_srv2.shutdown()
                vm_srv2.server_close()
                vm_srv2.db.close()

            # Set redirectServerUrl on Cloudflare Worker -> client auto-switches to Python VM!
            c, _ = _http(
                "PATCH",
                f"{self.base}/api/v1/admin/cluster",
                {"redirectServerUrl": vm_url},
                headers={"X-Admin-Token": adm_tok},
            )
            self.assertEqual(c, 200)

            pdata = Path(self.tmp.name) / "pdata_cf_jump"
            pdata.mkdir(parents=True)
            (pdata / "client-config.json").write_text(
                json.dumps({"serverUrl": self.base, "login": "dellsin", "accountToken": dell_tok, "offlineBehavior": "use_cache"}),
                encoding="utf-8",
            )
            sync_out = sync_with_server(pdata, model_name="gemini-4-neon", timeout=5.0)
            self.assertTrue(sync_out.get("online"), sync_out)
            cfg_after = load_client_config(pdata)
            self.assertEqual(cfg_after["serverUrl"], vm_url)
            self.assertAlmostEqual(sync_out["account"]["gemini"]["session5h"]["planPct"], 14.0, delta=0.2)
            self.assertEqual(dell_id, sync_out["account"]["id"])
        finally:
            vm_srv.shutdown()
            vm_srv.server_close()
            vm_srv.db.close()


if __name__ == "__main__":
    unittest.main()
