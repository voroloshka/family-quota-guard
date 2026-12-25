#!/usr/bin/env python3
"""Trigger an immediate Antigravity LS quota read and sync with Family Quota Hub v5.0."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from shared.client_sync import force_sync_now, resolve_data_dir  # noqa: E402


def main() -> None:
    data_dir = resolve_data_dir(sys.argv)
    res = force_sync_now(data_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
