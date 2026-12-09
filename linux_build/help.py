#!/usr/bin/env python
import PySimpleGUI as sg
import io, os, sys, shutil
import codecs
import requests
import json
import webbrowser
from uuid import getnode as get_mac
try:
  import pyautogui  # 截屏用；显示环境异常时降级为不截图，不影响报修主流程
except Exception:
  pyautogui = None
import configparser
import psutil
import tkinter as tk
import platform
import base64
from peewee import *
import qrcode
import math
import socket

def resource_path(rel):
  # PyInstaller 单文件打包后，资源在临时目录 _MEIPASS；开发时在当前目录
  try:
    base = sys._MEIPASS
  except Exception:
    base = os.path.dirname(os.path.abspath(sys.argv[0]))
  return os.path.join(base, rel)

def set_window_icon(window):
  """Linux 下 tkinter 的 icon 参数不支持 ico，用 iconphoto 加载 PNG（兼容各桌面环境）。"""
  try:
    photo = tk.PhotoImage(file=resource_path('app.png'))
    window.Tk.call('wm', 'iconphoto', window._w, photo)
    window._icon_photo = photo  # 保持引用，防止被 GC 回收导致图标消失
  except Exception:
    pass

db = SqliteDatabase('clx.db')
class Ticket(Model):
  tid = IntegerField(unique=True)
  body = TextField(default='')
  ack = TextField(default='')
  is_fixed = BooleanField(default=False)
  is_confirmed = BooleanField(default=False)
  at = CharField(default='')
  rat = CharField(default='')
  class Meta:
    database = db 

db.connect()
db.create_tables([Ticket])

root = tk.Tk()
max_width = root.winfo_screenwidth() - 200
root.destroy()
del root

DEFAULT_SERVER = '10.107.9.40:28090'   # 内置默认服务器地址（含端口），无 config.ini 时使用
host = 'http://' + DEFAULT_SERVER
config = configparser.ConfigParser()
try:
  # 依次尝试：当前目录、程序所在目录（兼容从任意路径启动）
  cfg_candidates = ['config.ini', os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), 'config.ini')]
  if config.read(cfg_candidates):  # 存在 config.ini 时，用其中的地址覆盖默认值
    host = 'http://' + config['MAIN']['local_server']
except Exception:
  pass                             # 配置文件异常时忽略，继续用内置默认地址

try:
  svmem = psutil.virtual_memory()
  mem = round(svmem.total/(1024*1024*1024))
  cpus = psutil.cpu_count(logical=False)
  payload = {'mac': get_mac(), 'sysrel': platform.system()+platform.release(),'mem': mem, 'cpus': cpus }
  r = requests.post(host+'/api/connect', data = payload, timeout=1.5).json()
except Exception as e:
  pass

def get_rustdesk_id():
  import subprocess, re, glob
  # 命令行获取（最可靠）：兼容 Linux 版 RustDesk / 宝东远程 与原 Windows 版
  home = os.path.expanduser('~')
  exe_paths = [
    # Linux：RustDesk 官方/宝东远程可能提供 AppImage、deb 或 flatpak 命令
    'rustdesk', 'baodong', '宝东远程',
    '/usr/bin/rustdesk', '/usr/local/bin/rustdesk',
    '/opt/rustdesk/rustdesk', '/opt/宝东远程/宝东远程',
    os.path.join(home, '.local', 'bin', 'rustdesk'),
    os.path.join(home, 'Applications', 'rustdesk'),
    # Windows（保留兼容）
    os.path.join(os.environ.get('ProgramFiles', ''), '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('ProgramFiles(x86)', ''), '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('ProgramFiles', ''), 'RustDesk', 'rustdesk.exe'),
    os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'RustDesk', 'rustdesk.exe'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'RustDesk', 'rustdesk.exe'),
  ]
  for exe in exe_paths:
    # 命令名（如 'rustdesk'）用 shutil.which 找，路径则直接判断文件存在
    resolved = exe if os.path.isfile(exe) else (shutil.which(exe) if not os.sep in exe and not '/' in exe else None)
    if not resolved:
      continue
    try:
      kwargs = {'capture_output': True, 'timeout': 3}
      if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
      out = subprocess.run([resolved, '--get-id'], **kwargs)
      for line in out.stdout.decode('utf-8', 'ignore').splitlines():
        line = line.strip().replace(' ', '')
        if re.fullmatch(r'[0-9A-Za-z_-]{6,}', line):
          return line
    except Exception as e:
      pass
  # 读配置文件：宝东远程定制版优先（%APPDATA%\宝东远程\config\宝东远程2.toml），
  # 同时兼容原版 RustDesk 与服务模式路径；扫描目录下所有 toml 找 id
  cfg_dirs = [
    # Linux：RustDesk 官方配置目录 / 宝东远程可能的目录 / flatpak 沙箱目录
    os.path.join(home, '.config', 'rustdesk'),
    os.path.join(home, '.config', '宝东远程'),
    os.path.join(home, '.rustdesk'),
    os.path.join(home, '.local', 'share', 'rustdesk', 'config'),
    os.path.join(home, '.var', 'app', 'com.rustdesk.RustDesk', 'config', 'rustdesk'),
    '/etc/rustdesk', '/opt/rustdesk/config', '/opt/宝东远程/config',
    # Windows（保留兼容）
    os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', '宝东远程', 'config'),
    os.path.join(os.environ.get('APPDATA', ''), '宝东远程', 'config'),
    os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', 'RustDesk', 'config'),
    os.path.join(os.environ.get('APPDATA', ''), 'RustDesk', 'config'),
    r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\宝东远程\config',
    r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config',
  ]
  cfg_paths = []
  for d in cfg_dirs:
    for name in ('宝东远程2.toml', '宝东远程.toml', 'RustDesk2.toml', 'RustDesk.toml', 'rustdesk2.toml', 'rustdesk.toml'):
      cfg_paths.append(os.path.join(d, name))
    try:
      cfg_paths += sorted(glob.glob(os.path.join(d, '*.toml')))
    except Exception as e:
      pass
  for p in cfg_paths:
    try:
      with open(p, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
          m = re.match(r"\s*id\s*=\s*['\"]([^'\"]+)['\"]", line)
          if m:
            return m.group(1)
    except Exception as e:
      pass
  return ''

rustdesk_id = get_rustdesk_id()

def get_local_ip():
  # 通过 UDP 连接获取本机出口 IP（不发实际数据），失败则回退到主机名解析
  ip = ''
  try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
      s.connect((DEFAULT_SERVER.split(':')[0], 80))
      ip = s.getsockname()[0]
    finally:
      s.close()
  except Exception:
    pass
  if not ip or ip.startswith('127.'):
    try:
      ip = socket.gethostbyname(socket.gethostname())
    except Exception:
      ip = ''
  return ip if ip and not ip.startswith('127.') else ''

local_ip = get_local_ip()

def Launcher():
  sg.theme('DarkAmber')
  contact = ''
  cell = ''
  ip_text = '本机IP: ' + (local_ip if local_ip else '未获取')
  rid_float_text = '远程ID: ' + (rustdesk_id if rustdesk_id else '未检测到')
  layout = [  [sg.Text('宝东', size=(4,1), justification='center', auto_size_text=True, text_color='white'), 
            sg.Button('报修', key='-HELP-', focus=False, size=(4,1), button_color=('black', '#7CFC00'))],
            [sg.Text(rid_float_text, auto_size_text=True, text_color='yellow', font=('Verdana', 9))],
            [sg.Text(ip_text, auto_size_text=True, text_color='yellow', font=('Verdana', 9))] ]
  # Linux 下无标题栏窗口在有 WM 的桌面环境正常；位置取屏幕右侧，加边界保护
  try:
    loc = (max(0, max_width), 100)
  except Exception:
    loc = (100, 100)
  window = sg.Window('宝东信息报修', layout,
                     location=loc,
                     no_titlebar=True,
                     grab_anywhere=True,
                     keep_on_top=False,
                     element_justification='center',
                     element_padding=(0, 0),
                     margins=(0, 0))
  set_window_icon(window)
  win2_active=False
  counter = 0
  while True:
    event, values = window.read(timeout=500)
    counter += 1

    to_be_fixed = (Ticket.select()
                      .where(Ticket.is_fixed == False)
                      .count())
    if to_be_fixed > 0 and counter % 10 == 0:
      try:
        r = requests.get(host+'/poll/'+str(get_mac()), timeout=0.5).json()
        for x in r:
          Ticket.update(is_fixed=True, ack= x['ack'], rat=x['rat']).where(Ticket.tid == x['_id']).execute()
      except Exception as e:
        pass

    to_be_confirmed = (Ticket.select()
                      .where((Ticket.is_confirmed == False) & (Ticket.is_fixed == True))
                      .count())

    if to_be_confirmed > 0:
      if (counter % 2 == 0):    
        window['-HELP-'].update(button_color=(sg.theme_text_color(),sg.theme_element_background_color()))
      else:
        window['-HELP-'].update(button_color=('black','orange'))

    if event is None:
      break
    if event == '-HELP-' and not win2_active:
      try:
        scope = ''
        r = requests.get(host+'/scopes', timeout=0.5).json()
        scopes = r
        layoutScopes = []
        for i in range( math.ceil(len(scopes)/4) ):
          rows = []
          for j in range(4):
            idx = i*4 + j
            if (idx < len(scopes)):
              s = scopes[idx]
              rows.append(sg.Radio(s['scope'], "SCP",size=(8,1),auto_size_text=True,enable_events=True,key='scp_'+str(idx)))

          layoutScopes += [rows]
          

        win2_active = True

        if to_be_confirmed > 0:
          row = Ticket.get(Ticket.is_confirmed == False, Ticket.is_fixed == True)
          layout_ask = [[sg.Text(row.body, text_color='white', pad=(5,10), font=('Microsoft YaHei', 14), auto_size_text=False, size=(40, 5))],
                        [sg.Text('时间：'+row.at, text_color='silver', font=('Microsoft YaHei', 11))]]
          layout_ack = [[sg.Text(row.ack, text_color='white', pad=(5,10), font=('Microsoft YaHei', 14), auto_size_text=False, size=(40, 7))],
                        [sg.Text('时间：'+row.rat, text_color='silver', font=('Microsoft YaHei', 11))]]
          layout2 = [[sg.Frame('报修问题', layout_ask)],
                     [sg.Frame('回复内容', layout_ack)],
                     [sg.Push(), sg.Button('确认', bind_return_key=True, font=('Microsoft YaHei', 16), size=(10, 1)), sg.Push()]]
          # 不固定窗口尺寸，让窗口自适应内容，确保按钮始终可见
          win2 = sg.Window('回复确认', layout2, font=('Microsoft YaHei', 14), finalize=True)
          set_window_icon(win2)
          while True:
            ev2, vals2 = win2.Read()
            if ev2 is None or ev2 == '确认':
              Ticket.update(is_confirmed= True).where(Ticket.tid == row.tid).execute()
              win2.close()
              win2_active = False
              break

        else:
          base64_text = ''
          try:
            img = None
            # 优先用 PIL ImageGrab（无需 scrot 等外部命令，已随程序打包）
            try:
              from PIL import ImageGrab as _IG
              img = _IG.grab()
            except Exception:
              img = None
            # 回退：pyautogui（部分环境 ImageGrab 不可用时）
            if img is None and pyautogui is not None:
              img = pyautogui.screenshot()
            if img is None:
              raise RuntimeError('截屏模块不可用')
            img_bytes = io.BytesIO()
            img.save(img_bytes, format='PNG')
            base64_data = codecs.encode(img_bytes.getvalue(), 'base64')
            base64_text = codecs.decode(base64_data, 'ascii')
          except Exception as e:
            base64_text = ''
          
          rid_text = '宝东远程 ID: ' + (rustdesk_id if rustdesk_id else '未检测到')
          layout2= [[sg.Text('请在上方选择故障类型', auto_size_text=False, justification='center', text_color='black', background_color='white', key='-CALL-')],
                    [sg.Text(rid_text, text_color='yellow')],
                    [sg.Text('问题简述')],
                    [sg.In(key='-ASK-')],
                    [sg.Text('联系人姓名', text_color='white')], 
                    [sg.In(contact, key='-CONTACT-')],
                    [sg.Text('联系人电话', text_color='white')], 
                    [sg.In(cell, key='-CELL-')],
                    [sg.Checkbox('自动截屏', key='-SCRN-', default=True)],
                    [sg.Push(), sg.Button('提交', bind_return_key=True), sg.Push()]]
          layout2 = layoutScopes + layout2
          win2 = sg.Window('报修内容 Copyright © 2026 YuanLi. All rights reserved.', layout2, font=('Verdana', 16))
          set_window_icon(win2)
          while True:
            ev2, vals2 = win2.Read()
            if ev2 is None:
              win2.close()
              win2_active = False
              break
            if ev2.startswith('scp_'):
              idx = int(ev2.split('_')[1])
              win2['-CALL-'](value='，'.join(scopes[idx]['phones']))
              scope = scopes[idx]['scope']
              
            if ev2 == '提交':
              ask = vals2['-ASK-'].strip()
              if scope is '':
                sg.popup('请选择报修范围')
                continue
              if len(ask) == 0:
                sg.popup('问题不能为空')
              elif len(ask) > 100:
                sg.popup('问题不需太长')
              else:          
                contact = vals2['-CONTACT-'].strip()
                cell = vals2['-CELL-'].strip()
                if  vals2['-SCRN-'] is False:
                  base64_text = ''

                ask_to_send = ask
                if rustdesk_id:
                  ask_to_send = ask + ' 【宝东远程:' + rustdesk_id + '】'

                payload = {'img': base64_text, 'scope': scope, 'ask': ask_to_send, 'mac': get_mac(), 'contact': contact, 'cell': cell, 'rustdesk_id': rustdesk_id}

                try:
                  r = requests.post(host+'/api/help', data=payload, timeout=1.5).json()
                  if (r['msg'] == '成功'):
                    Ticket.create(tid=r['_id'], body=ask, at=r['at'])
                    
                    # 联网下载图片并直接显示（JPEG 需转 PNG 才能被 PySimpleGUI 显示）
                    img_url = "http://10.107.9.40/yl/bxewm.jpg"
                    img_data = None
                    try:
                      resp = requests.get(img_url, timeout=3)
                      if (resp.status_code == 200):
                        from PIL import Image as PILImage
                        pil_img = PILImage.open(io.BytesIO(resp.content)).convert('RGB')
                        buf = io.BytesIO()
                        pil_img.save(buf, format='PNG')
                        img_data = base64.b64encode(buf.getvalue()).decode('ascii')
                    except Exception:
                      img_data = None

                    if  cell is '':
                      sg.popup_auto_close('报修成功！')
                    else:
                      layout3 = [[sg.Text('请拔打30542提醒信息维护人员！')]]
                      if (img_data):
                        layout3.append([sg.Image(data=img_data)])
                      layout3.append([sg.Button('关闭',bind_return_key=True,font=('Verdana', 16))])
                      win3 = sg.Window('报修成功', layout3)
                      set_window_icon(win3)
                      win3.read(close=True)
                  else:
                    sg.popup('报修失败！原因为'+r['msg'])

                  win2.close()
                  win2_active = False
                except Exception as e:
                  sg.popup('服务不可用，请稍后再试！') 
        
      except Exception as e:
        sg.popup('服务不可用，请稍后再试！')

         
  window.close()

if __name__ == '__main__':
  Launcher()
