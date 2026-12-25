#!/usr/bin/env python3
"""End-to-end integration test against live or local Wrangler FamilyQuotaHub v5.0."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugin"))
from shared.ws_client import StdlibWebSocket  # noqa: E402


def req(base: str, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    hdrs = {"Content-Type": "application/json", "User-Agent": "FQG-E2E/5.0"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(f"{base.rstrip('/')}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


def run_e2e(base_url: str, admin_token: str) -> None:
    print(f"[*] E2E testing {base_url}")
    code, h = req(base_url, "GET", "/api/v5/health")
    assert code == 200 and h.get("ok") and h.get("engine") == "durable-object-sqlite", (code, h)
    print(f"  [ok] health: v{h['version']}, engine={h['engine']}, migratedV4={h.get('migratedV4')}")

    adm_hdr = {"X-Admin-Token": admin_token}
    # 1. Create temp admin if empty, or test member account
    code, created = req(
        base_url,
        "POST",
        "/api/v5/admin/accounts",
        {"displayName": "E2E User", "login": "e2e_test_user", "gemini5hPct": 50, "gemini7dPct": 50, "claude5hPct": 50, "claude7dPct": 50},
        headers=adm_hdr,
    )
    assert code in (200, 201) and created.get("ok"), (code, created)
    acc = created["account"]
    invite_code = acc["inviteCode"]
    acc_id = acc["id"]
    print(f"  [ok] created account {acc_id} with inviteCode={invite_code}")

    try:
        # 2. Login via invite code
        code, login_res = req(base_url, "POST", "/api/v5/auth/login", {"inviteCode": invite_code})
        assert code == 200 and login_res.get("ok") and login_res.get("sessionToken"), (code, login_res)
        ses_tok = login_res["sessionToken"]
        print("  [ok] invite code login")

        # 3. Connect StdlibWebSocket as client and admin
        parsed = urllib.parse.urlparse(base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_client = StdlibWebSocket(f"{ws_scheme}://{parsed.netloc}/api/v5/ws?role=client&token={urllib.parse.quote(ses_tok)}&deviceId=e2e-pc")
        ws_client.connect()
        first_msg = json.loads(ws_client.recv_text(timeout=5.0) or "{}")
        assert first_msg.get("type") == "state", first_msg
        print("  [ok] WebSocket client connected & received initial state")

        # 4. Push LS snapshot over WebSocket -> expect ack with updated pool mirror
        ws_client.send_text(
            json.dumps(
                {
                    "type": "sync",
                    "deviceId": "e2e-pc",
                    "deviceName": "E2E-PC",
                    "turnEvents": [{"type": "start", "modelName": "Gemini Neon"}],
                    "lsSnapshot": {
                        "googleEmail": "",
                        "buckets": {
                            "gemini": {
                                "5h": {"remainingFraction": 0.80, "resetTime": "2099-01-01T05:00:00Z", "source": "ls_summary"}
                            }
                        },
                    },
                }
            )
        )
        got_ack = False
        for _ in range(4):
            raw = ws_client.recv_text(timeout=3.0)
            if not raw:
                break
            m = json.loads(raw)
            if m.get("type") == "ack":
                got_ack = True
                break
        assert got_ack, "Expected WS ack"
        ws_client.close()
        print("  [ok] WebSocket sync + ack")

        # 5. Legacy v4.1 compat shim works
        code, leg = req(base_url, "POST", "/api/v1/client/sync", {"modelName": "Gemini Helium", "deviceId": "e2e-legacy"}, headers={"X-Account-Token": ses_tok})
        assert code == 200 and leg.get("ok") and "gemini" in leg.get("account", {}), (code, leg)
        print("  [ok] legacy /api/v1/client/sync compatibility shim")

        # 6. Manual distribution of unattributed %
        code, ov = req(base_url, "GET", "/api/v5/admin/overview", headers=adm_hdr)
        unattr = ov["pools"]["gemini_5h"]["unattributedPct"]
        if unattr > 0:
            code, dist = req(
                base_url,
                "POST",
                "/api/v5/admin/distribute",
                {"poolKey": "gemini_5h", "mode": "to_account", "targetAccountId": acc_id, "amountPct": min(1.0, unattr)},
                headers=adm_hdr,
            )
            assert code == 200 and dist.get("ok"), (code, dist)
            print(f"  [ok] manual distribute: {dist['result']}")
    finally:
        req(base_url, "DELETE", f"/api/v5/admin/accounts/{acc_id}", headers=adm_hdr)
        print("  [ok] cleaned up e2e_test_user")


if __name__ == "__main__":
    base = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("FQG_E2E_URL", "http://127.0.0.1:8787")
    tok = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("FQG_ADMIN_TOKEN", "dev_admin_token")
    run_e2e(base, tok)
