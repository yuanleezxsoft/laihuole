#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报修端内置 WFP 端口流量封禁模块（纯标准库，兼容 Win7 / Python 3.8）。

通过 Windows Filtering Platform (Fwpuclnt.dll) 直接向基础筛选引擎 (BFE) 添加
FWP_ACTION_BLOCK 筛选器，按本地端口 + 方向（入站/出站）+ 协议阻断网络流量。
- 筛选器不在「Windows Defender 防火墙」规则界面显示（WFP 是更底层的前端，
  防火墙 GUI 只显示它自己管理的规则）。
- 用固定 providerKey / 确定性 filterKey 标识本模块创建的筛选器，支持精确
  解封与枚举查看；不触碰系统或其他软件的筛选器。
- 全程静默，不写任何日志。非 Windows 平台安全降级（返回不支持）。
"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import ipaddress
import os
import socket
import uuid

# ---------------- 常量（Windows SDK fwpmu.h / fwptypes.h 精确值）----------------
RPC_C_AUTHN_WINNT = 10
FWPM_FILTER_FLAG_PERSISTENT = 0x00000001  # SDK fwpmtypes.h（0x00000002 是 BOOTTIME）
FWP_ACTION_BLOCK = 0x00000001 | 0x00001000   # 0x1001
FWP_MATCH_EQUAL = 0
FWP_EMPTY = 0
FWP_UINT8 = 1
FWP_UINT16 = 2
FWP_UINT32 = 3
FWP_BYTE_ARRAY16_TYPE = 11  # SDK fwptypes.h: FWP_DOUBLE(10)+1
IPPROTO_TCP = 6
IPPROTO_UDP = 17

# 本模块筛选器统一标识，便于精确枚举/解封，避免误伤其他规则
PROVIDER_NAME = 'YuanLi Port Guard'
DISPLAY_PREFIX = 'YL-PORT-'
DISPLAY_PREFIX_IP = 'YL-IP-'   # IP 封禁规则单独前缀，与端口规则互不干扰
GUID_PROVIDER = uuid.UUID('D8F2A1C4-6B3E-4A7D-9C51-2E4B8F0A6D13')


def _g(s):
    """把 GUID 字符串转成 ctypes GUID 结构（Data1/2/3 按小端整数，Data4 按字节）。"""
    u = uuid.UUID(s)
    return GUID(u.time_low, u.time_mid, u.time_hi_version,
                (ctypes.c_ubyte * 8)(*u.bytes[8:]))


def _det_guid(tag, prefix=DISPLAY_PREFIX):
    """由规则标签派生确定性 GUID，保证同一规则幂等、可精确定位删除。"""
    return _g(str(uuid.UUID(bytes=hashlib.md5((prefix + tag).encode()).digest())))


# ---------------- ctypes 结构 ----------------
class GUID(ctypes.Structure):
    _fields_ = [('Data1', ctypes.c_uint32),
                ('Data2', ctypes.c_uint16),
                ('Data3', ctypes.c_uint16),
                ('Data4', ctypes.c_ubyte * 8)]


class FWP_BYTE_ARRAY16(ctypes.Structure):
    _fields_ = [('byteArray16', ctypes.c_ubyte * 16)]


class FWP_VALUE_UNION(ctypes.Union):
    _fields_ = [('uint8', ctypes.c_uint8),
                ('uint16', ctypes.c_uint16),
                ('uint32', ctypes.c_uint32),
                ('uint64', ctypes.POINTER(ctypes.c_uint64)),
                ('byteArray16', ctypes.POINTER(FWP_BYTE_ARRAY16)),
                ('ptr', ctypes.c_void_p)]


class FWP_VALUE0(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint32), ('value', FWP_VALUE_UNION)]


class FWP_CONDITION_VALUE0(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint32), ('value', FWP_VALUE_UNION)]


class FWPM_DISPLAY_DATA0(ctypes.Structure):
    _fields_ = [('name', ctypes.c_wchar_p), ('description', ctypes.c_wchar_p)]


class FWPM_ACTION0_UNION(ctypes.Union):
    _fields_ = [('filterType', GUID), ('calloutKey', GUID)]


class FWPM_ACTION0(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint32), ('u', FWPM_ACTION0_UNION)]


class FWP_BYTE_BLOB(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.POINTER(ctypes.c_uint8))]


class FWPM_FILTER_CONDITION0(ctypes.Structure):
    _fields_ = [('fieldKey', GUID),
                ('matchType', ctypes.c_uint32),
                ('conditionValue', FWP_CONDITION_VALUE0)]


class FWPM_FILTER0_UNION(ctypes.Union):
    _fields_ = [('rawContext', ctypes.c_uint64), ('providerContextKey', GUID)]


class FWPM_FILTER0(ctypes.Structure):
    _fields_ = [('filterKey', GUID),
                ('displayData', FWPM_DISPLAY_DATA0),
                ('flags', ctypes.c_uint32),
                ('providerKey', ctypes.POINTER(GUID)),
                ('providerData', FWP_BYTE_BLOB),
                ('layerKey', GUID),
                ('subLayerKey', GUID),
                ('weight', FWP_VALUE0),
                ('numFilterConditions', ctypes.c_uint32),
                ('filterCondition', ctypes.POINTER(FWPM_FILTER_CONDITION0)),
                ('action', FWPM_ACTION0),
                ('u', FWPM_FILTER0_UNION),
                ('reserved', ctypes.POINTER(GUID)),
                ('filterId', ctypes.c_uint64),
                ('effectiveWeight', FWP_VALUE0)]


# ---------------- 关键 GUID（SDK 精确值）----------------
LAYER_RECV_V4 = _g('E1CD9FE7-F4B5-4273-96C0-592E487B8650')   # 入站 IPv4
LAYER_RECV_V6 = _g('A3B42C97-9F04-4672-B87E-CEE9C483257F')   # 入站 IPv6
LAYER_CONNECT_V4 = _g('C38D57D1-05A7-4C33-904F-7FBCEEE60E82')  # 出站 IPv4
LAYER_CONNECT_V6 = _g('4A72393B-319F-44BC-84C3-BA54DCB3B6B4')  # 出站 IPv6
COND_IP_LOCAL_PORT = _g('0C1BA1AF-5765-453F-AF22-A8F791AC775B')
COND_IP_REMOTE_PORT = _g('C35A604D-D22B-4E1A-91B4-68F674EE674B')
COND_IP_PROTOCOL = _g('3971EF2B-623E-4F9A-8CB1-6E79B806B9A7')
COND_IP_REMOTE_ADDRESS = _g('B235AE9A-1D64-49B8-A44C-5FF3D9095045')  # 远端 IP（SDK um/fwpmu.h）
SUBLAYER_UNIVERSAL = _g('EEBECC03-CED4-4380-819A-2734397B2B74')
G_PROVIDER = _g(str(GUID_PROVIDER))


def _load_api():
    global _LOAD_ERR
    if os.name != 'nt':
        return None
    try:
        # WFP 用户态管理 API 均在 Fwpuclnt.dll（头文件 fwpmu.h，库 Fwpuclnt.lib）
        dll = ctypes.WinDLL('Fwpuclnt.dll')
    except Exception as e:
        _LOAD_ERR = str(e)
        return None
    c_void_p = ctypes.c_void_p
    c_uint32 = ctypes.c_uint32

    dll.FwpmEngineOpen0.argtypes = [ctypes.c_wchar_p, c_uint32, c_void_p,
                                    c_void_p, ctypes.POINTER(c_void_p)]
    dll.FwpmEngineOpen0.restype = c_uint32
    dll.FwpmEngineClose0.argtypes = [c_void_p]
    dll.FwpmEngineClose0.restype = c_uint32
    dll.FwpmFilterAdd0.argtypes = [c_void_p, ctypes.POINTER(FWPM_FILTER0),
                                   c_void_p, ctypes.POINTER(ctypes.c_uint64)]
    dll.FwpmFilterAdd0.restype = c_uint32
    dll.FwpmFilterDeleteByKey0.argtypes = [c_void_p, ctypes.POINTER(GUID)]
    dll.FwpmFilterDeleteByKey0.restype = c_uint32
    dll.FwpmFilterCreateEnumHandle0.argtypes = [c_void_p, c_void_p,
                                                ctypes.POINTER(c_void_p)]
    dll.FwpmFilterCreateEnumHandle0.restype = c_uint32
    dll.FwpmFilterEnum0.argtypes = [c_void_p, c_void_p, c_uint32,
                                    ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(FWPM_FILTER0))),
                                    ctypes.POINTER(c_uint32)]
    dll.FwpmFilterEnum0.restype = c_uint32
    dll.FwpmFilterDestroyEnumHandle0.argtypes = [c_void_p, c_void_p]
    dll.FwpmFilterDestroyEnumHandle0.restype = c_uint32
    # 形参是 void**，ctypes 侧统一按 c_void_p 传入 byref(entries) 的地址
    dll.FwpmFreeMemory0.argtypes = [c_void_p]
    dll.FwpmFreeMemory0.restype = None
    return dll


_API = None
_LOAD_ERR = ''


def _api():
    global _API
    if _API is None:
        _API = _load_api()
    return _API


def _open():
    dll = _api()
    if dll is None:
        return None, ('WFP 加载失败：%s' % _LOAD_ERR) if _LOAD_ERR else '当前系统不支持 WFP'
    h = ctypes.c_void_p()
    rc = dll.FwpmEngineOpen0(None, RPC_C_AUTHN_WINNT, None, None, ctypes.byref(h))
    if rc != 0:
        return None, '无法连接筛选引擎(0x%x)' % rc
    return (dll, h), None


def _close(ctx):
    try:
        ctx[0].FwpmEngineClose0(ctx[1])
    except Exception:
        pass


def _targets(port, direction, proto):
    """返回该规则对应的 (layer, port_field, proto_num, tag) 组合。"""
    protocol = {'tcp': IPPROTO_TCP, 'udp': IPPROTO_UDP}.get(proto)
    out = []
    if direction in ('in', 'both'):
        for layer, IPv in ((LAYER_RECV_V4, 'v4'), (LAYER_RECV_V6, 'v6')):
            out.append((layer, COND_IP_LOCAL_PORT, protocol,
                        '%d|in|%s|%s' % (port, proto, IPv)))
    if direction in ('out', 'both'):
        for layer, IPv in ((LAYER_CONNECT_V4, 'v4'), (LAYER_CONNECT_V6, 'v6')):
            out.append((layer, COND_IP_REMOTE_PORT, protocol,
                        '%d|out|%s|%s' % (port, proto, IPv)))
    return out


def _make_filter(tag, layer, port_field, port, protocol):
    conds = (FWPM_FILTER_CONDITION0 * 2)()
    n = 0
    c = conds[n]
    c.fieldKey = port_field
    c.matchType = FWP_MATCH_EQUAL
    c.conditionValue.type = FWP_UINT16
    c.conditionValue.value.uint16 = port
    n += 1
    if protocol is not None:
        c = conds[n]
        c.fieldKey = COND_IP_PROTOCOL
        c.matchType = FWP_MATCH_EQUAL
        c.conditionValue.type = FWP_UINT8
        c.conditionValue.value.uint8 = protocol
        n += 1

    f = FWPM_FILTER0()
    f.filterKey = _det_guid(tag)
    name = DISPLAY_PREFIX + tag
    f.displayData.name = name
    f.displayData.description = PROVIDER_NAME
    f.flags = FWPM_FILTER_FLAG_PERSISTENT   # 重启后仍生效
    # providerKey 留空（NULL）：不依赖未注册的 provider，避免 FWP_E_PROVIDER_NOT_FOUND；
    # 本模块筛选器通过 displayData.name 前缀精确识别与解封
    f.layerKey = layer
    f.subLayerKey = SUBLAYER_UNIVERSAL
    f.weight.type = FWP_UINT8
    f.weight.value.uint8 = 15               # 最高权重区间，优先于常规允许规则
    f.numFilterConditions = n
    f.filterCondition = conds
    f.action.type = FWP_ACTION_BLOCK
    return f, conds


def block_port(port, direction='both', proto='any'):
    """封禁指定端口流量。direction: in/out/both；proto: tcp/udp/any。返回 (ok, msg)。"""
    if not (1 <= int(port) <= 65535):
        return False, '端口无效'
    if direction not in ('in', 'out', 'both') or proto not in ('tcp', 'udp', 'any'):
        return False, '方向或协议无效'
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        ok_cnt = 0
        for layer, port_field, protocol, tag in _targets(int(port), direction, proto):
            # 幂等：先删同名 key（忽略不存在），再添加
            key = _det_guid(tag)
            dll.FwpmFilterDeleteByKey0(h, ctypes.byref(key))
            f, conds = _make_filter(tag, layer, port_field, int(port), protocol)
            rc = dll.FwpmFilterAdd0(h, ctypes.byref(f), None, None)
            if rc != 0:
                return False, '添加筛选器失败(0x%x)' % rc
            ok_cnt += 1
        return True, '已封禁端口 %d（%s / %s，%d 条筛选器）' % (
            int(port), direction, proto, ok_cnt)
    finally:
        _close(ctx)


def unblock_port(port=None, direction=None, proto=None):
    """解封。不传 port 则解封本模块全部规则；传 port 可按方向/协议精确解封。
    direction: 'in'/'out' 精确匹配；'both'/'all'/None 表示不限方向。
    proto: 'tcp'/'udp' 精确匹配；'any'/'all'/None 表示不限协议。"""
    if direction in ('all', 'both', '', None):
        direction = None
    if proto in ('all', 'any', '', None):
        proto = None
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        # 先枚举收集要删除的 filterKey，再退出枚举并逐个删除，避免边枚举边删除
        enum_h = ctypes.c_void_p()
        rc = dll.FwpmFilterCreateEnumHandle0(h, None, ctypes.byref(enum_h))
        if rc != 0:
            return False, '枚举筛选器失败(0x%x)' % rc
        keys = []
        try:
            while True:
                # FwpmFilterEnum0 输出 FWPM_FILTER0***：entries 应为 FWPM_FILTER0**
                entries = ctypes.POINTER(ctypes.POINTER(FWPM_FILTER0))()
                cnt = ctypes.c_uint32()
                rc = dll.FwpmFilterEnum0(h, enum_h, 100, ctypes.byref(entries), ctypes.byref(cnt))
                if rc != 0 or cnt.value == 0:
                    break
                for i in range(cnt.value):
                    f = entries[i].contents
                    name = f.displayData.name or ''
                    if not name.startswith(DISPLAY_PREFIX):
                        continue
                    tag = name[len(DISPLAY_PREFIX):]
                    parts = tag.split('|')
                    if len(parts) != 4:
                        continue
                    p_s, d_s, pr_s, _ip = parts
                    if port is not None and p_s != str(int(port)):
                        continue
                    if direction is not None and d_s != direction:
                        continue
                    if proto is not None and pr_s != proto:
                        continue
                    keys.append((f.filterKey, _det_guid(tag)))
                dll.FwpmFreeMemory0(ctypes.cast(ctypes.byref(entries), ctypes.c_void_p))
                if cnt.value < 100:
                    break
        finally:
            dll.FwpmFilterDestroyEnumHandle0(h, enum_h)
        removed = 0
        last_err = 0
        for key, det_key in keys:
            rc = dll.FwpmFilterDeleteByKey0(h, ctypes.byref(key))
            if rc != 0:
                rc = dll.FwpmFilterDeleteByKey0(h, ctypes.byref(det_key))
            if rc == 0:
                removed += 1
            else:
                last_err = rc
        if removed:
            return True, '已解封 %d 条筛选器' % removed
        if last_err:
            return False, '解封失败(0x%x)' % last_err
        return True, '已解封 0 条筛选器（无匹配规则）'
    finally:
        _close(ctx)


def list_rules():
    """查看本模块当前真实生效的封禁规则（返回去重后的规则列表）。"""
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        enum_h = ctypes.c_void_p()
        rc = dll.FwpmFilterCreateEnumHandle0(h, None, ctypes.byref(enum_h))
        if rc != 0:
            return False, '枚举筛选器失败(0x%x)' % rc
        seen = set()
        try:
            while True:
                # FwpmFilterEnum0 输出 FWPM_FILTER0***：entries 应为 FWPM_FILTER0**
                entries = ctypes.POINTER(ctypes.POINTER(FWPM_FILTER0))()
                cnt = ctypes.c_uint32()
                rc = dll.FwpmFilterEnum0(h, enum_h, 100, ctypes.byref(entries), ctypes.byref(cnt))
                if rc != 0 or cnt.value == 0:
                    break
                for i in range(cnt.value):
                    f = entries[i].contents
                    name = f.displayData.name or ''
                    if not name.startswith(DISPLAY_PREFIX):
                        continue
                    parts = name[len(DISPLAY_PREFIX):].split('|')
                    if len(parts) != 4:
                        continue
                    p_s, d_s, pr_s, _ip = parts
                    try:
                        seen.add((int(p_s), d_s, pr_s))
                    except ValueError:
                        pass
                dll.FwpmFreeMemory0(ctypes.cast(ctypes.byref(entries), ctypes.c_void_p))
                if cnt.value < 100:
                    break
        finally:
            dll.FwpmFilterDestroyEnumHandle0(h, enum_h)
        rules = [{'port': p, 'direction': d, 'proto': pr} for p, d, pr in sorted(seen)]
        return True, rules
    finally:
        _close(ctx)


# ---------------- 按远端 IP 封禁（出站 CONNECT / 入站 RECV_ACCEPT）----------------
def _ip_targets(ip, direction, proto):
    """返回该 IP 规则对应的 (layer, addr_type, addr_val, port_field, protocol, tag)。
    addr_type/addr_val: IPv4 用 FWP_UINT32 + 网络字节序整数；IPv6 用 FWP_BYTE_ARRAY16_TYPE + 16 字节。
    tag 格式：ip|direction|proto|v4/v6（与端口规则前缀不同，互不干扰）。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    v6 = (addr.version == 6)
    layer_recv = LAYER_RECV_V6 if v6 else LAYER_RECV_V4
    layer_conn = LAYER_CONNECT_V6 if v6 else LAYER_CONNECT_V4
    if v6:
        addr_type = FWP_BYTE_ARRAY16_TYPE
        addr_val = (ctypes.c_ubyte * 16)(*addr.packed)
    else:
        addr_type = FWP_UINT32
        addr_val = int.from_bytes(addr.packed, 'big')  # 网络字节序 32 位整数
    protocol = {'tcp': IPPROTO_TCP, 'udp': IPPROTO_UDP}.get(proto)
    ip_s = addr.compressed
    ipv = 'v6' if v6 else 'v4'
    out = []
    if direction in ('in', 'both'):
        out.append((layer_recv, addr_type, addr_val, COND_IP_REMOTE_ADDRESS,
                    protocol, '%s|in|%s|%s' % (ip_s, proto, ipv)))
    if direction in ('out', 'both'):
        out.append((layer_conn, addr_type, addr_val, COND_IP_REMOTE_ADDRESS,
                    protocol, '%s|out|%s|%s' % (ip_s, proto, ipv)))
    return out


def _make_ip_filter(tag, layer, addr_type, addr_val, field_key, protocol):
    """构造按远端 IP 阻断的 FWPM_FILTER0。"""
    conds = (FWPM_FILTER_CONDITION0 * 2)()
    c = conds[0]
    c.fieldKey = field_key
    c.matchType = FWP_MATCH_EQUAL
    c.conditionValue.type = addr_type
    if addr_type == FWP_BYTE_ARRAY16_TYPE:
        c.conditionValue.value.byteArray16 = ctypes.cast(
            ctypes.byref(addr_val), ctypes.POINTER(FWP_BYTE_ARRAY16))
    else:
        c.conditionValue.value.uint32 = addr_val
    n = 1
    if protocol is not None:
        c = conds[n]
        c.fieldKey = COND_IP_PROTOCOL
        c.matchType = FWP_MATCH_EQUAL
        c.conditionValue.type = FWP_UINT8
        c.conditionValue.value.uint8 = protocol
        n += 1

    f = FWPM_FILTER0()
    f.filterKey = _det_guid(tag, DISPLAY_PREFIX_IP)
    f.displayData.name = DISPLAY_PREFIX_IP + tag
    f.displayData.description = PROVIDER_NAME
    f.flags = FWPM_FILTER_FLAG_PERSISTENT
    f.layerKey = layer
    f.subLayerKey = SUBLAYER_UNIVERSAL
    f.weight.type = FWP_UINT8
    f.weight.value.uint8 = 15
    f.numFilterConditions = n
    f.filterCondition = conds
    f.action.type = FWP_ACTION_BLOCK
    return f, conds, addr_val


def block_ip(ip, direction='out', proto='any'):
    """阻止与指定远端 IP 的网络流量。direction: in/out/both；proto: tcp/udp/any。
    出站时远端 IP = 目标服务器；入站时远端 IP = 来源主机。返回 (ok, msg)。"""
    targets = _ip_targets(str(ip or '').strip(), direction, proto)
    if not targets:
        return False, 'IP 地址无效'
    if direction not in ('in', 'out', 'both') or proto not in ('tcp', 'udp', 'any'):
        return False, '方向或协议无效'
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        ok_cnt = 0
        for layer, addr_type, addr_val, field_key, protocol, tag in targets:
            key = _det_guid(tag, DISPLAY_PREFIX_IP)
            dll.FwpmFilterDeleteByKey0(h, ctypes.byref(key))
            f, conds, keep = _make_ip_filter(tag, layer, addr_type, addr_val,
                                             field_key, protocol)
            rc = dll.FwpmFilterAdd0(h, ctypes.byref(f), None, None)
            if rc != 0:
                return False, '添加 IP 筛选器失败(0x%x)' % rc
            ok_cnt += 1
        return True, '已封禁 IP %s（%s / %s，%d 条筛选器）' % (
            targets[0][5].split('|')[0], direction, proto, ok_cnt)
    finally:
        _close(ctx)


def _enum_ip_entries(dll, h):
    """枚举本模块 IP 筛选器，返回 [(tag, filterKey, det_guid)]。"""
    enum_h = ctypes.c_void_p()
    rc = dll.FwpmFilterCreateEnumHandle0(h, None, ctypes.byref(enum_h))
    if rc != 0:
        return None, '枚举筛选器失败(0x%x)' % rc
    found = []
    try:
        while True:
            entries = ctypes.POINTER(ctypes.POINTER(FWPM_FILTER0))()
            cnt = ctypes.c_uint32()
            rc = dll.FwpmFilterEnum0(h, enum_h, 100, ctypes.byref(entries), ctypes.byref(cnt))
            if rc != 0 or cnt.value == 0:
                break
            for i in range(cnt.value):
                f = entries[i].contents
                name = f.displayData.name or ''
                if not name.startswith(DISPLAY_PREFIX_IP):
                    continue
                tag = name[len(DISPLAY_PREFIX_IP):]
                parts = tag.split('|')
                if len(parts) != 4:
                    continue
                found.append((tag, f.filterKey, _det_guid(tag, DISPLAY_PREFIX_IP)))
            dll.FwpmFreeMemory0(ctypes.cast(ctypes.byref(entries), ctypes.c_void_p))
            if cnt.value < 100:
                break
    finally:
        dll.FwpmFilterDestroyEnumHandle0(h, enum_h)
    return found, None


def unblock_ip(ip=None, direction=None, proto=None):
    """解封 IP。不传 ip 则解封本模块全部 IP 规则；both/all/any 视为不限。"""
    if direction in ('all', 'both', '', None):
        direction = None
    if proto in ('all', 'any', '', None):
        proto = None
    norm_ip = None
    if ip is not None:
        try:
            norm_ip = ipaddress.ip_address(str(ip).strip()).compressed
        except ValueError:
            return False, 'IP 地址无效'
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        found, err = _enum_ip_entries(dll, h)
        if err:
            return False, err
        keys = []
        for tag, fkey, dkey in found:
            ip_s, d_s, pr_s, _ipv = tag.split('|')
            if norm_ip is not None and ip_s != norm_ip:
                continue
            if direction is not None and d_s != direction:
                continue
            if proto is not None and pr_s != proto:
                continue
            keys.append((fkey, dkey))
        removed, last_err = 0, 0
        for key, det_key in keys:
            rc = dll.FwpmFilterDeleteByKey0(h, ctypes.byref(key))
            if rc != 0:
                rc = dll.FwpmFilterDeleteByKey0(h, ctypes.byref(det_key))
            if rc == 0:
                removed += 1
            else:
                last_err = rc
        if removed:
            return True, '已解封 %d 条 IP 筛选器' % removed
        if last_err:
            return False, '解封失败(0x%x)' % last_err
        return True, '已解封 0 条 IP 筛选器（无匹配规则）'
    finally:
        _close(ctx)


def list_ip_rules():
    """查看本模块当前真实生效的 IP 封禁规则（去重）。"""
    ctx, err = _open()
    if err:
        return False, err
    try:
        dll, h = ctx
        found, err = _enum_ip_entries(dll, h)
        if err:
            return False, err
        seen = set()
        for tag, _fkey, _dkey in found:
            ip_s, d_s, pr_s, _ipv = tag.split('|')
            seen.add((ip_s, d_s, pr_s))
        rules = [{'ip': ip_s, 'direction': d, 'proto': pr}
                 for ip_s, d, pr in sorted(seen)]
        return True, rules
    finally:
        _close(ctx)


def apply_ip_command(action, ip=None, direction='out', proto='any'):
    """执行一条来自服务端的 IP 指令：action=block/unblock/list。"""
    act = (action or '').strip().lower()
    if act == 'list':
        return list_ip_rules()
    if act == 'block':
        return block_ip(ip, direction, proto)
    if act == 'unblock':
        return unblock_ip(ip, direction, proto)
    return False, '未知指令：%s' % action


def apply_command(action, port=None, direction='both', proto='any'):
    """执行一条来自服务端的指令：action=block/unblock/list。"""
    act = (action or '').strip().lower()
    if act == 'list':
        return list_rules()
    if act == 'block':
        return block_port(port, direction, proto)
    if act == 'unblock':
        return unblock_port(port, direction, proto)
    return False, '未知指令：%s' % action
