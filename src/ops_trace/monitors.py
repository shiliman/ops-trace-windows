from __future__ import annotations

import csv
import ctypes
import io
import os
import queue
import threading
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path
from typing import Callable

import psutil
from pynput import keyboard, mouse
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .common import ROOT, now_ms, uid
from .winobs import window_info


Emit = Callable[[dict], None]


class _PROCESSENTRY32W(ctypes.Structure):
    """Win32 PROCESSENTRY32W, used for a cheap process-presence snapshot."""
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


class InputMonitor:
    """Global input observer. Characters typed on the keyboard are never logged
    here: only activity counts and the Enter commit hint are collected."""

    def __init__(self, cfg: dict, emit: Emit, click_q: "queue.Queue", enter_q: "queue.Queue",
                 paused: threading.Event, log: Callable[[str], None]):
        self.cfg = cfg
        self.emit = emit
        self.click_q = click_q
        self.enter_q = enter_q
        self.paused = paused
        self.log = log
        self._ml = None
        self._kl = None
        # mouse motion episode
        self._m_start = 0.0
        self._m_last = 0.0
        self._m_count = 0
        self._m_dist = 0.0
        self._m_x0 = self._m_y0 = self._m_lastxy = None
        # pressed button / tentative click
        self._press = None
        self._last_click = None
        # scroll burst
        self._scroll = None
        # keyboard activity episode
        self._k_start = 0.0
        self._k_last = 0.0
        self._k_count = 0
        self._lock = threading.Lock()

    def start(self) -> None:
        if self.cfg["capture"].get("mouse", True):
            self._ml = mouse.Listener(on_move=self._on_move, on_click=self._on_click,
                                      on_scroll=self._on_scroll)
            self._ml.start()
        if self.cfg["capture"].get("keyboard_activity", True):
            self._kl = keyboard.Listener(on_press=self._on_press)
            self._kl.start()

    def _on_move(self, x: int, y: int) -> None:
        if self.paused.is_set():
            return
        now = time.monotonic()
        gap = int(self.cfg["timing"]["mouse_activity_gap_ms"]) / 1000.0
        maxdur = int(self.cfg["timing"]["mouse_activity_max_ms"]) / 1000.0
        if self._m_start and (now - self._m_last > gap or now - self._m_start > maxdur):
            self._flush_motion(now)
        if not self._m_start:
            self._m_start = now
            self._m_x0, self._m_y0 = int(x), int(y)
            self._m_lastxy = (int(x), int(y))
            self._m_count = 0
            self._m_dist = 0.0
        lx, ly = self._m_lastxy
        d = ((x - lx) ** 2 + (y - ly) ** 2) ** 0.5
        self._m_dist += d
        if d > 0:
            self._m_count += 1
        self._m_lastxy = (int(x), int(y))
        self._m_last = now
        if self._press is not None:
            self._press["drag_dist"] += d
            self._press["end_xy"] = (int(x), int(y))

    def _flush_motion(self, now: float | None = None) -> None:
        if not self._m_start:
            return
        if self._m_count >= 2 and self._m_dist >= 1.0:
            dur = max(1, int(((now or time.monotonic()) - self._m_start) * 1000))
            end = now_ms()
            self.emit({"ts": end, "source": "input", "type": "mouse.activity",
                       "t0": end - dur, "t1": end, "duration_ms": dur,
                       "moves": self._m_count, "distance_px": round(self._m_dist, 1),
                       "from_xy": [self._m_x0, self._m_y0], "to_xy": list(self._m_lastxy)})
        self._m_start = 0.0
        self._m_last = 0.0
        self._m_count = 0
        self._m_dist = 0.0

    def _button_name(self, button) -> str:
        return str(button).split(".")[-1]

    def _on_click(self, x: int, y: int, button, pressed: bool) -> None:
        if self.paused.is_set():
            return
        now = time.monotonic()
        btn = self._button_name(button)
        if pressed:
            if self.cfg["privacy"] and btn == "middle":
                # Middle-click autoscroll is still only a mouse action.
                pass
            cid = uid("c-")
            self._press = {"id": cid, "t": now, "x0": int(x), "y0": int(y),
                           "end_xy": (int(x), int(y)), "drag_dist": 0.0, "button": btn}
            try:
                self.click_q.put_nowait({"kind": "click", "click_id": cid, "x": int(x), "y": int(y)})
            except Exception:
                pass
        else:
            p = self._press
            if not p or p["button"] != btn:
                return
            self._press = None
            dur = int((now - p["t"]) * 1000)
            moved = p["drag_dist"]
            if moved >= 9.0 and dur >= 50:
                ex, ey = p["end_xy"]
                self.emit({"ts": now_ms(), "source": "input", "type": "mouse.drag",
                           "click_id": p["id"], "button": btn, "from_xy": [p["x0"], p["y0"]],
                           "to_xy": [int(ex), int(ey)], "distance_px": round(moved, 1),
                           "duration_ms": max(1, dur - 0)})
            else:
                prev = self._last_click
                count = 1
                if prev and prev["button"] == btn and now - prev["t"] <= 0.55 and abs(p["x0"] - prev["x"]) <= 6 and abs(p["y0"] - prev["y"]) <= 6:
                    count = prev["count"] + 1
                self._last_click = {"t": now, "x": p["x0"], "y": p["y0"], "button": btn, "count": count}
                self.emit({"ts": now_ms(), "source": "input", "type": "mouse.click",
                           "click_id": p["id"], "button": btn, "x": p["x0"], "y": p["y0"],
                           "click_count": count, "hold_ms": max(1, dur)})

    def _on_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        if self.paused.is_set():
            return
        now = time.monotonic()
        if self._scroll is None:
            self._scroll = {"t0": now, "last": now, "dx": 0, "dy": 0, "x": int(x), "y": int(y)}
        s = self._scroll
        s["last"] = now
        s["dx"] += int(dx)
        s["dy"] += int(dy)
        s["x"], s["y"] = int(x), int(y)

    def _flush_scroll(self, now: float) -> None:
        s = self._scroll
        if not s:
            return
        self._scroll = None
        dur = int((now - s["t0"]) * 1000)
        if s["dx"] == 0 and s["dy"] == 0:
            return
        self.emit({"ts": now_ms(), "source": "input", "type": "mouse.scroll",
                   "x": s["x"], "y": s["y"], "dx": s["dx"], "dy": s["dy"],
                   "duration_ms": dur})

    def _on_press(self, key) -> None:
        if self.paused.is_set():
            return
        now = time.monotonic()
        gap = int(self.cfg["timing"]["mouse_activity_gap_ms"]) / 1000.0
        if self._k_start and (now - self._k_last > gap):
            self._flush_keys(now)
        if not self._k_start:
            self._k_start = now
            self._k_count = 0
        self._k_last = now
        self._k_count += 1
        if key is keyboard.Key.enter:
            try:
                self.enter_q.put_nowait(now)
            except Exception:
                pass

    def _flush_keys(self, now: float) -> None:
        if not self._k_start:
            return
        dur = int((self._k_last - self._k_start) * 1000)
        if self._k_count:
            end = now_ms()
            self.emit({"ts": end, "source": "input", "type": "keyboard.activity",
                       "t0": end - dur, "t1": end, "duration_ms": dur, "presses": self._k_count})
        self._k_start = 0.0
        self._k_last = 0.0
        self._k_count = 0

    def tick(self) -> None:
        now = time.monotonic()
        if self.paused.is_set():
            return
        gap = int(self.cfg["timing"]["mouse_activity_gap_ms"]) / 1000.0
        maxdur = int(self.cfg["timing"]["mouse_activity_max_ms"]) / 1000.0
        if self._m_start and (now - self._m_last > gap or now - self._m_start > maxdur):
            self._flush_motion(now)
        sgap = int(self.cfg["timing"]["scroll_burst_gap_ms"]) / 1000.0
        if self._scroll and now - self._scroll["last"] > sgap:
            self._flush_scroll(now)
        if self._k_start and now - self._k_last > gap:
            self._flush_keys(now)

    def stop(self) -> None:
        for l in (self._ml, self._kl):
            try:
                if l:
                    l.stop()
            except Exception:
                pass
        try:
            self._flush_motion()
            self._flush_scroll(time.monotonic())
            self._flush_keys(time.monotonic())
        except Exception:
            pass


class WindowWatcher(threading.Thread):
    def __init__(self, cfg: dict, emit: Emit, paused: threading.Event, stop_event: threading.Event,
                 log: Callable[[str], None]):
        super().__init__(name="window-watcher", daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.paused = paused
        self.stop_event = stop_event
        self.log = log

    def run(self) -> None:
        last_sig = None
        while not self.stop_event.is_set():
            if not self.paused.is_set() and self.cfg["capture"].get("window_focus", True):
                info = window_info()
                if info:
                    sig = (info["hwnd"], info["pid"], info["title"])
                    if sig != last_sig:
                        last_sig = sig
                        ev = {"ts": now_ms(), "source": "window", "type": "window.focus", **info}
                        self.emit(ev)
            time.sleep(int(self.cfg["timing"]["window_poll_ms"]) / 1000.0)


class ProcessWatcher(threading.Thread):
    CORE_NOISE = {
        "conhost.exe", "runtimebroker.exe", "svchost.exe", "dllhost.exe", "wmiprvse.exe",
        "taskhostw.exe", "backgroundtaskhost.exe", "searchindexer.exe", "searchhost.exe",
        "sihost.exe", "ctfmon.exe", "textinputhost.exe", "fontdrvhost.exe", "csrss.exe",
        "dwm.exe", "winlogon.exe", "services.exe", "lsass.exe", "smss.exe", "wininit.exe",
        "registry", "memcompression", "system", "system idle process", "securityhealthservice.exe",
        "securityhealthsystray.exe", "msmpeng.exe", "nissrv.exe", "spoolsv.exe", "audiodg.exe",
        "startmenuexperiencehost.exe", "shellhost.exe", "applicationframehost.exe",
        "lockapp.exe", "widgets.exe", "widgetservice.exe", "cmd.exe", "powershell.exe",
        "pwsh.exe", "python.exe", "pythonw.exe", "node.exe", "git.exe", "rg.exe",
        "操作纪要.exe",
    }

    def __init__(self, cfg: dict, emit: Emit, paused: threading.Event, stop_event: threading.Event,
                 log: Callable[[str], None]):
        super().__init__(name="process-watcher", daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.paused = paused
        self.stop_event = stop_event
        self.log = log
        self._win_lock = threading.Lock()
        self._exited: set[int] = set()
        self._metadata: dict[int, tuple] = {}
        self._handles: dict[int, int] = {}
        self.root_norm = os.path.normcase(str(ROOT)).lower()

    def _ours(self, pid: int, exe: str, cmd: str = "") -> bool:
        if pid == os.getpid():
            return True
        ex = (exe or "").lower()
        return ex.startswith(self.root_norm) or "ops_trace" in ex or "操作纪要" in ex

    def _is_primary(self, name: str, exe: str, ppid: int, parent_name: str) -> bool:
        n = (name or "").lower()
        if not n or n in self.CORE_NOISE:
            return False
        if parent_name and parent_name.lower() == n and n in {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "code.exe"}:
            return False
        return True

    def _snapshot_psutil(self) -> dict[int, dict]:
        out = {}
        for p in psutil.process_iter(["pid", "ppid", "name", "exe", "create_time"]):
            try:
                i = p.info
                out[int(i["pid"])] = {"pid": int(i["pid"]), "ppid": int(i.get("ppid") or 0),
                                      "name": i.get("name") or "", "exe": i.get("exe") or "",
                                      "create_time": int((i.get("create_time") or 0) * 1000)}
            except Exception:
                    pass
        return out

    def _snapshot(self) -> dict[int, dict]:
        """List processes with the native Toolhelp API, without opening each
        process or querying its executable path on every poll.
        psutil.process_iter() was the single largest steady CPU consumer here
        (about 4% of one core per second, and ~2 s of CPU at startup)."""
        out: dict[int, dict] = {}
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not snap or int(snap) == ctypes.c_void_p(-1).value:
            # Never silently turn a failed snapshot into "every process exited".
            return self._snapshot_psutil()
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ctypes.set_last_error(0)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            if not ok:
                return self._snapshot_psutil()
            while ok:
                pid = int(entry.th32ProcessID)
                out[pid] = {"pid": pid, "ppid": int(entry.th32ParentProcessID),
                            "name": entry.szExeFile or "", "exe": "", "create_time": 0}
                ctypes.set_last_error(0)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            err = ctypes.get_last_error()
            if err not in (0, 18) or not out:  # 18 = ERROR_NO_MORE_FILES
                return self._snapshot_psutil()
        finally:
            k32.CloseHandle(snap)
        return out

    def _enrich(self, meta: dict) -> None:
        """Fetch exe/start time only for a primary process we actually keep."""
        try:
            p = psutil.Process(int(meta["pid"]))
            meta["exe"] = p.exe() or ""
            meta["create_time"] = int((p.create_time() or 0) * 1000)
        except Exception:
            pass

    def _emit_exit(self, pid: int, meta: dict, code: int | None) -> None:
        with self._win_lock:
            if pid in self._exited:
                return
            self._exited.add(pid)
            h = self._handles.pop(pid, None)
        if h:
            try:
                # The handle was opened at process discovery. Read the exit
                # code here instead of spending one blocked thread per process.
                if code is None:
                    out = wintypes.DWORD(0)
                    if ctypes.windll.kernel32.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(out)):
                        if int(out.value) != 259:  # STILL_ACTIVE
                            code = int(out.value)
                ctypes.windll.kernel32.CloseHandle(h)
            except Exception:
                pass
        # Release the handle above, but never emit an exit observed during a
        # paused interval or while process capture is switched off.
        if self.paused.is_set() or not self.cfg["capture"].get("processes", True):
            return
        if not self._is_primary(meta.get("name", ""), meta.get("exe", ""), meta.get("ppid", 0), ""):
            return
        now = now_ms()
        self.emit({"ts": now, "source": "process", "type": "process.exit", "pid": pid,
                   "ppid": meta.get("ppid", 0), "name": meta.get("name", ""), "exe": meta.get("exe", ""),
                   "exit_code": code, "started_ts": meta.get("create_time"),
                   "duration_ms": max(0, now - int(meta.get("create_time") or now))})

    def _wait_exit(self, pid: int, meta: dict, handle: int) -> None:
        SYNCHRONIZE = 0x00100000
        try:
            r = ctypes.windll.kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 0xFFFFFFFF)
            if r in (0, 0x80):
                code = wintypes.DWORD(0)
                ok = ctypes.windll.kernel32.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))
                self._emit_exit(pid, meta, int(code.value) if ok else None)
        except Exception:
            pass

    def _open_wait(self, pid: int, meta: dict) -> None:
        """Keep one lightweight wait handle per primary process.

        Exit detection is done by the existing snapshot diff. Waiting on every
        handle from a dedicated thread added ~70 mostly-idle threads and made
        DSH feel sluggish, so no per-process threads are created here.
        """
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return
            with self._win_lock:
                old = self._handles.get(pid)
                if old and int(old) != int(h):
                    try:
                        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(int(old)))
                    except Exception:
                        pass
                self._handles[pid] = int(h)
        except Exception:
            pass

    def run(self) -> None:
        try:
            prev = self._snapshot()
            # Processes already alive at recording start are not "user opened
            # them now"; but closing one while recording is still an event.
            for pid, meta in prev.items():
                if self._is_primary(meta["name"], meta["exe"], meta["ppid"], ""):
                    self._enrich(meta)
                    self._open_wait(pid, meta)
            while not self.stop_event.is_set():
                time.sleep(int(self.cfg["timing"]["process_poll_ms"]) / 1000.0)
                if self.paused.is_set():
                    prev = self._snapshot()
                    # Processes that ended during a pause are dropped silently:
                    # release their handles without emitting an exit event.
                    with self._win_lock:
                        gone = [pid for pid in self._handles if pid not in prev]
                        stale = [self._handles.pop(pid) for pid in gone]
                        self._exited.update(gone)
                    for h in stale:
                        try:
                            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(h))
                        except Exception:
                            pass
                    continue
                if not self.cfg["capture"].get("processes", True):
                    continue
                cur = self._snapshot()
                names = {pid: m["name"] for pid, m in cur.items()}
                for pid, meta in cur.items():
                    if pid in prev:
                        continue
                    if self._ours(pid, meta.get("exe", "")):
                        continue
                    parent_name = names.get(meta["ppid"], prev.get(meta["ppid"], {}).get("name", ""))
                    primary = self._is_primary(meta["name"], meta["exe"], meta["ppid"], parent_name)
                    if primary:
                        self._enrich(meta)
                        # A PID can be reused after an earlier process exited.
                        # Its new lifetime must be allowed to emit its own exit.
                        with self._win_lock:
                            self._exited.discard(pid)
                        self.emit({"ts": now_ms(), "source": "process", "type": "process.start",
                                   **meta, "app": meta["name"], "primary": True})
                        self._open_wait(pid, meta)
                for pid, meta in prev.items():
                    if pid in cur:
                        continue
                    self._emit_exit(pid, meta, None)
                prev = cur
        except Exception as e:
            self.log(f"process watcher: {type(e).__name__}: {e}")


class _DirHandler(FileSystemEventHandler):
    def __init__(self, cfg: dict, emit: Emit, paused: threading.Event):
        super().__init__()
        self.cfg = cfg
        self.emit = emit
        self.paused = paused
        pr = cfg["privacy"]
        self.excl_path = [os.path.normcase(x).lower() for x in pr["excluded_path_keywords"]]
        self.excl_ext = {x.lower() for x in cfg["files"]["excluded_extensions"]}
        self.root_norm = os.path.normcase(str(ROOT)).lower()

    def ok(self, path: str | None) -> bool:
        if not path:
            return False
        p = os.path.normcase(os.path.abspath(path)).lower()
        if p.startswith(self.root_norm):
            return False
        if any(x and x in p for x in self.excl_path):
            return False
        ext = os.path.splitext(p)[1]
        return ext not in self.excl_ext

    def _send(self, action: str, path: str, src: str | None = None) -> None:
        if self.paused.is_set() or not self.ok(path):
            return
        ev = {"ts": now_ms(), "source": "fs", "type": "fs.event", "action": action, "path": path}
        if src:
            ev["src_path"] = src
        self.emit(ev)

    def on_created(self, event):
        if not event.is_directory:
            self._send("created", event.src_path)

    def on_modified(self, event):
        if not event.is_directory:
            self._send("modified", event.src_path)

    def on_deleted(self, event):
        if not event.is_directory:
            self._send("deleted", event.src_path)

    def on_moved(self, event):
        if not event.is_directory:
            self._send("moved", event.dest_path, event.src_path)


def user_file_roots(cfg: dict) -> list[str]:
    home = Path.home()
    roots = [str(home / "Desktop"), str(home / "Documents"), str(home / "Downloads")]
    roots += [os.path.expandvars(os.path.expanduser(x)) for x in cfg["files"].get("extra_roots", []) if x]
    out, seen = [], set()
    for r in roots:
        n = os.path.normcase(os.path.abspath(r))
        if os.path.isdir(r) and n not in seen:
            out.append(os.path.abspath(r))
            seen.add(n)
    return out


class DirectoryWatcher:
    def __init__(self, cfg: dict, emit: Emit, paused: threading.Event, log: Callable[[str], None]):
        self.cfg = cfg
        self.emit = emit
        self.paused = paused
        self.log = log
        self.observer: Observer | None = None
        self.roots: list[str] = []

    def start(self) -> None:
        if not self.cfg["capture"].get("usn_journal", True):
            return
        try:
            self.roots = user_file_roots(self.cfg)
            self.observer = Observer()
            handler = _DirHandler(self.cfg, self.emit, self.paused)
            for r in self.roots:
                self.observer.schedule(handler, r, recursive=True)
            self.observer.daemon = True
            self.observer.start()
        except Exception as e:
            self.log(f"directory watcher: {type(e).__name__}: {e}")

    def stop(self) -> None:
        try:
            if self.observer:
                self.observer.stop()
                self.observer.join(timeout=2)
        except Exception:
            pass


class TerminalHistoryWatcher(threading.Thread):
    """Fallback command capture for ordinary PowerShell sessions: new lines in
    PSReadLine's ConsoleHost_history.txt are emitted as command events. The
    optional hosted-shell integration adds cwd/exit-code for the bundled terminal."""

    def __init__(self, cfg: dict, emit: Emit, paused: threading.Event, stop_event: threading.Event,
                 log: Callable[[str], None]):
        super().__init__(name="ps-history-watcher", daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.paused = paused
        self.stop_event = stop_event
        self.log = log
        self.path = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/PowerShell/PSReadLine/ConsoleHost_history.txt"
        self.offset = 0
        self._ready = False

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                if not self.cfg["capture"].get("terminal_history", True) or self.paused.is_set():
                    if self.path.exists():
                        self.offset = self.path.stat().st_size
                    self._ready = True
                    time.sleep(0.3)
                    continue
                if self.path.exists():
                    st = self.path.stat()
                    if not self._ready:
                        # Lines that predate this recording session are history,
                        # not commands executed now.
                        self.offset = st.st_size
                        self._ready = True
                    elif st.st_size > self.offset:
                        with open(self.path, "rb") as f:
                            f.seek(self.offset)
                            blob = f.read()
                        self.offset += len(blob)
                        for line in blob.decode("utf-8", errors="replace").splitlines():
                            cmd = line.strip()
                            if cmd:
                                self.emit({"ts": now_ms(), "source": "terminal", "type": "terminal.command",
                                           "shell": "PowerShell", "command": cmd[:4000], "cwd": None,
                                           "exit_code": None, "duration_ms": None, "method": "PSReadLine历史"})
                    elif st.st_size < self.offset:
                        self.offset = st.st_size
            except Exception as e:
                self.log(f"terminal history: {type(e).__name__}: {e}")
            time.sleep(0.25)
