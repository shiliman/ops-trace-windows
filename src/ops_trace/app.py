from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

import psutil

from . import __version__
from .common import DATA, ROOT, atomic_write_json, uid
from .config import load_config
from .viewer import ActivityViewer, BG, BORDER, FONT, MUTED, PANEL, make_style
from .winobs import set_dpi_awareness


def _make_tray_image():
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill="#132332", outline="#3d9bb3", width=3)
    d.line((17, 19, 47, 19), fill="#4aa8bd", width=3)
    for i, (y, x, col) in enumerate([(19, 23, "#8fd4ff"), (32, 38, "#8fe0b6"), (45, 29, "#ffd078")]):
        d.ellipse((x - 4, y - 4, x + 4, y + 4), fill=col)
        if i < 2:
            d.line((x, y + 4, [38, 29][i], [32, 45][i]), fill="#4d6b7c", width=2)
    return im


class ActivityApp(tk.Tk):
    def __init__(self, data_dir: Path | None = None):
        super().__init__()
        set_dpi_awareness()
        self.cfg = load_config()
        self.data_dir = Path(data_dir) if data_dir else DATA
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "collector_state.json"
        self.control_path = self.data_dir / "collector.control"
        self.title("操作纪要")
        self.geometry("1480x900")
        self.minsize(1120, 680)
        make_style(self)
        self.uiq: queue.Queue = queue.Queue()
        self.icon = None
        self._tray_ok = False
        self._closing = False
        self._build_toolbar()
        self.viewer = ActivityViewer(self, self.data_dir, self.cfg)
        self.viewer.grid(row=1, column=0, sticky="nsew")
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(150, self._poll_uiq)
        self.after(250, self.update_controls)
        self.after(900, self._start_tray)

    def _build_toolbar(self):
        bar = tk.Frame(self, bg="#0a1018", highlightthickness=0)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        bar.grid(row=0, column=0, sticky="ew")

        self.status_dot = tk.Label(bar, text="●", bg="#0a1018", fg=MUTED, font=(FONT, 13))
        self.status_dot.pack(side="left", padx=(18, 5), pady=8)
        self.lbl_state = tk.Label(bar, text="正在检查记录状态…", bg="#0a1018", fg="#dce7f1", font=(FONT, 10, "bold"))
        self.lbl_state.pack(side="left")
        self.lbl_detail = tk.Label(bar, text="", bg="#0a1018", fg=MUTED, font=(FONT, 9))
        self.lbl_detail.pack(side="left", padx=(12, 0))
        tk.Button(bar, text="退出应用", command=self.quit_app, bg="#172231", fg="#cbd8e6", activebackground="#26374c",
                  activeforeground="#ffffff", relief="flat", bd=0, highlightthickness=0, font=(FONT, 9),
                  padx=12, pady=5, cursor="hand2").pack(side="right", padx=(0, 14), pady=6)
        tk.Button(bar, text="整理并刷新", command=self.refresh, bg="#172231", fg="#cbd8e6", activebackground="#26374c",
                  activeforeground="#ffffff", relief="flat", bd=0, highlightthickness=0, font=(FONT, 9),
                  padx=12, pady=5, cursor="hand2").pack(side="right", padx=(0, 8), pady=6)
        self.btn_stop = tk.Button(bar, text="■ 停止记录", command=self.stop_recording, bg="#172231", fg="#ffb1a8",
                                  activebackground="#34272e", activeforeground="#ffffff", relief="flat", bd=0,
                                  highlightthickness=0, font=(FONT, 9), padx=12, pady=5, cursor="hand2")
        self.btn_stop.pack(side="right", padx=(0, 8), pady=6)
        self.btn_pause = tk.Button(bar, text="Ⅱ 暂停记录", command=self.toggle_pause, bg="#172231", fg="#ffd078",
                                   activebackground="#3a3325", activeforeground="#ffffff", relief="flat", bd=0,
                                   highlightthickness=0, font=(FONT, 9), padx=12, pady=5, cursor="hand2")
        self.btn_pause.pack(side="right", padx=(0, 8), pady=6)
        self.btn_start = tk.Button(bar, text="● 开始记录", command=self.start_recording, bg="#1c6072", fg="#f2fcff",
                                   activebackground="#267b92", activeforeground="#ffffff", relief="flat", bd=0,
                                   highlightthickness=0, font=(FONT, 9, "bold"), padx=14, pady=5, cursor="hand2")
        self.btn_start.pack(side="right", padx=(0, 8), pady=6)

    def _state(self) -> dict | None:
        try:
            if not self.state_path.exists():
                return None
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
            pid = int(st.get("pid") or 0)
            if st.get("state") == "stopped" or pid <= 0:
                return None
            if not psutil.pid_exists(pid):
                return None
            p = psutil.Process(pid)
            cmd = " ".join(p.cmdline()).lower()
            if "ops_trace.collector" not in cmd and "--collector-subprocess" not in cmd and "操作纪要" not in cmd:
                return None
            # Fresh heartbeat guard (collector writes every second).
            if int(st.get("heartbeat_ts") or 0) and int(time.time() * 1000) - int(st["heartbeat_ts"]) > 6000:
                return None
            return st
        except Exception:
            return None

    def update_controls(self) -> None:
        st = self._state()
        if st is None:
            self.status_dot.configure(fg="#66788c")
            self.lbl_state.configure(text="未在记录", fg="#9eafc1")
            self.lbl_detail.configure(text="  昨天的记录已留存；开始后只记录从现在起发生的新事件")
            self.btn_start.configure(state="normal", bg="#1c6072", fg="#f2fcff")
            self.btn_pause.configure(state="disabled", fg="#7b6a4b")
            self.btn_stop.configure(state="disabled", fg="#7d5b58")
        elif st.get("paused"):
            self.status_dot.configure(fg="#ffd078")
            self.lbl_state.configure(text="已暂停记录", fg="#ffd078")
            self.lbl_detail.configure(text=f"  会话 {st.get('session','')} · 暂停期间不采集，继续后接着写")
            self.btn_start.configure(state="disabled", fg="#6a94a0")
            self.btn_pause.configure(state="normal", text="▶ 继续记录", fg="#8fe0b6")
            self.btn_stop.configure(state="normal", fg="#ffb1a8")
        else:
            self.status_dot.configure(fg="#62d59b")
            self.lbl_state.configure(text="正在记录", fg="#8fe0b6")
            started = st.get("started_ts") or 0
            elapsed = max(0, int(time.time() - started / 1000))
            self.lbl_detail.configure(text=f"  会话 {st.get('session','')} · 已记录 {elapsed//60:02d}:{elapsed%60:02d} · 数据只存本机")
            self.btn_start.configure(state="disabled", fg="#6a94a0")
            self.btn_pause.configure(state="normal", text="Ⅱ 暂停记录", fg="#ffd078")
            self.btn_stop.configure(state="normal", fg="#ffb1a8")
        self.after(700, self.update_controls)

    def _check_started(self, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self._state() is not None:
                return True
            time.sleep(0.1)
        return False

    def start_recording(self) -> None:
        if self._state() is not None:
            return
        self.control_path.unlink(missing_ok=True)
        log_dir = self.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        flags = 0
        env = os.environ.copy()
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--collector-subprocess", "--data-dir", str(self.data_dir)]
        else:
            cmd = [sys.executable, "-m", "ops_trace.collector", "--data-dir", str(self.data_dir)]
            src = str(ROOT / "src")
            env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            fp = open(log_dir / "collector_stdio.log", "ab")
            subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=fp, stderr=subprocess.STDOUT,
                             creationflags=flags, close_fds=True)
            fp.close()
        except Exception as e:
            messagebox.showerror("无法开始记录", f"{type(e).__name__}: {e}")
            return
        self.lbl_state.configure(text="正在启动记录钩子…", fg="#9fc7e8")
        if not self._check_started():
            messagebox.showwarning("记录未启动", "采集进程没有在预期时间内就绪。请查看数据目录 logs/collector_stdio.log。")
        self.update_controls()

    def _send_control(self, command: str) -> bool:
        if self._state() is None:
            return False
        try:
            atomic_write_json(self.control_path, {"command": command, "id": uid("ctl-"), "ts": int(time.time() * 1000)})
            return True
        except Exception:
            return False

    def toggle_pause(self) -> None:
        st = self._state()
        if st is None:
            return
        self._send_control("resume" if st.get("paused") else "pause")
        self.after(350, self.update_controls)

    def stop_recording(self) -> None:
        st = self._state()
        if st is None:
            self.update_controls()
            return
        pid = int(st["pid"])
        self._send_control("stop")
        end = time.monotonic() + 5.0
        while time.monotonic() < end and psutil.pid_exists(pid):
            time.sleep(0.12)
        self.update_controls()
        self.after(300, self.refresh)

    def refresh(self) -> None:
        self.viewer.refresh()

    # ---- tray & window lifecycle -------------------------------------
    def _start_tray(self) -> None:
        try:
            import pystray
            icon = pystray.Icon("ops_trace", _make_tray_image(), "操作纪要",
                                menu=pystray.Menu(
                                    pystray.MenuItem("打开操作纪要", lambda icon, item: self.uiq.put("show"), default=True),
                                    pystray.MenuItem("开始记录", lambda icon, item: self.uiq.put("start")),
                                    pystray.MenuItem("暂停 / 继续", lambda icon, item: self.uiq.put("pause")),
                                    pystray.MenuItem("停止记录", lambda icon, item: self.uiq.put("stop")),
                                    pystray.MenuItem("整理并刷新", lambda icon, item: self.uiq.put("refresh")),
                                    pystray.Menu.SEPARATOR,
                                    pystray.MenuItem("退出应用", lambda icon, item: self.uiq.put("quit")),
                                ))
            icon.run_detached()
            self.icon = icon
            self._tray_ok = True
        except Exception:
            self._tray_ok = False

    def _poll_uiq(self) -> None:
        try:
            while True:
                cmd = self.uiq.get_nowait()
                if cmd == "show":
                    self.show_window()
                elif cmd == "start":
                    self.start_recording()
                elif cmd == "pause":
                    self.toggle_pause()
                elif cmd == "stop":
                    self.stop_recording()
                elif cmd == "refresh":
                    self.refresh()
                elif cmd == "quit":
                    self.quit_app()
                    return
        except queue.Empty:
            pass
        if not self._closing:
            self.after(150, self._poll_uiq)

    def show_window(self) -> None:
        try:
            self.deiconify(); self.lift()
            self.attributes("-topmost", True)
            self.after(180, lambda: self.attributes("-topmost", False))
            self.focus_force()
        except Exception:
            pass

    def on_close(self) -> None:
        if self._tray_ok:
            self.withdraw()
        else:
            self.quit_app()

    def quit_app(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            if self._state() is not None:
                self._send_control("stop")
                st = self._state()
                pid = int(st["pid"]) if st else 0
                end = time.monotonic() + 3.0
                while pid and time.monotonic() < end and psutil.pid_exists(pid):
                    time.sleep(0.1)
        except Exception:
            pass
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        try:
            self.destroy()
        except Exception:
            pass


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--collector-subprocess" in argv:
        argv.remove("--collector-subprocess")
        from .collector import main as collector_main
        return collector_main(argv)
    data_dir = None
    if "--data-dir" in argv:
        i = argv.index("--data-dir")
        data_dir = Path(argv[i + 1])
    app = ActivityApp(data_dir)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
