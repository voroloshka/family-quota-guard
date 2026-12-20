#!/usr/bin/env python3
"""Refresh cached Antigravity Language Server endpoint & push live quota snapshot."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import probe_antigravity_ls, resolve_data_dir, sync_with_server  # noqa: E402


def main() -> None:
    data_dir = resolve_data_dir(sys.argv)
    ls = probe_antigravity_ls(data_dir, force=True, include_weekly="sync", allow_cli_without_ls=True)
    res = sync_with_server(data_dir, force_ls=False, include_weekly="cached", timeout=8.0)
    print(
        json.dumps(
            {
                "ok": bool(res.get("online") or ls),
                "online": res.get("online"),
                "lsConnected": bool(ls),
                "lsSnapshot": ls,
                "serverError": res.get("serverError"),
                "device": res.get("device"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
