# -*- coding: utf-8 -*-
"""文件路径边界：所有来自清单/语料的相对路径都必须先过这里。

拒绝绝对路径、`..`、Windows drive，并校验 resolve 后仍在指定根内。
"""
from __future__ import annotations

import contextlib
import os
import re
import stat
from pathlib import Path, PurePosixPath

# Windows 的 junction/挂载点不是 symlink，但带 reparse point 属性（os.walk 会进去）
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class UnsafePath(ValueError):
    """路径越界/非法；调用方应拒绝处理并记失败，而不是继续打开文件。"""


# T101：Windows 保留设备名。清单来自 Windows 抓取，`CON`/`NUL.txt` 这类相对路径在 POSIX
# 上只是普通文件名，交给 Win32 打开时却会指到设备；结尾点/空格同理会静默被系统裁掉，
# 造成"写入的文件名与清单不一致"。冲突时宁可拒，不猜。
_WIN_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
                 | {f"COM{i}" for i in range(10)} | {f"LPT{i}" for i in range(10)})


def _win_unsafe_segment(seg: str) -> str | None:
    """返回该段在 Windows 下的非法原因，合法则 None。"""
    if seg.endswith((".", " ")):
        return "结尾点/空格"
    if seg.split(".", 1)[0].strip().upper() in _WIN_RESERVED:
        return "Windows 保留设备名"
    return None


def _check_rel(rel: str | Path) -> Path:
    raw = str(rel)
    if not raw or "\x00" in raw:
        raise UnsafePath("空路径或含 NUL")
    # 清单常来自 Windows，必须在 POSIX 测试机上也识别反斜杠穿越。
    if raw.startswith(("\\\\", "//")) or re.match(r"^[A-Za-z]:", raw):
        raise UnsafePath(f"绝对路径不允许: {raw}")
    normalized = raw.replace("\\", "/")
    p = PurePosixPath(normalized)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts):
        raise UnsafePath(f"相对路径含绝对路径、.. 或空段: {raw}")
    if any(":" in part for part in p.parts):  # Windows NTFS alternate data stream
        raise UnsafePath(f"路径段不允许包含冒号/ADS: {raw}")
    for part in p.parts:
        why = _win_unsafe_segment(part)
        if why:
            raise UnsafePath(f"路径段{why}（{part!r}）: {raw}")
    return Path(*p.parts)


def safe_join(root: Path, rel: str | Path, *, must_exist: bool = False) -> Path:
    """把 rel 安全地拼到 root 下；符号链接解析后仍须位于 root 内。"""
    root_p = Path(root)
    # 评审 T76：未设 KB_CORPUS_ROOT 时 config 保留占位默认（相对路径），resolve 会把它落到 cwd
    # 并通过 containment 检查——不碰库的写盘入口（如 ocr_pages.save_text）于是把脏产物写进仓库。
    # 根必须是绝对路径（显式设置的环境变量已在 config._validated_env 校验过）。
    if not root_p.is_absolute():
        raise UnsafePath(f"根路径不是绝对路径（疑似未设环境变量）：{root_p}")
    root = root_p.resolve()
    rel_p = _check_rel(rel)
    candidate = root / rel_p
    try:
        resolved = candidate.resolve(strict=must_exist)
    except OSError as ex:
        raise UnsafePath(f"路径无法解析: {rel!r}: {ex}") from ex
    try:
        resolved.relative_to(root)
    except ValueError as ex:
        raise UnsafePath(f"路径越界: {rel!r} -> {resolved}") from ex
    if must_exist and (not resolved.exists() or not resolved.is_file()):
        raise UnsafePath(f"文件不存在或不是普通文件: {rel!r}")
    return resolved


def is_link(path: Path) -> bool:
    """符号链接 / Windows junction / 其它 reparse point——遍历时一律不跟随。"""
    try:
        st = path.lstat()
    except OSError:
        return True                       # 取不到属性就当不可信
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


# 校验快照：dev/ino 定位对象身份，size/mtime_ns 兜住 ino 不可用的文件系统
StatKey = tuple[int, int, int, int]


def stat_key(st) -> StatKey:
    """(dev, ino, size, mtime_ns)：校验时记下，打开后复核。"""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def open_no_follow(path, *, mode: str = "rb", encoding: str | None = None):
    """按**不跟随最终组件**的方式打开文件（#64 的句柄级原语）。

    为什么需要它：`safe_join` 校验的是"此刻的路径"，路径与打开之间若被换成 junction/符号链接，
    裸 `open()` 会跟着链接读到别处（TOCTOU）。这里把"不跟随"下沉到句柄：

    - POSIX：`os.open(..., O_NOFOLLOW)`，最终组件是链接时直接 `ELOOP`；
    - Windows：`CreateFileW(..., FILE_FLAG_OPEN_REPARSE_POINT)` 打开**链接本身**，
      再用 `GetFileInformationByHandleEx(FileAttributeTagInfo)` 看 reparse 位——
      置位就关句柄并抛 `UnsafePath`，不会顺着链接去读目标。

    **祖先目录被换成 junction** 这一层不在开打本身（`FILE_FLAG_OPEN_REPARSE_POINT` 只作用于
    最终组件），而是由 `open_verified` 的 `handle_path()` 收口：句柄打开后向内核要"这个对象
    实际在哪"，再按这个真实路径判根内——判的是已打开的对象，中间没有窗口可用。
    """
    p = Path(path)
    if os.name == "nt":                      # pragma: no cover - Windows 分支
        fh = _open_no_follow_win(p)
        try:
            return os.fdopen(fh, mode, encoding=encoding)
        except BaseException:
            os.close(fh)
            raise
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as ex:
        if ex.errno in (getattr(os, "ELOOP", 40), 40, 62):   # 符号链接 / Windows 重解析点
            raise UnsafePath(f"最终组件是链接（拒绝跟随）: {p}") from ex
        raise
    return os.fdopen(fd, mode, encoding=encoding)


def handle_path(fh) -> Path | None:
    """问内核"这个已打开的句柄实际指向哪"，拿不到返回 None（#64 残余①）。

    为什么不用 `Path.resolve()`：那是**按路径再解析一遍**，解析与真正读之间还有窗口；
    句柄的真实路径是打开那一刻对象自己的身份，祖先目录里的 junction/映射盘已经被内核解析完，
    再拿它判一次根内就补上了"祖先级被顶替"的漏洞（逐级 relative-open 要先有目录句柄，
    这里换来的是同一个结论、少一层 Win32 依赖）。

    平台实现：Windows `GetFinalPathNameByHandleW`（去掉 `\\\\?\\` 前缀，UNC 还原）；
    Linux `/proc/self/fd/N`；macOS `fcntl(F_GETPATH)`。已删除/未链接的句柄返回 None。
    """
    try:
        fd = fh.fileno()
    except (AttributeError, ValueError, OSError):
        return None
    if os.name == "nt":                        # pragma: no cover - Windows 分支
        return _handle_path_win(fd)
    try:
        if os.path.islink(f"/proc/self/fd/{fd}"):
            raw = os.readlink(f"/proc/self/fd/{fd}")
            if raw.endswith(" (deleted)"):
                return None
            return Path(raw)
    except OSError:
        pass
    try:                                       # macOS
        import fcntl
        if hasattr(fcntl, "F_GETPATH"):
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            text = raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            return Path(text) if text else None
    except (ImportError, OSError):
        pass
    return None


def _handle_path_win(fd: int) -> Path | None:   # pragma: no cover - Windows 分支
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = _kernel32()
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    size = 1024
    while size <= 32768:
        buf = ctypes.create_unicode_buffer(size)
        n = kernel32.GetFinalPathNameByHandleW(handle, buf, size, 0)   # VOLUME_NAME_DOS
        if n == 0:
            return None
        if n < size:
            text = buf.value
            if text.startswith("\\\\?\\UNC\\"):
                text = "\\\\" + text[8:]
            elif text.startswith("\\\\?\\"):
                text = text[4:]
            return Path(text) if text else None
        size = n + 1
    return None


_KERNEL32 = None


def _kernel32():
    """kernel32 句柄（首次调用时定原型）。每次开文件都会问一次真实路径，
    反复 `WinDLL(...)` + 设 argtypes 是纯浪费。"""
    global _KERNEL32
    if _KERNEL32 is None:                    # pragma: no cover - Windows 分支
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        k.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                wintypes.DWORD, wintypes.DWORD]
        _KERNEL32 = k
    return _KERNEL32


def _open_no_follow_win(p: Path) -> int:
    """CreateFileW + FILE_FLAG_OPEN_REPARSE_POINT，返回可被 `os.fdopen` 接管的 fd。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_SHARE_ALL = 0x00000007
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    FileAttributeTagInfo = 9

    class FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    handle = kernel32.CreateFileW(
        str(p), FILE_READ_ATTRIBUTES | 0x80000000,  # GENERIC_READ
        FILE_SHARE_ALL, None, OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == INVALID_HANDLE:
        raise OSError(ctypes.get_last_error(), f"CreateFileW 失败: {p}")
    info = FILE_ATTRIBUTE_TAG_INFO()
    ok = kernel32.GetFileInformationByHandleEx(
        wintypes.HANDLE(handle), FileAttributeTagInfo,
        ctypes.byref(info), ctypes.sizeof(info))
    if not ok or info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
        kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise UnsafePath(f"最终组件是重解析点（拒绝跟随）: {p}")
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise


def open_verified(path, *, root=None, expected: StatKey | None = None,
                  mode: str = "rb", encoding: str | None = None,
                  no_follow: bool | None = None):
    """打开文件并复核"打开的就是校验过的那个对象"，收口 safe_join 之后的 TOCTOU 窗口。

    四道检查：
    1. 句柄 fstat 与路径当前 stat 的 (dev, ino) 一致——打开前后路径被换成别的文件
       （含换成链接指向别处）会在这里对不上；
    2. 给了 root 时**按句柄的真实路径**判根内（`handle_path()`）——祖先目录里某一级被换成
       junction/软链导致越界，在打开后的对象上就能看出来；拿不到句柄真实路径时退回路径解析；
    3. 给了 root 时路径 resolve 后仍在 root 内——兜住"句柄路径不可用"的平台/文件系统；
    4. 给了 expected（safe_join 时的 stat_key）时逐字段比对——发现校验后内容被替换。

    注意打开本身在**给了 root 时**走 `open_no_follow`（#64）：清单给的路径，最终组件是
    链接/reparse point 就根本打不开。没给 root 的调用（探针、临时文件、用户显式指定的单个文件）
    保持旧语义——这里的链接可能是有意的，硬拦会制造假阳性；需要的话显式传 `no_follow=True`。
    """
    p = Path(path)
    follow = no_follow is False or (no_follow is None and root is None)
    fh = (open(p, mode, encoding=encoding) if follow
          else open_no_follow(p, mode=mode, encoding=encoding))
    try:
        st_fd = os.fstat(fh.fileno())
        try:
            st_path = p.stat()
        except OSError as ex:
            raise UnsafePath(f"打开后路径不可用（疑似被替换）: {p}: {ex}") from ex
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            raise UnsafePath(f"打开前后文件身份不一致（疑似被替换）: {p}")
        if root is not None:
            real = handle_path(fh)
            if real is not None and not resolves_inside(root, real):
                raise UnsafePath(f"句柄真实路径越出根目录（祖先目录疑似被顶替）: {p} -> {real}")
            if not resolves_inside(root, p):
                raise UnsafePath(f"打开后路径越出根目录（疑似被替换为链接）: {p}")
        if expected is not None and stat_key(st_fd) != tuple(expected):
            raise UnsafePath(f"打开后文件与校验快照不一致（疑似被替换）: {p}")
        return fh
    except BaseException:
        fh.close()
        raise


def copy_verified(src, dst, *, root: Path | None = None,
                  expected: StatKey | None = None, chunk: int = 1 << 20) -> Path:
    """`shutil.copy*` 的替代：**用校验过的句柄读**，自己写目标（#64 残余②）。

    为什么不能直接 `shutil.copy2`：它按路径重新打开源文件，句柄不在我们手里，
    路径被换成链接就跟着读别处。这里源侧走 `open_verified`（句柄级 no-follow + 身份复核 +
    句柄真实路径判根内），目标侧是我们自己的路径，写多少就是读到多少。

    与 `staged_copy` 的分工：`staged_copy` 是"交给外部库/进程打开"（临时副本）；
    这里是"我们自己复制一份存档/备份"（目标由调用方指定）。
    """
    src_p, dst_p = Path(src), Path(dst)
    try:
        if dst_p.exists() and os.path.samefile(src_p, dst_p):
            # 目标就是源：先以 "wb" 打开会截断源，随后读到的就是空文件（数据丢失）
            raise UnsafePath(f"源与目标指向同一文件，拒绝复制: {src_p}")
    except OSError:
        pass
    with open_verified(src_p, root=root, expected=expected) as fin, dst_p.open("wb") as fout:
        while True:
            block = fin.read(chunk)
            if not block:
                break
            fout.write(block)
    try:
        st = src_p.stat()
        os.utime(dst_p, ns=(st.st_atime_ns, st.st_mtime_ns))   # 等价 copy2 的元数据保留
    except OSError:
        pass
    return dst_p


@contextlib.contextmanager
def staged_copy(path, *, root: Path | None = None, suffix: str | None = None):
    """把校验过的文件**复制到私有临时目录**，再把临时路径交给外部库（#64 残余②）。

    为什么要复制：`pymupdf.open()` / OCR 子进程 / `shutil.copy*` 都只吃路径，句柄不在我们手里，
    "复核到打开"之间的窗口没法用 no-follow 关掉。这里改成：用 `open_verified`（句柄级 no-follow +
    身份复核）读一次，写进 `mkdtemp` 出来的私有目录（随机名、随机目录），外部库打开的是**我们自己的
    那份副本**——原路径再怎么被换件也影响不到它。读到的内容还是校验通过的那一版。

    代价是一次全量拷贝（大 PDF 上是百 MB 级 IO），所以只用在"交接给外部进程/库"的地方，
    不要拿它替代普通读取。退出时连同临时目录一起删。
    """
    import shutil
    import tempfile
    src = Path(path)
    tmpdir = Path(tempfile.mkdtemp(prefix="kb-stage-"))
    try:
        dst = tmpdir / f"payload{(suffix if suffix is not None else src.suffix)}"
        with open_verified(src, root=root) as fin, dst.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        yield dst
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def resolves_inside(root: Path, path: Path) -> bool:
    """path 解析后是否仍在 root 内（junction/symlink 逃逸判定）。"""
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def ensure_no_link(path, *, root: Path | None = None) -> Path:
    """交接给外部进程/库之前复核：路径自身与各级祖先都不是链接/reparse point。

    `safe_join` 在解析时已经拦过一次越界，但解析到使用之间路径可能被换成 junction
    （Windows 上 junction 不需要管理员权限即可建）。把这些路径交给
    `pymupdf.open()` / PaddleOCR 子进程 / `shutil.copy*` 时，句柄不在我们手里，
    没法像 `open_verified` 那样打开后 fstat 复核，只能在交接前重查一遍。

    覆盖范围：**预先埋好 junction 顶替**（静态替换）这一层。
    仍未覆盖：本检查到外部工具真正打开文件之间的 TOCTOU 窗口——Windows 没有可继承的
    no-follow 句柄原语，需要 CreateFileW + FILE_FLAG_OPEN_REPARSE_POINT 并按句柄传递，
    见 `docs/63` #64。所以这是"收窄"而不是"关闭"。
    """
    p = Path(path)
    root_r = Path(root).resolve() if root is not None else None
    if root is not None and not resolves_inside(root_r, p):
        raise UnsafePath(f"路径越出根目录（疑似链接逃逸）: {p}")
    # 存在的部分逐级查；不存在的输出路径从最近的已存在祖先查起（尾部由调用方保证）。
    cur = p
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    while True:
        if is_link(cur):
            raise UnsafePath(f"路径链上有链接/reparse point（疑似被顶替）: {cur}")
        if cur == cur.parent:
            break
        cur = cur.parent
    return p


def walk_files(root: Path, suffixes: tuple[str, ...]):
    """遍历 root 下的普通文件：剪掉 junction/软链目录，跳过逃逸文件。

    语料目录里出现 junction 时 os.walk 会一路走进别处（读的是语料外正文、写的是
    语料外路径）；这里统一在入口剪枝，各调用方不必重复实现。
    """
    root_r = Path(root).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not is_link(Path(dirpath) / d)]
        for fn in filenames:
            if suffixes and not fn.lower().endswith(suffixes):
                continue
            p = Path(dirpath) / fn
            if is_link(p) or not resolves_inside(root_r, p):
                continue
            yield p
