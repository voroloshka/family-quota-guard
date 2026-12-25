#!/usr/bin/env python3
"""Safe remote plugin self-updater for Family Quota Guard (v4.1+).

Security & safety guarantees:
- Downloads ONLY from https://github.com/voroloshka/family-quota-guard/releases/
  (redirects allowed only to github.com / *.githubusercontent.com).
- Requires exact 64-hex SHA-256 verification before extracting anything.
- Rejects Zip-Slip / path traversal entries.
- Never touches user data_dir (client-config.json, device-id.json, caches).
- Preserves locally patched Python executable path in mcp_config.json and hooks.json.
- Creates a rollback backup and compiles updated .py files; rolls back on error.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

ALLOWED_DOWNLOAD_PREFIX = "https://github.com/voroloshka/family-quota-guard/releases/"
ALLOWED_REDIRECT_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FAILED_RETRY_COOLDOWN_SEC = 3600.0
MAX_ZIP_BYTES = 25 * 1024 * 1024  # 25 MB safety cap

# Managed top-level entries inside PLUGIN_ROOT that may be replaced by an update.
# mcp_config.json and hooks.json are handled specially to preserve local python paths.
MANAGED_ENTRIES = (
    "plugin.json",
    "README.md",
    "QUICKSTART_RU.md",
    "install-windows.ps1",
    "install-family-quota-guard.bat",
    "install-easy.bat",
    "assets",
    "rules",
    "skills",
    "shared",
    "hooks",
    "mcp",
    "scripts",
    "sidecars",
    "ui/dist/app.html",
)


def parse_semver(raw: str | None) -> tuple[int, int, int]:
    s = str(raw or "").strip().lstrip("vV")
    if not s:
        return (0, 0, 0)
    core = s.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    nums: list[int] = []
    for i in range(3):
        try:
            nums.append(int(parts[i]) if i < len(parts) else 0)
        except ValueError:
            nums.append(0)
    return (nums[0], nums[1], nums[2])


def is_newer_version(target: str | None, current: str | None) -> bool:
    return parse_semver(target) > parse_semver(current)


def read_plugin_version(plugin_root: Path) -> str:
    try:
        obj = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))
        if isinstance(obj, dict) and str(obj.get("version") or "").strip():
            return str(obj["version"]).strip().lstrip("vV")
    except Exception:
        pass
    return "4.1.0"


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def validate_update_manifest(manifest: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(manifest, dict):
        return False, "empty_manifest"
    ver = str(manifest.get("latestVersion") or "").strip().lstrip("vV")
    url = str(manifest.get("downloadUrl") or "").strip()
    sha = str(manifest.get("sha256") or "").strip().lower()
    if not ver or parse_semver(ver) == (0, 0, 0):
        return False, "invalid_version"
    if not url.startswith(ALLOWED_DOWNLOAD_PREFIX):
        return False, "disallowed_download_url"
    if not SHA256_RE.match(sha):
        return False, "missing_or_invalid_sha256"
    return True, ""


def _is_allowed_url(url: str, *, initial: bool = False) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if initial:
        return url.startswith(ALLOWED_DOWNLOAD_PREFIX)
    return host in ALLOWED_REDIRECT_HOSTS or host.endswith(".githubusercontent.com")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not _is_allowed_url(newurl, initial=False):
            raise urllib.error.URLError(f"Blocked redirect to disallowed URL host: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_release_zip(url: str, timeout: float = 30.0) -> bytes:
    if not _is_allowed_url(url, initial=True):
        raise ValueError(f"Disallowed update URL: {url}")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "FamilyQuotaGuard-Updater/4.1.0"})
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if not _is_allowed_url(final_url, initial=False):
            raise ValueError(f"Disallowed final URL: {final_url}")
        buf = bytearray()
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_ZIP_BYTES:
                raise ValueError("Update archive exceeds 25 MB limit")
    return bytes(buf)


def safe_extract_zip(zip_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in name.split("/"):
                raise ValueError(f"Unsafe zip entry: {info.filename}")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"Symlink entry refused: {info.filename}")
            target = (dest_resolved / name).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise ValueError(f"Zip slip detected: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)


def _extract_python_prefix_from_hooks(hooks_path: Path) -> str:
    """Return the locally configured python command prefix (e.g. C:\\Python312\\python.exe)."""
    obj = _load_json(hooks_path, {})
    if not isinstance(obj, dict):
        return ""
    for group in obj.values():
        if not isinstance(group, dict):
            continue
        for entries in group.values():
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                cmd = str(item.get("command") or "")
                idx = cmd.lower().find("hooks")
                if idx > 0:
                    return cmd[:idx].strip()
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict):
                            scmd = str(sub.get("command") or "")
                            sidx = scmd.lower().find("hooks")
                            if sidx > 0:
                                return scmd[:sidx].strip()
    return ""


def _patch_hooks_with_prefix(new_hooks_path: Path, prefix: str) -> None:
    if not prefix or not new_hooks_path.is_file():
        return
    obj = _load_json(new_hooks_path, None)
    if not isinstance(obj, dict):
        return

    def _rewrite(cmd: str) -> str:
        idx = cmd.lower().find("hooks")
        if idx > 0:
            return f"{prefix} {cmd[idx:]}"
        return cmd

    for group in obj.values():
        if not isinstance(group, dict):
            continue
        for entries in group.values():
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                if "command" in item:
                    item["command"] = _rewrite(str(item["command"]))
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and "command" in sub:
                            sub["command"] = _rewrite(str(sub["command"]))
    _atomic_write_json(new_hooks_path, obj)


def _copy_entry(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for root, dirs, files in os.walk(src):
            rel = Path(root).relative_to(src)
            cur_dst = dst / rel
            cur_dst.mkdir(parents=True, exist_ok=True)
            for d in dirs:
                (cur_dst / d).mkdir(parents=True, exist_ok=True)
            for fn in files:
                sf = Path(root) / fn
                df = cur_dst / fn
                tmp = df.with_name(f".{fn}.{os.getpid()}.tmp")
                shutil.copy2(sf, tmp)
                os.replace(tmp, df)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)


def _verify_python_syntax(plugin_root: Path) -> None:
    for rel in (
        "shared/common.py",
        "shared/ls_sensor.py",
        "shared/ws_client.py",
        "shared/sync_daemon.py",
        "shared/client_sync.py",
        "shared/updater.py",
        "hooks/quota_hook.py",
        "mcp/quota_mcp.py",
    ):
        fp = plugin_root / rel
        if fp.is_file():
            py_compile.compile(str(fp), doraise=True)


def get_update_status(data_dir: Path, plugin_root: Path) -> dict[str, Any]:
    disk_ver = read_plugin_version(plugin_root)
    st = _load_json(data_dir / "update-state.json", {})
    if not isinstance(st, dict):
        st = {}
    pending = _load_json(data_dir / "pending-update.json", {})
    if not isinstance(pending, dict):
        pending = {}
    target_ver = str(pending.get("latestVersion") or "").strip().lstrip("vV")
    update_available = bool(
        pending.get("enabled")
        and target_ver
        and is_newer_version(target_ver, disk_ver)
    )
    return {
        "installedVersion": disk_ver,
        "latestVersion": target_ver or disk_ver,
        "updateEnabled": bool(pending.get("enabled")),
        "updateAvailable": update_available,
        "lastStatus": str(st.get("lastStatus") or ""),
        "lastError": str(st.get("lastError") or ""),
        "lastAttemptAt": st.get("lastAttemptAt"),
        "restartRequired": bool(st.get("restartRequired")),
        "notes": str(pending.get("notes") or ""),
    }


def save_pending_update(data_dir: Path, manifest: dict[str, Any] | None) -> None:
    if isinstance(manifest, dict):
        _atomic_write_json(data_dir / "pending-update.json", manifest)


def apply_update_from_manifest(
    data_dir: Path,
    plugin_root: Path,
    manifest: dict[str, Any],
    *,
    force: bool = False,
    zip_bytes_override: bytes | None = None,
) -> dict[str, Any]:
    """Verify, back up, atomically install, and syntax-check a plugin update."""
    now = time.time()
    state_path = data_dir / "update-state.json"
    st = _load_json(state_path, {})
    if not isinstance(st, dict):
        st = {}

    current_ver = read_plugin_version(plugin_root)
    if not manifest.get("enabled") and not force:
        return {"ok": True, "skipped": "disabled", "installedVersion": current_ver}

    valid, v_err = validate_update_manifest(manifest)
    if not valid:
        return {"ok": False, "error": v_err, "installedVersion": current_ver}

    target_ver = str(manifest["latestVersion"]).strip().lstrip("vV")
    download_url = str(manifest["downloadUrl"]).strip()
    expected_sha = str(manifest["sha256"]).strip().lower()

    if not force and not is_newer_version(target_ver, current_ver):
        return {"ok": True, "skipped": "up_to_date", "installedVersion": current_ver}

    if (
        not force
        and st.get("lastStatus") == "error"
        and st.get("lastAttemptVersion") == target_ver
        and (now - float(st.get("lastAttemptTs") or 0.0)) < FAILED_RETRY_COOLDOWN_SEC
    ):
        return {"ok": False, "skipped": "cooldown", "error": str(st.get("lastError") or ""), "installedVersion": current_ver}

    st_attempt = {
        **st,
        "lastAttemptTs": now,
        "lastAttemptAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "lastAttemptVersion": target_ver,
    }

    try:
        zip_bytes = zip_bytes_override if zip_bytes_override is not None else download_release_zip(download_url)
        actual_sha = hashlib.sha256(zip_bytes).hexdigest().lower()
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch: expected {expected_sha[:12]}..., got {actual_sha[:12]}...")

        with tempfile.TemporaryDirectory(prefix="fqg_upd_") as tmp_dir_s:
            stage_dir = Path(tmp_dir_s) / "stage"
            stage_dir.mkdir(parents=True, exist_ok=True)
            safe_extract_zip(zip_bytes, stage_dir)
            if not (stage_dir / "plugin.json").is_file() or not (stage_dir / "shared" / "client_sync.py").is_file():
                raise ValueError("Update archive missing plugin.json or shared/client_sync.py")

            # Preserve locally patched python executable prefix in hooks.json
            hooks_dst = plugin_root / "hooks.json"
            py_prefix = _extract_python_prefix_from_hooks(hooks_dst)
            new_hooks = stage_dir / "hooks.json"
            if py_prefix and new_hooks.is_file():
                _patch_hooks_with_prefix(new_hooks, py_prefix)

            # Backup current version before swapping files
            backup_dir = data_dir / "update-backup"
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            backup_dir.mkdir(parents=True, exist_ok=True)
            for entry in MANAGED_ENTRIES:
                _copy_entry(plugin_root / entry, backup_dir / entry)
            if hooks_dst.is_file():
                _copy_entry(hooks_dst, backup_dir / "hooks.json")

            try:
                for entry in MANAGED_ENTRIES:
                    src_e = stage_dir / entry
                    if src_e.exists():
                        _copy_entry(src_e, plugin_root / entry)
                if new_hooks.is_file():
                    _copy_entry(new_hooks, hooks_dst)
                # Note: intentionally NEVER overwrite mcp_config.json (keeps local python path & --data-dir).
                _verify_python_syntax(plugin_root)
            except Exception:
                # Roll back atomically from backup
                for entry in MANAGED_ENTRIES:
                    _copy_entry(backup_dir / entry, plugin_root / entry)
                if (backup_dir / "hooks.json").is_file():
                    _copy_entry(backup_dir / "hooks.json", hooks_dst)
                raise

        installed_after = read_plugin_version(plugin_root)
        st_done = {
            **st_attempt,
            "lastStatus": "updated",
            "lastError": "",
            "installedVersion": installed_after,
            "updatedFromVersion": current_ver,
            "restartRequired": True,
        }
        _atomic_write_json(state_path, st_done)
        return {
            "ok": True,
            "updated": True,
            "previousVersion": current_ver,
            "installedVersion": installed_after,
            "restartRequired": True,
        }
    except Exception as exc:
        st_err = {
            **st_attempt,
            "lastStatus": "error",
            "lastError": str(exc)[:240],
            "installedVersion": current_ver,
        }
        _atomic_write_json(state_path, st_err)
        return {"ok": False, "error": str(exc)[:240], "installedVersion": current_ver}


def spawn_background_update(data_dir: Path, plugin_root: Path) -> bool:
    """Spawn silent detached updater script so Stop hook returns in <5ms with zero CMD flash."""
    script = plugin_root / "scripts" / "apply_update.py"
    if not script.is_file():
        return False
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs["creationflags"] = 0x08000000 | 0x00000200 | 0x00000008  # CREATE_NO_WINDOW | NEW_GROUP | DETACHED
        kwargs["startupinfo"] = si
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, str(script), f"--data-dir={data_dir}"], **kwargs)
        return True
    except Exception:
        return False
