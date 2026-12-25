# -*- coding: utf-8 -*-
"""Win7 兼容版编译驱动：仅把报修端 help.py 打包为 bdhelp_win7.exe。

由 .github/workflows/build-win7.yml 在 Python 3.8 环境下调用。
关键点：Python 3.8 是官方最后支持 Windows 7 的版本；3.9 的 python39.dll
链接了 Win8.1+ 才有的系统库，导致 exe 在 Win7 上无法启动。
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
ART = os.path.join(ROOT, 'artifacts_win7')
os.makedirs(ART, exist_ok=True)

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
except Exception:
    pass

PYI = [sys.executable, '-m', 'PyInstaller']
# 共享模块 autoupdate.py 在仓库根目录，加入模块搜索路径以便 help.py import
SEARCH_PATH = ['--paths', ROOT]


def run(args, cwd):
    print('\n===== BUILD:', ' '.join(args), '=====', flush=True)
    ret = subprocess.run(args, cwd=cwd)
    if ret.returncode != 0:
        print('BUILD FAILED with code', ret.returncode, flush=True)
        sys.exit(ret.returncode)


def collect(subdir, exe_name, out_name):
    src = os.path.join(ROOT, subdir, 'dist', exe_name + '.exe')
    if not os.path.isfile(src):
        print('MISSING EXE:', src, flush=True)
        sys.exit(2)
    dst = os.path.join(ART, out_name + '.exe')
    shutil.copy2(src, dst)
    print('COLLECTED:', dst, os.path.getsize(dst), 'bytes', flush=True)


# ---------- 仅报修端 cailaixiu（Win7 兼容） ----------
repair_dir = os.path.join(ROOT, 'cailaixiu')
ico_src = os.path.join(ROOT, 'notify', 'app.ico')
ico_dst = os.path.join(repair_dir, 'app.ico')
if not os.path.isfile(ico_dst) and os.path.isfile(ico_src):
    shutil.copy2(ico_src, ico_dst)

run(PYI + SEARCH_PATH + [
    '--hidden-import', 'autoupdate',
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', 'bdhelp_win7',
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
collect('cailaixiu', 'bdhelp_win7', 'bdhelp_win7')

# ---------- 兼容 Win7 的通用更新器 updater.exe（纯标准库） ----------
updater_dir = os.path.join(ROOT, 'updater')
run(PYI + SEARCH_PATH + [
    '--hidden-import', 'autoupdate',
    '--onefile', '--noconsole', '--clean', '--noconfirm',
    '--name', 'updater',
    'updater.py',
], updater_dir)
collect('updater', 'updater', 'updater')

print('\n===== WIN7 BUILD DONE =====', flush=True)
for name in os.listdir(ART):
    print(' -', name, os.path.getsize(os.path.join(ART, name)), 'bytes', flush=True)
