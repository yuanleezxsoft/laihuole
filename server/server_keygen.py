#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工单服务端 注册机（管理员专用，请妥善保管，勿外发）。

与工单提示音注册机完全独立：不同算法、不同机器码格式、不同注册码格式，
两端注册码互不通用。
"""
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import server_license_core as lc
except Exception:
    lc = None


def make_code(machine):
    return lc.encode_license(machine)


class Keygen:
    def __init__(self, root):
        self.root = root
        root.title('工单服务端 - 注册机（管理员专用）')
        root.geometry('640x470')
        root.resizable(False, False)
        frm = ttk.Frame(root, padding=14)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frm, text='工单服务端 注册机', font=('Microsoft YaHei', 15, 'bold')).pack(anchor=tk.W)
        ttk.Label(frm, text='输入服务端显示的机器码 → 生成注册码 → 在服务端「注册」里粘贴',
                  foreground='gray').pack(anchor=tk.W, pady=(2, 12))

        ttk.Label(frm, text='服务端机器码：').pack(anchor=tk.W)
        self.machine_var = tk.StringVar()
        e = ttk.Entry(frm, textvariable=self.machine_var, font=('Consolas', 12))
        e.pack(fill=tk.X, pady=2)
        e.focus_set()

        ttk.Label(frm, text='注册码：').pack(anchor=tk.W, pady=(12, 0))
        self.code_text = tk.Text(frm, height=4, font=('Consolas', 11), wrap=tk.WORD)
        self.code_text.pack(fill=tk.X, pady=2)
        self.code_text.configure(state=tk.DISABLED)

        self.msg = ttk.Label(frm, text='', foreground='gray')
        self.msg.pack(anchor=tk.W, pady=4)

        btns = ttk.Frame(frm)
        btns.pack(fill=tk.X, pady=10)
        ttk.Button(btns, text='生成注册码', command=self._generate, width=14).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text='复制注册码', command=self._copy, width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text='清空', command=self._clear, width=8).pack(side=tk.LEFT, padx=2)

        note = ('说明：\n'
                '1. 机器码由服务端主界面「授权」栏查看并复制。\n'
                '2. 本注册机签发的注册码只对工单服务端有效，与工单提示音的注册码不通用。\n'
                '3. 注册码与机器码一一对应，换机器需重新生成。\n'
                '4. 本注册机含私钥，仅供管理员使用，请勿随主程序发给客户。')
        ttk.Label(frm, text=note, foreground='#555', justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 0))

    def _generate(self):
        if not lc:
            messagebox.showerror('错误', '授权核心模块不可用')
            return
        machine = lc.normalize_machine(self.machine_var.get())
        if not machine:
            self.msg.configure(text='机器码格式不对，应为 SRV-XXXX-XXXX-XXXX-XXXX。',
                               foreground='red')
            return
        code = make_code(machine)
        self.code_text.configure(state=tk.NORMAL)
        self.code_text.delete('1.0', tk.END)
        self.code_text.insert(tk.END, code)
        self.code_text.configure(state=tk.DISABLED)
        self.msg.configure(text='已生成，请复制注册码发给客户。', foreground='green')

    def _copy(self):
        code = self.code_text.get('1.0', tk.END).strip()
        if not code:
            messagebox.showinfo('提示', '请先生成注册码')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(code)
        self.root.update()
        messagebox.showinfo('已复制', '注册码已复制到剪贴板')

    def _clear(self):
        self.machine_var.set('')
        self.code_text.configure(state=tk.NORMAL)
        self.code_text.delete('1.0', tk.END)
        self.code_text.configure(state=tk.DISABLED)
        self.msg.configure(text='', foreground='gray')


if __name__ == '__main__':
    root = tk.Tk()
    Keygen(root)
    root.mainloop()
