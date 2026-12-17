from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import queue
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

from . import __version__
from .common import DATA, JsonlWriter, atomic_write_json, new_session_id, now_ms
from .config import load_config
from .filetrack import FileEventCoalescer, HandleFileWatcher, MetaScheduler
from .monitors import (DirectoryWatcher, InputMonitor, ProcessWatcher, TerminalHistoryWatcher,
                       WindowWatcher)
from .winobs import UIAObserver, set_dpi_awareness


class Collector:
    def __init__(self, cfg: dict, data_dir: Path, duration: float | None = None,
                 no_single_instance: bool = False):
        self.cfg = cfg
        self.data_dir = Path(data_dir).resolve()
        self.spool_dir = self.data_dir / "spool"
        self.log_dir = self.data_dir / "logs"
        self.state_path = self.data_dir / "collector_state.json"
        self.control_path = self.data_dir / "collector.control"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.session = new_session_id()
        self.writer = JsonlWriter(self.spool_dir, "events", self.session)
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.click_q: queue.Queue = queue.Queue(maxsize=256)
        self.enter_q: queue.Queue = queue.Queue(maxsize=64)
        self._counter = 0
        self._counter_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._control_sig = None
        self._mutex = None
        self._no_single = no_single_instance
        self._duration = duration
        self._started_mono = time.monotonic()
        self._started_ts = now_ms()
        self._last_heartbeat = 0.0
        self.started = False

    def log(self, msg: str) -> None:
        try:
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
            with self._log_lock:
                with open(self.log_dir / "collector.log", "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass

    def emit(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        if event.get("source") == "fs" and event.get("type") == "fs.event":
            if self.coalescer is not None:
                self.coalescer.add(event)
            return
        with self._counter_lock:
            self._counter += 1
            n = self._counter
        event.setdefault("ts", now_ms())
        event["ts"] = int(event["ts"])
        event["session"] = self.session
        event["eid"] = f"{self.session}-{n}"
        if event.get("source") == "file" and event.get("type") in ("file.created", "file.modified", "file.moved"):
            p = event.get("path")
            if p and getattr(self, "meta", None) is not None:
                self.meta.schedule(p)
        self.writer.write(event)

    def _claim_single_instance(self) -> bool:
        if self._no_single:
            return True
        name = "Local\\OpsTraceCollector-" + hashlib.sha1(str(self.data_dir).lower().encode()).hexdigest()[:12]
        k32 = ctypes.windll.kernel32
        h = k32.CreateMutexW(None, False, name)
        if not h:
            return True
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False
        self._mutex = h
        return True

    def _write_state(self, state: str) -> None:
        try:
            atomic_write_json(self.state_path, {
                "pid": os.getpid(), "session": self.session, "started_ts": self._started_ts,
                "state": state, "paused": self.paused.is_set(), "version": __version__,
                "data_dir": str(self.data_dir), "heartbeat_ts": now_ms(),
            })
        except Exception as e:
            self.log(f"state write: {e}")

    def _apply_control(self) -> None:
        try:
            if not self.control_path.exists():
                return
            raw = self.control_path.read_text(encoding="utf-8").strip()
            if not raw or raw == self._control_sig:
                return
            self._control_sig = raw
            cmd = json.loads(raw).get("command", "")
        except Exception as e:
            self.log(f"control parse: {e}")
            return
        if cmd == "pause" and not self.paused.is_set():
            self._enter_pause()
        elif cmd == "resume" and self.paused.is_set():
            self.paused.clear()
            if self.uia:
                self.uia.set_paused(False)
            self._write_state("recording")
            self.log("resumed")
        elif cmd == "stop":
            self.stop_event.set()

    def _enter_pause(self) -> None:
        if self.input:
            self.input.tick()
        if self.coalescer:
            self.coalescer.flush()
        if self.meta:
            self.meta.flush()
        if self.uia:
            self.uia.set_paused(True)
        self.paused.set()
        self._write_state("paused")
        self.log("paused")

    def start(self) -> bool:
        if not self._claim_single_instance():
            self.log("another collector is already running for this data directory")
            return False
        set_dpi_awareness()
        self.uia = None
        self.input = None
        self.coalescer = FileEventCoalescer(self.cfg, self.emit)
        self.meta = MetaScheduler(self.cfg, self.emit, self.log)
        self._write_state("starting")
        self.log(f"starting session={self.session} pid={os.getpid()} data={self.data_dir}")
        self.emit({"ts": now_ms(), "source": "system", "type": "session.start",
                   "version": __version__, "pid": os.getpid(), "data_dir": str(self.data_dir)})
        if self.cfg["capture"].get("uia_targets", True) or self.cfg["capture"].get("text_inputs", True):
            self.uia = UIAObserver(self.cfg, self.emit, self.click_q, self.enter_q,
                                   self.stop_event, self.log)
            self.uia.start()
        self.input = InputMonitor(self.cfg, self.emit, self.click_q, self.enter_q,
                                  self.paused, self.log)
        self.input.start()
        self.window = WindowWatcher(self.cfg, self.emit, self.paused, self.stop_event, self.log)
        self.window.start()
        self.processes = ProcessWatcher(self.cfg, self.emit, self.paused, self.stop_event, self.log)
        self.processes.start()
        self.dirwatch = DirectoryWatcher(self.cfg, self.emit, self.paused, self.log)
        self.dirwatch.start()
        self.handles = HandleFileWatcher(self.cfg, self.emit, self.meta.schedule,
                                         self.paused, self.stop_event, self.log)
        self.handles.start()
        self.history = TerminalHistoryWatcher(self.cfg, self.emit, self.paused, self.stop_event, self.log)
        self.history.start()
        self.started = True
        self._write_state("recording")
        return True

    def run(self) -> int:
        def on_signal(signum, frame):
            self.stop_event.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, on_signal)
            except Exception:
                pass
        if not self.start():
            return 2
        try:
            while not self.stop_event.is_set():
                now = time.monotonic()
                self._apply_control()
                if not self.paused.is_set():
                    self.input.tick()
                    self.coalescer.tick()
                    self.meta.tick()
                if now - self._last_heartbeat >= 1.0:
                    self._last_heartbeat = now
                    self._write_state("paused" if self.paused.is_set() else "recording")
                if self._duration is not None and now - self._started_mono >= self._duration:
                    self.log("duration budget reached")
                    break
                time.sleep(0.12)
        except KeyboardInterrupt:
            pass
        except Exception as e:
            self.log("RUN ERROR " + repr(e) + "\n" + traceback.format_exc())
            return 1
        finally:
            self.shutdown()
        return 0

    def shutdown(self) -> None:
        if not self.started:
            return
        self.log("shutting down")
        if self.input:
            try:
                self.input.stop()
            except Exception:
                pass
        self.paused.set()
        if self.uia:
            try:
                self.uia.set_paused(True)
                self.uia.join(timeout=1.5)
            except Exception:
                pass
        try:
            self.coalescer.flush()
            self.meta.flush()
        except Exception:
            pass
        # Give the hash worker a short chance to write pending metadata.
        time.sleep(0.35)
        try:
            self.dirwatch.stop()
        except Exception:
            pass
        self.stop_event.set()
        for t in (getattr(self, "window", None), getattr(self, "processes", None),
                  getattr(self, "handles", None), getattr(self, "history", None)):
            try:
                if t:
                    t.join(timeout=1.0)
            except Exception:
                pass
        self.emit({"ts": now_ms(), "source": "system", "type": "session.stop", "version": __version__})
        self.writer.close()
        self._write_state("stopped")
        self.started = False
        self.log("stopped")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ops_trace.collector")
    ap.add_argument("--config", help="config.json 路径（默认：程序目录下的 config.json）")
    ap.add_argument("--data-dir", help="数据目录（默认：程序目录下的 data）")
    ap.add_argument("--duration", type=float, default=None, help="只记录指定秒数，自检/演示用")
    ap.add_argument("--no-single-instance", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    cfg_path = Path(args.config) if args.config else None
    cfg = load_config(cfg_path)
    data = Path(args.data_dir) if args.data_dir else DATA
    data.mkdir(parents=True, exist_ok=True)
    col = Collector(cfg, data, duration=args.duration, no_single_instance=args.no_single_instance)
    return col.run()


if __name__ == "__main__":
    raise SystemExit(main())
