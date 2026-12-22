# -*- coding: utf-8 -*-
"""跨进程数据库写锁。

锁文件使用操作系统 advisory lock（Unix: flock；Windows: msvcrt.locking）。
锁文件本身永久保留，进程退出/崩溃时由 OS 自动释放锁；不再通过读取 PID 后
rename/unlink 陈旧锁文件，避免 TOCTOU 接管竞争及 unlink 后双持有者问题。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config
from .paths import is_link

LOCK_DIR_NAME = "locks"
# 在线库的固定文件名：锁名只按"目标是谁"派生，不按调用方写死的字符串。
ONLINE_DB_NAME = "面经库.db"
_LOCAL_GUARD = threading.Lock()
# T105：同线程嵌套获取同一把锁必须可重入（原先用 threading.Lock，嵌套即自锁并误报他人持有）。
_LOCAL_LOCKS: dict[str, threading.RLock] = {}
# 本线程已持有的锁键 → 重入深度；深度 >0 时不再重复加 OS 锁（同一进程第二个 fd 会自阻塞）。
_LOCAL_HELD = threading.local()
# T106：锁名只允许安全字符，杜绝 `../evil` 这类把锁文件写出锁目录的名字。
_LOCK_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class LockHeld(RuntimeError):
    """锁被另一个线程或进程持有。"""

    def __init__(self, path: Path, holder: dict | None):
        self.path = path
        self.holder = holder or {}
        pid = self.holder.get("pid", "?")
        tool = self.holder.get("tool", "?")
        started = self.holder.get("started_at", "?")
        target = self.holder.get("target", "?")
        super().__init__(f"写锁被占用：{path.name}（pid={pid} tool={tool} "
                         f"目标库={target} 起始={started}）")


def lock_dir(build_dir: Path | str | None = None) -> Path:
    root = Path(build_dir or config.BUILD_DIR)
    # 评审 T88：锁目录必须来自绝对路径——未设环境变量时 config 留着相对占位，
    # mkdir 会在 cwd 建出占位目录（Windows 撞非法字符报晦涩错误）。与 T76 同口径 fail-fast。
    if not root.is_absolute():
        raise ValueError(f"锁目录必须来自绝对路径（疑似未设环境变量）：{root}")
    d = root / LOCK_DIR_NAME
    # T103：mkdir(parents=True) 会顺着已存在的链接/reparse 组件走，锁文件就落到 build 之外。
    # 先逐级查已有部分（root 自身是配置给定的，不查），建好后再用解析结果兜底复核。
    _reject_links_below(root, d)
    d.mkdir(parents=True, exist_ok=True)
    if d.resolve() != root.resolve() / LOCK_DIR_NAME:
        raise ValueError(f"锁目录被链接到别处（拒绝把锁写到 build 之外）：{d}")
    return d


def _reject_links_below(root: Path, target: Path) -> None:
    """T103：target 到 root 之间（不含 root 自身）不得有链接/reparse point。

    root 自身不查：它是配置给定的根，Windows 上工程目录常本身是 junction，
    连它一起查会让所有正常调用直接失败。
    """
    cur = target
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    while cur != root and cur != cur.parent:
        if is_link(cur):
            raise ValueError(f"锁路径上有链接/reparse point（拒绝跟随）：{cur}")
        cur = cur.parent


def _check_lock_name(name: str) -> str:
    """T106：锁名只能是安全字符；分隔符/`..`/空名一律拒绝。"""
    text = str(name)
    if not text or text in (".", "..") or not _LOCK_NAME_RE.fullmatch(text):
        raise ValueError(f"锁名非法（只允许字母数字与 . _ -）：{text!r}")
    return text


def lock_name_for_target(target: Path | str) -> str:
    """锁名唯一派生入口（评审 T88）：只看目标库是谁，不看调用方写死的名字。

    在线库 `面经库.db` → `online`，其余一律 `kb`。按文件名判定而不是跟
    `config.DB_PATH` 比对：config 与环境变量可能尚未初始化（那时比对结果会漂），
    而文件名是调用方真正指向的对象。
    """
    return "online" if _same_name(Path(target).name, ONLINE_DB_NAME) else "kb"


def _same_name(a: str, b: str) -> bool:
    """文件名比对按平台口径归一（T104）：Windows 上 `面经库.DB` 与 `面经库.db` 是同一个文件，
    直接 `==` 会让同一在线库派生两个锁名（`online` / `kb`），互斥当场失效。
    """
    return os.path.normcase(a) == os.path.normcase(b)


def _reject_link_lock_file(p: Path) -> None:
    """2026-12-22 评审 P0-4：锁文件本身必须是普通文件。

    `build/locks/*.lock` 被预置成符号链接 / junction（junction 不需要管理员权限）时，
    `os.open` 会跟随过去，随后"写首字节 + `ftruncate`"会把**链接目标**截断——
    任意文件破坏。`_reject_links_below` 只查目录链，从不查最终锁文件；这里补上。

    存在性用 `lstat` 判（悬空链接也算"有东西"，不能按"文件不存在"放过去）；
    `FileNotFoundError` = 首次建锁/并发删除，直接返回；其它 `OSError` 按不可信拒绝
    （与 `paths.is_link` 的 fail-closed 同口径，但错误信息要能看出是权限/IO 问题）。
    """
    try:
        p.lstat()
    except FileNotFoundError:
        return                              # 首次建锁：还没有文件
    except OSError as ex:
        raise ValueError(f"锁文件属性取不到（拒绝继续）：{p}（{type(ex).__name__}: {ex}）") from ex
    if is_link(p):
        raise ValueError(f"锁文件是链接/reparse point（拒绝跟随，避免截断目标文件）：{p}")


def _assert_fd_matches_path(fd: int, p: Path) -> None:
    """打开后用**句柄**复核：fd 指向的对象必须就是路径本身（2026-12-22 复核 P1-1）。

    路径级检查挡不住"检查通过 → 被换成链接 → os.open 跟随 → 再换回普通文件"的窗口
    （Windows 没有 `O_NOFOLLOW`）。这里比 `fstat(fd)` 与 `lstat(path)` 的 (dev, ino)：
    跟随链接打开时 fd 指向目标、lstat 指向链接本身，两者必然不一致。
    局限：`st_ino` 恒为 0 的文件系统（FAT32/部分 SMB）上本检查会退化为空检查。
    """
    try:
        st_path = p.lstat()
    except FileNotFoundError as ex:
        raise ValueError(f"锁文件在打开后消失（拒绝继续）：{p}") from ex
    st_fd = os.fstat(fd)
    if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
        raise ValueError(f"锁文件句柄与路径不一致（疑似被换成链接，拒绝继续）：{p}")


def _local_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCAL_GUARD:
        return _LOCAL_LOCKS.setdefault(key, threading.RLock())


def _held_depth(key: str) -> int:
    return getattr(_LOCAL_HELD, "depth", {}).get(key, 0)


def _lock_is_busy(lock: threading.RLock) -> bool:
    """RLock 没有 `locked()`（T105 换成 RLock 后此处要跟着改）：能立刻拿到就是空闲。"""
    if lock.acquire(blocking=False):
        lock.release()
        return False
    return True


def _set_depth(key: str, value: int) -> None:
    depth = getattr(_LOCAL_HELD, "depth", None)
    if depth is None:
        depth = {}
        _LOCAL_HELD.depth = depth
    depth[key] = value


def _read_holder(p: Path) -> dict | None:
    """读取锁文件元数据；首字节为 OS 锁占位字节。"""
    try:
        with p.open("rb") as f:
            f.seek(1)
            raw = f.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {"raw": raw}
    except json.JSONDecodeError:
        return {"raw": raw}


def _try_os_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as ex:
        if ex.errno in (11, 13):
            return False
        raise


def inspect_lock(path: Path | str) -> tuple[bool | None, dict | None]:
    """检查 advisory lock 是否正被持有，不创建/删除锁文件，也不改写元数据。

    返回 (locked, holder)：False 表示文件存在但当前无人持锁；True 表示已被持有；
    None 表示无法可靠探测（例如权限问题）。永久保留的锁文件本身不代表活跃锁。
    """
    p = Path(path)
    # 2026-12-22 复核 P1-3：链接检查必须在最前面——`p.exists()` 会漏掉**悬空链接**
    # （返回 False → 旧实现报"无人持锁"，而 write_lock 对同一路径是拒绝的），且
    # "本线程已持锁"的早退分支也不能先去 `_read_holder` 跟随链接读目标内容。
    try:
        _reject_link_lock_file(p)
    except ValueError:
        return None, None
    if not p.exists():
        return False, None
    local = _local_lock(p)
    if _held_depth(str(p.resolve())) or _lock_is_busy(local):
        return True, _read_holder(p)

    fd = None
    try:
        flags = os.O_RDWR
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(p), flags)
        _assert_fd_matches_path(fd, p)
        if _try_os_lock(fd):
            _unlock(fd)
            return False, None
        return True, _read_holder(p)
    except FileNotFoundError:
        return False, None
    except ValueError:
        # 句柄与路径不一致 / 属性取不到：探测不可信，不去读链接目标
        return None, None
    except OSError:
        return None, _read_holder(p)
    finally:
        if fd is not None:
            os.close(fd)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def write_lock(name: str = "kb", tool: str = "?", *, build_dir: Path | str | None = None,
               wait_sec: float = 0.0, target: str | Path | None = None):
    """获取跨进程排他锁。

    OS 锁是唯一所有权事实；PID/工具名只用于诊断。锁文件不删除，避免进程 A
    解锁/删除与进程 B 新建同名锁之间出现 inode/file-object 分裂。

    锁名归一化（评审 T88）：给了 `target` 就由 `lock_name_for_target` 决定，
    不再相信调用方写死的 "kb"/"online"。原先两套命名并存时，同一在线库上的
    `extract`（"kb"）与 `refresh`（"online"）会各锁各的、互不排斥。
    """
    if target is not None:
        name = lock_name_for_target(target)
    name = _check_lock_name(name)
    d = lock_dir(build_dir)
    p = d / f"{name}.lock"
    key = str(p.resolve())
    local = _local_lock(p)
    depth = _held_depth(key)
    if depth:
        # T105：本线程已持有这把锁——只加深重入计数，不再碰 OS 锁（同进程第二个 fd 会自阻塞）。
        _set_depth(key, depth + 1)
        try:
            yield p
        finally:
            _set_depth(key, _held_depth(key) - 1)
        return
    deadline = time.monotonic() + max(0.0, wait_sec)
    local_wait = max(0.0, deadline - time.monotonic())
    if not local.acquire(timeout=local_wait):
        raise LockHeld(p, _read_holder(p))

    fd = None
    acquired = False
    try:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):       # POSIX：最终组件是符号链接时直接 ELOOP
            flags |= os.O_NOFOLLOW
        # 2026-12-22 评审 P0-4 / 复核 P1-1：路径级检查 + 打开后的**句柄级**复核。
        # Windows 没有 O_NOFOLLOW，只靠路径检查挡不住"检查后被换成链接"的窗口。
        _reject_link_lock_file(p)
        fd = os.open(str(p), flags, 0o600)
        _assert_fd_matches_path(fd, p)
        # Windows byte-range locking 需要文件至少有一个字节；该字节不承载 JSON。
        if os.fstat(fd).st_size < 1:
            os.write(fd, b"\0")
            os.fsync(fd)
        while not _try_os_lock(fd):
            if time.monotonic() >= deadline:
                raise LockHeld(p, _read_holder(p))
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        acquired = True
        _set_depth(key, 1)

        metadata = {
            "pid": os.getpid(), "tool": tool,
            "target": str(target) if target else ("kb.sqlite" if name == "kb" else name),
            "started_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        }
        payload = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, 1 + len(payload))
        os.fsync(fd)
        yield p
    finally:
        _set_depth(key, 0)
        if fd is not None:
            if acquired:
                try:
                    _unlock(fd)
                except OSError:
                    pass
            os.close(fd)
        local.release()
