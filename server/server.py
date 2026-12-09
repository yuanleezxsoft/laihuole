#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工单报修系统服务端（Flask + SQLite）。

同时服务三类使用者：
1. 报修终端 help.exe —— 原协议 100% 兼容：
   POST /api/connect   上线登记（mac/sysrel/mem/cpus）
   GET  /scopes        故障类型列表 [{scope, phones}]
   POST /api/help      提交报修（含 base64 截图）→ {msg:'成功', _id, at}
   GET  /poll/<mac>    报修人拉取处理结果 [{_id, ack, rat}]
2. 工单提示音 notify.exe —— JSON 接口（/api/login、/api/tickets ...）
3. 网页管理后台 —— 工单看板、工程师管理、支持范围、终端列表、归档查询

运行：python server.py [端口]   默认 28090
数据：程序目录下 data/（data.db + screenshots/）
"""
import base64
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, Response, g, jsonify, redirect, render_template,
                   render_template_string, request, session, url_for)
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

DEFAULT_PORT = 28090
ONLINE_MINUTES = 15          # 终端最后在线距今多少分钟内视为在线
AUTO_ARCHIVE_DAYS = 7        # 已完成工单超过该天数自动归档（0=不自动归档）
TIME_FMT = '%Y-%m-%d %H:%M:%S'
DEFAULT_RESET_PWD = '111111'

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
    # 种子数据：默认管理员 admin / 111111
    if not conn.execute("SELECT 1 FROM users WHERE username='admin'").fetchone():
        conn.execute(
            "INSERT INTO users(username, password_hash, name, role) VALUES(?,?,?,?)",
            ('admin', generate_password_hash(DEFAULT_RESET_PWD), '管理员', 'admin'))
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
# 二、notify.exe JSON 接口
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
"""

NAV = """
<nav>
  <span class="brand">工单报修系统</span>
  <a href="/" data-page="dash">工单看板</a>
  {% if role == 'admin' %}
  <a href="/archive" data-page="archive">归档查询</a>
  <a href="/engineers" data-page="engineers">工程师管理</a>
  <a href="/terminals" data-page="terminals">终端列表</a>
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


def page(body, active, title):
    u = current_user()
    role_label = '管理员' if session.get('role') == 'admin' else '工程师'
    nav = render_template_string(NAV, role=session.get('role'), name=session.get('name'),
                                 role_label=role_label)
    html = ('<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<title>%s - 工单报修系统</title><style>%s</style></head><body>%s'
            '<div class="wrap">%s</div></body></html>') % (title, PAGE_CSS, nav, body)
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


@app.route('/engineers')
@admin_required
def web_engineers():
    rows = [row_to_user(r) for r in
            qall("SELECT * FROM users WHERE role='engineer' ORDER BY id")]
    scopes = [s for s, _ in engineer_scope_list()]
    body_tpl = """
<div class="card"><h3>添加工程师</h3>
<form class="filters" onsubmit="return doAdd(this)">
 <input name="username" placeholder="用户名（登录账号）" required>
 <input name="name" placeholder="姓名" required>
 <input name="mobile" placeholder="手机">
 <input name="ext" placeholder="分机">
 <input name="tags" placeholder="支持范围（逗号分隔，可留空）" style="width:260px">
 <button class="btn">添加（初始密码 111111）</button>
</form>
<div class="muted" style="margin-top:4px">可选支持范围：{{ scopes|join('、') or '（暂无，请在下方工程师的支持范围里填写）' }}</div>
</div>
<div class="card"><h3>工程师列表（{{ rows|length }}）</h3>
<table><tr><th>用户名</th><th>姓名</th><th>手机</th><th>分机</th><th>支持范围</th><th>操作</th></tr>
{% for e in rows %}
<tr>
 <td>{{ e['username'] }}</td><td>{{ e['name'] }}</td><td>{{ e['mobile'] }}</td>
 <td>{{ e['ext'] }}</td><td>{{ e['tags']|join('，') }}</td>
 <td>
  <button class="btn sm" onclick="edit({{ e['id'] }},'{{ e['name'] }}','{{ e['mobile'] }}','{{ e['ext'] }}','{{ e['tags']|join(',') }}')">编辑</button>
  <button class="btn sm gray" onclick="resetPwd({{ e['id'] }},'{{ e['name'] }}')">重置密码</button>
  <button class="btn sm red" onclick="doDel({{ e['id'] }},'{{ e['name'] }}')">删除</button>
 </td>
</tr>
{% endfor %}
{% if not rows %}<tr><td colspan="6" class="muted">还没有工程师，请在上方添加</td></tr>{% endif %}
</table></div>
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
async function doAdd(fm){
 var d=await api('/api/engineers',{json:{username:fm.username.value,name:fm.name.value,
   mobile:fm.mobile.value,ext:fm.ext.value,tags:fm.tags.value}});
 if(d.ok)location.reload();return false;}
function edit(id,name,mobile,ext,tags){
 var h='<div class="card"><h3>编辑工程师</h3>'
  +'<p>姓名 <input id="eName" value="'+esc(name)+'">　手机 <input id="eMobile" value="'+esc(mobile)+'">'
  +'　分机 <input id="eExt" value="'+esc(ext)+'"></p>'
  +'<p>支持范围（逗号分隔）<input id="eTags" value="'+esc(tags)+'" style="width:300px"></p>'
  +'<p><button class="btn" onclick="doSave('+id+')">保存</button>'
  +'<button class="btn gray" onclick="document.getElementById(\\'dlg\\').close()">取消</button></p></div>';
 document.getElementById('dlgBody').innerHTML=h;document.getElementById('dlg').showModal();}
async function doSave(id){
 var d=await api('/api/engineers/'+id,{json:{name:document.getElementById('eName').value,
   mobile:document.getElementById('eMobile').value,ext:document.getElementById('eExt').value,
   tags:document.getElementById('eTags').value}});
 if(d.ok)location.reload();}
function resetPwd(id,name){
 if(!confirm('确定把工程师「'+name+'」的密码重置为 111111 吗？'))return;
 api('/api/engineers/'+id+'/reset_password',{json:{}});}
async function doDel(id,name){
 if(!confirm('确定删除工程师「'+name+'」吗？'))return;
 var d=await api('/api/engineers/'+id,{method:'DELETE'});if(d.ok)location.reload();}
document.querySelectorAll('nav a').forEach(function(a){
 if(a.dataset.page==='engineers')a.className='on';});
</script>
"""
    body = render_template_string(body_tpl, rows=rows, scopes=scopes)
    return page(body, 'engineers', '工程师管理')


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
        print('[服务] 已启动：http://0.0.0.0:%d（端口 %d）' % (port, port))
        print('[服务] 网页管理后台：http://<本机IP>:%d/   默认管理员 admin / 111111' % port)
        print('[服务] 报修端接口：/api/connect /scopes /api/help /poll/<mac>')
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
    print('工单报修系统服务端已启动：http://0.0.0.0:%d' % port)
    print('网页管理后台：http://<本机IP>:%d/   默认管理员 admin / 111111' % port)
    print('help.exe 接口：/api/connect /scopes /api/help /poll/<mac>')
    app.run(host='0.0.0.0', port=port, threaded=True)
