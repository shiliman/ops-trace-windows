from __future__ import annotations

import os
import queue
import threading
import time
from collections import deque
from typing import Callable

import psutil

from .common import ROOT, now_ms, safe_hash_file, uid
from .monitors import user_file_roots
from .winobs import window_info
from .winfiles import file_identity


Emit = Callable[[dict], None]


class FileEventCoalescer:
    """Coalesce raw ReadDirectoryChangesW bursts into diary-level file events."""

    def __init__(self, cfg: dict, emit: Emit):
        self.cfg = cfg
        self.emit = emit
        self.pending: dict[tuple, dict] = {}
        self.lock = threading.Lock()
        self.window = int(cfg["timing"]["usn_coalesce_ms"]) / 1000.0

    def add(self, raw: dict) -> None:
        action = raw.get("action", "modified")
        key = (action, raw.get("path", ""), raw.get("src_path", ""))
        now = time.monotonic()
        with self.lock:
            p = self.pending.get(key)
            if p is None:
                self.pending[key] = {"first": raw["ts"], "last": raw["ts"], "seen": now, "count": 1, **raw}
            else:
                p["last"] = raw["ts"]
                p["seen"] = now
                p["count"] += 1

    def tick(self) -> None:
        now = time.monotonic()
        due = []
        with self.lock:
            for key, p in list(self.pending.items()):
                if now - p["seen"] >= self.window:
                    due.append(self.pending.pop(key))
        for p in due:
            action = p.pop("action")
            p.pop("seen", None)
            p["source"] = "file"
            p["type"] = "file." + action
            p["ts"] = p["last"]
            p["t_first"] = p["first"]
            p.pop("first", None)
            self.emit(p)

    def flush(self) -> None:
        with self.lock:
            items = list(self.pending.values())
            self.pending.clear()
        for p in items:
            action = p.pop("action")
            p.pop("seen", None)
            p["source"] = "file"
            p["type"] = "file." + action
            p["ts"] = p["last"]
            p["t_first"] = p["first"]
            p.pop("first", None)
            self.emit(p)


class MetaScheduler:
    """Debounced metadata snapshots. Hashing runs off the collector hot path."""

    def __init__(self, cfg: dict, emit: Emit, log: Callable[[str], None]):
        self.cfg = cfg
        self.emit = emit
        self.log = log
        self.debounce = int(cfg["timing"]["hash_debounce_ms"]) / 1000.0
        self.max_bytes = int(cfg["privacy"].get("max_hash_mb", 64)) * 1024 * 1024
        self.pending: dict[str, float] = {}
        self.gen: dict[str, int] = {}
        self.q: queue.Queue = queue.Queue(maxsize=512)
        self.lock = threading.Lock()
        self.worker = threading.Thread(target=self._run, name="meta-hash", daemon=True)
        self.worker.start()

    def schedule(self, path: str, ts: int | None = None) -> None:
        key = os.path.normcase(os.path.abspath(path))
        with self.lock:
            self.pending[key] = time.monotonic() + self.debounce
            self.gen[key] = self.gen.get(key, 0) + 1

    def tick(self) -> None:
        now = time.monotonic()
        due = []
        with self.lock:
            for key, at in list(self.pending.items()):
                if now >= at:
                    due.append((key, self.gen[key]))
                    self.pending.pop(key, None)
        for key, g in due:
            try:
                self.q.put_nowait((key, g))
            except queue.Full:
                pass

    def flush(self) -> None:
        with self.lock:
            due = [(k, self.gen[k]) for k in self.pending]
            self.pending.clear()
        for key, g in due:
            try:
                self.q.put_nowait((key, g))
            except queue.Full:
                pass

    def _run(self) -> None:
        while True:
            try:
                item = self.q.get()
            except Exception:
                continue
            if item is None:
                return
            path, g = item
            with self.lock:
                if self.gen.get(path, 0) != g:
                    continue
            try:
                st = os.stat(path)
                size = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
                try:
                    frn, vol = file_identity(path)
                except Exception:
                    frn, vol = None, None
                digest, state = safe_hash_file(path, max_bytes=self.max_bytes)
                ev = {"ts": now_ms(), "source": "file", "type": "file.meta", "path": path,
                      "size": size, "mtime_ns": mtime_ns, "frn": frn, "volume_serial": vol,
                      "sha256": digest, "hash_state": state}
                with self.lock:
                    if self.gen.get(path, 0) != g:
                        continue
                self.emit(ev)
            except (FileNotFoundError, PermissionError, OSError):
                # Deletion / rename is represented by fs events; a stale hash
                # job is discarded rather than fabricating metadata.
                continue
            except Exception as e:
                self.log(f"meta-hash: {type(e).__name__}: {e}")


class HandleFileWatcher(threading.Thread):
    """Poll open file handles of the foreground app and its close process family.
    This complements filesystem events with a tentative 'open for viewing' signal."""

    def __init__(self, cfg: dict, emit: Emit, schedule_meta: Callable[[str], None],
                 paused: threading.Event, stop_event: threading.Event, log: Callable[[str], None]):
        super().__init__(name="handle-file-watcher", daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.schedule_meta = schedule_meta
        self.paused = paused
        self.stop_event = stop_event
        self.log = log
        self.known: dict[tuple[int, str], dict] = {}
        self.recent_pids: deque = deque(maxlen=160)
        self.roots = [os.path.normcase(os.path.abspath(r)) for r in user_file_roots(cfg)]
        pr = cfg["privacy"]
        self.excl_path = [os.path.normcase(x).lower() for x in pr["excluded_path_keywords"]]
        self.excl_ext = {x.lower() for x in cfg["files"]["excluded_extensions"]}
        self.excl_procs = {x.lower() for x in pr["excluded_processes"]}
        self.root_norm = os.path.normcase(str(ROOT)).lower()
        self.poll = int(cfg["timing"]["file_poll_ms"]) / 1000.0
        self.grace = max(2.4, self.poll * 4.5)
        self.max_handles = int(cfg["files"].get("max_polled_handles", 450))
        self.backoff = float(cfg["files"].get("handle_backoff_factor", 50))
        self._next_probe: dict[int, float] = {}
        self._active_pids: set[int] = set()

    def ok(self, path: str) -> bool:
        if not path or not os.path.isabs(path):
            return False
        p = os.path.normcase(os.path.abspath(path)).lower()
        if p.startswith(self.root_norm) or any(x and x in p for x in self.excl_path):
            return False
        ext = os.path.splitext(p)[1]
        if ext in self.excl_ext:
            return False
        if not any(p == r or p.startswith(r.rstrip("\\/") + os.sep) for r in self.roots):
            return False
        return True

    def _collect_pids(self, now: float) -> list[int]:
        """Choose a small, cheap set of foreground processes to probe.

        psutil's open_files() snapshots all system handles and can take
        100-800 ms on Electron/browser processes. Probing ancestors, idle
        children and recently focused heavy processes made idle CPU ~75-82%
        of one core. We now consider only the foreground process and at most
        two direct children, and skip processes above a handle budget.
        """
        self._active_pids = set()
        fg = window_info()
        if not fg or not fg.get("pid"):
            return []
        try:
            root = psutil.Process(int(fg["pid"]))
            candidates = [root]
            try:
                candidates.extend(root.children(recursive=False)[:2])
            except (psutil.Error, OSError):
                pass
        except (psutil.Error, OSError):
            return []
        maxn = int(self.cfg["files"].get("max_polled_pids", 14))
        due: list[int] = []
        for proc in candidates:
            try:
                pid = int(proc.pid)
                name = proc.name()
            except (psutil.Error, OSError):
                continue
            if pid in (0, 4, os.getpid()) or pid in self._active_pids:
                continue
            self._active_pids.add(pid)
            if name.lower() in self.excl_procs or len(due) >= maxn:
                continue
            if now < self._next_probe.get(pid, 0.0):
                continue
            try:
                if proc.num_handles() > self.max_handles:
                    # Browsers/Electron/modern Notepad keep >1000 handles.
                    # Skip them and retry slowly in case their count drops.
                    self._next_probe[pid] = now + max(self.poll * 4.0, 8.0)
                    continue
            except (psutil.Error, OSError):
                continue
            due.append(pid)
        return due

    def run(self) -> None:
        while not self.stop_event.is_set():
            time.sleep(self.poll)
            if self.paused.is_set() or not self.cfg["capture"].get("file_handles", True):
                continue
            try:
                now = time.monotonic()
                present: set[tuple[int, str]] = set()
                probed: set[int] = set()
                for pid in self._collect_pids(now):
                    if pid == os.getpid():
                        continue
                    t0 = time.perf_counter()
                    try:
                        proc = psutil.Process(pid)
                        name = proc.name()
                        if name.lower() in self.excl_procs:
                            continue
                        files = proc.open_files()
                    except (psutil.Error, OSError):
                        cost = time.perf_counter() - t0
                        self._next_probe[pid] = now + max(self.poll, cost * self.backoff, 0.5)
                        continue
                    # Measure the actual cost on this machine and back off
                    # proportionally. A 140 ms probe then runs every ~7 s,
                    # instead of every 420 ms; cheap probes stay near 1.2 s.
                    cost = time.perf_counter() - t0
                    self._next_probe[pid] = now + max(self.poll, cost * self.backoff)
                    probed.add(pid)
                    for item in files:
                        path = item.path
                        if not self.ok(path):
                            continue
                        key = (pid, os.path.normcase(os.path.abspath(path)))
                        present.add(key)
                        rec = self.known.get(key)
                        if rec is None:
                            rec = {"pid": pid, "app": name, "path": os.path.abspath(path),
                                   "first": now, "last": now, "id": uid(f"o-{pid}-")}
                            self.known[key] = rec
                            self.emit({"ts": now_ms(), "source": "file", "type": "file.open",
                                       "open_id": rec["id"], "pid": pid, "app": name,
                                       "path": rec["path"], "method": "handle_poll"})
                            self.schedule_meta(rec["path"])
                        else:
                            rec["last"] = now
                            rec["path"] = os.path.abspath(path)
                for key in list(self.known):
                    rec = self.known[key]
                    pid = rec["pid"]
                    # Do not expire a known open file while its owner is only
                    # waiting for an adaptive backoff. Expire after a real
                    # probe no longer sees it, or after it leaves foreground.
                    if now - rec["last"] > self.grace and (pid in probed or pid not in self._active_pids):
                        self.emit({"ts": now_ms(), "source": "file", "type": "file.close",
                                   "open_id": rec["id"], "pid": rec["pid"], "app": rec["app"],
                                   "path": rec["path"], "duration_ms": int((rec["last"] - rec["first"]) * 1000),
                                   "method": "handle_poll"})
                        self.known.pop(key, None)
                if len(self._next_probe) > 256:
                    for old_pid, at in list(self._next_probe.items()):
                        if at < now - 60.0:
                            self._next_probe.pop(old_pid, None)
            except Exception as e:
                self.log(f"handle watcher: {type(e).__name__}: {e}")
