#!/usr/bin/env python3
"""Cross-platform release builder for Family Quota Guard v5.0.0 ("Zero-Drift Edition")."""

from __future__ import annotations

import hashlib
import subprocess
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "plugin"
CF_DIR = REPO_ROOT / "cloudflare"
DIST_DIR = REPO_ROOT / "dist"

PLUGIN_ITEMS = [
    "plugin.json",
    "mcp_config.json",
    "hooks.json",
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
]

SRC_ITEMS = [
    "cloudflare",
    "plugin",
    "scripts",
    "tests",
    "README.md",
]

EXCLUDED_DIR_NAMES = {
    "node_modules",
    "__pycache__",
    ".wrangler",
    ".pytest_cache",
    "dist",
    "data",
    ".git",
    ".venv",
    "venv",
}

EXCLUDED_FILE_NAMES = {
    "client-config.json",
    "cloudflare-credentials.json",
    ".tmp_secret",
    ".env",
    "admin-bootstrap.json",
}

EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3"}


def _is_excluded_rel(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part in EXCLUDED_DIR_NAMES:
            return True
    name = rel_path.name
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith("cloudflare-credentials") and name.endswith(".json"):
        return True
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def _add_path_to_zip(zf: zipfile.ZipFile, src: Path, arc_prefix: Path, *, allow_dist: bool = False) -> None:
    if src.is_file():
        if not allow_dist and _is_excluded_rel(arc_prefix):
            return
        zf.write(src, arc_prefix.as_posix())
        return
    for child in sorted(src.rglob("*")):
        if not child.is_file():
            continue
        rel_in_src = child.relative_to(src)
        arc = arc_prefix / rel_in_src
        if allow_dist:
            if any(p == "__pycache__" for p in rel_in_src.parts) or child.suffix.lower() in {".pyc", ".pyo"}:
                continue
        else:
            if _is_excluded_rel(arc):
                continue
        zf.write(child, arc.as_posix())


def _run(cmd: list[str], cwd: Path) -> None:
    print(f"[*] Running {' '.join(cmd)} (cwd={cwd})")
    subprocess.run(cmd, cwd=str(cwd), check=True)


def _check_ascii_crlf(path: Path) -> None:
    raw = path.read_bytes()
    raw.decode("ascii")
    if b"\n" in raw.replace(b"\r\n", b""):
        text = raw.decode("ascii").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        path.write_bytes(text.encode("ascii"))
        print(f"[*] Normalized CRLF: {path.relative_to(REPO_ROOT)}")


def main() -> int:
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Enforce pure ASCII + CRLF on Windows scripts
    for name in ("install-windows.ps1", "install-easy.bat", "install-family-quota-guard.bat"):
        fp = PLUGIN_DIR / name
        if fp.is_file():
            _check_ascii_crlf(fp)

    # 2. Rebuild MCP App UI bundle
    _run(["node", "build.mjs"], PLUGIN_DIR / "ui")

    # 3. Validate Cloudflare Worker JS syntax
    _run(["npm", "run", "build"], CF_DIR)

    # 4. Build plugin archive (dist/family-quota-guard.zip)
    plugin_zip = DIST_DIR / "family-quota-guard.zip"
    if plugin_zip.exists():
        plugin_zip.unlink()
    with zipfile.ZipFile(plugin_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in PLUGIN_ITEMS:
            src = PLUGIN_DIR / item
            if src.exists():
                _add_path_to_zip(zf, src, Path(item), allow_dist=False)
        app_html = PLUGIN_DIR / "ui" / "dist" / "app.html"
        if not app_html.exists():
            raise FileNotFoundError(f"Expected built UI bundle at {app_html}")
        _add_path_to_zip(zf, app_html, Path("ui/dist/app.html"), allow_dist=True)

    # 5. Copy standalone release helper files into dist/
    for name in ("install-family-quota-guard.bat", "install-easy.bat", "install-windows.ps1", "QUICKSTART_RU.md"):
        src = PLUGIN_DIR / name
        if src.exists():
            (DIST_DIR / name).write_bytes(src.read_bytes())

    # 6. Write SHA-256 checksum for verified remote auto-updates
    plugin_sha = hashlib.sha256(plugin_zip.read_bytes()).hexdigest().lower()
    sha_file = DIST_DIR / "family-quota-guard.zip.sha256"
    sha_file.write_text(f"{plugin_sha}  family-quota-guard.zip\n", encoding="utf-8")

    # 7. Build clean source archive (dist/family-quota-guard-src.zip)
    src_zip = DIST_DIR / "family-quota-guard-src.zip"
    if src_zip.exists():
        src_zip.unlink()
    with zipfile.ZipFile(src_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in SRC_ITEMS:
            src = REPO_ROOT / item
            if src.exists():
                _add_path_to_zip(zf, src, Path(item), allow_dist=False)

    print(f"[+] Built {plugin_zip} ({plugin_zip.stat().st_size} bytes, sha256={plugin_sha})")
    print(f"[+] Wrote {sha_file}")
    print(f"[+] Built {src_zip} ({src_zip.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
