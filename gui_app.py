#!/usr/bin/env python3
"""百度网盘批量转存 GUI。"""
from __future__ import annotations

import csv
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import browser_login
import gui_state
from gui_link_loader import load_links
from gui_transfer import TransferWorker

DB_PATH = Path(__file__).resolve().with_name("gui_state.db")


class BrowserLoginDialog(tk.Toplevel):
    def __init__(self, app: "App"):
        super().__init__(app)
        self.app = app
        self.title("浏览器登录百度网盘")
        self.geometry("460x190")
        self.resizable(False, False)
        self.status_var = tk.StringVar(value="正在打开浏览器...")
        label = ttk.Label(
            self, textvariable=self.status_var, wraplength=420,
            padding=(18, 20), justify=tk.LEFT,
        )
        label.pack(fill=tk.X)
        ttk.Label(
            self,
            text="请在浏览器中登录百度网盘，登录成功后会自动完成。",
            foreground="#6e7781", padding=(18, 0, 18, 12),
        ).pack(fill=tk.X)
        ttk.Button(self, text="取消", command=self.cancel).pack(pady=(0, 12))
        self.queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.after(150, self._poll)
        self.protocol("WM_DELETE_WINDOW", self.cancel)

    def _run(self) -> None:
        try:
            browser_login.login_with_browser(self.queue, self.cancel_event)
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", str(exc)))

    def _poll(self) -> None:
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, value = self.queue.get_nowait()
                if kind == "status":
                    self.status_var.set(str(value))
                elif kind == "done":
                    self.app.set_cookie(str(value))
                    self.status_var.set("登录成功")
                    messagebox.showinfo("登录成功", "百度网盘登录成功", parent=self)
                    self.destroy()
                    return
                elif kind == "error":
                    messagebox.showerror("登录失败", str(value), parent=self)
                    self.destroy()
                    return
        except queue.Empty:
            pass
        self.after(200, self._poll)

    def cancel(self) -> None:
        self.cancel_event.set()
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("百度网盘批量转存")
        self.geometry("1280x820")
        self.minsize(1000, 640)
        self.db_path = str(DB_PATH)
        self.conn = gui_state.connect(self.db_path)
        self.cookie = ""
        self.worker: TransferWorker | None = None
        self.stop_event: threading.Event | None = None
        self.skip_event: threading.Event | None = None
        self.event_queue: queue.Queue = queue.Queue()
        self.running = False
        self.ip_warned = False
        self.abnormal_stopped = False
        self.login_dialog: BrowserLoginDialog | None = None
        self.status_var = tk.StringVar(value="就绪")
        self.login_var = tk.StringVar(value="未登录")
        self.summary_var = tk.StringVar(value="")
        self.base_dir_var = tk.StringVar(value="/批量转存")
        self.batch_size_var = tk.IntVar(value=500)
        self._build_ui()
        self.reload_table()
        self.after(100, self.poll_events)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        top = ttk.Frame(self, padding=(12, 10))
        top.pack(fill=tk.X)
        ttk.Label(top, text="百度网盘批量转存", font=("Microsoft YaHei UI", 14, "bold")).pack(side=tk.LEFT)
        ttk.Button(top, text="导入链接", command=self.import_file).pack(side=tk.LEFT, padx=(20, 6))
        ttk.Button(top, text="浏览器登录", command=self.open_browser_login).pack(side=tk.LEFT, padx=6)
        self.clear_btn = ttk.Button(top, text="清空导入", command=self.clear_imports)
        self.clear_btn.pack(side=tk.LEFT, padx=6)
        self.login_label = ttk.Label(top, textvariable=self.login_var, foreground="#cf222e")
        self.login_label.pack(side=tk.LEFT, padx=(12, 0))

        cfg = ttk.Frame(self, padding=(12, 0))
        cfg.pack(fill=tk.X)
        ttk.Label(cfg, text="保存根目录").pack(side=tk.LEFT)
        ttk.Entry(cfg, textvariable=self.base_dir_var, width=24).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(cfg, text="每批链接数").pack(side=tk.LEFT)
        ttk.Spinbox(cfg, from_=1, to=2000, textvariable=self.batch_size_var, width=8).pack(side=tk.LEFT, padx=(6, 16))
        self.start_btn = ttk.Button(cfg, text="开始 / 继续", command=self.start_transfer)
        self.start_btn.pack(side=tk.LEFT, padx=(4, 6))
        self.stop_btn = ttk.Button(cfg, text="停止", command=self.stop_transfer, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        self.skip_btn = ttk.Button(cfg, text="跳过当前", command=self.skip_current, state=tk.DISABLED)
        self.skip_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(cfg, text="重试未完成", command=self.retry_unfinished).pack(side=tk.LEFT, padx=6)
        ttk.Button(cfg, text="导出结果", command=self.export_results).pack(side=tk.LEFT, padx=6)

        ttk.Label(self, textvariable=self.summary_var, padding=(12, 6)).pack(fill=tk.X)

        table_frame = ttk.Frame(self, padding=(12, 0))
        table_frame.pack(fill=tk.BOTH, expand=True)
        columns = ("key", "pwd", "status", "detail", "files", "dest", "source_rows")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")
        headings = {
            "key": ("分享 Key", 180),
            "pwd": ("提取码", 70),
            "status": ("状态", 100),
            "detail": ("说明", 360),
            "files": ("文件数", 80),
            "dest": ("目标目录", 300),
            "source_rows": ("原表行号", 90),
        }
        for col, (text, width) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=tk.W, stretch=False)
        yscroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        xscroll = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        colors = {
            "转存成功": "#1a7f37",
            "链接失效": "#cf222e",
            "密码错误": "#bf8700",
            "IP被屏蔽": "#a40e26",
            "失败": "#cf222e",
            "部分成功": "#8250df",
            "检测中": "#0969da",
            "转存中": "#0969da",
            "已跳过": "#6e7781",
            "提取码不完整": "#bf8700",
            "仅目录": "#bf8700",
            "文件不全": "#bf8700",
            "目录不存在": "#cf222e",
        }
        for tag, color in colors.items():
            self.tree.tag_configure(tag, foreground=color)

        ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4)).pack(fill=tk.X)

    def row_values(self, item: dict) -> tuple:
        files = item.get("files_ok") or 0
        exists = item.get("files_exists") or 0
        failed = item.get("files_failed") or 0
        file_text = str(files)
        if exists or failed:
            file_text = f"{files}/{files + exists + failed}"
        return (
            item.get("key", ""),
            item.get("pwd", ""),
            item.get("status", ""),
            item.get("detail", ""),
            file_text,
            item.get("dest", ""),
            item.get("source_rows", ""),
        )

    def reload_table(self) -> None:
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        items = gui_state.load_items(self.conn)
        for item in items:
            self.tree.insert(
                "", tk.END, iid=item["key"], values=self.row_values(item),
                tags=(item.get("status", ""),),
            )
        self.update_summary()

    def upsert_row(self, key: str) -> None:
        item = gui_state.get_item(self.conn, key)
        if not item:
            return
        values = self.row_values(item)
        if self.tree.exists(key):
            self.tree.item(key, values=values, tags=(item.get("status", ""),))
        else:
            self.tree.insert("", tk.END, iid=key, values=values, tags=(item.get("status", ""),))
        self.update_summary()

    def update_summary(self) -> None:
        counts = gui_state.counts(self.conn)
        total = sum(counts.values())
        success = counts.get("转存成功", 0)
        invalid = counts.get("链接失效", 0)
        wrong = counts.get("密码错误", 0)
        failed = counts.get("失败", 0) + counts.get("部分成功", 0)
        skipped = counts.get("已跳过", 0) + counts.get("提取码不完整", 0)
        pending = (total - success - invalid - wrong - counts.get("空分享", 0)
                   - failed - skipped)
        self.summary_var.set(
            f"总计 {total} | 成功 {success} | 失效 {invalid} | 密码错误 {wrong} | "
            f"失败/部分 {failed} | 跳过 {skipped} | "
            f"待处理/其他 {max(0, pending)}"
        )

    def import_file(self) -> None:
        if self.running:
            messagebox.showinfo("提示", "请先停止当前任务后再导入")
            return
        path = filedialog.askopenfilename(
            title="导入链接文件",
            filetypes=[
                ("所有支持格式", "*.csv *.tsv *.txt *.xlsx *.xlsm"),
                ("CSV", "*.csv"), ("TSV", "*.tsv"), ("TXT", "*.txt"),
                ("Excel", "*.xlsx *.xlsm"), ("所有文件", "*.*"),
            ],
        )
        if not path:
            return
        self.status_var.set("正在读取文件...")
        self.update_idletasks()
        try:
            items, errors = load_links(path)
            if not items:
                raise RuntimeError("没有读到有效链接")
            gui_state.upsert_items(self.conn, items)
            self.reload_table()
            msg = f"导入成功：{len(items)} 条唯一链接"
            if errors:
                msg += f"，{len(errors)} 行解析失败"
            self.status_var.set(msg)
            messagebox.showinfo("导入完成", msg)
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"导入失败: {exc}")
            messagebox.showerror("导入失败", str(exc))

    def open_browser_login(self) -> None:
        if self.login_dialog is not None and self.login_dialog.winfo_exists():
            self.login_dialog.lift()
            return
        self.login_dialog = BrowserLoginDialog(self)

    def clear_imports(self) -> None:
        if self.running:
            messagebox.showinfo("提示", "请先停止当前任务")
            return
        if not messagebox.askyesno(
            "确认清空",
            "将清空已导入的全部链接、状态和断点进度，确定继续？",
        ):
            return
        count = gui_state.clear_items(self.conn)
        progress_dir = Path(self.db_path).with_suffix("").parent / "progress"
        if progress_dir.exists():
            for file in progress_dir.glob("*.json"):
                try:
                    file.unlink()
                except OSError:
                    pass
        self.reload_table()
        self.update_summary()
        self.status_var.set(f"已清空 {count} 条导入记录")

    def set_cookie(self, cookie: str) -> None:
        self.cookie = cookie
        self.login_var.set("已登录")
        self.login_label.configure(foreground="#1a7f37")

    def start_transfer(self) -> None:
        if self.running:
            return
        if not self.cookie:
            messagebox.showinfo("需要登录", "请先登录百度网盘")
            self.open_browser_login()
            return
        if not gui_state.load_items(self.conn):
            messagebox.showinfo("没有数据", "请先导入 CSV/TSV/XLSX 文件")
            return
        raw_base = self.base_dir_var.get().strip() or "/批量转存"
        base_dir = "/" + raw_base.strip("/")
        if base_dir == "/":
            messagebox.showerror("参数错误", "保存根目录不能是 /，请指定一个子目录")
            return
        try:
            root_batch_size = int(self.batch_size_var.get())
        except (tk.TclError, ValueError):
            messagebox.showerror("参数错误", "每批链接数需为 1..2000 的整数")
            return
        if root_batch_size < 1 or root_batch_size > 2000:
            messagebox.showerror("参数错误", "每批链接数需在 1..2000 之间")
            return
        self.stop_event = threading.Event()
        self.skip_event = threading.Event()
        self.event_queue = queue.Queue()
        self.worker = TransferWorker(
            cookie=self.cookie,
            db_path=self.db_path,
            base_dir=base_dir,
            root_batch_size=root_batch_size,
            stop_event=self.stop_event,
            skip_event=self.skip_event,
            event_queue=self.event_queue,
        )
        self.running = True
        self.ip_warned = False
        self.abnormal_stopped = False
        self.start_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.skip_btn.config(state=tk.NORMAL)
        self.status_var.set("开始转存...")
        self.worker.start()

    def stop_transfer(self) -> None:
        if self.stop_event:
            self.stop_event.set()
        if self.running:
            self.status_var.set("正在停止...")

    def skip_current(self) -> None:
        if self.skip_event:
            self.skip_event.set()
            self.status_var.set("正在跳过当前链接...")

    def retry_unfinished(self) -> None:
        if self.running:
            messagebox.showinfo("提示", "请先停止当前任务")
            return
        statuses = (
            "失败", "部分成功", "IP被屏蔽", "已停止", "登录失效",
            "检测中", "转存中", "已跳过", "提取码不完整",
            "仅目录", "文件不全", "目录不存在",
        )
        count = gui_state.reset_items(self.conn, statuses)
        self.reload_table()
        self.status_var.set(f"已重置 {count} 条未完成记录")

    def export_results(self) -> None:
        path = filedialog.asksaveasfilename(
            title="导出结果", defaultextension=".csv",
            filetypes=[("CSV", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        items = gui_state.load_items(self.conn)
        fields = [
            "key", "url", "pwd", "name", "target", "source_rows", "status",
            "detail", "dest", "files_ok", "files_exists", "files_failed", "updated_at",
        ]
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for item in items:
                writer.writerow({field: item.get(field, "") for field in fields})
        self.status_var.set(f"结果已导出：{path}")

    def poll_events(self) -> None:
        try:
            while True:
                event = self.event_queue.get_nowait()
                self.handle_event(event)
        except queue.Empty:
            pass
        self.after(100, self.poll_events)

    def handle_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "item":
            key = event.get("key")
            if key:
                self.upsert_row(key)
        elif etype == "progress":
            self.status_var.set(
                f"进度 {event.get('index', 0)}/{event.get('total', 0)}  "
                f"当前 {event.get('key', '')}  根目录 {event.get('root', '')}"
            )
        elif etype == "ip_blocked":
            self.status_var.set("检测到 IP 被屏蔽/风控，已自动停止。换出口 IP 后点“开始/继续”即可续跑。")
            if not self.ip_warned:
                self.ip_warned = True
                messagebox.showwarning(
                    "IP 被屏蔽",
                    "检测到百度风控或 IP 限制，任务已自动停止。\n"
                    "换出口 IP 或等待一段时间后，再点“开始/继续”。",
                )
        elif etype == "abnormal_stop":
            message = event.get("message", "异常错误")
            self.abnormal_stopped = True
            self.status_var.set(f"异常自动停止：{message}")
            messagebox.showwarning(
                "异常自动停止",
                f"遇到非密码类异常，已自动停止：\n{message}\n\n"
                "处理异常后，点“重试未完成”再继续。",
            )
        elif etype == "finished":
            self.running = False
            self.start_btn.config(state=tk.NORMAL)
            self.stop_btn.config(state=tk.DISABLED)
            self.skip_btn.config(state=tk.DISABLED)
            self.update_summary()
            if not self.ip_warned and not self.abnormal_stopped:
                self.status_var.set("任务结束")
        elif etype == "started":
            self.status_var.set(f"开始处理 {event.get('total', 0)} 条未完成链接")
        elif etype == "fatal":
            message = event.get("message", "任务终止")
            self.status_var.set(message)
            messagebox.showerror("任务终止", message)

    def on_close(self) -> None:
        if self.stop_event:
            self.stop_event.set()
        try:
            self.conn.close()
        finally:
            self.destroy()


if __name__ == "__main__":
    App().mainloop()
