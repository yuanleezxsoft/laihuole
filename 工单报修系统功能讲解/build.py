#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成《工单报修系统功能讲解》演示文稿。"""
import os
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE
from PIL import Image

BASE = os.path.dirname(os.path.abspath(__file__))
A = os.path.join(BASE, 'assets')
OUT = os.path.join(BASE, '工单报修系统功能讲解.pptx')

W, H = 1280, 720
def I(px): return Inches(px / 96.0)
def C(hexs): return RGBColor.from_string(hexs.lstrip('#'))

BG = C('FFFFFF'); TEXT = C('1F2328'); ACCENT = C('1D46EE')
SEC = C('6E8BC4'); HILITE = C('1E3A9B'); LIGHT = C('F2F4F8')
LINE = C('D0D0D0'); MUTED = C('646A73'); DEEP = C('12161A'); WHITE = C('FFFFFF')
CN = 'Microsoft YaHei'; EN = 'Arial'

prs = Presentation()
prs.slide_width = I(W); prs.slide_height = I(H)
BLANK = prs.slide_layouts[6]


def slide(bg=BG):
    s = prs.slides.add_slide(BLANK)
    s.background.fill.solid(); s.background.fill.fore_color.rgb = bg
    return s


def rect(s, x, y, w, h, fill=None, line=None, lw=1):
    sh = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, I(x), I(y), I(w), I(h))
    if fill is None:
        sh.fill.background()
    else:
        sh.fill.solid(); sh.fill.fore_color.rgb = fill
    if line is None:
        sh.line.fill.background()
    else:
        sh.line.color.rgb = line; sh.line.width = Pt(lw * 0.75)
    sh.shadow.inherit = False
    return sh


def text(s, x, y, w, h, content, size=20, color=TEXT, bold=False,
         align=PP_ALIGN.LEFT, font=CN, spacing=1.35, valign=MSO_ANCHOR.TOP):
    tb = s.shapes.add_textbox(I(x), I(y), I(w), I(h))
    tf = tb.text_frame
    tf.clear(); tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = valign
    lines = content.split('\n')
    for idx, line in enumerate(lines):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.text = line
        p.alignment = align
        p.line_spacing = spacing
        p.space_after = Pt(size * 0.25)
        for r in p.runs:
            r.font.name = font
            r.font.size = Pt(size * 0.75)
            r.font.bold = bold
            r.font.color.rgb = color
    return tb


def rule(s, x, y, w, color=LINE, lw=1):
    sh = rect(s, x, y, w, max(1, lw), fill=color)
    return sh


def image_fit(s, name, x, y, w, h, border=False):
    path = os.path.join(A, name)
    iw, ih = Image.open(path).size
    scale = min(w / iw, h / ih)
    dw, dh = iw * scale, ih * scale
    px, py = x + (w - dw) / 2, y + (h - dh) / 2
    if border:
        rect(s, px - 2, py - 2, dw + 4, dh + 4, line=LINE, lw=1)
    s.shapes.add_picture(path, I(px), I(py), I(dw), I(dh))
    return px, py, dw, dh


def page_header(s, kicker, title, page):
    text(s, 60, 60, 700, 24, kicker, 14, MUTED, False, spacing=1.0)
    text(s, 60, 100, 1160, 62, title, 36, TEXT, True, spacing=1.1)
    rule(s, 60, 166, 1160)
    text(s, 1160, 672, 60, 22, '%02d' % page, 14, MUTED, False,
         align=PP_ALIGN.RIGHT, spacing=1.0)


def bullet(s, x, y, w, items, size=20, gap=42, color=TEXT):
    for i, item in enumerate(items):
        rect(s, x, y + i * gap + 9, 8, 8, fill=ACCENT)
        text(s, x + 22, y + i * gap, w - 22, gap - 4, item, size, color,
             False, spacing=1.3)


# ---------- P1 封面 ----------
s = slide(DEEP)
rect(s, 60, 176, 10, 250, fill=ACCENT)
text(s, 100, 170, 760, 130, '工单报修系统', 72, WHITE, True, spacing=1.05)
text(s, 100, 312, 760, 50, '功能讲解', 36, WHITE, True, spacing=1.1)
text(s, 100, 392, 760, 40, '内网部署  ·  一键报修  ·  按技能派单  ·  处理闭环',
     24, C('B8C6E8'), False, spacing=1.3)
text(s, 100, 470, 760, 30, '完美版  |  2026-12-05', 18, C('8C97A8'), False, spacing=1.0)
text(s, 915, 150, 260, 210, '3', 170, ACCENT, True, align=PP_ALIGN.CENTER,
     font=EN, spacing=1.0)
text(s, 915, 360, 260, 40, '端协同', 28, WHITE, False, align=PP_ALIGN.CENTER)

# ---------- P2 目录 ----------
s = slide()
text(s, 80, 70, 600, 70, '目录', 44, TEXT, True, spacing=1.1)
text(s, 80, 142, 600, 30, 'CONTENTS', 16, MUTED, False, font=EN, spacing=1.0)
toc = [('01', '系统概览', '03'), ('02', '报修端：一键报修与反馈确认', '04–05'),
       ('03', '工单管理端：接单、协作与闭环', '06–08'),
       ('04', '服务端与网页管理后台', '09–11'), ('05', '部署与授权', '12')]
for i, (num, name, pg) in enumerate(toc):
    y = 205 + i * 84
    text(s, 80, y, 100, 48, num, 30, ACCENT, True, font=EN, spacing=1.0)
    text(s, 190, y + 4, 780, 44, name, 24, TEXT, False, spacing=1.2)
    text(s, 1050, y + 8, 150, 38, pg, 18, MUTED, False, font=EN,
         align=PP_ALIGN.RIGHT, spacing=1.0)
    if i < len(toc) - 1:
        rule(s, 80, y + 66, 1120)

# ---------- P3 三端概览 ----------
s = slide()
page_header(s, '01 系统概览', '三端协同，数据留在单位内网', 3)
cols = [(60, 320, '01', '报修端', 'bdhelp_win7.exe\n全体终端用户\n一键报修 / 查看结果并确认'),
        (410, 360, '02', '工单管理端', '工单管理.exe\n工程师使用\n接单 / 完成 / 协作 / 重做'),
        (800, 420, '03', '服务端', '工单服务端.exe\n运维管理员使用\nGUI 控制 / 网页后台 / SQLite')]
for x, w, num, title, desc in cols:
    rect(s, x, 205, w, 4, fill=ACCENT)
    text(s, x, 220, w, 60, num, 48, ACCENT, True, font=EN, spacing=1.0)
    text(s, x, 292, w, 50, title, 28, TEXT, True, spacing=1.1)
    text(s, x, 360, w, 180, desc, 20, TEXT, False, spacing=1.5)
    if x != 800:
        text(s, x + w + 6, 330, 24, 50, '→', 30, SEC, True, spacing=1.0)
text(s, 60, 585, 1160, 50,
     '报修终端只与服务端通信；所有工单、截图、终端档案都保存在服务端 data 目录。',
     20, HILITE, True, spacing=1.3)

# ---------- P4 报修端 ----------
s = slide()
page_header(s, '02 报修端', '一键报修，系统信息自动带全', 4)
image_fit(s, 'repair_client.png', 60, 190, 700, 430, border=True)
text(s, 60, 632, 700, 30, '报修端主界面：故障类型、电话、问题简述、联系人、自动截屏',
     14, MUTED, spacing=1.0)
text(s, 810, 190, 410, 50, '报修时自动完成四件事', 24, ACCENT, True, spacing=1.1)
bullet(s, 810, 258, 410, [
    '故障类型按钮由工程师支持范围自动同步，按钮下方直接显示可联系手机号',
    '自动附带系统、内存、CPU、IP、联系人与宝东远程 ID',
    '默认自动截取全屏，截图随工单一起提交',
    '提交后等待工程师处理，收到回复后弹窗请报修人确认',
], 18, 68)

# ---------- P5 闭环流程 ----------
s = slide()
page_header(s, '02 处理闭环', '从报修到确认，每一步都有明确责任人', 5)
steps = [('1', '提交报修', '终端一键提交\n信息自动附带'),
         ('2', '精准推送', '故障类型匹配\n工程师弹窗响铃'),
         ('3', '接单处理', '抢单或管理员指派\n支持多人协作'),
         ('4', '完成回复', '填写处理结果\n反馈给报修人'),
         ('5', '客户确认', '弹窗确认闭环\n重做后再次反馈')]
for i, (n, t, d) in enumerate(steps):
    x = 60 + i * 236
    rect(s, x, 225, 200, 4, fill=ACCENT)
    text(s, x, 240, 200, 56, n, 42, ACCENT, True, font=EN, spacing=1.0)
    text(s, x, 306, 200, 44, t, 24, TEXT, True, spacing=1.1)
    text(s, x, 362, 200, 100, d, 18, TEXT, False, spacing=1.45)
    if i < 4:
        text(s, x + 200, 320, 36, 40, '→', 26, SEC, True, spacing=1.0)
rect(s, 60, 520, 1160, 100, fill=LIGHT)
text(s, 84, 540, 1110, 70,
     '重做机制：工程师点「重做」即释放工单——状态回到「已重做」并重新发给支持范围匹配的工程师，'
     '大家可再次抢单；已完成的单会先弹出确认框。重新完成后，新回复会再次推送给报修客户确认。',
     20, TEXT, False, spacing=1.45)

# ---------- P6 管理端主界面 ----------
s = slide()
page_header(s, '03 工单管理端', '工程师桌面端：登录、监控、工单面板', 6)
image_fit(s, 'manager_main.png', 60, 190, 570, 430, border=True)
text(s, 60, 632, 570, 30, '主界面：一机一码授权、账号登录、提示音设置、运行状态',
     14, MUTED, spacing=1.0)
text(s, 680, 190, 540, 50, '一机一码，功能按授权解锁', 24, ACCENT, True, spacing=1.1)
bullet(s, 680, 258, 540, [
    '未注册时，开始监控、工单面板、设置按钮全部禁用',
    '机器码发给管理员，用「工单管理注册机」签发注册码',
    '与服务端使用不同算法和注册机，两边注册码不能混用',
    '登录角色决定可见范围：工程师看自己的单和匹配支持范围的可抢单，管理员看全部',
], 18, 68)

# ---------- P7 工单面板 ----------
s = slide()
page_header(s, '03 工单面板', '一屏看完工单状态、详情与操作', 7)
image_fit(s, 'ticket_panel.png', 60, 190, 570, 440, border=True)
text(s, 650, 195, 570, 50, '左侧列表 · 右侧详情 · 底部操作', 24, ACCENT, True, spacing=1.1)
bullet(s, 650, 262, 570, [
    '列表标签显示已完成、已接单、已重做等状态；新工单弹窗并循环响铃，点「确认工单」停音',
    '详情区展示报修内容、截图、系统、内存、CPU、IP、联系人与远程 ID',
    '接单、完成、重做、删除、指派都在面板底部；指派支持 Ctrl 多选多人协作',
    '改派或归档后，原工程师面板中该单自动移除，双方状态保持一致',
], 18, 72)

# ---------- P8 协作与指派 ----------
s = slide()
page_header(s, '03 协作与指派', '管理员可把一张工单交给多人共同处理', 8)
text(s, 60, 200, 660, 50, '处理规则', 24, ACCENT, True, spacing=1.1)
bullet(s, 60, 268, 660, [
    '指派弹窗可多选工程师：第一个为主责，其余为协作人',
    '主责和协作人的面板都会显示这单，姓名显示为「张三、李四」',
    '所有成员都会收到弹窗+响铃提醒，组内任何一人都能完成或退回重做',
    '再次指派会整体重置处理组；只选一人时行为与原来完全一致',
], 18, 70)
text(s, 60, 570, 660, 60,
     '改派已完成单会重新打开为「已重做」状态，原工程师面板同步移除，新处理人收到提醒。',
     18, HILITE, True, spacing=1.35)
image_fit(s, 'engineer_edit.png', 770, 250, 450, 320, border=True)
text(s, 770, 590, 450, 40, '工程师资料维护：支持范围、手机号、密码重置',
     14, MUTED, spacing=1.0)

# ---------- P9 服务端 GUI ----------
s = slide()
page_header(s, '04 服务端', '图形界面管理，不再是命令行黑窗口', 9)
image_fit(s, 'server_gui.png', 60, 190, 700, 440, border=True)
text(s, 60, 640, 700, 28,
     '服务端主界面：授权状态、启动 / 停止 / 重启、运行状态与日志窗口',
     14, MUTED, spacing=1.0)
text(s, 810, 190, 410, 50, '界面上能做什么', 24, ACCENT, True, spacing=1.1)
bullet(s, 810, 258, 410, [
    '一键启动、停止、重启服务，端口可在停止时修改',
    '实时状态显示运行中 / 已停止，日志窗口逐条显示请求与服务事件',
    '内置网页后台入口，默认管理员 admin / 111111',
    '独立一机一码：SRV- 机器码、SVL- 注册码，专用注册机签发',
], 18, 72)

# ---------- P10 后台：工程师管理 ----------
s = slide()
page_header(s, '04 网页管理后台', '工程师管理与故障类型自动同步', 10)
image_fit(s, 'web_engineers.png', 60, 190, 1160, 390, border=True)
text(s, 60, 600, 560, 55,
     '支持范围决定两件事：报修端的故障类型按钮，以及该类型的提醒手机号。',
     20, TEXT, True, spacing=1.35)
text(s, 650, 600, 570, 55,
     '新增 / 编辑 / 删除工程师，重置密码默认 111111；在职工程师的支持范围并集即故障类型来源。',
     18, MUTED, False, spacing=1.35)

# ---------- P11 后台：终端与归档 ----------
s = slide()
page_header(s, '04 网页管理后台', '终端档案与归档查询，历史随时可查', 11)
image_fit(s, 'web_terminals.png', 60, 190, 1160, 250, border=True)
text(s, 60, 470, 560, 50, '终端列表', 22, ACCENT, True, spacing=1.1)
text(s, 60, 526, 560, 110,
     '每台报修电脑的 MAC、IP、系统、内存 / CPU、远程 ID、联系人、报修数与未完成数；'
     '15 分钟内有请求即显示在线。', 18, TEXT, False, spacing=1.45)
text(s, 660, 470, 560, 50, '归档查询', 22, ACCENT, True, spacing=1.1)
text(s, 660, 526, 560, 110,
     '按时间、故障类型、工程师、关键字筛选历史工单，支持导出 CSV，用 Excel 直接打开分析。',
     18, TEXT, False, spacing=1.45)
rule(s, 640, 470, 2, color=LINE, lw=1)

# ---------- P12 部署与授权 ----------
s = slide()
page_header(s, '05 部署与授权', '三端各司其职，两套授权互不通用', 12)
rows = [('程序', '部署位置', '授权方式'),
        ('工单服务端.exe', '服务器一台，双击运行后点「启动」', '服务端注册机：SRV- 机器码 / SVL- 注册码'),
        ('工单管理.exe', '每位工程师电脑各装一份', '工单管理注册机：RSA 注册码'),
        ('bdhelp_win7.exe + config.ini', '全体报修终端，指向服务端 IP', '无需注册，开机自动登记')]
y = 200
for i, row in enumerate(rows):
    h = 56 if i == 0 else 72
    rect(s, 60, y, 1160, h, fill=ACCENT if i == 0 else (LIGHT if i % 2 else BG))
    text(s, 84, y + 14, 290, h - 18, row[0], 18, WHITE if i == 0 else TEXT,
         i == 0, spacing=1.2)
    text(s, 390, y + 14, 380, h - 18, row[1], 18, WHITE if i == 0 else TEXT,
         False, spacing=1.2)
    text(s, 790, y + 14, 410, h - 18, row[2], 18, WHITE if i == 0 else TEXT,
         False, spacing=1.2)
    y += h
text(s, 60, 575, 1160, 60,
     '数据全部保存在服务端 data 目录，备份只需拷贝该目录；服务端也可用源码方式运行在 CentOS 7（Python 3.8+）。',
     18, HILITE, True, spacing=1.35)

# ---------- P13 结尾 ----------
s = slide(DEEP)
rect(s, 60, 190, 10, 220, fill=ACCENT)
text(s, 100, 180, 1080, 70, '一句话概括', 32, C('B8C6E8'), False, spacing=1.1)
text(s, 100, 262, 1080, 200,
     '内网部署、一键报修、按技能派单、\n多人协作、处理反馈全程闭环。',
     40, WHITE, True, spacing=1.4)
text(s, 100, 540, 1080, 40, '完美版 · 2026-12-05   |   Q & A', 20, C('8C97A8'),
     False, spacing=1.0)

prs.save(OUT)
print('saved:', OUT, 'slides:', len(prs.slides._sldIdLst))
