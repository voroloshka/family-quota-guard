#!/usr/bin/env python3
"""Family Quota Guard v5.0 — quiet local singleton background sync service.

Zero Agy AI/token usage: reads local Antigravity Language Server status on
127.0.0.1 and keeps `local-state.json` synced in real time via WebSocket
(with automatic HTTPS POST fallback if an ISP blocks WebSockets).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.common import (  # noqa: E402
    DEFAULT_SERVER_URL,
    PLUGIN_VERSION,
    atomic_write_json,
    detached_popen_kwargs,
    get_or_create_device_info,
    http_req,
    load_client_config,
    load_json,
    resolve_data_dir,
    utc_iso,
)
from shared.ls_sensor import probe_antigravity_ls  # noqa: E402
from shared.ws_client import StdlibWebSocket, WebSocketError  # noqa: E402

IDLE_LS_INTERVAL_SEC = 20.0
ACTIVE_LS_INTERVAL_SEC = 3.0
SETTLE_WINDOW_SEC = 45.0
HEARTBEAT_SEC = 60.0
WS_RETRY_BACKOFF_BASE = 10.0
WS_RETRY_BACKOFF_MAX = 60.0


class _FileLock:
    """Cross-platform non-blocking OS singleton lock (msvcrt / fcntl)."""

    def __init__(self, path: Path):
        self.path = path
        self._fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fh = open(self.path, "a+b")
        except OSError:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.tell() == 0:
                    fh.write(b"1")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
            return True
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def poke_daemon(data_dir: Path) -> None:
    """Wake running local sync daemon in <0.5ms over UDP loopback."""
    info = load_json(data_dir / "daemon-wake.json", None)
    if not isinstance(info, dict):
        return
    try:
        port = int(info.get("port") or 0)
        if port <= 0:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(b"W", ("127.0.0.1", port))
        finally:
            s.close()
    except OSError:
        pass


def append_turn_event(data_dir: Path, evt: dict[str, Any]) -> None:
    path = data_dir / "turn-events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(evt, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    poke_daemon(data_dir)


def drain_turn_events(data_dir: Path) -> list[dict[str, Any]]:
    src = data_dir / "turn-events.jsonl"
    if not src.is_file():
        return []
    drain = data_dir / f".turn-events.{os.getpid()}.{int(time.time() * 1000)}.drain"
    try:
        os.replace(src, drain)
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    try:
        for ln in drain.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    events.append(obj)
            except Exception:
                continue
    finally:
        try:
            drain.unlink(missing_ok=True)
        except OSError:
            pass
    return events


def _ls_signature(ls_snap: dict[str, Any] | None) -> str:
    if not isinstance(ls_snap, dict):
        return ""
    parts: list[str] = [str(ls_snap.get("googleEmail") or "").lower()]
    buckets = ls_snap.get("buckets")
    if isinstance(buckets, dict):
        for bk in ("gemini", "claudeGpt"):
            bv = buckets.get(bk)
            if not isinstance(bv, dict):
                continue
            for wk in ("5h", "7d"):
                wv = bv.get(wk)
                if not isinstance(wv, dict):
                    continue
                rf = wv.get("remainingFraction")
                rt = wv.get("resetTime") or ""
                parts.append(f"{bk}_{wk}:{round(float(rf), 4) if rf is not None else 'n'}:{rt}")
    return "|".join(parts)


def _ws_url_for(server_url: str, token: str, device_id: str) -> str:
    parsed = urllib.parse.urlparse(server_url.rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    netloc = parsed.netloc
    q = urllib.parse.urlencode({"role": "client", "token": token, "deviceId": device_id})
    return f"{scheme}://{netloc}/api/v5/ws?{q}"


def _persist_server_state(data_dir: Path, payload: dict[str, Any], cfg: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or not payload.get("account"):
        return
    clean = {k: v for k, v in payload.items() if k not in ("type", "reqId")}
    clean["savedAt"] = time.time()
    clean["savedAtIso"] = utc_iso()
    atomic_write_json(data_dir / "local-state.json", clean)

    pu = payload.get("pluginUpdate")
    if isinstance(pu, dict) and pu.get("enabled"):
        try:
            from shared.updater import get_update_status, save_pending_update, spawn_background_update

            save_pending_update(data_dir, pu)
            if cfg.get("autoUpdate") is not False:
                st = get_update_status(data_dir, PLUGIN_ROOT)
                if st.get("updateAvailable"):
                    spawn_background_update(data_dir, PLUGIN_ROOT)
        except Exception:
            pass


class SyncDaemon:
    def __init__(self, data_dir: Path, stop_event: threading.Event | None = None, *, standalone: bool = False):
        self.data_dir = data_dir
        self.stop_event = stop_event or threading.Event()
        self._standalone = standalone
        self._lock = _FileLock(data_dir / "daemon.lock")
        self._wake_sock: socket.socket | None = None
        self._ws: StdlibWebSocket | None = None
        self._ws_next_try_ts = 0.0
        self._ws_backoff = WS_RETRY_BACKOFF_BASE
        self._last_ls_probe_ts = 0.0
        self._last_ls_alive_ts = time.time()
        self._last_ls_sig = ""
        self._last_sync_ts = 0.0
        self._last_status_write_ts = 0.0
        self._active_until_ts = 0.0
        self._last_ls_snap: dict[str, Any] | None = None
        self._last_error = ""
        self._transport = "starting"

    def _setup_wake_socket(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        s.setblocking(False)
        port = s.getsockname()[1]
        self._wake_sock = s
        atomic_write_json(
            self.data_dir / "daemon-wake.json",
            {"port": port, "pid": os.getpid(), "updatedAt": time.time()},
        )

    def _drain_wake(self) -> bool:
        if not self._wake_sock:
            return False
        woke = False
        while True:
            try:
                data, _ = self._wake_sock.recvfrom(256)
                if data:
                    woke = True
            except BlockingIOError:
                break
            except OSError:
                break
        return woke

    def _write_status(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_status_write_ts) < 5.0:
            return
        self._last_status_write_ts = now
        atomic_write_json(
            self.data_dir / "daemon-status.json",
            {
                "pid": os.getpid(),
                "version": PLUGIN_VERSION,
                "ts": now,
                "updatedAt": utc_iso(now),
                "transport": self._transport,
                "wsConnected": bool(self._ws and self._ws.connected),
                "lsConnected": bool(self._last_ls_snap),
                "lastSyncTs": self._last_sync_ts,
                "lastError": self._last_error,
                "settling": now < self._active_until_ts,
            },
        )

    def _ensure_ws(self, server_url: str, token: str, device_id: str) -> bool:
        if self._ws and self._ws.connected:
            return True
        now = time.time()
        if now < self._ws_next_try_ts:
            return False
        ws_url = _ws_url_for(server_url, token, device_id)
        client = StdlibWebSocket(ws_url, timeout=8.0)
        try:
            client.connect()
            self._ws = client
            self._transport = "ws"
            self._ws_backoff = WS_RETRY_BACKOFF_BASE
            self._last_error = ""
            self._write_status(force=True)
            return True
        except Exception as exc:
            self._last_error = f"ws: {str(exc)[:120]}"
            self._ws = None
            self._ws_next_try_ts = now + self._ws_backoff
            self._ws_backoff = min(WS_RETRY_BACKOFF_MAX, self._ws_backoff * 1.8)
            self._transport = "http"
            return False

    def _pump_ws_incoming(self, cfg: dict[str, Any]) -> None:
        ws = self._ws
        if not ws or not ws.connected:
            return
        for _ in range(8):
            try:
                raw = ws.recv_text(timeout=0.35)
            except WebSocketError as exc:
                self._last_error = f"ws_recv: {str(exc)[:120]}"
                self._ws = None
                self._ws_next_try_ts = time.time() + 5.0
                self._transport = "http"
                self._write_status(force=True)
                return
            if raw is None:
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "state":
                _persist_server_state(self.data_dir, msg, cfg)
            elif mtype == "ack" and isinstance(msg.get("state"), dict):
                _persist_server_state(self.data_dir, msg["state"], cfg)
            elif mtype == "auth_error":
                self._last_error = "Сессия недействительна — войдите снова"
                ws.close()
                self._ws = None
                self._write_status(force=True)
                return

    def _send_sync(
        self,
        server_url: str,
        token: str,
        dev: dict[str, str],
        cfg: dict[str, Any],
        events: list[dict[str, Any]],
        ls_snap: dict[str, Any] | None,
        *,
        force_calibrate: bool = False,
    ) -> bool:
        body: dict[str, Any] = {
            "type": "sync",
            "deviceId": dev["deviceId"],
            "deviceName": dev["deviceName"],
            "hostname": dev["hostname"],
            "platform": dev["platform"],
            "pluginVersion": PLUGIN_VERSION,
        }
        if events:
            body["turnEvents"] = events
            last_model = str(events[-1].get("modelName") or "")
            if last_model:
                body["modelName"] = last_model
        if ls_snap:
            body["lsSnapshot"] = ls_snap
        if force_calibrate:
            body["forceCalibrate"] = True

        # Try WebSocket first
        if self._ensure_ws(server_url, token, dev["deviceId"]) and self._ws:
            try:
                self._ws.send_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
                self._last_sync_ts = time.time()
                self._transport = "ws"
                self._last_error = ""
                return True
            except WebSocketError as exc:
                self._last_error = f"ws_send: {str(exc)[:120]}"
                self._ws = None
                self._ws_next_try_ts = time.time() + 10.0

        # Fallback: HTTPS POST /api/v5/client/sync
        code, resp = http_req(
            "POST",
            f"{server_url.rstrip('/')}/api/v5/client/sync",
            body,
            headers={"X-Account-Token": token},
            timeout=6.0,
        )
        if code == 200 and resp.get("ok"):
            self._last_sync_ts = time.time()
            self._transport = "http"
            self._last_error = ""
            _persist_server_state(self.data_dir, resp, cfg)
            return True
        self._last_error = str(resp.get("error") or (f"HTTP {code}" if code else "offline"))[:140]
        return False

    def run_forever(self) -> bool:
        if not self._lock.acquire():
            return False
        try:
            self._setup_wake_socket()
            self._write_status(force=True)
            while not self.stop_event.is_set():
                now = time.time()
                woke = self._drain_wake()
                cfg = load_client_config(self.data_dir)
                server_url = str(cfg.get("serverUrl") or DEFAULT_SERVER_URL).strip().rstrip("/")
                token = str(cfg.get("accountToken") or "").strip()
                dev = get_or_create_device_info(self.data_dir, cfg)

                force_flag = self.data_dir / "force-sync.flag"
                force_cal = False
                if force_flag.is_file():
                    force_cal = True
                    try:
                        force_flag.unlink(missing_ok=True)
                    except OSError:
                        pass

                events = drain_turn_events(self.data_dir)
                if events:
                    self._active_until_ts = max(self._active_until_ts, now + SETTLE_WINDOW_SEC)

                ls_interval = ACTIVE_LS_INTERVAL_SEC if now < self._active_until_ts else IDLE_LS_INTERVAL_SEC
                need_ls = force_cal or woke or (now - self._last_ls_probe_ts) >= ls_interval
                ls_changed = False
                if need_ls:
                    snap = probe_antigravity_ls(
                        self.data_dir,
                        force=force_cal,
                        max_age_sec=1.0 if (force_cal or now < self._active_until_ts) else 8.0,
                        allow_cli_weekly=True,
                    )
                    self._last_ls_probe_ts = now
                    if snap:
                        self._last_ls_snap = snap
                        self._last_ls_alive_ts = now
                        sig = _ls_signature(snap)
                        if sig != self._last_ls_sig:
                            self._last_ls_sig = sig
                            ls_changed = True
                    else:
                        self._last_ls_snap = None
                        self._last_ls_sig = ""

                if self._standalone and (now - self._last_ls_alive_ts) > 600.0 and not events:
                    break

                if token and server_url:
                    self._ensure_ws(server_url, token, dev["deviceId"])
                    need_send = bool(
                        force_cal
                        or events
                        or ls_changed
                        or (now - self._last_sync_ts) >= HEARTBEAT_SEC
                    )
                    if need_send:
                        self._send_sync(
                            server_url,
                            token,
                            dev,
                            cfg,
                            events,
                            self._last_ls_snap,
                            force_calibrate=force_cal,
                        )
                    self._pump_ws_incoming(cfg)
                else:
                    if self._ws:
                        self._ws.close()
                        self._ws = None
                    self._transport = "unconfigured"
                    time.sleep(1.0)

                self._write_status()
                if not (self._ws and self._ws.connected):
                    self.stop_event.wait(0.8)
            return True
        finally:
            if self._ws:
                self._ws.close()
            if self._wake_sock:
                try:
                    self._wake_sock.close()
                except OSError:
                    pass
            self._lock.release()


def start_daemon_thread(data_dir: Path) -> threading.Thread:
    daemon = SyncDaemon(data_dir)
    t = threading.Thread(target=daemon.run_forever, name="fqg-sync-daemon", daemon=True)
    t.start()
    return t


def ensure_daemon_running(data_dir: Path, plugin_root: Path | None = None) -> bool:
    """Ensure a background sync daemon is alive; spawn detached if stale (>45s)."""
    st = load_json(data_dir / "daemon-status.json", {})
    if isinstance(st, dict) and (time.time() - float(st.get("ts") or 0.0)) < 45.0:
        return True
    root = plugin_root or PLUGIN_ROOT
    script = root / "shared" / "sync_daemon.py"
    if not script.is_file():
        return False
    try:
        subprocess.Popen(
            [sys.executable, str(script), f"--data-dir={data_dir}", "--detached"],
            **detached_popen_kwargs(),
        )
        return True
    except Exception:
        return False


def main() -> None:
    data_dir = resolve_data_dir(sys.argv)
    standalone = "--detached" in sys.argv[1:]
    SyncDaemon(data_dir, standalone=standalone).run_forever()


if __name__ == "__main__":
    main()
