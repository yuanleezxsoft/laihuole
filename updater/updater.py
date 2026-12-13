#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用独立更新器（纯标准库，兼容 Win7）。

由客户端在退出前拉起，负责：
  1. 等待旧主程序进程完全退出
  2. 校验新 exe 的 SHA256
  3. 备份旧 exe 为 .bak
  4. 用「循环改名重试」绕过 Windows 对运行中 exe 的文件锁，覆盖为新 exe
  5. 重新启动主程序（可选）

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
  - 关键教训：Windows 上判断 exe 是否解锁，绝不能用 open(r+b) 探测
    （运行中的 exe 仍可被这样打开）；唯一可靠信号是 os.rename 真正成功。
  - 只在更新失败时，于 .update_dl 内留一个隐藏诊断文件 _result.txt；
    成功后整个 .update_dl（含该文件）会被删除，平常目录里没有任何多余文件。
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
    """静默：不输出、不写文件。"""
    return


def diag(source, msg):
    """仅在失败时写诊断到 .update_dl/_result.txt（成功后随目录一起删除）。"""
    try:
        d = os.path.dirname(source)
        if d and os.path.basename(d) == '.update_dl':
            with open(os.path.join(d, '_result.txt'), 'w', encoding='utf-8') as f:
                f.write(time.strftime('%Y-%m-%d %H:%M:%S') + ' ' + str(msg) + '\n')
    except Exception:
        pass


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


def replace_exe(target, source, timeout=120):
    """用 source 覆盖 target。返回 (ok, 说明)。

    Windows 上正在运行的 exe 无法被改名或删除；PyInstaller onefile 还有一层
    bootloader 父进程，主进程 os._exit 后它仍持有 exe 句柄一小段时间。
    唯一可靠的解锁信号是 os.rename 真正成功——因此循环改名直到成功。
    """
    tmp_old = target + '.old'
    try:
        if os.path.exists(tmp_old):
            os.remove(tmp_old)
    except Exception:
        pass

    # 阶段A：循环尝试把旧 exe 改名为 .old，直到成功（=句柄释放）或超时
    renamed = False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.rename(target, tmp_old)
            renamed = True
            break
        except Exception:
            time.sleep(0.3)
    if not renamed:
        # 兜底：某些环境允许直接写覆盖但不允许改名
        try:
            shutil.copy2(source, target)
            if os.path.isfile(target) and os.path.getsize(target) > 0:
                return True, 'direct-copy'
        except Exception as e:
            return False, 'rename超时且直接覆盖失败: %s' % e
        return False, 'rename超时且目标为空'

    # 阶段B：target 路径已让出，写入新 exe；对杀软短暂锁定也做重试
    write_deadline = time.time() + 60
    while time.time() < write_deadline:
        try:
            shutil.copy2(source, target)
            if os.path.isfile(target) and os.path.getsize(target) > 0:
                break
            raise IOError('new exe empty')
        except Exception:
            time.sleep(0.3)
    else:
        # 写入失败：把旧 exe 改回原名，保证旧程序仍可用
        try:
            if os.path.exists(target):
                os.remove(target)
            os.rename(tmp_old, target)
        except Exception:
            pass
        return False, '写入新exe失败，已回滚'

    # 成功，删除 .old
    try:
        if os.path.exists(tmp_old):
            os.remove(tmp_old)
    except Exception:
        pass
    return True, 'ok'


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
        diag(source, '找不到主程序: %s' % target)
        return 1
    if not os.path.isfile(source):
        return 1

    # 1) 等旧进程退出
    if not wait_exit(pid, 90):
        diag(source, '等待旧进程退出超时 pid=%s' % pid)
        return 2

    # 2) 校验新包完整性
    try:
        if expect and sha256_file(source) != expect:
            diag(source, 'SHA256 校验不一致')
            return 3
    except Exception as e:
        diag(source, 'SHA256 校验异常: %s' % e)
        return 3

    # 3) 备份旧版（覆盖成功后保留 .bak 供手动回退）
    bak = target + '.bak'
    try:
        if os.path.exists(bak):
            os.remove(bak)
        shutil.copy2(target, bak)
    except Exception:
        log('backup failed')

    # 4) 覆盖：循环改名重试，绕过运行中 exe 的文件锁
    ok, why = replace_exe(target, source, timeout=120)
    if not ok:
        diag(source, '覆盖失败: %s' % why)
        return 4

    # 5) 清理临时下载目录（含任务文件与任何诊断文件）——不留可见垃圾
    try:
        dl_dir = os.path.dirname(source)
        if dl_dir and os.path.basename(dl_dir) == '.update_dl':
            shutil.rmtree(dl_dir, ignore_errors=True)
    except Exception:
        pass

    # 6) 重启主程序
    if restart:
        time.sleep(0.5)
        restart_app(target)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        try:
            diag(sys.argv[1] if len(sys.argv) > 1 else '', '未捕获异常: %s' % e)
        except Exception:
            pass
        sys.exit(99)
