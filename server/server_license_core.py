#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工单服务端专用一机一码授权核心（与工单管理端算法完全独立）。

工单管理端使用 RSA 签名（notify/license_core.py）；本模块使用
HMAC-SHA256 签名 + 字节扩散变换 + Base32 分组编码，机器码格式也不同
（SRV-XXXX-XXXX-XXXX-XXXX），注册码带 SVL- 前缀，两端注册码互不通用。

仅依赖 Python 标准库。
"""
import base64
import hashlib
import hmac
import os
import re
import subprocess
import uuid

# 与工单管理端不同的盐和密钥（密钥在服务端主程序与服务端注册机内持有）
SALT = b'bdhelp-SRV-license-2026-v2'
SECRET = bytes.fromhex(
    '72b1a464685068cddd74e608c503e19acac8fcee95b999c3c782b4687de40a30'
)


def _run(cmd):
    try:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) if os.name == 'nt' else 0
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=6,
                                      creationflags=flags)
        return out.decode('utf-8', 'ignore')
    except Exception:
        return ''


def _clean_serial(s):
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
    for line in text.splitlines():
        if '=' in line:
            v = _clean_serial(line.split('=', 1)[1])
            if v:
                return v
    return ''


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


def collect_machine_id():
    """采集硬件指纹 → SRV-XXXX-XXXX-XXXX-XXXX（SHA3-256，与管理端不同）。"""
    parts = []
    v = _first_value(_run(['wmic', 'cpu', 'get', 'ProcessorId', '/value']))
    if v:
        parts.append('CPU:' + v)
    v = _first_value(_run(['wmic', 'baseboard', 'get', 'SerialNumber', '/value']))
    if v:
        parts.append('MB:' + v)
    else:
        v = _reg_value(r'HARDWARE\DESCRIPTION\System\BIOS', 'BaseBoardSerialNumber')
        if v:
            parts.append('MB:' + v)
    v = _first_value(_run(['wmic', 'diskdrive', 'get', 'SerialNumber', '/value']))
    if v:
        parts.append('HD:' + v)
    if not parts:
        try:
            mac = uuid.getnode()
            if mac and mac < (1 << 48):
                parts.append('MAC:%012X' % mac)
        except Exception:
            pass
    raw = '|'.join(parts) if parts else 'NO-HW-INFO'
    digest = hashlib.sha3_256(SALT + raw.encode('utf-8')).hexdigest()[:16].upper()
    return 'SRV-' + '-'.join(digest[i:i + 4] for i in range(0, 16, 4))


def normalize_machine(text):
    """规整机器码输入：SRV-XXXX-XXXX-XXXX-XXXX。"""
    s = re.sub(r'[^0-9A-Z]', '', (text or '').upper())
    if s.startswith('SRV'):
        s = s[3:]
    if len(s) != 16:
        return ''
    return 'SRV-' + '-'.join(s[i:i + 4] for i in range(0, 16, 4))


def _canonical(machine):
    return normalize_machine(machine)


def _digest(machine):
    m = _canonical(machine)
    if not m:
        raise ValueError('机器码格式无效')
    return hmac.new(SECRET, b'SRV-LICENSE-V2|' + m.encode('ascii'),
                    hashlib.sha256).digest()


def _sign_raw(machine):
    """HMAC 签名 + 位置相关异或 + 逆序扩散（生成 32 字节）。"""
    x = bytes(b ^ ((i * 37 + 11) & 0xFF) for i, b in enumerate(_digest(machine)))
    return x[::-1]


def _unsign_raw(raw):
    if len(raw) != 32:
        return None
    y = raw[::-1]
    return bytes(b ^ ((i * 37 + 11) & 0xFF) for i, b in enumerate(y))


def encode_license(machine):
    """签发注册码：SVL-XXXXXX-XXXXXX-...（52 位 Base32 数据）。"""
    raw = _sign_raw(machine)
    b32 = base64.b32encode(raw).decode('ascii').rstrip('=')
    return 'SVL-' + '-'.join(b32[i:i + 6] for i in range(0, len(b32), 6))


def verify_license(machine, code):
    """校验注册码是否由本注册机签给当前机器码。"""
    try:
        s = re.sub(r'[^A-Z2-7]', '', (code or '').upper())
        if not s.startswith('SVL'):
            return False
        s = s[3:]
        if len(s) != 52:
            return False
        raw = base64.b32decode(s + '=' * ((8 - len(s) % 8) % 8))
        if len(raw) != 32 or not _canonical(machine):
            return False
        expect = _digest(machine)
        got = _unsign_raw(raw)
        return got is not None and hmac.compare_digest(got, expect)
    except Exception:
        return False
