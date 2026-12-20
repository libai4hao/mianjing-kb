# -*- coding: utf-8 -*-
"""T44 #64：句柄级 no-follow——最终组件是链接/reparse point 时根本不打开。"""
import os
from pathlib import Path

import pytest

from mianjing_kb.kb import paths, textio


def _link(target: Path, link: Path) -> None:
    """优先软链；Windows 无权限时退到 junction（只支持目录目标）。"""
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        # junction 只能指向目录；文件目标在无软链权限的环境上无法构造，直接跳过。
        if os.name != "nt" or target.is_file():
            pytest.skip("该环境无法为文件创建符号链接（无软链权限）")
        import _winapi
        try:
            _winapi.CreateJunction(str(target), str(link))
        except OSError:
            pytest.skip("该环境无法创建 junction")


def test_open_no_follow_reads_regular_file(tmp_path):
    p = tmp_path / "a.md"
    p.write_text("正文", encoding="utf-8")
    with paths.open_no_follow(p) as f:
        assert f.read().decode("utf-8") == "正文"


def test_open_no_follow_rejects_symlinked_file(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("真", encoding="utf-8")
    link = tmp_path / "link.md"
    _link(real, link)
    with pytest.raises(paths.UnsafePath):
        paths.open_no_follow(link)


def test_ancestor_junction_is_caught_by_root_check(tmp_path):
    """祖先目录被换成 junction：no-follow 只管最终组件，这一层由 root 复核兜住。

    Windows 的 `FILE_FLAG_OPEN_REPARSE_POINT` 只作用于最终组件，逐级 relative-open 要
    `NtCreateFile`。所以契约是：`open_no_follow` 放行（祖先不在它职责内），
    `open_verified(root=...)` / `textio.read_bytes(root=...)` 必须拦下越界。
    """
    if os.name != "nt":
        pytest.skip("junction 只在 Windows 上有意义")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.md").write_text("越界", encoding="utf-8")
    inside = tmp_path / "inside"
    inside.mkdir()
    link_dir = inside / "j"
    _link(outside, link_dir)
    with pytest.raises(paths.UnsafePath):
        paths.open_verified(link_dir / "f.md", root=inside)
    with pytest.raises(paths.UnsafePath):
        textio.read_bytes(link_dir / "f.md", root=inside)


def test_open_verified_uses_no_follow(tmp_path):
    """open_verified 必须走 no-follow：链接在"校验路径 → 打开"之间被顶替的窗口就此关掉。"""
    real = tmp_path / "real.md"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "link.md"
    _link(real, link)
    with pytest.raises(paths.UnsafePath):
        paths.open_verified(link, root=tmp_path)


def test_textio_root_reads_and_blocks_escape(tmp_path):
    md = tmp_path / "md"
    md.mkdir()
    good = md / "q.md"
    good.write_text("# 题\n正文", encoding="utf-8")
    assert textio.read_text(good, root=md).startswith("# 题")

    outside = tmp_path / "out.md"
    outside.write_text("越界", encoding="utf-8")
    link = md / "evil.md"
    _link(outside, link)
    with pytest.raises(paths.UnsafePath):
        textio.read_bytes(link, root=md)


def test_textio_without_root_keeps_old_behaviour(tmp_path):
    """没有根的路径（探针/临时文件）不能硬塞根，否则假阳性。"""
    p = tmp_path / "note.md"
    p.write_text("ok", encoding="utf-8")
    assert textio.read_text(p) == "ok"


def test_staged_copy_hands_over_private_copie(tmp_path):
    """#64 残余②：交接外部库时给的是我们自己的副本，原路径被换件影响不到它。"""
    src = tmp_path / "doc.pdf"
    src.write_bytes(b"%PDF-1.4 payload")
    seen = {}
    with paths.staged_copy(src, root=tmp_path, suffix=".pdf") as staged:
        seen["path"] = staged
        assert staged != src
        assert staged.read_bytes() == src.read_bytes()
        assert staged.suffix == ".pdf"
        # 复制期间把原文件换掉：副本不受影响
        src.write_bytes(b"swapped")
        assert staged.read_bytes() == b"%PDF-1.4 payload"
    assert not Path(seen["path"]).exists()          # 退出即清临时目录


def test_staged_copy_rejects_escape(tmp_path):
    md = tmp_path / "md"
    md.mkdir()
    outside = tmp_path / "o.pdf"
    outside.write_bytes(b"x")
    link = md / "evil.pdf"
    _link(outside, link)
    with pytest.raises(paths.UnsafePath):
        with paths.staged_copy(link, root=md):
            pass


def test_handle_path_resolves_ancestor_junction(tmp_path):
    """残余①：祖先 junction 由**句柄真实路径**兜住，不再只靠"按路径再解析一遍"。

    这里不调 `open_verified`（它会先被路径复核拦下），而是直接拿句柄要真实路径——
    证明这一层判断在"已打开的对象"上成立，与路径级检查是两套证据。
    """
    if os.name != "nt":
        pytest.skip("junction 只在 Windows 上有意义")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.md").write_text("越界", encoding="utf-8")
    inside = tmp_path / "inside"
    inside.mkdir()
    link_dir = inside / "j"
    _link(outside, link_dir)

    with paths.open_no_follow(link_dir / "f.md") as fh:      # 最终组件是普通文件，放行
        real = paths.handle_path(fh)
    assert real is not None
    assert paths.resolves_inside(inside, real) is False       # 句柄说：实际在根外
    assert str(real).startswith(str(outside.resolve()))


def test_open_verified_survives_path_check_race(tmp_path, monkeypatch):
    """把路径级复核打成"永远通过"（模拟校验之后才被顶替），句柄级仍须拦下。"""
    if os.name != "nt":
        pytest.skip("junction 只在 Windows 上有意义")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.md").write_text("越界", encoding="utf-8")
    inside = tmp_path / "inside"
    inside.mkdir()
    link_dir = inside / "j"
    _link(outside, link_dir)

    real_resolves_inside = paths.resolves_inside
    monkeypatch.setattr(paths, "resolves_inside",
                        lambda root, path: True if Path(path) == link_dir / "f.md"
                        else real_resolves_inside(root, path))
    with pytest.raises(paths.UnsafePath, match="句柄真实路径"):
        paths.open_verified(link_dir / "f.md", root=inside)


def test_copy_verified_copies_bytes_and_mtime(tmp_path):
    src = tmp_path / "a.md"
    src.write_text("正文", encoding="utf-8")
    dst = tmp_path / "b.md"
    paths.copy_verified(src, dst, root=tmp_path)
    assert dst.read_text(encoding="utf-8") == "正文"
    assert dst.stat().st_mtime_ns == src.stat().st_mtime_ns


def test_copy_verified_rejects_link_source(tmp_path):
    """`shutil.copy*` 会跟着链接读别处；copy_verified 拒绝。"""
    outside = tmp_path / "out.md"
    outside.write_text("越界", encoding="utf-8")
    md = tmp_path / "md"
    md.mkdir()
    link = md / "evil.md"
    _link(outside, link)
    with pytest.raises(paths.UnsafePath):
        paths.copy_verified(link, tmp_path / "dst.md", root=md)


def test_copy_verified_rejects_same_file(tmp_path):
    """源=目标：先开 "wb" 会截断源再读，结果是空文件（copy_verified 必须拒绝）。"""
    p = tmp_path / "same.md"
    p.write_text("正文", encoding="utf-8")
    with pytest.raises(paths.UnsafePath):
        paths.copy_verified(p, p, root=tmp_path)
    assert p.read_text(encoding="utf-8") == "正文"      # 源没被截断


def test_gate_read_text_info_accepts_root(tmp_path):
    from mianjing_kb import gate
    p = tmp_path / "m.md"
    p.write_text("题干" * 20, encoding="utf-8")
    raw, enc = gate.read_text_info(p, root=tmp_path)
    assert enc in ("utf-8-sig", "utf-8-replace") and raw.startswith("题干")
