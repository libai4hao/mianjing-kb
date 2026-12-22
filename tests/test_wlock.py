# -*- coding: utf-8 -*-
"""跨进程 OS 写锁：互斥、持有者可见、进程崩溃自动释放。"""
import json
import multiprocessing
import os
import threading
import time
from contextlib import contextmanager

import pytest

from mianjing_kb.kb import config, wlock


@contextmanager
def _held_in_other_thread(build_dir, name="kb", tool="holder", target=None):
    """T105 之后同线程重入是允许的，互斥只能用另一个线程来表示。"""
    ready, release = threading.Event(), threading.Event()
    box: dict = {}

    def _run():
        try:
            with wlock.write_lock(name, tool=tool, build_dir=build_dir, target=target):
                ready.set()
                release.wait(10)
        except BaseException as ex:            # noqa: BLE001  子线程异常要带回主线程
            box["error"] = ex
            ready.set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(8), "持锁线程未能及时拿到锁"
    if "error" in box:
        raise box["error"]
    try:
        yield
    finally:
        release.set()
        thread.join(8)


def _hold_lock(build_dir, ready, release):
    with wlock.write_lock("kb", tool="child-process", build_dir=build_dir):
        ready.set()
        release.wait(10)


def test_target_lock_name_distinguishes_configured_online_database(tmp_path, monkeypatch):
    build = tmp_path / "build"
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    assert wlock.lock_name_for_target(build / "kb.sqlite") == "kb"
    assert wlock.lock_name_for_target(build / "面经库.db") == "online"
    assert wlock.lock_name_for_target(tmp_path / "custom" / "kb.sqlite") == "kb"
    assert wlock.lock_name_for_target(tmp_path / "custom" / "online.db") == "kb"


def test_lock_roundtrip_keeps_lock_file_and_metadata(tmp_path):
    with wlock.write_lock("kb", tool="t", build_dir=tmp_path) as p:
        assert p.exists()
        assert wlock._read_holder(p)["tool"] == "t"
    # 不删除锁文件，避免 unlink/recreate 导致不同进程锁住不同 inode。
    assert p.exists()
    assert wlock._read_holder(p)["tool"] == "t"


def test_second_writer_is_rejected_with_holder_info(tmp_path):
    with _held_in_other_thread(tmp_path, tool="intake"):
        with pytest.raises(wlock.LockHeld) as ei:
            with wlock.write_lock("kb", tool="purge", build_dir=tmp_path):
                pass
    assert "intake" in str(ei.value)
    assert ei.value.holder.get("tool") == "intake"


def test_dead_pid_metadata_does_not_require_rename_takeover(tmp_path):
    """锁所有权由 OS 决定；无活跃 OS 锁时，陈旧 PID 元数据可直接覆盖。"""
    d = wlock.lock_dir(tmp_path)
    p = d / "kb.lock"
    p.write_bytes(b"\0" + json.dumps({"pid": 999999999, "tool": "ghost"}).encode())
    with wlock.write_lock("kb", tool="new-owner", build_dir=tmp_path):
        assert wlock._read_holder(p)["tool"] == "new-owner"
    assert not list(d.glob("kb.lock.stale-*"))


def test_unreadable_or_half_written_metadata_does_not_steal_active_lock(tmp_path):
    d = wlock.lock_dir(tmp_path)
    with _held_in_other_thread(tmp_path, tool="owner"):
        p = d / "kb.lock"
        # 破坏诊断元数据不会释放 OS 锁，也不会让其他写者接管。
        with p.open("r+b") as f:
            f.seek(1)
            f.write(b"not-json")
            f.truncate()
        with pytest.raises(wlock.LockHeld):
            with wlock.write_lock("kb", tool="other", build_dir=tmp_path):
                pass


def test_cross_process_writer_is_rejected(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_lock, args=(str(tmp_path), ready, release))
    proc.start()
    try:
        assert ready.wait(8), "child did not acquire lock in time"
        with pytest.raises(wlock.LockHeld) as ei:
            with wlock.write_lock("kb", tool="parent", build_dir=tmp_path, wait_sec=0.1):
                pass
        assert ei.value.holder.get("tool") == "child-process"
    finally:
        release.set()
        proc.join(8)
        if proc.is_alive():
            proc.terminate()
            proc.join(3)
    assert proc.exitcode == 0


def test_wait_then_timeout_raises(tmp_path):
    with _held_in_other_thread(tmp_path, tool="a"):
        started = time.monotonic()
        with pytest.raises(wlock.LockHeld):
            with wlock.write_lock("kb", tool="b", build_dir=tmp_path, wait_sec=0.2):
                pass
        assert time.monotonic() - started >= 0.15


def test_lock_dir_rejects_relative_build_dir(tmp_path):
    """T88：锁目录必须来自绝对路径。

    修复前 `Path(build_dir or config.BUILD_DIR) / "locks"` 直接 mkdir：未设环境变量时
    config.BUILD_DIR 是相对占位，会在 cwd 建出占位目录（Windows 还会撞非法字符报晦涩错误）。
    """
    with pytest.raises(ValueError, match="绝对路径"):
        wlock.lock_dir("21-面经数据库/build")
    assert wlock.lock_dir(tmp_path / "build").is_absolute()


def test_lock_name_follows_target_not_call_site_literal(tmp_path):
    """T88 收口：锁名由 target 派生，调用方写死的 "kb"/"online" 不再生效。

    修复前 `write_lock("kb", target=在线库)` 会拿 `kb.lock`，而 `refresh`/`build_db`/`embed`
    拿的是 `online.lock`——同一个在线库上两把锁互不可见，写入方不互斥。
    """
    online = tmp_path / "面经库.db"
    with wlock.write_lock("kb", tool="pretend-legacy", build_dir=tmp_path, target=online) as p:
        assert p.name == "online.lock", "目标是在线库时锁名必须归一到 online"
    # 反过来也不被调用方的字面量带跑：目标是主库就是 kb.lock。
    with wlock.write_lock("online", tool="pretend-legacy", build_dir=tmp_path,
                          target=tmp_path / "kb.sqlite") as p:
        assert p.name == "kb.lock"


def test_online_database_writers_are_mutually_exclusive(tmp_path):
    """T88 的行为层验证：两个"写在线库"的调用方即使名字写得不一致也必须互斥。"""
    online = tmp_path / "面经库.db"
    with _held_in_other_thread(tmp_path, tool="extract-like", target=online):
        with pytest.raises(wlock.LockHeld) as ei:
            with wlock.write_lock("online", tool="refresh-like", build_dir=tmp_path, target=online):
                pass
    assert ei.value.holder.get("tool") == "extract-like"


def test_write_lock_refuses_symlinked_lock_file(tmp_path):
    """2026-12-22 评审 P0-4：锁文件本身是链接时必须拒绝。

    `os.open` 会跟随符号链接/junction，随后的"写首字节 + ftruncate"会把**链接目标**
    截断——预置一个 `build/locks/kb.lock -> 任意文件` 就能破坏任意文件。
    `_reject_links_below` 只查目录链，从不查最终锁文件。
    """
    build = tmp_path / "build"
    build.mkdir()
    victim = tmp_path / "victim.txt"
    body = "重要内容" * 200
    victim.write_text(body, encoding="utf-8")
    lock = wlock.lock_dir(build) / "kb.lock"
    try:
        lock.symlink_to(victim)
    except (OSError, NotImplementedError) as ex:
        pytest.skip(f"当前环境不允许创建符号链接：{type(ex).__name__}")

    with pytest.raises(ValueError, match="链接"):
        with wlock.write_lock("kb", tool="pytest", build_dir=build):
            pass
    assert victim.read_text(encoding="utf-8") == body, "链接目标不得被截断/改写"


def test_inspect_lock_reports_unknown_for_symlinked_lock_file(tmp_path):
    """探测同样不跟随链接：按"无法可靠探测"返回 (None, None)，不去读链接目标。"""
    build = tmp_path / "build"
    build.mkdir()
    victim = tmp_path / "victim.json"
    victim.write_text('{"pid": 1, "tool": "伪造"}', encoding="utf-8")
    lock = wlock.lock_dir(build) / "kb.lock"
    try:
        lock.symlink_to(victim)
    except (OSError, NotImplementedError) as ex:
        pytest.skip(f"当前环境不允许创建符号链接：{type(ex).__name__}")

    assert wlock.inspect_lock(lock) == (None, None)


def test_write_lock_still_works_for_normal_lock_file(tmp_path):
    """回归护栏：普通锁文件照常可拿、可重入。"""
    with wlock.write_lock("kb", tool="pytest", build_dir=tmp_path) as p:
        assert p.exists() and not p.is_symlink()
        with wlock.write_lock("kb", tool="pytest", build_dir=tmp_path):   # 同线程重入
            pass


def test_dangling_symlink_lock_file_is_rejected(tmp_path):
    """2026-12-22 复核 P1-3：悬空链接 `exists()` 为假，旧实现会当成"无人持锁"。"""
    build = tmp_path / "build"
    build.mkdir()
    lock = wlock.lock_dir(build) / "kb.lock"
    try:
        lock.symlink_to(tmp_path / "不存在.txt")
    except (OSError, NotImplementedError) as ex:
        pytest.skip(f"当前环境不允许创建符号链接：{type(ex).__name__}")

    with pytest.raises(ValueError, match="链接"):
        with wlock.write_lock("kb", tool="pytest", build_dir=build):
            pass
    assert wlock.inspect_lock(lock) == (None, None)


def test_fd_must_match_path_after_open(tmp_path):
    """2026-12-22 复核 P1-1：跟随链接打开的 fd 必须被句柄级复核拦下。

    Windows 没有 O_NOFOLLOW，路径级检查挡不住"检查后被换成链接"的窗口；
    `fstat(fd)` 与 `lstat(path)` 的 (dev, ino) 不一致即拒绝。
    """
    victim = tmp_path / "victim.txt"
    victim.write_text("重要内容" * 50, encoding="utf-8")
    link = tmp_path / "kb.lock"
    try:
        link.symlink_to(victim)
    except (OSError, NotImplementedError) as ex:
        pytest.skip(f"当前环境不允许创建符号链接：{type(ex).__name__}")

    fd = os.open(str(link), os.O_RDWR)
    try:
        with pytest.raises(ValueError, match="句柄与路径不一致"):
            wlock._assert_fd_matches_path(fd, link)
    finally:
        os.close(fd)

    # 普通文件：fd 与路径一致，不拦
    fd2 = os.open(str(victim), os.O_RDWR)
    try:
        wlock._assert_fd_matches_path(fd2, victim)
    finally:
        os.close(fd2)
