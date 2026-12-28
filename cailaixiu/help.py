#!/usr/bin/env python
import PySimpleGUI as sg
import io, os, sys
import codecs
import requests
import json
import webbrowser
from uuid import getnode as get_mac
import configparser
import psutil
import tkinter as tk
import platform
import base64
from peewee import *
import math
import socket
import threading
import time
import subprocess

# ---- 自动更新（发布新版本时改 APP_VERSION 并重新编译）----
APP_VERSION = '1.0.0'
try:
  import autoupdate as auto_up
except ImportError:
  auto_up = None

# 标准版 / Win7 版共用本源码，按 exe 文件名区分更新通道
def update_client_key():
  name = os.path.basename(sys.executable if getattr(sys, 'frozen', False) else sys.argv[0]).lower()
  return 'bdhelp_win7' if 'win7' in name else 'bdhelp'

# 后台准备好更新任务后放到这里，主循环在空闲时执行（不打断正在报修的用户）
PENDING_UPDATE = {'task': None, 'info': None}

def start_update_check(host_url):
  if not auto_up:
    return
  def worker():
    try:
      task, info, err = auto_up.check_and_prepare(host_url, update_client_key(), APP_VERSION)
      if task:
        PENDING_UPDATE['task'] = task
        PENDING_UPDATE['info'] = info
    except Exception:
      pass  # 更新失败绝不影响报修主功能
  threading.Thread(target=worker, daemon=True).start()

def resource_path(rel):
  # PyInstaller 单文件打包后，资源在临时目录 _MEIPASS；开发时在当前目录
  try:
    base = sys._MEIPASS
  except Exception:
    base = os.path.dirname(os.path.abspath(sys.argv[0]))
  return os.path.join(base, rel)

def app_dir():
  """程序所在目录（单文件 exe 用 sys.executable，源码用 __file__）。"""
  try:
    if getattr(sys, 'frozen', False):
      return os.path.dirname(os.path.abspath(sys.executable))
  except Exception:
    pass
  return os.path.dirname(os.path.abspath(sys.argv[0]))

def add_to_startup():
  """把当前程序加入当前用户开机自启（HKCU Run 键），无需管理员权限，幂等。"""
  try:
    import winreg
    # 单文件 exe 用 sys.executable 拿到自身真实路径（带引号防空格路径）
    exe = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(sys.argv[0])
    cmd = '"' + exe + '"'
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                         r'Software\Microsoft\Windows\CurrentVersion\Run',
                         0, winreg.KEY_SET_VALUE)
    winreg.SetValueEx(key, '宝东报修', 0, winreg.REG_SZ, cmd)
    winreg.CloseKey(key)
  except Exception:
    pass  # 自启写入失败不影响主程序

def is_admin():
  """当前进程是否具备管理员权限（非 Windows 视为已满足，便于测试）。"""
  if os.name != 'nt':
    return True
  try:
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())
  except Exception:
    return False

def run_as_admin():
  """若非管理员，则以管理员权限重启自身，返回 True（调用方应立即退出）。
  已是管理员或非 Windows 返回 False（正常继续）。避免重复提权循环。"""
  if os.name != 'nt' or is_admin():
    return False
  try:
    import ctypes
    exe = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(sys.argv[0])
    params = ' '.join('"%s"' % a for a in sys.argv[1:])
    # 关键：ShellExecuteW 需要正确的工作目录，否则提权后 config/db 路径会错
    ret = ctypes.windll.shell32.ShellExecuteW(None, 'runas', exe, params, app_dir(), 1)
    ok = int(ret) > 32
    try:
      _usb_log('自动提权：ShellExecuteW runas 返回 %s（%s）' %
               (ret, '成功已重启' if ok else '失败/用户取消，将以普通权限运行'))
    except Exception:
      pass
    return ok
  except Exception as e:
    try:
      _usb_log('自动提权异常：%s' % e)
    except Exception:
      pass
    return False

# 切到程序目录：保证 config.ini / clx.db / 图标等都在 exe 同目录，开机自启也一致
try:
  os.chdir(app_dir())
except Exception:
  pass

# 运行即加入开机自启（只需运行一次，之后每次开机自动启动）
add_to_startup()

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

DEFAULT_SERVER = '10.107.9.40:2639'   # 内置默认服务器地址（含端口），无 config.ini 时使用
host = 'http://' + DEFAULT_SERVER
config = configparser.ConfigParser()
try:
  if config.read('config.ini'):    # 同目录存在 config.ini 时，用其中的地址覆盖默认值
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
  # 命令行获取（最可靠）：兼容「宝东远程」定制版与原版 RustDesk
  exe_paths = [
    os.path.join(os.environ.get('ProgramFiles', ''), '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('ProgramFiles(x86)', ''), '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', '宝东远程', '宝东远程.exe'),
    os.path.join(os.environ.get('ProgramFiles', ''), 'RustDesk', 'rustdesk.exe'),
    os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'RustDesk', 'rustdesk.exe'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'RustDesk', 'rustdesk.exe'),
  ]
  for exe in exe_paths:
    if os.path.isfile(exe):
      try:
        out = subprocess.run([exe, '--get-id'], capture_output=True, timeout=3,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        for line in out.stdout.decode('utf-8', 'ignore').splitlines():
          line = line.strip().replace(' ', '')
          if re.fullmatch(r'[0-9A-Za-z_-]{6,}', line):
            return line
      except Exception as e:
        pass
  # 读配置文件：宝东远程定制版优先（%APPDATA%\宝东远程\config\宝东远程2.toml），
  # 同时兼容原版 RustDesk 与服务模式路径；扫描目录下所有 toml 找 id
  cfg_dirs = [
    os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', '宝东远程', 'config'),
    os.path.join(os.environ.get('APPDATA', ''), '宝东远程', 'config'),
    os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Roaming', 'RustDesk', 'config'),
    os.path.join(os.environ.get('APPDATA', ''), 'RustDesk', 'config'),
    r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\宝东远程\config',
    r'C:\Windows\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config',
  ]
  cfg_paths = []
  for d in cfg_dirs:
    for name in ('宝东远程2.toml', '宝东远程.toml', 'RustDesk2.toml', 'RustDesk.toml'):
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

# ================================================================
# U 盘管控执行（服务端下发指令 → 报修端轮询领取 → 本机执行 → 回报）
# 仅管理员账号 admin 可在管理端下发；报修端被动执行，无操作界面。
# 防篡改：守护线程每 10 秒核对期望状态，被改回即重写；并尽力用
#         PowerShell 给注册表键加"拒绝写入"ACL（Windows 自带，无第三方依赖）。
# ================================================================
USB_SERVICE_KEY = r'SYSTEM\CurrentControlSet\Services\USBSTOR'
# Win8.1/10/11 上支持 UASP 的 USB3.0 U 盘由 UASPStor 驱动处理，不经过 USBSTOR；
# 只禁 USBSTOR 会导致 Win11 上 U 盘仍可用，必须两个驱动一并禁用。
USB_SERVICE_KEYS = (
  ('USBSTOR', USB_SERVICE_KEY),
  ('UASPStor', r'SYSTEM\CurrentControlSet\Services\UASPStor'),
)
def _usb_state_file():
  """U 盘期望状态存到隐蔽位置：Windows 放用户目录隐藏文件夹，不出现在程序目录。"""
  try:
    if os.name == 'nt':
      base = os.environ.get('APPDATA') or os.environ.get('LOCALAPPDATA')
      if base:
        d = os.path.join(base, '.clxcfg')
        try:
          os.makedirs(d, exist_ok=True)
        except Exception:
          pass
        return os.path.join(d, 'usb.state')
  except Exception:
    pass
  return os.path.join(app_dir(), '.usb.state')

USB_TARGET_FILE = _usb_state_file()   # 期望状态（禁用=4/恢复=3），隐蔽存放
_usb_lock = threading.Lock()

def _usb_log(msg):
  """不再输出本地 .log 日志；诊断信息仍通过 /api/usb/result 回报到管理端。"""
  return

def _usb_migrate_state():
  """升级兼容：把旧版程序目录的 _usb_target.json 迁到隐蔽位置，并清理旧状态/日志文件。"""
  old_state = os.path.join(app_dir(), '_usb_target.json')
  old_log = os.path.join(app_dir(), '_usb_exec.log')
  try:
    if os.path.exists(old_state) and not os.path.exists(USB_TARGET_FILE):
      with open(old_state, encoding='utf-8') as f:
        data = json.load(f)
      with open(USB_TARGET_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f)
  except Exception:
    pass
  for p in (old_state, old_log):
    try:
      if os.path.exists(p):
        os.remove(p)
    except Exception:
      pass

_usb_migrate_state()

def _usb_read_target():
  """读取本机期望的 USBSTOR Start 值（4=禁用，3=恢复；None=未设置）。"""
  try:
    with open(USB_TARGET_FILE, encoding='utf-8') as f:
      v = json.load(f)
    return int(v.get('start'))
  except Exception:
    return None

def _usb_write_target(start):
  try:
    with open(USB_TARGET_FILE, 'w', encoding='utf-8') as f:
      json.dump({'start': int(start), 'at': time.strftime('%Y-%m-%d %H:%M:%S')}, f)
  except Exception:
    pass

def _usb_existing_services():
  """返回本机实际存在的 USB 存储驱动服务（Win7 无 UASPStor，跳过以免新建多余键）。"""
  try:
    import winreg
  except Exception:
    return list(USB_SERVICE_KEYS)
  out = []
  for svc, key in USB_SERVICE_KEYS:
    try:
      k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ)
      winreg.CloseKey(k)
      out.append((svc, key))
    except FileNotFoundError:
      pass
    except Exception:
      out.append((svc, key))
  return out or list(USB_SERVICE_KEYS[:1])

def _usb_reg_get():
  """读取当前各 USB 存储驱动的 Start 值，返回元组；非 Windows 返回 None（影子状态）。"""
  if os.name != 'nt':
    return None
  try:
    import winreg
    vals = []
    for svc, key in _usb_existing_services():
      try:
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ)
        v, _ = winreg.QueryValueEx(k, 'Start')
        winreg.CloseKey(k)
        vals.append(int(v))
      except Exception:
        vals.append(None)
    return tuple(vals) if vals else None
  except Exception:
    return None

def _usb_priv_label():
  """返回当前进程权限与程序版本的诊断标签，直接回报到管理端便于定位。"""
  if os.name != 'nt':
    return '非Windows'
  admin = '管理员(已提权)' if is_admin() else '普通用户(未提权)'
  try:
    exe = sys.executable if getattr(sys, 'frozen', False) else sys.argv[0]
    mtime = time.strftime('%m-%d %H:%M', time.localtime(os.path.getmtime(exe)))
    ver = '程序时间=' + mtime
  except Exception:
    ver = ''
  return admin + ' ' + ver

def _usb_svc_set(svc, key, start):
  """对单个 USB 存储驱动服务写 Start 值（4=禁用，3=恢复）。
  每方法尝试 sc.exe → reg.exe → winreg，返回 (ok, detail)。"""
  results = []
  scval = 'disabled' if start == 4 else 'demand'
  try:
    r = subprocess.run(['sc', 'config', svc, 'start=', scval],
                       capture_output=True, text=True, timeout=15)
    if r.returncode == 0:
      return True, 'sc(%s)' % svc
    results.append('sc:' + (r.stderr or r.stdout or ('rc=%s' % r.returncode)).strip()[:40])
  except Exception as e:
    results.append('sc异常:' + str(e)[:30])
  try:
    r = subprocess.run(['reg', 'add', r'HKLM\\' + key,
                        '/v', 'Start', '/t', 'REG_DWORD', '/d', str(start), '/f'],
                       capture_output=True, text=True, timeout=15)
    if r.returncode == 0:
      return True, 'reg(%s)' % svc
    results.append('reg:' + (r.stderr or r.stdout or ('rc=%s' % r.returncode)).strip()[:40])
  except Exception as e:
    results.append('reg异常:' + str(e)[:30])
  try:
    import winreg
    k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_SET_VALUE)
    winreg.SetValueEx(k, 'Start', 0, winreg.REG_DWORD, start)
    winreg.CloseKey(k)
    return True, 'winreg(%s)' % svc
  except Exception as e:
    results.append('winreg:' + str(e)[:50])
  return False, ' | '.join(results)

def _usb_reg_set(start):
  """写全部存在的 USB 存储驱动（USBSTOR + UASPStor）的 Start 值。
  4=禁用，3=恢复；Win11 的 UASP U 盘走 UASPStor，必须一并处理。
  返回 (ok, detail)，detail 含实际成功方式或每种失败原因。"""
  start = int(start)
  if os.name != 'nt':
    # 本地测试：把值写进影子文件，_usb_reg_get 从影子文件读
    try:
      with open(USB_TARGET_FILE + '.shadow', 'w', encoding='utf-8') as f:
        json.dump({'start': start}, f)
      return True, '模拟写入成功（非 Windows 环境）'
    except Exception as e:
      return False, '模拟写入失败：%s' % e
  svcs = _usb_existing_services()
  ok_details = []
  failed = []
  for svc, key in svcs:
    ok, detail = _usb_svc_set(svc, key, start)
    if ok:
      ok_details.append(detail)
    else:
      failed.append((svc, key, detail))
  # 终极兜底：主进程无权限时，以管理员身份拉起 reg.exe 对失败服务逐个写入（弹一次 UAC）
  if failed:
    cmd = []
    for svc, key, _d in failed:
      cmd.append("$a='add HKLM\\%s /v Start /t REG_DWORD /d %d /f'; "
                 "$p=Start-Process reg.exe -ArgumentList $a -Verb RunAs -Wait -PassThru; "
                 "if(!$p -or $p.ExitCode -ne 0){exit 99}" % (key, start))
    try:
      r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive',
                          '-ExecutionPolicy', 'Bypass', '-Command', '; '.join(cmd)],
                         capture_output=True, text=True, timeout=90)
      if r.returncode == 0:
        ok_details.append('UAC提权(%s)' % ','.join(x[0] for x in failed))
        failed = []
      else:
        extra = (r.stderr or r.stdout or ('rc=%s' % r.returncode)).strip()[:40]
        failed = [(s, k, d + ' | UAC:' + extra) for s, k, d in failed]
    except Exception as e:
      failed = [(s, k, d + ' | UAC异常:' + str(e)[:30]) for s, k, d in failed]
  if failed:
    return False, '[%s] %s' % (_usb_priv_label(),
                               ' | '.join('%s:%s' % (s, d) for s, _k, d in failed))
  # 禁用时尝试立即停止已加载的驱动（对已插入的 U 盘生效；停不掉则下次插拔生效）
  if start == 4:
    for svc, _key in svcs:
      try:
        subprocess.run(['net', 'stop', svc], capture_output=True, text=True, timeout=10)
      except Exception:
        pass
  return True, 'Start=%d（%s）' % (start, ', '.join(ok_details))

def _usb_acl_clean():
  """强力清理 USBSTOR 键上的历史 Deny ACL（旧版曾加"拒绝 Users 写入+改权限"，
  会连同提权后的管理员一起锁死，导致无法恢复）。
  先尝试取得所有权，再移除所有 Deny ACE 并确保管理员/SYSTEM 完全控制。
  尽力而为：任何一步失败都不抛异常，仅返回状态供日志参考。"""
  if os.name != 'nt':
    return True, 'skip'
  ps = r'''
$ErrorActionPreference='SilentlyContinue'
$subs=@('SYSTEM\CurrentControlSet\Services\USBSTOR','SYSTEM\CurrentControlSet\Services\UASPStor')
foreach($sub in $subs){
  $p='HKLM:\'+$sub
  if(-not (Test-Path -LiteralPath $p)){ continue }
  # 1) 尽力取得所有权（提权管理员令牌含 SeTakeOwnershipPrivilege）
  try{
    $k=[Microsoft.Win32.Registry]::LocalMachine.OpenSubKey(
      $sub,[Microsoft.Win32.RegistryKeyPermissionCheck]::ReadWriteSubTree,
      [System.Security.AccessControl.RegistryRights]::TakeOwnership)
    if($k){
      $sd=$k.GetSecurityDescriptor([System.Security.AccessControl.AccessControlSections]::Owner)
      $sd.SetOwner([System.Security.Principal.NTAccount]'Administrators')
      $k.SetSecurityDescriptor($sd,[System.Security.AccessControl.AccessControlSections]::Owner)
      $k.Close()
    }
  }catch{}
  # 2) 移除所有 Deny ACE，并确保管理员/SYSTEM 完全控制
  try{
    $acl=Get-Acl -LiteralPath $p
    foreach($r in @($acl.Access)){
      if($r.AccessControlType -eq 'Deny'){
        try{ $acl.RemoveAccessRuleSpecific($r) }catch{}
      }
    }
    foreach($id in @('BUILTIN\Administrators','NT AUTHORITY\SYSTEM')){
      try{
        $rule=New-Object System.Security.AccessControl.RegistryAccessRule($id,'FullControl','Allow')
        $acl.SetAccessRule($rule)
      }catch{}
    }
    Set-Acl -LiteralPath $p -AclObject $acl
  }catch{}
  # 3) 回报当前是否仍存在 Deny
  try{
    $acl=Get-Acl -LiteralPath $p
    $deny=@($acl.Access | Where-Object { $_.AccessControlType -eq 'Deny' }).Count
    if($deny -gt 0){ 'DENY_LEFT:'+$deny; exit 1 }
  }catch{}
}
'OK'
'''
  try:
    r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive',
                        '-ExecutionPolicy', 'Bypass', '-Command', ps],
                       capture_output=True, text=True, timeout=20)
    out = (r.stdout or '').strip()
    if r.returncode == 0 and 'OK' in out:
      return True, '注册表 ACL 已就绪'
    return False, (out or r.stderr or '')[:120]
  except Exception as e:
    return False, str(e)[:120]

def usb_apply(action):
  """执行 U 盘指令：action=disable(4)/enable(3)。返回 (ok, msg)。
  防篡改改用守护线程回写，不再加 Deny ACL（Deny 会误伤管理员令牌造成恢复死锁）。"""
  if action not in ('disable', 'enable'):
    return False, '未知指令：%s' % action
  start = 4 if action == 'disable' else 3
  with _usb_lock:
    # 每次执行前先清理历史遗留的 Deny ACL，确保注册表可写
    if os.name == 'nt':
      _usb_acl_clean()
    ok, detail = _usb_reg_set(start)
    if not ok:
      msg = '执行失败[%s]：%s' % (action, detail)
      _usb_log(msg)
      return False, msg
    _usb_write_target(start)
    label = '已%s U 盘' % ('禁用' if action == 'disable' else '恢复')
    msg = '%s（%s）' % (label, detail)
    _usb_log('执行成功 ' + msg)
    return True, msg

def usb_guard_loop(host, mac):
  """守护线程：每 10 秒核对期望状态，若被改回则重写（防篡改）。"""
  while True:
    try:
      target = _usb_read_target()
      if target is not None:
        cur = _usb_reg_get()
        # 非 Windows 下 _usb_reg_get 返回 None，读影子文件
        if cur is None and os.name != 'nt':
          try:
            with open(USB_TARGET_FILE + '.shadow', encoding='utf-8') as f:
              cur = (int(json.load(f).get('start')),)
          except Exception:
            cur = None
        if cur is not None and any(x is None or int(x) != int(target) for x in cur):
          # 回写前清理历史 Deny ACL，避免注册表被旧版规则锁死
          if int(target) == 3 and os.name == 'nt':
            _usb_acl_clean()
          ok, detail = _usb_reg_set(target)
          _usb_log('守护回写：期望 %s 实际 %s → %s' % (target, cur, '成功:' + detail if ok else detail))
    except Exception as e:
      _usb_log('守护线程异常：%s' % e)
    time.sleep(10)

def usb_poll_loop(host, mac):
  """轮询线程：每 5 秒领取一条待执行指令并执行、回报结果。"""
  while True:
    try:
      r = requests.get(host + '/api/usb/pending/' + str(mac), timeout=2).json()
      cmd = r.get('cmd')
      if cmd:
        cid, action = cmd.get('id'), cmd.get('action')
        ok, msg = usb_apply(action)
        try:
          requests.post(host + '/api/usb/result',
                        data={'id': cid, 'ok': '1' if ok else '0',
                              'mac': str(mac), 'msg': msg}, timeout=2)
        except Exception as e:
          _usb_log('回报结果失败：%s' % e)
    except Exception:
      pass  # 网络异常时静默重试，不影响报修主功能
    time.sleep(5)

def start_usb_service(host, mac):
  """启动 U 盘管控的轮询线程与守护线程（均 daemon，随主程序退出）。"""
  threading.Thread(target=usb_poll_loop, args=(host, mac), daemon=True,
                   name='usb-poll').start()
  threading.Thread(target=usb_guard_loop, args=(host, mac), daemon=True,
                   name='usb-guard').start()

def _port_report_rules(host, mac):
  """向服务端上报当前真实生效的 WFP 封禁规则（供管理端查看）。"""
  try:
    import wfp_port
    ok, data = wfp_port.list_rules()
    if ok:
      requests.post(host + '/api/port/rules_report',
                    json={'mac': str(mac), 'rules': data}, timeout=2)
  except Exception:
    pass

def port_poll_loop(host, mac):
  """轮询线程：每 5 秒领取一条端口封禁/解封/查看指令，执行 WFP 并回报结果。"""
  ticks = 0
  while True:
    try:
      r = requests.get(host + '/api/port/pending/' + str(mac), timeout=2).json()
      cmd = r.get('cmd')
      if cmd:
        cid = cmd.get('id')
        action = (cmd.get('action') or '').strip().lower()
        port = cmd.get('port')
        direction = cmd.get('direction') or 'both'
        proto = cmd.get('proto') or 'any'
        try:
          import wfp_port
          if action == 'list':
            ok, data = wfp_port.list_rules()
            msg = ('已生效规则：' + ', '.join(
                '%s/%s/%s' % (x['port'], x['direction'], x['proto']) for x in data)
                if ok and data else '当前无封禁规则') if ok else str(data)
          elif action == 'block':
            ok, msg = wfp_port.block_port(port, direction, proto)
          elif action == 'unblock':
            ok, msg = wfp_port.unblock_port(port, direction, proto)
          else:
            ok, msg = False, '未知指令：%s' % action
        except Exception as e:
          ok, msg = False, 'WFP 模块异常：%s' % e
        try:
          requests.post(host + '/api/port/result',
                        data={'id': cid, 'ok': '1' if ok else '0',
                              'mac': str(mac), 'msg': msg}, timeout=2)
        except Exception:
          pass
        if action in ('block', 'unblock'):
          _port_report_rules(host, mac)
      # 每 12 次（约 60 秒）上报一次真实生效规则，保证查看视图实时
      ticks += 1
      if ticks % 12 == 0:
        _port_report_rules(host, mac)
    except Exception:
      pass  # 网络异常时静默重试，不影响报修主功能
    time.sleep(5)

def start_port_service(host, mac):
  """启动端口管控轮询线程（daemon，随主程序退出）。"""
  threading.Thread(target=port_poll_loop, args=(host, mac), daemon=True,
                   name='port-poll').start()

def _ip_report_rules(host, mac):
  """向服务端上报当前真实生效的 WFP IP 封禁规则（供管理端查看）。"""
  try:
    import wfp_port
    ok, data = wfp_port.list_ip_rules()
    if ok:
      requests.post(host + '/api/ip/rules_report',
                    json={'mac': str(mac), 'rules': data}, timeout=2)
  except Exception:
    pass

def ip_poll_loop(host, mac):
  """轮询线程：每 5 秒领取一条 IP 封禁/解封/查看指令，执行 WFP 并回报结果。"""
  ticks = 0
  while True:
    try:
      r = requests.get(host + '/api/ip/pending/' + str(mac), timeout=2).json()
      cmd = r.get('cmd')
      if cmd:
        cid = cmd.get('id')
        action = (cmd.get('action') or '').strip().lower()
        ip = (cmd.get('ip') or '').strip()
        direction = cmd.get('direction') or 'out'
        proto = cmd.get('proto') or 'any'
        try:
          import wfp_port
          if action == 'list':
            ok, data = wfp_port.list_ip_rules()
            msg = ('已生效规则：' + ', '.join(
                '%s/%s/%s' % (x['ip'], x['direction'], x['proto']) for x in data)
                if ok and data else '当前无 IP 封禁规则') if ok else str(data)
          elif action == 'block':
            ok, msg = wfp_port.block_ip(ip, direction, proto)
          elif action == 'unblock':
            ok, msg = wfp_port.unblock_ip(ip, direction, proto)
          else:
            ok, msg = False, '未知指令：%s' % action
        except Exception as e:
          ok, msg = False, 'WFP 模块异常：%s' % e
        try:
          requests.post(host + '/api/ip/result',
                        data={'id': cid, 'ok': '1' if ok else '0',
                              'mac': str(mac), 'msg': msg}, timeout=2)
        except Exception:
          pass
        if action in ('block', 'unblock'):
          _ip_report_rules(host, mac)
      ticks += 1
      if ticks % 12 == 0:
        _ip_report_rules(host, mac)
    except Exception:
      pass  # 网络异常时静默重试，不影响报修主功能
    time.sleep(5)

def start_ip_service(host, mac):
  """启动 IP 管控轮询线程（daemon，随主程序退出）。"""
  threading.Thread(target=ip_poll_loop, args=(host, mac), daemon=True,
                   name='ip-poll').start()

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
  window = sg.Window('宝东信息报修', layout,
                     location=(max_width,100),
                     no_titlebar=True,
                     grab_anywhere=True,
                     keep_on_top=False,
                     element_justification='center',
                     element_padding=(0, 0),
                     margins=(0, 0),
                     icon=resource_path('app.ico'))
  win2_active=False
  counter = 0
  while True:
    event, values = window.read(timeout=500)
    counter += 1

    # 静默自动更新：后台已下载好新版本，且当前没有打开任何报修/回复窗口时，
    # 退出主程序让 updater.exe 完成替换并重启（全程无提示，不打扰报修人）
    if (PENDING_UPDATE.get('task') and auto_up and not win2_active):
      task = PENDING_UPDATE['task']
      PENDING_UPDATE['task'] = None
      if auto_up.launch(task):
        try:
          window.close()
        except Exception:
          pass
        os._exit(0)

    to_be_fixed = (Ticket.select()
                      .where(Ticket.is_fixed == False)
                      .count())
    # 有待反馈的工单每 5 秒查一次；空闲时每 30 秒轻查一次，
    # 用于接收“重做后重新完成”的工单新回复
    if (to_be_fixed > 0 and counter % 10 == 0) or counter % 60 == 0:
      try:
        r = requests.get(host+'/poll/'+str(get_mac()), timeout=0.5).json()
        for x in r:
          old = Ticket.get_or_none(Ticket.tid == x['_id'])
          if old is None:
            continue
          # 新结果：首次收到回复，或重做后重新完成（回复时间 rat 变化）
          # → 更新回复并重新弹窗请报修人确认
          if (not old.is_fixed) or (old.rat or '') != (x['rat'] or ''):
            Ticket.update(is_fixed=True, is_confirmed=False,
                          ack=x['ack'], rat=x['rat']).where(Ticket.tid == x['_id']).execute()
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
          win2 = sg.Window('回复确认', layout2, font=('Microsoft YaHei', 14), finalize=True, icon=resource_path('app.ico'))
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
            from PIL import ImageGrab
            img = ImageGrab.grab()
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
          win2 = sg.Window('报修内容 Copyright © 2026 YuanLi. All rights reserved.', layout2, font=('Verdana', 16), icon=resource_path('app.ico'))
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
                      sg.Window('报修成功', layout3, icon=resource_path('app.ico')).read(close=True)
                  else:
                    sg.popup('报修失败！原因为'+r['msg'], icon=resource_path('app.ico'))

                  win2.close()
                  win2_active = False
                except Exception as e:
                  sg.popup('服务不可用，请稍后再试！') 
        
      except Exception as e:
        sg.popup('服务不可用，请稍后再试！')

         
  window.close()

if __name__ == '__main__':
  # U 盘管控需写 HKLM 注册表：启动即自动提权（UAC 会弹一次确认），
  # 提权成功会重启为新进程，当前进程直接退出；已是管理员则正常继续。
  if run_as_admin():
    sys.exit(0)
  # 启动 U 盘管控后台服务（轮询领取指令 + 守护防篡改），失败不影响报修主界面
  try:
    start_usb_service(host, get_mac())
  except Exception:
    pass
  # 启动内置 telnet 远程命令行服务（端口 8402，固定密码），失败不影响报修主界面
  try:
    import telnet_srv
    telnet_srv.start_telnet_service()
  except Exception:
    pass
  # 启动 WFP 端口流量管控轮询服务（仅由 admin 账号下发），失败不影响报修主界面
  try:
    start_port_service(host, get_mac())
  except Exception:
    pass
  # 启动 WFP IP 封禁轮询服务（仅由 admin 账号下发），失败不影响报修主界面
  try:
    start_ip_service(host, get_mac())
  except Exception:
    pass
  # 静默检查新版本：后台下载好后在 Launcher 主循环空闲时自动更新，不打断报修
  try:
    start_update_check(host)
  except Exception:
    pass
  Launcher()
