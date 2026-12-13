#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客户端自动更新辅助模块（管理端 notify / 报修端 help 共用）。

只依赖 requests（两个客户端本来就有）。流程：
  probe()  -> 询问服务端 /api/update/check 是否有新版本
  stage()  -> 下载到程序目录 .update_dl/，校验 SHA256，写更新器任务文件
  launch() -> 以独立进程拉起 updater.exe，随后主程序退出完成替换

服务端只需要客户端传 client（notify / bdhelp / bdhelp_win7）和当前版本号。
"""
import hashlib
import json
import os
import subprocess
import sys

try:
    import requests
except ImportError:
    requests = None

DL_DIR = '.update_dl'          # 临时下载目录（更新器成功后会删除）
TASK_NAME = 'updater_task.json'
# 注意：版本号不在本文件定义，由各客户端调用时传入：
#   notify -> notify/notify.py 的 APP_VERSION
#   报修端 -> cailaixiu/help.py 的 APP_VERSION（标准版与 Win7 版共用）


def app_dir():
    """程序所在目录（单文件 exe 用 sys.executable）。"""
    try:
        if getattr(sys, 'frozen', False):
            return os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        pass
    return os.path.dirname(os.path.abspath(sys.argv[0]))


def main_exe():
    """主程序 exe 绝对路径；源码模式返回 None（不支持热更新）。"""
    if getattr(sys, 'frozen', False):
        return os.path.abspath(sys.executable)
    return None


def updater_exe():
    return os.path.join(app_dir(), 'updater.exe')


def probe(base_url, client, ver, timeout=3):
    """返回更新信息 dict；没有更新或失败返回 None。"""
    if not requests or not base_url:
        return None
    try:
        r = requests.get(base_url.rstrip('/') + '/api/update/check',
                         params={'client': client, 'ver': ver}, timeout=timeout)
        d = r.json()
        if d.get('update') and d.get('url') and d.get('sha256'):
            return d
    except Exception:
        pass
    return None


def stage(base_url, info, dl_timeout=180):
    """下载并校验，写好更新器任务文件。返回 (ok, task_path, 错误信息)。"""
    exe = main_exe()
    if not exe:
        return False, '', '源码模式不支持热更新'
    upd = updater_exe()
    if not os.path.isfile(upd):
        return False, '', '缺少 updater.exe'
    url = base_url.rstrip('/') + '/' + str(info['url']).lstrip('/')
    dest_dir = os.path.join(app_dir(), DL_DIR)
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except Exception as e:
        return False, '', str(e)
    fname = os.path.basename(str(info['url']).split('?')[0]) or 'update.exe'
    dest = os.path.join(dest_dir, fname)
    try:
        h = hashlib.sha256()
        with requests.get(url, stream=True, timeout=(5, dl_timeout)) as r:
            r.raise_for_status()
            with open(dest, 'wb') as f:
                for chunk in r.iter_content(1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        h.update(chunk)
        want = str(info['sha256']).lower().strip()
        if h.hexdigest().lower() != want:
            try:
                os.remove(dest)
            except Exception:
                pass
            return False, '', '更新包校验失败'
    except Exception as e:
        try:
            os.remove(dest)
        except Exception:
            pass
        return False, '', str(e)

    task = {
        'target': exe,
        'source': dest,
        'sha256': str(info['sha256']).lower().strip(),
        'pid': os.getpid(),
        'restart': True,
    }
    task_path = os.path.join(dest_dir, TASK_NAME)
    try:
        with open(task_path, 'w', encoding='utf-8') as f:
            json.dump(task, f)
    except Exception as e:
        return False, '', str(e)
    return True, task_path, ''


def launch(task_path):
    """拉起独立更新器；成功返回 True。主程序随后应立即退出。"""
    upd = updater_exe()
    if not os.path.isfile(upd) or not task_path:
        return False
    try:
        flags = 0
        if os.name == 'nt':
            DETACHED_PROCESS = 0x00000008
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([upd, task_path], cwd=app_dir(),
                         creationflags=flags, close_fds=True)
        return True
    except Exception:
        return False


def check_and_prepare(base_url, client, ver, timeout=3, dl_timeout=180):
    """一步到位：检查 -> 下载 -> 准备任务。返回 (task_path, info, 错误信息)。"""
    info = probe(base_url, client, ver, timeout)
    if not info:
        return '', None, ''
    ok, task_path, err = stage(base_url, info, dl_timeout)
    if not ok:
        return '', info, err
    return task_path, info, ''
