# -*- coding: utf-8 -*-
"""外发只读审阅（2026-12-15）confirmed 项的回归断言。

T98/T99/T101/T103/T105/T106 已修（原 `xfail` 标记已摘）；T100/T104 更早修完。
T109–T112 是第二家（SCNet-Max）交叉后补记的条目，同样在此钉住。
台账编号见 `docs/项目审核报告/待办清单-2026-11-19.md` §十六/§十八。
"""
import os
import sys

import pytest
from mianjing_kb import llm_client                         # noqa: E402
from mianjing_kb.kb import hashing, paths, wlock            # noqa: E402

REMOTE = "https://api.example.com/v1"


def test_redact_covers_aws_presign_and_double_encoding():
    """T98：预签名参数名 + 多层编码 + 长串凭据值都要遮。"""
    akia = "AKIA" + "IOSFODNN7EXAMPLE"                       # 拼开：避免被隐私规则当成真 key
    out, _ = llm_client.redact(REMOTE + "/b?X-Amz-Credential=" + akia + "%2F20260101")
    assert akia not in out
    out2, _ = llm_client.redact(REMOTE + "/c?%256Bey=supersecretvalue123")
    assert "supersecretvalue123" not in out2
    # 参数名不认识但值像凭据（够长 + 字母数字混排）→ 按值形状兜底遮掉
    out3, _ = llm_client.redact(REMOTE + "/d?whatever=AbCdEf0123456789XyZ")
    assert "AbCdEf0123456789XyZ" not in out3


def test_require_remote_budget_ignores_stale_local_flag():
    """T99：远程 base + 缓存 local_endpoint=True 仍必须走费用守卫。"""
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


def test_safe_join_rejects_windows_reserved_names(tmp_path):
    """T101：Windows 保留设备名与结尾点/空格段。"""
    for rel in ("CON", "NUL.txt", "COM1", "lpt9", "a.", "b ", "dir/CON.txt"):
        with pytest.raises(paths.UnsafePath):
            paths.safe_join(tmp_path, rel)
    # 正常名字不能被误伤
    assert paths.safe_join(tmp_path, "console/notes.md").name == "notes.md"


def test_open_verified_rejects_escape_when_root_given(tmp_path):
    """T102：hashing 侧传 root 后，越界符号链接不能再被当成本地合法文件读。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "s.txt"
    secret.write_text("outside-content", encoding="utf-8")
    root = tmp_path / "corpus"
    root.mkdir()
    link = root / "link.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("本机不支持建文件符号链接")
    # 不带 root 时按"身份一致"放行（历史行为），带 root 必须拒绝
    assert hashing.sha256_file(link) == hashing.sha256_file(secret)
    with pytest.raises(paths.UnsafePath):
        hashing.sha256_file(link, root=root)


def test_lock_dir_refuses_symlinked_locks_dir(tmp_path):
    """T103：锁目录是链接时拒绝，锁不能写到 build 之外。"""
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


def test_write_lock_is_reentrant_in_same_thread(tmp_path):
    """T105：同线程嵌套获取同一把锁不再自锁。"""
    with wlock.write_lock("kb", "outer", build_dir=tmp_path, wait_sec=0):
        with wlock.write_lock("kb", "inner", build_dir=tmp_path, wait_sec=0):
            assert True


def test_write_lock_rejects_path_in_name(tmp_path):
    """T106：锁名带路径分隔符/`..` 一律拒绝。"""
    for bad in ("../evil", "a/b", "..", "", ".hidden/../x"):
        with pytest.raises(ValueError):
            with wlock.write_lock(bad, "probe", build_dir=tmp_path):
                pass


def test_short_location_strips_query_and_truncates():
    """T109：3xx 的 Location 只留 scheme://host/path，query 与超长部分都不进错误串。"""
    loc = "https://evil.example.com/next?X-Amz-Signature=deadbeef&token=abc" + "x" * 300
    text = llm_client._short_location(loc)
    assert "X-Amz-Signature" not in text and "token=abc" not in text
    assert text.startswith("https://evil.example.com/next")
    assert len(text) <= llm_client._MAX_LOCATION_CHARS + 1
    assert llm_client._short_location("") == "未知地址"
    assert llm_client._short_location("/relative/path?q=1") == "/relative/path"


def test_num_ctx_only_passed_to_loopback_endpoint(monkeypatch):
    """T110：`num_ctx` 透传看实际地址，不看 provider 标签。"""
    payloads = []

    def _fake_post(cfg, payload):
        payloads.append(dict(payload))
        return 200, {"choices": [{"message": {"content": "{}"}}], "usage": {}}

    monkeypatch.setattr(llm_client, "_post", _fake_post)
    monkeypatch.setattr(llm_client, "_rate_wait", lambda cfg: None)
    base = {"provider": "local", "num_ctx": 8192, "key": "k", "model": "m", "timeout": 5}
    llm_client.chat({**base, "base": "http://127.0.0.1:11434/v1"}, "s", "u", retries=1)
    llm_client.chat({**base, "base": REMOTE, "allow_content_upload": True}, "s", "u", retries=1)
    assert payloads[0].get("options") == {"num_ctx": 8192}, "回环端点应当透传 num_ctx"
    assert "options" not in payloads[1], "远程端点不能发 Ollama 原生字段"


def test_git_env_does_not_redirect_scan_scope(monkeypatch):
    """T111：`GIT_DIR` 等变量被剔除，`GIT_INDEX_FILE` 保留（--staged 语义依赖它）。"""
    from mianjing_kb import privacy_scan
    monkeypatch.setenv("GIT_DIR", "/tmp/elsewhere.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/elsewhere")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/index")
    env = privacy_scan._git_env()
    assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env
    assert env.get("GIT_INDEX_FILE") == "/tmp/index"


def test_scan_worktree_skips_symlink(tmp_path, monkeypatch):
    """T112：非 staged 分支不跟随符号链接，链接计 skipped 而不是读外部内容。"""
    from mianjing_kb import privacy_scan
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    # 拼出来写，避免这个文件本身被 secret 规则命中
    outside.write_text("s" + "k-" + "abcdefghijklmnopqrstuvwxyz012345", encoding="utf-8")
    link = repo / "docs" / "leak.md"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("本机不支持建文件符号链接")
    monkeypatch.setattr(privacy_scan, "REPO", repo)
    stats: dict = {}
    hits = privacy_scan.scan(["docs/leak.md"], staged=False, stats=stats)
    assert hits == []
    assert any(s["file"] == "docs/leak.md" and "符号链接" in s["why"]
               for s in stats["skipped"])


def test_ext_review_module_exposes_max_slot():
    """补齐 Max 槽的接线检查：`MODELS` 里 `max` 的环境变量前缀正确。"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts"))
    try:
        import external_review as ext
    finally:
        sys.path.pop(0)
    assert set(ext.MODELS) >= {"ds", "glm", "max"}
    assert ext.MODELS["max"]["key"] == "EXT_REVIEW_MAX_KEY"
