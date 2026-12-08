# -*- coding: utf-8 -*-
"""服务端全流程测试：help.exe 协议兼容 + notify JSON API + 网页 + 归档查询。"""
import base64
import io
import json
import os
import sys
import threading
import time
import shutil

# 用临时数据目录，避免污染正式数据
TMP = '/tmp/server_test_data'
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
sys.path.insert(0, '/workspace/server')
import server as srv
srv.DATA_DIR = TMP
srv.SHOT_DIR = os.path.join(TMP, 'screenshots')
srv.DB_PATH = os.path.join(TMP, 'data.db')
os.makedirs(srv.SHOT_DIR, exist_ok=True)

srv.init_db() if hasattr(srv, 'init_db') else None
# init_db 在 import 时已对正式目录初始化过；重新指向后需再初始化临时目录
srv.init_db()

srv.app.config['TESTING'] = True
c = srv.app.test_client()

from PIL import Image as _PILImage
_buf = io.BytesIO()
_PILImage.new('RGB', (80, 60), (200, 30, 30)).save(_buf, format='PNG')
PNG = base64.b64encode(_buf.getvalue()).decode('ascii')

passed = []

def check(name, cond, extra=''):
    passed.append(name)
    assert cond, '%s 失败 %s' % (name, extra)
    print('  ✓', name)

# ---------- 1) help.exe 协议 ----------
print('== help.exe 协议 ==')
r = c.post('/api/connect', data={'mac': 111222333, 'sysrel': 'Windows10',
                                 'mem': 16, 'cpus': 8})
check('connect 返回 msg', r.get_json() == {'msg': '成功'}, r.get_json())

r = c.get('/scopes')
check('无工程师时 scopes 为空', r.get_json() == [], r.get_json())

# 先造工程师：故障类型由工程师支持范围同步生成
c.post('/api/login', data={'username': 'admin', 'password': '111111'})
c.post('/api/engineers', json={'username': 'zhang', 'name': '张三',
                               'mobile': '13800000000', 'ext': '111',
                               'tags': ['打印机', '网络', '工程']})
c.post('/api/engineers', json={'username': 'li', 'name': '李四',
                               'mobile': '13700000000', 'ext': '205',
                               'tags': ['打印机', '硬件']})
r = c.get('/scopes')
sc = {s['scope']: s['phones'] for s in r.get_json()}
check('故障类型来自工程师tags', set(sc) == {'打印机', '网络', '工程', '硬件'}, sc)
check('打印机=两人手机', sc['打印机'] == ['13800000000', '13700000000'], sc)
check('工程=张三手机', sc['工程'] == ['13800000000'], sc)

r = c.post('/api/help', data={'img': PNG, 'scope': '打印机', 'ask':
                              '打印不了 【宝东远程: 123 456】',
                              'mac': 111222333, 'contact': '王五', 'cell': '13800000000',
                              'rustdesk_id': '987654'})
d = r.get_json()
check('help 返回 成功/_id/at', d.get('msg') == '成功' and d.get('_id') == 1 and d.get('at'),
      d)
tid1 = d['_id']
check('截图已保存', os.path.exists(os.path.join(srv.SHOT_DIR, '1.png')))

r = c.post('/api/help', data={'img': '', 'scope': '不存在类型', 'ask': 'x', 'mac': 1,
                              'contact': '', 'cell': '', 'rustdesk_id': ''})
check('help 未知类型拒绝', r.get_json().get('msg') != '成功', r.get_json())

r = c.post('/api/help', data={'img': '', 'scope': '网络', 'ask': '上不了网',
                              'mac': 111222333, 'contact': '王五', 'cell': '',
                              'rustdesk_id': ''})
tid2 = r.get_json()['_id']
check('第二张工单创建', tid2 == 2, r.get_json())

r = c.get('/poll/111222333')
check('poll 未完成时为空列表', r.get_json() == [], r.get_json())

# ---------- 2) 登录 ----------
print('== 登录 ==')
r = c.post('/api/login', data={'username': 'admin', 'password': 'wrong'})
check('错误密码 401', r.status_code == 401, r.status_code)
r = c.post('/api/login', data={'username': 'admin', 'password': '111111'})
d = r.get_json()
check('登录成功 角色', d['ok'] and d['role'] == '管理员' and d['name'] == '管理员', d)

r = c.get('/api/tickets')
d = r.get_json()
check('工单列表含两张单', [t['id'] for t in d['tickets']] == [2, 1], d)
check('max_id', d['max_id'] == 2, d)
check('列表 open 标记', d['tickets'][0]['open'] == 1 and d['tickets'][0]['engineer_id'] is None)

r = c.get('/api/tickets/poll?since=2')
check('poll 无新单', r.get_json()['has_new'] is False and r.get_json()['max_id'] == 2
      and r.get_json()['alerts'] == [], r.get_json())
r = c.get('/api/tickets/poll?since=1')
check('poll 有新单', r.get_json()['has_new'] is True)

r = c.get('/api/tickets/1')
d = r.get_json()
check('详情 ask/远程ID 提取', d['remote'] == '123456' and d['ask'] == '打印不了', d)
check('详情含系统信息 fields', [f[0] for f in d['fields']] ==
      ['系统', '内存', 'CPU', 'IP地址', '故障类型', '联系人', '联系电话'],
      d.get('fields'))
check('详情 img_b64', len(d['img_b64']) > 50)
check('详情 it_options 含两工程师', len(d['it_options']) == 2, d.get('it_options'))

# ---------- 3) 工程师管理 ----------
print('== 工程师管理 ==')
r = c.get('/api/engineers')
engs = r.get_json()['engineers']
check('工程师列表', len(engs) == 2 and engs[0]['tags'] == ['打印机', '网络', '工程'], engs)
zid, lid = engs[0]['id'], engs[1]['id']

r = c.get('/api/tickets/1')
check('it_options 出现', len(r.get_json()['it_options']) == 2)

r = c.post('/api/engineers/%d' % zid, json={'name': '张三丰', 'mobile': '13911112222',
                                            'ext': '111', 'tags': ['网络', '软件', '工程']})
check('编辑工程师资料', r.get_json()['ok'], r.get_json())
r = c.get('/api/engineers')
check('资料已更新', r.get_json()['engineers'][0]['name'] == '张三丰')

r = c.post('/api/engineers/%d/reset_password' % zid, json={})
check('重置密码', r.get_json()['ok'] and '111111' in r.get_json()['msg'])

# 用工程师身份验证重置后的密码
c2 = srv.app.test_client()
r = c2.post('/api/login', data={'username': 'zhang', 'password': '111111'})
check('工程师用新密码登录', r.get_json()['ok'] and r.get_json()['role'] == '工程师',
      r.get_json())
r = c2.get('/api/engineers')
check('工程师无权管理', r.status_code == 403)
r = c2.get('/api/tickets')
d = r.get_json()
check('工程师列表含匹配范围的未指派单',
      [t['id'] for t in d['tickets']] == [2]
      and d['tickets'][0]['engineer_id'] is None, d)

# ---------- 4) 工单操作 ----------
print('== 工单操作 ==')
r = c2.post('/api/tickets/1/action', json={'action': 'accept'})
check('工程师接单', r.get_json()['ok'], r.get_json())
r = c2.post('/api/tickets/1/action', json={'action': 'accept'})
d = r.get_json()
check('重复接单拒绝+popup', not d['ok'] and d.get('popup', {}).get('title') == '无法接单', d)
r = c2.post('/api/tickets/2/action', json={'action': 'close', 'ack': 'x'})
check('他人单不能完成', not r.get_json()['ok'])
r = c2.post('/api/tickets/1/action', json={'action': 'close', 'ack': '已换硒鼓，好了'})
check('完成自己的单', r.get_json()['ok'], r.get_json())

r = c.get('/poll/111222333')
d = r.get_json()
check('报修端 poll 到结果', len(d) == 1 and d[0]['_id'] == 1 and
      '硒鼓' in d[0]['ack'] and d[0]['rat'], d)

# 会话过期判断用：admin 指派工单2 给 李四
r = c.post('/api/tickets/2/action', json={'action': 'assign', 'it_uid': str(lid)})
check('管理员指派', r.get_json()['ok'], r.get_json())
c3 = srv.app.test_client()
r = c3.post('/api/login', data={'username': 'li', 'password': '111111'})
check('李四登录', r.get_json()['ok'])
r = c3.post('/api/tickets/2/action', json={'action': 'redo'})
check('本人重做（释放）', r.get_json()['ok'], r.get_json())
r = c.get('/api/tickets')
t2 = [x for x in r.get_json()['tickets'] if x['id'] == 2][0]
check('重做释放后 redo=1、open 且未指派',
      t2['redo'] == 1 and t2['open'] == 1 and t2['engineer_id'] is None, t2)
r = c3.post('/api/tickets/2/action', json={'action': 'accept'})
check('释放后重新接单', r.get_json()['ok'], r.get_json())
r = c3.post('/api/tickets/2/action', json={'action': 'close', 'ack': '重做完成'})
check('重做后可再完成', r.get_json()['ok'])

r = c2.post('/api/tickets/2/action', json={'action': 'redo'})
check('非本人不能重做已完成的单', not r.get_json()['ok'])

# 管理员对已完成单：改派重新打开并换工程师
r = c.post('/api/tickets/2/action', json={'action': 'assign', 'it_uid': str(zid)})
check('管理员改派已完成的单', r.get_json()['ok'] and '重新打开' in r.get_json()['msg'],
      r.get_json())
r = c.get('/api/tickets')
t2 = [x for x in r.get_json()['tickets'] if x['id'] == 2][0]
check('改派后重新打开且工程师为张三', t2['open'] == 1 and t2['engineer'] == '张三丰', t2)
r = c3.post('/api/tickets/2/action', json={'action': 'close', 'ack': 'x'})
check('改派后旧工程师不能完成', not r.get_json()['ok'])  # 李四已不是该单工程师
r = c2.post('/api/tickets/2/action', json={'action': 'close', 'ack': '改派后完成'})
check('改派后的张三可完成', r.get_json()['ok'], r.get_json())
r = c.get('/api/tickets')
t2 = [x for x in r.get_json()['tickets'] if x['id'] == 2][0]
check('再次完成后 ack 更新', t2['open'] == 0 and t2['ack'] == '改派后完成', t2)

# 管理员重做已完成的单 → 重新打开
r = c.post('/api/tickets/2/action', json={'action': 'redo'})
check('管理员重做已完成的单', r.get_json()['ok'], r.get_json())
r = c.get('/api/tickets')
t2 = [x for x in r.get_json()['tickets'] if x['id'] == 2][0]
check('重做后重新打开 redo=1', t2['open'] == 1 and t2['redo'] == 1, t2)
r = c2.post('/api/tickets/2/action', json={'action': 'close', 'ack': '重开后再完成'})
check('重开后可再完成', r.get_json()['ok'], r.get_json())

# ---------- 5) 归档 ----------
print('== 归档 ==')
r = c.post('/api/tickets/1/archive', json={'archive': 1})
check('归档工单1', r.get_json()['ok'], r.get_json())
r = c.get('/api/tickets')
check('归档后不在列表', [x['id'] for x in r.get_json()['tickets']] == [2])
r = c.get('/archive?st=archived')
html = r.data.decode('utf-8')
check('归档页包含工单1', '#1' in html or '>1<' in html, html[:200])
r = c.get('/archive?kw=硒鼓')
check('归档关键字搜索', '硒鼓' in r.data.decode('utf-8'))
r = c.get('/archive/export.csv?kw=硒鼓')
csv = r.data.decode('utf-8-sig')
check('CSV 导出', '硒鼓' in csv and '工单号' in csv, csv[:120])
r = c.post('/api/tickets/1/archive', json={'archive': 0})
check('取消归档', r.get_json()['ok'])
r = c.get('/api/tickets')
check('恢复后回到列表', [x['id'] for x in r.get_json()['tickets']] == [2, 1])

# ---------- 6) 网页后台 ----------
print('== 网页后台 ==')
r = c.get('/')
html = r.data.decode('utf-8')
check('看板渲染', '工单看板' in html and '归档查询' in html)
r = c.get('/engineers')
check('工程师管理页', '张三丰' in r.data.decode('utf-8'))
r = c.get('/terminals')
html = r.data.decode('utf-8')
check('终端列表页含登记终端', '111222333' in html and 'Windows10' in html, html[:300])
r = c.get('/login')
check('登录页', '工单报修系统' in r.data.decode('utf-8'))
# 未登录跳转
r = srv.app.test_client().get('/')
check('未登录跳登录页', r.status_code == 302 and '/login' in r.headers['Location'])

# ---------- 7) 故障类型与工程师支持范围同步 ----------
print('== 故障类型同步 ==')
r = c.get('/scopes')
sc = {s['scope']: s['phones'] for s in r.get_json()}
check('编辑后类型同步(软件新增/工程保留)', '软件' in sc and '工程' in sc, sc)
check('软件=张三新手机', sc['软件'] == ['13911112222'], sc)
r = c.get('/engineers')
html = r.data.decode('utf-8')
check('工程师页显示可选范围', '工程' in html and '打印机' in html)
r = c.get('/archive')
check('归档页类型筛选来自工程师tags', '工程' in r.data.decode('utf-8'))

# ---------- 8) 删除权限 ----------
print('== 删除 ==')
r = c2.delete('/api/tickets/2')
check('工程师无权删除', r.status_code == 403)
r = c.delete('/api/tickets/2')
check('管理员删除', r.get_json()['ok'])
r = c.get('/api/tickets')
check('删除后列表', [x['id'] for x in r.get_json()['tickets']] == [1])

print('\nALL SERVER TESTS PASS (%d checks)' % len(passed))
