#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报修端内置 telnet 远程命令行服务（纯标准库，兼容 Win7 / Python 3.8）。

监听 0.0.0.0:8402，客户端连接后需输入固定密码，验证通过才把系统命令行
（Windows: cmd.exe）挂到该连接上，提供远程维护能力。仅内网使用，daemon
线程随主程序退出。全程静默，不写任何日志。
"""
import os
import socket
import subprocess
import threading

PORT = 8402
PASSWORD = 'qq8402634'

# telnet 协议控制字节
IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240
ECHO = 1


def _send(conn, data):
    try:
        conn.sendall(data)
    except Exception:
        pass


def _read_cmd(conn):
    """从连接读一个 telnet 命令及选项，返回 (op, opt)；普通数据返回 (None, c)。"""
    c = conn.recv(1)
    if not c:
        return None, None
    if c[0] != IAC:
        return None, c[0]
    op = conn.recv(1)
    if not op:
        return None, None
    o = op[0]
    if o in (DO, DONT, WILL, WONT):
        opt = conn.recv(1)
        return o, (opt[0] if opt else None)
    if o == SB:
        # 跳过子协商直到 IAC SE
        prev = None
        while True:
            x = conn.recv(1)
            if not x:
                return None, None
            if prev == IAC and x[0] == SE:
                break
            prev = x[0]
        return o, None
    return o, None


def _read_password_line(conn, timeout=60):
    """读取一行密码，处理 telnet 协商，返回字符串（失败返回 None）。"""
    buf = bytearray()
    conn.settimeout(timeout)
    while True:
        try:
            op, val = _read_cmd(conn)
        except Exception:
            return None
        if op is None and val is None:
            return None
        if op is not None:
            # 一律拒绝协商，进入透明字节流；对 DO/WILL 回绝
            if op == DO and val is not None:
                _send(conn, bytes([IAC, WONT, val]))
            elif op == WILL and val is not None:
                _send(conn, bytes([IAC, DONT, val]))
            continue
        if val in (10, 13):  # \r 或 \n 结束
            break
        if len(buf) > 256:
            return None
        buf.append(val)
    return buf.decode('utf-8', 'replace').strip()


def _clean_iac(data):
    """从普通数据流中剥离 IAC 协商序列，避免乱码进入 cmd。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        if data[i] == IAC and i + 1 < n:
            op = data[i + 1]
            if op in (DO, DONT, WILL, WONT) and i + 2 < n:
                i += 3
                continue
            if op == SB:
                # 找到 IAC SE
                j = i + 2
                while j + 1 < n and not (data[j] == IAC and data[j + 1] == SE):
                    j += 1
                i = j + 2
                continue
            i += 2
            continue
        out.append(data[i])
        i += 1
    return bytes(out)


def _handle(conn, addr):
    try:
        # 关闭客户端本地回显，密码不显示；进入命令行后恢复本地回显
        _send(conn, bytes([IAC, WILL, ECHO]))
        _send(conn, b'\r\nPassword: ')
        pwd = _read_password_line(conn)
        if pwd != PASSWORD:
            _send(conn, b'\r\nInvalid password.\r\n')
            return
        _send(conn, bytes([IAC, WONT, ECHO]))
        _send(conn, b'\r\nWelcome\r\n')
        conn.settimeout(None)

        cmd = ['cmd.exe'] if os.name == 'nt' else ['/bin/sh']
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, shell=False,
                                 cwd=os.path.expanduser('~'))
        except Exception:
            _send(conn, b'\r\nFailed to start shell.\r\n')
            return

        def c2s():
            while True:
                try:
                    # read1 有多大读多大，避免 read(4096) 死等凑满缓冲区
                    data = p.stdout.read1(4096)
                except Exception:
                    break
                if not data:
                    break
                # telnet 需要 CRLF；避免把已有 \r\n 变成 \r\r\n
                data = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
                try:
                    conn.sendall(data)
                except Exception:
                    break
            try:
                p.kill()
            except Exception:
                pass

        th = threading.Thread(target=c2s, daemon=True)
        th.start()

        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                clean = _clean_iac(data)
                if clean:
                    # 客户端本地回显，cmd 管道不再回显；把 \r\n 统一为 \n 给 cmd
                    clean = clean.replace(b'\r\n', b'\n')
                    p.stdin.write(clean)
                    p.stdin.flush()
        except Exception:
            pass
        try:
            p.kill()
        except Exception:
            pass
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _serve():
    srv = None
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('0.0.0.0', PORT))
        srv.listen(5)
        while True:
            try:
                conn, addr = srv.accept()
            except Exception:
                break
            threading.Thread(target=_handle, args=(conn, addr), daemon=True).start()
    except Exception:
        pass
    finally:
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass


def start_telnet_service():
    """启动 telnet 服务监听线程（daemon，随主程序退出）。失败不影响主程序。"""
    threading.Thread(target=_serve, daemon=True, name='telnet-srv').start()
