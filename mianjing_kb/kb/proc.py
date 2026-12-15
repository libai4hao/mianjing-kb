# -*- coding: utf-8 -*-
"""子进程硬超时：把不可控的第三方调用（Word COM、转换器）关进独立进程。

为什么需要（待办 T16 / 评审 2026-11-19 P2）：Word COM 的 `Documents.Open/SaveAs2`
没有进程级超时，一份异常文档（加密、损坏、弹窗）会让整个批次卡死；COM 调用也无法被
`signal.alarm` 打断。唯一可靠的止损方式是：**一个文件一个子进程，父进程等超时就杀进程树**。

约定：
- 子进程输出走管道，超时后先杀树再回收，避免僵尸；
- 返回 `(returncode, stdout, stderr, timed_out)`；超时时 `returncode` 为杀进程后的退出码；
- 只做进程管理，不解析业务结果——业务结果由子进程写文件，父进程读文件判定（进程被杀时文件不完整，
  天然区分"超时"与"失败"）。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys

CREATE_NEW_GROUP = 0x00000200 if os.name == "nt" else 0   # CREATE_NEW_PROCESS_GROUP

# taskkill 的等待上限（秒）。子进程超时后父进程还要等它返回，绝不能无限期等下去。
# 2026-12-15 实测这台机器上 taskkill 卡了 61.7s 才返回 `ERROR: ... timeout period expired`，
# 被杀的 python 早自己睡完退了——"超时杀进程"名存实亡，父进程还被一起拖住。
_TASKKILL_TIMEOUT = 3.0


def _terminate(pid: int) -> bool:
    """直接对单个 PID 调 TerminateProcess（不经 taskkill）。只在 Windows 上调用。"""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x0001, False, int(pid))      # PROCESS_TERMINATE
    if not h:
        return False
    try:
        return bool(k32.TerminateProcess(h, 1))
    finally:
        k32.CloseHandle(h)


def _win_descendants(pid: int) -> list[int]:
    """Toolhelp32 快照里按 th32ParentProcessID 递归找出 pid 的全部后代。"""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)        # TH32CS_SNAPPROCESS
    if snap == wintypes.HANDLE(-1).value or not snap:
        return []
    children: dict[int, list[int]] = {}
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            children.setdefault(int(e.th32ParentProcessID), []).append(int(e.th32ProcessID))
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    out: list[int] = []
    stack = [int(pid)]
    while stack:
        cur = stack.pop()
        for c in children.get(cur, []):
            if c not in out and c != int(pid):                 # 防 PID 复用成环
                out.append(c)
                stack.append(c)
    return out


def _kill_tree_no_taskkill(pid: int) -> None:
    """taskkill 不可用/超时时的兜底：先 TerminateProcess 后代（保住"杀树"语义），再杀根本身。"""
    for p in _win_descendants(pid):
        _terminate(p)
    _terminate(pid)


def _kill_tree(pid: int) -> None:
    """杀整个进程树：Word 由 COM 拉起，是子进程的子进程，只杀直接子进程会留孤儿 WINWORD。

    Windows 走 `taskkill /F /T`，但必须带超时：它卡住时不能把父进程一起拖死；
    超时或非 0（进程已退 / 1460 ERROR_TIMEOUT）就退回 Toolhelp32 + TerminateProcess。
    """
    if os.name == "nt":
        try:
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",   # 评审 L14：别吃系统 locale
                               timeout=_TASKKILL_TIMEOUT)
            if r.returncode == 0:
                return
        except (subprocess.TimeoutExpired, OSError):
            pass
        _kill_tree_no_taskkill(pid)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def run_with_timeout(argv, timeout: float, cwd: str | os.PathLike | None = None,
                     env: dict | None = None) -> tuple[int, str, str, bool]:
    """跑一个子进程，超过 `timeout` 秒杀进程树并返回 timed_out=True。

    `timeout<=0` 表示不限时（仍会等待结束）。
    """
    kwargs = {
        "cwd": str(cwd) if cwd else None,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NEW_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(list(argv), **kwargs)          # noqa: S603
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout if timeout and timeout > 0 else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:                  # 杀不掉（极端情况）
            proc.kill()
            out, err = "", ""
            # 评审 T77：kill 后不 wait 会留僵尸/句柄泄漏，returncode 也可能是 None
            # （调用方按 `code != 0` 判失败时语义就错了）。
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    return (proc.returncode if proc.returncode is not None else -1), out or "", err or "", timed_out


def kill_pid(pid: int) -> bool:
    """按 PID 精确清理（用于子进程写下的 Word PID 兜底）。返回是否发出过 kill。"""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",   # 评审 L14
                               timeout=_TASKKILL_TIMEOUT)
            if r.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass
        return _terminate(pid)                 # taskkill 卡住/失败时别干等，直接 TerminateProcess
    try:
        os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False


def tail(text: str, limit: int = 400) -> str:
    """子进程 stderr 只留尾部，避免把整段 traceback 灌进日志。"""
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


if __name__ == "__main__":                                  # 自测用：python -m mianjing_kb.kb.proc 3
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    sec = float(sys.argv[1]) if len(sys.argv) > 1 else 2
    print(run_with_timeout([sys.executable, "-c", f"import time; time.sleep({sec})"], 1.0))
