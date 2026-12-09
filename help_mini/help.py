#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""宝东报修端 · 临时精简版

界面只保留两行信息：远程ID、本机IP（无标题栏浮动小窗，可拖动）。
双击小窗面板弹窗提示「更多功能研发中...」。
不含报修/登录/数据库/网络上报等功能。
"""
import PySimpleGUI as sg
import os, sys
import socket
import subprocess
import socketserver
import threading
import tkinter as tk

DEFAULT_SERVER = '10.107.9.40:28090'

# ===== 内置 Telnet 远程维护服务配置 =====
TELNET_PORT = 2323                    # 监听端口
TELNET_PASSWORD = 'YuanLi@2026'       # 连接密码（可自行修改）
IAC = 255                              # telnet 协商引导字节


def resource_path(rel):
    """PyInstaller 单文件打包后资源在 _MEIPASS；源码运行时在脚本目录。"""
    try:
        base = sys._MEIPASS
    except Exception:
        base = os.path.dirname(os.path.abspath(sys.argv[0]))
    return os.path.join(base, rel)


def app_dir():
    """程序所在目录（单文件 exe 用 sys.executable，源码用 argv[0]）。"""
    try:
        if getattr(sys, 'frozen', False):
            return os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        pass
    return os.path.dirname(os.path.abspath(sys.argv[0]))


try:
    os.chdir(app_dir())
except Exception:
    pass


def add_to_startup():
    """加入当前用户开机自启（HKCU Run 键），无需管理员权限，幂等。"""
    try:
        import winreg
        exe = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(sys.argv[0])
        cmd = '"' + exe + '"'
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r'Software\Microsoft\Windows\CurrentVersion\Run',
                             0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, '宝东报修', 0, winreg.REG_SZ, cmd)
        winreg.CloseKey(key)
    except Exception:
        pass


# 运行即加入开机自启（只需运行一次，之后每次开机自动启动）
add_to_startup()


def get_rustdesk_id():
    """获取宝东远程 / RustDesk 的 ID：先命令行，再配置文件。"""
    import subprocess, re, glob
    exe_paths = [
        os.path.join(os.environ.get('ProgramFiles', ''), '宝东远程', '宝东远程.exe'),
        os.path.join(os.environ.get('ProgramFiles(x86)', ''), '宝东远程', '宝东远程.exe'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', '宝东远程', '宝东远程.exe'),
        os.path.join(os.environ.get('ProgramFiles', ''), 'RustDesk', 'rustdesk.exe'),
        os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'RustDesk', 'rustdesk.exe'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'RustDesk', 'rustdesk.exe'),
    ]
    for exe in exe_paths:
        if os.path.isfile(exe):
            try:
                out = subprocess.run([exe, '--get-id'], capture_output=True, timeout=3,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                for line in out.stdout.decode('utf-8', 'ignore').splitlines():
                    line = line.strip().replace(' ', '')
                    if re.fullmatch(r'[0-9A-Za-z_-]{6,}', line):
                        return line
            except Exception:
                pass
    cfg_dirs = [
        os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', '宝东远程', 'config'),
        os.path.join(os.environ.get('APPDATA', ''), '宝东远程', 'config'),
        os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', 'RustDesk', 'config'),
        os.path.join(os.environ.get('APPDATA', ''), 'RustDesk', 'config'),
        r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\宝东远程\config',
        r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config',
    ]
    cfg_paths = []
    for d in cfg_dirs:
        for name in ('宝东远程2.toml', '宝东远程.toml', 'RustDesk2.toml', 'RustDesk.toml'):
            cfg_paths.append(os.path.join(d, name))
        try:
            cfg_paths += sorted(glob.glob(os.path.join(d, '*.toml')))
        except Exception:
            pass
    for p in cfg_paths:
        try:
            with open(p, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    m = re.match(r"\s*id\s*=\s*['\"]([^'\"]+)['\"]", line)
                    if m:
                        return m.group(1)
        except Exception:
            pass
    return ''


def get_local_ip():
    """通过 UDP 连接获取本机出口 IP（不实际发数据），失败回退主机名解析。"""
    ip = ''
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((DEFAULT_SERVER.split(':')[0], 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        pass
    if not ip or ip.startswith('127.'):
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = ''
    return ip if ip and not ip.startswith('127.') else ''


def screen_width():
    try:
        r = tk.Tk()
        w = r.winfo_screenwidth()
        r.destroy()
        return w
    except Exception:
        return 1920


class _TelnetHandler(socketserver.BaseRequestHandler):
    """telnet 会话：密码认证 → 完整远程命令行（在服务端本机执行）。"""
    LINE_BUF = 1024

    def _send(self, data):
        if isinstance(data, str):
            data = data.encode('gbk', 'replace')
        try:
            self.request.sendall(data)
        except OSError:
            pass

    def _read_line(self):
        """读一行命令，过滤 telnet IAC 协商字节；返回 None 表示对端断开。"""
        buf = bytearray()
        while True:
            chunk = self.request.recv(self.LINE_BUF)
            if not chunk:
                return None
            i = 0
            while i < len(chunk):
                b = chunk[i]
                if b == IAC:  # telnet 协商
                    if i + 2 < len(chunk):
                        cmd, opt = chunk[i + 1], chunk[i + 2]
                        if cmd in (251, 252, 253, 254):  # WILL/WONT/DO/DONT
                            reply = 254 if cmd in (251, 252) else 252
                            self._send(bytes((IAC, reply, opt)))
                            i += 3
                            continue
                        i += 2
                        continue
                    i += 1
                    continue
                if b in (10, 13):  # 换行/回车
                    if buf:
                        line = buf.decode('gbk', 'replace')
                        buf.clear()
                        return line
                    return ''
                buf.append(b)
                i += 1

    def _run(self, cmd):
        """执行命令，返回输出文本（含 CRLF 换行）。"""
        cmd = cmd.strip()
        if not cmd:
            return ''
        low = cmd.lower()
        if low in ('exit', 'quit'):
            return '__EXIT__'
        if low == 'cd' or low.startswith('cd '):
            target = cmd[2:].strip() or os.path.expanduser('~')
            try:
                new = os.path.abspath(os.path.join(self.cwd, target))
                if os.path.isdir(new):
                    self.cwd = new
                else:
                    return '系统找不到指定的路径。\r\n'
            except Exception as e:
                return '%s\r\n' % e
            return ''
        try:
            p = subprocess.run(cmd, shell=True, cwd=self.cwd,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=120)
            raw = p.stdout or b''
        except subprocess.TimeoutExpired:
            return '命令执行超时。\r\n'
        except Exception as e:
            return '执行失败：%s\r\n' % e
        txt = raw.decode('gbk', 'replace')
        txt = txt.replace('\r\n', '\n').replace('\n', '\r\n')
        if txt and not txt.endswith('\r\n'):
            txt += '\r\n'
        return txt

    def handle(self):
        self.cwd = os.getcwd()
        self._send('宝东报修 - 远程维护服务\r\n')
        self._send('Password: ')
        try:
            pwd = self._read_line()
        except OSError:
            return
        if pwd is None or pwd.strip() != TELNET_PASSWORD:
            self._send('\r\n认证失败，连接已关闭。\r\n')
            return
        self._send('\r\n认证成功。输入 exit 退出。\r\n')
        while True:
            self._send('%s> ' % self.cwd)
            try:
                line = self._read_line()
            except OSError:
                break
            if line is None:
                break
            out = self._run(line)
            if out == '__EXIT__':
                self._send('\r\n连接已关闭。\r\n')
                break
            self._send(out)


class _TelnetServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_telnet_service():
    """后台启动 telnet 服务（随程序常驻）；失败不影响主界面。"""
    try:
        server = _TelnetServer(('0.0.0.0', TELNET_PORT), _TelnetHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
    except Exception:
        return None


def Launcher():
    sg.theme('DarkAmber')
    start_telnet_service()   # 启动内置 telnet 远程维护服务（端口 2323）
    rustdesk_id = get_rustdesk_id()
    local_ip = get_local_ip()
    rid_text = '远程ID: ' + (rustdesk_id if rustdesk_id else '未检测到')
    ip_text = '本机IP: ' + (local_ip if local_ip else '未获取')

    layout = [
        [sg.Text(rid_text, auto_size_text=True, text_color='yellow', font=('Verdana', 9))],
        [sg.Text(ip_text, auto_size_text=True, text_color='yellow', font=('Verdana', 9))],
    ]
    max_width = screen_width() - 200
    window = sg.Window('宝东信息报修', layout,
                       location=(max_width, 100),
                       no_titlebar=True,
                       grab_anywhere=True,
                       keep_on_top=False,
                       element_justification='center',
                       element_padding=(0, 0),
                       margins=(0, 0),
                       icon=resource_path('app.ico'),
                       finalize=True)

    # 双击面板任意位置：弹窗提示更多功能研发中
    window.bind('<Double-Button-1>', '-DOUBLE-')

    while True:
        event, values = window.read()
        if event in (sg.WIN_CLOSED, None):
            break
        if event == '-DOUBLE-':
            sg.popup('更多功能研发中...', title='宝东报修',
                     icon=resource_path('app.ico'))
    window.close()


if __name__ == '__main__':
    Launcher()
