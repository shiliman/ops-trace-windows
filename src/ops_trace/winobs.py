from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
from typing import Callable

import psutil
import uiautomation as auto
import win32gui
import win32process

from .common import now_ms, trim_middle, uid


Emit = Callable[[dict], None]


def set_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def window_info(hwnd: int | None = None) -> dict | None:
    try:
        if not hwnd:
            hwnd = win32gui.GetForegroundWindow()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        title = win32gui.GetWindowText(hwnd) or ""
        cls = win32gui.GetClassName(hwnd) or ""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        pname = ""
        try:
            pname = psutil.Process(pid).name()
        except Exception:
            pass
        return {"hwnd": int(hwnd), "pid": int(pid), "title": title, "class": cls,
                "process": pname, "rect": [int(l), int(t), int(r), int(b)]}
    except Exception:
        return None


def _rect_tuple(rect) -> list[int]:
    try:
        return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:
        try:
            return [int(x) for x in rect[:4]]
        except Exception:
            return [0, 0, 0, 0]


def describe_control(ctrl) -> dict:
    rect = _rect_tuple(ctrl.BoundingRectangle)
    try:
        rid = ":".join(str(x) for x in (ctrl.GetRuntimeId() or ()))
    except Exception:
        rid = ""
    try:
        is_pw = bool(ctrl.IsPassword)
    except Exception:
        is_pw = False
    return {
        "type": str(ctrl.ControlTypeName or "").replace("Control", ""),
        "name": str(ctrl.Name or "")[:240],
        "automation_id": str(ctrl.AutomationId or "")[:120],
        "class": str(ctrl.ClassName or "")[:120],
        "pid": int(ctrl.ProcessId or 0),
        "rect": rect,
        "runtime_id": rid,
        "is_password": is_pw,
    }


class UIAObserver(threading.Thread):
    """Resolve clicked controls and sample committed text from focused edit fields.

    It never installs a keyboard logger for characters. For password fields it
    never reads ValuePattern.Value; only a redacted placeholder may be logged."""

    TEXT_TYPES = {"Edit", "ComboBox"}
    # Windows 11 Notepad (and several rich-text editors) expose their editable
    # body as a UIA "Document" control rather than "Edit". Only allow this
    # broader type for known editable document apps so ordinary web pages or
    # console output are not mistaken for committed user input.
    TEXT_DOCUMENT_APPS = {"notepad.exe", "wordpad.exe", "write.exe", "winword.exe", "wps.exe"}

    def __init__(self, cfg: dict, emit: Emit, click_q: "queue.Queue", enter_q: "queue.Queue",
                 stop_event: threading.Event, log: Callable[[str], None]):
        super().__init__(name="uia-observer", daemon=True)
        self.cfg = cfg
        self.emit = emit
        self.click_q = click_q
        self.enter_q = enter_q
        self.stop_event = stop_event
        self.log = log
        self._cand: dict | None = None
        # Last value already committed for each control signature. Kept outside
        # the transient candidate so a retained edit box is not logged again
        # every quiet period after the first commit.
        self._committed: dict[str, str] = {}
        self._last_sig: str | None = None
        self._last_focus_emit = 0.0
        self._last_window: dict | None = None
        self._paused = threading.Event()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._finalize("paused")
            self._paused.set()
        else:
            self._paused.clear()

    def _protected(self, app: str, title: str) -> bool:
        pr = self.cfg["privacy"]
        if app.lower() in {x.lower() for x in pr["excluded_processes"]}:
            return True
        kws = [k.lower() for k in pr["excluded_title_keywords"] if k]
        return any(k in (title or "").lower() for k in kws)

    def _app_context(self, pid: int) -> tuple[str, str]:
        info = window_info()
        if info and (pid == 0 or info["pid"] == pid):
            self._last_window = info
            return info.get("process", ""), info.get("title", "")
        try:
            app = psutil.Process(pid).name() if pid else ""
        except Exception:
            app = ""
        title = self._last_window.get("title", "") if self._last_window else ""
        return app, title

    def _resolve_click(self, req: dict) -> None:
        if self._paused.is_set():
            return
        x, y = int(req["x"]), int(req["y"])
        base = {"ts": now_ms(), "source": "uia", "type": "ui.hit", "click_id": req["click_id"],
                "x": x, "y": y, "resolved": False}
        try:
            c = auto.ControlFromPoint(x, y)
            if c is None:
                self.emit(base)
                return
            chain = []
            cur = c
            for _ in range(9):
                if cur is None:
                    break
                inf = describe_control(cur)
                chain.append(inf)
                try:
                    parent = cur.GetParentControl()
                except Exception:
                    parent = None
                if parent is None:
                    break
                if parent.ControlTypeName == "PaneControl" and not parent.Name:
                    break
                cur = parent
            # Prefer the nearest named interactive/semantic target; fall back to
            # the deepest described control even if its name is blank.
            semantic = {"Button", "MenuItem", "TabItem", "ListItem", "TreeItem", "Hyperlink",
                        "Edit", "ComboBox", "Slider", "CheckBox", "RadioButton", "Spinner"}
            pick = None
            for inf in chain:
                if inf["name"].strip() and inf["type"] in semantic:
                    pick = inf
                    break
            if pick is None:
                for inf in chain:
                    if inf["name"].strip() and inf["type"] not in {"Pane", "Window"}:
                        pick = inf
                        break
            if pick is None:
                pick = chain[0]
            app, title = self._app_context(pick["pid"])
            # Window title may be sensitive (password manager/bank). Do not
            # persist it for excluded apps/titles.
            if self._protected(app, title):
                app, title = (app or "受保护应用"), "[标题已隐藏]"
            base.update({
                "resolved": True, "target": pick, "app": app, "window_title": title,
                "parent_chain": [{"type": z["type"], "name": z["name"][:100]} for z in chain[:4]],
                "is_password": pick["is_password"],
            })
        except Exception as e:
            base["error"] = type(e).__name__
        self.emit(base)

    @staticmethod
    def _inserted_text(old: str, new: str) -> str:
        """Return only the changed span for full-document snapshots.

        Rich-edit controls expose the whole document as Value, not keystrokes.
        A focused pre-existing file must therefore be seeded silently and later
        commits must contain only the inserted/replaced span, never the file.
        """
        p = 0
        lim = min(len(old), len(new))
        while p < lim and old[p] == new[p]:
            p += 1
        s = 0
        while s < min(len(old), len(new)) - p and old[len(old) - 1 - s] == new[len(new) - 1 - s]:
            s += 1
        return new[p:len(new) - s]

    def _finalize(self, reason: str) -> None:
        c = self._cand
        self._cand = None
        if not c or not c.get("dirty"):
            return
        val = c.get("value", "")
        if not val or not val.strip():
            return
        maxc = int(self.cfg["privacy"]["max_text_chars"])
        payload = val
        if c.get("type") == "Document":
            payload = self._inserted_text(str(self._committed.get(c.get("sig"), "")), val)
            if c.get("sig"):
                # The baseline is the complete current document in memory only,
                # so later edits can be diffed without persisting old contents.
                self._committed[c["sig"]] = val
            if not payload.strip():
                c["dirty"] = False
                c["emitted"] = ""
                return
        txt = payload[:maxc]
        self.emit({
            "ts": now_ms(), "source": "uia", "type": "input.text", "pid": c["pid"],
            "app": c["app"], "window_title": c["title"], "control_type": c["type"],
            "control_name": c["name"], "automation_id": c["automation_id"],
            "text": txt, "length": len(payload), "truncated": len(payload) > maxc,
            "redacted": False, "reason": reason, "episode": c["episode"],
        })
        c["dirty"] = False
        c["emitted"] = txt
        if c.get("sig") and c.get("type") != "Document":
            self._committed[c["sig"]] = val

    def _poll_focus(self) -> None:
        if self._paused.is_set():
            return
        try:
            ctrl = auto.GetFocusedControl()
        except Exception:
            ctrl = None
        if ctrl is None:
            self._finalize("no_focus")
            return
        try:
            inf = describe_control(ctrl)
        except Exception:
            self._finalize("control_gone")
            return
        app, title = self._app_context(inf["pid"])
        sig = f"{inf['pid']}|{inf['runtime_id']}|{inf['type']}"
        switched = sig != self._last_sig
        if switched:
            self._finalize("focus_changed")
            self._last_sig = sig
            if self.cfg["capture"].get("window_focus", True):
                prot = self._protected(app, title)
                self.emit({
                    "ts": now_ms(), "source": "uia", "type": "ui.focus",
                    "pid": inf["pid"], "app": "受保护应用" if prot else app,
                    "window_title": "[已隐藏]" if prot else title,
                    "control_type": inf["type"], "name": "[已隐藏]" if prot else inf["name"][:120],
                    "automation_id": "" if prot else inf["automation_id"], "rect": inf["rect"],
                })
        if not self.cfg["capture"].get("text_inputs", True):
            return
        is_editable_doc = (inf["type"] == "Document" and app.lower() in self.TEXT_DOCUMENT_APPS)
        if self._protected(app, title) or not (inf["type"] in self.TEXT_TYPES or is_editable_doc):
            if self._cand:
                self._finalize("left_text_control")
            return
        is_pw = bool(inf["is_password"])
        if is_pw:
            if not self._cand or self._cand.get("episode") != sig + "|pw":
                self._finalize("field_changed")
                ep = uid("txt-")
                self.emit({"ts": now_ms(), "source": "uia", "type": "input.text", "pid": inf["pid"],
                           "app": app, "window_title": title, "control_type": inf["type"],
                           "control_name": "密码输入框", "automation_id": inf["automation_id"],
                           "text": "", "length": None, "truncated": False, "redacted": True,
                           "reason": "password_field", "episode": ep})
                self._cand = {"episode": ep, "dirty": False, "value": "", "pid": inf["pid"],
                              "app": app, "title": title, "type": inf["type"], "name": "密码输入框",
                              "automation_id": inf["automation_id"], "is_pw": True}
            return
        try:
            vp = ctrl.GetValuePattern()
            val = str(vp.Value or "") if vp else ""
        except Exception:
            val = ""
        now = time.monotonic()
        if self._cand is None or self._cand.get("sig") != sig or self._cand.get("is_pw"):
            if self._cand:
                self._finalize("field_changed")
            if is_editable_doc and sig not in self._committed:
                # Opening/focusing an existing document is not typing. Seed its
                # contents as baseline and report only later changes.
                self._committed[sig] = val
            if val == "" and not (self._cand and self._cand.get("dirty")):
                # An emptied field (e.g. chat composer after Enter) means the
                # same text typed again later is a new, observable commit.
                self._committed.pop(sig, None)
            self._cand = {"episode": uid("txt-"), "sig": sig, "dirty": False, "value": "",
                          "last_change": now, "pid": inf["pid"], "app": app, "title": title,
                          "type": inf["type"], "name": inf["name"][:120],
                          "automation_id": inf["automation_id"], "is_pw": False,
                          "emitted": self._committed.get(sig, "")}
        cand = self._cand
        if val != cand.get("value", ""):
            if val == "" and cand.get("value", "").strip():
                # Many chat inputs clear immediately on Enter. Preserve the
                # last non-empty snapshot as a committed value.
                self._finalize("cleared")
                return
            cand["value"] = val
            cand["last_change"] = now
            cand["dirty"] = bool(val.strip()) and val != self._committed.get(sig, "")
            cand["app"], cand["title"] = app, title
        quiet = int(self.cfg["timing"]["text_quiet_ms"]) / 1000.0
        if cand.get("dirty") and now - cand.get("last_change", now) >= quiet:
            self._finalize("quiet_commit")

    def run(self) -> None:
        try:
            with auto.UIAutomationInitializerInThread():
                auto.SetGlobalSearchTimeout(0.45)
                next_poll = time.monotonic()
                while not self.stop_event.is_set():
                    try:
                        item = self.click_q.get_nowait()
                        if item.get("kind") == "click":
                            self._resolve_click(item)
                    except queue.Empty:
                        pass
                    enter = False
                    try:
                        while True:
                            self.enter_q.get_nowait()
                            enter = True
                    except queue.Empty:
                        pass
                    if enter and self._cand and not self._cand.get("is_pw"):
                        # Enter only commits a hint. Re-sample solely when the
                        # identical unprotected, non-password control is still
                        # focused; otherwise emit just the cached snapshot.
                        try:
                            ctrl = auto.GetFocusedControl()
                            inf = describe_control(ctrl) if ctrl is not None else None
                            if inf:
                                app, title = self._app_context(inf["pid"])
                                sig = f"{inf['pid']}|{inf['runtime_id']}|{inf['type']}"
                                safe = (sig == self._cand.get("sig")
                                        and not inf["is_password"]
                                        and not self._protected(app, title))
                                if safe:
                                    vp = ctrl.GetValuePattern()
                                    val = str(vp.Value or "") if vp else ""
                                    if val.strip():
                                        self._cand["value"] = val
                                        self._cand["dirty"] = val != self._committed.get(sig, "")
                                        self._cand["last_change"] = time.monotonic() - 999
                        except Exception:
                            pass
                        self._finalize("enter")
                    now = time.monotonic()
                    if now >= next_poll:
                        next_poll = now + int(self.cfg["timing"]["uia_poll_ms"]) / 1000.0
                        try:
                            self._poll_focus()
                        except Exception as e:
                            self.log(f"uia poll: {type(e).__name__}: {e}")
                    time.sleep(max(0.015, min(0.06, next_poll - time.monotonic())))
        except Exception as e:
            self.log(f"UIA observer stopped: {type(e).__name__}: {e}")
        finally:
            try:
                self._finalize("stop")
            except Exception:
                pass
