#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用独立更新器（纯标准库，兼容 Win7）。

由客户端在退出前拉起，负责：
  1. 等待旧主程序进程完全退出（避免 exe 被占用无法覆盖）
  2. 校验新 exe 的 SHA256
  3. 备份旧 exe 为 .bak，用新 exe 覆盖
  4. 重新启动主程序（可选）

用法（客户端只传一个参数——任务描述文件路径，避免中文路径/空格引号问题）：
  updater.exe <任务描述文件.json>

任务描述 JSON：
  {
    "target":  "C:\\...\\工单提示音.exe",   # 要被替换的主程序绝对路径
    "source":  "C:\\...\\.update_dl\\下载的新.exe",
    "sha256":  "hex",
    "pid":     1234,                        # 旧主程序 PID
    "restart": true                         # 替换后是否重启
  }

设计要点：
  - 不使用任何第三方库（psutil 等），Python 3.8 可编译，Win7 可运行。
  - 全程静默，不写任何 .log（报修端要求无日志输出）。
  - 任何失败都保留旧程序不覆盖，保证客户端永远可用。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time


def log(*a):
    """静默：不输出、不写文件。保留函数便于将来排错时一行开启。"""
    return


def proc_alive(pid):
    """进程是否存活。Windows 用内核 API，其他平台用 os.kill(pid,0)。"""
    if not pid or pid <= 0:
        return False
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == STILL_ACTIVE
    except Exception:
        # API 异常时退化为保守判断：认为仍存活，继续等待（不会误覆盖正在运行的程序）
        return True


def wait_exit(pid, timeout=90):
    """等待旧进程退出，最多 timeout 秒。返回是否已退出。"""
    t0 = time.time()
    while proc_alive(pid):
        if time.time() - t0 >= timeout:
            return False
        time.sleep(0.2)
    return True


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def restart_app(target):
    """以独立进程重启主程序，使其不随 updater 退出而被终止。"""
    try:
        cwd = os.path.dirname(target) or None
        if os.name == 'nt':
            DETACHED_PROCESS = 0x00000008
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            subprocess.Popen([target], cwd=cwd,
                             creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                             close_fds=True)
        else:
            subprocess.Popen([target], cwd=cwd, start_new_session=True, close_fds=True)
        return True
    except Exception as e:
        log('restart failed:', e)
        return False


def main():
    if len(sys.argv) < 2:
        return 1
    task_path = sys.argv[1]
    try:
        with open(task_path, 'r', encoding='utf-8') as f:
            task = json.load(f)
    except Exception as e:
        log('load task failed:', e)
        return 1

    target = task.get('target', '')
    source = task.get('source', '')
    expect = str(task.get('sha256', '')).lower().strip()
    pid = int(task.get('pid', 0) or 0)
    restart = bool(task.get('restart', True))

    if not target or not source:
        return 1
    if not os.path.isfile(target):
        return 1
    if not os.path.isfile(source):
        return 1

    # 1) 等旧进程退出（防止 exe 被占用）
    if not wait_exit(pid, 90):
        return 2

    # 2) 校验新包完整性
    try:
        if expect and sha256_file(source) != expect:
            return 3
    except Exception:
        return 3

    # 3) 备份旧版 + 覆盖
    bak = target + '.bak'
    try:
        if os.path.exists(bak):
            os.remove(bak)
        shutil.copy2(target, bak)
    except Exception:
        # 备份失败不阻断替换；旧版即便无备份，新版本身已通过校验
        log('backup failed')

    try:
        os.replace(source, target)
    except Exception:
        # 覆盖失败则尝试还原备份，保证旧程序仍可用
        try:
            if os.path.exists(bak):
                shutil.copy2(bak, target)
        except Exception:
            pass
        return 4

    # 4) 清理临时下载目录（含任务文件）——不留下任何可见垃圾
    try:
        dl_dir = os.path.dirname(source)
        if dl_dir and os.path.basename(dl_dir) == '.update_dl':
            shutil.rmtree(dl_dir, ignore_errors=True)
    except Exception:
        pass

    # 5) 重启主程序
    if restart:
        # 稍等片刻，让文件句柄彻底释放
        time.sleep(0.5)
        restart_app(target)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        sys.exit(99)
