# -*- coding: utf-8 -*-
"""路径边界：清单/语料相对路径不得越出根目录。"""
import pytest

from mianjing_kb.kb import paths


def test_safe_join_accepts_nested_rel(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a").mkdir()
    (root / "a" / "b.txt").write_text("x", encoding="utf-8")
    assert paths.safe_join(root, "a/b.txt") == (root / "a/b.txt").resolve()


@pytest.mark.parametrize("rel", ["../outside.txt", "/abs/outside.txt", "C:/abs.txt", "", "a/../b"])  # privacy-scan: allow 合成测试路径
def test_safe_join_rejects_escape(tmp_path, rel):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(paths.UnsafePath):
        paths.safe_join(root, rel)


def test_safe_join_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text("secret", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台/权限不支持 symlink")
    with pytest.raises(paths.UnsafePath):
        paths.safe_join(root, "link.txt", must_exist=True)


# ---------------- P2：safe_join 之后的 TOCTOU 收口 ----------------
def test_open_verified_reads_normal_file(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    with paths.open_verified(f) as fh:
        assert fh.read() == b"hello"


def test_open_verified_rejects_replacement_after_check(tmp_path):
    """校验拿到快照后、打开前文件被整份替换：必须拒绝，而不是读进新内容。"""
    root = tmp_path / "root"
    root.mkdir()
    f = root / "a.txt"
    f.write_text("old-content", encoding="utf-8")
    key = paths.stat_key(f.stat())
    f.unlink()
    f.write_text("new-content!", encoding="utf-8")     # 同路径，换了对象
    with pytest.raises(paths.UnsafePath):
        paths.open_verified(f, expected=key)


def test_open_verified_rejects_symlink_escape_after_open(tmp_path):
    """打开的是通向根外的链接：句柄与路径 stat 一致也拦得住（resolve 边界复检）。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "s.txt"
    secret.write_text("secret", encoding="utf-8")
    link = root / "l.txt"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台/权限不支持 symlink")
    with pytest.raises(paths.UnsafePath):
        paths.open_verified(link, root=root)


def test_open_verified_rejects_missing_file(tmp_path):
    with pytest.raises(OSError):
        paths.open_verified(tmp_path / "nope.txt")


def test_stat_key_is_stable_across_repeated_stat(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    assert paths.stat_key(f.stat()) == paths.stat_key(f.stat())


# ---------------- M19：交接给外部进程/库之前的链接链复检 ----------------
def test_ensure_no_link_accepts_plain_file(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    f = root / "sub" / "a.txt"
    f.write_text("x", encoding="utf-8")
    assert paths.ensure_no_link(f, root=root) == f


def test_ensure_no_link_accepts_missing_tail(tmp_path):
    """输出路径可以还不存在：只查已存在的祖先。"""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    assert paths.ensure_no_link(root / "sub" / "new.md", root=root)


def test_ensure_no_link_rejects_link_component(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "sub" / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台/权限不支持 symlink")
    f = root / "sub" / "link" / "x.txt"
    (outside / "x.txt").write_text("y", encoding="utf-8")
    with pytest.raises(paths.UnsafePath):
        paths.ensure_no_link(f, root=root)
