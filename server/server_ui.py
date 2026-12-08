#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工单服务端（图形界面版）。

类似工单管理端的主界面：授权区 + 启动/停止/重启按钮 + 运行状态 + 日志窗口。
一机一码授权使用服务端专用算法（与工单提示音互不通用）。
"""
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import scrolledtext, ttk, messagebox

try:
    from PIL import Image, ImageTk  # 授权徽标显示
except Exception:
    Image = ImageTk = None

BASE = os.path.dirname(os.path.abspath(
    sys.executable if getattr(sys, 'frozen', False) else __file__))
LICENSE_FILE = os.path.join(BASE, 'server_license.json')
CONFIG_FILE = os.path.join(BASE, 'server_ui_config.json')
COPYRIGHT = 'Copyright © 2026 YuanLi. All rights reserved.'


class QueueWriter:
    """把服务端 print / werkzeug 日志缓存到队列，由界面线程定时取用。"""

    def __init__(self, q):
        self.q = q

    def write(self, s):
        if s and s.strip():
            self.q.put(str(s))

    def flush(self):
        pass


LOG_QUEUE = queue.Queue()
sys.stdout = QueueWriter(LOG_QUEUE)
sys.stderr = QueueWriter(LOG_QUEUE)

import server as srv                     # noqa: E402
import server_license_core as slc        # noqa: E402


def load_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_json(path, data):
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


class ServerApp:
    def __init__(self, root):
        self.root = root
        self.machine = slc.collect_machine_id()
        self.registered = self._check_license()
        cfg = load_json(CONFIG_FILE)
        self.port_var = tk.StringVar(value=str(cfg.get('port', srv.DEFAULT_PORT)))
        self.started_at = None
        self._build_ui()
        self._poll_log()
        root.protocol('WM_DELETE_WINDOW', self._on_close)

    # ---------------- 授权 ----------------
    def _check_license(self):
        lic = load_json(LICENSE_FILE)
        return bool(lic.get('code')) and slc.verify_license(
            self.machine, lic.get('code', ''))

    def _copy_machine(self):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.machine)
            self.root.update()
            messagebox.showinfo('已复制', '机器码已复制到剪贴板：\n' + self.machine,
                                parent=self.root)
        except Exception:
            pass

    def _open_register(self):
        top = tk.Toplevel(self.root)
        top.title('软件注册')
        top.geometry('560x320')
        top.resizable(False, False)
        top.transient(self.root)
        ttk.Label(top, text='工单服务端 一机一码注册',
                  font=('Microsoft YaHei', 12, 'bold')).pack(pady=(12, 6))
        ttk.Label(top, text='本机机器码（发给软件作者获取服务端专用注册码）：',
                  foreground='gray').pack()
        mc = ttk.Frame(top)
        mc.pack(fill=tk.X, padx=20, pady=4)
        ent = ttk.Entry(mc, font=('Consolas', 11))
        ent.insert(0, self.machine)
        ent.configure(state='readonly')
        ent.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(mc, text='复制', command=self._copy_machine, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Label(top, text='注册码：').pack(pady=(10, 2))
        code_var = tk.StringVar()
        ttk.Entry(top, textvariable=code_var, width=64).pack(fill=tk.X, padx=20)
        msg = ttk.Label(top, text='', foreground='gray')
        msg.pack(pady=4)

        def do_register():
            code = code_var.get().strip()
            if slc.verify_license(self.machine, code):
                save_json(LICENSE_FILE, {'machine': self.machine, 'code': code})
                self.registered = True
                self._update_ui()
                self._log('注册成功，授权有效。')
                msg.configure(text='注册成功，功能已解锁！', foreground='green')
                top.after(600, top.destroy)
            else:
                msg.configure(text='注册码无效或不是发给本机器码的，请核对后重试。',
                              foreground='red')

        ttk.Button(top, text='注册', command=do_register, width=12).pack(pady=6)
        top.lift()
        top.focus_force()

    # ---------------- 界面 ----------------
    def _build_ui(self):
        self.root.title('工单服务端  ' + COPYRIGHT)
        self.root.geometry('860x680')
        frm = ttk.Frame(self.root, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frm, text='工单报修系统 · 服务端',
                  font=('Microsoft YaHei', 16, 'bold')).pack(anchor=tk.W, pady=(0, 10))

        # 授权区：左侧状态与机器码，右侧金色授权徽标（仅注册后显示）
        lic = ttk.LabelFrame(frm, text='授权', padding=8)
        lic.pack(fill=tk.X, pady=(0, 8))
        lic_left = ttk.Frame(lic)
        lic_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.lic_status = ttk.Label(lic_left, text='', foreground='red')
        self.lic_status.pack(anchor=tk.W)
        row = ttk.Frame(lic_left)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(row, text='机器码：', width=8).pack(side=tk.LEFT)
        ttk.Label(row, text=self.machine, foreground='blue',
                  font=('Consolas', 11, 'bold')).pack(side=tk.LEFT)
        ttk.Button(row, text='复制', command=self._copy_machine, width=6).pack(side=tk.LEFT, padx=6)
        ttk.Button(row, text='注册', command=self._open_register, width=6).pack(side=tk.LEFT)
        self._badge_img = self._load_badge_image()
        self._badge_lbl = None
        if self._badge_img:
            self._badge_lbl = ttk.Label(lic, image=self._badge_img, cursor='hand2')
            self._badge_lbl.bind('<Double-Button-1>', lambda e: self._show_badge_large())

        # 控制区
        ctl = ttk.LabelFrame(frm, text='服务控制', padding=8)
        ctl.pack(fill=tk.X, pady=(0, 8))
        row = ttk.Frame(ctl)
        row.pack(fill=tk.X)
        ttk.Label(row, text='端口：', width=8).pack(side=tk.LEFT)
        self.port_entry = ttk.Entry(row, textvariable=self.port_var, width=8)
        self.port_entry.pack(side=tk.LEFT)
        self.btn_start = ttk.Button(row, text='启动', command=self._start, width=10)
        self.btn_start.pack(side=tk.LEFT, padx=(16, 4))
        self.btn_stop = ttk.Button(row, text='停止', command=self._stop, width=10)
        self.btn_stop.pack(side=tk.LEFT, padx=4)
        self.btn_restart = ttk.Button(row, text='重启', command=self._restart, width=10)
        self.btn_restart.pack(side=tk.LEFT, padx=4)
        ttk.Button(row, text='打开后台', command=self._open_web, width=10).pack(side=tk.LEFT, padx=4)

        self.status_label = ttk.Label(ctl, text='● 已停止', foreground='#888',
                                      font=('Microsoft YaHei', 11, 'bold'))
        self.status_label.pack(anchor=tk.W, pady=(8, 0))
        self.info_label = ttk.Label(ctl, text='', foreground='#555')
        self.info_label.pack(anchor=tk.W)
        self.data_label = ttk.Label(ctl, text='数据目录：' + srv.DATA_DIR,
                                    foreground='gray')
        self.data_label.pack(anchor=tk.W, pady=(2, 0))

        # 日志窗口
        logf = ttk.LabelFrame(frm, text='运行日志', padding=6)
        logf.pack(fill=tk.BOTH, expand=True)
        self.log_text = scrolledtext.ScrolledText(logf, height=16, wrap=tk.WORD,
                                                  font=('Consolas', 10))
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.configure(state=tk.DISABLED)
        ttk.Button(logf, text='清空日志', command=self._clear_log).pack(anchor=tk.E, pady=(4, 0))

        self._update_ui()
        self._log('服务尚未启动。请把上面的机器码发给软件作者获取注册码。'
                  if not self.registered else '授权有效，点击「启动」运行服务。')

    def _badge_file(self):
        """授权徽标图片路径：打包后从 _MEIPASS 读取，源码运行时从程序目录读取。"""
        base = getattr(sys, '_MEIPASS', '') or BASE
        return os.path.join(base, 'yuanli-badge-gold-full-transparent.png')

    def _load_badge_image(self, size=64):
        """加载金色授权徽标：缩放到指定尺寸，保留透明背景。"""
        if not Image or not ImageTk:
            return None
        try:
            im = Image.open(self._badge_file()).convert('RGBA')
            resample = getattr(Image, 'LANCZOS', None)
            if resample is None:
                resample = getattr(Image, 'BICUBIC', 1)
            im = im.resize((size, size), resample)
            return ImageTk.PhotoImage(im)
        except Exception:
            return None

    def _show_badge_large(self):
        """双击授权徽标：弹窗放大查看（320px，居中显示）。"""
        img = self._load_badge_image(320)
        if not img:
            return
        top = tk.Toplevel(self.root)
        top.title('授权徽标')
        top.resizable(False, False)
        top.lift()
        top.focus_force()
        top._badge_img = img  # 引用挂在窗口上，防止被 GC
        ttk.Label(top, image=img).pack(padx=16, pady=(16, 4))
        url_lbl = ttk.Label(top, text='www.iamyl.cn', foreground='#2f80c9',
                            cursor='hand2')
        url_lbl.pack(pady=(0, 14))
        url_lbl.bind('<Button-1>',
                     lambda e: webbrowser.open('http://www.iamyl.cn'))
        top.update_idletasks()
        w, h = top.winfo_reqwidth(), top.winfo_reqheight()
        x = max(0, (top.winfo_screenwidth() - w) // 2)
        y = max(0, (top.winfo_screenheight() - h) // 2 - 30)
        top.geometry('%dx%d+%d+%d' % (w, h, x, y))

    def _update_ui(self):
        self.lic_status.configure(
            text='● 已注册（授权有效）' if self.registered
            else '● 未注册 — 请把机器码发给软件作者获取注册码',
            foreground='green' if self.registered else 'red')
        # 授权徽标：仅注册状态显示
        if getattr(self, '_badge_lbl', None) is not None:
            if self.registered:
                self._badge_lbl.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(8, 2))
            else:
                self._badge_lbl.pack_forget()
        running = srv.http_running()
        self.status_label.configure(
            text='● 运行中' if running else '○ 已停止',
            foreground='#0a0' if running else '#888')
        port = self.port_var.get().strip() or str(srv.DEFAULT_PORT)
        if running:
            self.info_label.configure(text='后台地址：http://<本机IP>:%s/    '
                                           '默认管理员 admin / 111111' % port)
        else:
            self.info_label.configure(text='服务未运行（端口 %s）' % port)
        state = tk.DISABLED if not self.registered else tk.NORMAL
        self.btn_start.configure(state=tk.NORMAL if self.registered and not running else tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.btn_restart.configure(state=state)
        self.port_entry.configure(state=tk.DISABLED if running else tk.NORMAL)

    # ---------------- 日志 ----------------
    def _log(self, text):
        stamp = time.strftime('%H:%M:%S')
        for line in str(text).rstrip('\n').splitlines():
            self._append_log('[%s] %s\n' % (stamp, line))

    def _append_log(self, text):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, text)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)
        try:
            lines = self.log_text.count('1.0', tk.END, 'lines')[0]
            if lines > 3000:
                self.log_text.delete('1.0', '%d.0' % (lines - 2000))
        except Exception:
            pass

    def _poll_log(self):
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return
        n = 0
        while n < 200:
            try:
                self._append_log(LOG_QUEUE.get_nowait())
            except queue.Empty:
                break
            n += 1
        try:
            self._after_id = self.root.after(200, self._poll_log)
        except tk.TclError:
            pass

    def _clear_log(self):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete('1.0', tk.END)
        self.log_text.configure(state=tk.DISABLED)

    # ---------------- 操作 ----------------
    def _get_port(self):
        try:
            port = int(self.port_var.get().strip())
            if 1 <= port <= 65535:
                return port, None
        except (TypeError, ValueError):
            pass
        return None, '端口必须是 1~65535 之间的数字'

    def _start(self):
        if not self.registered:
            messagebox.showwarning('未注册', '请先注册后再启动服务。', parent=self.root)
            self._open_register()
            return
        port, err = self._get_port()
        if err:
            messagebox.showerror('端口错误', err, parent=self.root)
            return
        save_json(CONFIG_FILE, {'port': port})
        ok, msg = srv.start_http(port)
        self._log(msg)
        if not ok:
            messagebox.showerror('启动失败', msg, parent=self.root)
        else:
            self.started_at = time.time()
        self._update_ui()

    def _stop(self):
        ok, msg = srv.stop_http()
        self._log(msg)
        self.started_at = None
        self._update_ui()

    def _restart(self):
        was_running = srv.http_running()
        if was_running:
            srv.stop_http()
            self._log('服务已停止，正在重新启动...')
            time.sleep(0.5)
        self._start()
        self._log('服务重启完成。' if srv.http_running() else '服务重启未成功。')

    def _open_web(self):
        if not srv.http_running():
            messagebox.showinfo('提示', '请先启动服务。', parent=self.root)
            return
        port = self.port_var.get().strip()
        webbrowser.open('http://127.0.0.1:%s/' % port)

    def _on_close(self):
        try:
            self.root.after_cancel(self._after_id)
        except Exception:
            pass
        if srv.http_running():
            if not messagebox.askyesno('退出', '服务正在运行，退出将同时停止服务。确认退出？',
                                       parent=self.root):
                return
            srv.stop_http()
        self.root.destroy()


def main():
    threading.Thread(target=srv.auto_archive_loop, daemon=True,
                     name='auto-archive').start()
    root = tk.Tk()
    ServerApp(root)
    root.mainloop()


if __name__ == '__main__':
    main()
