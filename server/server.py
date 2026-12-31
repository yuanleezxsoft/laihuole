#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工单报修系统服务端（Flask + SQLite）。

同时服务三类使用者：
1. 报修终端 help.exe —— 原协议 100% 兼容：
   POST /api/connect   上线登记（mac/sysrel/mem/cpus）
   GET  /scopes        故障类型列表 [{scope, phones}]
   POST /api/help      提交报修（含 base64 截图）→ {msg:'成功', _id, at}
   GET  /poll/<mac>    报修人拉取处理结果 [{_id, ack, rat}]
2. 工单管理 工单管理.exe —— JSON 接口（/api/login、/api/tickets ...）
3. 网页管理后台 —— 工单看板、工程师管理、支持范围、终端列表、归档查询

运行：python server.py [端口]   默认 8080
数据：程序目录下 data/（data.db + screenshots/）
"""
import base64
import ipaddress
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, Response, g, jsonify, redirect, render_template,
                   render_template_string, request, session, url_for, send_file)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------- 基础配置
def base_dir():
    """PyInstaller 打包后取 exe 所在目录，源码运行取本文件目录。"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

BASE = base_dir()
DATA_DIR = os.path.join(BASE, 'data')
SHOT_DIR = os.path.join(DATA_DIR, 'screenshots')
DB_PATH = os.path.join(DATA_DIR, 'data.db')
os.makedirs(SHOT_DIR, exist_ok=True)

# ---- 自动更新：新版本 exe 放在服务端程序目录的 updates/ 下，manifest.json 描述版本 ----
UPDATES_DIR = os.path.join(BASE, 'updates')
UPDATE_MANIFEST = os.path.join(UPDATES_DIR, 'manifest.json')
os.makedirs(UPDATES_DIR, exist_ok=True)

# 每个客户端：key -> 配置文件名 / exe 文件名（用于生成更新包地址）
UPDATE_CLIENTS = {
    'notify':       {'label': '管理端（工单管理）', 'exe': '工单管理.exe'},
    'bdhelp_win7':  {'label': '报修端（Win7 版，兼容 Win10/Win11）', 'exe': 'bdhelp_win7.exe'},
}

DEFAULT_PORT = 8080
ONLINE_MINUTES = 15          # 终端最后在线距今多少分钟内视为在线
AUTO_ARCHIVE_DAYS = 7        # 已完成工单超过该天数自动归档（0=不自动归档）
TIME_FMT = '%Y-%m-%d %H:%M:%S'
DEFAULT_RESET_PWD = '111111'
ADMIN_DEFAULT_PWD = 'iamyl.cn'   # 内置超管 admin 的默认密码

# ---- 权限点（角色可配置；admin 内置角色永远拥有全部）----
PERMISSIONS = [
    ('ticket.view',    '查看工单'),
    ('ticket.handle',  '处理工单（接单/完成/重做/指派/删除/归档）'),
    ('engineer.manage','工程师管理'),
    ('account.manage', '账号管理'),
    ('role.manage',    '角色管理'),
    ('usb.manage',     'U 盘管控'),
    ('archive.view',   '归档查询'),
    ('archive.export', '导出 CSV'),
    ('terminal.view',  '终端列表'),
]
PERMISSION_IDS = [p for p, _ in PERMISSIONS]
# 内置角色的初始权限
BUILTIN_ROLES = {
    'admin':    PERMISSION_IDS[:],                       # 超级管理员：全部权限
    'engineer': ['ticket.view', 'ticket.handle'],        # 工程师：查看和处理工单
}

app = Flask(__name__)


def _load_secret():
    key_path = os.path.join(DATA_DIR, 'secret.key')
    if os.path.exists(key_path):
        with open(key_path, 'rb') as f:
            return f.read()
    key = os.urandom(32)
    with open(key_path, 'wb') as f:
        f.write(key)
    return key


app.secret_key = _load_secret()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')

# ---------------------------------------------------------------- 数据库
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  name TEXT DEFAULT '',
  mobile TEXT DEFAULT '',
  ext TEXT DEFAULT '',
  tags TEXT DEFAULT '[]',           -- 支持范围（JSON 数组）
  role TEXT NOT NULL DEFAULT 'engineer',   -- admin / engineer
  active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS scopes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT UNIQUE NOT NULL,
  phones TEXT DEFAULT '[]'          -- 提醒电话（JSON 数组）
);
CREATE TABLE IF NOT EXISTS machines(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mac TEXT UNIQUE NOT NULL,
  sysrel TEXT DEFAULT '',
  mem INTEGER DEFAULT 0,
  cpus INTEGER DEFAULT 0,
  ip TEXT DEFAULT '',
  rustdesk_id TEXT DEFAULT '',
  contact TEXT DEFAULT '',
  cell TEXT DEFAULT '',
  first_seen TEXT DEFAULT '',
  last_seen TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT DEFAULT '',
  ask TEXT DEFAULT '',
  mac TEXT DEFAULT '',
  contact TEXT DEFAULT '',
  cell TEXT DEFAULT '',
  rustdesk_id TEXT DEFAULT '',
  engineer_id INTEGER,
  ack TEXT DEFAULT '',
  at TEXT DEFAULT '',
  rat TEXT DEFAULT '',
  status TEXT DEFAULT 'open',       -- open / closed
  redo INTEGER DEFAULT 0,
  archived INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tid INTEGER NOT NULL,             -- 关联工单号
  engineer_id INTEGER NOT NULL,     -- 提醒哪个工程师
  at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ticket_helpers(
  tid INTEGER NOT NULL,             -- 工单号
  engineer_id INTEGER NOT NULL,     -- 协作工程师（主责存 tickets.engineer_id）
  UNIQUE(tid, engineer_id)
);
-- 角色表：角色名对应 users.role；perms 为权限点 JSON 数组；builtin=1 不可删除
CREATE TABLE IF NOT EXISTS roles(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,        -- 角色标识（如 admin / engineer / 自定义）
  label TEXT DEFAULT '',            -- 显示名
  perms TEXT DEFAULT '[]',          -- 权限点 JSON 数组
  builtin INTEGER NOT NULL DEFAULT 0 -- 1=内置角色，不可删除/不可清空权限
);
-- U 盘管控指令队列：管理端下发，报修端轮询领取并回报结果
CREATE TABLE IF NOT EXISTS usb_commands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mac TEXT NOT NULL,                -- 目标终端 MAC
  action TEXT NOT NULL,             -- disable / enable
  status TEXT NOT NULL DEFAULT 'pending',  -- pending / sent / done / failed
  operator TEXT DEFAULT '',         -- 下发管理员账号
  created_at TEXT DEFAULT '',
  result_at TEXT DEFAULT '',
  result_msg TEXT DEFAULT ''
);
-- WFP 端口流量管控指令队列：仅 admin 账号下发，报修端轮询领取并回报结果
CREATE TABLE IF NOT EXISTS port_commands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mac TEXT NOT NULL,                -- 目标终端 MAC
  action TEXT NOT NULL,             -- block / unblock / list
  port INTEGER DEFAULT 0,           -- 端口 1~65535（block/unblock 用）
  direction TEXT DEFAULT 'both',    -- in / out / both
  proto TEXT DEFAULT 'any',         -- tcp / udp / any
  status TEXT NOT NULL DEFAULT 'pending',  -- pending / sent / done / failed
  operator TEXT DEFAULT '',         -- 下发管理员账号
  created_at TEXT DEFAULT '',
  result_at TEXT DEFAULT '',
  result_msg TEXT DEFAULT ''
);
-- 报修端上报的当前真实生效 WFP 封禁规则快照（供管理端查看）
CREATE TABLE IF NOT EXISTS port_rules(
  mac TEXT PRIMARY KEY,
  rules TEXT DEFAULT '[]',          -- JSON: [{port, direction, proto}]
  updated_at TEXT DEFAULT ''
);
-- WFP IP 封禁指令队列：仅 admin 账号下发，报修端轮询领取并回报结果
CREATE TABLE IF NOT EXISTS ip_commands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mac TEXT NOT NULL,                -- 目标终端 MAC
  action TEXT NOT NULL,             -- block / unblock / list
  ip TEXT DEFAULT '',               -- 目标 IP（IPv4/IPv6）
  direction TEXT DEFAULT 'out',     -- in / out / both
  proto TEXT DEFAULT 'any',         -- tcp / udp / any
  status TEXT NOT NULL DEFAULT 'pending',  -- pending / sent / done / failed
  operator TEXT DEFAULT '',         -- 下发管理员账号
  created_at TEXT DEFAULT '',
  result_at TEXT DEFAULT '',
  result_msg TEXT DEFAULT ''
);
-- 报修端上报的当前真实生效 WFP IP 封禁规则快照（供管理端查看）
CREATE TABLE IF NOT EXISTS ip_rules(
  mac TEXT PRIMARY KEY,
  rules TEXT DEFAULT '[]',          -- JSON: [{ip, direction, proto}]
  updated_at TEXT DEFAULT ''
);
"""


def db():
    if 'db' not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        g.db = conn
    return g.db


@app.teardown_appcontext
def _close_db(exc):
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def q(sql, args=()):
    return db().execute(sql, args)


def q1(sql, args=()):
    return q(sql, args).fetchone()


def qall(sql, args=()):
    return q(sql, args).fetchall()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # 种子数据：默认管理员 admin / iamyl.cn
    admin_row = conn.execute("SELECT password_hash FROM users WHERE username='admin'").fetchone()
    if not admin_row:
        conn.execute(
            "INSERT INTO users(username, password_hash, name, role) VALUES(?,?,?,?)",
            ('admin', generate_password_hash(ADMIN_DEFAULT_PWD), '管理员', 'admin'))
    elif check_password_hash(admin_row['password_hash'], DEFAULT_RESET_PWD):
        # 迁移：旧部署中 admin 仍是老默认密码 111111，升级为 iamyl.cn（不改用户已自定义的密码）
        conn.execute("UPDATE users SET password_hash=? WHERE username='admin'",
                     (generate_password_hash(ADMIN_DEFAULT_PWD),))
    # 内置角色种子（幂等）：admin=全部权限且 builtin，engineer=基础权限且 builtin
    for name, perms in BUILTIN_ROLES.items():
        row = conn.execute("SELECT id, builtin FROM roles WHERE name=?", (name,)).fetchone()
        if not row:
            conn.execute("INSERT INTO roles(name, label, perms, builtin) VALUES(?,?,?,1)",
                         (name, '超级管理员' if name == 'admin' else '工程师',
                          json.dumps(perms, ensure_ascii=False)))
        elif row['builtin'] and name == 'admin':
            # 内置超管角色永远保持全部权限，防止被改空后无人可用
            conn.execute("UPDATE roles SET perms=? WHERE name='admin'",
                         (json.dumps(PERMISSION_IDS, ensure_ascii=False),))
    # 迁移：已有用户的 role 若不在 roles 表中，则补一个同名自定义角色
    for r in conn.execute("SELECT DISTINCT role FROM users").fetchall():
        nm = r['role']
        if nm and not conn.execute("SELECT 1 FROM roles WHERE name=?", (nm,)).fetchone():
            conn.execute("INSERT INTO roles(name, label, perms, builtin) VALUES(?,?,?,0)",
                         (nm, nm, json.dumps(BUILTIN_ROLES.get('engineer', []),
                                             ensure_ascii=False)))
    # 故障类型不再预置：由「工程师管理」里各工程师的支持范围自动同步生成
    conn.commit()
    conn.close()


init_db()

# ---------------------------------------------------------------- 通用小工具
def now_str():
    return datetime.now().strftime(TIME_FMT)


def push_alert(tid, engineer_id):
    """给指定工程师写一条指派提醒（客户端轮询到后弹窗+响铃）。"""
    q('INSERT INTO alerts(tid, engineer_id, at) VALUES(?,?,?)',
      (tid, int(engineer_id), now_str()))


def member_ids(tid):
    """工单全部处理人（含主责与协作人）的 id 集合。"""
    ids = []
    r = q1('SELECT engineer_id FROM tickets WHERE id=?', (tid,))
    if r and r['engineer_id']:
        ids.append(r['engineer_id'])
    ids += [x['engineer_id']
            for x in qall('SELECT engineer_id FROM ticket_helpers WHERE tid=?', (tid,))]
    return set(ids)


def user_tags(uid):
    """工程师的支持范围（tags）集合。"""
    r = q1('SELECT tags FROM users WHERE id=?', (uid,))
    return set(jload(r['tags'] if r else '[]', []))


def jload(s, default):
    try:
        v = json.loads(s or '')
        return v if isinstance(v, list) else default
    except Exception:
        return default


def jdump(v):
    return json.dumps(v, ensure_ascii=False)


def parse_mac(val):
    """mac 兼容 int/str/带冒号写法，统一存成去掉分隔符的字符串。"""
    s = str(val or '').strip().replace(':', '').replace('-', '')
    return s if s else ''


def _form_val(name, default=''):
    """从 form 或 JSON body 取参数（两者都兼容）。"""
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        v = body.get(name)
        if v is not None:
            return v
    v = request.form.get(name)
    return v if v is not None else default


def touch_machine(mac, ip='', **fields):
    if not mac:
        return
    row = q1('SELECT id FROM machines WHERE mac=?', (mac,))
    sets = ['ip=?', 'last_seen=?']
    args = [ip or '', now_str()]
    for k in ('sysrel', 'mem', 'cpus', 'rustdesk_id', 'contact', 'cell'):
        if k in fields and fields[k] not in (None, ''):
            v = fields[k]
            if k in ('mem', 'cpus'):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    v = 0
            sets.append('%s=?' % k)
            args.append(v)
    if not row:
        q('INSERT INTO machines(mac, sysrel, mem, cpus, ip, rustdesk_id, contact, cell,'
          ' first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?)',
          (mac, fields.get('sysrel', ''), int(fields.get('mem') or 0),
           int(fields.get('cpus') or 0), ip or '', fields.get('rustdesk_id', ''),
           fields.get('contact', ''), fields.get('cell', ''), now_str(), now_str()))
    else:
        q('UPDATE machines SET %s WHERE mac=?' % ','.join(sets), args + [mac])
    db().commit()


def touch_heartbeat(mac, ip=''):
    """管控轮询心跳：刷新 machines.last_seen，使「在线」与能否下发管控指令一致。
    60 秒内且 IP 未变时跳过写库，避免每台终端每 5 秒多次 UPDATE。"""
    if not mac:
        return
    ip = ip or ''
    row = q1('SELECT ip, last_seen FROM machines WHERE mac=?', (mac,))
    if row and (row['ip'] or '') == ip and row['last_seen']:
        try:
            delta = (datetime.now() - datetime.strptime(row['last_seen'], TIME_FMT)).total_seconds()
            if 0 <= delta < 60:
                return
        except Exception:
            pass
    touch_machine(mac, ip=ip)


def row_to_user(r):
    return {'id': r['id'], 'username': r['username'], 'name': r['name'],
            'mobile': r['mobile'], 'ext': r['ext'], 'tags': jload(r['tags'], []),
            'role': r['role'], 'active': r['active']}


def engineer_scope_list():
    """故障类型由「工程师管理」的支持范围同步生成：
    在职工程师 tags 的并集（去重、按工号及填写顺序）。
    返回 [(scope, [提醒手机号...]), ...]，手机号为支持该类型的
    在职工程师手机号（去重、按工号顺序）；未填手机号的工程师不影响类型列表。"""
    order, phones = [], {}
    for u in qall("SELECT mobile, tags FROM users "
                  "WHERE role='engineer' AND active=1 ORDER BY id"):
        tags = [str(t).strip() for t in jload(u['tags'], [])]
        for s in tags:
            if not s:
                continue
            if s not in phones:
                phones[s] = []
                order.append(s)
            if u['mobile'] and u['mobile'] not in phones[s]:
                phones[s].append(u['mobile'])
    return [(s, phones[s]) for s in order]


def row_to_ticket_brief(r):
    eng_names = []
    if r['engineer_id']:
        u = q1('SELECT name FROM users WHERE id=?', (r['engineer_id'],))
        if u:
            eng_names.append(u['name'])
    helper_names = []
    for x in qall('SELECT engineer_id FROM ticket_helpers WHERE tid=? ORDER BY rowid',
                  (r['id'],)):
        u = q1('SELECT name FROM users WHERE id=?', (x['engineer_id'],))
        if u:
            eng_names.append(u['name'])
            helper_names.append(u['name'])
    return {'id': r['id'], 'scope': r['scope'], 'ask': r['ask'], 'mac': r['mac'],
            'contact': r['contact'], 'cell': r['cell'], 'rustdesk_id': r['rustdesk_id'],
            'engineer_id': r['engineer_id'], 'engineer': '、'.join(eng_names),
            'helpers': helper_names,
            'ack': r['ack'], 'at': r['at'], 'rat': r['rat'],
            'open': 1 if r['status'] == 'open' else 0,
            'redo': r['redo'], 'archived': r['archived'], 'confirm': r['confirm']
            if 'confirm' in r.keys() else 0}


def it_options():
    """工单指派下拉：[(uid, '姓名 - 手机'), ...]"""
    out = []
    for r in qall("SELECT id, name, mobile FROM users WHERE role='engineer' AND active=1"
                  ' ORDER BY id'):
        txt = r['name'] or r['id']
        if r['mobile']:
            txt += ' - %s' % r['mobile']
        out.append([str(r['id']), txt])
    return out


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if 'uid' not in session:
            if request.path.startswith('/api/'):
                return jsonify(ok=False, msg='未登录或会话已失效'), 401
            return redirect(url_for('web_login', next=request.path))
        # 账号被停用后，已建立的会话也应立即失效
        r = q1('SELECT active, role FROM users WHERE id=?', (session['uid'],))
        if not r or not r['active']:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify(ok=False, msg='账号已被停用，请重新登录'), 401
            return redirect(url_for('web_login', next=request.path))
        # 角色被改后同步会话内的角色，避免越权
        if r['role'] != session.get('role'):
            session['role'] = r['role']
        return fn(*a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if session.get('role') != 'admin':
            return jsonify(ok=False, msg='只有管理员才能执行此操作'), 403
        return fn(*a, **kw)
    return wrapper


def role_perms(role_name):
    """取某角色的权限点集合。admin 内置角色始终返回全部权限。"""
    if role_name == 'admin':
        return set(PERMISSION_IDS)
    r = q1('SELECT perms FROM roles WHERE name=?', (role_name,))
    return set(jload(r['perms'], []) if r else [])


def has_perm(perm):
    """当前登录用户是否拥有某权限点（未登录返回 False）。"""
    role = session.get('role')
    if not role:
        return False
    return perm in role_perms(role)


def perm_required(perm):
    """按权限点鉴权：角色 perms 含该点才放行。"""
    def deco(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if not has_perm(perm):
                return jsonify(ok=False, msg='当前角色没有此操作权限：%s' % perm), 403
            return fn(*a, **kw)
        return wrapper
    return deco


def is_super_admin():
    """U 盘管控的授权口径：角色为 admin 且账号名恰为 admin。"""
    return session.get('role') == 'admin' and session.get('username') == 'admin'


def super_admin_required(fn):
    """U 盘管控专用：必须角色为 admin 且账号名恰为 admin。"""
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if not is_super_admin():
            return jsonify(ok=False, msg='仅 admin 账号的管理员可执行 U 盘管控'), 403
        return fn(*a, **kw)
    return wrapper


def current_user():
    r = q1('SELECT * FROM users WHERE id=?', (session.get('uid'),))
    return row_to_user(r) if r else None


# =================================================================
# 一、help.exe 报修接口（协议 100% 兼容，勿改字段名）
# =================================================================
@app.route('/api/connect', methods=['POST'])
def api_connect():
    mac = parse_mac(request.form.get('mac'))
    if not mac:
        return jsonify(msg='成功')
    touch_machine(mac, ip=request.remote_addr or '',
                  sysrel=request.form.get('sysrel', ''),
                  mem=request.form.get('mem'), cpus=request.form.get('cpus'))
    return jsonify(msg='成功')


@app.route('/scopes')
def api_scopes():
    return jsonify([{'scope': s, 'phones': p} for s, p in engineer_scope_list()])


@app.route('/api/help', methods=['POST'])
def api_help():
    mac = parse_mac(request.form.get('mac'))
    scope = (request.form.get('scope') or '').strip()
    ask = (request.form.get('ask') or '').strip()
    if not scope:
        return jsonify(msg='请选择报修范围')
    if not ask:
        return jsonify(msg='问题不能为空')
    if len(ask) > 500:
        return jsonify(msg='问题不需太长')
    if scope not in {s for s, _ in engineer_scope_list()}:
        return jsonify(msg='报修范围不存在：%s' % scope)
    touch_machine(mac, ip=request.remote_addr or '',
                  rustdesk_id=request.form.get('rustdesk_id', ''),
                  contact=request.form.get('contact', ''),
                  cell=request.form.get('cell', ''))
    at = now_str()
    cur = q('INSERT INTO tickets(scope, ask, mac, contact, cell, rustdesk_id, at, status)'
            " VALUES(?,?,?,?,?,?,?,'open')",
            (scope, ask, mac, request.form.get('contact', ''),
             request.form.get('cell', ''), request.form.get('rustdesk_id', ''), at))
    tid = cur.lastrowid
    img = request.form.get('img') or ''
    if len(img) > 100:
        try:
            raw = base64.b64decode(re.sub(r'\s+', '', img))
            with open(os.path.join(SHOT_DIR, '%d.png' % tid), 'wb') as f:
                f.write(raw)
        except Exception:
            pass
    db().commit()
    return jsonify(msg='成功', _id=tid, at=at)


@app.route('/poll/<mac>')
def api_poll(mac):
    mac = parse_mac(mac)
    out = []
    if mac:
        for r in qall("SELECT id, ack, rat FROM tickets WHERE mac=? AND status='closed'"
                      ' ORDER BY id', (mac,)):
            out.append({'_id': r['id'], 'ack': r['ack'], 'rat': r['rat']})
    return jsonify(out)


# =================================================================
# 二、工单管理.exe JSON 接口
# =================================================================
@app.route('/api/login', methods=['POST'])
def api_login():
    username = str(_form_val('username', '') or '').strip()
    password = str(_form_val('password', '') or '')
    r = q1('SELECT * FROM users WHERE username=? AND active=1', (username,))
    if not r or not check_password_hash(r['password_hash'], password):
        return jsonify(ok=False, msg='账号或密码错误'), 401
    session['uid'] = r['id']
    session['role'] = r['role']
    session['username'] = r['username']
    session['name'] = r['name'] or r['username']
    return jsonify(ok=True, role='管理员' if r['role'] == 'admin' else '工程师',
                   name=r['name'] or r['username'])


@app.route('/api/logout', methods=['POST'])
@login_required
def api_logout():
    session.clear()
    return jsonify(ok=True)


@app.route('/api/me')
@login_required
def api_me():
    u = current_user()
    return jsonify(ok=True, role='管理员' if u['role'] == 'admin' else '工程师',
                   name=u['name'], username=u['username'])


@app.route('/api/pass/change', methods=['POST'])
@login_required
def api_pass_change():
    old = _form_val('old', '')
    new = _form_val('new', '')
    r = q1('SELECT * FROM users WHERE id=?', (session['uid'],))
    if not check_password_hash(r['password_hash'], old):
        return jsonify(ok=False, msg='原密码不正确')
    if len(new) < 6:
        return jsonify(ok=False, msg='新密码至少 6 位')
    q('UPDATE users SET password_hash=? WHERE id=?',
      (generate_password_hash(new), session['uid']))
    db().commit()
    return jsonify(ok=True, msg='密码已修改')


@app.route('/api/tickets')
@login_required
def api_tickets():
    """工单列表（未归档）：管理员全部；工程师看自己的（含协作单），
    以及「未指派且故障类型在自己的支持范围内」的可抢单工单。
    返回 tickets=[{id, open, redo, engineer, helpers, at, scope, ask...}], max_id。"""
    helper_map = {}
    for x in qall('SELECT tid, engineer_id FROM ticket_helpers'):
        helper_map.setdefault(x['tid'], set()).add(x['engineer_id'])
    my_tags = user_tags(session['uid']) if session['role'] != 'admin' else set()
    rows = qall('SELECT * FROM tickets WHERE archived=0 ORDER BY id DESC')
    out = []
    for r in rows:
        brief = row_to_ticket_brief(r)
        if session['role'] != 'admin':
            if brief['engineer_id'] == session['uid'] \
                    or session['uid'] in helper_map.get(r['id'], ()):
                pass
            elif brief['engineer_id'] is None and brief['scope'] in my_tags:
                pass  # 未指派 + 故障类型匹配支持范围 → 可见可抢单
            else:
                continue
        out.append(brief)
    mx = q1('SELECT MAX(id) AS m FROM tickets')['m'] or 0
    return jsonify(tickets=out, max_id=mx)


@app.route('/api/tickets/poll')
@login_required
def api_tickets_poll():
    since = request.args.get('since', '0')
    try:
        since = int(since)
    except ValueError:
        since = 0
    mx = q1('SELECT MAX(id) AS m FROM tickets')['m'] or 0
    try:
        asince = int(request.args.get('asince', '0'))
    except (TypeError, ValueError):
        asince = 0
    uid = session['uid']
    arow = q1('SELECT MAX(id) AS m FROM alerts WHERE engineer_id=?', (uid,))
    alert_max = arow['m'] or 0
    alerts = [{'id': x['id'], 'tid': x['tid']}
              for x in qall('SELECT id, tid FROM alerts WHERE engineer_id=? AND id>? ORDER BY id',
                            (uid, asince))]
    return jsonify(has_new=mx > since, max_id=mx,
                   alert_max=alert_max, alerts=alerts)


@app.route('/api/tickets/<int:tid>', methods=['GET'])
@login_required
def api_ticket_detail(tid):
    r = q1('SELECT * FROM tickets WHERE id=?', (tid,))
    if not r:
        return jsonify(ok=False, msg='工单不存在'), 404
    d = row_to_ticket_brief(r)
    if session['role'] != 'admin':
        allowed = (session['uid'] in member_ids(tid)
                   or (d['engineer_id'] is None and d['scope'] in user_tags(session['uid'])))
        if not allowed:
            return jsonify(ok=False, msg='无权查看该工单'), 403
    d['has_it'] = 1 if d['engineer_id'] else 0
    d['alloc_name'] = d['engineer']
    # 宝东远程 ID：从 ask 里的【宝东远程:xxx】提取（与老后台行为一致）
    d['remote'] = ''
    m = (re.search(r'【\s*宝东远程\s*(?:ID)?\s*[:：]?\s*([^】]+?)\s*】', d['ask'])
         or re.search(r'宝东远程\s*(?:ID)?\s*[:：]\s*([0-9A-Za-z]+(?:[ \t]+[0-9A-Za-z]+)*)',
                      d['ask']))
    if m:
        d['remote'] = re.sub(r'\s+', '', m.group(1))
        d['ask'] = re.sub(r'[ \t]{2,}', ' ',
                          d['ask'][:m.start()] + d['ask'][m.end():]).strip()
    d['img_b64'] = ''
    p = os.path.join(SHOT_DIR, '%d.png' % tid)
    if os.path.exists(p):
        try:
            with open(p, 'rb') as f:
                d['img_b64'] = base64.b64encode(f.read()).decode('ascii')
        except Exception:
            pass
    d['it_options'] = it_options()
    # 报修机器的系统信息（来自 /api/connect 开机登记），供管理端详情展示
    fields = []
    mach = q1('SELECT * FROM machines WHERE mac=?', (d['mac'],))
    if mach:
        if mach['sysrel']:
            fields.append(('系统', mach['sysrel']))
        if mach['mem']:
            fields.append(('内存', '%dG' % mach['mem']))
        if mach['cpus']:
            fields.append(('CPU', '%d核' % mach['cpus']))
        if mach['ip']:
            fields.append(('IP地址', mach['ip']))
    if d['scope']:
        fields.append(('故障类型', d['scope']))
    if d['contact']:
        fields.append(('联系人', d['contact']))
    if d['cell']:
        fields.append(('联系电话', d['cell']))
    d['fields'] = fields
    return jsonify(d)


@app.route('/api/tickets/<int:tid>/action', methods=['POST'])
@login_required
def api_ticket_action(tid):
    r = q1('SELECT * FROM tickets WHERE id=?', (tid,))
    if not r:
        return jsonify(ok=False, msg='工单不存在')
    action = _form_val('action', '')
    labels = {'accept': '接单', 'assign': '指派', 'close': '完成', 'redo': '退回重做'}
    if action not in labels:
        return jsonify(ok=False, msg='未知操作')

    if action == 'accept':
        if r['status'] != 'open':
            return jsonify(ok=False, msg='工单 #%d 已完成，不能接单' % tid)
        if r['engineer_id']:
            who = row_to_ticket_brief(r)
            return jsonify(ok=False, msg='已接单',
                           popup={'title': '无法接单',
                                  'detail': '工单 #%d 已由工程师「%s」接单，不能重复接单。'
                                            % (tid, who['engineer'] or '未知工程师')})
        if session['role'] != 'admin':
            me = q1("SELECT id FROM users WHERE id=? AND role='engineer'", (session['uid'],))
            if not me:
                return jsonify(ok=False, msg='当前账号不是工程师，无法接单')
            uid = session['uid']
        else:
            uid = request.form.get('it_uid') or (request.get_json(silent=True) or {}).get('it_uid')
            if not uid:
                return jsonify(ok=False, msg='请选择接单工程师')
        q('UPDATE tickets SET engineer_id=?, redo=0 WHERE id=?', (int(uid), tid))
        db().commit()
        return jsonify(ok=True, msg='工单 #%d 已接单' % tid)

    if action == 'assign':
        if session['role'] != 'admin':
            return jsonify(ok=False, msg='只有管理员才能指派工单')
        body = request.get_json(silent=True) or {}
        # 多人协作：it_uids 列表（第一个为主责）；兼容单个 it_uid
        raw = request.form.getlist('it_uids') or body.get('it_uids') or []
        if isinstance(raw, str):
            raw = re.split(r'[,,]', raw)
        single = request.form.get('it_uid') or body.get('it_uid')
        if not raw and single:
            raw = [single]
        users, seen = [], set()
        for x in raw:
            x = str(x).strip()
            if not x:
                continue
            try:
                xu = int(x)
            except ValueError:
                continue
            u = q1("SELECT id, name FROM users WHERE id=? AND role='engineer'", (xu,))
            if u and u['id'] not in seen:
                users.append(u)
                seen.add(u['id'])
        if not users:
            return jsonify(ok=False, msg='请选择要指派的工程师')
        primary = users[0]
        joined = '、'.join(u['name'] for u in users)
        if r['status'] == 'closed':
            # 已完成的单改派：换处理组并重新打开，由新工程师协作处理
            q("UPDATE tickets SET engineer_id=?, status='open', redo=1 WHERE id=?",
              (primary['id'], tid))
        else:
            q('UPDATE tickets SET engineer_id=?, redo=0 WHERE id=?', (primary['id'], tid))
        # 协作人整体重置为本次所选（第一个为主责，其余为协作人）
        q('DELETE FROM ticket_helpers WHERE tid=?', (tid,))
        for u in users[1:]:
            q('INSERT INTO ticket_helpers(tid, engineer_id) VALUES(?,?)', (tid, u['id']))
        for u in users:
            push_alert(tid, u['id'])
        db().commit()
        if r['status'] == 'closed':
            return jsonify(ok=True, msg='工单 #%d 已改派给「%s」并重新打开' % (tid, joined))
        return jsonify(ok=True, msg='工单 #%d 已指派给「%s」' % (tid, joined))

    if action == 'close':
        if r['status'] != 'open':
            return jsonify(ok=False, msg='工单 #%d 已完成，不能重复完成' % tid)
        if session['role'] != 'admin':
            if not r['engineer_id']:
                return jsonify(ok=False, msg='工单 #%d 还没有接单工程师，请先接单再完成' % tid)
            if session['uid'] not in member_ids(tid):
                who = q1('SELECT name FROM users WHERE id=?', (r['engineer_id'],))
                return jsonify(ok=False, msg='非本工单处理人',
                               popup={'title': '无法完成',
                                      'detail': '工单 #%d 由工程师「%s」等人处理，'
                                                '只有处理组内的工程师才能完成。'
                                                % (tid, who['name'] if who else '未知工程师')})
        ack = request.form.get('ack') or (request.get_json(silent=True) or {}).get('ack')
        if ack is None:
            ack = ''
        q("UPDATE tickets SET status='closed', ack=?, rat=?, redo=0 WHERE id=?",
          (ack.strip(), now_str(), tid))
        db().commit()
        return jsonify(ok=True, msg='工单 #%d 已完成' % tid)

    # redo：工程师点「重做」= 释放工单：重开为未指派工单并清空处理组，
    # 支持范围匹配的工程师会收到弹窗+响铃提醒，可重新接单
    if session['role'] != 'admin':
        if session['uid'] not in member_ids(tid):
            return jsonify(ok=False, msg='非本工单处理人，无法重做')
        q("UPDATE tickets SET engineer_id=NULL, status='open', redo=1 WHERE id=?",
          (tid,))
        q('DELETE FROM ticket_helpers WHERE tid=?', (tid,))
        scope = r['scope'] or ''
        # 提醒支持范围匹配的在职工程师（不含释放人本人）：弹窗+响铃重新接单
        for u in qall("SELECT id FROM users WHERE role='engineer' AND active=1"):
            if u['id'] != session['uid'] and scope in user_tags(u['id']):
                push_alert(tid, u['id'])
        db().commit()
        return jsonify(ok=True,
                       msg='工单 #%d 已释放（重做），等待支持范围匹配的工程师重新接单' % tid)
    # 管理员重做：未完成的标记已重做；已完成的重新打开并标记已重做
    if r['status'] == 'open':
        q('UPDATE tickets SET redo=1 WHERE id=?', (tid,))
        db().commit()
        return jsonify(ok=True, msg='工单 #%d 已退回重做' % tid)
    q("UPDATE tickets SET status='open', redo=1 WHERE id=?", (tid,))
    # 已完成单重新打开退回处理组：全部成员弹窗+响铃知道要重做
    for uid_m in member_ids(tid):
        push_alert(tid, uid_m)
    db().commit()
    return jsonify(ok=True, msg='工单 #%d 已重新打开并退回重做' % tid)


@app.route('/api/tickets/<int:tid>/archive', methods=['POST'])
@admin_required
def api_ticket_archive(tid):
    r = q1('SELECT * FROM tickets WHERE id=?', (tid,))
    if not r:
        return jsonify(ok=False, msg='工单不存在')
    if r['status'] != 'closed':
        return jsonify(ok=False, msg='只能归档已完成的工单')
    flag = request.form.get('archive') or (request.get_json(silent=True) or {}).get('archive')
    flag = 0 if str(flag) == '0' else 1
    q('UPDATE tickets SET archived=? WHERE id=?', (flag, tid))
    db().commit()
    return jsonify(ok=True, msg='工单 #%d 已%s归档' % (tid, '恢复' if flag == 0 else ''))


@app.route('/api/tickets/<int:tid>', methods=['DELETE'])
@admin_required
def api_ticket_delete(tid):
    r = q1('SELECT id FROM tickets WHERE id=?', (tid,))
    if not r:
        return jsonify(ok=False, msg='工单不存在')
    q('DELETE FROM tickets WHERE id=?', (tid,))
    q('DELETE FROM ticket_helpers WHERE tid=?', (tid,))
    q('DELETE FROM alerts WHERE tid=?', (tid,))
    db().commit()
    try:
        os.remove(os.path.join(SHOT_DIR, '%d.png' % tid))
    except OSError:
        pass
    return jsonify(ok=True, msg='工单 #%d 已删除' % tid)


# ---------------- 工程师管理 ----------------
@app.route('/api/engineers')
@admin_required
def api_engineers():
    return jsonify(engineers=[row_to_user(r) for r in
                              qall("SELECT * FROM users WHERE role='engineer' ORDER BY id")])


@app.route('/api/engineers', methods=['POST'])
@admin_required
def api_engineer_add():
    f = request.form if request.form else (request.json or {})
    username = (f.get('username') or '').strip()
    name = (f.get('name') or '').strip()
    pwd = f.get('password') or DEFAULT_RESET_PWD
    if not username or not name:
        return jsonify(ok=False, msg='用户名和姓名不能为空')
    if q1('SELECT 1 FROM users WHERE username=?', (username,)):
        return jsonify(ok=False, msg='用户名已存在：%s' % username)
    tags = f.get('tags')
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r'[,，]', tags) if t.strip()]
    q("INSERT INTO users(username, password_hash, name, mobile, ext, tags, role)"
      " VALUES(?,?,?,?,?,?,'engineer')",
      (username, generate_password_hash(pwd), name, f.get('mobile') or '',
       f.get('ext') or '', jdump(tags or [])))
    db().commit()
    return jsonify(ok=True, msg='工程师「%s」已添加，初始密码 %s' % (name, pwd))


@app.route('/api/engineers/<int:eid>', methods=['POST'])
@admin_required
def api_engineer_save(eid):
    f = request.form if request.form else (request.json or {})
    r = q1("SELECT * FROM users WHERE id=? AND role='engineer'", (eid,))
    if not r:
        return jsonify(ok=False, msg='工程师不存在')
    tags = f.get('tags')
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r'[,，]', tags) if t.strip()]
    q('UPDATE users SET name=?, mobile=?, ext=?, tags=? WHERE id=?',
      ((f.get('name') or r['name']).strip(), f.get('mobile') or r['mobile'],
       f.get('ext') or r['ext'], jdump(tags if tags is not None else jload(r['tags'], [])),
       eid))
    db().commit()
    return jsonify(ok=True, msg='工程师资料已保存')


@app.route('/api/engineers/<int:eid>/reset_password', methods=['POST'])
@admin_required
def api_engineer_reset_pwd(eid):
    r = q1("SELECT * FROM users WHERE id=? AND role='engineer'", (eid,))
    if not r:
        return jsonify(ok=False, msg='工程师不存在')
    f = request.form if request.form else (request.json or {})
    pwd = f.get('password') or DEFAULT_RESET_PWD
    q('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(pwd), eid))
    db().commit()
    return jsonify(ok=True, msg='工程师「%s」的密码已重置为 %s' % (r['name'] or r['username'], pwd))


@app.route('/api/engineers/<int:eid>', methods=['DELETE'])
@admin_required
def api_engineer_delete(eid):
    r = q1("SELECT * FROM users WHERE id=? AND role='engineer'", (eid,))
    if not r:
        return jsonify(ok=False, msg='工程师不存在')
    cnt = q1('SELECT COUNT(*) AS c FROM tickets WHERE engineer_id=?', (eid,))['c']
    if cnt:
        return jsonify(ok=False, msg='该工程师名下有 %d 张工单记录，请先处理或归档后再删除' % cnt)
    q('DELETE FROM users WHERE id=?', (eid,))
    db().commit()
    return jsonify(ok=True, msg='工程师「%s」已删除' % (r['name'] or r['username']))


# =================================================================
# 二·补、账号管理 / 角色管理 / U 盘管控（新增）
# =================================================================
def role_options():
    """角色下拉：[{name, label, builtin}, ...]"""
    return [{'name': r['name'], 'label': r['label'] or r['name'],
             'builtin': r['builtin']}
            for r in qall('SELECT name, label, builtin FROM roles ORDER BY '
                          'CASE WHEN name="admin" THEN 0 WHEN name="engineer" THEN 1 '
                          'ELSE 2 END, id')]


def account_row(r):
    return {'id': r['id'], 'username': r['username'], 'name': r['name'],
            'mobile': r['mobile'], 'ext': r['ext'], 'role': r['role'],
            'active': r['active'], 'tags': jload(r['tags'], [])}


# ---------------- 账号管理 API（需 account.manage 权限）----------------
def _accounts_sql():
    """非 admin 账号的管理员看不到内置超管 admin 账号。"""
    return ('SELECT * FROM users WHERE username != "admin" ORDER BY id'
            if not is_super_admin() else 'SELECT * FROM users ORDER BY id')


def _can_touch_account(row):
    """禁止其他管理员查看/操作内置超管 admin 账号。"""
    return not (row and row['username'] == 'admin' and not is_super_admin())


@app.route('/api/accounts')
@perm_required('account.manage')
def api_accounts():
    return jsonify(ok=True, accounts=[account_row(r) for r in
                              qall(_accounts_sql())],
                   roles=role_options(), permissions=PERMISSIONS)


@app.route('/api/accounts', methods=['POST'])
@perm_required('account.manage')
def api_account_add():
    f = request.form if request.form else (request.json or {})
    username = (f.get('username') or '').strip()
    name = (f.get('name') or '').strip()
    role = (f.get('role') or 'engineer').strip()
    pwd = f.get('password') or DEFAULT_RESET_PWD
    if not username or not name:
        return jsonify(ok=False, msg='账号和姓名不能为空')
    if not q1('SELECT 1 FROM roles WHERE name=?', (role,)):
        return jsonify(ok=False, msg='角色不存在：%s' % role)
    if q1('SELECT 1 FROM users WHERE username=?', (username,)):
        return jsonify(ok=False, msg='账号已存在：%s' % username)
    tags = f.get('tags')
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r'[,，]', tags) if t.strip()]
    active = 0 if str(f.get('active', '1')) in ('0', 'False', 'false') else 1
    try:
        q('INSERT INTO users(username,password_hash,name,mobile,ext,tags,role,active)'
          ' VALUES(?,?,?,?,?,?,?,?)',
          (username, generate_password_hash(pwd), name, f.get('mobile') or '',
           f.get('ext') or '', jdump(tags or []), role, active))
        db().commit()
    except Exception as e:
        return jsonify(ok=False, msg='添加失败：%s' % e)
    return jsonify(ok=True, msg='账号「%s」已添加（角色 %s，初始密码 %s）'
                   % (name, role, pwd))


@app.route('/api/accounts/<int:uid>', methods=['POST'])
@perm_required('account.manage')
def api_account_save(uid):
    f = request.form if request.form else (request.json or {})
    r = q1('SELECT * FROM users WHERE id=?', (uid,))
    if not r or not _can_touch_account(r):
        return jsonify(ok=False, msg='账号不存在')
    # 保护内置超管账号 admin：不可改角色、不可停用
    if r['username'] == 'admin':
        if f.get('role') and f.get('role') != 'admin':
            return jsonify(ok=False, msg='内置超管 admin 不可更改角色')
        if 'active' in f and str(f.get('active')) in ('0', 'False', 'false'):
            return jsonify(ok=False, msg='内置超管 admin 不可停用')
    role = (f.get('role') or r['role']).strip()
    if not q1('SELECT 1 FROM roles WHERE name=?', (role,)):
        return jsonify(ok=False, msg='角色不存在：%s' % role)
    tags = f.get('tags')
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r'[,，]', tags) if t.strip()]
    sets = ['name=?', 'mobile=?', 'ext=?', 'tags=?', 'role=?']
    args = [(f.get('name') or r['name']).strip(), f.get('mobile') or r['mobile'],
            f.get('ext') or r['ext'],
            jdump(tags if tags is not None else jload(r['tags'], [])), role]
    if 'active' in f:
        sets.append('active=?')
        args.append(0 if str(f.get('active')) in ('0', 'False', 'false') else 1)
    args.append(uid)
    q('UPDATE users SET %s WHERE id=?' % ','.join(sets), args)
    db().commit()
    return jsonify(ok=True, msg='账号资料已保存')


@app.route('/api/accounts/<int:uid>/reset_password', methods=['POST'])
@perm_required('account.manage')
def api_account_reset_pwd(uid):
    r = q1('SELECT * FROM users WHERE id=?', (uid,))
    if not r or not _can_touch_account(r):
        return jsonify(ok=False, msg='账号不存在')
    f = request.form if request.form else (request.json or {})
    pwd = f.get('password') or DEFAULT_RESET_PWD
    if len(pwd) < 6:
        return jsonify(ok=False, msg='密码至少 6 位')
    q('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(pwd), uid))
    db().commit()
    return jsonify(ok=True, msg='账号「%s」的密码已重置' % (r['name'] or r['username']))


@app.route('/api/accounts/<int:uid>', methods=['DELETE'])
@perm_required('account.manage')
def api_account_delete(uid):
    r = q1('SELECT * FROM users WHERE id=?', (uid,))
    if not r or not _can_touch_account(r):
        return jsonify(ok=False, msg='账号不存在')
    if r['username'] == 'admin' or uid == session.get('uid'):
        return jsonify(ok=False, msg='不能删除内置超管或当前登录账号')
    cnt = q1('SELECT COUNT(*) AS c FROM tickets WHERE engineer_id=?', (uid,))['c']
    if cnt:
        return jsonify(ok=False, msg='该账号名下有 %d 张工单，不能删除' % cnt)
    q('DELETE FROM users WHERE id=?', (uid,))
    db().commit()
    return jsonify(ok=True, msg='账号「%s」已删除' % (r['name'] or r['username']))


# ---------------- 角色管理 API（需 role.manage 权限）----------------
@app.route('/api/roles')
@perm_required('role.manage')
def api_roles():
    roles = []
    for r in qall('SELECT * FROM roles ORDER BY builtin DESC, id'):
        roles.append({'id': r['id'], 'name': r['name'], 'label': r['label'],
                      'perms': jload(r['perms'], []), 'builtin': r['builtin'],
                      'user_count': q1('SELECT COUNT(*) AS c FROM users WHERE role=?',
                                       (r['name'],))['c']})
    return jsonify(ok=True, roles=roles,
                   permissions=[{'id': p, 'label': lab} for p, lab in PERMISSIONS])


@app.route('/api/roles', methods=['POST'])
@perm_required('role.manage')
def api_role_add():
    f = request.form if request.form else (request.json or {})
    name = (f.get('name') or '').strip()
    label = (f.get('label') or '').strip()
    perms = f.get('perms') or []
    if isinstance(perms, str):
        perms = [p.strip() for p in re.split(r'[,，]', perms) if p.strip()]
    if not name or not label:
        return jsonify(ok=False, msg='角色标识和显示名不能为空')
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', name):
        return jsonify(ok=False, msg='角色标识只能用字母、数字、下划线，且以字母开头')
    if q1('SELECT 1 FROM roles WHERE name=?', (name,)):
        return jsonify(ok=False, msg='角色标识已存在：%s' % name)
    unknown = [p for p in perms if p not in PERMISSION_IDS]
    if unknown:
        return jsonify(ok=False, msg='未知权限点：%s' % '、'.join(unknown))
    # U 盘管控权限点仅 admin 账号可授予
    if not is_super_admin():
        perms = [p for p in perms if p != 'usb.manage']
    q('INSERT INTO roles(name,label,perms,builtin) VALUES(?,?,?,0)',
      (name, label, jdump(perms)))
    db().commit()
    return jsonify(ok=True, msg='角色「%s」已添加' % label)


@app.route('/api/roles/<int:rid>', methods=['POST'])
@perm_required('role.manage')
def api_role_save(rid):
    f = request.form if request.form else (request.json or {})
    r = q1('SELECT * FROM roles WHERE id=?', (rid,))
    if not r:
        return jsonify(ok=False, msg='角色不存在')
    label = (f.get('label') or r['label']).strip()
    perms = f.get('perms')
    if isinstance(perms, str):
        perms = [p.strip() for p in re.split(r'[,，]', perms) if p.strip()]
    if perms is None:
        perms = jload(r['perms'], [])
    unknown = [p for p in perms if p not in PERMISSION_IDS]
    if unknown:
        return jsonify(ok=False, msg='未知权限点：%s' % '、'.join(unknown))
    # U 盘管控权限点仅 admin 账号可授予；其他管理员保存时保持原状
    if not is_super_admin():
        old_perms = jload(r['perms'], [])
        perms = [p for p in perms if p != 'usb.manage']
        if 'usb.manage' in old_perms:
            perms.append('usb.manage')
    # 内置 admin 角色不允许清空权限（保底）
    if r['name'] == 'admin' and not perms:
        return jsonify(ok=False, msg='内置超管角色必须保留全部权限')
    if r['name'] == 'admin':
        perms = PERMISSION_IDS[:]
    q('UPDATE roles SET label=?, perms=? WHERE id=?', (label, jdump(perms), rid))
    db().commit()
    return jsonify(ok=True, msg='角色「%s」已保存' % label)


@app.route('/api/roles/<int:rid>', methods=['DELETE'])
@perm_required('role.manage')
def api_role_delete(rid):
    r = q1('SELECT * FROM roles WHERE id=?', (rid,))
    if not r:
        return jsonify(ok=False, msg='角色不存在')
    if r['builtin']:
        return jsonify(ok=False, msg='内置角色不可删除')
    cnt = q1('SELECT COUNT(*) AS c FROM users WHERE role=?', (r['name'],))['c']
    if cnt:
        return jsonify(ok=False, msg='仍有 %d 个账号使用该角色，请先转移后再删除' % cnt)
    q('DELETE FROM roles WHERE id=?', (rid,))
    db().commit()
    return jsonify(ok=True, msg='角色「%s」已删除' % (r['label'] or r['name']))


# ---------------- U 盘管控 API（仅 admin 账号的管理员）----------------
@app.route('/api/usb/terminals')
@super_admin_required
def api_usb_terminals():
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    rows = qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                'ORDER BY last_seen DESC')
    items = []
    for r in rows:
        last_cmd = q1('SELECT action, status, created_at, result_msg FROM usb_commands '
                      'WHERE mac=? ORDER BY id DESC LIMIT 1', (r['mac'],))
        items.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                      'contact': r['contact'], 'cell': r['cell'],
                      'last_seen': r['last_seen'],
                      'online': r['last_seen'] >= cutoff,
                      'usb': ({'action': last_cmd['action'], 'status': last_cmd['status'],
                               'created_at': last_cmd['created_at'],
                               'result_msg': last_cmd['result_msg']}
                              if last_cmd else None)})
    return jsonify(ok=True, terminals=items)


@app.route('/api/usb/command', methods=['POST'])
@super_admin_required
def api_usb_command():
    f = request.form if request.form else (request.json or {})
    mac = parse_mac(f.get('mac'))
    action = (f.get('action') or '').strip()
    if not mac:
        return jsonify(ok=False, msg='缺少目标终端 MAC')
    if action not in ('disable', 'enable'):
        return jsonify(ok=False, msg='指令只能是 disable 或 enable')
    q('INSERT INTO usb_commands(mac, action, status, operator, created_at) '
      'VALUES(?,?,?,?,?)', (mac, action, 'pending', session.get('username', ''), now_str()))
    db().commit()
    return jsonify(ok=True, msg='已下发「%s」指令到终端 %s（轮询后生效）'
                   % ('禁用 U 盘' if action == 'disable' else '恢复 U 盘', mac))


@app.route('/api/usb/log')
@super_admin_required
def api_usb_log():
    n = min(int(_form_val('limit', 50) or 50), 200)
    rows = qall('SELECT * FROM usb_commands ORDER BY id DESC LIMIT %d' % n)
    return jsonify(ok=True, log=[dict(r) for r in rows])


@app.route('/api/usb/log/clear', methods=['POST'])
@super_admin_required
def api_usb_log_clear():
    """清除全部 U 盘指令记录（仅 admin 账号）；不影响终端当前状态与期望状态。"""
    cnt = q1('SELECT COUNT(*) AS c FROM usb_commands')['c']
    q('DELETE FROM usb_commands')
    db().commit()
    return jsonify(ok=True, msg='已清除 %d 条指令记录' % cnt)


@app.route('/api/usb/pending/<mac>')
def api_usb_pending(mac):
    """报修端轮询领取待执行指令（凭 MAC，无需登录）。领取即标记 sent 防重复；
    sent 超过 5 分钟未回报视为终端当时不在线，重新下发。"""
    mac = parse_mac(mac)
    if not mac:
        return jsonify(cmd=None)
    touch_heartbeat(mac, request.remote_addr or '')
    cutoff = (datetime.now() - timedelta(minutes=5)).strftime(TIME_FMT)
    r = q1("SELECT * FROM usb_commands WHERE mac=? AND "
           "(status='pending' OR (status='sent' AND created_at<=?)) "
           'ORDER BY id LIMIT 1', (mac, cutoff))
    if not r:
        return jsonify(cmd=None)
    q("UPDATE usb_commands SET status='sent' WHERE id=?", (r['id'],))
    db().commit()
    return jsonify(cmd={'id': r['id'], 'action': r['action']})


@app.route('/api/usb/result', methods=['POST'])
def api_usb_result():
    """报修端回报执行结果（凭 cmd_id + mac 校验，无需登录）。"""
    f = request.form if request.form else (request.json or {})
    try:
        cid = int(f.get('id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg='缺少指令编号')
    r = q1('SELECT * FROM usb_commands WHERE id=?', (cid,))
    if not r:
        return jsonify(ok=False, msg='指令不存在')
    mac = parse_mac(f.get('mac'))
    if mac and mac != r['mac']:
        return jsonify(ok=False, msg='MAC 不匹配')
    ok = str(f.get('ok', '1')) in ('1', 'True', 'true')
    status = 'done' if ok else 'failed'
    q('UPDATE usb_commands SET status=?, result_at=?, result_msg=? WHERE id=?',
      (status, now_str(), str(f.get('msg') or '')[:300], cid))
    db().commit()
    return jsonify(ok=True)


# ---------------- WFP 端口流量管控 API（仅 admin 账号）----------------
def _port_rules_of(mac):
    r = q1('SELECT rules, updated_at FROM port_rules WHERE mac=?', (mac,))
    if not r:
        return [], ''
    try:
        return json.loads(r['rules'] or '[]'), r['updated_at'] or ''
    except Exception:
        return [], r['updated_at'] or ''


@app.route('/api/port/terminals')
@super_admin_required
def api_port_terminals():
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    rows = qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                'ORDER BY last_seen DESC')
    items = []
    for r in rows:
        rules, updated_at = _port_rules_of(r['mac'])
        items.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                      'contact': r['contact'], 'cell': r['cell'],
                      'last_seen': r['last_seen'],
                      'online': r['last_seen'] >= cutoff,
                      'rules': rules, 'rules_at': updated_at})
    return jsonify(ok=True, terminals=items)


@app.route('/api/port/command', methods=['POST'])
@super_admin_required
def api_port_command():
    f = request.form if request.form else (request.json or {})
    mac = parse_mac(f.get('mac'))
    action = (f.get('action') or '').strip().lower()
    direction = (f.get('direction') or 'both').strip().lower()
    proto = (f.get('proto') or 'any').strip().lower()
    port = 0
    if action in ('block', 'unblock'):
        try:
            port = int(f.get('port'))
        except (TypeError, ValueError):
            return jsonify(ok=False, msg='请填写有效端口（1~65535）')
        if not (1 <= port <= 65535):
            return jsonify(ok=False, msg='端口需在 1~65535 之间')
    elif action == 'list':
        pass
    else:
        return jsonify(ok=False, msg='指令只能是 block / unblock / list')
    if direction not in ('in', 'out', 'both', 'all'):
        return jsonify(ok=False, msg='方向无效')
    if proto not in ('tcp', 'udp', 'any', 'all'):
        return jsonify(ok=False, msg='协议无效')
    if action == 'block':
        # 封禁必须用具体方向/协议
        direction = 'both' if direction == 'all' else direction
        proto = 'any' if proto == 'all' else proto
    if not mac:
        return jsonify(ok=False, msg='缺少目标终端 MAC')
    q('INSERT INTO port_commands(mac, action, port, direction, proto, status, operator, created_at) '
      'VALUES(?,?,?,?,?,?,?,?)', (mac, action, port, direction, proto, 'pending',
                                 session.get('username', ''), now_str()))
    db().commit()
    label = {'block': '封禁端口 %d' % port, 'unblock': '解封端口 %d' % port,
             'list': '刷新生效规则'}[action]
    return jsonify(ok=True, msg='已下发「%s」指令到终端 %s（轮询后生效）' % (label, mac))


@app.route('/api/port/log')
@super_admin_required
def api_port_log():
    n = min(int(_form_val('limit', 50) or 50), 200)
    rows = qall('SELECT * FROM port_commands ORDER BY id DESC LIMIT %d' % n)
    return jsonify(ok=True, log=[dict(r) for r in rows])


@app.route('/api/port/log/clear', methods=['POST'])
@super_admin_required
def api_port_log_clear():
    """清除全部端口指令记录（仅 admin 账号）；不影响终端当前 WFP 封禁状态。"""
    cnt = q1('SELECT COUNT(*) AS c FROM port_commands')['c']
    q('DELETE FROM port_commands')
    db().commit()
    return jsonify(ok=True, msg='已清除 %d 条端口指令记录' % cnt)


@app.route('/api/port/pending/<mac>')
def api_port_pending(mac):
    """报修端轮询领取待执行指令（凭 MAC，无需登录）。"""
    mac = parse_mac(mac)
    if not mac:
        return jsonify(cmd=None)
    touch_heartbeat(mac, request.remote_addr or '')
    cutoff = (datetime.now() - timedelta(minutes=5)).strftime(TIME_FMT)
    r = q1("SELECT * FROM port_commands WHERE mac=? AND "
           "(status='pending' OR (status='sent' AND created_at<=?)) "
           'ORDER BY id LIMIT 1', (mac, cutoff))
    if not r:
        return jsonify(cmd=None)
    q("UPDATE port_commands SET status='sent' WHERE id=?", (r['id'],))
    db().commit()
    return jsonify(cmd={'id': r['id'], 'action': r['action'], 'port': r['port'],
                        'direction': r['direction'], 'proto': r['proto']})


@app.route('/api/port/result', methods=['POST'])
def api_port_result():
    """报修端回报执行结果（凭 cmd_id + mac 校验，无需登录）。"""
    f = request.form if request.form else (request.json or {})
    try:
        cid = int(f.get('id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg='缺少指令编号')
    r = q1('SELECT * FROM port_commands WHERE id=?', (cid,))
    if not r:
        return jsonify(ok=False, msg='指令不存在')
    mac = parse_mac(f.get('mac'))
    if mac and mac != r['mac']:
        return jsonify(ok=False, msg='MAC 不匹配')
    ok = str(f.get('ok', '1')) in ('1', 'True', 'true')
    status = 'done' if ok else 'failed'
    q('UPDATE port_commands SET status=?, result_at=?, result_msg=? WHERE id=?',
      (status, now_str(), str(f.get('msg') or '')[:300], cid))
    db().commit()
    return jsonify(ok=True)


@app.route('/api/port/rules_report', methods=['POST'])
def api_port_rules_report():
    """报修端上报当前真实生效的 WFP 封禁规则（凭 MAC，无需登录）。"""
    f = request.form if request.form else (request.json or {})
    mac = parse_mac(f.get('mac'))
    if not mac:
        return jsonify(ok=False, msg='缺少 MAC')
    rules = f.get('rules')
    if isinstance(rules, str):
        try:
            rules = json.loads(rules)
        except Exception:
            rules = []
    if not isinstance(rules, list):
        rules = []
    clean = []
    for x in rules[:200]:
        if not isinstance(x, dict):
            continue
        try:
            p = int(x.get('port'))
            if not (1 <= p <= 65535):
                continue
        except (TypeError, ValueError):
            continue
        clean.append({'port': p, 'direction': x.get('direction') or 'both',
                      'proto': x.get('proto') or 'any'})
    q('INSERT INTO port_rules(mac, rules, updated_at) VALUES(?,?,?) '
      'ON CONFLICT(mac) DO UPDATE SET rules=excluded.rules, updated_at=excluded.updated_at',
      (mac, json.dumps(clean, ensure_ascii=False), now_str()))
    db().commit()
    return jsonify(ok=True)


# ---------------- WFP IP 封禁管控 API（仅 admin 账号）----------------
def _ip_rules_of(mac):
    r = q1('SELECT rules, updated_at FROM ip_rules WHERE mac=?', (mac,))
    if not r:
        return [], ''
    try:
        return json.loads(r['rules'] or '[]'), r['updated_at'] or ''
    except Exception:
        return [], r['updated_at'] or ''


@app.route('/api/ip/terminals')
@super_admin_required
def api_ip_terminals():
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    rows = qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                'ORDER BY last_seen DESC')
    items = []
    for r in rows:
        rules, updated_at = _ip_rules_of(r['mac'])
        items.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                      'contact': r['contact'], 'cell': r['cell'],
                      'last_seen': r['last_seen'],
                      'online': r['last_seen'] >= cutoff,
                      'rules': rules, 'rules_at': updated_at})
    return jsonify(ok=True, terminals=items)


@app.route('/api/ip/command', methods=['POST'])
@super_admin_required
def api_ip_command():
    f = request.form if request.form else (request.json or {})
    mac = parse_mac(f.get('mac'))
    action = (f.get('action') or '').strip().lower()
    direction = (f.get('direction') or 'out').strip().lower()
    proto = (f.get('proto') or 'any').strip().lower()
    ip = ''
    if action in ('block', 'unblock'):
        ip = str(f.get('ip') or '').strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return jsonify(ok=False, msg='请填写有效 IP 地址（IPv4 或 IPv6）')
    elif action == 'list':
        pass
    else:
        return jsonify(ok=False, msg='指令只能是 block / unblock / list')
    if direction not in ('in', 'out', 'both', 'all'):
        return jsonify(ok=False, msg='方向无效')
    if proto not in ('tcp', 'udp', 'any', 'all'):
        return jsonify(ok=False, msg='协议无效')
    if action == 'block':
        direction = 'out' if direction == 'all' else direction
        proto = 'any' if proto == 'all' else proto
    if not mac:
        return jsonify(ok=False, msg='缺少目标终端 MAC')
    q('INSERT INTO ip_commands(mac, action, ip, direction, proto, status, operator, created_at) '
      'VALUES(?,?,?,?,?,?,?,?)', (mac, action, ip, direction, proto, 'pending',
                                 session.get('username', ''), now_str()))
    db().commit()
    label = {'block': '封禁 IP %s' % ip, 'unblock': '解封 IP %s' % ip,
             'list': '刷新生效规则'}[action]
    return jsonify(ok=True, msg='已下发「%s」指令到终端 %s（轮询后生效）' % (label, mac))


@app.route('/api/ip/log')
@super_admin_required
def api_ip_log():
    n = min(int(_form_val('limit', 50) or 50), 200)
    rows = qall('SELECT * FROM ip_commands ORDER BY id DESC LIMIT %d' % n)
    return jsonify(ok=True, log=[dict(r) for r in rows])


@app.route('/api/ip/log/clear', methods=['POST'])
@super_admin_required
def api_ip_log_clear():
    """清除全部 IP 指令记录（仅 admin 账号）；不影响终端当前 WFP 封禁状态。"""
    cnt = q1('SELECT COUNT(*) AS c FROM ip_commands')['c']
    q('DELETE FROM ip_commands')
    db().commit()
    return jsonify(ok=True, msg='已清除 %d 条 IP 指令记录' % cnt)


@app.route('/api/ip/pending/<mac>')
def api_ip_pending(mac):
    """报修端轮询领取待执行 IP 指令（凭 MAC，无需登录）。"""
    mac = parse_mac(mac)
    if not mac:
        return jsonify(cmd=None)
    touch_heartbeat(mac, request.remote_addr or '')
    cutoff = (datetime.now() - timedelta(minutes=5)).strftime(TIME_FMT)
    r = q1("SELECT * FROM ip_commands WHERE mac=? AND "
           "(status='pending' OR (status='sent' AND created_at<=?)) "
           'ORDER BY id LIMIT 1', (mac, cutoff))
    if not r:
        return jsonify(cmd=None)
    q("UPDATE ip_commands SET status='sent' WHERE id=?", (r['id'],))
    db().commit()
    return jsonify(cmd={'id': r['id'], 'action': r['action'], 'ip': r['ip'],
                        'direction': r['direction'], 'proto': r['proto']})


@app.route('/api/ip/result', methods=['POST'])
def api_ip_result():
    """报修端回报 IP 指令执行结果（凭 cmd_id + mac 校验，无需登录）。"""
    f = request.form if request.form else (request.json or {})
    try:
        cid = int(f.get('id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg='缺少指令编号')
    r = q1('SELECT * FROM ip_commands WHERE id=?', (cid,))
    if not r:
        return jsonify(ok=False, msg='指令不存在')
    mac = parse_mac(f.get('mac'))
    if mac and mac != r['mac']:
        return jsonify(ok=False, msg='MAC 不匹配')
    ok = str(f.get('ok', '1')) in ('1', 'True', 'true')
    status = 'done' if ok else 'failed'
    q('UPDATE ip_commands SET status=?, result_at=?, result_msg=? WHERE id=?',
      (status, now_str(), str(f.get('msg') or '')[:300], cid))
    db().commit()
    return jsonify(ok=True)


@app.route('/api/ip/rules_report', methods=['POST'])
def api_ip_rules_report():
    """报修端上报当前真实生效的 WFP IP 封禁规则（凭 MAC，无需登录）。"""
    f = request.form if request.form else (request.json or {})
    mac = parse_mac(f.get('mac'))
    if not mac:
        return jsonify(ok=False, msg='缺少 MAC')
    rules = f.get('rules')
    if isinstance(rules, str):
        try:
            rules = json.loads(rules)
        except Exception:
            rules = []
    if not isinstance(rules, list):
        rules = []
    clean = []
    for x in rules[:200]:
        if not isinstance(x, dict):
            continue
        try:
            ipaddress.ip_address(str(x.get('ip') or ''))
        except ValueError:
            continue
        clean.append({'ip': x.get('ip'), 'direction': x.get('direction') or 'out',
                      'proto': x.get('proto') or 'any'})
    q('INSERT INTO ip_rules(mac, rules, updated_at) VALUES(?,?,?) '
      'ON CONFLICT(mac) DO UPDATE SET rules=excluded.rules, updated_at=excluded.updated_at',
      (mac, json.dumps(clean, ensure_ascii=False), now_str()))
    db().commit()
    return jsonify(ok=True)


# ---------------- 支持范围管理 ----------------
# =================================================================
# 三、网页管理后台
# =================================================================
PAGE_CSS = """
:root{--pri:#1f6fb2;--bd:#d9e2ec;--bg:#f4f6f9}
*{box-sizing:border-box}
body{font-family:'Microsoft YaHei',sans-serif;margin:0;background:var(--bg);color:#243b53;font-size:14px}
nav{background:var(--pri);padding:0 16px;display:flex;align-items:center;gap:2px}
nav .brand{color:#fff;font-weight:bold;margin-right:20px;padding:12px 0}
nav a{color:#cfe3f5;text-decoration:none;padding:12px 14px;display:inline-block}
nav a.on,nav a:hover{background:rgba(255,255,255,.18);color:#fff}
nav .right{margin-left:auto;color:#cfe3f5}
nav .right a{padding:12px 8px}
.wrap{max-width:1180px;margin:18px auto;padding:0 16px}
.card{background:#fff;border:1px solid var(--bd);border-radius:8px;padding:16px;margin-bottom:16px}
.card h3{margin:0 0 12px;font-size:15px}
table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid var(--bd);padding:7px 9px;text-align:left;vertical-align:top}
th{background:#eef3f8;white-space:nowrap}
tr:hover td{background:#f7fafd}
.btn{display:inline-block;border:1px solid var(--pri);background:var(--pri);color:#fff;
     padding:5px 12px;border-radius:5px;cursor:pointer;font-size:13px;text-decoration:none}
.btn.gray{border-color:#90a4b8;background:#90a4b8}
.btn.red{border-color:#d9534f;background:#d9534f}
.btn.green{border-color:#2e8b57;background:#2e8b57}
.btn.sm{padding:3px 8px;font-size:12px}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px}
.b-new{background:#fff3cd;color:#8a6d3b}.b-doing{background:#d9edf7;color:#31708f}
.b-done{background:#dff0d8;color:#3c763d}.b-redo{background:#f8d7da;color:#a94442}
.b-arc{background:#e2e3e5;color:#555}
form.inline{display:inline}
input,select,textarea{font-family:inherit;font-size:13px;padding:6px 8px;border:1px solid var(--bd);
       border-radius:5px}
textarea{width:100%}
.filters input,.filters select{margin-right:8px}
.muted{color:#829ab1;font-size:12px}
.err{color:#d9534f}.ok{color:#2e8b57}
.imgshot{max-width:100%;border:1px solid var(--bd)}
.cols{display:flex;gap:16px;flex-wrap:wrap}.cols>div{flex:1;min-width:320px}
.toast{position:fixed;top:14px;right:14px;background:#243b53;color:#fff;padding:10px 16px;
       border-radius:6px;display:none;z-index:9}
dialog{border:1px solid var(--bd);border-radius:8px;max-width:900px;width:92%}
dialog::backdrop{background:rgba(0,0,0,.45)}
.kv td:first-child{color:#829ab1;width:90px}
.pager a{margin-right:6px}
.site-footer{margin:40px auto 0;padding:22px 16px 30px;text-align:center;
  border-top:1px solid var(--bd);color:#829ab1}
.foot-badge{height:56px;width:auto;display:block;margin:0 auto 8px;opacity:.9}
.foot-copy{font-size:12px;letter-spacing:.3px}
/* 看板统计图表 */
.stats{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:16px}
.stats .card{flex:1;min-width:260px;margin-bottom:0}
.stat-grid{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:16px}
.stat-grid .card{flex:1;min-width:220px;margin-bottom:0}
.donut-wrap{display:flex;align-items:center;gap:18px;justify-content:center}
.donut{width:120px;height:120px;border-radius:50%;flex:none;position:relative}
.donut::after{content:'';position:absolute;inset:26px;background:#fff;border-radius:50%}
.donut-label{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
  font-weight:bold;font-size:18px;z-index:1}
.legend{font-size:12px;line-height:1.9}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
.bar-row{display:flex;align-items:center;gap:8px;margin:7px 0;font-size:12px}
.bar-row .bl{width:74px;text-align:right;color:#5b7186;flex:none;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar-row .bt{display:block;flex:1;background:#eef3f8;border-radius:4px;height:16px;position:relative;overflow:hidden}
.bar-row .bf{display:block;height:100%;background:linear-gradient(90deg,#1f6fb2,#4aa3e0);border-radius:4px;
  transition:width .4s}
.bar-row .bv{width:26px;color:#243b53;flex:none}
.spark{width:100%;height:96px}
.spark .ln{fill:none;stroke:#1f6fb2;stroke-width:2.5}
.spark .ar{fill:rgba(31,111,178,.12)}
.spark .pt{fill:#1f6fb2}
.spark .gl{stroke:#e6edf4;stroke-width:1}
.spark .lb{fill:#829ab1;font-size:10px}
"""

NAV = """
<nav>
  <span class="brand">工单报修系统</span>
  <a href="/" data-page="dash">工单看板</a>
  {% if role == 'admin' %}
  <a href="/archive" data-page="archive">归档查询</a>
  <a href="/terminals" data-page="terminals">终端列表</a>
  {% if can_account %}<a href="/accounts" data-page="accounts">账号管理</a>{% endif %}
  {% if can_role %}<a href="/roles" data-page="roles">角色管理</a>{% endif %}
  {% if can_usb %}<a href="/usb" data-page="usb">U 盘管控</a>{% endif %}
  {% if can_usb %}<a href="/ports" data-page="ports">端口管控</a>{% endif %}
  {% if can_usb %}<a href="/ips" data-page="ips">IP 管控</a>{% endif %}
  {% if role == 'admin' %}<a href="/updates" data-page="updates">自动更新</a>{% endif %}
  {% endif %}
  <span class="right">{{ name }}（{{ role_label }}）
    <a href="#" onclick="changePwd();return false;">改密码</a>
    <a href="/logout">退出</a></span>
</nav>
<div class="toast" id="toast"></div>
<dialog id="pwdDlg"><div class="card" style="margin:0"><h3>修改密码</h3>
 <p><input id="pwOld" type="password" placeholder="原密码" style="width:220px"></p>
 <p><input id="pwNew" type="password" placeholder="新密码（至少6位）" style="width:220px"></p>
 <p><button class="btn" onclick="doChangePwd()">确定</button>
    <button class="btn gray" onclick="document.getElementById('pwdDlg').close()">取消</button></p>
</div></dialog>
<script>
function toast(m, bad){var t=document.getElementById('toast');t.textContent=m;
 t.style.display='block';t.style.background=bad?'#a94442':'#243b53';
 setTimeout(function(){t.style.display='none'},2600);}
async function api(url, opt){opt=opt||{};opt.headers=Object.assign({'X-Requested-With':'fetch'},
 opt.headers||{});
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
   opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);if(r.status===401){location.href='/login';throw new Error('未登录');}
 const d=await r.json().catch(function(){return {ok:false,msg:'响应异常'}});
 if(!d.ok)toast(d.msg||'操作失败',true);else if(d.msg)toast(d.msg);return d;}
function changePwd(){document.getElementById('pwdDlg').showModal();}
async function doChangePwd(){var o=document.getElementById('pwOld').value,
 n=document.getElementById('pwNew').value;
 var d=await api('/api/pass/change',{json:{old:o,new:n}});if(d.ok)
 document.getElementById('pwdDlg').close();}
</script>
"""


# =================================================================
# 自动更新：版本清单 + 检查/下载/上传（客户端只需内网访问服务端）
# =================================================================
def load_update_manifest():
    """读取 updates/manifest.json；不存在或损坏时返回空字典。"""
    try:
        with open(UPDATE_MANIFEST, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_update_manifest(data):
    os.makedirs(UPDATES_DIR, exist_ok=True)
    tmp = UPDATE_MANIFEST + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, UPDATE_MANIFEST)


def _ver_tuple(s):
    """'1.2.3' -> (1,2,3)，用于版本大小比较。"""
    out = []
    for part in str(s or '').split('.'):
        try:
            out.append(int(part))
        except Exception:
            out.append(0)
    return tuple(out)


@app.route('/api/update/check')
def api_update_check():
    """客户端检查更新：?client=notify&ver=1.0.0
    返回 {update:bool, version, url, sha256, size, note}；无需登录（报修端匿名常驻）。"""
    client = (request.args.get('client') or '').strip()
    ver = (request.args.get('ver') or '').strip()
    mf = load_update_manifest()
    item = mf.get(client)
    if not item or not item.get('file'):
        return jsonify(update=False)
    path = os.path.join(UPDATES_DIR, str(item['file']))
    if not os.path.isfile(path):
        return jsonify(update=False)
    latest = str(item.get('version', '0'))
    if _ver_tuple(ver) >= _ver_tuple(latest):
        return jsonify(update=False)
    return jsonify(update=True, version=latest,
                   url='/api/update/download/' + urllib.parse.quote(str(item['file'])),
                   sha256=str(item.get('sha256', '')),
                   size=os.path.getsize(path),
                   note=str(item.get('note', '')))


@app.route('/api/update/download/<path:fname>')
def api_update_download(fname):
    """下载更新包：文件名必须来自清单登记的条目，防目录穿越。"""
    mf = load_update_manifest()
    allowed = {str(v['file']) for v in mf.values() if isinstance(v, dict) and v.get('file')}
    if fname not in allowed:
        return Response('Not Found', status=404)
    path = os.path.join(UPDATES_DIR, fname)
    if not os.path.isfile(path):
        return Response('Not Found', status=404)
    return send_file(path, as_attachment=True, download_name=fname)


@app.route('/api/update/manifest', methods=['GET'])
@admin_required
def api_update_manifest():
    """网页后台读取更新清单。"""
    mf = load_update_manifest()
    out = []
    for key, meta in UPDATE_CLIENTS.items():
        item = mf.get(key) or {}
        out.append({'client': key, 'label': meta['label'],
                    'version': str(item.get('version', '')),
                    'file': str(item.get('file', '')),
                    'size': (os.path.getsize(os.path.join(UPDATES_DIR, str(item['file'])))
                             if item.get('file') and os.path.isfile(
                                 os.path.join(UPDATES_DIR, str(item['file']))) else 0),
                    'sha256': str(item.get('sha256', '')),
                    'note': str(item.get('note', '')),
                    'uploaded_at': str(item.get('uploaded_at', ''))})
    return jsonify(ok=True, items=out, clients=UPDATE_CLIENTS)


@app.route('/api/update/upload', methods=['POST'])
@admin_required
def api_update_upload():
    """网页后台上传新版本 exe：client/version/note + 文件。自动计算 SHA256。"""
    import hashlib
    client = (request.form.get('client') or '').strip()
    version = (request.form.get('version') or '').strip()
    note = (request.form.get('note') or '').strip()
    if client not in UPDATE_CLIENTS:
        return jsonify(ok=False, msg='未知的客户端类型')
    if not version:
        return jsonify(ok=False, msg='请填写版本号')
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify(ok=False, msg='请选择 exe 文件')
    ext = os.path.splitext(f.filename)[1].lower()
    if ext != '.exe':
        return jsonify(ok=False, msg='仅支持 .exe 文件')
    # 统一文件名：<client>_<version>.exe，避免同名覆盖与目录穿越
    safe_ver = re.sub(r'[^0-9A-Za-z._-]', '_', version)
    fname = '%s_%s.exe' % (client, safe_ver)
    path = os.path.join(UPDATES_DIR, fname)
    f.save(path)
    sha = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            sha.update(chunk)
    mf = load_update_manifest()
    mf[client] = {'version': version, 'file': fname, 'sha256': sha.hexdigest(),
                  'note': note, 'uploaded_at': datetime.now().strftime(TIME_FMT)}
    save_update_manifest(mf)
    return jsonify(ok=True, msg='已发布 %s 版本 %s' % (UPDATE_CLIENTS[client]['label'], version))


@app.route('/api/update/delete', methods=['POST'])
@admin_required
def api_update_delete():
    """删除某客户端的更新包与清单条目。"""
    data = request.get_json(silent=True) or {}
    client = (data.get('client') or '').strip()
    if client not in UPDATE_CLIENTS:
        return jsonify(ok=False, msg='未知的客户端类型')
    mf = load_update_manifest()
    item = mf.pop(client, None)
    if item and item.get('file'):
        try:
            os.remove(os.path.join(UPDATES_DIR, str(item['file'])))
        except Exception:
            pass
    save_update_manifest(mf)
    return jsonify(ok=True, msg='已撤销该客户端的更新发布')


@app.route('/_badge.png')
def badge_image():
    """提供金色授权徽标图片（打包后从 _MEIPASS 读取，源码运行从程序目录读取）。"""
    base = getattr(sys, '_MEIPASS', '') or BASE
    path = os.path.join(base, 'yuanli-badge-gold-full-transparent.png')
    try:
        with open(path, 'rb') as f:
            data = f.read()
        return Response(data, mimetype='image/png',
                        headers={'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return Response('', status=404)


FOOTER = """
<div class="site-footer">
  <img src="/_badge.png" alt="YuanLi" class="foot-badge">
  <div class="foot-copy">Copyright © 2026 YuanLi. All rights reserved.</div>
</div>
"""


def page(body, active, title):
    u = current_user()
    role_label = '管理员' if session.get('role') == 'admin' else '工程师'
    nav = render_template_string(
        NAV, role=session.get('role'), name=session.get('name'), role_label=role_label,
        username=session.get('username', ''),
        can_account=has_perm('account.manage'), can_role=has_perm('role.manage'),
        can_usb=(session.get('role') == 'admin' and session.get('username') == 'admin'))
    html = ('<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<title>%s - 工单报修系统</title><style>%s</style></head><body>%s'
            '<div class="wrap">%s</div>%s</body></html>') % (title, PAGE_CSS, nav, body, FOOTER)
    return Response(html, mimetype='text/html')


@app.route('/login', methods=['GET', 'POST'])
def web_login():
    err = ''
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        r = q1('SELECT * FROM users WHERE username=? AND active=1', (username,))
        if r and check_password_hash(r['password_hash'], request.form.get('password') or ''):
            session['uid'] = r['id']
            session['role'] = r['role']
            session['username'] = r['username']
            session['name'] = r['name'] or r['username']
            dest = request.args.get('next') or '/'
            if not dest.startswith('/'):
                dest = '/'
            return redirect(dest)
        err = '账号或密码错误'
    html = ('<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<title>登录 - 工单报修系统</title><style>%s</style></head><body>'
            '<div style="max-width:360px;margin:10%% auto">'
            '<div class="card"><h3 style="text-align:center">工单报修系统</h3>'
            '<form method="post">'
            '<p><input name="username" placeholder="用户名" style="width:100%%" autofocus></p>'
            '<p><input name="password" type="password" placeholder="密码" style="width:100%%"></p>'
            '<p style="color:#d9534f">%s</p>'
            '<p><button class="btn" style="width:100%%;padding:9px">登 录</button></p>'
            '</form></div></div></body></html>') % (PAGE_CSS, err)
    return Response(html, mimetype='text/html')


@app.route('/logout')
def web_logout():
    session.clear()
    return redirect('/login')


STATUS_BADGE = {
    'new': ('b-new', '待处理'), 'doing': ('b-doing', '处理中'),
    'closed': ('b-done', '已完成'), 'redo': ('b-redo', '已重做'),
    'archived': ('b-arc', '已归档'),
}


def ticket_status(r):
    if r['archived']:
        return 'archived'
    if r['status'] == 'closed':
        return 'closed'
    if r['redo']:
        return 'redo'
    return 'doing' if r['engineer_id'] else 'new'


@app.route('/')
@login_required
def web_dash():
    rows = qall('SELECT * FROM tickets WHERE archived=0 ORDER BY id DESC LIMIT 200')
    groups = {'new': [], 'doing': [], 'redo': [], 'closed': []}
    for r in rows:
        brief = row_to_ticket_brief(r)
        if session['role'] != 'admin' and brief['engineer_id'] != session['uid']:
            continue
        groups[ticket_status(r)].append(brief)
    body_tpl = """
<div id="statsRoot"></div>
<div class="cols">
 <div class="card"><h3>待处理（{{ g['new']|length }}）</h3><div id="t_new"></div></div>
 <div class="card"><h3>处理中（{{ g['doing']|length }}）</h3><div id="t_doing"></div></div>
</div>
<div class="cols">
 <div class="card"><h3>已重做（{{ g['redo']|length }}）</h3><div id="t_redo"></div></div>
 <div class="card"><h3>最近完成（{{ g['closed']|length }}）</h3><div id="t_closed"></div></div>
</div>
<dialog id="dlg"><div id="dlgBody"></div></dialog>
<script>
function renderStats(){
 var all=[].concat(DATA.new||[],DATA.doing||[],DATA.redo||[],DATA.closed||[]);
 var cnt={new:(DATA.new||[]).length,doing:(DATA.doing||[]).length,
          redo:(DATA.redo||[]).length,closed:(DATA.closed||[]).length};
 var total=all.length;
 // --- 状态占比环形图 ---
 var cmap={new:'#f0ad4e',doing:'#5bc0de',redo:'#d9534f',closed:'#5cb85c'};
 var cname={new:'待处理',doing:'处理中',redo:'已重做',closed:'已完成'};
 var acc=0,segs=[];
 ['new','doing','redo','closed'].forEach(function(k){
   var p=total?cnt[k]/total*100:0;
   if(p>0)segs.push(cmap[k]+' '+acc.toFixed(2)+'% '+(acc+p).toFixed(2)+'%');
   acc+=p;});
 var donut=segs.length?('conic-gradient('+segs.join(',')+')'):'#eef3f8';
 var legend=['new','doing','redo','closed'].map(function(k){
   return '<div><i style="background:'+cmap[k]+'"></i>'+cname[k]+'　<b>'+cnt[k]+'</b></div>';}).join('');
 // --- 近7天趋势 ---
 var days=[],byday={};
 for(var i=6;i>=0;i--){var d=new Date();d.setDate(d.getDate()-i);
   var key=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
   days.push(key);byday[key]=0;}
 all.forEach(function(t){var d=(t.at||'').slice(0,10);if(d in byday)byday[d]++;});
 var vals=days.map(function(k){return byday[k];});
 var maxv=Math.max.apply(null,vals.concat([1]));
 var W=280,H=96,pad=18,x0=26,y0=8,ph=H-28;
 function px(i){return x0+(W-x0-8)*(days.length===1?0:i/(days.length-1));}
 function py(v){return y0+ph-(v/maxv)*ph;}
 var pts=vals.map(function(v,i){return px(i)+','+py(v);});
 var poly=pts.join(' ');
 var area='M'+px(0)+','+(y0+ph)+' L'+pts.join(' L')+' L'+px(days.length-1)+','+(y0+ph)+' Z';
 var glines=[0,.5,1].map(function(f){var y=y0+ph-f*ph;
   return '<line class="gl" x1="'+x0+'" y1="'+y+'" x2="'+(W-8)+'" y2="'+y+'"/>'+
          '<text class="lb" x="0" y="'+(y+3)+'">'+Math.round(maxv*f)+'</text>';}).join('');
 var dots=vals.map(function(v,i){return '<circle class="pt" cx="'+px(i)+'" cy="'+py(v)+'" r="2.5"><title>'+
   days[i]+'：'+v+' 单</title></circle>';}).join('');
 var xlabels=days.map(function(k,i){return (i%2===0)?('<text class="lb" x="'+(px(i)-10)+'" y="'+(H-2)+'">'+
   k.slice(5)+'</text>'):'';}).join('');
 var spark='<svg class="spark" viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none">'+
   glines+'<path class="ar" d="'+area+'"/><polyline class="ln" points="'+poly+'"/>'+dots+xlabels+'</svg>';
 // --- 故障类型 Top6 ---
 var byscope={};all.forEach(function(t){var s=t.scope||'未分类';byscope[s]=(byscope[s]||0)+1;});
 var sarr=Object.keys(byscope).map(function(k){return [k,byscope[k]];})
   .sort(function(a,b){return b[1]-a[1];}).slice(0,6);
 var smax=sarr.length?sarr[0][1]:1;
 var sbars=sarr.length?sarr.map(function(x){
   return '<div class="bar-row"><span class="bl" title="'+esc(x[0])+'">'+esc(x[0])+'</span>'+
     '<span class="bt"><span class="bf" style="width:'+(x[1]/smax*100)+'%"></span></span>'+
     '<span class="bv">'+x[1]+'</span></div>';}).join(''):'<div class="muted">暂无数据</div>';
 // --- 工程师工单量 Top6 ---
 var byeng={};all.forEach(function(t){(t.engineer||'').split('、').forEach(function(n){
   n=(n||'').trim();if(n)byeng[n]=(byeng[n]||0)+1;});});
 var earr=Object.keys(byeng).map(function(k){return [k,byeng[k]];})
   .sort(function(a,b){return b[1]-a[1];}).slice(0,6);
 var emax=earr.length?earr[0][1]:1;
 var ebars=earr.length?earr.map(function(x){
   return '<div class="bar-row"><span class="bl" title="'+esc(x[0])+'">'+esc(x[0])+'</span>'+
     '<span class="bt"><span class="bf" style="width:'+(x[1]/emax*100)+'%"></span></span>'+
     '<span class="bv">'+x[1]+'</span></div>';}).join(''):'<div class="muted">暂无数据</div>';
 document.getElementById('statsRoot').innerHTML=
  '<div class="stat-grid">'+
   '<div class="card"><h3>工单总览</h3><div class="stats" style="margin:0">'+
     '<div style="flex:1;text-align:center"><div style="font-size:34px;font-weight:bold;color:#1f6fb2">'+total+'</div>'+
     '<div class="muted">当前工单总数</div></div></div>'+
     '<div class="donut-wrap"><div class="donut" style="background:'+donut+'">'+
       '<span class="donut-label">'+total+'</span></div><div class="legend">'+legend+'</div></div></div>'+
   '<div class="card"><h3>近 7 天工单趋势</h3>'+spark+'</div>'+
  '</div>'+
  '<div class="stat-grid">'+
   '<div class="card"><h3>故障类型分布（Top 6）</h3>'+sbars+'</div>'+
   '<div class="card"><h3>工程师工单量（Top 6）</h3>'+ebars+'</div>'+
  '</div>';}
function trows(list, kind){
 var h='<table><tr><th>#</th><th>故障类型</th><th>问题</th><th>联系</th><th>工程师</th>'
     +'<th>时间</th><th>操作</th></tr>';
 list.forEach(function(t){
  h+='<tr><td>'+t.id+'</td><td>'+t.scope+'</td><td style="max-width:260px">'+esc(t.ask)+'</td>'
    +'<td>'+esc(t.contact)+'<br><span class="muted">'+esc(t.cell)+'</span></td>'
    +'<td>'+esc(t.engineer||'')+'</td><td class="muted">'+t.at+'</td><td>'
    +acts(t, kind)+'</td></tr>';});
 return h+'</table>';}
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function acts(t, kind){
 var a='';
 if(t.open===1){
   if(!t.engineer_id)a+='<button class="btn sm green" onclick="doAct('+t.id+',\\'accept\\')">接单</button> ';
   a+='<button class="btn sm" onclick="showTicket('+t.id+')">详情</button> ';
   if(t.engineer_id){
     {% if role == 'admin' %}a+='<button class="btn sm gray" onclick="showAssign('+t.id+')">改派</button> ';{% endif %}
     a+='<button class="btn sm green" onclick="showClose('+t.id+')">完成</button> ';
     {% if role == 'admin' %}a+='<button class="btn sm gray" onclick="doAct('+t.id+',\\'redo\\')">重做</button> ';{% endif %}
   }
   {% if role == 'admin' %}a+='<button class="btn sm red" onclick="doDel('+t.id+')">删除</button>';{% endif %}
 } else {
   a+='<button class="btn sm" onclick="showTicket('+t.id+')">详情</button> ';
   {% if role == 'admin' %}a+='<button class="btn sm gray" onclick="doArchive('+t.id+',1)">归档</button>';{% endif %}
 }
 return a;}
async function doAct(id, action, extra){
 var d=await api('/api/tickets/'+id+'/action',{json:Object.assign({action:action},extra||{})});
 if(d.ok)location.reload();}
async function doDel(id){
 if(!confirm('确定删除工单 #'+id+' 吗？删除后不可恢复！'))return;
 var d=await api('/api/tickets/'+id,{method:'DELETE'});if(d.ok)location.reload();}
async function doArchive(id, flag){
 var d=await api('/api/tickets/'+id+'/archive',{json:{archive:flag}});if(d.ok)location.reload();}
function showAssign(id){
 var h='<div class="card"><h3>改派工单 #'+id+'</h3><p><select id="asUid"></select></p>'
   +'<p><button class="btn" onclick="doAssign('+id+')">确定</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;
 document.getElementById('dlg').showModal();
 api('/api/tickets/'+id).then(function(d){
   var sel=document.getElementById('asUid');
   d.it_options.forEach(function(o){var op=document.createElement('option');
     op.value=o[0];op.textContent=o[1];sel.appendChild(op);});});}
async function doAssign(id){
 var uid=document.getElementById('asUid').value;
 await doAct(id,'assign',{it_uid:uid});}
function showClose(id){
 var h='<div class="card"><h3>完成工单 #'+id+'</h3>'
   +'<p>回复内容（报修人客户端会显示）：</p>'
   +'<textarea id="clAck" rows="5"></textarea>'
   +'<p><button class="btn green" onclick="doAct('+id+',\\'close\\',{ack:document.getElementById(\\'clAck\\').value})">确定完成</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;
 document.getElementById('dlg').showModal();}
async function showTicket(id){
 var d=await api('/api/tickets/'+id);
 var img=d.img_b64?('<img class="imgshot" src="data:image/png;base64,'+d.img_b64+'">'):'（无截图）';
 var h='<div class="card"><h3>工单 #'+d.id+'（'+d.scope+'）'
   +'<span class="muted">'+d.at+'</span></h3>'
   +'<table class="kv"><tr><td>联系人</td><td>'+esc(d.contact)+' '+esc(d.cell)+'</td></tr>'
   +'<tr><td>终端</td><td class="muted">mac '+d.mac+(d.rustdesk_id?(' · 远程ID '+d.rustdesk_id):'')+'</td></tr>'
   +((d.fields||[]).map(function(f){return '<tr><td>'+esc(f[0])+'</td><td>'+esc(f[1])+'</td></tr>';}).join(''))
   +'<tr><td>工程师</td><td>'+esc(d.engineer||'未接单')+'</td></tr>'
   +'<tr><td>问题</td><td>'+esc(d.ask)+'</td></tr>'
   +(d.ack?('<tr><td>回复</td><td>'+esc(d.ack)+'<br><span class="muted">'+d.rat+'</span></td></tr>'):'')
   +'</table><p>'+img+'</p>'
   +(d.open===1?'<p><button class="btn green" onclick="document.getElementById(\\'dlg\\').close();showClose('+id+')">完成工单</button>':'')
   +'<button class="btn gray" onclick="document.getElementById(\\'dlg\\').close()">关闭</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;
 document.getElementById('dlg').showModal();}
document.querySelectorAll('nav a').forEach(function(a){
 if(a.dataset.page==='{{ active }}')a.className='on';});
trows(DATA.new,'new');trows(DATA.doing,'doing');trows(DATA.redo,'redo');trows(DATA.closed,'closed');
renderStats();
</script>
"""
    from json import dumps as _dumps
    body = render_template_string(
        body_tpl.replace("trows(DATA.new,'new');trows(DATA.doing,'doing');"
                         "trows(DATA.redo,'redo');trows(DATA.closed,'closed');",
                         'trows(DATA.new,"new");trows(DATA.doing,"doing");'
                         'trows(DATA.redo,"redo");trows(DATA.closed,"closed");'),
        g=groups, role=session.get('role'), active='dash')
    # 注入各分组数据（DATA.xxx 由页面 JS 使用）
    data_js = ('<script>var DATA=%s;</script>' %
               _dumps({k: [dict(x) for x in v] for k, v in groups.items()},
                      ensure_ascii=False))
    body = body.replace('<dialog id="dlg">', data_js + '<dialog id="dlg">')
    return page(body, 'dash', '工单看板')


@app.route('/archive')
@admin_required
def web_archive():
    f_scope = request.args.get('scope', '')
    f_eng = request.args.get('eng', '')
    f_d1 = request.args.get('d1', '')
    f_d2 = request.args.get('d2', '')
    f_kw = request.args.get('kw', '').strip()
    f_st = request.args.get('st', 'all')       # all / closed / archived
    f_pg = max(1, _to_int(request.args.get('page'), 1))
    PER = 50

    where, args = ['1=1'], []
    st_where = {"all": "(status='closed')",
                "closed": "(status='closed' AND archived=0)",
                "archived": "(status='closed' AND archived=1)"}[f_st]
    where.append(st_where)
    if f_scope:
        where.append('scope=?'); args.append(f_scope)
    if f_eng:
        where.append('engineer_id=?'); args.append(int(f_eng) if f_eng.isdigit() else -1)
    if f_d1:
        where.append('at>=?'); args.append(f_d1 + ' 00:00:00')
    if f_d2:
        where.append('at<=?'); args.append(f_d2 + ' 23:59:59')
    if f_kw:
        where.append('(ask LIKE ? OR contact LIKE ? OR cell LIKE ? OR mac LIKE ? OR '
                     'ack LIKE ? OR rustdesk_id LIKE ?)')
        like = '%' + f_kw + '%'
        args += [like] * 6
    wsql = ' AND '.join(where)
    total = q1('SELECT COUNT(*) AS c FROM tickets WHERE %s' % wsql, args)['c']
    rows = qall('SELECT * FROM tickets WHERE %s ORDER BY id DESC LIMIT ? OFFSET ?'
                % wsql, args + [PER, (f_pg - 1) * PER])
    engs = qall("SELECT id,name FROM users WHERE role='engineer' ORDER BY id")
    scopes = [s for s, _ in engineer_scope_list()]
    body_tpl = """
<div class="card"><h3>归档 / 历史工单查询</h3>
<form class="filters" method="get">
 <input type="date" name="d1" value="{{ d1 }}"> 至 <input type="date" name="d2" value="{{ d2 }}">
 <select name="scope"><option value="">全部类型</option>
  {% for s in scopes %}<option value="{{ s }}" {{ 'selected' if s==f_scope }}>{{ s }}</option>{% endfor %}</select>
 <select name="eng"><option value="">全部工程师</option>
  {% for e in engs %}<option value="{{ e['id'] }}" {{ 'selected' if e['id']|string==f_eng }}>{{ e['name'] }}</option>{% endfor %}</select>
 <select name="st">
  <option value="all" {{ 'selected' if f_st=='all' }}>全部（含已归档）</option>
  <option value="closed" {{ 'selected' if f_st=='closed' }}>未归档</option>
  <option value="archived" {{ 'selected' if f_st=='archived' }}>仅已归档</option></select>
 <input name="kw" value="{{ kw }}" placeholder="关键字：问题/联系人/电话/mac/远程ID/回复" style="width:250px">
 <button class="btn">查询</button>
 <a class="btn gray" href="/archive/export.csv?{{ request.query_string.decode() }}">导出 CSV</a>
</form></div>
<div class="card"><h3>共 {{ total }} 条</h3>
<table><tr><th>#</th><th>状态</th><th>故障类型</th><th>问题</th><th>联系人</th><th>工程师</th>
<th>回复</th><th>报修时间</th><th>完成时间</th><th>操作</th></tr>
{% for t in rows %}
<tr>
 <td>{{ t['id'] }}</td>
 <td>{% set st = ticket_status(t) %}<span class="badge {{ sb[st][0] }}">{{ sb[st][1] }}</span></td>
 <td>{{ t['scope'] }}</td>
 <td style="max-width:240px">{{ t['ask'] }}</td>
 <td>{{ t['contact'] }}<br><span class="muted">{{ t['cell'] }}</span></td>
 <td>{{ eng_name(t['engineer_id']) }}</td>
 <td style="max-width:200px"><span class="muted">{{ t['ack'] }}</span></td>
 <td class="muted">{{ t['at'] }}</td>
 <td class="muted">{{ t['rat'] }}</td>
 <td>
  <a class="btn sm" href="#" onclick="showTicket({{ t['id'] }});return false;">详情</a>
  {% if t['archived'] %}<button class="btn sm gray" onclick="doArchive({{ t['id'] }},0)">恢复</button>
  {% else %}<button class="btn sm gray" onclick="doArchive({{ t['id'] }},1)">归档</button>{% endif %}
  <button class="btn sm red" onclick="doDel({{ t['id'] }})">删除</button>
 </td>
</tr>
{% endfor %}
{% if not rows %}<tr><td colspan="10" class="muted">没有符合条件的工单</td></tr>{% endif %}
</table>
<p class="pager">
 {% if page > 1 %}<a class="btn sm gray" href="?{{ qs }}&page={{ page-1 }}">上一页</a>{% endif %}
 {% if page*50 < total %}<a class="btn sm gray" href="?{{ qs }}&page={{ page+1 }}">下一页</a>{% endif %}
</p></div>
<dialog id="dlg"><div id="dlgBody"></div></dialog>
<script>
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
async function api(url, opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
   opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);const d=await r.json().catch(function(){return{ok:false,msg:'响应异常'}});
 var t=document.getElementById('toast');
 if(!t){t=document.createElement('div');t.id='toast';t.className='toast';document.body.appendChild(t);}
 t.textContent=d.msg||'';t.style.display='block';
 setTimeout(function(){t.style.display='none'},2500);return d;}
async function doDel(id){
 if(!confirm('确定删除工单 #'+id+' 吗？删除后不可恢复！'))return;
 var d=await api('/api/tickets/'+id,{method:'DELETE'});if(d.ok)location.reload();}
async function doArchive(id, flag){
 var d=await api('/api/tickets/'+id+'/archive',{json:{archive:flag}});if(d.ok)location.reload();}
async function showTicket(id){
 var d=await api('/api/tickets/'+id);
 var img=d.img_b64?('<img class="imgshot" src="data:image/png;base64,'+d.img_b64+'">'):'（无截图）';
 var h='<div class="card"><h3>工单 #'+d.id+'（'+d.scope+'）<span class="muted">'+d.at+'</span></h3>'
   +'<table class="kv"><tr><td>联系人</td><td>'+esc(d.contact)+' '+esc(d.cell)+'</td></tr>'
   +'<tr><td>终端</td><td class="muted">mac '+d.mac+(d.rustdesk_id?(' · 远程ID '+d.rustdesk_id):'')+'</td></tr>'
   +((d.fields||[]).map(function(f){return '<tr><td>'+esc(f[0])+'</td><td>'+esc(f[1])+'</td></tr>';}).join(''))
   +'<tr><td>工程师</td><td>'+esc(d.engineer||'未接单')+'</td></tr>'
   +'<tr><td>问题</td><td>'+esc(d.ask)+'</td></tr>'
   +(d.ack?('<tr><td>回复</td><td>'+esc(d.ack)+'<br><span class="muted">'+d.rat+'</span></td></tr>'):'')
   +'</table><p>'+img+'</p>'
   +'<p><button class="btn gray" onclick="document.getElementById(\\'dlg\\').close()">关闭</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;
 document.getElementById('dlg').showModal();}
document.querySelectorAll('nav a').forEach(function(a){
 if(a.dataset.page==='archive')a.className='on';});
</script>
"""
    qs = request.query_string.decode()
    eng_map = {e['id']: e['name'] for e in engs}

    def eng_name(uid):
        return eng_map.get(uid, '') if uid else ''
    body = render_template_string(
        body_tpl, d1=f_d1, d2=f_d2, f_scope=f_scope, f_eng=f_eng, f_st=f_st,
        kw=f_kw, scopes=scopes, engs=engs, rows=rows, total=total, page=f_pg,
        qs=qs, sb=STATUS_BADGE, st=ticket_status, ticket_status=ticket_status,
        eng_name=eng_name, request=request)
    return page(body, 'archive', '归档查询')


def _to_int(v, d):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


@app.route('/archive/export.csv')
@admin_required
def web_archive_export():
    """与 /archive 相同的筛选条件，导出 CSV（带 BOM，Excel 直接打开）。"""
    import csv
    import io
    f_scope = request.args.get('scope', '')
    f_eng = request.args.get('eng', '')
    f_d1 = request.args.get('d1', '')
    f_d2 = request.args.get('d2', '')
    f_kw = request.args.get('kw', '').strip()
    where, args = ["status='closed'"], []
    if f_scope:
        where.append('scope=?'); args.append(f_scope)
    if f_eng:
        where.append('engineer_id=?'); args.append(int(f_eng) if f_eng.isdigit() else -1)
    if f_d1:
        where.append('at>=?'); args.append(f_d1 + ' 00:00:00')
    if f_d2:
        where.append('at<=?'); args.append(f_d2 + ' 23:59:59')
    if f_kw:
        where.append('(ask LIKE ? OR contact LIKE ? OR cell LIKE ? OR mac LIKE ? OR '
                     'ack LIKE ? OR rustdesk_id LIKE ?)')
        like = '%' + f_kw + '%'
        args += [like] * 6
    rows = qall('SELECT * FROM tickets WHERE %s ORDER BY id DESC' % ' AND '.join(where), args)
    eng_map = {u['id']: u['name'] for u in qall("SELECT id,name FROM users")}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['工单号', '故障类型', '问题', '联系人', '电话', '终端mac', '远程ID',
                '工程师', '回复', '报修时间', '完成时间', '是否归档'])
    for r in rows:
        w.writerow([r['id'], r['scope'], r['ask'].replace('\n', ' '), r['contact'],
                    r['cell'], r['mac'], r['rustdesk_id'],
                    eng_map.get(r['engineer_id'], ''), r['ack'].replace('\n', ' '),
                    r['at'], r['rat'], '是' if r['archived'] else '否'])
    return Response('\ufeff' + buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition':
                             'attachment; filename=archive_export.csv'})


@app.route('/terminals')
@admin_required
def web_terminals():
    kw = request.args.get('kw', '').strip()
    where, args = ['1=1'], []
    if kw:
        where.append('(mac LIKE ? OR ip LIKE ? OR contact LIKE ? OR cell LIKE ? OR '
                     'sysrel LIKE ? OR rustdesk_id LIKE ?)')
        like = '%' + kw + '%'
        args += [like] * 6
    rows = qall('SELECT * FROM machines WHERE %s ORDER BY last_seen DESC' % ' AND '.join(where),
                args)
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    items = []
    for r in rows:
        d = dict(r)
        d['online'] = r['last_seen'] >= cutoff
        d['tcount'] = q1('SELECT COUNT(*) AS c FROM tickets WHERE mac=?', (r['mac'],))['c']
        d['topen'] = q1("SELECT COUNT(*) AS c FROM tickets WHERE mac=? AND status='open'",
                        (r['mac'],))['c']
        items.append(d)
    body_tpl = """
<div class="card"><h3>终端列表（报修电脑，共 {{ rows|length }} 台）</h3>
<form class="filters" method="get">
 <input name="kw" value="{{ kw }}" placeholder="关键字：mac/IP/联系人/系统/远程ID" style="width:280px">
 <button class="btn">查询</button>
 <span class="muted">● 在线 = 最近 {{ online_min }} 分钟内有请求（开机登记 / 报修 / 拉取结果）</span>
</form>
<table><tr><th>在线</th><th>MAC</th><th>IP</th><th>系统</th><th>内存</th><th>CPU</th>
<th>远程ID</th><th>联系人</th><th>报修数</th><th>未完成</th><th>首次登记</th><th>最后在线</th></tr>
{% for t in rows %}
<tr>
 <td>{% if t['online'] %}<span class="ok">●</span>{% else %}<span class="muted">○</span>{% endif %}</td>
 <td class="muted">{{ t['mac'] }}</td><td>{{ t['ip'] }}</td><td>{{ t['sysrel'] }}</td>
 <td>{{ t['mem'] }}G</td><td>{{ t['cpus'] }}核</td><td>{{ t['rustdesk_id'] or '-' }}</td>
 <td>{{ t['contact'] }} {{ t['cell'] }}</td>
 <td>{{ t['tcount'] }}</td><td>{{ t['topen'] }}</td>
 <td class="muted">{{ t['first_seen'] }}</td><td class="muted">{{ t['last_seen'] }}</td>
</tr>
{% endfor %}
{% if not rows %}<tr><td colspan="12" class="muted">没有终端记录（终端开机运行 help.exe 后自动登记）</td></tr>{% endif %}
</table></div>
<script>
document.querySelectorAll('nav a').forEach(function(a){
 if(a.dataset.page==='terminals')a.className='on';});
</script>
"""
    body = render_template_string(body_tpl, rows=items, kw=kw,
                                  online_min=ONLINE_MINUTES)
    return page(body, 'terminals', '终端列表')


# =================================================================
# 三·补、账号管理 / 角色管理 / U 盘管控 网页
# =================================================================
# ---------------- 账号管理页面 ----------------
@app.route('/accounts')
@perm_required('account.manage')
def web_accounts():
    accounts = [account_row(r) for r in qall(_accounts_sql())]
    roles = role_options()
    perms = [{'id': p, 'label': lab} for p, lab in PERMISSIONS]
    body_tpl = """
<div class="card"><h3>新增账号</h3>
<form class="filters" onsubmit="return doAdd(this)">
 <input name="username" placeholder="账号（登录名）" required>
 <input name="name" placeholder="姓名" required>
 <input name="mobile" placeholder="手机">
 <input name="ext" placeholder="分机">
 <input name="tags" placeholder="支持范围（逗号分隔）" style="width:200px">
 <select name="role">{% for r in roles %}<option value="{{ r['name'] }}">{{ r['label'] }}</option>{% endfor %}</select>
 <input name="password" placeholder="密码（留空=111111）" style="width:150px">
 <button class="btn">添加</button>
</form></div>
<div class="card"><h3>账号列表（{{ accounts|length }}）</h3>
<table><tr><th>账号</th><th>姓名</th><th>角色</th><th>手机</th><th>分机</th><th>状态</th><th>操作</th></tr>
{% for a in accounts %}
<tr>
 <td>{{ a['username'] }}</td><td>{{ a['name'] }}</td>
 <td>{{ a['role'] }}</td><td>{{ a['mobile'] }}</td><td>{{ a['ext'] }}</td>
 <td>{% if a['active'] %}<span class="ok">启用</span>{% else %}<span class="err">停用</span>{% endif %}</td>
 <td>
  <button class="btn sm" onclick='edit({{ a|tojson }})'>编辑</button>
  <button class="btn sm gray" onclick="resetPwd({{ a['id'] }},'{{ a['name'] }}')">重置密码</button>
  <button class="btn sm red" onclick="doDel({{ a['id'] }},'{{ a['name'] }}')">删除</button>
 </td>
</tr>
{% endfor %}
</table></div>
<dialog id="dlg"><div id="dlgBody"></div></dialog>
<script>
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
async function api(url,opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
  opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);const d=await r.json().catch(function(){return{ok:false,msg:'响应异常'}});
 toast(d.msg||'',!d.ok);return d;}
function toast(m,bad){var t=document.getElementById('toast');t.textContent=m;t.style.display='block';
 t.style.background=bad?'#a94442':'#243b53';setTimeout(function(){t.style.display='none'},2500);}
async function doAdd(fm){
 var d=await api('/api/accounts',{json:{username:fm.username.value,name:fm.name.value,
  mobile:fm.mobile.value,ext:fm.ext.value,tags:fm.tags.value,role:fm.role.value,
  password:fm.password.value}});if(d.ok)location.reload();return false;}
function edit(a){var roles={{ roles|tojson }};
 var opt=roles.map(function(r){return '<option value="'+esc(r.name)+'"'+
   (r.name===a.role?' selected':'')+'>'+esc(r.label)+'</option>';}).join('');
 var h='<div class="card"><h3>编辑账号 · '+esc(a.username)+'</h3>'
  +'<p>姓名 <input id="aName" value="'+esc(a.name)+'">　手机 <input id="aMobile" value="'+esc(a.mobile)+'">'
  +'　分机 <input id="aExt" value="'+esc(a.ext)+'"></p>'
  +'<p>角色 <select id="aRole">'+opt+'</select>　支持范围 <input id="aTags" value="'+esc((a.tags||[]).join(','))+'" style="width:240px"></p>'
  +'<p>状态 <select id="aActive"><option value="1"'+(a.active?' selected':'')+'>启用</option>'
  +'<option value="0"'+(a.active?'':' selected')+'>停用</option></select></p>'
  +'<p><button class="btn" onclick="doSave('+a.id+')">保存</button> '
  +'<button class="btn gray" onclick="document.getElementById(\\'dlg\\').close()">取消</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;document.getElementById('dlg').showModal();}
async function doSave(id){var d=await api('/api/accounts/'+id,{json:{
  name:document.getElementById('aName').value,mobile:document.getElementById('aMobile').value,
  ext:document.getElementById('aExt').value,role:document.getElementById('aRole').value,
  tags:document.getElementById('aTags').value,active:document.getElementById('aActive').value}});
 if(d.ok)location.reload();}
function resetPwd(id,name){var p=prompt('为「'+esc(name)+'」设置新密码（至少6位，留空=111111）：','');
 if(p===null)return;api('/api/accounts/'+id+'/reset_password',{json:{password:p}});}
async function doDel(id,name){if(!confirm('确定删除账号「'+name+'」吗？'))return;
 var d=await api('/api/accounts/'+id,{method:'DELETE'});if(d.ok)location.reload();}
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='accounts')a.className='on';});
</script>
"""
    body = render_template_string(body_tpl, accounts=accounts, roles=roles, perms=perms)
    return page(body, 'accounts', '账号管理')


# ---------------- 角色管理页面 ----------------
@app.route('/roles')
@perm_required('role.manage')
def web_roles():
    super_usb = bool(is_super_admin())
    roles = []
    for r in qall('SELECT * FROM roles ORDER BY builtin DESC, id'):
        rp = jload(r['perms'], [])
        if not super_usb:
            # 非 admin 账号看不到 U 盘管控权限点的存在
            rp = [p for p in rp if p != 'usb.manage']
        roles.append({'id': r['id'], 'name': r['name'], 'label': r['label'],
                      'perms': rp, 'builtin': r['builtin'],
                      'user_count': q1('SELECT COUNT(*) AS c FROM users WHERE role=?',
                                       (r['name'],))['c']})
    # U 盘管控权限点仅 admin 账号可见，其他管理员编辑角色时隐藏
    perms = [{'id': p, 'label': lab} for p, lab in PERMISSIONS
             if not (p == 'usb.manage' and not super_usb)]
    body_tpl = """
<div class="card"><h3>新增角色</h3>
<form class="filters" onsubmit="return doAdd(this)">
 <input name="name" placeholder="角色标识（英文，如 manager）" required>
 <input name="label" placeholder="显示名（如 主管）" required>
 <button class="btn">添加（权限添加后勾选）</button>
</form>
<div class="muted" style="margin-top:4px">权限点：{% for p in perms %}{{ p['id'] }}{% if not loop.last %}、{% endif %}{% endfor %}</div>
</div>
<div class="card"><h3>角色列表（{{ roles|length }}）</h3>
<table><tr><th>显示名</th><th>标识</th><th>账号数</th><th>权限点</th><th>类型</th><th>操作</th></tr>
{% for r in roles %}
<tr>
 <td>{{ r['label'] }}</td><td class="muted">{{ r['name'] }}</td><td>{{ r['user_count'] }}</td>
 <td>{{ r['perms']|join('，') or '（无）' }}</td>
 <td>{% if r['builtin'] %}<span class="badge b-arc">内置</span>{% else %}自定义{% endif %}</td>
 <td>
  <button class="btn sm" onclick='edit({{ r|tojson }})'>编辑权限</button>
  {% if not r['builtin'] %}<button class="btn sm red" onclick="doDel({{ r['id'] }},'{{ r['label'] }}')">删除</button>{% endif %}
 </td>
</tr>
{% endfor %}
</table></div>
<dialog id="dlg"><div id="dlgBody"></div></dialog>
<script>
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
async function api(url,opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
  opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);const d=await r.json().catch(function(){return{ok:false,msg:'响应异常'}});
 toast(d.msg||'',!d.ok);return d;}
function toast(m,bad){var t=document.getElementById('toast');t.textContent=m;t.style.display='block';
 t.style.background=bad?'#a94442':'#243b53';setTimeout(function(){t.style.display='none'},2600);}
async function doAdd(fm){var d=await api('/api/roles',{json:{name:fm.name.value,label:fm.label.value}});
 if(d.ok)location.reload();return false;}
function edit(r){var perms={{ perms|tojson }};
 var cur=r.perms||[];
 var boxes=perms.map(function(p){return '<label style="display:inline-block;width:46%;margin:3px 0">'
  +'<input type="checkbox" class="rp" value="'+p.id+'"'+(cur.indexOf(p.id)>=0?' checked':'')+'> '
  +esc(p.label)+' <span class="muted">('+p.id+')</span></label>';}).join('');
 var h='<div class="card"><h3>编辑角色 · '+esc(r.label)+'</h3>'
  +'<p>显示名 <input id="rLabel" value="'+esc(r.label)+'"></p>'
  +'<p><b>权限点</b>（勾选即授予该角色相应操作）</p>'+boxes
  +'<p style="margin-top:12px"><button class="btn" onclick="doSave('+r.id+')">保存</button> '
  +'<button class="btn gray" onclick="document.getElementById(\\'dlg\\').close()">取消</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;document.getElementById('dlg').showModal();}
async function doSave(id){var ps=[];document.querySelectorAll('.rp:checked').forEach(function(c){ps.push(c.value);});
 var d=await api('/api/roles/'+id,{json:{label:document.getElementById('rLabel').value,perms:ps}});
 if(d.ok)location.reload();}
async function doDel(id,label){if(!confirm('确定删除角色「'+label+'」吗？'))return;
 var d=await api('/api/roles/'+id,{method:'DELETE'});if(d.ok)location.reload();}
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='roles')a.className='on';});
</script>
"""
    body = render_template_string(body_tpl, roles=roles, perms=perms, super_usb=super_usb)
    return page(body, 'roles', '角色管理')


# ---------------- U 盘管控页面（仅 admin 账号）----------------
@app.route('/usb')
@super_admin_required
def web_usb():
    body_tpl = """
<div class="card"><h3>在线终端 · U 盘管控</h3>
<div class="muted" style="margin-bottom:8px">仅显示最近 {{ online_min }} 分钟内有请求的终端；指令由报修端轮询领取，约 5~30 秒生效。</div>
<table><tr><th>在线</th><th>MAC</th><th>IP</th><th>系统</th><th>联系人</th><th>U盘状态</th><th>操作</th></tr>
{% for t in terminals %}
<tr>
 <td>{% if t['online'] %}<span class="ok">●</span>{% else %}<span class="muted">○</span>{% endif %}</td>
 <td class="muted">{{ t['mac'] }}</td><td>{{ t['ip'] }}</td><td>{{ t['sysrel'] }}</td>
 <td>{{ t['contact'] }} {{ t['cell'] }}</td>
 <td>{% if t['usb'] %}{{ '禁用' if t['usb']['action']=='disable' else '恢复' }} / {{ t['usb']['status'] }}{% else %}—{% endif %}</td>
 <td>
  <button class="btn sm red" onclick="send('{{ t['mac'] }}','disable')">禁用 U 盘</button>
  <button class="btn sm green" onclick="send('{{ t['mac'] }}','enable')">恢复 U 盘</button>
 </td>
</tr>
{% endfor %}
{% if not terminals %}<tr><td colspan="7" class="muted">暂无终端记录</td></tr>{% endif %}
</table></div>
<div class="card"><h3>指令记录 <button class="btn sm red" style="float:right" onclick="clearLog()">清除记录</button></h3>
<table><tr><th>时间</th><th>MAC</th><th>指令</th><th>状态</th><th>操作人</th><th>结果</th></tr>
{% for l in log %}
<tr><td class="muted">{{ l['created_at'] }}</td><td class="muted">{{ l['mac'] }}</td>
 <td>{{ '禁用' if l['action']=='disable' else '恢复' }}</td>
 <td>{{ l['status'] }}</td><td>{{ l['operator'] }}</td><td>{{ l['result_msg'] or '-' }}</td></tr>
{% endfor %}
{% if not log %}<tr><td colspan="6" class="muted">暂无指令记录</td></tr>{% endif %}
</table></div>
<script>
async function api(url,opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
  opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);return r.json().catch(function(){return{ok:false,msg:'响应异常'}});}
function toast(m){var t=document.getElementById('toast');t.textContent=m;t.style.display='block';
 setTimeout(function(){t.style.display='none'},2600);}
async function send(mac,action){var label=action==='disable'?'禁用':'恢复';
 if(!confirm('确定向终端 '+mac+' 下发「'+label+' U 盘」指令吗？'))return;
 var d=await api('/api/usb/command',{json:{mac:mac,action:action}});
 toast(d.msg||'');if(d.ok)setTimeout(function(){location.reload();},800);}
async function clearLog(){
 if(!confirm('确定清除全部 U 盘指令记录吗？（不影响终端当前 U 盘状态）'))return;
 var d=await api('/api/usb/log/clear',{json:{}});
 toast(d.msg||'清除完成');if(d.ok)setTimeout(function(){location.reload();},600);}
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='usb')a.className='on';});
</script>
"""
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    terminals = []
    for r in qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                  'ORDER BY last_seen DESC'):
        last = q1('SELECT action, status FROM usb_commands WHERE mac=? ORDER BY id DESC LIMIT 1',
                  (r['mac'],))
        terminals.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                          'contact': r['contact'], 'cell': r['cell'],
                          'online': r['last_seen'] >= cutoff,
                          'usb': {'action': last['action'], 'status': last['status']}
                          if last else None})
    log = [dict(r) for r in qall('SELECT * FROM usb_commands ORDER BY id DESC LIMIT 30')]
    body = render_template_string(body_tpl, terminals=terminals, log=log,
                                  online_min=ONLINE_MINUTES)
    return page(body, 'usb', 'U 盘管控')


# ---------------- 端口流量管控页面（仅 admin 账号）----------------
@app.route('/ports')
@super_admin_required
def web_ports():
    body_tpl = """
<div class="card"><h3>在线终端 · WFP 端口流量管控</h3>
<div class="muted" style="margin-bottom:8px">通过系统底层 WFP 筛选器阻断指定端口的网络流量，不在防火墙规则界面显示；仅显示最近 {{ online_min }} 分钟内有请求的终端，指令约 5~30 秒生效。</div>
<table><tr><th>在线</th><th>MAC</th><th>IP</th><th>系统</th><th>联系人</th><th>当前已封端口</th></tr>
{% for t in terminals %}
<tr>
 <td>{% if t['online'] %}<span class="ok">●</span>{% else %}<span class="muted">○</span>{% endif %}</td>
 <td class="muted">{{ t['mac'] }}</td><td>{{ t['ip'] }}</td><td>{{ t['sysrel'] }}</td>
 <td>{{ t['contact'] }} {{ t['cell'] }}</td>
 <td>{% if t['rules'] %}{% for r in t['rules'] %}<span class="tag">{{ r['port'] }}/{{ r['direction'] }}/{{ r['proto'] }}</span> {% endfor %}{% else %}—{% endif %}</td>
</tr>
{% endfor %}
{% if not terminals %}<tr><td colspan="6" class="muted">暂无终端记录</td></tr>{% endif %}
</table></div>
<div class="card"><h3>下发指令</h3>
<form class="filters" onsubmit="return sendCmd(event)">
 <input name="mac" list="portMacs" placeholder="目标终端 MAC" required style="width:200px">
 <datalist id="portMacs">{% for t in terminals %}<option value="{{ t['mac'] }}">{{ t['ip'] }} {{ t['contact'] }}</option>{% endfor %}</datalist>
 <select name="action"><option value="block">封禁端口</option><option value="unblock">解封端口</option><option value="list">查看生效规则</option></select>
 <input name="port" type="number" min="1" max="65535" placeholder="端口 1~65535" style="width:140px">
 <select name="direction"><option value="both">双向</option><option value="in">仅入站</option><option value="out">仅出站</option><option value="all">全部(不限)</option></select>
 <select name="proto"><option value="any">TCP+UDP</option><option value="tcp">仅 TCP</option><option value="udp">仅 UDP</option><option value="all">全部(不限)</option></select>
 <button class="btn">下发</button>
</form>
<div class="muted" style="margin-top:4px">封禁/解封需填端口；解封时方向/协议选「全部(不限)」可按端口一次解封所有规则，或按具体方向/协议精确解封。请勿封禁报修端通信端口与 telnet 8402。</div>
</div>
<div class="card"><h3>指令记录 <button class="btn sm red" style="float:right" onclick="clearLog()">清除记录</button></h3>
<table><tr><th>时间</th><th>MAC</th><th>指令</th><th>端口/方向/协议</th><th>状态</th><th>操作人</th><th>结果</th></tr>
{% for l in log %}
<tr><td class="muted">{{ l['created_at'] }}</td><td class="muted">{{ l['mac'] }}</td>
 <td>{{ {'block':'封禁','unblock':'解封','list':'查看'}.get(l['action'], l['action']) }}</td>
 <td>{{ l['port'] or '-' }}{% if l['port'] %} / {{ l['direction'] }} / {{ l['proto'] }}{% endif %}</td>
 <td>{{ l['status'] }}</td><td>{{ l['operator'] }}</td><td>{{ l['result_msg'] or '-' }}</td></tr>
{% endfor %}
{% if not log %}<tr><td colspan="7" class="muted">暂无指令记录</td></tr>{% endif %}
</table></div>
<script>
async function api(url,opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
  opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);return r.json().catch(function(){return{ok:false,msg:'响应异常'}});}
function toast(m,bad){var t=document.getElementById('toast');t.textContent=m;
 t.style.display='block';t.style.background=bad?'#a94442':'#243b53';
 setTimeout(function(){t.style.display='none'},2600);}
async function sendCmd(ev){ev.preventDefault();var f=ev.target;
 var act=f.action.value, port=f.port.value;
 if((act==='block'||act==='unblock') && !port){toast('请填写端口号',true);return false;}
 if(!confirm('确定向终端 '+f.mac.value+' 下发「'+(act==='block'?'封禁端口':act==='unblock'?'解封端口':'查看规则')+'」指令吗？'))return false;
 var d=await api('/api/port/command',{json:{mac:f.mac.value,action:act,port:port||0,
  direction:f.direction.value,proto:f.proto.value}});
 toast(d.msg||'',!d.ok);if(d.ok)setTimeout(function(){location.reload();},800);return false;}
async function clearLog(){
 if(!confirm('确定清除全部端口指令记录吗？（不影响终端当前 WFP 封禁状态）'))return;
 var d=await api('/api/port/log/clear',{json:{}});
 toast(d.msg||'清除完成',!d.ok);if(d.ok)setTimeout(function(){location.reload();},600);}
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='ports')a.className='on';});
</script>
"""
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    terminals = []
    for r in qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                  'ORDER BY last_seen DESC'):
        rules, updated_at = _port_rules_of(r['mac'])
        terminals.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                          'contact': r['contact'], 'cell': r['cell'],
                          'online': r['last_seen'] >= cutoff,
                          'rules': rules, 'rules_at': updated_at})
    log = [dict(r) for r in qall('SELECT * FROM port_commands ORDER BY id DESC LIMIT 30')]
    body = render_template_string(body_tpl, terminals=terminals, log=log,
                                  online_min=ONLINE_MINUTES)
    return page(body, 'ports', '端口管控')


# ---------------- IP 封禁管控页面（仅 admin 账号）----------------
@app.route('/ips')
@super_admin_required
def web_ips():
    body_tpl = """
<div class="card"><h3>在线终端 · WFP IP 流量管控</h3>
<div class="muted" style="margin-bottom:8px">通过系统底层 WFP 筛选器阻断与指定远端 IP 的通信，不在防火墙规则界面显示；仅显示最近 {{ online_min }} 分钟内有请求的终端，指令约 5~30 秒生效。</div>
<table><tr><th>在线</th><th>MAC</th><th>IP</th><th>系统</th><th>联系人</th><th>当前已封 IP</th></tr>
{% for t in terminals %}
<tr>
 <td>{% if t['online'] %}<span class="ok">●</span>{% else %}<span class="muted">○</span>{% endif %}</td>
 <td class="muted">{{ t['mac'] }}</td><td>{{ t['ip'] }}</td><td>{{ t['sysrel'] }}</td>
 <td>{{ t['contact'] }} {{ t['cell'] }}</td>
 <td>{% if t['rules'] %}{% for r in t['rules'] %}<span class="tag">{{ r['ip'] }}/{{ r['direction'] }}/{{ r['proto'] }}</span> {% endfor %}{% else %}—{% endif %}</td>
</tr>
{% endfor %}
{% if not terminals %}<tr><td colspan="6" class="muted">暂无终端记录</td></tr>{% endif %}
</table></div>
<div class="card"><h3>下发指令</h3>
<form class="filters" onsubmit="return sendCmd(event)">
 <input name="mac" list="ipMacs" placeholder="目标终端 MAC" required style="width:200px">
 <datalist id="ipMacs">{% for t in terminals %}<option value="{{ t['mac'] }}">{{ t['ip'] }} {{ t['contact'] }}</option>{% endfor %}</datalist>
 <select name="action"><option value="block">封禁 IP</option><option value="unblock">解封 IP</option><option value="list">查看生效规则</option></select>
 <input name="ip" placeholder="远端 IP（IPv4/IPv6）" style="width:180px">
 <select name="direction"><option value="out">出站(禁止访问该IP)</option><option value="in">入站(禁止该IP访问)</option><option value="both">双向</option><option value="all">全部(不限)</option></select>
 <select name="proto"><option value="any">TCP+UDP</option><option value="tcp">仅 TCP</option><option value="udp">仅 UDP</option><option value="all">全部(不限)</option></select>
 <button class="btn">下发</button>
</form>
<div class="muted" style="margin-top:4px">封禁/解封需填 IP；解封时方向/协议选「全部(不限)」可按 IP 一次解封所有规则。请勿封禁服务端 IP 与报修端通信相关地址。</div>
</div>
<div class="card"><h3>指令记录 <button class="btn sm red" style="float:right" onclick="clearLog()">清除记录</button></h3>
<table><tr><th>时间</th><th>MAC</th><th>指令</th><th>IP/方向/协议</th><th>状态</th><th>操作人</th><th>结果</th></tr>
{% for l in log %}
<tr><td class="muted">{{ l['created_at'] }}</td><td class="muted">{{ l['mac'] }}</td>
 <td>{{ {'block':'封禁','unblock':'解封','list':'查看'}.get(l['action'], l['action']) }}</td>
 <td>{{ l['ip'] or '-' }}{% if l['ip'] %} / {{ l['direction'] }} / {{ l['proto'] }}{% endif %}</td>
 <td>{{ l['status'] }}</td><td>{{ l['operator'] }}</td><td>{{ l['result_msg'] or '-' }}</td></tr>
{% endfor %}
{% if not log %}<tr><td colspan="7" class="muted">暂无指令记录</td></tr>{% endif %}
</table></div>
<script>
async function api(url,opt){opt=opt||{};opt.headers={'X-Requested-With':'fetch'};
 if(opt.json){opt.method=opt.method||'POST';opt.headers['Content-Type']='application/json';
  opt.body=JSON.stringify(opt.json);delete opt.json;}
 const r=await fetch(url,opt);return r.json().catch(function(){return{ok:false,msg:'响应异常'}});}
function toast(m,bad){var t=document.getElementById('toast');t.textContent=m;
 t.style.display='block';t.style.background=bad?'#a94442':'#243b53';
 setTimeout(function(){t.style.display='none'},2600);}
async function sendCmd(ev){ev.preventDefault();var f=ev.target;
 var act=f.action.value, ip=f.ip.value.trim();
 if((act==='block'||act==='unblock') && !ip){toast('请填写 IP 地址',true);return false;}
 if(!confirm('确定向终端 '+f.mac.value+' 下发「'+(act==='block'?'封禁 IP':act==='unblock'?'解封 IP':'查看规则')+'」指令吗？'))return false;
 var d=await api('/api/ip/command',{json:{mac:f.mac.value,action:act,ip:ip,
  direction:f.direction.value,proto:f.proto.value}});
 toast(d.msg||'',!d.ok);if(d.ok)setTimeout(function(){location.reload();},800);return false;}
async function clearLog(){
 if(!confirm('确定清除全部 IP 指令记录吗？（不影响终端当前 WFP 封禁状态）'))return;
 var d=await api('/api/ip/log/clear',{json:{}});
 toast(d.msg||'清除完成',!d.ok);if(d.ok)setTimeout(function(){location.reload();},600);}
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='ips')a.className='on';});
</script>
"""
    cutoff = (datetime.now() - timedelta(minutes=ONLINE_MINUTES)).strftime(TIME_FMT)
    terminals = []
    for r in qall('SELECT mac, ip, sysrel, contact, cell, last_seen FROM machines '
                  'ORDER BY last_seen DESC'):
        rules, updated_at = _ip_rules_of(r['mac'])
        terminals.append({'mac': r['mac'], 'ip': r['ip'], 'sysrel': r['sysrel'],
                          'contact': r['contact'], 'cell': r['cell'],
                          'online': r['last_seen'] >= cutoff,
                          'rules': rules, 'rules_at': updated_at})
    log = [dict(r) for r in qall('SELECT * FROM ip_commands ORDER BY id DESC LIMIT 30')]
    body = render_template_string(body_tpl, terminals=terminals, log=log,
                                  online_min=ONLINE_MINUTES)
    return page(body, 'ips', 'IP 管控')


@app.route('/updates')
@admin_required
def web_updates():
    """网页后台：自动更新发布管理。"""
    mf = load_update_manifest()
    rows = []
    for key, meta in UPDATE_CLIENTS.items():
        item = mf.get(key) or {}
        rows.append({'client': key, 'label': meta['label'],
                     'version': str(item.get('version', '')),
                     'file': str(item.get('file', '')),
                     'sha256': str(item.get('sha256', '')),
                     'note': str(item.get('note', '')),
                     'uploaded_at': str(item.get('uploaded_at', ''))})
    options = ''.join('<option value="%s">%s</option>' % (k, v['label'])
                      for k, v in UPDATE_CLIENTS.items())
    cards = []
    for r in rows:
        if r['version']:
            cards.append(
                '<div class="card" style="margin-bottom:14px">'
                '<h3>%s <span style="color:#2e7d32">v%s</span></h3>'
                '<p class="muted">文件：%s　上传时间：%s</p>'
                '<p class="muted" style="word-break:break-all">SHA256：%s</p>'
                '<p>%s</p>'
                '<button class="btn sm red" onclick="delUpdate(\'%s\')">撤销发布</button>'
                '</div>' % (r['label'], r['version'], r['file'] or '-',
                            r['uploaded_at'] or '-', r['sha256'] or '-',
                            r['note'] or '（无更新说明）', r['client']))
        else:
            cards.append('<div class="card" style="margin-bottom:14px">'
                         '<h3>%s <span class="muted">未发布更新</span></h3></div>' % r['label'])
    body = """
<div class="card">
 <h3>发布新版本</h3>
 <p class="muted">把编译好的 exe 上传到这里，客户端启动后会自动检查并下载安装（仅在内网传输）。
   管理端与报修端各自独立，可分别发布。</p>
 <form id="upForm" enctype="multipart/form-data">
  <p><select name="client" style="width:240px;padding:6px">__OPTIONS__</select></p>
  <p><input name="version" placeholder="版本号，如 1.0.1" style="width:240px;padding:6px"></p>
  <p><input name="note" placeholder="更新说明（可选）" style="width:360px;padding:6px"></p>
  <p><input type="file" name="file" accept=".exe"></p>
  <p><button type="submit" class="btn">上传并发布</button></p>
 </form>
</div>
__CARDS__
<script>
document.querySelectorAll('nav a').forEach(function(a){if(a.dataset.page==='updates')a.className='on';});
function toast(m,bad){var t=document.getElementById('toast');t.textContent=m;t.style.display='block';
 t.style.background=bad?'#a94442':'#243b53';setTimeout(function(){t.style.display='none'},2600);}
document.getElementById('upForm').addEventListener('submit',async function(e){
 e.preventDefault();
 var d=new FormData(e.target);
 var r=await fetch('/api/update/upload',{method:'POST',body:d,headers:{'X-Requested-With':'fetch'}});
 var j=await r.json().catch(function(){return{ok:false,msg:'响应异常'}});
 toast(j.msg||(j.ok?'发布成功':'发布失败'),!j.ok);
 if(j.ok)setTimeout(function(){location.reload();},900);
});
async function delUpdate(client){
 if(!confirm('确定撤销 '+client+' 的更新发布吗？客户端将无法再下载该版本。'))return;
 var r=await fetch('/api/update/delete',{method:'POST',headers:{'Content-Type':'application/json',
   'X-Requested-With':'fetch'},body:JSON.stringify({client:client})});
 var j=await r.json().catch(function(){return{ok:false}});
 toast(j.msg||'已撤销',!j.ok);if(j.ok)setTimeout(function(){location.reload();},700);
}
</script>
""".replace('__OPTIONS__', options).replace('__CARDS__', ''.join(cards))
    return page(body, 'updates', '自动更新')


# =================================================================
# 四、自动归档
# =================================================================
def auto_archive_loop():
    while True:
        try:
            if AUTO_ARCHIVE_DAYS > 0:
                cut = (datetime.now() - timedelta(days=AUTO_ARCHIVE_DAYS)).strftime(TIME_FMT)
                conn = sqlite3.connect(DB_PATH)
                n = conn.execute("UPDATE tickets SET archived=1 WHERE status='closed'"
                                 ' AND archived=0 AND rat<=?', (cut,)).rowcount
                conn.commit()
                conn.close()
                if n:
                    print('[auto-archive] 已归档 %d 张超过 %d 天的已完成工单'
                          % (n, AUTO_ARCHIVE_DAYS))
        except Exception as e:
            print('[auto-archive] 异常：', e)
        time.sleep(1800)


# =================================================================
# =================================================================
# 五、受控启停（供 GUI 界面调用）
# =================================================================
_http_state = {'server': None, 'thread': None}


def http_running():
    """HTTP 服务是否正在运行。"""
    return _http_state['server'] is not None


def start_http(port=DEFAULT_PORT):
    """在后台线程启动 HTTP 服务，返回 (ok, 消息)。"""
    if http_running():
        return False, '服务已在运行'
    try:
        from werkzeug.serving import make_server
        srv = make_server('0.0.0.0', int(port), app, threaded=True)
        th = threading.Thread(target=srv.serve_forever, daemon=True,
                              name='http-server')
        th.start()
        _http_state['server'] = srv
        _http_state['thread'] = th
        return True, '服务已启动（端口 %d）' % port
    except Exception as e:
        return False, '启动失败：%s' % e


def stop_http():
    """停止 HTTP 服务，返回 (ok, 消息)。"""
    srv = _http_state['server']
    th = _http_state['thread']
    if srv is None:
        return False, '服务未在运行'
    try:
        srv.shutdown()
        if th is not None:
            th.join(timeout=5)
        srv.server_close()
    except Exception as e:
        print('[服务] 停止时异常：', e)
    _http_state['server'] = None
    _http_state['thread'] = None
    print('[服务] 已停止')
    return True, '服务已停止'


if __name__ == '__main__':
    # 命令行模式（源码直接运行）；交付给客户的图形界面由 server_ui.py 启动
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    threading.Thread(target=auto_archive_loop, daemon=True).start()
    app.run(host='0.0.0.0', port=port, threaded=True)
