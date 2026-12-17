from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .common import DATA, human_size, iso_local, now_ms
from .compiler import compile_data, connect
from .config import load_config
from .winobs import set_dpi_awareness


BG = "#0d131b"
PANEL = "#131b26"
PANEL2 = "#182331"
BORDER = "#263548"
FG = "#e4ebf3"
MUTED = "#8fa2b8"
ACCENT = "#4aa8bd"
SEL = "#214b5a"
EDIT_BG = "#0b1118"
FONT = "Microsoft YaHei UI"

CAT_COLORS = {"点击": "#9fc7e8", "输入": "#8fd4ff", "终端": "#ffd078", "文件": "#8fe0b6",
              "程序": "#e1b1ff", "窗口": "#c4cedb", "活动": "#7f91a6"}
ICONS = {"点击": "●", "输入": "⌨", "终端": ">_", "文件": "▤", "程序": "▶", "窗口": "▣", "活动": "∿"}


def _fmt_time(ts: int, ms: bool = True) -> str:
    dt = datetime.fromtimestamp(ts / 1000)
    return dt.strftime("%H:%M:%S") + (f".{ts%1000:03d}" if ms else "")


def _fmt_dur(ms: int) -> str:
    ms = max(0, int(ms))
    if ms < 1000:
        return f"{ms} ms"
    if ms < 60000:
        return f"{ms/1000:.1f} 秒"
    return f"{ms//60000} 分 {(ms%60000)//1000} 秒"


def fetch_actions(db_path: Path, day: str = "", category: str = "", query: str = "",
                  show_activity: bool = False, limit: int = 5000) -> list[sqlite3.Row]:
    db = connect(db_path)
    db.row_factory = sqlite3.Row
    where, args = [], []
    if day:
        where.append("day=?"); args.append(day)
    if category:
        where.append("category=?"); args.append(category)
    if not show_activity:
        where.append("category<>'活动'")
    if query.strip():
        q = "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(summary LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\' OR app LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR status LIKE ? ESCAPE '\\')")
        args += [q] * 5
    sql = "SELECT * FROM actions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY start_ts ASC, id ASC LIMIT ?"
    args.append(limit)
    rows = db.execute(sql, args).fetchall()
    db.close()
    return rows


class ActivityViewer(ttk.Frame):
    def __init__(self, parent, data_dir: Path | str, cfg: dict):
        super().__init__(parent, style="Root.TFrame")
        self.data_dir = Path(data_dir)
        self.cfg = cfg
        self.db_path = self.data_dir / "diary.sqlite3"
        self.rows: list[sqlite3.Row] = []
        self._by_id: dict[int, sqlite3.Row] = {}
        self._search_job = None
        self._build_ui()
        self.after(120, self.refresh)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        top = ttk.Frame(self, style="Panel.TFrame", padding=(18, 13, 18, 12))
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="操作纪要", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="  我干了啥", style="Muted.TLabel").pack(side="left", padx=(8, 18))
        self.var_day = tk.StringVar(value="今天")
        self.cb_day = ttk.Combobox(top, textvariable=self.var_day, state="readonly", width=14, font=(FONT, 10))
        self.cb_day.pack(side="left", padx=(0, 10))
        self.cb_day.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Label(top, text="搜索", style="Muted.TLabel").pack(side="left", padx=(4, 5))
        self.var_q = tk.StringVar()
        self.entry = tk.Entry(top, textvariable=self.var_q, width=34, bg=EDIT_BG, fg=FG, insertbackground=FG,
                              relief="flat", highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
                              font=(FONT, 10))
        self.entry.pack(side="left", ipady=5)
        self.var_q.trace_add("write", self._on_search_changed)
        ttk.Label(top, text="类型", style="Muted.TLabel").pack(side="left", padx=(10, 5))
        self.var_cat = tk.StringVar(value="全部")
        self.cb_cat = ttk.Combobox(top, textvariable=self.var_cat, state="readonly", width=8, font=(FONT, 10),
                                   values=["全部", "点击", "输入", "终端", "文件", "程序", "窗口", "活动"])
        self.cb_cat.pack(side="left", padx=(0, 8))
        self.cb_cat.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        self.var_activity = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="活动统计", variable=self.var_activity,
                        command=self.refresh).pack(side="left", padx=(4, 8))
        ttk.Button(top, text="整理并刷新", style="Accent.TButton", command=self.refresh).pack(side="right")

        # Thin accent strip gives the header a calm rhythm without decorative chrome.
        strip = tk.Frame(self, bg=ACCENT, height=2)
        strip.grid(row=1, column=0, sticky="ew")

        pane = ttk.Panedwindow(self, orient="horizontal")
        pane.grid(row=2, column=0, sticky="nsew", padx=12, pady=(10, 6))
        left = ttk.Frame(pane, style="Panel.TFrame")
        right = ttk.Frame(pane, style="Panel.TFrame", padding=(16, 13))
        pane.add(left, weight=11)
        pane.add(right, weight=7)

        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        cols = ("time", "cat", "dur", "app", "summary")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse", style="Diary.Treeview")
        heads = [("time", "时间", 96, "center"), ("cat", "类型", 66, "center"), ("dur", "耗时", 76, "e"),
                 ("app", "应用 / 窗口", 155, "w"), ("summary", "做了什么", 470, "w")]
        for c, text, width, anchor in heads:
            self.tree.heading(c, text=text, anchor=anchor)
            self.tree.column(c, width=width, minwidth=50, anchor=anchor, stretch=(c == "summary"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        for cat, col in CAT_COLORS.items():
            self.tree.tag_configure(cat, foreground=col)

        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=1)
        ttk.Label(right, text="事件详情", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.detail_title = tk.Text(right, height=3, wrap="word", bg=PANEL, fg=FG, relief="flat",
                                    font=(FONT, 14, "bold"), padx=0, pady=6, spacing1=2, spacing3=2,
                                    insertwidth=0, highlightthickness=0, selectbackground=SEL)
        self.detail_title.grid(row=1, column=0, sticky="ew")
        self.detail_status = tk.Label(right, text="", bg=PANEL2, fg="#8fd4ff", font=(FONT, 9),
                                      padx=9, pady=4, anchor="w", justify="left")
        self.detail_status.grid(row=2, column=0, sticky="ew", pady=(0, 9))
        self.detail_text = tk.Text(right, wrap="word", bg=EDIT_BG, fg="#d5dfeb", relief="flat",
                                   font=(FONT, 10), padx=13, pady=12, spacing1=3, spacing3=5,
                                   insertwidth=0, highlightthickness=1, highlightbackground=BORDER,
                                   selectbackground=SEL, selectforeground=FG)
        self.detail_text.grid(row=3, column=0, sticky="nsew")
        self.detail_text.tag_configure("h", foreground="#7fd0de", font=(FONT, 10, "bold"))
        self.detail_text.tag_configure("mono", font=("Cascadia Mono", 10), foreground="#e8edf4")
        self.detail_text.tag_configure("cmd", font=("Cascadia Mono", 10), foreground="#ffe09b")
        self.detail_text.tag_configure("muted", foreground=MUTED)
        btns = ttk.Frame(right, style="Panel.TFrame")
        btns.grid(row=4, column=0, sticky="ew", pady=(9, 0))
        self.btn_copy = ttk.Button(btns, text="复制详情", command=self.copy_detail)
        self.btn_copy.pack(side="left")
        self.btn_folder = ttk.Button(btns, text="打开所在文件夹", command=self.open_file_folder)
        self.btn_folder.pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="导出 HTML", command=self.export_html).pack(side="right")
        self._clear_detail("选择左侧一条动作，查看完整文本、命令、路径与文件状态。")

        footer = ttk.Frame(self, style="Root.TFrame", padding=(16, 2, 16, 7))
        footer.grid(row=3, column=0, sticky="ew")
        self.footer = ttk.Label(footer, text="", style="Muted.TLabel")
        self.footer.pack(side="left")

    def _set_exclusive_text(self, widget: tk.Text, text: str, tags=()) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text, tags)
        widget.configure(state="disabled")

    def _clear_detail(self, msg: str = "") -> None:
        self._set_exclusive_text(self.detail_title, msg or "", ("muted",))
        self.detail_title.configure(font=(FONT, 12))
        self.detail_status.configure(text="", bg=PANEL2)
        if msg:
            self._set_exclusive_text(self.detail_text, "这里只展示记录到的事实；没有视觉轨，不猜测未记录的屏幕内容。", ("muted",))
        else:
            self._set_exclusive_text(self.detail_text, "")
        self.btn_copy.configure(state="disabled")
        self.btn_folder.configure(state="disabled")
        self.current_path = None

    def _on_search_changed(self, *args) -> None:
        if self._search_job:
            self.after_cancel(self._search_job)
        self._search_job = self.after(260, self._do_query)

    def _do_query(self) -> None:
        self._search_job = None
        day_label = self.var_day.get()
        day = "" if day_label in ("全部日期", "") else day_label
        cat_label = self.var_cat.get()
        cat = "" if cat_label == "全部" else cat_label
        try:
            self.rows = fetch_actions(self.db_path, day, cat, self.var_q.get(), self.var_activity.get())
        except Exception as e:
            self.rows = []
            self.footer.configure(text=f"读取数据库失败：{e}")
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._by_id = {}
        for r in self.rows:
            self._by_id[int(r["id"])] = r
            dur = _fmt_dur(int(r["end_ts"] - r["start_ts"])) if r["end_ts"] is not None else ""
            apptxt = r["app"] or ""
            if r["category"] == "窗口":
                apptxt = r["app"] or "窗口"
            self.tree.insert("", "end", iid=str(r["id"]),
                             values=(_fmt_time(r["start_ts"]), f"{ICONS.get(r['category'],'·')} {r['category']}", dur, apptxt, r["summary"]),
                             tags=(r["category"],))
        active = sum(1 for r in self.rows if r["category"] not in ("活动",))
        self.footer.configure(text=f"显示 {len(self.rows)} 条动作   ·   数据目录 {self.data_dir}   ·   点击一行看完整记录；双击标题栏可复制")
        if self.rows:
            first = str(self.rows[0]["id"])
            self.tree.selection_set(first)
            self.tree.focus(first)
            self.tree.see(first)
            self._show(self.rows[0])
        else:
            self._clear_detail("这个范围里还没有纪要。")
        self.btn_copy.configure(state="normal")

    def refresh(self) -> None:
        try:
            compile_data(self.data_dir)
        except Exception as e:
            self.footer.configure(text=f"整理失败：{e}")
            return
        days = self._days()
        today = datetime.now().strftime("%Y-%m-%d")
        target = today if today in days else (days[0] if days else today)
        vals = ["全部日期"] + days
        self.cb_day.configure(values=vals)
        # Keep the user's selected day if it still exists; startup picks today.
        if self.var_day.get() not in vals or self.var_day.get() == "今天":
            self.var_day.set(today if today in days else (days[0] if days else today))
        self._do_query()

    def _days(self) -> list[str]:
        if not self.db_path.exists():
            return []
        try:
            db = connect(self.db_path)
            days = [r[0] for r in db.execute("SELECT DISTINCT day FROM actions ORDER BY day DESC").fetchall()]
            db.close()
            return days
        except Exception:
            return []

    def _on_select(self, event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        r = self._by_id.get(int(sel[0]))
        if r is not None:
            self._show(r)

    def _show(self, r: sqlite3.Row) -> None:
        self._set_exclusive_text(self.detail_title, r["summary"])
        self.detail_title.configure(font=(FONT, 14, "bold"))
        status = r["status"] or "已记录"
        self.detail_status.configure(text=f" {status}")
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        start, end = int(r["start_ts"]), int(r["end_ts"] or r["start_ts"])
        meta_lines = [f"时间  {iso_local(start)}" + (f"  →  {_fmt_time(end, ms=False)}" if end > start else ""),
                      f"耗时  {_fmt_dur(end - start)}    类型  {r['category']}    应用  {r['app'] or '—'}"]
        if r["title"]:
            meta_lines.append(f"窗口  {r['title']}")
        self.detail_text.insert("end", "\n".join(meta_lines) + "\n\n", ("muted",))
        cat = r["category"]
        detail = r["detail"] or ""
        if cat == "输入" and detail:
            self.detail_text.insert("end", "提交文本 / 完整内容\n", ("h",))
            self.detail_text.insert("end", detail + "\n", ("mono",))
        elif cat == "终端" and detail:
            self.detail_text.insert("end", "命令原文\n", ("h",))
            self.detail_text.insert("end", detail + "\n", ("cmd",))
        elif cat == "文件":
            self.detail_text.insert("end", "路径与文件状态\n", ("h",))
            self.detail_text.insert("end", detail + "\n", ("mono",))
            try:
                data = json.loads(r["data"] or "{}")
            except Exception:
                data = {}
            if data.get("src_path"):
                self.detail_text.insert("end", f"\n原路径  {data['src_path']}\n", ("mono",))
            if data.get("size") is not None:
                self.detail_text.insert("end", f"\n快照大小  {human_size(int(data['size']))}    SHA-256\n", ("muted",))
                self.detail_text.insert("end", f"{data.get('sha256') or '（未校验）'}\n", ("mono",))
            if data.get("frn"):
                self.detail_text.insert("end", f"\nNTFS 文件号  {data['frn']}\n", ("muted",))
        elif detail:
            self.detail_text.insert("end", "详情\n", ("h",))
            self.detail_text.insert("end", detail + "\n", ("mono" if cat == "点击" else ()))
        else:
            self.detail_text.insert("end", "（这条动作没有额外详情）\n", ("muted",))
        try:
            data = json.loads(r["data"] or "{}")
        except Exception:
            data = {}
        if cat in ("输入", "点击", "终端") and data:
            self.detail_text.insert("end", "\n原始结构字段\n", ("h",))
            if cat == "点击":
                self.detail_text.insert("end", f"坐标 ({data.get('x')}, {data.get('y')}) · {data.get('button','left')} 键 · 点击次数 {data.get('click_count',1)}\n", ("muted",))
                tgt = data.get("target") or {}
                if tgt:
                    self.detail_text.insert("end", f"控件  {tgt.get('type','')} / {tgt.get('name','')}\n")
                    self.detail_text.insert("end", f"自动化 ID  {tgt.get('automation_id') or '无'}\n", ("muted",))
                if data.get("parent_chain"):
                    self.detail_text.insert("end", "父级  " + " ← ".join((z.get("name") or z.get("type") or "?") for z in data["parent_chain"]) + "\n", ("muted",))
            elif cat == "输入":
                self.detail_text.insert("end", f"原因 {data.get('reason','—')} · 长度 {data.get('length','—')} · 脱敏 {data.get('redacted',False)}\n", ("muted",))
            else:
                self.detail_text.insert("end", f"工作目录 {data.get('cwd') or '未采集'} · 退出码 {data.get('exit_code') if data.get('exit_code') is not None else '未采集'} · 方式 {data.get('method','')}\n", ("muted",))
        self.detail_text.insert("end", "\n提示：文本、终端命令来自监控钩子；文件系统事件是事实，具体意味着“新建/保存/删除”仍需结合应用判断。\n", ("muted",))
        self.detail_text.configure(state="disabled")
        path = ""
        if cat == "文件":
            path = data.get("current_path") or data.get("path") or ""
        self.current_path = path if path and os.path.exists(path) else None
        self.btn_folder.configure(state="normal" if self.current_path else "disabled")

    def copy_detail(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        r = self._by_id.get(int(sel[0]))
        if not r:
            return
        txt = f"{r['summary']}\n状态：{r['status']}\n{r['detail']}"
        self.clipboard_clear()
        self.clipboard_append(txt)
        self.footer.configure(text="已复制到剪贴板。")

    def open_file_folder(self) -> None:
        if not self.current_path or not os.path.exists(self.current_path):
            return
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.current_path)])
        except Exception:
            os.startfile(os.path.dirname(self.current_path))

    def open_data_dir(self) -> None:
        try:
            os.startfile(str(self.data_dir))
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def open_config(self) -> None:
        from .common import CONFIG_PATH
        try:
            os.startfile(str(CONFIG_PATH))
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def export_html(self) -> None:
        if not self.rows:
            messagebox.showinfo("导出", "当前筛选结果为空。")
            return
        default = self.data_dir / "reports"
        default.mkdir(parents=True, exist_ok=True)
        path = default / f"操作纪要-{datetime.now().strftime('%Y%m%d-%H%M%S')}.html"
        esc = html.escape
        parts = ["<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>操作纪要</title>",
                 "<style>body{background:#0d131b;color:#e4ebf3;font:14px 'Microsoft YaHei UI',sans-serif;margin:28px}h1{color:#7fd0de}table{border-collapse:collapse;width:100%}td,th{padding:9px 10px;border-bottom:1px solid #263548;vertical-align:top;text-align:left}th{color:#8fa2b8}pre{white-space:pre-wrap;word-break:break-word;margin:0;font:12px Consolas,monospace}</style>",
                 f"<h1>操作纪要 · {esc(self.var_day.get())}</h1><p>搜索：{esc(self.var_q.get() or '无')} · 共 {len(self.rows)} 条</p>",
                 "<table><tr><th>时间</th><th>类型</th><th>应用</th><th>动作</th><th>详情</th><th>状态</th></tr>"]
        for r in self.rows:
            parts.append("<tr>" + "".join(f"<td>{v}</td>" for v in [
                esc(_fmt_time(r["start_ts"])), esc(r["category"]), esc(r["app"] or ""), esc(r["summary"]),
                "<pre>" + esc(r["detail"] or "") + "</pre>", esc(r["status"] or "")]) + "</tr>")
        parts.append("</table></html>")
        path.write_text("\n".join(parts), encoding="utf-8")
        self.footer.configure(text=f"已导出：{path}")
        messagebox.showinfo("导出完成", f"已导出 HTML：\n{path}")


def make_style(root: tk.Misc) -> None:
    root.configure(bg=BG)
    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except Exception:
        pass
    st.configure("Root.TFrame", background=BG)
    st.configure("Panel.TFrame", background=PANEL)
    st.configure("TLabel", background=PANEL, foreground=FG, font=(FONT, 10))
    st.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=(FONT, 9))
    st.configure("Title.TLabel", background=PANEL, foreground=FG, font=(FONT, 21, "bold"))
    st.configure("Section.TLabel", background=PANEL, foreground="#7fd0de", font=(FONT, 11, "bold"))
    st.configure("TButton", background=PANEL2, foreground=FG, bordercolor=BORDER, lightcolor=PANEL2,
                 darkcolor=PANEL2, padding=(10, 5), font=(FONT, 9))
    st.map("TButton", background=[("active", "#26374c"), ("disabled", PANEL)], foreground=[("disabled", "#5e7085")])
    st.configure("Accent.TButton", background="#1c6072", foreground="#f2fcff", bordercolor="#2f8599",
                 lightcolor="#1c6072", darkcolor="#1c6072")
    st.map("Accent.TButton", background=[("active", "#267b92")])
    st.configure("TCombobox", fieldbackground=EDIT_BG, background=PANEL2, foreground=FG, arrowcolor=FG,
                 bordercolor=BORDER, lightcolor=EDIT_BG, darkcolor=EDIT_BG, padding=5)
    st.map("TCombobox", fieldbackground=[("readonly", EDIT_BG)], foreground=[("readonly", FG)])
    root.option_add("*TCombobox*Listbox.background", PANEL2)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", SEL)
    st.configure("TCheckbutton", background=PANEL, foreground=MUTED, font=(FONT, 9), focuscolor=PANEL)
    st.map("TCheckbutton", background=[("active", PANEL)], indicatorcolor=[("selected", ACCENT), ("!selected", EDIT_BG)])
    st.configure("Diary.Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=30,
                 borderwidth=0, font=(FONT, 10))
    st.configure("Diary.Treeview.Heading", background=PANEL2, foreground=MUTED, relief="flat",
                 font=(FONT, 9), padding=(6, 9))
    st.map("Diary.Treeview.Heading", background=[("active", "#213146")])
    st.map("Diary.Treeview", background=[("selected", SEL)], foreground=[("selected", "#ffffff")])
    st.configure("TPanedwindow", background=BG)
    st.configure("Sash", sashthickness=6, gripcount=0, background=BG)
    st.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL, bordercolor=PANEL,
                 lightcolor=PANEL2, darkcolor=PANEL2, arrowcolor=MUTED, gripcount=0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ops_trace.viewer")
    ap.add_argument("--data-dir", default=str(DATA))
    args = ap.parse_args(argv)
    set_dpi_awareness()
    root = tk.Tk()
    root.title("操作纪要")
    root.geometry("1480x860")
    root.minsize(1080, 640)
    make_style(root)
    cfg = load_config()
    v = ActivityViewer(root, args.data_dir, cfg)
    v.pack(fill="both", expand=True)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
