#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一机一码授权核心：机器码采集 + RSA 注册码编解码。

公钥常数放在主程序，私钥常数放在注册机，本模块只提供通用数学与采集函数。
仅依赖 Python 标准库，无需第三方加密库。
"""
import os
import re
import sys
import hashlib
import base64
import subprocess
import uuid

SALT = b'baodong-notify-license-2026'


def _run(cmd):
    """执行命令并返回 stdout 文本，失败返回空串。隐藏控制台窗口。"""
    try:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) if os.name == 'nt' else 0
        out = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT, timeout=6,
            creationflags=flags,
        )
        return out.decode('utf-8', 'ignore')
    except Exception:
        return ''


def _clean_serial(s):
    """过滤占位符/无效序列号。"""
    s = (s or '').strip()
    low = s.lower()
    if not s or low in ('none', 'null', '0', 'n/a', 'na', 'unknown', 'default string'):
        return ''
    if 'to be filled' in low or 'not applicable' in low or 'system serial' in low:
        return ''
    if len(s) < 3:
        return ''
    return s


def _first_value(text):
    """从 wmic 'Key=Value' 输出里取第一个有效值。"""
    for line in text.splitlines():
        line = line.strip()
        if '=' in line:
            val = line.split('=', 1)[1]
            cleaned = _clean_serial(val)
            if cleaned:
                return cleaned
    return ''


def collect_machine_id():
    """采集本机硬件指纹，返回规范化机器码 XXXX-XXXX-XXXX-XXXX。

    多源兜底：CPU ID / 主板序列号 / 硬盘序列号 / 网卡 MAC / 注册表。
    优先稳定硬件（换网卡不应失效），全部失败时退回网卡 MAC。
    """
    parts = []

    # CPU ProcessorId
    v = _first_value(_run(['wmic', 'cpu', 'get', 'ProcessorId', '/value']))
    if v:
        parts.append('CPU:' + v)

    # 主板序列号
    v = _first_value(_run(['wmic', 'baseboard', 'get', 'SerialNumber', '/value']))
    if v:
        parts.append('MB:' + v)

    # 硬盘序列号（取第一块）
    v = _first_value(_run(['wmic', 'diskdrive', 'get', 'SerialNumber', '/value']))
    if v:
        parts.append('HD:' + v)

    # 注册表 BIOS 主板序列号（wmic 不可用时的兜底）
    if not any(p.startswith('MB:') for p in parts):
        v = _reg_value(r'HARDWARE\DESCRIPTION\System\BIOS', 'BaseBoardSerialNumber')
        if v:
            parts.append('MB:' + v)

    if not parts:
        # 最后兜底：网卡 MAC
        try:
            mac = uuid.getnode()
            if mac and mac < (1 << 48):
                parts.append('MAC:%012X' % mac)
        except Exception:
            pass

    raw = '|'.join(parts) if parts else 'NO-HW-INFO'
    digest = hashlib.sha256(SALT + raw.encode('utf-8')).hexdigest()[:16].upper()
    return '-'.join(digest[i:i + 4] for i in range(0, 16, 4))


def _reg_value(path, name):
    try:
        if os.name != 'nt':
            return ''
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
        val, _ = winreg.QueryValueEx(key, name)
        winreg.CloseKey(key)
        return _clean_serial(str(val))
    except Exception:
        return ''


def message_digest(machine_id):
    """把机器码映射为待签名的整数（256 位，小于 512 位模数）。"""
    canonical = re.sub(r'[^0-9A-Z]', '', (machine_id or '').upper())
    h = hashlib.sha256(SALT + canonical.encode('ascii')).digest()
    return int.from_bytes(h, 'big')


def rsa_sign(machine_id, d, n):
    """用私钥签名，返回整数签名值。"""
    return pow(message_digest(machine_id), d, n)


def rsa_verify(machine_id, sig, e, n):
    """用公钥验证签名。"""
    try:
        return pow(sig, e, n) == message_digest(machine_id)
    except Exception:
        return False


def encode_license(sig, n):
    """把签名整数编码为可抄写的注册码（base32 分组）。"""
    width = (n.bit_length() + 7) // 8
    raw = sig.to_bytes(width, 'big')
    b32 = base64.b32encode(raw).decode('ascii').rstrip('=')
    return '-'.join(b32[i:i + 5] for i in range(0, len(b32), 5))


def decode_license(text, n):
    """把注册码还原为签名整数，格式错误返回 None。"""
    try:
        # base32 字符集：A-Z 与 2-7，忽略连字符/空格/大小写
        s = ''.join(ch for ch in (text or '').upper() if ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567')
        if not s:
            return None
        s += '=' * ((8 - len(s) % 8) % 8)
        raw = base64.b32decode(s)
        sig = int.from_bytes(raw, 'big')
        if sig >= n:
            return None
        return sig
    except Exception:
        return None


def verify_license(machine_id, text, e, n):
    """一步校验：注册码文本是否对当前机器码有效。"""
    sig = decode_license(text, n)
    if sig is None:
        return False
    return rsa_verify(machine_id, sig, e, n)
