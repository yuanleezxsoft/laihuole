#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""宝东报修 - 工单提示音 注册机（管理员专用，请妥善保管，勿外发）。

输入客户提供的机器码，用内置私钥签发注册码。
注册码与机器码一一对应，换机器无效。
"""
import sys
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import license_core as lc
except Exception:
    lc = None

# 私钥（仅注册机持有，严禁外发）
PRIV_N = 6383238398415700104923752900053733258420891896959598741042963120097158060546383509916796654813916426247898519815780839893917142952506789501054662667084653
PRIV_D = 913407841377274449303064752684802638165786108758214703045621681497034473531020149340272600791901819840186244654107531433481146193496436998202122006386305


def normalize_machine(text):
    return '-'.join((text or '').upper().replace(' ', '').replace('—', '-').split('-')[:4])


def make_code(machine):
    sig = lc.rsa_sign(machine, PRIV_D, PRIV_N)
    return lc.encode_license(sig, PRIV_N)


class Keygen:
    def __init__(self, root):
        self.root = root
        root.title('工单提示音 - 注册机（管理员专用）')
        root.geometry('620x460')
        root.resizable(False, False)
        frm = ttk.Frame(root, padding=14)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frm, text='工单提示音 注册机', font=('Microsoft YaHei', 15, 'bold')).pack(anchor=tk.W)
        ttk.Label(frm, text='输入客户机器码 → 生成注册码 → 发给客户在主程序里注册',
                  foreground='gray').pack(anchor=tk.W, pady=(2, 12))

        ttk.Label(frm, text='客户机器码：').pack(anchor=tk.W)
        self.machine_var = tk.StringVar()
        machine_entry = ttk.Entry(frm, textvariable=self.machine_var, font=('Consolas', 12))
        machine_entry.pack(fill=tk.X, pady=2)
        machine_entry.focus_set()

        ttk.Label(frm, text='注册码：').pack(anchor=tk.W, pady=(12, 0))
        self.code_var = tk.StringVar()
        code_text = tk.Text(frm, height=4, font=('Consolas', 11), wrap=tk.WORD)
        code_text.pack(fill=tk.X, pady=2)
        self.code_text = code_text

        msg = ttk.Label(frm, text='', foreground='gray')
        msg.pack(anchor=tk.W, pady=4)
        self.msg = msg

        btns = ttk.Frame(frm); btns.pack(fill=tk.X, pady=10)
        ttk.Button(btns, text='生成注册码', command=self._generate, width=14).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text='复制注册码', command=self._copy, width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text='清空', command=self._clear, width=8).pack(side=tk.LEFT, padx=2)

        note = ('说明：\n'
                '1. 机器码由客户在主程序「授权」栏查看并复制给你。\n'
                '2. 注册码与机器码一一对应，仅在该机器有效，换机需重新生成。\n'
                '3. 生成后复制注册码发给客户，客户点主程序「注册」粘贴即可。\n'
                '4. 本注册机含私钥，仅供管理员使用，请勿随主程序发给客户。')
        ttk.Label(frm, text=note, foreground='#555', justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 0))

    def _generate(self):
        if not lc:
            messagebox.showerror('错误', '授权核心模块不可用')
            return
        machine = normalize_machine(self.machine_var.get())
        if len(machine.replace('-', '')) != 16:
            self.msg.configure(text='机器码格式不对，应为 XXXX-XXXX-XXXX-XXXX（16 位）。', foreground='red')
            return
        code = make_code(machine)
        self.code_text.configure(state=tk.NORMAL)
        self.code_text.delete('1.0', tk.END)
        self.code_text.insert(tk.END, code)
        self.code_text.configure(state=tk.DISABLED)
        self.code_var.set(code)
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
