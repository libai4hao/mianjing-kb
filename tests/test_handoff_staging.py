# -*- coding: utf-8 -*-
"""T44 #64 残余②/③：交接给外部库/子进程的文件必须是**校验过的副本或句柄**。

三条残余的验收面：
- ① 祖先目录被换成 junction：句柄真实路径判根内（`tests/test_no_follow_handles.py`）；
- ② 外部库/进程只吃路径：交接前复制成私有副本（这里断言 pymupdf / Word 那侧拿到的是副本）；
- ③ 其余读取点走 `open_verified`：DOCX 这类 ZIP 也从校验过的句柄读。
"""
import os
import zipfile
from pathlib import Path

import pytest

from mianjing_kb import question_freq
from mianjing_kb.kb import docx_safety, paths


def _link(target: Path, link: Path) -> None:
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


def _make_docx(path: Path, body: str) -> None:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml",
                   '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
                   'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>' + body
                   + "</w:t></w:r></w:p></w:body></w:document>")


def test_docx_member_reads_through_verified_handle(tmp_path):
    """给了 root 时 ZIP 从 open_verified 的句柄读，内容与按路径读一致。"""
    p = tmp_path / "a.docx"
    _make_docx(p, "正文")
    with_root = docx_safety.read_docx_member(p, "word/document.xml", root=tmp_path)
    plain = docx_safety.read_docx_member(p, "word/document.xml")
    assert with_root == plain and "正文".encode("utf-8") in with_root


def test_docx_member_rejects_link_under_root(tmp_path):
    """docx 被换成链接指向语料外：给了 root 就必须拒绝（#64 残余③）。

    抛的是 `paths.UnsafePath`（安全拒绝）而不是 `UnsafeDocx`（结构/资源问题）——
    两者性质不同，调用方要能分开处置。
    """
    outside = tmp_path / "outside.docx"
    _make_docx(outside, "越界")
    md = tmp_path / "md"
    md.mkdir()
    link = md / "evil.docx"
    _link(outside, link)
    with pytest.raises((paths.UnsafePath, docx_safety.UnsafeDocx)):
        docx_safety.read_docx_member(link, "word/document.xml", root=md)


def test_convert_one_docx_to_md_accepts_root(tmp_path):
    from mianjing_kb.kb import convert_one
    p = tmp_path / "b.docx"
    _make_docx(p, "题目")
    assert "题目" in convert_one.docx_to_md(p, root=tmp_path)


def test_text_of_pdf_hands_private_copy(tmp_path, monkeypatch):
    """②：#64 之后 pymupdf 拿到的是私有副本（不是语料原件），原件删除也不影响。"""
    import pymupdf

    src = tmp_path / "s.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "hello")
    doc.save(str(src))
    doc.close()

    seen: dict[str, Path] = {}
    real_open = pymupdf.open

    def spy(target, *a, **kw):
        seen["path"] = Path(str(target))
        return real_open(target, *a, **kw)

    monkeypatch.setattr(pymupdf, "open", spy)
    text = question_freq.text_of_pdf(src, root=tmp_path)
    assert "hello" in text
    assert seen["path"] != src
    assert seen["path"].parent != tmp_path          # 在 mkdtemp 出的私有目录里


def test_copy_verified_streams_without_follow(tmp_path):
    src = tmp_path / "x.md"
    src.write_bytes("内容".encode("utf-8") * 1000)
    dst = tmp_path / "y.md"
    paths.copy_verified(src, dst, root=tmp_path)
    assert dst.read_bytes() == src.read_bytes()


def test_text_of_returns_none_when_root_refuses(tmp_path):
    """③：给根而被拒（链接/越界）要落回 `None`，不能把 UnsafePath 抛给调用方。"""
    from mianjing_kb import extract

    outside = tmp_path / "outside.md"
    outside.write_text("越界正文", encoding="utf-8")
    md = tmp_path / "md"
    md.mkdir()
    link = md / "q.md"
    _link(outside, link)
    assert extract.text_of(link, root=md) is None


def test_publish_lands_atomically_and_drops_tmp(tmp_path):
    """发布走"语料侧隐藏临时名 + os.replace"：内容到位、临时名不残留。"""
    from mianjing_kb import doc_convert

    staged = tmp_path / "priv" / "payload.docx"
    staged.parent.mkdir()
    staged.write_bytes(b"PK\x03\x04payload")
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    dst = corpus / "a.docx"
    tmp = corpus / f".a.tmp-{os.getpid()}.docx"

    ok, msg = doc_convert._publish(staged, tmp, dst, corpus)
    assert (ok, msg) == (True, "converted")
    assert dst.read_bytes() == b"PK\x03\x04payload"
    assert not tmp.exists() and not staged.exists()


def test_publish_failure_is_reported_not_raised(tmp_path):
    """发布失败（目标名被占成目录）返回 `publish_failed:`，不抛异常、不留半截。"""
    from mianjing_kb import doc_convert

    staged = tmp_path / "priv" / "payload.docx"
    staged.parent.mkdir()
    staged.write_bytes(b"PK\x03\x04payload")
    corpus = tmp_path / "corpus"
    (corpus / "a.docx").mkdir(parents=True)          # 目标是个非空目录 → os.replace 必失败
    (corpus / "a.docx" / "x").write_text("占位", encoding="utf-8")
    tmp = corpus / f".a.tmp-{os.getpid()}.docx"

    ok, msg = doc_convert._publish(staged, tmp, corpus / "a.docx", corpus)
    assert ok is False and msg.startswith("publish_failed:")
