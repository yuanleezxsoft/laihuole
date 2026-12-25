# -*- coding: utf-8 -*-
"""GitHub Actions 云端编译驱动：PyInstaller 打包三端 Windows exe。
由 .github/workflows/build.yml 在 windows runner 上调用。
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
ART = os.path.join(ROOT, 'artifacts')
os.makedirs(ART, exist_ok=True)

# Windows runner 默认 cp1252 控制台无法输出中文，强制 UTF-8 且容错
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
except Exception:
    pass

PYI = [sys.executable, '-m', 'PyInstaller']
# 共享模块 autoupdate.py 在仓库根目录，编译时加入模块搜索路径，
# 使 notify.py / help.py 里的 `import autoupdate` 能被 PyInstaller 收集。
SEARCH_PATH = ['--paths', ROOT]


def run(args, cwd):
    print('\n===== BUILD:', ' '.join(args), '=====', flush=True)
    ret = subprocess.run(args, cwd=cwd)
    if ret.returncode != 0:
        print('BUILD FAILED with code', ret.returncode, flush=True)
        sys.exit(ret.returncode)


def collect(subdir, exe_name):
    src = os.path.join(ROOT, subdir, 'dist', exe_name + '.exe')
    if not os.path.isfile(src):
        print('MISSING EXE:', src, flush=True)
        sys.exit(2)
    dst = os.path.join(ART, exe_name + '.exe')
    shutil.copy2(src, dst)
    print('COLLECTED:', dst, os.path.getsize(dst), 'bytes', flush=True)


# ---------- 1. 工单管理端 notify ----------
notify_dir = os.path.join(ROOT, 'notify')
run(PYI + SEARCH_PATH + [
    '--hidden-import', 'autoupdate',
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', '工单提示音',
    '--icon', 'app.ico',
    '--add-data', 'notify.wav;.',
    '--add-data', 'yuanli-badge-gold-full-transparent.png;.',
    '--add-data', 'app.ico;.',
    'notify.py',
], notify_dir)
collect('notify', '工单提示音')

# ---------- 2. 服务端 server ----------
server_dir = os.path.join(ROOT, 'server')
run(PYI + [
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', '工单服务端',
    '--icon', os.path.join(notify_dir, 'app.ico'),
    '--add-data', 'yuanli-badge-gold-full-transparent.png;.',
    '--hidden-import', 'flask',
    '--hidden-import', 'werkzeug',
    'server_ui.py',
], server_dir)
collect('server', '工单服务端')

# ---------- 3. 报修端 cailaixiu ----------
repair_dir = os.path.join(ROOT, 'cailaixiu')
# 报修端源码目录缺 app.ico，从 notify 复制一份供图标/窗口使用
ico_src = os.path.join(notify_dir, 'app.ico')
ico_dst = os.path.join(repair_dir, 'app.ico')
if not os.path.isfile(ico_dst):
    shutil.copy2(ico_src, ico_dst)
run(PYI + SEARCH_PATH + [
    '--hidden-import', 'autoupdate',
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', 'bdhelp',
    '--icon', 'app.ico',
    '--add-data', 'app.ico;.',
    '--add-data', 'config.ini;.',
    '--hidden-import', 'PySimpleGUI',
    '--hidden-import', 'peewee',
    '--hidden-import', 'PIL',
    '--hidden-import', 'telnet_srv',
    '--hidden-import', 'wfp_port',
    'help.py',
], repair_dir)
collect('cailaixiu', 'bdhelp')

# ---------- 4. 通用独立更新器 updater.exe（纯标准库） ----------
updater_dir = os.path.join(ROOT, 'updater')
run(PYI + SEARCH_PATH + [
    '--hidden-import', 'autoupdate',
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', 'updater',
    'updater.py',
], updater_dir)
collect('updater', 'updater')

print('\n===== ALL BUILDS DONE =====', flush=True)
for name in os.listdir(ART):
    print(' -', name, os.path.getsize(os.path.join(ART, name)), 'bytes', flush=True)
