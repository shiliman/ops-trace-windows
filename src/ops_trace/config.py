from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .common import CONFIG_PATH, DATA


DEFAULTS: dict[str, Any] = {
    "version": 1,
    "capture": {
        "mouse": True,
        "keyboard_activity": True,
        "window_focus": True,
        "uia_targets": True,
        "text_inputs": True,
        "processes": True,
        "file_handles": True,
        "usn_journal": True,
        "terminal_history": True,
    },
    "privacy": {
        "excluded_processes": [
            "KeePass.exe", "KeePassXC.exe", "1Password.exe", "Bitwarden.exe",
            "KeeperSecurity.exe", "Dashlane.exe", "LogMeIn.exe",
        ],
        "excluded_title_keywords": ["密码", "password", "支付", "银行", "密钥"],
        "excluded_path_keywords": ["\\AppData\\", "\\node_modules\\", "\\.venv\\", "\\site-packages\\",
                                    "\\Program Files\\", "\\Windows\\", "\\操作纪要\\"],
        "max_text_chars": 4000,
        "max_hash_mb": 64,
    },
    "timing": {
        "mouse_activity_gap_ms": 1800,
        "mouse_activity_max_ms": 30000,
        "scroll_burst_gap_ms": 500,
        "text_quiet_ms": 1600,
            "window_poll_ms": 300,
            "process_poll_ms": 1200,
            "uia_poll_ms": 800,
            "file_poll_ms": 1600,
            "usn_poll_ms": 900,
        "usn_coalesce_ms": 1100,
        "hash_debounce_ms": 1400,
    },
    "files": {
        "extra_roots": [],
        "excluded_extensions": [".tmp", ".temp", ".cache", ".log", ".etl", ".pdb", ".dll", ".exe", ".sys"],
        "max_polled_pids": 3,
        "max_polled_handles": 450,
        "handle_backoff_factor": 50,
        "recent_min_interval_ms": 700,
    },
    "viewer": {
        "hide_mouse_activity": True,
        "theme": "midnight",
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None = None) -> dict:
    p = Path(path) if path else CONFIG_PATH
    if not p.exists():
        atomic_default = _merge(DEFAULTS, {})
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(atomic_default, ensure_ascii=False, indent=2), encoding="utf-8")
        return atomic_default
    try:
        return _merge(DEFAULTS, json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return _merge(DEFAULTS, {})


def expand(p: str) -> str:
    return os.path.normcase(os.path.expandvars(os.path.expanduser(p)))
