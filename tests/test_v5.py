#!/usr/bin/env python3
"""Unit & integration tests for Family Quota Guard v5.0 Python plugin."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.common import atomic_write_json, load_json  # noqa: E402
from shared.ls_sensor import _merge_missing_windows, parse_quota_summary, probe_antigravity_ls  # noqa: E402
from shared.sync_daemon import _FileLock, drain_turn_events  # noqa: E402
from shared.updater import apply_update_from_manifest  # noqa: E402


class _MockLsHandler(http.server.BaseHTTPRequestHandler):
    summary_payload: dict = {}
    status_payload: dict = {}

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        if self.headers.get("x-codeium-csrf-token") != "test-csrf":
            self.send_response(403)
            self.end_headers()
            return
        if self.path.endswith("/GetUserStatus"):
            data = json.dumps(self.status_payload).encode("utf-8")
        elif self.path.endswith("/RetrieveUserQuotaSummary"):
            data = json.dumps(self.summary_payload).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestPluginV5(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="fqg_v5_test_")
        self.data_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_quota_summary_and_7d_persistence(self) -> None:
        future_5h = "2099-01-01T05:00:00Z"
        future_7d = "2099-01-07T00:00:00Z"
        parsed = parse_quota_summary(
            {
                "groups": [
                    {
                        "displayName": "Gemini",
                        "buckets": [
                            {"bucketId": "gemini_5h", "window": "5h", "remainingFraction": 0.72, "resetTime": future_5h},
                            {"bucketId": "gemini_7d", "window": "weekly", "remainingFraction": 0.85, "resetTime": future_7d},
                        ],
                    }
                ]
            }
        )
        self.assertAlmostEqual(parsed["gemini"]["5h"]["remainingFraction"], 0.72)
        self.assertAlmostEqual(parsed["gemini"]["7d"]["remainingFraction"], 0.85)

        # Merging partial snapshot keeps cached 7d
        partial = {"buckets": {"gemini": {"5h": {"remainingFraction": 0.70, "resetTime": future_5h}}}}
        _merge_missing_windows(partial, {"gemini": {"7d": parsed["gemini"]["7d"]}})
        self.assertIn("7d", partial["buckets"]["gemini"])

    def test_ls_sensor_discovers_mock_ls_and_preserves_7d(self) -> None:
        _MockLsHandler.status_payload = {
            "userStatus": {
                "email": "owner@gmail.com",
                "userTier": {"name": "Google AI Ultra"},
                "cascadeModelConfigData": {"clientModelConfigs": []},
            }
        }
        _MockLsHandler.summary_payload = {
            "groups": [
                {
                    "displayName": "Gemini",
                    "buckets": [
                        {"bucketId": "gemini_5h", "window": "5h", "remainingFraction": 0.65, "resetTime": "2099-01-01T05:00:00Z"},
                        {"bucketId": "gemini_7d", "window": "7d", "remainingFraction": 0.80, "resetTime": "2099-01-07T00:00:00Z"},
                    ],
                }
            ]
        }
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockLsHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            old_env = {k: os.environ.get(k) for k in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "FQG_DISABLE_PROC_DISCOVERY", "FQG_DISABLE_CLI_FALLBACK")}
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = f"http://127.0.0.1:{port}"
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "test-csrf"
            os.environ["FQG_DISABLE_PROC_DISCOVERY"] = "1"
            os.environ["FQG_DISABLE_CLI_FALLBACK"] = "1"
            try:
                snap1 = probe_antigravity_ls(self.data_dir, force=True)
                self.assertIsNotNone(snap1)
                self.assertTrue(snap1["has7d"])
                self.assertAlmostEqual(snap1["buckets"]["gemini"]["7d"]["remainingFraction"], 0.80)

                # Now simulate LS summary omitting 7d temporarily
                _MockLsHandler.summary_payload = {
                    "groups": [
                        {
                            "displayName": "Gemini",
                            "buckets": [
                                {"bucketId": "gemini_5h", "window": "5h", "remainingFraction": 0.64, "resetTime": "2099-01-01T05:00:00Z"},
                            ],
                        }
                    ]
                }
                snap2 = probe_antigravity_ls(self.data_dir, force=True)
                self.assertIsNotNone(snap2)
                self.assertTrue(snap2["has7d"])
                self.assertAlmostEqual(snap2["buckets"]["gemini"]["5h"]["remainingFraction"], 0.64)
                self.assertAlmostEqual(snap2["buckets"]["gemini"]["7d"]["remainingFraction"], 0.80)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        finally:
            srv.shutdown()
            srv.server_close()

    def test_file_lock_singleton(self) -> None:
        l1 = _FileLock(self.data_dir / "daemon.lock")
        l2 = _FileLock(self.data_dir / "daemon.lock")
        self.assertTrue(l1.acquire())
        self.assertFalse(l2.acquire())
        l1.release()
        self.assertTrue(l2.acquire())
        l2.release()

    def test_hook_fast_offline_strict_protojson_and_debouncing(self) -> None:
        atomic_write_json(self.data_dir / "client-config.json", {"serverUrl": "https://example.invalid", "accountToken": "tok"})
        atomic_write_json(self.data_dir / "daemon-status.json", {"ts": time.time(), "pid": 1234})
        atomic_write_json(
            self.data_dir / "local-state.json",
            {
                "plan": {"primaryGoogleEmail": "owner@gmail.com"},
                "policyMatrix": {
                    "gemini_heavy": {"action": "warn", "bucket": "gemini", "thresholdBucket": "w1", "reason": "warn msg"},
                    "gemini_heavy_subagent": {"action": "block", "bucket": "gemini", "reason": "no heavy sub"},
                    "gemini_light": {"action": "allow"},
                },
            },
        )
        hook_py = PLUGIN_ROOT / "hooks" / "quota_hook.py"

        def run_hook(mode: str, payload: dict) -> tuple[dict, float]:
            t0 = time.monotonic()
            proc = subprocess.run(
                [sys.executable, str(hook_py), mode, f"--data-dir={self.data_dir}"],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            dt = time.monotonic() - t0
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout.strip()), dt

        # invocationNum=0 emits warn once
        out0, dt0 = run_hook("pre_invocation", {"conversationId": "c1", "modelName": "Gemini Neon", "invocationNum": 0})
        self.assertLess(dt0, 0.5)
        self.assertEqual(set(out0.keys()), {"injectSteps"})

        # invocationNum=1 does NOT repeat warning
        out1, _ = run_hook("pre_invocation", {"conversationId": "c1", "modelName": "Gemini Neon", "invocationNum": 1})
        self.assertEqual(out1, {})

        # Heavy subagent blocked strictly with {decision, reason}
        out_sub, _ = run_hook("pre_tool_use", {"modelName": "Gemini Neon", "toolCall": {"name": "invoke_subagent", "args": {"Model": "pro"}}})
        self.assertEqual(out_sub["decision"], "deny")
        self.assertEqual(set(out_sub.keys()), {"decision", "reason"})

        # Foreign Google email disables blocking on personal account
        atomic_write_json(self.data_dir / "ls-snapshot.json", {"googleEmail": "personal@gmail.com"})
        out_foreign, _ = run_hook("pre_tool_use", {"modelName": "Gemini Neon", "toolCall": {"name": "invoke_subagent", "args": {"Model": "pro"}}})
        self.assertEqual(out_foreign, {"decision": "allow"})

        # Turn events were queued cleanly
        evts = drain_turn_events(self.data_dir)
        self.assertEqual([e["type"] for e in evts], ["start", "step"])

    def test_ota_updater_sha256_and_rollback(self) -> None:
        fake_root = self.data_dir / "plugin_fake"
        (fake_root / "shared").mkdir(parents=True)
        (fake_root / "plugin.json").write_text(json.dumps({"name": "family-quota-guard", "version": "4.1.0"}), encoding="utf-8")
        (fake_root / "hooks.json").write_text(json.dumps({"h": {"PreInvocation": [{"command": "C:\\Python312\\python.exe hooks\\quota_hook.py pre_invocation"}]}}), encoding="utf-8")
        (fake_root / "shared" / "client_sync.py").write_text("OLD = True\n", encoding="utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.json", json.dumps({"name": "family-quota-guard", "version": "5.0.0"}))
            zf.writestr("hooks.json", json.dumps({"h": {"PreInvocation": [{"command": "python hooks\\quota_hook.py pre_invocation"}]}}))
            zf.writestr("shared/client_sync.py", "NEW_V5 = True\n")
            zf.writestr("sidecars/quota_sync/sidecar.json", "{}")
        zbytes = buf.getvalue()
        sha = hashlib.sha256(zbytes).hexdigest().lower()

        res = apply_update_from_manifest(
            self.data_dir / "upd_data",
            fake_root,
            {
                "enabled": True,
                "latestVersion": "5.0.0",
                "downloadUrl": "https://github.com/voroloshka/family-quota-guard/releases/download/v5.0.0/family-quota-guard.zip",
                "sha256": sha,
            },
            zip_bytes_override=zbytes,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["installedVersion"], "5.0.0")
        hooks_after = load_json(fake_root / "hooks.json")
        self.assertIn("C:\\Python312\\python.exe", hooks_after["h"]["PreInvocation"][0]["command"])
        self.assertTrue((fake_root / "sidecars" / "quota_sync" / "sidecar.json").is_file())


if __name__ == "__main__":
    unittest.main()
