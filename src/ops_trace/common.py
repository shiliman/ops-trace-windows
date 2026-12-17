from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def app_root() -> Path:
    """Writable program root. Source runs use the project root; a frozen build
    keeps data beside the generated launcher so the whole folder is portable."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


ROOT = app_root()
DATA = ROOT / "data"
SPOOL = DATA / "spool"
LOGS = DATA / "logs"
DB_PATH = DATA / "diary.sqlite3"
CONFIG_PATH = ROOT / "config.json"


def ensure_dirs(data_dir: Path | None = None) -> Path:
    d = Path(data_dir) if data_dir else DATA
    for p in (d, d / "spool", d / "logs"):
        p.mkdir(parents=True, exist_ok=True)
    return d


def now_ms() -> int:
    return int(time.time() * 1000)


def day_key(ts_ms: int | None = None) -> str:
    t = datetime.fromtimestamp((ts_ms if ts_ms is not None else now_ms()) / 1000)
    return t.strftime("%Y-%m-%d")


def iso_local(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).isoformat(sep=" ", timespec="milliseconds")


def new_session_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:16]


def atomic_write_json(path: Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class JsonlWriter:
    """Small, crash-tolerant append-only spool. One writer object serialises
    multiple producer threads; the file is rotated at local midnight."""

    def __init__(self, spool_dir: Path, prefix: str, session: str):
        self.spool_dir = Path(spool_dir)
        self.prefix = prefix
        self.session = session
        self._lock = threading.Lock()
        self._day = ""
        self._fp = None

    def _file_for(self, day: str) -> Path:
        return self.spool_dir / day / f"{self.prefix}-{self.session}.jsonl"

    def write(self, event: dict) -> None:
        ts = int(event.get("ts") or now_ms())
        day = day_key(ts)
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            try:
                if day != self._day or self._fp is None or self._fp.closed:
                    if self._fp and not self._fp.closed:
                        self._fp.close()
                    path = self._file_for(day)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    self._fp = open(path, "ab", buffering=0)
                    self._day = day
                self._fp.write(data)
            except OSError:
                # A logging failure must not take the input hooks down.
                pass

    def close(self) -> None:
        with self._lock:
            if self._fp and not self._fp.closed:
                try:
                    self._fp.flush()
                    self._fp.close()
                except OSError:
                    pass


def safe_hash_file(path: str | os.PathLike, max_bytes: int = 64 * 1024 * 1024) -> tuple[str | None, str]:
    """Return (sha256, state). state is ok / too_large / missing / unreadable."""
    p = Path(path)
    try:
        st = p.stat()
        if not p.is_file():
            return None, "missing"
        if st.st_size > max_bytes:
            return None, "too_large"
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest(), "ok"
    except FileNotFoundError:
        return None, "missing"
    except (OSError, PermissionError):
        return None, "unreadable"


def human_size(n: int | float | None) -> str:
    if n is None:
        return "—"
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return "—"


def trim_middle(s: str, n: int = 72) -> str:
    s = s.replace("\r", " ").replace("\n", " ")
    if len(s) <= n:
        return s
    keep = n - 1
    return s[: keep // 2] + "…" + s[-(keep // 2):]


def log_line(log_dir: Path, name: str, text: str) -> None:
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / name, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
    except OSError:
        pass


def day_bounds(day: str) -> tuple[int, int]:
    start = datetime.strptime(day, "%Y-%m-%d")
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)

