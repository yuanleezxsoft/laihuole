#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报修端内置 telnet 远程维护服务（纯标准库，兼容 Win7 / Python 3.8）。

监听 0.0.0.0:8402，客户端连接后需输入固定密码，验证通过进入逐行命令模式：
不接管回显（由 telnet 客户端本地回显）、不做交互式 shell 管道，避免 Windows
自带 telnet 客户端因 ECHO 协商卡住无法输入。全部协商一律回绝，透明字节流。
仅内网使用，daemon 线程随主程序退出。全程静默，不写任何日志。
"""
import os
import socketserver
import subprocess
import threading

PORT = 8402
PASSWORD = 'qq8402634'
TELNET_PORT = PORT
TELNET_PASSWORD = PASSWORD
IAC = 255                              # telnet 协商引导字节


class _TelnetHandler(socketserver.BaseRequestHandler):
    """telnet 会话：密码认证 → 逐行命令执行（在报修端本机执行）。"""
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
        if pwd is None or pwd.strip() != PASSWORD:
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
        server = _TelnetServer(('0.0.0.0', PORT), _TelnetHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
    except Exception:
        return None
