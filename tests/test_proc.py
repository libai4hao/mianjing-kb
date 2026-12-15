# -*- coding: utf-8 -*-
"""kb/proc 超时回归（评审 T77）：二次超时分支必须 wait 且返回确定的退出码。"""
import subprocess


def test_second_timeout_waits_and_returns_deterministic_code(monkeypatch):
    """T77：杀树后仍超时的极端分支必须补 wait（否则留僵尸/句柄泄漏），
    且 returncode 不得是 None（调用方按 `code != 0` 判失败时语义会错）。"""
    from mianjing_kb.kb import proc

    class FakeProc:
        pid = 1234
        returncode = None

        def __init__(self):
            self.waited = False

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="x", timeout=timeout or 0)

        def kill(self):
            pass

        def wait(self, timeout=None):
            self.waited = True
            return -9

    fake = FakeProc()
    monkeypatch.setattr(proc.subprocess, "Popen", lambda *a, **k: fake)
    monkeypatch.setattr(proc, "_kill_tree", lambda _pid: None)

    code, _out, _err, timed_out = proc.run_with_timeout(["x"], 0.01)
    assert fake.waited is True          # 修复前不 wait
    assert code == -1                   # 修复前为 None
    assert timed_out is True


def test_kill_tree_falls_back_when_taskkill_times_out(monkeypatch):
    """taskkill 卡住（实测 61.7s 才返回 1460）时必须立刻退回直接 TerminateProcess。"""
    import os
    import pytest

    if os.name != "nt":
        pytest.skip("Windows only")
    from mianjing_kb.kb import proc

    def fake_run(*a, **k):
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=k.get("timeout"))

    called: list[int] = []
    monkeypatch.setattr(proc.subprocess, "run", fake_run)
    monkeypatch.setattr(proc, "_kill_tree_no_taskkill", lambda pid: called.append(pid))
    proc._kill_tree(4321)
    assert called == [4321]
    assert proc._TASKKILL_TIMEOUT <= 5


def _win_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(h, ctypes.byref(code))
        return code.value == 259                          # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def test_kill_tree_fallback_kills_child_and_grandchild():
    """兜底路径要走 Toolhelp32 找后代：只 TerminateProcess 直接子进程会留孙进程孤儿。"""
    import os
    import sys
    import time

    import pytest

    if os.name != "nt":
        pytest.skip("Windows only")
    from mianjing_kb.kb import proc

    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(g.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    gpid = 0
    try:
        gpid = int(p.stdout.readline().strip())
        assert _win_pid_alive(gpid)
        proc._kill_tree_no_taskkill(p.pid)
        p.wait(timeout=10)
        deadline = time.time() + 10
        while time.time() < deadline and _win_pid_alive(gpid):
            time.sleep(0.2)
        assert not _win_pid_alive(gpid), "孙进程仍活着：Toolhelp32 后代没杀干净"
    finally:
        for pid in (p.pid, gpid):
            if pid and _win_pid_alive(pid):
                proc._terminate(pid)
        try:
            p.kill()
        except Exception:
            pass
