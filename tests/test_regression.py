"""Offline regression checks for the optimized recorder.

Run with:
    python -m unittest discover -s tests -v

The offline tests check the native snapshot/config code without injecting any
mouse or keyboard input.  The frozen desktop-evidence tests at the bottom need
the author's recorded evidence files (docs/e2e_evidence.json and
docs/perf_evidence.json) and are skipped automatically when those files are
not present in a checkout.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ops_trace import monitors  # noqa: E402
from ops_trace.config import DEFAULTS, load_config  # noqa: E402
from ops_trace.monitors import ProcessWatcher, _PROCESSENTRY32W  # noqa: E402
from ops_trace.winobs import UIAObserver  # noqa: E402


class TimingAndThresholds(unittest.TestCase):
    def test_optimized_polling_values_survive_config_merge(self):
        runtime = load_config(ROOT / "config.json")
        self.assertEqual(runtime["timing"], DEFAULTS["timing"])
        self.assertEqual(
            {k: runtime["timing"][k] for k in (
                "window_poll_ms", "process_poll_ms", "uia_poll_ms",
                "file_poll_ms", "usn_poll_ms")},
            {"window_poll_ms": 300, "process_poll_ms": 1200, "uia_poll_ms": 800,
             "file_poll_ms": 1600, "usn_poll_ms": 900},
        )
        self.assertEqual(runtime["files"]["max_polled_handles"], 450)
        self.assertEqual(runtime["files"]["max_polled_pids"], 3)


class NativeProcessSnapshot(unittest.TestCase):
    def setUp(self):
        self.watcher = ProcessWatcher(
            DEFAULTS, lambda event: None, monitors.threading.Event(),
            monitors.threading.Event(), lambda message: None,
        )

    def test_structure_size_and_handle_close(self):
        # 64-bit Windows PROCESSENTRY32W is 568 bytes; ctypes must respect
        # natural alignment around ULONG_PTR and WCHAR[260].
        self.assertEqual(ctypes.sizeof(_PROCESSENTRY32W), 568 if ctypes.sizeof(ctypes.c_void_p) == 8 else 556)
        self.assertEqual(_PROCESSENTRY32W._fields_[-1], ("szExeFile", ctypes.c_wchar * 260))
        real = ctypes.WinDLL("kernel32", use_last_error=True)
        real.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        real.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        real.CloseHandle.argtypes = [ctypes.c_void_p]
        real.CloseHandle.restype = ctypes.c_int
        calls = {"close": 0}

        class CountClose:
            def __init__(self, lib):
                self._lib = lib
                self.argtypes = None
                self.restype = None
            def __call__(self, handle):
                calls["close"] += 1
                return self._lib.CloseHandle(handle)

        class Counting:
            def __init__(self, lib):
                self._lib = lib
                self.CloseHandle = CountClose(lib)
            def __getattr__(self, name):
                return getattr(self._lib, name)

        with patch.object(monitors.ctypes, "WinDLL", return_value=Counting(real)):
            rows = self.watcher._snapshot()
        self.assertEqual(calls["close"], 1, "native snapshot handle must be closed exactly once")
        self.assertIn(os.getpid(), rows)
        self.assertGreater(len(rows), 20)
        me = rows[os.getpid()]
        self.assertEqual(set(me), {"pid", "ppid", "name", "exe", "create_time"})
        self.assertEqual(me["pid"], os.getpid())
        self.assertTrue(me["name"].lower().endswith(".exe"))
        # Fast path doesn't open applications: enrichment is separate.
        self.assertEqual((me["exe"], me["create_time"]), ("", 0))

    def test_failed_snapshot_falls_back_never_returns_empty(self):
        sentinel = {77: {"pid": 77, "ppid": 0, "name": "x.exe", "exe": "", "create_time": 0}}
        class Broken:
            def __init__(self, *args, **kwargs):
                self.CreateToolhelp32Snapshot = lambda *a: ctypes.c_void_p(-1).value
                self.Process32FirstW = lambda *a: 0
                self.Process32NextW = lambda *a: 0
                self.CloseHandle = lambda *a: 0
        with patch.object(monitors.ctypes, "WinDLL", Broken), \
             patch.object(self.watcher, "_snapshot_psutil", return_value=sentinel) as fallback:
            self.assertIs(self.watcher._snapshot(), sentinel)
            fallback.assert_called_once_with()

    def test_enrich_only_touches_requested_process(self):
        meta = {"pid": 1234, "name": "demo.exe", "exe": "", "create_time": 0}
        class FakeProc:
            def exe(self): return r"C:\demo\demo.exe"
            def create_time(self): return 1700000000.5
        with patch.object(monitors.psutil, "Process", return_value=FakeProc()):
            self.watcher._enrich(meta)
        self.assertEqual(meta["exe"], r"C:\demo\demo.exe")
        self.assertEqual(meta["create_time"], 1700000000500)


class DocumentCaptureScope(unittest.TestCase):
    def test_only_known_editable_document_apps_are_added(self):
        self.assertNotIn("Document", UIAObserver.TEXT_TYPES)
        self.assertIn("notepad.exe", UIAObserver.TEXT_DOCUMENT_APPS)
        self.assertNotIn("chrome.exe", UIAObserver.TEXT_DOCUMENT_APPS)
        self.assertNotIn("windowsterminal.exe", UIAObserver.TEXT_DOCUMENT_APPS)

    def test_document_edit_emits_only_changed_span_and_seeds_baseline(self):
        self.assertEqual(UIAObserver._inserted_text("existing file", "existing file + typed"), " + typed")
        self.assertEqual(UIAObserver._inserted_text("abcXdef", "abcYdef"), "Y")
        emitted = []
        obs = UIAObserver(DEFAULTS, emitted.append, monitors.queue.Queue(), monitors.queue.Queue(),
                          monitors.threading.Event(), lambda m: None)
        obs._committed["sig-doc"] = "existing file"
        obs._cand = {"type": "Document", "sig": "sig-doc", "dirty": True, "value": "existing file + typed",
                     "pid": 1, "app": "Notepad.exe", "title": "t", "episode": "ep",
                     "name": "文本编辑器", "automation_id": ""}
        obs._finalize("quiet_commit")
        self.assertEqual(emitted[-1]["text"], " + typed")
        self.assertEqual(emitted[-1]["length"], 8)
        self.assertEqual(obs._committed["sig-doc"], "existing file + typed")

    def test_process_watcher_falls_back_when_enumeration_fails_midway(self):
        sentinel = {77: {"pid": 77, "ppid": 0, "name": "x.exe", "exe": "", "create_time": 0}}
        watcher = ProcessWatcher(DEFAULTS, lambda e: None, monitors.threading.Event(), monitors.threading.Event(), lambda m: None)
        class Broken:
            def __init__(self, *a, **k):
                self.CreateToolhelp32Snapshot = lambda *x: 123
                self.Process32FirstW = lambda *x: 0
                self.Process32NextW = lambda *x: 0
                self.CloseHandle = lambda *x: 0
        with patch.object(monitors.ctypes, "WinDLL", Broken), patch.object(watcher, "_snapshot_psutil", return_value=sentinel) as fb:
            self.assertIs(watcher._snapshot(), sentinel)
            fb.assert_called_once()


@unittest.skipUnless((ROOT / "docs" / "e2e_evidence.json").is_file(),
                     "author-recorded desktop evidence is not included in this checkout")
class FrozenDesktopEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.evidence = json.loads((ROOT / "docs" / "e2e_evidence.json").read_text(encoding="utf-8"))

    def test_every_requested_category_reached_compiled_diary(self):
        c = self.evidence["compile"]
        self.assertEqual(c["events_seen"], c["new_events"])
        self.assertEqual(c["events_seen"], self.evidence["raw_event_count"])
        self.assertEqual(set(c["categories"]), {"窗口", "文件", "程序", "点击", "活动", "输入"})
        self.assertTrue(all(v > 0 for v in c["categories"].values()))
        self.assertGreaterEqual(c["actions"], 15)

    def test_notepad_typing_was_captured_as_committed_text(self):
        counts = self.evidence["raw_event_counts"]
        self.assertEqual(counts["uia.input.text"], 1)
        texts = [e for e in self.evidence["selected_events"] if e["type"] == "input.text"]
        self.assertEqual(len(texts), 1)
        e = texts[0]
        self.assertEqual(e["control_type"], "Document")
        self.assertEqual(e["app"], "Notepad.exe")
        self.assertEqual(e["reason"], "quiet_commit")
        self.assertFalse(e["redacted"])
        # Existing document text is baseline, never recorded as new input.
        self.assertEqual(e["text"], " 20261217")
        self.assertEqual(e["length"], 9)
        actions = [a for a in self.evidence["actions"] if a["category"] == "输入"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["detail"], " 20261217")
        self.assertIn("quiet_commit", actions[0]["status"])
        self.assertEqual(actions[0]["app"], "Notepad.exe")

    def test_real_input_and_process_events_are_present(self):
        counts = self.evidence["raw_event_counts"]
        self.assertEqual(counts["input.keyboard.activity"], 2)
        self.assertEqual(counts["input.mouse.click"], 1)
        self.assertGreaterEqual(counts["uia.ui.hit"], 1)
        hit = [e for e in self.evidence["selected_events"] if e["type"] == "ui.hit"]
        self.assertTrue(hit and any(e.get("resolved") is True for e in hit))
        self.assertGreaterEqual(counts["process.process.start"], 2)
        self.assertGreaterEqual(counts["process.process.exit"], 2)
        proc_actions = [a for a in self.evidence["actions"] if a["category"] == "程序"]
        self.assertTrue(any("Notepad.exe" in a["app"] for a in proc_actions))
        self.assertTrue(any("退出" in a["status"] for a in proc_actions))
        self.assertTrue(all("运行" in a["status"] for a in proc_actions if "退出" in a["status"]),
                        "exit duration metadata must survive to the compiled diary")

    def test_file_lifecycle_reached_compiled_diary(self):
        counts = self.evidence["raw_event_counts"]
        for typ in ("file.file.created", "file.file.modified", "file.file.moved", "file.file.deleted"):
            self.assertGreaterEqual(counts[typ], 1, typ)
        file_actions = [a for a in self.evidence["actions"] if a["category"] == "文件"]
        rows = [(a["start_ts"], a["summary"], a["detail"], a["data"]) for a in file_actions]
        blob = "\n".join(" | ".join(map(str, r)) for r in rows)
        self.assertIn("doc.txt", blob)
        self.assertIn("renamed.txt", blob)
        self.assertTrue(any("新建文件" in r[1] for r in rows))
        self.assertTrue(any("修改" in r[1] for r in rows))
        self.assertTrue(any("重命名" in r[1] or "移动" in r[1] for r in rows))
        self.assertTrue(any("删除" in r[1] for r in rows))

    def test_late_ui_hit_is_linked_to_compiled_click(self):
        clicks = [a for a in self.evidence["actions"] if a["category"] == "点击"]
        self.assertTrue(clicks)
        self.assertTrue(any(a["status"] == "已定位界面控件" and json.loads(a["data"]).get("target") for a in clicks))

    def test_performance_samples_arithmetic(self):
        perf = json.loads((ROOT / "docs" / "perf_evidence.json").read_text(encoding="utf-8"))
        old, new = perf["baseline_first_optimized"], perf["current"]
        self.assertEqual(old["n"], 32)
        self.assertEqual(new["n"], 28)
        self.assertAlmostEqual(old["avg_pct"], 8.278, places=3)
        self.assertAlmostEqual(new["avg_pct"], 3.776, places=3)
        self.assertLess(new["avg_pct"], 4.0)
        self.assertLessEqual(new["max_pct"], 15.0)
        self.assertGreater(old["avg_pct"] / new["avg_pct"], 2.0)
        self.assertEqual(new["exit"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
