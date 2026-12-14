# -*- coding: utf-8 -*-
"""外发只读审阅（2026-12-15）的 confirmed 项：把"修好之后应当成立"的断言先钉下来。

全部标 `xfail(strict=False)`——当前实现不满足，测试不算失败；将来谁修掉，这条就会
自然变成 `xpass`（不严格的 xfail 允许它过），提示可以摘掉标记。台账编号见各自的 reason。
"""
import os

import pytest
from mianjing_kb import llm_client                         # noqa: E402
from mianjing_kb.kb import paths, wlock                     # noqa: E402

REMOTE = "https://api.example.com/v1"


@pytest.mark.xfail(reason="T98 预签名 URL 的 X-Amz-Credential 与双编码参数名不被清洗", strict=False)
def test_redact_covers_aws_presign_and_double_encoding():
    akia = "AKIA" + "IOSFODNN7EXAMPLE"                       # 拼开：避免被隐私规则当成真 key
    out, _ = llm_client.redact(REMOTE + "/b?X-Amz-Credential=" + akia + "%2F20260101")
    assert akia not in out
    out2, _ = llm_client.redact(REMOTE + "/c?%256Bey=supersecretvalue123")
    assert "supersecretvalue123" not in out2


@pytest.mark.xfail(reason="T99 远程 base + 缓存 local_endpoint=True 时费用守卫直接放行", strict=False)
def test_require_remote_budget_ignores_stale_local_flag():
    with pytest.raises(llm_client.ConfigError):
        llm_client.require_remote_budget({"base": REMOTE, "local_endpoint": True}, 0)


def test_probe_uses_no_proxy_opener_for_loopback(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm_client, "_OPENER", _boom("_OPENER"))
    monkeypatch.setattr(llm_client, "_OPENER_NOPROXY", _fake_resp())
    from mianjing_kb import probe_provider
    status, _ = probe_provider.post("http://127.0.0.1:6553/v1/models", None, "k", timeout=1)
    seen["status"] = status
    assert seen["status"] == 200


def _boom(name):
    class _Boom:
        def open(self, *a, **kw):                            # noqa: D102
            raise AssertionError(f"回环探测不该走 {name}（带默认代理）")
    return _Boom()


def _fake_resp():
    class _Resp:
        status = 200
        headers: dict = {}

        def __init__(self):
            self._body = b'{"data": []}'

        def open(self, *a, **kw):                            # noqa: D102
            return self

        def read(self, *a):                                  # noqa: D102  模拟"读完即 EOF"
            out, self._body = self._body, b""
            return out

        def getcode(self):                                   # noqa: D102
            return self.status

        def __enter__(self):                                 # noqa: D102
            return self

        def __exit__(self, *a):                               # noqa: D102
            return False
    return _Resp()


@pytest.mark.xfail(reason="T101 _check_rel 不拦 Windows 保留设备名与结尾点/空格", strict=False)
def test_safe_join_rejects_windows_reserved_names(tmp_path):
    for rel in ("CON", "NUL.txt", "COM1", "lpt9", "a.", "b "):
        with pytest.raises(paths.UnsafePath):
            paths.safe_join(tmp_path, rel)


@pytest.mark.xfail(reason="T103 lock_dir 跟随已存在的链接组件，锁文件可落到 build 之外", strict=False)
def test_lock_dir_refuses_symlinked_locks_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    build = tmp_path / "build"
    build.mkdir()
    try:
        os.symlink(real, build / wlock.LOCK_DIR_NAME, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("本机不支持建目录符号链接")
    with pytest.raises(ValueError):
        wlock.lock_dir(build)


def test_lock_name_case_insensitive_for_online_db():
    lower = wlock.lock_name_for_target(os.path.join("x", "面经库.db"))
    upper = wlock.lock_name_for_target(os.path.join("x", "面经库.DB"))
    assert lower == upper == "online"


@pytest.mark.xfail(reason="T105 同线程嵌套获取同一写锁会抛 LockHeld，且把持有者写成自己", strict=False)
def test_write_lock_is_reentrant_in_same_thread(tmp_path):
    with wlock.write_lock("kb", "outer", build_dir=tmp_path, wait_sec=0):
        with wlock.write_lock("kb", "inner", build_dir=tmp_path, wait_sec=0):
            assert True


@pytest.mark.xfail(reason="T106 write_lock 的 name 直接拼路径，可写出锁目录之外", strict=False)
def test_write_lock_rejects_path_in_name(tmp_path):
    with pytest.raises(ValueError):
        with wlock.write_lock("../evil", "probe", build_dir=tmp_path):
            pass
