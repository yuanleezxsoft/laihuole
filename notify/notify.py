#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""宝东报修 - 新工单提示程序（工单面板版）

原理：
  登录后台 -> 拉取列表页全部工单进面板 -> 循环请求 SSE 接口
  /sse1(管理员) 或 /sse2(工程师)，服务端发现新的 open:1 工单时推 "data: play"
  -> 程序播放提示音并把新工单加入面板，循环提醒直到用户「确认工单」。

工单面板：
  - 左侧工单列表（登录后加载 + 新工单追加），点选切换
  - 右侧工单详情，宝东远程ID 点击复制
  - 底部接单/完成/重做/确认工单，针对当前选中工单
  - 关窗只销毁窗口，数据保留，主界面「工单面板」按钮可随时重开
提示音：
  - 按工单逐个确认：pending 集合里还有未确认工单就继续每 5 秒响一次
  - 点「确认工单」只确认当前选中工单，其他工单继续提醒
"""
import os
import re
import sys
import io
import time
import json
import base64
import html
import threading
import webbrowser
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

import requests
try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk  # 截图显示 + 圆角彩色按钮
except Exception:
    Image = ImageDraw = ImageFont = ImageTk = None  # 无 PIL 时降级为普通按钮

try:
    import license_core as lc  # 一机一码授权核心
except Exception:
    lc = None


CONFIG_FILE = 'notify_config.json'
STATUS_FILE = 'notify_ticket_status.json'  # 工单处理状态持久化（重启后仍显示已接单/已完成/已重做）
DEFAULT_HOST = '127.0.0.1:8080'

# ---- 自动更新（发布新版本时改 APP_VERSION 并重新编译）----
APP_VERSION = '1.0.1'
CLIENT_KEY = 'notify'
try:
    import autoupdate as auto_up
except ImportError:
    auto_up = None
COPYRIGHT = 'Copyright © 2026 YuanLi. All rights reserved.'
TITLE_BASE = '工单管理'
TITLE = TITLE_BASE + '  ' + COPYRIGHT
ALERT_TITLE = '★ 新工单！点「确认工单」停止'  # 告警状态不带版权
BUILTIN_SOUND = 'notify.wav'
ROLE_ADMIN = '管理员'
ROLE_SUPPORT = '工程师'
ENC_PREFIX = 'ENC1:'  # 加密密码的存储前缀
_XOR_KEY = b'baodong-notify-2026'
MAX_TICKETS = 100  # 面板最多加载的工单数
STATUS_REFRESH_SEC = 30  # 每隔多少秒从后台刷新一次工单状态
RESET_PASSWORD = '111111'  # 管理员「密码重置」按钮把工程师密码重置为该值

# 一机一码授权：主程序只内置公钥，私钥只在注册机里，无法从本程序反推注册码
LICENSE_FILE = 'notify_license.json'
PUB_N = 6383238398415700104923752900053733258420891896959598741042963120097158060546383509916796654813916426247898519815780839893917142952506789501054662667084653
PUB_E = 65537



def protect_password(pwd):
    """密码加密后再写入配置文件：优先 Windows DPAPI（绑定本机当前用户），
    不可用时退回混淆编码（至少不明文）。"""
    if not pwd:
        return ''
    data = pwd.encode('utf-8')
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [('cbData', wintypes.DWORD),
                        ('pbData', ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in), 'bdnotify', None, None, None, 0,
            ctypes.byref(blob_out))
        if ok:
            try:
                enc = base64.b64encode(
                    ctypes.string_at(blob_out.pbData, blob_out.cbData)).decode()
                return ENC_PREFIX + 'DP:' + enc
            finally:
                ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    except Exception:
        pass
    # 退回：异或混淆 + base64
    x = bytes(b ^ _XOR_KEY[i % len(_XOR_KEY)] for i, b in enumerate(data))
    return ENC_PREFIX + 'OBF:' + base64.b64encode(x).decode()


def unprotect_password(stored):
    """还原配置文件里的密码；兼容旧版明文。"""
    if not stored:
        return ''
    if not stored.startswith(ENC_PREFIX):
        return stored  # 旧版明文
    body = stored[len(ENC_PREFIX):]
    try:
        if body.startswith('DP:'):
            import ctypes
            from ctypes import wintypes

            class DATA_BLOB(ctypes.Structure):
                _fields_ = [('cbData', wintypes.DWORD),
                            ('pbData', ctypes.POINTER(ctypes.c_char))]

            raw = base64.b64decode(body[3:])
            buf = ctypes.create_string_buffer(raw, len(raw))
            blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
            blob_out = DATA_BLOB()
            ok = ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(blob_in), None, None, None, None, 0,
                ctypes.byref(blob_out))
            if ok:
                try:
                    return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode('utf-8')
                finally:
                    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
            raise OSError('CryptUnprotectData failed')
        if body.startswith('OBF:'):
            x = base64.b64decode(body[4:])
            return bytes(b ^ _XOR_KEY[i % len(_XOR_KEY)]
                         for i, b in enumerate(x)).decode('utf-8')
    except Exception:
        return ''
    return ''


def app_dir():
    try:
        if getattr(sys, 'frozen', False):
            return os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        pass
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(rel):
    try:
        if getattr(sys, 'frozen', False):
            base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(sys.executable)))
        else:
            base = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


def load_config():
    path = os.path.join(app_dir(), CONFIG_FILE)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    path = os.path.join(app_dir(), CONFIG_FILE)
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_ticket_status():
    """读取持久化的工单状态：{工单号: {'status': ..., 'confirmed': ...}}。"""
    path = os.path.join(app_dir(), STATUS_FILE)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ticket_status(st):
    """把工单状态写回本地文件（原子写，避免中途断电损坏）。"""
    path = os.path.join(app_dir(), STATUS_FILE)
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


ALERT_SEQ_FILE = 'notify_alert_seq.json'  # 各账号已处理的指派提醒序号（离线期间的指派/重做不丢失）


def load_alert_seq_map():
    """读取各账号已处理到的指派提醒序号：{账号: seq}。"""
    path = os.path.join(app_dir(), ALERT_SEQ_FILE)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_alert_seq_map(m):
    """写回各账号的指派提醒序号（原子写）。"""
    path = os.path.join(app_dir(), ALERT_SEQ_FILE)
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(m, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def load_license():
    path = os.path.join(app_dir(), LICENSE_FILE)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_license(machine, code):
    path = os.path.join(app_dir(), LICENSE_FILE)
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'machine': machine, 'code': code}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def is_registered(machine):
    """校验本机是否已用有效注册码激活。"""
    lic = load_license()
    if not lc or not lic.get('code'):
        return False
    return lc.verify_license(machine, lic.get('code', ''), PUB_E, PUB_N)


def beep_builtin():
    try:
        import winsound
        winsound.Beep(520, 200)
        time.sleep(0.12)
        winsound.Beep(520, 200)
    except Exception:
        try:
            sys.stdout.write('\a')
            sys.stdout.flush()
        except Exception:
            pass


def play_sound(sound_file=None):
    path = sound_file if (sound_file and os.path.isfile(sound_file)) else resource_path(BUILTIN_SOUND)
    if os.path.isfile(path):
        try:
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            return
        except Exception:
            pass
        try:
            import pygame
            pygame.mixer.init()
            pygame.mixer.music.load(path)
            pygame.mixer.music.play()
            return
        except Exception:
            pass
    beep_builtin()


class Monitor:
    """后台监控线程：登录、拉工单、新单轮询、工单操作（对接新版服务端 JSON API）。"""

    def __init__(self, cfg, log_cb, alert_cb, name_cb, tickets_cb, status_cb=None,
                 alert_seq=0, alert_seq_cb=None):
        self.cfg = cfg
        self.log = log_cb
        self.alert = alert_cb
        self.name_cb = name_cb
        self.tickets_cb = tickets_cb
        self.status_cb = status_cb  # 定时从后台刷新工单状态（不触发响铃）
        self.alert_seq_cb = alert_seq_cb  # 提醒序号推进时回调持久化（按账号）
        self.stop_event = threading.Event()
        self.base = 'http://' + (self.cfg.get('host') or DEFAULT_HOST).strip()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({
            'User-Agent': 'BDTicketClient/2.0',
            'X-Requested-With': 'BDTicketClient',
        })
        self.role = None
        self.user_name = ''
        # 工程师设置：刷新间隔 / 面板工单数上限（配置缺省时用内置默认值）
        self.refresh_sec = App._to_int(self.cfg.get('refresh_sec'), STATUS_REFRESH_SEC, 5)
        self.max_tickets = App._to_int(self.cfg.get('max_tickets'), MAX_TICKETS, 1)
        self.mod_map = {}  # 工单号 -> 接单/完成工程师姓名
        self._last_engineers = []  # 兼容保留
        # 服务端全局最大工单号（新工单判断基准，与自己列表无关）
        self._srv_max_id = 0
        # 指派/改派/重做提醒：alert_seq=已处理到的提醒序号（按账号持久化）。
        # 服务端 alerts 表是持久队列，工程师离线期间累积的指派/重做提醒，
        # 必须在下次登录开启监控时逐条处理，不能像过去那样「首次只同步不响铃」吞掉。
        self.alert_seq = int(alert_seq or 0)
        self.alert_synced = False

    # ---------------- 通用 JSON 请求 ----------------
    def _api(self, method, path, timeout=8, **kw):
        """调用服务端 JSON 接口。
        返回 (data, err)：err 为 None 正常；'login' 会话失效；'error' 网络/服务异常。"""
        try:
            r = self.session.request(method, self.base + path, timeout=timeout, **kw)
        except Exception:
            return None, 'error'
        if r.status_code == 401:
            return None, 'login'
        try:
            data = r.json()
        except Exception:
            return None, 'error'
        return data, None

    # ---------------- 登录 ----------------
    def _login(self):
        username = (self.cfg.get('username') or '').strip()
        password = self.cfg.get('password') or ''
        if not username or not password:
            self.log('未填写账号或密码')
            return None, None
        data, err = self._api('POST', '/api/login',
                              data={'username': username, 'password': password})
        if err == 'error':
            self.log('无法连接服务器 %s' % self.base)
            return None, None
        if not data or not data.get('ok'):
            self.log((data or {}).get('msg') or '登录失败：账号或密码错误')
            return None, None
        role = data.get('role')
        if role not in (ROLE_ADMIN, ROLE_SUPPORT):
            self.log('账号角色异常：后台只认管理员/工程师')
            return None, None
        name = data.get('name') or ''
        self.role = role
        self.user_name = name or ''
        self.log('监控后台认证成功（%s）' % role)
        return role, name

    # ---------------- 工单列表 / 详情 ----------------
    def _get_ticket_ids(self):
        """工单号列表（去重、倒序）、已重做工单号集合、工单号->处理工程师映射。
        同时记录服务端全局最大工单号 _srv_max_id（作为新工单判断基准）。"""
        data, err = self._api('GET', '/api/tickets')
        if err:
            return None, None, err
        tickets = data.get('tickets') or []
        ids = sorted((t['id'] for t in tickets), reverse=True)
        redo = set(t['id'] for t in tickets if t.get('redo'))
        self.mod_map = {t['id']: (t.get('engineer') or '') for t in tickets}
        try:
            self._srv_max_id = int(data.get('max_id') or 0)
        except (TypeError, ValueError):
            self._srv_max_id = 0
        return ids, redo, None

    def _fetch_ticket(self, tid):
        """获取指定工单的详细信息（字段与面板展示保持一致）。"""
        data, err = self._api('GET', '/api/tickets/%s' % tid)
        if err or not data or not data.get('id'):
            return {'id': tid, 'fields': [], 'ask': '', 'ack': '', 'at': '', 'remote': ''}
        info = {'id': data['id'],
                'fields': [tuple(f) for f in (data.get('fields') or [])],
                'ask': data.get('ask') or '', 'ack': data.get('ack') or '',
                'at': data.get('at') or '', 'remote': data.get('remote') or '',
                'open': data.get('open', 1),
                'has_it': data.get('has_it', 0),
                'alloc_name': data.get('alloc_name') or '',
                'img_b64': data.get('img_b64') or '',
                'scope': data.get('scope') or '',
                'contact': data.get('contact') or '',
                'cell': data.get('cell') or '',
                'mac': data.get('mac') or '',
                'rustdesk_id': data.get('rustdesk_id') or ''}
        return info

    def _decorate_status(self, info, redo_set):
        """按后台真实数据给工单标注状态：已完成 / 已重做 / 已接单 / 空(新单)。
        同时写入处理工程师：接单或完成该单的工程师。"""
        if not info:
            return info
        tid = info.get('id')
        # 处理工程师：优先列表页数据；取不到时用详情页已选中的接单人
        info['engineer'] = ((self.mod_map or {}).get(tid, '')
                            or (info.get('alloc_name') or '')).strip()
        if info.get('open') == 0:
            info['status'] = '已完成'
        elif tid in (redo_set or set()):
            info['status'] = '已重做'
        elif info.get('has_it'):
            info['status'] = '已接单'
        else:
            info['status'] = ''
        return info

    def _check_sse(self, latest_id, asince=None):
        """轮询服务端：是否有比 latest_id 更新的工单，以及指派/改派给我的提醒。
        返回 (是否有新工单, 我的提醒最大序号, 提醒列表[{id,tid}], 错误)。"""
        if asince is None:
            asince = self.alert_seq
        data, err = self._api('GET', '/api/tickets/poll?since=%s&asince=%s'
                              % (latest_id or 0, asince), timeout=6)
        if err:
            return False, 0, [], err
        return (bool(data.get('has_new')),
                int(data.get('alert_max') or 0),
                list(data.get('alerts') or []),
                None)

    def _process_alerts(self, my_alerts, alert_max):
        """处理服务端持久化的指派/改派/重做提醒，并把进度序号持久化。

        关键点：不再「启动后首次轮询只同步不响铃」。服务端 alerts 表是按工程师
        留存的持久队列——工程师离线期间被指派/改派/重做的工单都会在表里累积，
        登录开启监控后必须逐条弹窗+响铃，否则就会出现「重新指派后登录不提醒」。

        alert_seq 从本地持久化值起步（按账号），只处理 id > 已处理序号的提醒；
        处理完推进到 alert_max 并回调持久化，保证不重复提醒。已完成的工单
        对应提醒只推进序号、不弹窗响铃（避免对已完成单误报）。
        返回 'login' 表示会话失效需重登，否则 None。
        """
        self.alert_synced = True
        if not my_alerts:
            return None
        _, redo_a, err_a = self._get_ticket_ids()
        if err_a == 'login':
            return 'login'
        for a in my_alerts:
            tid_a = a.get('tid')
            if not tid_a:
                continue
            info_a = self._decorate_status(self._fetch_ticket(tid_a), redo_a or set())
            if info_a.get('status') == '已完成':
                self.log('指派提醒 #%d 对应工单已完成，跳过响铃' % tid_a)
                continue
            self.log('收到指派/改派/重做工单 #%d！开始循环播放提示音（点「确认工单」停止）'
                     % tid_a)
            self.alert(info_a)
        # 全部提醒处理完再推进并持久化序号（避免中途异常导致提醒丢失、下次不补）
        if alert_max > self.alert_seq:
            self.alert_seq = alert_max
            if self.alert_seq_cb:
                self.alert_seq_cb(self.alert_seq)
        return None

    # ---------------- 工单操作 ----------------
    def _parse_ticket_form(self, tid):
        """工单详情（供指派弹窗与接单匹配使用）。"""
        data, err = self._api('GET', '/api/tickets/%s' % tid)
        if err or not data or not data.get('id'):
            return None
        return {'csrf': 'api',
                'ask': data.get('ask') or '',
                'ack': data.get('ack') or '',
                'tags': [data.get('scope')] if data.get('scope') else [],
                'it_options': [tuple(o) for o in (data.get('it_options') or [])],
                'current_uid': str(data.get('engineer_id') or ''),
                'current_name': data.get('engineer') or '',
                'open': data.get('open', 1)}

    def match_engineer(self, form):
        """按当前登录人自动匹配接单工程师，不弹选择框。

        it 下拉文本形如「姓名 - 手机号」：优先用登录姓名精确匹配，
        账号作兜底。匹配不到返回 (None, None)。"""
        name = (self.user_name or '').strip()
        account = (self.cfg.get('username', '') or '').strip()
        opts = [(val, text) for val, text in (form.get('it_options') or []) if val]

        def name_part(text):
            return re.split(r'\s+[-–—]\s+', text)[0].strip()

        if name:
            for val, text in opts:
                if name_part(text) == name:
                    return val, text
        if name:
            for val, text in opts:
                if name in text:
                    return val, text
        if account:
            for val, text in opts:
                if name_part(text) == account or account in text:
                    return val, text
        return None, None

    def act_on_ticket(self, tid, action, it_uid=None, ack_text=None, it_uids=None):
        """对工单执行操作：accept(接单)/assign(指派)/close(完成)/redo(重做)。
        ack_text 仅在 close 时生效：作为回复内容提交到工单。
        it_uids 仅在 assign 时生效：多人协作指派（第一个为主责，其余为协作人）。
        返回 (ok, msg, popup)：popup 非空时为 {'title','detail'}，需弹窗提示。"""
        labels = {'accept': '接单', 'assign': '指派', 'close': '完成', 'redo': '退回重做'}
        if not tid:
            return False, '无工单号，无法操作', None
        # 管理员点「接单」：先按登录姓名在工程师下拉里匹配自己
        if action == 'accept' and not it_uid and self.role == ROLE_ADMIN:
            form = self._parse_ticket_form(tid)
            if form is None:
                return False, '无法读取工单信息（会话可能已失效）', None
            uid, _ = self.match_engineer(form)
            if uid:
                it_uid = uid
            else:
                return False, ('无法自动匹配接单工程师：登录姓名「%s」'
                               '不在工程师列表中，请到网页后台处理'
                               % ((self.user_name or self.cfg.get('username', '')
                                   or '?').strip())), None
        payload = {'action': action}
        if it_uids:
            payload['it_uids'] = [str(u) for u in it_uids]
        elif it_uid:
            payload['it_uid'] = str(it_uid)
        if action == 'close' and ack_text is not None:
            payload['ack'] = ack_text
        data, err = self._api('POST', '/api/tickets/%s/action' % tid, json=payload)
        if err == 'login':
            return False, '会话已失效，请重新登录账号', None
        if err or not data:
            return False, '操作异常，请稍后重试', None
        ok = bool(data.get('ok'))
        if ok:
            msg = data.get('msg') or '工单 #%s 已%s' % (tid, labels.get(action, '处理'))
        else:
            msg = data.get('msg') or '操作未成功'
        return ok, msg, data.get('popup')

    def delete_ticket(self, tid):
        """删除工单（仅管理员）。返回 (ok, msg)。"""
        data, err = self._api('DELETE', '/api/tickets/%s' % tid)
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '删除工单失败'
        return bool(data.get('ok')), data.get('msg') or ('工单 #%s 已删除' % tid)

    def archive_ticket(self, tid, flag=1):
        """归档工单（仅管理员，服务端要求工单已完成）。返回 (ok, msg)。"""
        data, err = self._api('POST', '/api/tickets/%s/archive' % tid,
                              json={'archive': flag})
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '归档工单失败'
        return bool(data.get('ok')), data.get('msg') or ('工单 #%s 已归档' % tid)

    # ---------------- 工程师资料（工程师设置弹窗，仅管理员） ----------------
    def _fetch_engineer_list(self):
        """工程师列表：返回 ([(eid, 姓名), ...], 接口路径, err)。"""
        data, err = self._api('GET', '/api/engineers')
        path = '/api/engineers'
        if err == 'login':
            return None, path, '会话已失效，请重新登录账号'
        if err or not data:
            return None, path, '读取工程师列表失败'
        if not data.get('ok', True):
            return None, path, data.get('msg') or '只有管理员才能设置工程师资料'
        lst = [(str(u['id']), u.get('name') or u.get('username') or '')
               for u in (data.get('engineers') or [])]
        self._last_engineers = lst
        return lst, path, None

    def _fetch_engineer_profile(self, eid, it_base='/api/engineers'):
        """读取工程师资料。返回 (prof, err)。"""
        data, err = self._api('GET', '/api/engineers')
        if err == 'login':
            return None, '会话已失效，请重新登录账号'
        if err or not data:
            return None, '读取异常'
        if not data.get('ok', True):
            return None, data.get('msg') or '只有管理员才能设置工程师资料'
        for u in (data.get('engineers') or []):
            if str(u['id']) == str(eid):
                tags = [str(t) for t in (u.get('tags') or [])]
                prof = {'eid': str(u['id']), 'it_base': '/api/engineers', 'csrf': '',
                        'username': u.get('username') or '',
                        'name': u.get('name') or '',
                        'mobile': u.get('mobile') or '',
                        'ext': u.get('ext') or '',
                        'tags': tags, 'tags_kind': 'input',
                        'tags_raw': '，'.join(tags),
                        'select_options': None}
                return prof, None
        return None, '工程师不存在'

    def save_engineer_profile(self, prof, name, mobile, ext, tags):
        """保存工程师资料（姓名/手机/分机/支持范围）。返回 (ok, msg)。"""
        data, err = self._api('POST', '/api/engineers/%s' % prof['eid'],
                              json={'name': name, 'mobile': mobile, 'ext': ext,
                                    'tags': [t.strip() for t in tags if t and t.strip()]})
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '保存失败'
        return bool(data.get('ok')), data.get('msg') or (
            '工程师资料已保存' if data.get('ok') else '保存未成功')

    def reset_engineer_password(self, prof, newpwd=RESET_PASSWORD):
        """把指定工程师的后台密码重置为 newpwd（默认 111111）。返回 (ok, msg)。"""
        data, err = self._api('POST', '/api/engineers/%s/reset_password' % prof['eid'],
                              json={'password': newpwd})
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '重置失败'
        return bool(data.get('ok')), data.get('msg') or (
            '密码已重置为 %s' % newpwd if data.get('ok') else '重置未成功')

    # ---------------- 账号/角色/U盘管理（新增）----------------
    def mgmt_get(self, path):
        """通用管理接口 GET，返回 (data, err)。err: login/error/None。"""
        data, err = self._api('GET', path, timeout=10)
        if err == 'login':
            return None, '会话已失效，请重新登录账号'
        if err or not data:
            return None, '读取失败，请检查服务器连接'
        if not data.get('ok', True):
            return None, data.get('msg') or '没有操作权限'
        return data, None

    def mgmt_post(self, path, payload):
        """通用管理接口 POST（JSON），返回 (ok, msg)。"""
        data, err = self._api('POST', path, timeout=10, json=payload)
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '提交失败，请检查服务器连接'
        return bool(data.get('ok')), data.get('msg') or ('操作成功' if data.get('ok') else '操作未成功')

    def mgmt_delete(self, path):
        """通用管理接口 DELETE，返回 (ok, msg)。"""
        data, err = self._api('DELETE', path, timeout=10)
        if err == 'login':
            return False, '会话已失效，请重新登录账号'
        if err or not data:
            return False, '提交失败，请检查服务器连接'
        return bool(data.get('ok')), data.get('msg') or ('已删除' if data.get('ok') else '删除未成功')

    def ensure_login(self):
        """确保后台会话可用（工程师设置等独立调用使用）。返回 None 表示成功。"""
        role, _ = self._login()
        if not role:
            return '无法登录后台：请检查账号密码和服务器地址'
        return None

    def stop(self):
        """停止监控：置位停止事件，监控线程会在最多约 2 秒内退出。"""
        self.stop_event.set()

    def run(self):
        self.log('监控线程启动')
        latest_id = None
        need_login = True
        consecutive_fail = 0
        last_refresh = 0.0

        while not self.stop_event.is_set():
            if need_login:
                role, name = self._login()
                if not role:
                    consecutive_fail += 1
                    if consecutive_fail == 1:
                        self.log('10 秒后重试')
                    self.stop_event.wait(10)
                    continue
                self.role = role
                self.user_name = name or ''
                need_login = False
                consecutive_fail = 0
                # 监控只做后台认证，不更新界面登录态（登录由「登录/退出」按钮负责）

            # 仅启动时（或重新登录后）拉取全部工单到面板
            if latest_id is None:
                ids, redo, err = self._get_ticket_ids()
                if err == 'login':
                    self.log('会话失效，重新登录（3 秒后）')
                    need_login = True
                    self.stop_event.wait(3)
                    continue
                if ids is None:
                    self.stop_event.wait(5)
                    continue
                # 基准取服务端全局最大工单号：自己列表为空时基准不为 0，
                # 否则会把已有旧工单反复当成“新工单”误报
                latest_id = max(max(ids) if ids else 0, self._srv_max_id or 0)
                infos = [self._decorate_status(self._fetch_ticket(t), redo)
                         for t in ids[:self.max_tickets]]
                self.tickets_cb(infos, latest_id)
                self.log('基准工单号 #%d，已加载 %d 条工单到面板（状态以后台为准）' % (latest_id, len(infos)))
                last_refresh = time.monotonic()

            # 每 refresh_sec 秒从后台重新拉取工单状态，同步到面板
            # 只更新后台业务状态；本地「确认/响铃」不受影响
            if latest_id is not None and (time.monotonic() - last_refresh) >= self.refresh_sec:
                ids, redo, err = self._get_ticket_ids()
                if err == 'login':
                    self.log('会话失效，重新登录（3 秒后）')
                    need_login = True
                    latest_id = None
                    self.stop_event.wait(3)
                    continue
                if ids is not None:
                    infos = [self._decorate_status(self._fetch_ticket(t), redo)
                             for t in ids[:self.max_tickets]]
                    # 同时传回完整工单号集合，供面板移除已不属于本账号的工单
                    self.status_cb(infos, set(ids))
                    self.log('已刷新工单状态（每 %d 秒）' % self.refresh_sec)
                last_refresh = time.monotonic()

            got, alert_max, my_alerts, err = self._check_sse(latest_id)
            if err == 'login':
                self.log('会话失效，重新登录（3 秒后）')
                need_login = True
                latest_id = None
                self.stop_event.wait(3)
                continue

            # 处理服务端持久化的指派/改派/重做提醒（离线期间累积的不丢）。
            # 不再「首次同步吞掉」：服务端按工程师留存 alert，工程师离线时被
            # 指派/改派/重做的工单，登录开启监控后必须逐条弹窗+响铃。
            aerr = self._process_alerts(my_alerts, alert_max)
            if aerr == 'login':
                self.log('会话失效，重新登录（3 秒后）')
                need_login = True
                latest_id = None
                self.stop_event.wait(3)
                continue

            if got:
                new_ids, new_redo, _ = self._get_ticket_ids()
                new_max = max(new_ids) if new_ids else 0
                info = None
                if new_max and new_max > (latest_id or 0):
                    info = self._decorate_status(self._fetch_ticket(new_max), new_redo)
                if info:
                    # 新工单真的出现在我的列表里（管理员/被自动指派）才弹窗响铃；
                    # 未指派的新单对工程师不可见，等管理员指派后走指派提醒
                    self.log('收到新工单 #%d！开始循环播放提示音（点「确认工单」停止）'
                             % new_max)
                    self.alert(info)
                # 基准始终推进到服务端全局最大工单号，避免列表为空时反复误报
                if (self._srv_max_id or 0) > (latest_id or 0):
                    latest_id = self._srv_max_id
                    if info:
                        self.log('基准更新为 #%d' % latest_id)
                self.stop_event.wait(2)
            else:
                self.stop_event.wait(2)

        self.log('监控已停止')

class ColorButton(tk.Button):
    """浅色按钮：用图片绘制渐变底和深色粗体字。

    配色沿用上一版方案：绿=登录/开始监控，红=退出/停止监控；
    轮廓与其他 ttk 按钮一致：直角矩形 + 1px 灰色细边框
    （Win10 标准按钮边框色 #adadad，悬停加深 #8a8a8a）。
    """

    # 与 ttk vista 按钮一致的边框色：常规灰，悬停加深
    OUTLINE_NORMAL = '#adadad'
    OUTLINE_ACTIVE = '#8a8a8a'

    PALETTES = {
        'login': {
            'normal': ((232, 245, 233), (214, 236, 216), (143, 196, 143), (28, 107, 42)),
            'active': ((214, 236, 216), (199, 227, 202), (123, 178, 123), (23, 89, 35)),
        },
        'logout': {
            'normal': ((253, 234, 234), (246, 218, 218), (217, 160, 160), (161, 43, 43)),
            'active': ((246, 218, 218), (239, 204, 204), (194, 135, 135), (137, 34, 34)),
        },
        'disabled': {
            'normal': ((238, 238, 238), (229, 229, 229), (188, 188, 188), (122, 122, 122)),
            'active': ((238, 238, 238), (229, 229, 229), (188, 188, 188), (122, 122, 122)),
        },
    }

    def __init__(self, master, text, kind, command=None, width=86, height=25):
        self._cb_text = str(text)
        self._cb_kind = kind if kind in self.PALETTES and kind != 'disabled' else 'login'
        self._cb_width = width
        self._cb_height = height
        self._cb_state = 'normal'
        self._cb_images = {}
        self._cb_pil = {}
        if Image:
            self._cb_render()
            initial = self._cb_image(self._cb_state, self._cb_kind)
            active = self._cb_image('active', self._cb_kind)
        else:
            initial = active = None
        tk.Button.__init__(self, master, text='', image=initial,
                           command=command, bd=0, highlightthickness=0,
                           bg='#f0f0f0', activebackground='#f0f0f0', cursor='hand2')
        self.bind('<Enter>', lambda _e: self._cb_hover(True))
        self.bind('<Leave>', lambda _e: self._cb_hover(False))

    def _cb_font(self):
        if not ImageFont:
            return None
        # 与其他 ttk 按钮的 9 号字视觉一致：Windows 下约为 12 像素，常规字重。
        for path in ('C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simsun.ttc'):
            try:
                return ImageFont.truetype(path, 12)
            except Exception:
                pass
        try:
            return ImageFont.load_default()
        except Exception:
            return None

    def _cb_image(self, state, kind):
        key = (state, kind)
        if key in self._cb_images:
            return self._cb_images[key]
        if not Image:
            return None
        photo = self._cb_render_image(state, kind)
        self._cb_images[key] = photo
        return photo

    def _cb_render_image(self, state, kind):
        """绘制按钮图并返回 PIL 图（同时缓存，供测试/渲染共用）。"""
        key = (state, kind)
        palette = self.PALETTES['disabled' if state == 'disabled' else kind]
        top, bottom, border, fg = palette['active' if state == 'active' else 'normal']
        w, h = self._cb_width, self._cb_height
        grad = Image.new('RGBA', (w, h), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        for y in range(h):
            t = y / float(max(1, h - 1))
            c = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
            gd.line((0, y, w, y), fill=c + (255,))
        mask = Image.new('L', (w, h), 0)
        md = ImageDraw.Draw(mask)
        md.rectangle((0, 0, w - 1, h - 1), fill=255)
        img = Image.new('RGBA', (w, h), (0, 0, 0, 0))
        img.paste(grad, (0, 0), mask)
        d = ImageDraw.Draw(img)
        oc = self.OUTLINE_ACTIVE if state == 'active' else self.OUTLINE_NORMAL
        outline = tuple(int(oc[i:i + 2], 16) for i in (1, 3, 5)) + (255,)
        d.rectangle((0, 0, w - 1, h - 1), outline=outline, width=1)
        font = self._cb_font()
        if font:
            try:
                box = d.textbbox((0, 0), self._cb_text, font=font)
                tw, th = box[2] - box[0], box[3] - box[1]
                ox, oy = box[0], box[1]
            except Exception:
                tw, th = d.textsize(self._cb_text, font=font)
                ox, oy = 0, 0
            # 按可见文字包围盒居中，抵消字体自身的上/左留白。
            d.text(((w - tw) // 2 - ox, (h - th) // 2 - oy), self._cb_text,
                   font=font, fill=fg + (255,))
        self._cb_pil[key] = img
        return ImageTk.PhotoImage(img)

    def _cb_render(self):
        self._cb_images = {}
        self._cb_pil = {}
        self._cb_image('normal', self._cb_kind)
        self._cb_image('active', self._cb_kind)
        self._cb_image('disabled', self._cb_kind)

    def _cb_hover(self, entering):
        if self._cb_state == 'disabled' or not Image:
            return
        state = 'active' if entering else 'normal'
        tk.Button.configure(self, {'image': self._cb_image(state, self._cb_kind)})

    def configure(self, cnf=None, **kw):
        updates = {}
        if isinstance(cnf, dict):
            updates.update(cnf)
        elif cnf is not None:
            updates[cnf] = kw.pop('value', None)
        updates.update(kw)
        text = updates.pop('text', None)
        kind = updates.pop('kind', None)
        state = updates.pop('state', None)
        changed = False
        if text is not None and str(text) != self._cb_text:
            self._cb_text = str(text)
            changed = True
        if kind is not None and kind in self.PALETTES and kind != 'disabled':
            self._cb_kind = kind
            changed = True
        if changed and Image:
            self._cb_render()
        if state is not None:
            self._cb_state = 'disabled' if str(state) == 'disabled' else 'normal'
            # 真正设置 tk 控件状态：禁用后不再响应点击（同时图片也切到 disabled 版）
            updates['state'] = (tk.DISABLED if str(state) == 'disabled'
                                else tk.NORMAL)
        if Image:
            updates['image'] = self._cb_image(self._cb_state, self._cb_kind)
        return tk.Button.configure(self, updates)


def _norm_perms(perms):
    """权限点列表归一化：兼容 [{'id','label'}] 与 [('id','label')] 两种格式。"""
    out = []
    for p in (perms or []):
        if isinstance(p, dict):
            out.append({'id': p.get('id', ''), 'label': p.get('label', p.get('id', ''))})
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            out.append({'id': p[0], 'label': p[1]})
    return out


class _AccountForm(tk.Toplevel):
    """账号新增/编辑表单：账号(只读编辑)、姓名、角色、手机、分机、支持范围、密码。"""
    def __init__(self, master, roles, title, account=None, on_submit=None):
        super().__init__(master)
        self.title(title)
        self.resizable(False, False)
        self.on_submit = on_submit
        self.account = account
        g = ttk.LabelFrame(self, text=title, padding=10)
        g.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
        self.vars = {}
        editing = account is not None
        fields = [
            ('username', '账号：', 30, editing),
            ('name', '姓名：', 30, False),
            ('mobile', '手机：', 30, False),
            ('ext', '分机：', 30, False),
            ('tags', '支持范围：', 36, False),
        ]
        row = 0
        for key, label, width, readonly in fields:
            ttk.Label(g, text=label, width=10).grid(row=row, column=0, sticky=tk.W, pady=4)
            raw = account.get(key, '') if editing else ''
            if key == 'tags' and isinstance(raw, (list, tuple)):
                raw = ','.join(str(x) for x in raw)  # 支持范围：逗号分隔，与工程师资料一致
            else:
                raw = str(raw or '')
            v = tk.StringVar(value=raw)
            ent = ttk.Entry(g, textvariable=v, width=width,
                            state=tk.DISABLED if readonly else tk.NORMAL)
            ent.grid(row=row, column=1, columnspan=2, sticky=tk.W, pady=4)
            self.vars[key] = v
            row += 1
        # 角色下拉：显示角色名（label），提交时映射回角色标识（name）
        ttk.Label(g, text='角色：', width=10).grid(row=row, column=0, sticky=tk.W, pady=4)
        self.role_var = tk.StringVar()
        names = [r['name'] for r in roles]
        labels = {r['name']: r['label'] for r in roles}
        self._label_to_name = {r['label']: r['name'] for r in roles}
        display_values = [r['label'] for r in roles]
        cur_name = (account or {}).get('role', names[0] if names else '')
        cur_label = labels.get(cur_name, cur_name)
        cb = ttk.Combobox(g, textvariable=self.role_var, values=display_values,
                          state='readonly', width=28)
        cb.grid(row=row, column=1, columnspan=2, sticky=tk.W, pady=4)
        if cur_label in display_values:
            self.role_var.set(cur_label)
        elif display_values:
            self.role_var.set(display_values[0])
        row += 1
        # 密码：提示另起一行，避免与输入框同格重叠把输入框挤成一条横线
        ttk.Label(g, text='密码：', width=10).grid(row=row, column=0, sticky=tk.W, pady=4)
        self.pwd_var = tk.StringVar()
        ttk.Entry(g, textvariable=self.pwd_var, width=30, show='●').grid(
            row=row, column=1, columnspan=2, sticky=tk.W, pady=4)
        row += 1
        ttk.Label(g, text='留空表示不改动；新增留空默认 111111',
                  foreground='gray').grid(row=row, column=1, columnspan=2, sticky=tk.W)
        row += 1

        bar = ttk.Frame(self, padding=(12, 0, 12, 12))
        bar.pack(fill=tk.X)
        ttk.Button(bar, text='确定', width=10, command=self._ok).pack(side=tk.RIGHT, padx=4)
        ttk.Button(bar, text='取消', width=10,
                   command=self.destroy).pack(side=tk.RIGHT, padx=4)
        self.update_idletasks()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        x = max(0, (self.winfo_screenwidth() - w) // 2)
        y = max(0, (self.winfo_screenheight() - h) // 2 - 30)
        self.geometry('%dx%d+%d+%d' % (w, h, x, y))

    def _ok(self):
        name = self.vars['name'].get().strip()
        if not name:
            messagebox.showwarning('账号', '请填写姓名', parent=self)
            return
        if not self.account and not self.vars['username'].get().strip():
            messagebox.showwarning('账号', '请填写账号', parent=self)
            return
        role_display = self.role_var.get().strip()
        role_name = self._label_to_name.get(role_display, role_display)
        payload = {
            'name': name,
            'role': role_name,  # 提交角色标识，兼容后台
            'mobile': self.vars['mobile'].get().strip(),
            'ext': self.vars['ext'].get().strip(),
            'tags': self.vars['tags'].get().strip(),  # 逗号分隔字符串，后台会 split
        }
        if not self.account:
            payload['username'] = self.vars['username'].get().strip()
        pwd = self.pwd_var.get()
        if pwd:
            payload['password'] = pwd
        if self.on_submit:
            self.on_submit(payload)
        self.destroy()


class _RoleForm(tk.Toplevel):
    """角色新增/编辑：显示名 + 权限点勾选。"""
    def __init__(self, master, perms, title, role=None, on_submit=None, hide_usb=False):
        super().__init__(master)
        self.title(title)
        self.on_submit = on_submit
        all_perms = _norm_perms(perms)
        # 非 admin 账号不显示（也不能授予）U 盘管控权限点
        self.perms = [p for p in all_perms if not (hide_usb and p['id'] == 'usb.manage')]
        # 隐藏时保留该角色原有的 usb.manage，避免保存后被动丢失
        self._keep_usb = bool(hide_usb and 'usb.manage' in set((role or {}).get('perms', [])))
        g = ttk.LabelFrame(self, text=title, padding=10)
        g.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
        editing = role is not None
        self._is_new = not editing
        self.name_var = tk.StringVar(value=(role or {}).get('name', ''))
        self.label_var = tk.StringVar(value=(role or {}).get('label', ''))
        ttk.Label(g, text='角色标识：', width=10).grid(row=0, column=0, sticky=tk.W, pady=4)
        ent = ttk.Entry(g, textvariable=self.name_var, width=20,
                        state=tk.DISABLED if editing else tk.NORMAL)
        ent.grid(row=0, column=1, sticky=tk.W, pady=4)
        ttk.Label(g, text='显示名：', width=10).grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(g, textvariable=self.label_var, width=20).grid(row=1, column=1, sticky=tk.W, pady=4)
        ttk.Label(g, text='权限点（勾选即授予）：', foreground='#1f4e79').grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(8, 2))
        self.perm_vars = {}
        cur = set((role or {}).get('perms', []))
        r = 3
        for p in self.perms:
            v = tk.BooleanVar(value=(p['id'] in cur))
            self.perm_vars[p['id']] = v
            ttk.Checkbutton(g, text='%s（%s）' % (p['label'], p['id']),
                            variable=v).grid(row=r, column=0, columnspan=2,
                                             sticky=tk.W, pady=1)
            r += 1
        bar = ttk.Frame(self, padding=(12, 0, 12, 12))
        bar.pack(fill=tk.X)
        ttk.Button(bar, text='确定', width=10, command=self._ok).pack(side=tk.RIGHT, padx=4)
        ttk.Button(bar, text='取消', width=10, command=self.destroy).pack(side=tk.RIGHT, padx=4)
        self.update_idletasks()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        x = max(0, (self.winfo_screenwidth() - w) // 2)
        y = max(0, (self.winfo_screenheight() - h) // 2 - 30)
        self.geometry('%dx%d+%d+%d' % (w, h, x, y))

    def _ok(self):
        label = self.label_var.get().strip()
        if not label:
            messagebox.showwarning('角色', '请填写显示名', parent=self)
            return
        payload = {'label': label,
                   'perms': [pid for pid, v in self.perm_vars.items() if v.get()]}
        if self._keep_usb:
            payload['perms'].append('usb.manage')
        if self._is_new:
            nm = self.name_var.get().strip()
            if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', nm):
                messagebox.showwarning('角色', '角色标识只能用字母、数字、下划线，且以字母开头',
                                       parent=self)
                return
            payload['name'] = nm
        if self.on_submit:
            self.on_submit(payload)
        self.destroy()


class App:
    def __init__(self, root):
        self.root = root
        self.root.geometry('640x410')
        self.root.resizable(False, False)
        # 窗口标题栏图标（Windows 下用 ico；失败则保持默认图标）
        try:
            self.root.iconbitmap(resource_path('app.ico'))
        except Exception:
            pass
        # 授权状态
        self.machine = lc.collect_machine_id() if lc else 'UNAVAILABLE'
        self.registered = is_registered(self.machine)
        cfg = load_config()
        # 注册后可在「设置」里修改的自定义项：界面标题、服务器地址
        self.app_title = (cfg.get('title_base') or TITLE_BASE).strip()
        self.host = (cfg.get('host') or DEFAULT_HOST).strip()
        self.root.title(self.app_title + '  ' + COPYRIGHT)
        # 工程师可调参数（「工程师设置」弹窗）：刷新/响铃间隔与面板容量
        self.refresh_sec = self._to_int(cfg.get('refresh_sec'), STATUS_REFRESH_SEC, 5)
        self.bell_sec = self._to_int(cfg.get('bell_sec'), 5, 1)
        self.max_tickets = self._to_int(cfg.get('max_tickets'), MAX_TICKETS, 1)
        self.role = tk.StringVar(value=cfg.get('role', ROLE_ADMIN))
        # 账号：登录过就记住；密码：仅勾选「记住密码」时保存
        self.saved_username = (cfg.get('username') or '').strip()
        self.saved_password = unprotect_password(cfg.get('password', '')) if cfg.get('remember_pwd') else ''
        self.remember_pwd = tk.BooleanVar(value=bool(cfg.get('remember_pwd')))
        self.username = tk.StringVar(value=self.saved_username)
        self.password = tk.StringVar(value=self.saved_password)
        # 登录态：账号/姓名/角色（登录后显示，未登录隐藏账号密码框）
        self.logged_in = False
        self.login_name = ''
        self.login_role = ''
        self.login_user = ''
        self.login_pwd = ''
        self.eng_client = None  # 工程师设置专用后台会话（登录后建立）
        self.sound = tk.StringVar(value=cfg.get('sound', ''))
        self.monitor = None
        self.running = False
        self._alarm_stop = None
        self._alarm_thread = None

        # 工单数据（与窗口解耦，关窗不丢）
        self.tickets = {}       # tid -> info dict，info 含 confirmed/status
        self.saved_status = load_ticket_status()  # 上次运行保存的工单状态（重启后恢复）
        self.alert_seq_map = load_alert_seq_map()  # 各账号已处理的指派提醒序号（离线指派不丢）
        self.pending = set()    # 未确认的工单号（有则继续响铃）
        self.current_tid = None # 当前选中工单
        self.panel = None       # 工单面板 Toplevel
        self.panel_list = None  # 左侧 Listbox
        self.panel_text = None  # 右侧 Text
        self._remote_val = ''
        self._photo_refs = []   # 保留截图 PhotoImage 引用，防止被 GC 导致图片不显示
        self._build_ui()
        self._check_update_async()  # 后台检查新版本（不阻塞界面启动）

    # ---------- 一机一码授权 ----------
    @staticmethod
    def _to_int(val, default, minimum):
        """配置里的整数参数：非法或缺省时用默认值，且不小于下限。"""
        try:
            n = int(str(val).strip())
        except (TypeError, ValueError):
            return default
        return n if n >= minimum else minimum

    def _copy_machine(self):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.machine)
            self.root.update()
            messagebox.showinfo('已复制', '机器码已复制到剪贴板：\n' + self.machine,
                             parent=self._msg_parent())
        except Exception:
            pass

    def _update_start_state(self):
        """开始/停止监控按钮：未注册或未登录账号时置灰；运行中保持可用。"""
        if hasattr(self, 'btn_start'):
            usable = self.registered and (self.logged_in or self.running)
            self.btn_start.configure(state=tk.NORMAL if usable else tk.DISABLED)

    def _update_license_ui(self):
        if self.registered:
            self.lic_status.configure(text='● 已注册（授权有效）', foreground='green')
        else:
            self.lic_status.configure(text='● 未注册 — 请把机器码发给软件作者获取注册码',
                                      foreground='red')
        self._update_start_state()
        if hasattr(self, 'btn_panel'):
            self.btn_panel.configure(state=tk.NORMAL
                                     if self.registered and self.running else tk.DISABLED)
        if hasattr(self, 'btn_settings'):
            self.btn_settings.configure(state=tk.NORMAL if self.registered else tk.DISABLED)
        # 授权徽标：仅注册状态显示
        if hasattr(self, '_badge_lbl'):
            if self.registered:
                self._badge_lbl.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(8, 2))
            else:
                self._badge_lbl.pack_forget()
        if hasattr(self, 'btn_login'):
            self.btn_login.configure(state=tk.NORMAL if self.registered else tk.DISABLED)

    def _badge_file(self):
        """授权徽标图片路径：打包后从 _MEIPASS 读取，源码运行时从脚本目录读取。"""
        base = getattr(sys, '_MEIPASS', '') or os.path.dirname(os.path.abspath(__file__))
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
        self._raise_front(top)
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

    def _msg_parent(self, prefer=None):
        """messagebox 的父窗口：优先用传入的弹窗（提示由该弹窗触发的场景，
        保证提示框显示在弹窗之上），其次工单面板，最后主窗口。"""
        if prefer is not None:
            try:
                if prefer.winfo_exists():
                    return prefer
            except tk.TclError:
                pass
        if self.panel and self.panel.winfo_exists():
            return self.panel
        return self.root

    def _raise_front(self, win, parent=None):
        """把弹窗提到最前（不使用永久置顶，避免挡住其他程序）：
        - transient 让弹窗保持在父窗口上方；
        - 显示后 80ms / 400ms 再提升并抢焦点，确保刚弹出时不被别的窗口盖住。"""
        if parent is None:
            parent = self._msg_parent()
        try:
            if parent is not None and parent.winfo_exists():
                win.transient(parent)
        except tk.TclError:
            pass

        def _raise():
            try:
                win.lift()
                win.focus_force()
            except tk.TclError:
                pass
        _raise()
        win.after(80, _raise)
        win.after(400, _raise)

    def _open_register(self):
        if not lc:
            messagebox.showerror('错误', '授权模块不可用', parent=self._msg_parent())
            return
        top = tk.Toplevel(self.root)
        top.title('软件注册')
        top.geometry('520x300')
        top.resizable(False, False)
        self._raise_front(top)
        ttk.Label(top, text='一机一码注册', font=('Microsoft YaHei', 12, 'bold')).pack(pady=(12, 6))
        ttk.Label(top, text='本机机器码（发给软件作者获取注册码）：', foreground='gray').pack()
        mc_frame = ttk.Frame(top); mc_frame.pack(fill=tk.X, padx=20, pady=4)
        mc_entry = ttk.Entry(mc_frame, font=('Consolas', 11))
        mc_entry.insert(0, self.machine)
        mc_entry.configure(state='readonly')
        mc_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(mc_frame, text='复制', command=self._copy_machine, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Label(top, text='注册码：').pack(pady=(10, 2))
        code_var = tk.StringVar()
        code_entry = ttk.Entry(top, textvariable=code_var, width=64)
        code_entry.pack(fill=tk.X, padx=20)
        code_entry.focus_set()
        msg = ttk.Label(top, text='', foreground='gray')
        msg.pack(pady=4)

        def do_register():
            code = code_var.get()
            if lc.verify_license(self.machine, code, PUB_E, PUB_N):
                save_license(self.machine, code.strip())
                self.registered = True
                self._update_license_ui()
                msg.configure(text='注册成功，功能已解锁！', foreground='green')
                top.after(600, top.destroy)
            else:
                msg.configure(text='注册码无效或不是发给本机器码的，请核对后重试。', foreground='red')

        ttk.Button(top, text='注册', command=do_register, width=12).pack(pady=6)

    def _open_settings(self):
        """设置窗口（注册后可用）：常规设置（标题/服务器）+ 提示音 + 取消/保存。"""
        top = tk.Toplevel(self.root)
        top.title('设置')
        top.geometry('520x340')
        top.resizable(False, False)
        self._raise_front(top)

        # —— 常规设置 ——
        g1 = ttk.LabelFrame(top, text='常规设置', padding=8)
        g1.pack(fill=tk.X, padx=16, pady=(12, 6))
        r1 = ttk.Frame(g1); r1.pack(fill=tk.X, pady=4)
        ttk.Label(r1, text='标题：', width=8).pack(side=tk.LEFT)
        title_var = tk.StringVar(value=self.app_title)
        ttk.Entry(r1, textvariable=title_var, width=32).pack(side=tk.LEFT, fill=tk.X, expand=True)
        r2 = ttk.Frame(g1); r2.pack(fill=tk.X, pady=4)
        ttk.Label(r2, text='服务器：', width=8).pack(side=tk.LEFT)
        host_var = tk.StringVar(value=self.host)
        ttk.Entry(r2, textvariable=host_var, width=32).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(g1, text='服务器地址格式如 127.0.0.1:8080；修改后下次开始监控生效。',
                  foreground='gray').pack(anchor=tk.W, pady=(4, 0))

        # —— 提示音 ——
        g2 = ttk.LabelFrame(top, text='提示音', padding=8)
        g2.pack(fill=tk.X, padx=16, pady=6)
        sound_var = tk.StringVar(value=self.sound.get())
        r3 = ttk.Frame(g2); r3.pack(fill=tk.X, pady=4)
        ttk.Label(r3, text='提示音：', width=8).pack(side=tk.LEFT)
        ttk.Entry(r3, textvariable=sound_var, width=24).pack(side=tk.LEFT, fill=tk.X, expand=True)

        def pick_sound():
            p = filedialog.askopenfilename(
                filetypes=[('音频文件', '*.wav *.mp3'), ('所有文件', '*.*')],
                parent=top)
            if p:
                sound_var.set(p)

        def test_sound():
            play_sound(sound_var.get().strip())

        r4 = ttk.Frame(g2); r4.pack(fill=tk.X, pady=4)
        ttk.Button(r4, text='选择…', command=pick_sound, width=8).pack(side=tk.LEFT, padx=(64, 4))
        ttk.Button(r4, text='试听提示音', command=test_sound, width=12).pack(side=tk.LEFT, padx=4)
        ttk.Button(r4, text='恢复内置', command=lambda: sound_var.set(''), width=10).pack(side=tk.LEFT, padx=4)
        ttk.Label(g2, text='留空则用内置语音提示音；可自选 wav / mp3 文件替换。',
                  foreground='gray').pack(anchor=tk.W, pady=(4, 0))

        def do_save():
            self.app_title = title_var.get().strip() or TITLE_BASE
            self.host = host_var.get().strip() or DEFAULT_HOST
            self.sound.set(sound_var.get().strip())
            save_config(self._cfg())
            self.title_label.configure(text=self.app_title)
            self.root.title(self.app_title + '  ' + COPYRIGHT)
            top.destroy()
            self._log('设置已保存：标题「%s」、服务器 %s（下次监控生效）' % (self.app_title, self.host))
            messagebox.showinfo('设置', '设置已保存。\n\n标题已立即更新；\n服务器地址将在下次开始监控时生效。',
                                parent=self._msg_parent())

        bar = ttk.Frame(top); bar.pack(fill=tk.X, padx=16, pady=12)
        ttk.Button(bar, text='取消', command=top.destroy, width=10).pack(side=tk.RIGHT, padx=4)
        ttk.Button(bar, text='保存', command=do_save, width=10).pack(side=tk.RIGHT, padx=4)

    def _build_ui(self):
        frm = ttk.Frame(self.root, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        self.title_label = ttk.Label(frm, text=self.app_title, font=('Microsoft YaHei', 14, 'bold'))
        self.title_label.pack(pady=(0, 10))

        # 授权状态行：左侧机器码 + 注册入口，右侧金色授权徽标
        lic_row = ttk.LabelFrame(frm, text='授权', padding=6)
        lic_row.pack(fill=tk.X, pady=(0, 8))
        lic_left = ttk.Frame(lic_row)
        lic_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.lic_status = ttk.Label(lic_left, text='', foreground='green')
        self.lic_status.pack(anchor=tk.W)
        mc_row = ttk.Frame(lic_left); mc_row.pack(fill=tk.X, pady=(3, 0))
        ttk.Label(mc_row, text='机器码：', width=8).pack(side=tk.LEFT)
        ttk.Label(mc_row, text=self.machine, foreground='blue',
                  font=('Consolas', 10, 'bold')).pack(side=tk.LEFT)
        ttk.Button(mc_row, text='复制', command=self._copy_machine, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Button(mc_row, text='注册', command=self._open_register, width=6).pack(side=tk.LEFT)
        self.btn_settings = ttk.Button(mc_row, text='设置', command=self._open_settings, width=6)
        self.btn_settings.pack(side=tk.LEFT, padx=(4, 0))
        # 金色授权徽标：放在授权栏右侧，垂直居中；仅注册状态显示，双击放大查看
        self._badge_img = self._load_badge_image()
        self._badge_lbl = None
        if self._badge_img:
            self._badge_lbl = ttk.Label(lic_row, image=self._badge_img, cursor='hand2')
            self._badge_lbl.bind('<Double-Button-1>', lambda e: self._show_badge_large())
        self._update_license_ui()

        # 账号区：未登录显示账号/密码/记住密码/登录；登录后显示当前账号+姓名+角色/退出
        self.cred_frame = ttk.Frame(frm)
        self.cred_frame.pack(fill=tk.X, pady=4)

        self.login_frame = ttk.Frame(self.cred_frame)
        ttk.Label(self.login_frame, text='账号：').pack(side=tk.LEFT)
        ttk.Entry(self.login_frame, textvariable=self.username, width=18).pack(side=tk.LEFT)
        ttk.Label(self.login_frame, text='密码：').pack(side=tk.LEFT, padx=(16, 0))
        ttk.Entry(self.login_frame, textvariable=self.password, width=18,
                  show='●').pack(side=tk.LEFT)
        ttk.Checkbutton(self.login_frame, text='记住密码',
                        variable=self.remember_pwd).pack(side=tk.LEFT, padx=(16, 0))
        self.btn_login = ColorButton(self.login_frame, '登录', 'login',
                                     command=self._do_login)
        self.btn_login.pack(side=tk.LEFT, padx=(14, 0))

        # 自绘信息条：边框上方保持面板底色，边框下方才是浅蓝信息条；
        # “当前登录”只绘制文字，压在边框中间，不遮挡蓝色区域。
        self.logged_frame = tk.Canvas(self.cred_frame, bg='#f0f0f0',
                                      highlightthickness=0, bd=0)
        info = tk.Frame(self.logged_frame, bg='#e8f3fc')
        self.logged_info = info
        self._logged_window = self.logged_frame.create_window(
            0, 0, anchor='nw', window=info)
        self._logged_bg = self.logged_frame.create_rectangle(
            0, 0, 0, 0, fill='#e8f3fc', outline='')
        self._logged_border_items = []
        for _i in range(5):
            self._logged_border_items.append(self.logged_frame.create_line(
                0, 0, 0, 0, fill='#b8d8f0', width=1))
        self._logged_title = self.logged_frame.create_text(
            10, 0, text='当前登录', anchor='w', fill='#000000',
            font=('Microsoft YaHei', 9))
        self.logged_frame.bind('<Configure>', self._draw_logged_frame)
        info.bind('<Configure>',
                  lambda _e: self.logged_frame.after_idle(self._draw_logged_frame))
        # pady 让信息条上下各留 3px，右侧按钮组居中后不会贴住上下边框
        tk.Label(info, text='账号：', bg='#e8f3fc', foreground='#5b6b7b').pack(
            side=tk.LEFT, pady=3)
        self.info_user = tk.Label(info, text='', bg='#e8f3fc', foreground='#1f4e79',
                                  font=('Microsoft YaHei', 10, 'bold'))
        self.info_user.pack(side=tk.LEFT, pady=3)
        tk.Label(info, text='   |   姓名：', bg='#e8f3fc', foreground='#5b6b7b').pack(
            side=tk.LEFT, pady=3)
        self.info_name = tk.Label(info, text='', bg='#e8f3fc', foreground='#1f4e79',
                                  font=('Microsoft YaHei', 10, 'bold'))
        self.info_name.pack(side=tk.LEFT, pady=3)
        tk.Label(info, text='   |   角色：', bg='#e8f3fc', foreground='#5b6b7b').pack(
            side=tk.LEFT, pady=3)
        # role_label 保留原有名字，兼容 _set_role_display / _toggle 的调用
        self.role_label = tk.Label(info, text='', bg='#e8f3fc', foreground='#1f4e79',
                                   font=('Microsoft YaHei', 10, 'bold'))
        self.role_label.pack(side=tk.LEFT, pady=3)
        # 按钮组作为画布内的独立窗口项，右端对齐信息条边框内侧；
        # 画布宽度是自绘的，用画布坐标定位比 pack 更稳，不会被右侧边框裁切。
        self.logged_btns = tk.Frame(self.logged_frame, bg='#e8f3fc')
        self.btn_logout = ColorButton(self.logged_btns, '退出', 'logout',
                                      command=self._do_logout)
        self.btn_logout.pack(side=tk.RIGHT)
        self.btn_chpwd = ttk.Button(self.logged_btns, text='修改密码', width=10,
                                    command=self._open_change_password)
        self.btn_chpwd.pack(side=tk.RIGHT, padx=(0, 6))
        self._btns_window = self.logged_frame.create_window(
            0, 0, anchor='e', window=self.logged_btns)

        btns = ttk.Frame(frm); btns.pack(fill=tk.X, pady=10)
        self.btn_start = ColorButton(btns, '开始监控', 'login', command=self._toggle)
        self.btn_start.pack(side=tk.LEFT, padx=2)
        self.btn_panel = ttk.Button(btns, text='工单面板', command=self._open_panel)
        self.btn_panel.pack(side=tk.LEFT, padx=2)
        # 新增：账号管理 / 角色管理（非管理员置灰）；U 盘管控（仅 admin 账号显示）
        self.btn_accounts = ttk.Button(btns, text='账号管理',
                                       command=self._open_accounts, state=tk.DISABLED)
        self.btn_accounts.pack(side=tk.LEFT, padx=2)
        self.btn_roles = ttk.Button(btns, text='角色管理',
                                    command=self._open_roles, state=tk.DISABLED)
        self.btn_roles.pack(side=tk.LEFT, padx=2)
        self.btn_usb = ttk.Button(btns, text='U盘管控',
                                  command=self._open_usb, state=tk.DISABLED)
        self.btn_port = ttk.Button(btns, text='端口管控',
                                   command=self._open_port, state=tk.DISABLED)
        self.btn_ip = ttk.Button(btns, text='IP管控',
                                 command=self._open_ip, state=tk.DISABLED)
        # 初始不 pack，登录时若为 admin 账号才 pack 出来

        ttk.Label(frm, text='运行状态：').pack(anchor=tk.W)
        self.status = tk.Text(frm, height=8, state=tk.DISABLED)
        self.status.pack(fill=tk.BOTH, expand=True)
        # 按钮已创建，刷新一次授权门禁状态
        self._update_license_ui()
        # 初始显示未登录账号区（登录态由 _apply_login_ui 切换）
        self._apply_login_ui()

    # ---------- 登录 / 退出 ----------
    def _draw_logged_frame(self, _event=None):
        """绘制「当前登录」信息条：上方底色、边框压文字、下方浅蓝内容。"""
        c = self.logged_frame
        if not c.winfo_exists():
            return
        c.update_idletasks()
        info = self.logged_info
        info.update_idletasks()
        w = max(1, c.winfo_width())
        bbox = c.bbox(self._logged_title)
        if not bbox:
            return
        tx0, ty0, tx1, ty1 = bbox
        # 以文字高度的一半作为边框位置，保证文字垂直压在边框中间。
        border_y = max(1, (ty1 - ty0) // 2)
        c.coords(self._logged_title, 10, border_y)
        ih = info.winfo_reqheight()
        # 与原 LabelFrame 的 padx=8 / pady=6 保持一致
        h = border_y + 1 + 6 + ih + 6 + 1
        if abs(int(c.winfo_height()) - h) > 1:
            c.configure(height=h)
            return
        x0, x1 = 0, max(1, w - 1)
        gap = 5
        c.coords(self._logged_bg, x0 + 1, border_y + 1, x1 - 1, h - 2)
        segments = (
            (x0, border_y, max(x0 + 1, tx0 - gap), border_y),
            (min(x1 - 1, tx1 + gap), border_y, x1, border_y),
            (x0, border_y, x0, h - 1),
            (x1, border_y, x1, h - 1),
            (x0, h - 1, x1, h - 1),
        )
        for item, crd in zip(self._logged_border_items, segments):
            c.coords(item, *crd)
        c.coords(self._logged_window, x0 + 1 + 8, border_y + 1 + 6)
        c.itemconfigure(self._logged_window,
                        width=max(1, x1 - x0 - 2 - 16))
        # 按钮组：右端贴信息条内边距，垂直居中于浅蓝内容区
        if hasattr(self, '_btns_window'):
            c.coords(self._btns_window, x1 - 8, border_y + 1 + 6 + ih // 2)

    def _apply_login_ui(self):
        """按 self.logged_in 切换「账号密码登录区」与「当前登录信息条」。"""
        def ui():
            if self.logged_in:
                self.login_frame.pack_forget()
                self.logged_frame.pack(fill=tk.X)
                self.root.after_idle(self._draw_logged_frame)
                self.info_user.configure(text=self.username.get().strip())
                self.info_name.configure(text=self.login_name or '')
                # 角色文字：管理员 / 工程师（兼容旧 role_label 引用）
                self.role_label.configure(text=self.login_role or '')
            else:
                self.logged_frame.pack_forget()
                self.login_frame.pack(fill=tk.X)
            self._update_start_state()
        self.root.after(0, ui)

    def _make_eng_client(self):
        """工程师设置专用后台会话：复用 Monitor 的接口方法，
        独立登录、独立会话，开始/停止监控不影响其可用性。"""
        cfg = {'host': (self.host or DEFAULT_HOST).strip(),
               'username': self.login_user, 'password': self.login_pwd}
        return Monitor(cfg, lambda *a, **k: None, lambda *a, **k: None,
                       lambda *a, **k: None, lambda *a, **k: None)

    def _is_login_admin(self):
        """当前登录账号是否管理员（不依赖监控是否运行）。"""
        return bool(self.logged_in and self.login_role == ROLE_ADMIN)

    def _apply_manage_buttons(self):
        """按登录角色刷新管理按钮：账号/角色管理=管理员可用否则置灰；
        U 盘管控=仅 admin 账号的管理员显示，其他人隐藏。"""
        def ui():
            admin = self._is_login_admin()
            for b in (getattr(self, 'btn_accounts', None), getattr(self, 'btn_roles', None)):
                if b is not None and b.winfo_exists():
                    b.configure(state=tk.NORMAL if admin else tk.DISABLED)
            show = bool(admin and (self.login_user or '').strip() == 'admin')
            for key in ('btn_usb', 'btn_port', 'btn_ip'):
                b = getattr(self, key, None)
                if b is not None and b.winfo_exists():
                    if show:
                        if not b.winfo_ismapped():
                            b.pack(side=tk.LEFT, padx=2)
                        b.configure(state=tk.NORMAL)
                    else:
                        b.pack_forget()
                        b.configure(state=tk.DISABLED)
        self.root.after(0, ui)

    def _do_login(self):
        """登录按钮：校验账号密码，成功则记住账号、按勾选记住密码，并切到信息条。"""
        user = self.username.get().strip()
        pwd = self.password.get()
        if not user or not pwd:
            messagebox.showwarning('登录', '请填写账号和密码', parent=self._msg_parent())
            return
        host = (self.host or DEFAULT_HOST).strip() or DEFAULT_HOST
        try:
            r = requests.post('http://%s/api/login' % host,
                              data={'username': user, 'password': pwd}, timeout=8,
                              headers={'Connection': 'close'})
            data = r.json()
        except Exception as e:
            messagebox.showerror('登录', '无法连接服务器：%s' % e, parent=self._msg_parent())
            return
        if not data or not data.get('ok'):
            messagebox.showerror('登录', (data or {}).get('msg') or '账号或密码错误',
                                 parent=self._msg_parent())
            return
        role = data.get('role')
        if role not in (ROLE_ADMIN, ROLE_SUPPORT):
            messagebox.showerror('登录', '账号角色异常：后台只认管理员/工程师',
                                 parent=self._msg_parent())
            return
        # 记住账号（总是）；记住密码（勾选才存）
        self.saved_username = user
        cfg = self._cfg()
        cfg['username'] = user
        if self.remember_pwd.get():
            cfg['password'] = protect_password(pwd)
            cfg['remember_pwd'] = True
            self.saved_password = pwd
        else:
            cfg['password'] = ''
            cfg['remember_pwd'] = False
            self.saved_password = ''
        save_config(cfg)
        self.logged_in = True
        self.login_name = data.get('name') or ''
        self.login_role = role
        self.role.set(role)
        # 记住本次登录凭据（仅内存），并建立工程师设置专用后台会话
        self.login_user = user
        self.login_pwd = pwd
        self.eng_client = self._make_eng_client()
        self._apply_login_ui()
        self._apply_manage_buttons()
        self._log('账号已登录：%s（%s）' % (self.login_name or user, role))

    def _do_logout(self):
        """退出按钮：停止监控、清除登录态，切回账号密码登录区。"""
        if self.running:
            self._toggle()
        self.logged_in = False
        self.login_name = ''
        self.login_role = ''
        self.login_pwd = ''
        self.eng_client = None
        self.username.set(self.saved_username)
        self.password.set(self.saved_password)
        self._apply_login_ui()
        self._apply_manage_buttons()
        self._log('账号已退出')

    def _open_change_password(self):
        """修改密码：先核对当前账号原密码，再提交新密码到 /api/pass/change。"""
        if not self.logged_in:
            messagebox.showwarning('修改密码', '请先登录账号，再修改密码。',
                                   parent=self._msg_parent())
            return
        user = (self.login_user or self.username.get()).strip()
        pwd0 = self.login_pwd or self.password.get()
        if not user or not pwd0:
            messagebox.showwarning('修改密码', '缺少登录凭据，请退出后重新登录。',
                                   parent=self._msg_parent())
            return

        top = tk.Toplevel(self.root)
        top.title('修改密码')
        top.resizable(False, False)
        self._raise_front(top)

        g = ttk.LabelFrame(top, text='当前账号：%s' % user, padding=10)
        g.pack(fill=tk.X, padx=16, pady=(14, 4))
        old_var, new_var, rep_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        entries = []
        for text, var in (('原密码：', old_var), ('新密码：', new_var),
                          ('确认新密码：', rep_var)):
            row = ttk.Frame(g)
            row.pack(fill=tk.X, pady=5)
            ttk.Label(row, text=text, width=11).pack(side=tk.LEFT)
            ent = ttk.Entry(row, textvariable=var, width=24, show='●')
            ent.pack(side=tk.LEFT, fill=tk.X, expand=True)
            entries.append(ent)
        ttk.Label(g, text='新密码至少 6 位。\n修改后仍保持当前登录，下次登录请用新密码。',
                  foreground='gray', justify=tk.LEFT).pack(anchor=tk.W, pady=(4, 0))

        bar = ttk.Frame(top)
        bar.pack(fill=tk.X, padx=16, pady=12)
        btn_ok = ttk.Button(bar, text='确定', width=10)
        btn_ok.pack(side=tk.RIGHT, padx=4)
        ttk.Button(bar, text='取消', command=top.destroy,
                   width=10).pack(side=tk.RIGHT, padx=4)
        # 按内容自适应高度，避免提示换行后按钮被窗口底边裁掉
        top.update_idletasks()
        w, h = 420, top.winfo_reqheight()
        x = max(0, (top.winfo_screenwidth() - w) // 2)
        y = max(0, (top.winfo_screenheight() - h) // 2 - 30)
        top.geometry('%dx%d+%d+%d' % (w, h, x, y))

        def set_busy(busy):
            state = tk.DISABLED if busy else tk.NORMAL
            btn_ok.configure(state=state, text='提交中…' if busy else '确定')

        def submit():
            old, new, rep = old_var.get(), new_var.get(), rep_var.get()
            if not old:
                messagebox.showwarning('修改密码', '请填写原密码', parent=top)
                return
            if len(new) < 6:
                messagebox.showwarning('修改密码', '新密码至少 6 位', parent=top)
                return
            if new != rep:
                messagebox.showwarning('修改密码', '两次输入的新密码不一致', parent=top)
                return
            if new == old:
                messagebox.showwarning('修改密码', '新密码不能与原密码相同', parent=top)
                return
            set_busy(True)

            def work():
                """独立会话：先登录拿到 cookie，再调改密接口（接口按会话取账号）。"""
                sess = requests.Session()
                sess.trust_env = False
                sess.headers.update({'User-Agent': 'BDTicketClient/2.0',
                                     'X-Requested-With': 'BDTicketClient'})
                base = 'http://' + ((self.host or DEFAULT_HOST).strip() or DEFAULT_HOST)
                try:
                    r = sess.post(base + '/api/login',
                                  data={'username': user, 'password': pwd0},
                                  timeout=10, headers={'Connection': 'close'})
                    if r.status_code == 401:
                        return False, '登录状态已失效，请退出后重新登录'
                    r = sess.post(base + '/api/pass/change',
                                  data={'old': old, 'new': new},
                                  timeout=10, headers={'Connection': 'close'})
                    data = r.json()
                except Exception as e:
                    return False, '无法连接服务器：%s' % e
                if not data or not data.get('ok'):
                    return False, (data or {}).get('msg') or '修改失败'
                return True, data.get('msg') or '密码已修改'

            def done(ok, msg):
                set_busy(False)
                if not ok:
                    self._log('修改密码失败：%s' % msg)
                    messagebox.showerror('修改密码', msg, parent=top)
                    return
                self._apply_new_password(new)
                self._log('密码已修改（账号 %s）' % user)
                messagebox.showinfo('修改密码', '密码已修改，请使用新密码登录。', parent=top)
                top.destroy()

            def run():
                ok, msg = work()
                self.root.after(0, lambda: done(ok, msg))

            threading.Thread(target=run, daemon=True).start()

        btn_ok.configure(command=submit)
        for ent in entries:                      # 任一输入框回车即提交
            ent.bind('<Return>', lambda _e: submit())
        entries[0].focus_set()

    def _apply_new_password(self, new):
        """改密成功后同步内存凭据与本地配置，避免重连/下次登录仍用旧密码。"""
        self.login_pwd = new
        self.password.set(new)
        cfg = self._cfg()
        if self.remember_pwd.get():
            self.saved_password = new
            cfg['password'] = protect_password(new)
            cfg['remember_pwd'] = True
        else:
            self.saved_password = ''
            cfg['password'] = ''
            cfg['remember_pwd'] = False
        save_config(cfg)
        # 监控线程与工程师会话都各自持有配置副本，一并换成新密码
        for client in (getattr(self, 'monitor', None),
                       getattr(self, 'eng_client', None)):
            if client is not None and isinstance(getattr(client, 'cfg', None), dict):
                client.cfg['password'] = new

    # ================= 管理功能：账号 / 角色 / U盘 =================
    def _mgmt_client(self):
        """返回已登录的后台会话（工程师设置会话复用），未登录返回 None。"""
        if not self.logged_in or not getattr(self, 'eng_client', None):
            return None
        return self.eng_client

    def _open_accounts(self):
        """账号管理（管理员）：增删改查账号、分配角色、启停用、重置密码。"""
        if not self._is_login_admin():
            messagebox.showwarning('账号管理', '只有管理员才能管理账号。',
                                   parent=self._msg_parent())
            return
        client = self._mgmt_client()
        if not client:
            messagebox.showwarning('账号管理', '请先登录账号。', parent=self._msg_parent())
            return
        self.btn_accounts.configure(state=tk.DISABLED)

        def work():
            err0 = client.ensure_login()
            if err0:
                self.root.after(0, lambda: self._accounts_dialog(None, None, None, err0))
                return
            data, err = client.mgmt_get('/api/accounts')
            self.root.after(0, lambda: self._accounts_dialog(
                data.get('accounts') if data else None,
                data.get('roles') if data else None,
                data.get('permissions') if data else None, err))

        threading.Thread(target=work, daemon=True).start()

    def _accounts_dialog(self, accounts, roles, perms, err):
        self.btn_accounts.configure(state=tk.NORMAL)
        if err:
            self._log('账号管理读取失败：%s' % err)
            messagebox.showerror('账号管理', err, parent=self._msg_parent())
            return
        client = self.eng_client
        top = tk.Toplevel(self.root)
        top.title('账号管理')
        top.geometry('820x460')
        self._raise_front(top)

        cols = ('id', 'username', 'name', 'role', 'mobile', 'ext', 'active')
        heads = ('ID', '账号', '姓名', '角色', '手机', '分机', '状态')
        frame = ttk.Frame(top, padding=8)
        frame.pack(fill=tk.BOTH, expand=True)
        tv = ttk.Treeview(frame, columns=cols, show='headings', height=16)
        for c, h in zip(cols, heads):
            tv.heading(c, text=h)
            tv.column(c, width=(50 if c == 'id' else 100), anchor=tk.W)
        tv.column('role', width=110)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tv.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tv.configure(yscrollcommand=sb.set)
        role_map = {r['name']: r['label'] for r in (roles or [])}
        for a in (accounts or []):
            tv.insert('', tk.END, iid=str(a['id']),
                      values=(a['id'], a['username'], a['name'],
                              role_map.get(a['role'], a['role']),
                              a['mobile'], a['ext'], '启用' if a['active'] else '停用'))

        def reload_dialog(ok, msg):
            self._log('账号管理：%s' % msg)
            if not ok:
                messagebox.showerror('账号管理', msg, parent=top)
                return
            top.destroy()
            self._open_accounts()

        def do_add():
            d = _AccountForm(top, roles or [], '新增账号', on_submit=lambda p: self._mgmt_submit(
                client, '/api/accounts', p, reload_dialog))
            d.grab_set()

        def selected():
            sel = tv.selection()
            if not sel:
                messagebox.showwarning('账号管理', '请先选中一行', parent=top)
                return None
            return next((a for a in accounts if str(a['id']) == sel[0]), None)

        def do_edit():
            a = selected()
            if not a:
                return
            d = _AccountForm(top, roles or [], '编辑账号 · %s' % a['username'],
                             account=a, on_submit=lambda p: self._mgmt_submit(
                                 client, '/api/accounts/%s' % a['id'], p, reload_dialog))
            d.grab_set()

        def do_reset():
            a = selected()
            if not a:
                return
            pwd = simpledialog.askstring('重置密码',
                                         '为「%s」设置新密码（至少6位）：' % a['name'],
                                         parent=top, show='*')
            if not pwd:
                return
            if len(pwd) < 6:
                messagebox.showwarning('重置密码', '密码至少 6 位', parent=top)
                return
            self._mgmt_submit(client, '/api/accounts/%s/reset_password' % a['id'],
                              {'password': pwd}, reload_dialog)

        def do_delete():
            a = selected()
            if not a:
                return
            if not messagebox.askyesno('删除账号', '确定删除账号「%s」吗？' % a['name'],
                                       parent=top):
                return
            def done(ok, msg):
                self.root.after(0, lambda: reload_dialog(ok, msg))
            self._mgmt_async(lambda: client.mgmt_delete('/api/accounts/%s' % a['id']), done)

        def do_toggle():
            a = selected()
            if not a:
                return
            if a['username'] == 'admin':
                messagebox.showwarning('账号管理', '内置超管 admin 不可停用', parent=top)
                return
            new_active = '0' if a['active'] else '1'
            self._mgmt_submit(client, '/api/accounts/%s' % a['id'],
                              {'active': new_active}, reload_dialog)

        bar = ttk.Frame(top, padding=(8, 0, 8, 8))
        bar.pack(fill=tk.X)
        ttk.Button(bar, text='新增', command=do_add, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='编辑', command=do_edit, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='重置密码', command=do_reset, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='启用/停用', command=do_toggle, width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='删除', command=do_delete, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='关闭', command=top.destroy, width=10).pack(side=tk.RIGHT, padx=2)

    def _mgmt_async(self, work, done):
        """后台执行管理请求，done(ok,msg) 回到 UI 线程。"""
        def run():
            try:
                ok, msg = work()
            except Exception as e:
                ok, msg = False, '异常：%s' % str(e)[:80]
            self.root.after(0, lambda: done(ok, msg))
        threading.Thread(target=run, daemon=True).start()

    def _mgmt_submit(self, client, path, payload, done):
        def work():
            return client.mgmt_post(path, payload)
        self._mgmt_async(work, done)

    def _open_roles(self):
        """角色管理（管理员）：新增/编辑角色，配置角色权限点。"""
        if not self._is_login_admin():
            messagebox.showwarning('角色管理', '只有管理员才能管理角色。',
                                   parent=self._msg_parent())
            return
        client = self._mgmt_client()
        if not client:
            messagebox.showwarning('角色管理', '请先登录账号。', parent=self._msg_parent())
            return
        self.btn_roles.configure(state=tk.DISABLED)

        def work():
            err0 = client.ensure_login()
            if err0:
                self.root.after(0, lambda: self._roles_dialog(None, None, err0))
                return
            data, err = client.mgmt_get('/api/roles')
            self.root.after(0, lambda: self._roles_dialog(
                data.get('roles') if data else None,
                data.get('permissions') if data else None, err))

        threading.Thread(target=work, daemon=True).start()

    def _roles_dialog(self, roles, perms, err):
        self.btn_roles.configure(state=tk.NORMAL)
        if err:
            self._log('角色管理读取失败：%s' % err)
            messagebox.showerror('角色管理', err, parent=self._msg_parent())
            return
        client = self.eng_client
        top = tk.Toplevel(self.root)
        top.title('角色管理')
        top.geometry('760x460')
        self._raise_front(top)
        frame = ttk.Frame(top, padding=8)
        frame.pack(fill=tk.BOTH, expand=True)
        cols = ('id', 'label', 'name', 'count', 'perms', 'builtin')
        heads = ('ID', '显示名', '标识', '账号数', '权限点', '类型')
        tv = ttk.Treeview(frame, columns=cols, show='headings', height=16)
        for c, h in zip(cols, heads):
            tv.heading(c, text=h)
            tv.column(c, width=(50 if c == 'id' else 90), anchor=tk.W)
        tv.column('perms', width=280)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tv.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tv.configure(yscrollcommand=sb.set)
        perms = _norm_perms(perms)
        perm_labels = {p['id']: p['label'] for p in perms}
        for r in (roles or []):
            plist = '、'.join(perm_labels.get(p, p) for p in r['perms']) or '（无）'
            tv.insert('', tk.END, iid=str(r['id']),
                      values=(r['id'], r['label'], r['name'], r['user_count'],
                              plist, '内置' if r['builtin'] else '自定义'))

        def reload_dialog(ok, msg):
            self._log('角色管理：%s' % msg)
            if not ok:
                messagebox.showerror('角色管理', msg, parent=top)
                return
            top.destroy()
            self._open_roles()

        # U 盘管控权限点仅 admin 账号可见；其他管理员编辑角色时隐藏
        super_usb = bool(self._is_login_admin()
                         and (self.login_user or '').strip() == 'admin')

        def do_add():
            d = _RoleForm(top, perms or [], '新增角色', hide_usb=not super_usb,
                          on_submit=lambda p: self._mgmt_submit(
                client, '/api/roles', p, reload_dialog))
            d.grab_set()

        def selected():
            sel = tv.selection()
            if not sel:
                messagebox.showwarning('角色管理', '请先选中一行', parent=top)
                return None
            return next((r for r in roles if str(r['id']) == sel[0]), None)

        def do_edit():
            r = selected()
            if not r:
                return
            d = _RoleForm(top, perms or [], '编辑角色 · %s' % r['label'],
                          role=r, hide_usb=not super_usb,
                          on_submit=lambda p: self._mgmt_submit(
                              client, '/api/roles/%s' % r['id'], p, reload_dialog))
            d.grab_set()

        def do_delete():
            r = selected()
            if not r:
                return
            if not messagebox.askyesno('删除角色', '确定删除角色「%s」吗？' % r['label'],
                                       parent=top):
                return
            def done(ok, msg):
                self.root.after(0, lambda: reload_dialog(ok, msg))
            self._mgmt_async(lambda: client.mgmt_delete('/api/roles/%s' % r['id']), done)

        bar = ttk.Frame(top, padding=(8, 0, 8, 8))
        bar.pack(fill=tk.X)
        ttk.Button(bar, text='新增', command=do_add, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='编辑权限', command=do_edit, width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='删除', command=do_delete, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='关闭', command=top.destroy, width=10).pack(side=tk.RIGHT, padx=2)

    def _open_usb(self):
        """U 盘管控：仅 admin 账号的管理员可见。在线终端列表 + 禁用/恢复指令 + 记录。"""
        if not (self._is_login_admin() and (self.login_user or '').strip() == 'admin'):
            messagebox.showwarning('U盘管控', '仅 admin 账号的管理员可使用此功能。',
                                   parent=self._msg_parent())
            return
        client = self._mgmt_client()
        if not client:
            messagebox.showwarning('U盘管控', '请先登录账号。', parent=self._msg_parent())
            return
        self.btn_usb.configure(state=tk.DISABLED)

        def work():
            err0 = client.ensure_login()
            if err0:
                self.root.after(0, lambda: self._usb_dialog(None, None, err0))
                return
            d1, e1 = client.mgmt_get('/api/usb/terminals')
            d2, e2 = client.mgmt_get('/api/usb/log')
            self.root.after(0, lambda: self._usb_dialog(
                d1.get('terminals') if d1 else None,
                d2.get('log') if d2 else None, e1 or e2))

        threading.Thread(target=work, daemon=True).start()

    def _usb_dialog(self, terminals, log, err):
        self.btn_usb.configure(state=tk.NORMAL)
        if err:
            self._log('U盘管控读取失败：%s' % err)
            messagebox.showerror('U盘管控', err, parent=self._msg_parent())
            return
        client = self.eng_client
        top = tk.Toplevel(self.root)
        top.title('U盘管控（在线终端）')
        top.geometry('860x720')
        top.minsize(860, 720)
        self._raise_front(top)
        ttk.Label(top, text='仅显示在线终端；指令由报修端轮询领取，约 5~30 秒生效。',
                  foreground='gray').pack(anchor=tk.W, padx=10, pady=(8, 2))
        # 按钮栏先 pack 到底部，保证任何情况下都可见
        bar = ttk.Frame(top, padding=(10, 6, 10, 10))
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        frame = ttk.LabelFrame(top, text='在线终端', padding=6)
        frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cols = ('mac', 'ip', 'sysrel', 'contact', 'online', 'usb')
        heads = ('MAC', 'IP', '系统', '联系人', '在线', 'U盘状态')
        tv = ttk.Treeview(frame, columns=cols, show='headings', height=12)
        for c, h in zip(cols, heads):
            tv.heading(c, text=h)
            tv.column(c, width=(150 if c == 'mac' else 110), anchor=tk.W)
        tv.column('mac', width=170)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tv.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tv.configure(yscrollcommand=sb.set)
        for t in (terminals or []):
            usb = t.get('usb') or {}
            ust = ('%s/%s' % ('禁用' if usb.get('action') == 'disable' else '恢复',
                              usb.get('status'))) if usb else '—'
            tv.insert('', tk.END, iid=t['mac'],
                      values=(t['mac'], t['ip'], t['sysrel'],
                              (t['contact'] + ' ' + t['cell']).strip(),
                              '是' if t['online'] else '否', ust))

        lframe = ttk.LabelFrame(top, text='指令记录', padding=6)
        lframe.pack(fill=tk.BOTH, padx=10, pady=4)
        lcols = ('created_at', 'mac', 'action', 'status', 'operator', 'result_msg')
        lheads = ('时间', 'MAC', '指令', '状态', '操作人', '结果')
        ltv = ttk.Treeview(lframe, columns=lcols, show='headings', height=6)
        for c, h in zip(lcols, lheads):
            ltv.heading(c, text=h)
            ltv.column(c, width=(160 if c in ('created_at', 'mac') else 90), anchor=tk.W)
        ltv.pack(fill=tk.BOTH, expand=True)
        for x in (log or []):
            ltv.insert('', tk.END, values=(
                x['created_at'], x['mac'],
                '禁用' if x['action'] == 'disable' else '恢复',
                x['status'], x['operator'], x['result_msg'] or '-'))

        def reload_dialog(ok, msg):
            self._log('U盘管控：%s' % msg)
            if not ok:
                messagebox.showerror('U盘管控', msg, parent=top)
                return
            top.destroy()
            self._open_usb()

        def send(action):
            sel = tv.selection()
            if not sel:
                messagebox.showwarning('U盘管控', '请先选中一台在线终端', parent=top)
                return
            mac = sel[0]
            label = '禁用' if action == 'disable' else '恢复'
            if not messagebox.askyesno(
                    'U盘管控', '确定向终端 %s 下发「%s U 盘」指令吗？' % (mac, label),
                    parent=top):
                return
            self._mgmt_submit(client, '/api/usb/command',
                              {'mac': mac, 'action': action}, reload_dialog)

        def clear_log():
            if not messagebox.askyesno(
                    '清除指令记录', '确定清除全部 U 盘指令记录吗？\n'
                    '（仅清除记录，不影响终端当前 U 盘状态）', parent=top):
                return
            self._mgmt_submit(client, '/api/usb/log/clear', {}, reload_dialog)

        ttk.Button(bar, text='禁用 U 盘', command=lambda: send('disable'),
                   width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='恢复 U 盘', command=lambda: send('enable'),
                   width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='清除指令记录', command=clear_log,
                   width=14).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='刷新', command=lambda: (top.destroy(), self._open_usb()),
                   width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='关闭', command=top.destroy, width=10).pack(side=tk.RIGHT, padx=2)

    # ---------- 端口流量管控（仅 admin 账号）----------
    def _open_port(self):
        """端口管控：仅 admin 账号的管理员可见。WFP 封禁/解封 + 查看生效规则 + 记录。"""
        if not (self._is_login_admin() and (self.login_user or '').strip() == 'admin'):
            messagebox.showwarning('端口管控', '仅 admin 账号的管理员可使用此功能。',
                                   parent=self._msg_parent())
            return
        client = self._mgmt_client()
        if not client:
            messagebox.showwarning('端口管控', '请先登录账号。', parent=self._msg_parent())
            return
        self.btn_port.configure(state=tk.DISABLED)

        def work():
            err0 = client.ensure_login()
            if err0:
                self.root.after(0, lambda: self._port_dialog(None, None, err0))
                return
            d1, e1 = client.mgmt_get('/api/port/terminals')
            d2, e2 = client.mgmt_get('/api/port/log')
            self.root.after(0, lambda: self._port_dialog(
                d1.get('terminals') if d1 else None,
                d2.get('log') if d2 else None, e1 or e2))

        threading.Thread(target=work, daemon=True).start()

    def _port_dialog(self, terminals, log, err):
        self.btn_port.configure(state=tk.NORMAL)
        if err:
            self._log('端口管控读取失败：%s' % err)
            messagebox.showerror('端口管控', err, parent=self._msg_parent())
            return
        client = self.eng_client
        top = tk.Toplevel(self.root)
        top.title('端口管控（WFP 流量阻断）')
        top.geometry('920x760')
        top.minsize(920, 760)
        self._raise_front(top)
        ttk.Label(top, text='通过底层 WFP 筛选器阻断端口流量，不在防火墙规则界面显示；指令约 5~30 秒生效。',
                  foreground='gray').pack(anchor=tk.W, padx=10, pady=(8, 2))
        bar = ttk.Frame(top, padding=(10, 6, 10, 10))
        bar.pack(side=tk.BOTTOM, fill=tk.X)

        frame = ttk.LabelFrame(top, text='在线终端与当前已封端口', padding=6)
        frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cols = ('mac', 'ip', 'sysrel', 'contact', 'online', 'rules')
        heads = ('MAC', 'IP', '系统', '联系人', '在线', '已封端口')
        tv = ttk.Treeview(frame, columns=cols, show='headings', height=11)
        for c, h in zip(cols, heads):
            tv.heading(c, text=h)
            tv.column(c, width=120, anchor=tk.W)
        tv.column('mac', width=170)
        tv.column('rules', width=260)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tv.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tv.configure(yscrollcommand=sb.set)
        for t in (terminals or []):
            rules = '、'.join('%s/%s/%s' % (r.get('port'), r.get('direction'), r.get('proto'))
                              for r in (t.get('rules') or [])) or '—'
            tv.insert('', tk.END, iid=t['mac'],
                      values=(t['mac'], t['ip'], t['sysrel'],
                              (t['contact'] + ' ' + t['cell']).strip(),
                              '是' if t['online'] else '否', rules))

        cmd = ttk.LabelFrame(top, text='下发指令', padding=6)
        cmd.pack(fill=tk.X, padx=10, pady=4)
        row1 = ttk.Frame(cmd); row1.pack(fill=tk.X, pady=2)
        ttk.Label(row1, text='端口：').pack(side=tk.LEFT)
        port_var = tk.StringVar()
        ttk.Entry(row1, textvariable=port_var, width=9).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(row1, text='方向：').pack(side=tk.LEFT)
        dir_var = tk.StringVar(value='both')
        ttk.Combobox(row1, textvariable=dir_var, width=10, state='readonly',
                     values=('both', 'in', 'out', 'all')).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(row1, text='协议：').pack(side=tk.LEFT)
        proto_var = tk.StringVar(value='any')
        ttk.Combobox(row1, textvariable=proto_var, width=8, state='readonly',
                     values=('any', 'tcp', 'udp', 'all')).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(row1, text='（方向/协议：both=双向 in=入站 out=出站 all=不限；any=TCP+UDP all=不限）',
                  foreground='gray').pack(side=tk.LEFT)
        ttk.Label(cmd, text='提示：解封时方向/协议选 all 可按端口一次解封全部；请勿封禁报修端通信端口与 telnet 8402。',
                  foreground='gray').pack(anchor=tk.W)

        lframe = ttk.LabelFrame(top, text='指令记录', padding=6)
        lframe.pack(fill=tk.BOTH, padx=10, pady=4)
        lcols = ('created_at', 'mac', 'action', 'target', 'status', 'operator', 'result_msg')
        lheads = ('时间', 'MAC', '指令', '端口/方向/协议', '状态', '操作人', '结果')
        ltv = ttk.Treeview(lframe, columns=lcols, show='headings', height=7)
        for c, h in zip(lcols, lheads):
            ltv.heading(c, text=h)
            ltv.column(c, width=(155 if c == 'created_at' else 120), anchor=tk.W)
        ltv.column('result_msg', width=220)
        ltv.pack(fill=tk.BOTH, expand=True)
        act_map = {'block': '封禁', 'unblock': '解封', 'list': '查看'}
        for x in (log or []):
            tgt = str(x['port'] or '-') + ('/%s/%s' % (x['direction'], x['proto']) if x['port'] else '')
            ltv.insert('', tk.END, values=(
                x['created_at'], x['mac'], act_map.get(x['action'], x['action']),
                tgt, x['status'], x['operator'], x['result_msg'] or '-'))

        def reload_dialog(ok, msg):
            self._log('端口管控：%s' % msg)
            if not ok:
                messagebox.showerror('端口管控', msg, parent=top)
                return
            top.destroy()
            self._open_port()

        def send(action):
            sel = tv.selection()
            if not sel:
                messagebox.showwarning('端口管控', '请先选中一台终端', parent=top)
                return
            mac = sel[0]
            pv = port_var.get().strip()
            if action in ('block', 'unblock'):
                try:
                    p = int(pv)
                    if not (1 <= p <= 65535):
                        raise ValueError
                except ValueError:
                    messagebox.showwarning('端口管控', '请填写 1~65535 的端口', parent=top)
                    return
            else:
                p = 0
            label = {'block': '封禁端口 %s' % pv, 'unblock': '解封端口 %s' % pv,
                     'list': '查看生效规则'}[action]
            if not messagebox.askyesno(
                    '端口管控', '确定向终端 %s 下发「%s」指令吗？' % (mac, label),
                    parent=top):
                return
            self._mgmt_submit(client, '/api/port/command',
                              {'mac': mac, 'action': action, 'port': p,
                               'direction': dir_var.get(), 'proto': proto_var.get()},
                              reload_dialog)

        def clear_log():
            if not messagebox.askyesno(
                    '清除指令记录', '确定清除全部端口指令记录吗？\n'
                    '（仅清除记录，不影响终端当前封禁状态）', parent=top):
                return
            self._mgmt_submit(client, '/api/port/log/clear', {}, reload_dialog)

        ttk.Button(bar, text='封禁端口', command=lambda: send('block'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='解封端口', command=lambda: send('unblock'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='查看规则', command=lambda: send('list'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='清除记录', command=clear_log,
                   width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='刷新', command=lambda: (top.destroy(), self._open_port()),
                   width=9).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='关闭', command=top.destroy, width=9).pack(side=tk.RIGHT, padx=2)

    # ---------- IP 流量管控（仅 admin 账号）----------
    def _open_ip(self):
        """IP 管控：仅 admin 账号的管理员可见。WFP 封禁/解封 + 查看生效规则 + 记录。"""
        if not (self._is_login_admin() and (self.login_user or '').strip() == 'admin'):
            messagebox.showwarning('IP 管控', '仅 admin 账号的管理员可使用此功能。',
                                   parent=self._msg_parent())
            return
        client = self._mgmt_client()
        if not client:
            messagebox.showwarning('IP 管控', '请先登录账号。', parent=self._msg_parent())
            return
        self.btn_ip.configure(state=tk.DISABLED)

        def work():
            err0 = client.ensure_login()
            if err0:
                self.root.after(0, lambda: self._ip_dialog(None, None, err0))
                return
            d1, e1 = client.mgmt_get('/api/ip/terminals')
            d2, e2 = client.mgmt_get('/api/ip/log')
            self.root.after(0, lambda: self._ip_dialog(
                d1.get('terminals') if d1 else None,
                d2.get('log') if d2 else None, e1 or e2))

        threading.Thread(target=work, daemon=True).start()

    def _ip_dialog(self, terminals, log, err):
        self.btn_ip.configure(state=tk.NORMAL)
        if err:
            self._log('IP 管控读取失败：%s' % err)
            messagebox.showerror('IP 管控', err, parent=self._msg_parent())
            return
        client = self.eng_client
        top = tk.Toplevel(self.root)
        top.title('IP 管控（WFP 流量阻断）')
        top.geometry('920x760')
        top.minsize(920, 760)
        self._raise_front(top)
        ttk.Label(top, text='通过底层 WFP 筛选器阻断与指定远端 IP 的通信，不在防火墙规则界面显示；指令约 5~30 秒生效。',
                  foreground='gray').pack(anchor=tk.W, padx=10, pady=(8, 2))
        bar = ttk.Frame(top, padding=(10, 6, 10, 10))
        bar.pack(side=tk.BOTTOM, fill=tk.X)

        frame = ttk.LabelFrame(top, text='在线终端与当前已封 IP', padding=6)
        frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cols = ('mac', 'ip', 'sysrel', 'contact', 'online', 'rules')
        heads = ('MAC', 'IP', '系统', '联系人', '在线', '已封 IP')
        tv = ttk.Treeview(frame, columns=cols, show='headings', height=11)
        for c, h in zip(cols, heads):
            tv.heading(c, text=h)
            tv.column(c, width=120, anchor=tk.W)
        tv.column('mac', width=170)
        tv.column('rules', width=260)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tv.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tv.configure(yscrollcommand=sb.set)
        for t in (terminals or []):
            rules = '、'.join('%s/%s/%s' % (r.get('ip'), r.get('direction'), r.get('proto'))
                              for r in (t.get('rules') or [])) or '—'
            tv.insert('', tk.END, iid=t['mac'],
                      values=(t['mac'], t['ip'], t['sysrel'],
                              (t['contact'] + ' ' + t['cell']).strip(),
                              '是' if t['online'] else '否', rules))

        cmd = ttk.LabelFrame(top, text='下发指令', padding=6)
        cmd.pack(fill=tk.X, padx=10, pady=4)
        row1 = ttk.Frame(cmd); row1.pack(fill=tk.X, pady=2)
        ttk.Label(row1, text='远端 IP：').pack(side=tk.LEFT)
        ip_var = tk.StringVar()
        ttk.Entry(row1, textvariable=ip_var, width=18).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(row1, text='方向：').pack(side=tk.LEFT)
        dir_var = tk.StringVar(value='out')
        ttk.Combobox(row1, textvariable=dir_var, width=18, state='readonly',
                     values=('out', 'in', 'both', 'all')).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(row1, text='协议：').pack(side=tk.LEFT)
        proto_var = tk.StringVar(value='any')
        ttk.Combobox(row1, textvariable=proto_var, width=8, state='readonly',
                     values=('any', 'tcp', 'udp', 'all')).pack(side=tk.LEFT)
        ttk.Label(cmd, text='提示：方向 out=禁止访问该IP、in=禁止该IP访问、both/all=不限；解封时方向/协议选 all 可按 IP 一次解封全部；请勿封禁服务端 IP 与报修端通信地址。',
                  foreground='gray').pack(anchor=tk.W)

        lframe = ttk.LabelFrame(top, text='指令记录', padding=6)
        lframe.pack(fill=tk.BOTH, padx=10, pady=4)
        lcols = ('created_at', 'mac', 'action', 'target', 'status', 'operator', 'result_msg')
        lheads = ('时间', 'MAC', '指令', 'IP/方向/协议', '状态', '操作人', '结果')
        ltv = ttk.Treeview(lframe, columns=lcols, show='headings', height=7)
        for c, h in zip(lcols, lheads):
            ltv.heading(c, text=h)
            ltv.column(c, width=(155 if c == 'created_at' else 120), anchor=tk.W)
        ltv.column('result_msg', width=220)
        ltv.pack(fill=tk.BOTH, expand=True)
        act_map = {'block': '封禁', 'unblock': '解封', 'list': '查看'}
        for x in (log or []):
            tgt = str(x['ip'] or '-') + ('/%s/%s' % (x['direction'], x['proto']) if x['ip'] else '')
            ltv.insert('', tk.END, values=(
                x['created_at'], x['mac'], act_map.get(x['action'], x['action']),
                tgt, x['status'], x['operator'], x['result_msg'] or '-'))

        def reload_dialog(ok, msg):
            self._log('IP 管控：%s' % msg)
            if not ok:
                messagebox.showerror('IP 管控', msg, parent=top)
                return
            top.destroy()
            self._open_ip()

        def send(action):
            sel = tv.selection()
            if not sel:
                messagebox.showwarning('IP 管控', '请先选中一台终端', parent=top)
                return
            mac = sel[0]
            ipv = ip_var.get().strip()
            if action in ('block', 'unblock'):
                if not ipv:
                    messagebox.showwarning('IP 管控', '请填写远端 IP 地址', parent=top)
                    return
                import socket as _sock
                try:
                    _sock.inet_pton(_sock.AF_INET, ipv)
                except Exception:
                    try:
                        _sock.inet_pton(_sock.AF_INET6, ipv)
                    except Exception:
                        messagebox.showwarning('IP 管控', 'IP 格式无效（支持 IPv4 / IPv6）', parent=top)
                        return
            label = {'block': '封禁 IP %s' % ipv, 'unblock': '解封 IP %s' % ipv,
                     'list': '查看生效规则'}[action]
            if not messagebox.askyesno(
                    'IP 管控', '确定向终端 %s 下发「%s」指令吗？' % (mac, label),
                    parent=top):
                return
            self._mgmt_submit(client, '/api/ip/command',
                              {'mac': mac, 'action': action, 'ip': ipv,
                               'direction': dir_var.get(), 'proto': proto_var.get()},
                              reload_dialog)

        def clear_log():
            if not messagebox.askyesno(
                    '清除指令记录', '确定清除全部 IP 指令记录吗？\n'
                    '（仅清除记录，不影响终端当前封禁状态）', parent=top):
                return
            self._mgmt_submit(client, '/api/ip/log/clear', {}, reload_dialog)

        ttk.Button(bar, text='封禁 IP', command=lambda: send('block'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='解封 IP', command=lambda: send('unblock'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='查看规则', command=lambda: send('list'),
                   width=11).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='清除记录', command=clear_log,
                   width=12).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='刷新', command=lambda: (top.destroy(), self._open_ip()),
                   width=9).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text='关闭', command=top.destroy, width=9).pack(side=tk.RIGHT, padx=2)

    # ---------- 自动更新 ----------
    def _check_update_async(self):
        """后台线程检查更新；发现新版且用户确认后，下载并交给 updater.exe。"""
        if not auto_up:
            return
        base = 'http://' + ((self.host or DEFAULT_HOST).strip() or DEFAULT_HOST)

        def worker():
            try:
                task, info, err = auto_up.check_and_prepare(base, CLIENT_KEY, APP_VERSION)
                if task:
                    ver = (info or {}).get('version', '新版本')
                    note = (info or {}).get('note', '')
                    def ask():
                        msg = '发现管理端新版本 v%s。\n立即更新并重启程序吗？' % ver
                        if note:
                            msg += '\n\n更新说明：%s' % note
                        if messagebox.askyesno('自动更新', msg, parent=self.root):
                            if auto_up.launch(task):
                                self._log('正在更新到 v%s，程序即将重启…' % ver)
                                self.root.after(300, self._exit_for_update)
                            else:
                                messagebox.showwarning('更新失败',
                                    '无法启动更新程序，请确认 updater.exe 与程序在同一目录。',
                                    parent=self.root)
                    self.root.after(0, ask)
            except Exception:
                pass  # 更新失败绝不影响主程序运行

        threading.Thread(target=worker, daemon=True).start()

    def _exit_for_update(self):
        """退出主程序，让 updater.exe 接管替换（必须先完全退出）。"""
        try:
            if getattr(sys, 'frozen', False):
                os._exit(0)
            self.root.destroy()
        except Exception:
            os._exit(0)

    def _log(self, msg):
        def ui():
            self.status.configure(state=tk.NORMAL)
            self.status.insert(tk.END, time.strftime('%H:%M:%S') + ' ' + msg + '\n')
            self.status.see(tk.END)
            self.status.configure(state=tk.DISABLED)
        self.root.after(0, ui)

    def _set_role_display(self, name, role):
        """监控线程登录成功后回调：同步当前登录信息条（账号/姓名/角色）。"""
        def ui():
            self.login_name = name or ''
            self.login_role = role or ''
            self.logged_in = True
            self._apply_login_ui()
        self.root.after(0, ui)

    # ---------- 工单数据 ----------
    def _persist_status(self):
        """把工单状态写入本地文件，供下次启动恢复。
        在历史状态基础上合并更新：即使某工单已不在当前列表里（如归档后），
        它的处理状态也不会被冲掉。"""
        st = dict(self.saved_status)
        for tid, info in self.tickets.items():
            status = info.get('status') or ''
            if status:
                st[str(tid)] = {'status': status,
                                'confirmed': bool(info.get('confirmed'))}
        self.saved_status = st
        save_ticket_status(st)

    def _on_alert_seq(self, seq):
        """监控线程推进提醒序号时回调：按当前登录账号持久化，避免离线指派被重复/漏提醒。"""
        acct = (self.login_user or self.saved_username or '').strip()
        if not acct:
            return
        self.alert_seq_map[acct] = int(seq)
        save_alert_seq_map(self.alert_seq_map)

    def _load_tickets(self, infos, latest_id):
        """登录成功后加载列表页工单。
        提醒不再依赖基准工单号：凡「后台未完成且本机未确认过」的工单
        都会弹窗响铃（点「确认工单」停止），登录/开启监控后不漏掉之前的工单。
        状态以后台为准：info['status'] 是后台实时状态；本地确认记录作为确认依据。"""
        def ui():
            fresh = []
            for info in infos:
                tid = info.get('id')
                if tid and tid not in self.tickets:
                    backend_status = info.get('status', '') or ''
                    saved = self.saved_status.get(str(tid))
                    info['status'] = backend_status or (saved or {}).get('status', '') or ''
                    if backend_status == '已完成':
                        info['confirmed'] = True
                    elif saved is not None:
                        # 本机有确认记录：按记录（确认过的重启后不重复提醒）
                        info['confirmed'] = bool(saved.get('confirmed', False))
                    else:
                        # 本机从未确认过：需要提醒
                        info['confirmed'] = False
                    self.tickets[tid] = info
                    if not info['confirmed']:
                        fresh.append(tid)
            if self.tickets and self.current_tid is None:
                self.current_tid = max(self.tickets)
            self._persist_status()
            self._refresh_panel()
            self._update_panel_btn()
            # 列表里有未确认工单：弹窗 + 循环响铃
            if fresh:
                self._log('有 %d 条未确认工单（#%s），开始弹窗响铃（点「确认工单」停止）'
                          % (len(fresh), '、#'.join(str(t) for t in sorted(fresh))))
                self._start_alerting()
        self.root.after(0, ui)

    def _refresh_status(self, infos, all_ids=None):
        """每 refresh_sec 秒从后台刷新工单状态：后台有明确业务状态则更新，无状态则保留本地。
        all_ids 是后台列表的完整工单号集合：不在集合里的工单（已改派给他人或已归档）
        会从本地面板移除，保证改派/归档后各端状态一致。
        新出现的工单：后台未完成且本机未确认过 → 弹窗响铃（与基准工单号无关）。"""
        def ui():
            changed = False
            new_unconfirmed = []
            for info in infos:
                tid = info.get('id')
                if not tid:
                    continue
                backend = info.get('status', '') or ''
                if tid in self.tickets:
                    cur = self.tickets[tid]
                    if backend and cur.get('status') != backend:
                        # 后台有明确业务状态 → 以后台为准
                        cur['status'] = backend
                        changed = True
                    # 详情字段始终同步，保持面板内容最新（含处理工程师）
                    for k in ('fields', 'ask', 'ack', 'at', 'remote', 'open', 'has_it',
                              'engineer', 'img_b64'):
                        if k in info:
                            cur[k] = info[k]
                else:
                    # 列表里新出现但 SSE 尚未推送的工单：完成/本机确认过的不提醒，其余弹窗响铃
                    saved = self.saved_status.get(str(tid))
                    if backend == '已完成':
                        info['confirmed'] = True
                    elif saved is not None:
                        info['confirmed'] = bool(saved.get('confirmed', False))
                    else:
                        info['confirmed'] = False
                    info['status'] = backend or (saved or {}).get('status', '') or ''
                    self.tickets[tid] = info
                    changed = True
                    if not info['confirmed']:
                        new_unconfirmed.append(tid)
            # 后台列表里已消失的工单（改派给他人/已归档）→ 从面板移除
            if all_ids is not None:
                gone = [t for t in self.tickets if t not in all_ids]
                for tid in gone:
                    self.tickets.pop(tid, None)
                    self.pending.discard(tid)
                    if self.current_tid == tid:
                        self.current_tid = max(self.tickets) if self.tickets else None
                    changed = True
                if gone:
                    self._log('工单 %s 已不在你的工单列表（改派给他人或已归档），已从面板移除'
                              % '、'.join('#%d' % t for t in sorted(gone)))
                if gone and not self.pending and self._alarm_stop:
                    self._alarm_stop.set()
            if self.tickets and self.current_tid is None:
                self.current_tid = max(self.tickets)
            if changed:
                self._persist_status()
            self._refresh_panel()
            self._update_panel_btn()
            # 新出现的未确认工单：弹窗 + 循环响铃
            if new_unconfirmed:
                self._log('工单列表新增 %d 条未确认工单（#%s），开始弹窗响铃'
                          % (len(new_unconfirmed),
                             '、#'.join(str(t) for t in sorted(new_unconfirmed))))
                self._start_alerting()
        self.root.after(0, ui)

    def _add_ticket(self, info):
        """新工单：加入数据、标记未确认、加入 pending、自动弹面板。"""
        tid = info.get('id') if info else None
        def ui():
            if tid:
                info['confirmed'] = False
                # 后台已修饰状态（如改派的「已重做」）则保留，否则标为「新」
                info['status'] = info.get('status') or '新'
                self.tickets[tid] = info
                self.pending.add(tid)
                self.current_tid = tid
                self._persist_status()
            self.root.title(ALERT_TITLE)
            self._open_panel()
            self._refresh_panel()
            self._update_panel_btn()
            if not (self._alarm_thread and self._alarm_thread.is_alive()):
                self._alarm_stop = threading.Event()
                self._alarm_thread = threading.Thread(target=self._alarm_loop, daemon=True)
                self._alarm_thread.start()
        self.root.after(0, ui)

    # ---------- 提示音 ----------
    def _alarm_loop(self):
        """只要有未确认工单就按「响铃间隔」响一次；pending 清空后停止。"""
        snd = self.sound.get().strip()
        while not self._alarm_stop.is_set():
            if not self.pending:
                break
            play_sound(snd)
            self._alarm_stop.wait(max(1, int(self.bell_sec)))
        self.root.after(0, self._on_alarm_stopped)

    def _on_alarm_stopped(self):
        if not self.pending:
            self.root.title(self.app_title + '  ' + COPYRIGHT)

    def _start_alerting(self):
        """提醒当前所有未确认工单：弹面板 + 循环响铃，全部确认后停止。
        与基准工单号无关：只要列表里有「未完成且本机未确认过」的工单就提醒，
        保证刚登录账号/开启监控时也能提示之前收到的工单。"""
        unconfirmed = set(t for t, info in self.tickets.items()
                          if not info.get('confirmed'))
        self.pending.update(unconfirmed)
        if not self.pending:
            return
        self.root.title(ALERT_TITLE)
        self._open_panel()
        self._refresh_panel()
        self._update_panel_btn()
        if not (self._alarm_thread and self._alarm_thread.is_alive()):
            self._alarm_stop = threading.Event()
            self._alarm_thread = threading.Thread(target=self._alarm_loop, daemon=True)
            self._alarm_thread.start()

    def _confirm(self):
        """确认当前选中工单：只停它的提醒，其他工单继续响。"""
        tid = self.current_tid
        if tid and tid in self.tickets:
            self.tickets[tid]['confirmed'] = True
            self.tickets[tid]['status'] = '已确认'
            self.pending.discard(tid)
            self._persist_status()
            self._log('已确认工单 #%s' % tid)
        else:
            self._log('当前没有选中的工单')
        self._refresh_panel()
        if not self.pending and self._alarm_stop:
            self._alarm_stop.set()

    # ---------- 工单面板 ----------
    def _update_panel_btn(self):
        n = len(self.tickets)
        self.btn_panel.configure(
            text='工单面板（%d）' % n if n else '工单面板',
            state=tk.NORMAL if self.registered and self.running else tk.DISABLED)

    def _open_panel(self):
        """打开/激活工单面板（主界面按钮随时可重开）。"""
        if self.panel and self.panel.winfo_exists():
            self.panel.lift()
            self.panel.focus_force()
            return
        top = tk.Toplevel(self.root)
        self.panel = top
        top.title('工单面板')
        top.protocol('WM_DELETE_WINDOW', self._close_panel)  # 关窗只销毁窗口，数据保留

        # 底部操作栏必须先 pack，占住底部空间；否则被主体的 expand 挤到窗口外看不见
        bar = ttk.Frame(top)
        bar.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(4, 10))
        ttk.Button(bar, text='确认工单（停音）', command=self._confirm, width=18).pack(
            side=tk.RIGHT, padx=2)
        ttk.Button(bar, text='重做', command=lambda: self._ticket_action('redo'), width=7).pack(
            side=tk.RIGHT, padx=2)
        ttk.Button(bar, text='完成', command=lambda: self._ticket_action('close'), width=7).pack(
            side=tk.RIGHT, padx=2)
        ttk.Button(bar, text='接单', command=lambda: self._ticket_action('accept'), width=7).pack(
            side=tk.RIGHT, padx=2)
        # 管理员专用：指派 / 删除 / 归档（点击时校验登录角色）
        self.btn_assign = ttk.Button(bar, text='指派', command=self._assign_ticket_ui, width=7)
        self.btn_assign.pack(side=tk.RIGHT, padx=2)
        self.btn_delete = ttk.Button(bar, text='删除', command=self._delete_ticket_ui, width=7)
        self.btn_delete.pack(side=tk.RIGHT, padx=2)
        # 归档按钮紧挨删除左侧（side=RIGHT 后 pack 者靠左）；仅管理员可点
        self.btn_archive = ttk.Button(bar, text='归档', command=self._archive_ticket_ui, width=7)
        self.btn_archive.pack(side=tk.RIGHT, padx=2)
        ttk.Label(bar, text='选中工单后操作：', foreground='gray').pack(side=tk.LEFT)

        # 主体区域（列表 + 详情），占满剩余空间
        body = ttk.Frame(top)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        left = ttk.Frame(body)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(10, 4), pady=10)
        ttk.Label(left, text='工单列表（点击切换）').pack(anchor=tk.W)
        lscroll = ttk.Scrollbar(left)
        lscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.panel_list = tk.Listbox(left, width=24, height=18,
                                     font=('Microsoft YaHei', 10),
                                     yscrollcommand=lscroll.set)
        self.panel_list.pack(side=tk.LEFT, fill=tk.Y)
        lscroll.configure(command=self.panel_list.yview)
        self.panel_list.bind('<<ListboxSelect>>', self._on_select_ticket)

        right = ttk.Frame(body)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 10), pady=10)
        self.panel_text = tk.Text(right, wrap=tk.WORD, height=18,
                                  font=('Microsoft YaHei', 10))
        self.panel_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rscroll = ttk.Scrollbar(right)
        rscroll.pack(side=tk.RIGHT, fill=tk.Y)
        rscroll.configure(command=self.panel_text.yview)
        self.panel_text.configure(yscrollcommand=rscroll.set)

        top.update_idletasks()
        w, h = 760, 500
        x = max(0, (top.winfo_screenwidth() - w) // 2)
        y = max(0, (top.winfo_screenheight() - h) // 2 - 30)
        top.geometry('%dx%d+%d+%d' % (w, h, x, y))
        self._refresh_panel()
        top.focus_force()

    def _close_panel(self):
        """关窗只销毁窗口，工单数据保留，主界面按钮可重开。"""
        if self.panel:
            self.panel.destroy()
        self.panel = None
        self.panel_list = None
        self.panel_text = None

    def _refresh_panel(self):
        if self.panel_list and self.panel_list.winfo_exists():
            self.panel_list.delete(0, tk.END)
            tids = sorted(self.tickets.keys(), reverse=True)
            for tid in tids:
                info = self.tickets[tid]
                status = info.get('status') or ''
                mark = ' [%s]' % status if status else ''
                if tid in self.pending:
                    mark = ' [待确认]'
                eng = (info.get('engineer') or '').strip()
                eng_txt = ('  ' + eng) if eng else ''
                self.panel_list.insert(tk.END, '#%s%s%s' % (tid, mark, eng_txt))
            if self.current_tid in tids:
                self.panel_list.selection_clear(0, tk.END)
                self.panel_list.selection_set(tids.index(self.current_tid))
        # 指派/删除/归档按钮：仅管理员登录且监控运行时可用
        admin = self._is_admin()
        for b in (getattr(self, 'btn_assign', None), getattr(self, 'btn_delete', None),
                  getattr(self, 'btn_archive', None)):
            if b and b.winfo_exists():
                b.configure(state=tk.NORMAL if admin else tk.DISABLED)
        self._fill_detail()

    def _on_select_ticket(self, event):
        sel = self.panel_list.curselection() if self.panel_list else None
        if not sel:
            return
        m = re.match(r'#(\d+)', self.panel_list.get(sel[0]))
        if m:
            self.current_tid = int(m.group(1))
            self._fill_detail()

    def _ticket_text(self, info):
        if not info:
            return '（无工单信息）'
        lines = ['工单号：#%s' % info.get('id', '')]
        if info.get('at'):
            lines.append('报修时间：%s' % info['at'])
        if info.get('remote'):
            lines.append('宝东远程ID：%s' % info['remote'])
        for label, val in (info.get('fields') or []):
            lines.append(('%s：%s' % (label, val)) if label else val)
        if info.get('ask'):
            lines.append('')
            lines.append('【报修内容】')
            lines.append(info['ask'])
        if info.get('ack'):
            lines.append('')
            lines.append('【回复内容】')
            lines.append(info['ack'])
        return '\n'.join(lines)

    def _fill_detail(self):
        """填充右侧详情；远程ID 加下划线可复制；报修截图缩放显示、点击放大。"""
        t = self.panel_text
        if not (t and t.winfo_exists()):
            return
        info = self.tickets.get(self.current_tid)
        text = self._ticket_text(info)
        self._photo_refs = []  # 清空旧图片引用
        t.configure(state=tk.NORMAL)
        t.delete('1.0', tk.END)
        t.insert('1.0', text)
        remote = (info or {}).get('remote') or ''
        self._remote_val = remote
        if remote:
            key = '宝东远程ID：'
            idx = t.search(key, '1.0', tk.END)
            if idx:
                start = t.index('%s + %dc' % (idx, len(key)))
                end = t.index('%s + %dc' % (start, len(remote)))
                t.tag_add('remote', start, end)
                t.tag_config('remote', foreground='#1a6fd4', underline=True)
                t.tag_bind('remote', '<Button-1>', lambda e: self._copy_remote())
                t.tag_bind('remote', '<Enter>', lambda e: t.configure(cursor='hand2'))
                t.tag_bind('remote', '<Leave>', lambda e: t.configure(cursor=''))
                t.insert(end, '  （点击复制）', 'copyhint')
                t.tag_config('copyhint', foreground='gray')
        # 报修截图：放在报修内容文字之后
        b64 = (info or {}).get('img_b64') or ''
        if b64 and Image is not None:
            try:
                raw = base64.b64decode(b64)
                img = Image.open(io.BytesIO(raw))
                img.load()
                # 缩放适配面板宽度（详情区约 430px）
                max_w = 430
                if img.width > max_w:
                    nh = max(1, int(img.height * max_w / img.width))
                    img = img.resize((max_w, nh), Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                self._photo_refs.append(photo)
                t.insert(tk.END, '\n\n')
                # 提示文字打 tag，点击放大（图片本身也响应）
                t.insert(tk.END, '【报修截图】（点击放大）', 'shot')
                t.insert(tk.END, '\n')
                t.image_create(tk.END, image=photo)
                t.tag_config('shot', foreground='#1a6fd4', underline=True)
                t.tag_bind('shot', '<Button-1>', lambda e: self._show_image(b64))
                t.tag_bind('shot', '<Enter>', lambda e: t.configure(cursor='hand2'))
                t.tag_bind('shot', '<Leave>', lambda e: t.configure(cursor=''))
            except Exception:
                pass
        t.configure(state=tk.DISABLED)

    def _show_image(self, b64):
        """点击截图后弹出大图窗口（原尺寸，过大则适配屏幕）。"""
        if not b64 or Image is None:
            return
        try:
            raw = base64.b64decode(b64)
            img = Image.open(io.BytesIO(raw))
            img.load()
            dlg = tk.Toplevel(self.root)
            dlg.title('报修截图')
            sw, sh = dlg.winfo_screenwidth(), dlg.winfo_screenheight()
            max_w, max_h = int(sw * 0.85), int(sh * 0.85)
            if img.width > max_w or img.height > max_h:
                ratio = min(max_w / img.width, max_h / img.height)
                img = img.resize((int(img.width * ratio), int(img.height * ratio)), Image.LANCZOS)
            photo = ImageTk.PhotoImage(img)
            lbl = ttk.Label(dlg, image=photo)
            lbl.image = photo  # 保留引用
            lbl.pack(padx=8, pady=8)
            self._raise_front(dlg)
            dlg.grab_set()
        except Exception:
            pass

    def _copy_remote(self):
        val = getattr(self, '_remote_val', '')
        if not val:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(val)
            self._log('已复制宝东远程ID：%s' % val)
        except Exception:
            pass

    # ---------- 工单操作 ----------
    def _ask_reply(self, tid):
        """完成工单前弹窗填写回复内容。
        返回输入的文本（可为空串）；点取消返回 None 并中止操作。"""
        top = tk.Toplevel(self.root)
        top.title('完成工单 #%s' % tid)
        self._raise_front(top)
        top.grab_set()
        top.resizable(True, True)
        ttk.Label(top, text='回复内容（将保存到工单，报修人客户端会显示）：').pack(
            anchor=tk.W, padx=10, pady=(10, 4))
        txt = tk.Text(top, width=46, height=8, font=('Microsoft YaHei', 11))
        txt.pack(fill=tk.BOTH, expand=True, padx=10)
        info = self.tickets.get(tid) or {}
        if info.get('ack'):
            txt.insert('1.0', info['ack'])
        result = {'text': None}
        btns = ttk.Frame(top)
        btns.pack(pady=8)
        def ok():
            result['text'] = txt.get('1.0', tk.END).strip()
            top.destroy()
        ttk.Button(btns, text='确定', command=ok, width=10).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text='取消', command=top.destroy, width=10).pack(side=tk.LEFT, padx=6)
        top.update_idletasks()
        w, h = 430, 260
        x = max(0, (top.winfo_screenwidth() - w) // 2)
        y = max(0, (top.winfo_screenheight() - h) // 2 - 30)
        top.geometry('%dx%d+%d+%d' % (w, h, x, y))
        txt.focus_set()
        top.wait_window()
        return result['text']

    def _ticket_action(self, action):
        labels = {'accept': '接单', 'close': '完成', 'redo': '重做'}
        tid = self.current_tid
        if not tid:
            self._log('请先在左侧选中工单')
            return
        monitor = self.monitor
        if not monitor:
            self._log('监控未启动，无法%s' % labels.get(action, '操作'))
            return
        # 完成工单：先弹窗填写回复内容，取消则中止
        ack_text = None
        if action == 'close':
            ack_text = self._ask_reply(tid)
            if ack_text is None:
                self._log('已取消完成工单 #%s' % tid)
                return
        # 重做 = 释放工单：已完成的工单先确认；释放后支持范围匹配的工程师
        # 会收到弹窗+响铃提醒，可重新接单
        if action == 'redo':
            info = self.tickets.get(tid) or {}
            if info.get('open') == 0 or info.get('status') == '已完成':
                if not messagebox.askyesno(
                        '释放工单',
                        '工单 #%s 已完成。\n\n确认要释放此工单吗？\n释放后状态变为「重做」，'
                        '支持范围匹配的工程师将收到提醒，可重新接单。' % tid,
                        parent=self._msg_parent()):
                    self._log('已取消释放工单 #%s' % tid)
                    return
            self._log('正在释放工单 #%s（重做）...' % tid)
        else:
            self._log('正在%s工单 #%s ...' % (labels.get(action, '操作'), tid))

        def work():
            result = monitor.act_on_ticket(tid, action, ack_text=ack_text)
            ok, msg, popup = result if len(result) == 3 else (result[0], result[1], None)
            self.root.after(0, lambda: self._ticket_action_done(
                ok, msg, action, tid, popup, ack_text))

        threading.Thread(target=work, daemon=True).start()

    def _ticket_action_done(self, ok, msg, action, tid=None, popup=None,
                            ack_text=None, eng_name=None):
        self._log(msg)
        if popup:
            messagebox.showinfo(popup.get('title', '提示'), popup.get('detail', ''),
                                parent=self._msg_parent())
        if ok and tid:
            status = {'accept': '已接单', 'assign': '已接单',
                      'close': '已完成', 'redo': '已重做'}.get(action, '已处理')
            if tid in self.tickets:
                self.tickets[tid]['status'] = status
                self.tickets[tid]['confirmed'] = True
                if action == 'close':
                    # 立即在右侧详情显示回复内容（30 秒后台刷新会再核对）
                    self.tickets[tid]['ack'] = ack_text or ''
                if action == 'assign' and eng_name:
                    # 立即在列表显示被指派的工程师（30 秒后台刷新会再核对）
                    self.tickets[tid]['engineer'] = eng_name
                if action == 'redo':
                    # 释放后：本地立即显示为未指派的重做单（30 秒后台刷新会再核对）
                    self.tickets[tid]['engineer'] = ''
                    self.tickets[tid]['open'] = 1
            self.pending.discard(tid)
            self._persist_status()
            self._refresh_panel()
            if not self.pending and self._alarm_stop:
                self._alarm_stop.set()

    # ---------- 管理员：指派 / 删除 ----------
    def _is_admin(self):
        """当前登录角色是否为管理员（面板指派/删除按钮的启用条件）。"""
        return bool(self.monitor and getattr(self.monitor, 'role', '') == ROLE_ADMIN)

    def _assign_ticket_ui(self):
        """指派工单：先在后台线程取工程师列表，再弹窗选择。"""
        if not self._is_admin():
            self._log('只有管理员才能指派工单')
            return
        tid = self.current_tid
        if not tid:
            self._log('请先在左侧选中工单')
            return
        monitor = self.monitor
        self._log('正在获取工单 #%s 的工程师列表 ...' % tid)

        def work():
            form = monitor._parse_ticket_form(tid)
            opts = form['it_options'] if form else []
            cur = (form.get('current_uid') or '', form.get('current_name') or '')
            self.root.after(0, lambda: self._show_assign_dialog(tid, opts, cur))

        threading.Thread(target=work, daemon=True).start()

    def _show_assign_dialog(self, tid, opts, cur):
        if not opts:
            messagebox.showerror('指派工单', '无法获取工程师列表（会话可能已失效）',
                                 parent=self._msg_parent())
            return
        top = tk.Toplevel(self.root)
        top.title('指派工单 #%s' % tid)
        self._raise_front(top)
        top.grab_set()
        top.resizable(True, True)
        if cur[0]:
            ttk.Label(top, text='当前接单人：%s' % (cur[1] or '未知'),
                      foreground='gray').pack(anchor=tk.W, padx=12, pady=(10, 2))
        ttk.Label(top, text='选择要指派的工程师（可按住 Ctrl 多选协作）：').pack(
            anchor=tk.W, padx=12, pady=2)
        lb = tk.Listbox(top, width=32, height=8, font=('Microsoft YaHei', 11),
                        selectmode=tk.EXTENDED, exportselection=False)
        lb.pack(fill=tk.BOTH, expand=True, padx=12)
        uid_list = []
        for val, text in opts:
            if not val:
                continue
            lb.insert(tk.END, text)
            uid_list.append(val)
            if cur[0] and val == cur[0]:
                lb.selection_set(tk.END)
        result = {'uids': []}
        btns = ttk.Frame(top)
        btns.pack(pady=8)
        def ok():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo('指派工单', '请先选择工程师', parent=top)
                return
            # 按列表顺序取全部选中项：第一个为主责，其余为协作人
            result['uids'] = [(uid_list[i],
                               re.split(r'\s+[-–—]\s+', lb.get(i))[0].strip())
                              for i in sel]
            top.destroy()
        ttk.Button(btns, text='确定', command=ok, width=10).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text='取消', command=top.destroy, width=10).pack(side=tk.LEFT, padx=6)
        top.update_idletasks()
        w, h = 360, 300
        x = max(0, (top.winfo_screenwidth() - w) // 2)
        y = max(0, (top.winfo_screenheight() - h) // 2 - 30)
        top.geometry('%dx%d+%d+%d' % (w, h, x, y))
        top.wait_window()
        uids = result['uids']
        if not uids:
            self._log('已取消指派工单 #%s' % tid)
            return
        eng_name = '、'.join(name for _, name in uids)
        self._log('正在指派工单 #%s 给「%s」...' % (tid, eng_name or '所选工程师'))

        def work():
            ok2, msg, popup = self.monitor.act_on_ticket(
                tid, 'assign', it_uids=[u for u, _ in uids])
            self.root.after(0, lambda: self._ticket_action_done(
                ok2, msg, 'assign', tid, popup, eng_name=eng_name))

        threading.Thread(target=work, daemon=True).start()

    def _delete_ticket_ui(self):
        """删除工单：确认后删除（HTTP 接口 → 本机 MongoDB 兜底）。"""
        if not self._is_admin():
            self._log('只有管理员才能删除工单')
            return
        tid = self.current_tid
        if not tid:
            self._log('请先在左侧选中工单')
            return
        if not messagebox.askyesno('删除工单',
                                   '确定删除工单 #%s 吗？\n\n删除后不可恢复！'
                                   % tid, parent=self._msg_parent()):
            self._log('已取消删除工单 #%s' % tid)
            return
        monitor = self.monitor
        self._log('正在删除工单 #%s ...' % tid)

        def work():
            ok, msg = monitor.delete_ticket(tid)
            self.root.after(0, lambda: self._delete_done(ok, msg, tid))

        threading.Thread(target=work, daemon=True).start()

    def _delete_done(self, ok, msg, tid=None):
        self._log(msg)
        if ok and tid:
            self.tickets.pop(tid, None)
            self.pending.discard(tid)
            if self.current_tid == tid:
                self.current_tid = max(self.tickets) if self.tickets else None
            self._persist_status()
            self._refresh_panel()
            self._update_panel_btn()
            if not self.pending and self._alarm_stop:
                self._alarm_stop.set()

    def _archive_ticket_ui(self):
        """归档工单：仅管理员、仅已完成工单，确认后归档（归档后从列表移除）。"""
        if not self._is_admin():
            self._log('只有管理员才能归档工单')
            return
        tid = self.current_tid
        if not tid:
            self._log('请先在左侧选中工单')
            return
        info = self.tickets.get(tid, {})
        if info.get('status') != '已完成':
            messagebox.showinfo('归档工单',
                                '只能归档已完成的工单，请先把工单标记为已完成。',
                                parent=self._msg_parent())
            return
        if not messagebox.askyesno('归档工单',
                                   '确定归档工单 #%s 吗？\n\n归档后该工单将从列表移除，'
                                   '可在网页后台「归档查询」中查看。' % tid,
                                   parent=self._msg_parent()):
            self._log('已取消归档工单 #%s' % tid)
            return
        monitor = self.monitor
        self._log('正在归档工单 #%s ...' % tid)

        def work():
            ok, msg = monitor.archive_ticket(tid, 1)
            self.root.after(0, lambda: self._delete_done(ok, msg, tid))

        threading.Thread(target=work, daemon=True).start()

    # ---------- 配置 / 控制 ----------
    def _pick_sound(self):
        p = filedialog.askopenfilename(filetypes=[('音频文件', '*.wav *.mp3'), ('所有文件', '*.*')])
        if p:
            self.sound.set(p)

    def _test_sound(self):
        play_sound(self.sound.get().strip())

    def _cfg(self):
        # 账号总是记住；密码仅勾选「记住密码」时保存
        return {
            'role': self.role.get(),
            'username': (self.username.get().strip() or self.saved_username),
            'password': protect_password(self.password.get()) if self.remember_pwd.get() else '',
            'remember_pwd': bool(self.remember_pwd.get()),
            'sound': self.sound.get().strip(),
            'title_base': self.app_title,
            'host': self.host,
            'refresh_sec': self.refresh_sec,
            'bell_sec': self.bell_sec,
            'max_tickets': self.max_tickets,
        }

    def _save(self):
        save_config(self._cfg())
        messagebox.showinfo('提示', '配置已保存', parent=self._msg_parent())

    def _toggle(self):
        if not self.running and not self.registered:
            messagebox.showwarning('未注册', '程序尚未注册，请先点「注册」导入注册码后再开始监控。',
                                   parent=self._msg_parent())
            self._open_register()
            return
        # 开始监控只负责监控：登录由「登录/退出」按钮单独完成
        if not self.running and not self.logged_in:
            messagebox.showwarning('开始监控', '请先登录账号，再开始监控。',
                                   parent=self._msg_parent())
            return
        if not self.running:
            cfg = self._cfg()
            save_config(cfg)
            monitor_cfg = dict(cfg)
            monitor_cfg['password'] = self.login_pwd or self.password.get()
            acct = (self.login_user or self.saved_username or '').strip()
            seq = int(self.alert_seq_map.get(acct, 0) or 0)
            self.monitor = Monitor(monitor_cfg, self._log, self._add_ticket,
                                   self._set_role_display, self._load_tickets,
                                   self._refresh_status,
                                   alert_seq=seq, alert_seq_cb=self._on_alert_seq)
            self.running = True
            self.btn_start.configure(text='停止监控', kind='logout')
            self._update_panel_btn()
            t = threading.Thread(target=self.monitor.run, daemon=True)
            t.start()
        else:
            if self.monitor:
                self.monitor.stop()
            self.running = False
            self.btn_start.configure(text='开始监控', kind='login')
            if self._alarm_stop:
                self._alarm_stop.set()
            self.pending.clear()
            self._close_panel()
            self.tickets.clear()
            self.current_tid = None
            self._update_panel_btn()
            # 停止监控不等于退出账号：保留登录信息条；账号退出由「退出」按钮负责
            self.root.title(self.app_title + '  ' + COPYRIGHT)
            self._log('监控已停止')


def apply_vista_theme(root):
    """全部界面元素使用 vista（Win10/11 原生）主题；不可用时逐级回退。"""
    try:
        style = ttk.Style(root)
        for name in ('vista', 'xpnative', 'winnative', 'clam'):
            if name in style.theme_names():
                style.theme_use(name)
                return name
    except Exception:
        pass
    return None


if __name__ == '__main__':
    root = tk.Tk()
    apply_vista_theme(root)
    App(root)
    root.mainloop()
