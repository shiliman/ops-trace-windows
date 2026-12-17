from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from .common import DATA, day_key, human_size, now_ms, safe_hash_file
from .config import load_config
from .winfiles import file_identity, path_for_frn


SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  eid TEXT PRIMARY KEY, ts INTEGER, t0 INTEGER, t1 INTEGER, session TEXT, source TEXT, type TEXT, raw TEXT);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, session TEXT, start_ts INTEGER, end_ts INTEGER,
  category TEXT, app TEXT, title TEXT, summary TEXT, detail TEXT, status TEXT, ref TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS ix_actions_day ON actions(day,start_ts);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, path_norm TEXT, path TEXT, current_path TEXT,
  start_ts INTEGER, end_ts INTEGER, pid INTEGER, app TEXT, size INTEGER, mtime_ns INTEGER,
  frn TEXT, volume_serial INTEGER, sha256 TEXT, hash_state TEXT, status TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_files_path ON files(path_norm);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(db_path), timeout=8)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


def ingest(db: sqlite3.Connection, spool_dir: Path) -> tuple[int, int]:
    total, added = 0, 0
    if not spool_dir.exists():
        return 0, 0
    for f in sorted(spool_dir.rglob("events-*.jsonl")):
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    total += 1
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    eid = e.get("eid")
                    if not eid:
                        continue
                    ts = int(e.get("ts") or 0)
                    cur = db.execute("INSERT OR IGNORE INTO events(eid,ts,t0,t1,session,source,type,raw) VALUES(?,?,?,?,?,?,?,?)",
                                     (eid, ts, e.get("t0"), e.get("t1"), e.get("session", ""), e.get("source", ""),
                                      e.get("type", ""), json.dumps(e, ensure_ascii=False, separators=(",", ":"))))
                    added += cur.rowcount
        except OSError:
            continue
    db.commit()
    return total, added


_STATUS = {"normal": "正常", "renamed": "已改名/移动", "modified": "内容已再变化", "missing": "缺失",
           "deleted": "已删除", "unverified": "存在但未校验"}


def _basename(path: str) -> str:
    try:
        return os.path.basename(path.rstrip("\\/")) or path
    except Exception:
        return path


def _fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "?"
    if ms < 1000:
        return f"{ms} ms"
    if ms < 60000:
        return f"{ms/1000:.1f} 秒"
    return f"{ms//60000} 分 {(ms%60000)//1000} 秒"


def _new_action(ts: int, category: str, summary: str, **kw) -> dict:
    d = {"start_ts": int(ts), "end_ts": int(ts), "category": category, "app": "", "title": "",
         "summary": summary, "detail": "", "status": "", "ref": "", "data": {}}
    d.update(kw)
    return d


def rebuild(db: sqlite3.Connection, max_hash_mb: int = 64) -> list[dict]:
    rows = db.execute("SELECT eid,ts,raw FROM events ORDER BY ts ASC, rowid ASC").fetchall()
    events = []
    for eid, ts, raw in rows:
        try:
            e = json.loads(raw)
            e["ts"] = int(e.get("ts") or ts)
            events.append(e)
        except Exception:
            continue
    actions: list[dict] = []
    hits = {}
    text_groups: dict[str, list[dict]] = defaultdict(list)
    process_actions: dict[int, dict] = {}
    open_actions: dict[str, dict] = {}
    last_file_by_path: dict[str, dict] = {}
    meta_by_path: dict[str, dict] = {}
    file_actions: list[dict] = []
    pending_clicks: list[tuple] = []

    for e in events:
        typ = e.get("type", "")
        ts = e["ts"]
        if typ == "ui.hit":
            hits[e.get("click_id")] = e
        elif typ == "input.text":
            ep = e.get("episode") or f"{e.get('pid')}-{ts}"
            text_groups[ep].append(e)
        elif typ == "process.start":
            pid = int(e.get("pid") or 0)
            name = e.get("app") or e.get("name") or "未知程序"
            a = _new_action(ts, "程序", f"启动 {name}", app=name, detail=e.get("exe", ""),
                            status="运行中", ref=f"pid:{pid}",
                            data={"pid": pid, "ppid": e.get("ppid"), "exe": e.get("exe", ""), "end_ts": None})
            actions.append(a)
            process_actions[pid] = a
        elif typ == "process.exit":
            pid = int(e.get("pid") or 0)
            name = e.get("name") or "程序"
            dur = e.get("duration_ms")
            stat = f"已退出 · 退出码 {e.get('exit_code')}" if e.get("exit_code") is not None else "已退出"
            if pid in process_actions:
                a = process_actions[pid]
                a["end_ts"] = ts
                a["status"] = stat
                a["data"]["exit_code"] = e.get("exit_code")
                a["data"]["end_ts"] = ts
                if dur is not None and a["end_ts"] >= a["start_ts"]:
                    a["status"] += f" · 运行 {_fmt_ms(a['end_ts'] - a['start_ts'])}"
            else:
                actions.append(_new_action(ts, "程序", f"关闭 {name}", app=name, detail=e.get("exe", ""),
                                           status=stat, ref=f"pid:{pid}", data={"pid": pid, "exit_code": e.get("exit_code")}))
        elif typ == "window.focus":
            app = e.get("process", "")
            title = e.get("title", "")
            actions.append(_new_action(ts, "窗口", (title or app or "未知窗口")[:200], app=app, title=title,
                                       detail=f"前台窗口 · {e.get('class','')} · hwnd {e.get('hwnd')}",
                                       ref=f"hwnd:{e.get('hwnd')}", data={"hwnd": e.get("hwnd"), "pid": e.get("pid"), "rect": e.get("rect")}))
        elif typ == "mouse.click":
            cid = e.get("click_id")
            h = hits.get(cid) or {}
            tgt = h.get("target") or {}
            resolved = bool(h.get("resolved")) and bool(tgt)
            name = (tgt.get("name") or "").strip() if resolved else ""
            tp = tgt.get("type") or "" if resolved else ""
            if resolved:
                label = (f"「{name[:80]}」" if name else (tp or "未命名控件"))
                summary = f"点击 {label}" + (f" · {tp}" if name and tp else "")
                status = "已定位界面控件"
            else:
                summary = f"点击 ({e.get('x')},{e.get('y')})"
                status = "仅记录坐标（未定位到控件）"
            if int(e.get("click_count") or 1) >= 2:
                summary = f"双击 " + summary[3:] if summary.startswith("点击 ") else summary
            a = _new_action(h.get("ts", ts) if resolved else ts, "点击", summary,
                                       end_ts=max(ts, int(h.get("ts") or ts)),
                                       app=h.get("app", ""), title=h.get("window_title", ""),
                                       detail=(f"控件类型：{tp}；自动化 ID：{tgt.get('automation_id','') or '无'}；"
                                               f"屏幕坐标：({e.get('x')},{e.get('y')})；按住 {e.get('hold_ms',0)} ms"),
                                       status=status, ref=str(cid or ""),
                                       data={"x": e.get("x"), "y": e.get("y"), "button": e.get("button"),
                                             "click_count": e.get("click_count", 1), "target": tgt,
                                             "parent_chain": h.get("parent_chain", [])})
            actions.append(a)
            if not resolved:
                pending_clicks.append((a, e, cid))
        elif typ == "mouse.drag":
            actions.append(_new_action(ts - int(e.get("duration_ms") or 0), "点击",
                                       f"拖动鼠标：({e.get('from_xy',[0,0])[0]},{e.get('from_xy',[0,0])[1]}) → ({e.get('to_xy',[0,0])[0]},{e.get('to_xy',[0,0])[1]})",
                                       end_ts=ts, detail=f"移动约 {e.get('distance_px')} px，按住 {e.get('duration_ms')} ms",
                                       status="界面动作", data=e))
        elif typ == "mouse.scroll":
            dy, dx = int(e.get("dy") or 0), int(e.get("dx") or 0)
            s = []
            if dy:
                s.append(f"{'向上' if dy > 0 else '向下'}滚 {abs(dy)} 格")
            if dx:
                s.append(f"{'向右' if dx > 0 else '向左'}滚 {abs(dx)} 格")
            actions.append(_new_action(ts - int(e.get("duration_ms") or 0), "点击", "滚轮：" + "、".join(s),
                                       end_ts=ts, detail=f"屏幕位置 ({e.get('x')},{e.get('y')})",
                                       status="界面动作", data=e))
        elif typ == "mouse.activity":
            actions.append(_new_action(e.get("t0", ts), "活动",
                                       f"鼠标移动活动：{e.get('moves')} 次位移，约 {e.get('distance_px')} px",
                                       end_ts=e.get("t1", ts), detail=f"区间聚合，不记录每一个轨迹点；持续 {_fmt_ms(e.get('duration_ms'))}",
                                       status="统计区间", data={k: e.get(k) for k in ("moves", "distance_px", "duration_ms", "from_xy", "to_xy")}))
        elif typ == "keyboard.activity":
            actions.append(_new_action(e.get("t0", ts), "活动",
                                       f"键盘活动：{e.get('presses')} 次按键（不记录字符）",
                                       end_ts=e.get("t1", ts), detail=f"只统计按键次数与时间；持续 {_fmt_ms(e.get('duration_ms'))}",
                                       status="统计区间", data={k: e.get(k) for k in ("presses", "duration_ms")}))
        elif typ == "terminal.command":
            cmd = str(e.get("command") or "")
            short = cmd.splitlines()[0] if cmd else "(空命令)"
            status = "命令原文（历史记录）"
            if e.get("exit_code") is not None:
                status = f"退出码 {e.get('exit_code')}"
            if e.get("duration_ms") is not None:
                status += f" · 耗时 {_fmt_ms(e.get('duration_ms'))}"
            actions.append(_new_action(ts, "终端", short[:180], end_ts=ts + int(e.get("duration_ms") or 0),
                                       app=e.get("host_app", "终端"), title=e.get("shell", "PowerShell"),
                                       detail=cmd, status=status, data={k: e.get(k) for k in ("cwd", "exit_code", "duration_ms", "shell", "method")}))
        elif typ.startswith("file."):
            path = e.get("path") or ""
            norm = os.path.normcase(os.path.abspath(path)) if path else ""
            if typ == "file.meta":
                if norm:
                    meta_by_path[norm] = e
                continue
            if typ == "file.open":
                a = _new_action(ts, "文件", f"打开文件 {_basename(path)[:120]}", app=e.get("app", ""),
                                detail=path, status="使用中/已打开", ref=e.get("open_id", ""),
                                data={"path": path, "pid": e.get("pid"), "method": e.get("method", ""), "duration_ms": None})
                actions.append(a)
                open_actions[e.get("open_id", "")] = a
                if norm:
                    last_file_by_path[norm] = a
                    file_actions.append(a)
            elif typ == "file.close":
                a = open_actions.get(e.get("open_id", ""))
                if a:
                    a["end_ts"] = ts
                    a["status"] = "已不再占用"
                    a["data"]["duration_ms"] = e.get("duration_ms")
                    a["detail"] = f"{path}；进程 {e.get('app','')} 打开约 {_fmt_ms(e.get('duration_ms'))}"
            else:
                action = typ.split(".", 1)[1]
                label = {"created": "新建文件", "modified": "修改/写入文件", "moved": "重命名/移动文件", "deleted": "删除文件"}.get(action, "文件事件")
                src = e.get("src_path", "")
                if action == "moved" and src:
                    summary = f"{label} {_basename(src)[:70]} → {_basename(path)[:70]}"
                    detail = f"{src} → {path}"
                else:
                    summary = f"{label} {_basename(path)[:100]}"
                    detail = path
                a = _new_action(e.get("t_first", ts), "文件", summary, end_ts=ts, detail=detail,
                                status="文件系统事件", data={"path": path, "src_path": src, "action": action, "count": e.get("count", 1)})
                actions.append(a)
                if norm:
                    last_file_by_path[norm] = a
                file_actions.append(a)

    # Final submitted text snapshots, one diary action per editing episode.
    # ui.hit is resolved asynchronously and may arrive after mouse.click.
    # Reconcile those late hits once the whole stream has been ingested.
    for a, e, cid in pending_clicks:
        h = hits.get(cid) or {}
        tgt = h.get("target") or {}
        if not (h.get("resolved") and tgt):
            continue
        name = (tgt.get("name") or "").strip()
        tp = tgt.get("type") or ""
        label = (f"「{name[:80]}」" if name else (tp or "未命名控件"))
        prefix = "双击 " if int(e.get("click_count") or 1) >= 2 else "点击 "
        a["summary"] = prefix + label + (f" · {tp}" if name and tp else "")
        a["status"] = "已定位界面控件"
        a["start_ts"] = int(h.get("ts") or e["ts"])
        a["app"] = h.get("app", "")
        a["title"] = h.get("window_title", "")
        a["detail"] = (f"控件类型：{tp}；自动化 ID：{tgt.get('automation_id','') or '无'}；"
                       f"屏幕坐标：({e.get('x')},{e.get('y')})；按住 {e.get('hold_ms',0)} ms")
        a["data"]["target"] = tgt
        a["data"]["parent_chain"] = h.get("parent_chain", [])

    for ep, lst in text_groups.items():
        lst.sort(key=lambda x: x["ts"])
        e = lst[-1]
        t0 = min(int(x["ts"]) for x in lst)
        if not e.get("redacted"):
            # If an earlier non-redacted snapshot in the same episode contains
            # more text (e.g. cleared/final shorter), prefer the latest non-empty.
            nonred = [x for x in lst if not x.get("redacted") and str(x.get("text", "")).strip()]
            if nonred:
                e = nonred[-1]
        app = e.get("app", "")
        title = e.get("window_title", "")
        ctl = e.get("control_name") or e.get("control_type") or "文本输入框"
        if e.get("redacted"):
            summary = f"输入了受保护文本（{ctl}）· 内容不记录"
            detail = "检测到密码类输入框。只记录发生过输入，不读取、不保存字符或长度。"
            status = "已脱敏"
            data = {"redacted": True, "control_type": e.get("control_type"), "control_name": ctl}
        else:
            text = str(e.get("text") or "")
            one = text.replace("\r", " ").replace("\n", " ")
            summary = f"输入文本（{ctl}）：{one[:110]}" + ("…" if len(one) > 110 else "")
            detail = text
            status = "提交文本快照"
            if e.get("truncated"):
                status += "（超长截断）"
            if e.get("reason") in ("enter", "cleared"):
                status = "按 Enter / 清空时提交的快照"
            else:
                status += f"（{e.get('reason','静默')}）"
            data = {"redacted": False, "length": e.get("length"), "truncated": e.get("truncated"),
                    "control_type": e.get("control_type"), "control_name": ctl, "automation_id": e.get("automation_id"),
                    "reason": e.get("reason"), "snapshots": len(lst)}
        actions.append(_new_action(t0, "输入", summary, end_ts=e["ts"], app=app, title=title,
                                   detail=detail, status=status, ref=ep, data=data))

    actions.sort(key=lambda a: (a["start_ts"], a["end_ts"]))

    # Resolve each file action against the real disk right now. Nothing is
    # guessed silently: every uncertain state gets its own explicit label.
    current_cache: dict[str, dict] = {}
    db.execute("DELETE FROM actions")
    db.execute("DELETE FROM files")
    file_rows = []
    for a in actions:
        if a["category"] != "文件":
            continue
        path = a["data"].get("path") or ""
        norm = os.path.normcase(os.path.abspath(path)) if path else ""
        m = meta_by_path.get(norm)
        act = a["data"].get("action") or ("open" if a["ref"].startswith("o-") else "")
        st_code = "unverified"
        current_path = path
        if act == "deleted":
            st_code = "deleted"
        elif act == "moved":
            st_code = "renamed" if os.path.exists(path) else "missing"
        elif path:
            cache = current_cache.get(norm)
            if cache is None:
                if os.path.exists(path):
                    try:
                        st = os.stat(path)
                        cache = {"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
                    except OSError:
                        cache = {"exists": False}
                else:
                    cache = {"exists": False}
                current_cache[norm] = cache
            if cache.get("exists"):
                if not m or m.get("hash_state") != "ok":
                    st_code = "unverified"
                elif cache["size"] == m.get("size") and cache["mtime_ns"] == m.get("mtime_ns"):
                    st_code = "normal"
                else:
                    digest, state = safe_hash_file(path, max_bytes=max_hash_mb * 1024 * 1024)
                    if state == "ok" and digest == m.get("sha256"):
                        st_code = "normal"
                    else:
                        st_code = "modified"
            else:
                resolved = None
                if m and m.get("frn"):
                    try:
                        drive = os.path.splitdrive(path)[0] or "C:"
                        resolved = path_for_frn(m["frn"], drive)
                    except Exception:
                        resolved = None
                if resolved and os.path.exists(resolved) and os.path.normcase(os.path.abspath(resolved)) != norm:
                    st_code = "renamed"
                    current_path = resolved
                else:
                    st_code = "missing"
        a["data"]["file_state"] = st_code
        if st_code in ("missing", "deleted"):
            a["status"] = _STATUS[st_code]
        elif st_code == "unverified":
            a["status"] = "存在但未校验" if os.path.exists(path) else "缺失"
        else:
            a["status"] = _STATUS[st_code]
        if m:
            a["data"].update({k: m.get(k) for k in ("size", "mtime_ns", "frn", "sha256", "hash_state")})
        if current_path != path:
            a["detail"] += f"；当前找到：{current_path}"
        file_rows.append((a, norm, m, st_code, current_path))

    for a in actions:
        day = day_key(a["start_ts"])
        db.execute("INSERT INTO actions(day,session,start_ts,end_ts,category,app,title,summary,detail,status,ref,data) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (day, "", int(a["start_ts"]), int(a["end_ts"]), a["category"], a.get("app", ""), a.get("title", ""),
                    a["summary"], a.get("detail", ""), a.get("status", ""), a.get("ref", ""),
                    json.dumps(a.get("data", {}), ensure_ascii=False, separators=(",", ":"))))
    for a, norm, m, st_code, current_path in file_rows:
        day = day_key(a["start_ts"])
        db.execute("INSERT INTO files(day,path_norm,path,current_path,start_ts,end_ts,pid,app,size,mtime_ns,frn,volume_serial,sha256,hash_state,status,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (day, norm, a["data"].get("path", ""), current_path, a["start_ts"], a["end_ts"], a["data"].get("pid"),
                    a.get("app", ""), (m or {}).get("size"), (m or {}).get("mtime_ns"), (m or {}).get("frn"),
                    (m or {}).get("volume_serial"), (m or {}).get("sha256"), (m or {}).get("hash_state"), st_code, a["detail"]))
    db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('last_compile_ts',?)", (str(now_ms()),))
    db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('event_count',?)", (str(len(events)),))
    db.commit()
    return actions


def compile_data(data_dir: Path | str, config_path: Path | str | None = None) -> dict:
    data = Path(data_dir)
    cfg = load_config(Path(config_path) if config_path else None)
    db = connect(data / "diary.sqlite3")
    total, added = ingest(db, data / "spool")
    actions = rebuild(db, max_hash_mb=int(cfg["privacy"].get("max_hash_mb", 64)))
    db.close()
    return {"events_seen": total, "new_events": added, "actions": len(actions),
            "categories": dict(Counter(a["category"] for a in actions)), "db": str(data / "diary.sqlite3")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ops_trace.compiler")
    ap.add_argument("--data-dir", default=str(DATA))
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    st = compile_data(args.data_dir, args.config)
    if args.json:
        print(json.dumps(st, ensure_ascii=False))
    else:
        print(f"纪要已整理：{st['actions']} 条动作，{st['events_seen']} 条原始事件。")
        for k, v in st["categories"].items():
            print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
