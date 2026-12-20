# -*- coding: utf-8 -*-
"""测试夹具：仓库根由 `pyproject.toml` 的 `pythonpath = ["."]` 提供，无需再插 sys.path。

两件事：

1. 把 "kb" 别名绑到 `mianjing_kb.kb`（见该包 __init__.py），保证历史上
   `from kb import ...` 的写法与 `from mianjing_kb.kb import ...` 是同一实例。
2. **KB_* 环境隔离（L13）**：`config` 在导入期就把环境变量读成模块常量，测试里顺手
   漏传 `--db` / `--build-dir` 的话，工具会对着**真实**的 build 目录（生产台账就在
   那儿）写。这里先把 `KB_CORPUS_ROOT`/`KB_BUILD_DIR`/`KB_DB` 指到一个会话级临时
   目录——必须在任何 `mianjing_kb.*` 导入之前完成，所以放在本文件模块顶层而不是
   fixture 里。`KB_META_DIR` 不动（测试要读仓库 meta/*.yaml 里的真规则）。
   想刻意对着真实语料跑：`KB_TEST_KEEP_ENV=1 pytest ...`。
"""
import atexit
import importlib
import os
import shutil
import tempfile
from pathlib import Path

_ENV_NAMES = (
    "KB_CORPUS_ROOT", "KB_BUILD_DIR", "KB_DB",
    # 本机可能配了异机备份盘（如 <BACKUP_MIRROR_ROOT>），测试绝不能往真实盘写；
    # 否则镜像不可用会把 backup_db 的 fail-closed 直接变成测试红。
    "KB_BACKUP_MIRROR_DIR", "KB_BACKUP_MIRROR_MODE",
)


def _install_sandbox_env() -> Path:
    root = Path(tempfile.mkdtemp(prefix="mianjing-kb-tests-"))
    corp, build = root / "corpus", root / "build"
    (corp / "21-面经数据库").mkdir(parents=True, exist_ok=True)
    build.mkdir(parents=True, exist_ok=True)
    for name in _ENV_NAMES:                    # 调用方设过的值一律不继承，避免写真实库
        os.environ.pop(name, None)
    os.environ["KB_CORPUS_ROOT"] = str(corp)
    os.environ["KB_BUILD_DIR"] = str(build)
    os.environ["KB_DB"] = str(build / "kb.sqlite")
    atexit.register(shutil.rmtree, root, True)
    return root


SANDBOX_ROOT = None if os.environ.get("KB_TEST_KEEP_ENV") == "1" else _install_sandbox_env()

importlib.import_module("mianjing_kb.kb")


def pytest_report_header(config):  # noqa: ANN001, ARG001 —— pytest 钩子
    if SANDBOX_ROOT is None:
        return "KB_*: 沿用调用方环境（KB_TEST_KEEP_ENV=1）"
    return f"KB_*: 沙箱 {SANDBOX_ROOT}"


def pytest_configure(config):  # noqa: ANN001, ARG001 —— pytest 钩子
    """兜底断言：config 若被别处提前导入，沙箱就没生效——直接让整轮测试红。"""
    if SANDBOX_ROOT is None:
        return
    from mianjing_kb.kb import config as kbconfig
    if Path(kbconfig.BUILD_DIR) != SANDBOX_ROOT / "build":
        raise RuntimeError(
            f"KB_* 沙箱未生效：config.BUILD_DIR={kbconfig.BUILD_DIR}，"
            f"应为 {SANDBOX_ROOT / 'build'}（别在 conftest 之前导入 mianjing_kb.config）")


import pytest  # noqa: E402


@pytest.fixture
def held_lock():
    """在**另一个线程**里持锁，用于验证"别人持锁时拒跑"。

    T105 起同线程嵌套获取同一把锁是允许的（重入），所以测试里"自己占着锁再调一次"
    不再会抛 `LockHeld`；要模拟"另一个写者"只能换线程。
    """
    import threading
    from contextlib import contextmanager

    from mianjing_kb.kb import wlock

    @contextmanager
    def _held(build_dir, name="kb", tool="holder", target=None):
        ready, release = threading.Event(), threading.Event()
        box: dict = {}

        def _run():
            try:
                with wlock.write_lock(name, tool=tool, build_dir=build_dir, target=target):
                    ready.set()
                    release.wait(10)
            except BaseException as ex:        # noqa: BLE001  子线程异常带回主线程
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

    return _held


@pytest.fixture
def empty_kb_db(tmp_path, monkeypatch):
    """一套完整迁移过的空 kb.sqlite（不碰真实台账）。返回 (conn, path)。"""
    from mianjing_kb.kb import config as kbconfig
    from mianjing_kb.kb import db as kbdb
    build = tmp_path / "build"
    build.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(kbconfig, "BUILD_DIR", build)
    monkeypatch.setattr(kbconfig, "DB_PATH", build / "kb.sqlite")
    conn = kbdb.connect(build / "kb.sqlite")
    try:
        yield conn, build / "kb.sqlite"
    finally:
        conn.close()
