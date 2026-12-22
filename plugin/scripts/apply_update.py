#!/usr/bin/env python3
"""Apply pending remote plugin update (safe detached runner for Stop hook & manual CLI)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PLUGIN_ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import load_client_config, load_json, resolve_data_dir  # noqa: E402
from shared.updater import apply_update_from_manifest  # noqa: E402


def main() -> None:
    data_dir = resolve_data_dir(sys.argv)
    force = "--force" in sys.argv[1:]
    cfg = load_client_config(data_dir)
    if not force and cfg.get("autoUpdate") is False:
        print(json.dumps({"ok": True, "skipped": "user_disabled"}))
        return
    manifest = load_json(data_dir / "pending-update.json", None)
    if not isinstance(manifest, dict):
        print(json.dumps({"ok": True, "skipped": "no_pending_manifest"}))
        return
    res = apply_update_from_manifest(data_dir, PLUGIN_ROOT, manifest, force=force)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
