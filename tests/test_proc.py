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
