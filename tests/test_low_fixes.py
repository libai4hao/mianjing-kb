# -*- coding: utf-8 -*-
"""docs/64 §3.3 low 项的定点回归：L1 / L7 / L8 / L10 / L13。

每条都对应一个"看起来只是写法问题、实际会吞数据或漏释放资源"的点，用例都按
失败场景构造（不是 happy path），失败模式和评审描述一致。
"""
import importlib
import os
import sys
import time

import pytest

from mianjing_kb import chunker
from mianjing_kb import search as search_mod


# ---------------- L1：R8 续块 span 在有空洞的答案区不能左漂 ----------------

def test_r8_continuation_spans_survive_excluded_page_line(monkeypatch):
    """答案区中间夹一页页码 → `a_text` 在原文里断开；续块 span 必须仍落在原文对应位置。

    修复前：`_paras_with_spans` 用"块内累计偏移 + 起始偏移"算 span，剔除掉的行会
    让后面每一段整体左漂（实测第三段 span 指到"。。\n\n初始化…"的前 4 个字）。
    """
    md = ("1. 什么是 Java 的类加载机制？\n\n"
          "类加载分三步：加载、链接、初始化。\n\n"
          "12\n\n"
          "链接阶段会做验证和准备。\n\n"
          "初始化阶段执行静态块。\n")
    monkeypatch.setattr(chunker, "MAX_TOKENS", 8)          # 逼出 R8 续切
    blocks = chunker.chunk(md, split_long=True)["blocks"]
    assert len(blocks) >= 3
    for b in blocks[1:]:                                   # 续块：span 切片必须就是它的答案
        s, e = b["source_span"]
        assert md[s:e].strip() == b["a_text"].strip()
    assert [b["source_span"][1] for b in blocks] == sorted(b["source_span"][1] for b in blocks)


def test_r8_paras_with_spans_falls_back_without_segs():
    """没给 a_segs 时退回旧口径（只验证段切对、偏移连续），避免调用方漏传就崩。"""
    text = "段一\n\n段二"
    parts = chunker._paras_with_spans(text, 100)
    assert [p[0] for p in parts] == ["段一\n\n", "段二"]
    assert parts[0][1][0] == 100
    assert parts[0][1][1] == parts[1][1][0] == 100 + 4
    assert parts[-1][1][1] == 100 + len(text)


# ---------------- L7：拼 INSERT 前校验列名白名单 ----------------

def test_upsert_document_rejects_unknown_column(empty_kb_db):
    from mianjing_kb.kb import db as kbdb
    conn, _ = empty_kb_db
    with pytest.raises(ValueError, match="未知列"):
        kbdb.upsert_document(conn, {"doc_hash": "h", "no_such_col": 1})


def test_record_batch_rejects_unknown_column(empty_kb_db):
    from mianjing_kb.kb import db as kbdb
    conn, _ = empty_kb_db
    with pytest.raises(ValueError, match="未知列"):
        kbdb.record_batch(conn, batch_id="b", 影子列=1)


def test_upsert_document_still_writes_known_columns(empty_kb_db):
    from mianjing_kb.kb import db as kbdb
    conn, _ = empty_kb_db
    row = {"doc_hash": "h1", "sha256": "s1", "file_name": "a.md", "src_path": "a.md",
           "batch_id": "b1", "first_seen_at": "now", "last_seen_at": "now"}
    assert kbdb.upsert_document(conn, row) == "inserted"
    assert kbdb.upsert_document(conn, row) == "exists"
    conn.commit()


# ---------------- L8：缺 sqlite_vec 时向量通道按"不可用"降级，不抛 ImportError ----------------

def test_vector_search_degrades_when_sqlite_vec_missing(empty_kb_db, monkeypatch):
    conn, _ = empty_kb_db
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)   # import 即 ImportError
    with pytest.raises(search_mod.VectorUnavailable, match="sqlite_vec"):
        search_mod.vector_search(conn, "HashMap 扩容", 5)


def test_hybrid_search_falls_back_to_keyword_when_sqlite_vec_missing(empty_kb_db, monkeypatch):
    """hybrid 只捕 VectorUnavailable：ImportError 穿透就会让默认检索直接崩。

    关键词通道这里用桩替掉（空库没有 `documents`/fts 全貌，不是本条要测的东西），
    只断言"降级确实发生了、且走的是实体词项兜底那一趟"。
    """
    conn, _ = empty_kb_db
    conn.execute("CREATE TABLE vec_questions (qid INTEGER)")   # 表在、扩展不在
    conn.commit()
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    calls: list[bool] = []

    def fake_kw(con, query, limit=10, *args, allow_entity_route=False, **kw):
        calls.append(allow_entity_route)
        return [{"qid": 1, "q_text": query}]

    monkeypatch.setattr(search_mod, "keyword_search", fake_kw)
    diag: dict = {}
    out = search_mod.hybrid_search(conn, "HashMap 扩容", 5, diagnostics=diag)
    assert diag["vector"] == "unavailable" and "sqlite_vec" in diag["why"]
    assert calls == [False, True]        # 先普通关键词，再实体词项兜底
    assert [r["qid"] for r in out] == [1]


# ---------------- L10：PDF 墙钟预算 + 句柄必关 ----------------

def test_pdf_deadline_raises_over_budget():
    from mianjing_kb.kb import pdfbudget
    dl = pdfbudget.Deadline(seconds=0.01)
    time.sleep(0.02)
    with pytest.raises(pdfbudget.ResourceBudgetError, match="超时"):
        dl.check("测试")


def test_pdf_to_md_closes_handle_when_page_budget_exceeded(tmp_path, monkeypatch):
    """页数超预算时也要 close：Windows 上句柄没关就删不掉/挪不走文件。"""
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("pymupdf4llm")
    from mianjing_kb.kb import convert_one, pdfbudget

    src = tmp_path / "tiny.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "hello")
    doc.save(str(src))
    doc.close()

    def refuse(n, **kw):
        raise pdfbudget.ResourceBudgetError(f"PDF 页数超限: {n}")

    monkeypatch.setattr(pdfbudget, "check_page_count", refuse)
    with pytest.raises(pdfbudget.ResourceBudgetError):
        convert_one.pdf_to_md(src, str(tmp_path / "img"), "tiny")
    os.remove(src)                     # 句柄没关时这里会 PermissionError
    assert not src.exists()


# ---------------- L5：版本号不是层级题号 ----------------

def test_version_number_is_not_hier_qno():
    """`JDK 1.8.0` / `MySQL 8.0.13` 是版本号；`4.1.6` 在纯编号语境仍是题号。"""
    assert chunker._is_version_number("JDK 1.8.0 里 newFixedThreadPool", 4)
    assert chunker._is_version_number("MySQL 8.0.13 版本引入了索引跳跃扫描", 6)
    assert chunker._is_version_number("版本 1.2.3 说明", 3)
    assert not chunker._is_version_number("第 4.1.6 题 说说 synchronized", 2)
    # "server" 里也含 "ver"，不能被当成版本词
    assert not chunker._is_version_number("server 192.168.0.12 weight=2", 7)


def test_hier_glued_bodies_keeps_version_and_strips_leading_qno():
    got = chunker._hier_glued_bodies(
        "JDK 1.8.0 里 newFixedThreadPool 有什么坑4.1.6 说说 synchronized")
    assert got == ["JDK 1.8.0 里 newFixedThreadPool 有什么坑", "说说 synchronized"]
    got2 = chunker._hier_glued_bodies("4.1.5 说说 volatile 的作用4.1.6 说说 synchronized")
    assert got2 == ["说说 volatile 的作用", "说说 synchronized"]


def test_inline_hier_split_skips_version_number():
    """S4 预拆分：版本号不产生拆分点；非版本语境的行内层级号照旧拆。"""
    lines, _ = chunker._split_inline_hierarchical_lines("MySQL 8.0.13 版本引入了索引跳跃扫描\n")
    assert len(lines) == 1 and "8.0.13" in lines[0]
    lines2, _ = chunker._split_inline_hierarchical_lines("见 11.3.1 什么是复制？\n")
    assert len(lines2) == 2 and lines2[1].startswith("11.3.1")


def test_match_question_keeps_version_prefix():
    """`## JDK 1.8.0 里 …` 的版本号不再让题干前缀被当"引用残渣"丢掉。"""
    qid, body, style = chunker._match_question("## JDK 1.8.0 里 newFixedThreadPool 有什么坑")
    assert qid is None and style == "标题"
    assert body == "JDK 1.8.0 里 newFixedThreadPool 有什么坑"
    # 原用法（网页把"参考：URL"和下一节题拼一行）不受影响
    qid2, body2, _ = chunker._match_question("参考：https://x.com/a 11.3.0 如何查看慢查询日志")
    assert qid2 is None and body2 == "如何查看慢查询日志"

def test_kb_env_is_sandboxed():
    """conftest 把 KB_BUILD_DIR/KB_DB 指到会话临时目录——漏传 --db 的用例写不到生产台账。

    `test_config_guard` 会 `importlib.reload(config)`（带着 monkeypatch 过的环境），
    模块常量可能被别的用例改过，所以这里按"环境变量 + 重新加载一次"验证，顺带把
    模块恢复成沙箱口径（不挂 `empty_kb_db`：那个夹具会把 BUILD_DIR 改到用例自己的
    tmp_path，测的就不是沙箱本身了）。
    """
    import conftest
    from mianjing_kb.kb import config
    root = conftest.SANDBOX_ROOT
    assert root is not None
    assert os.environ["KB_CORPUS_ROOT"] == str(root / "corpus")
    assert os.environ["KB_BUILD_DIR"] == str(root / "build")
    assert os.environ["KB_DB"] == str(root / "build" / "kb.sqlite")
    assert (root / "build").is_dir()
    fresh = importlib.reload(config)
    assert fresh.BUILD_DIR == root / "build"
    assert fresh.DB_PATH == root / "build" / "kb.sqlite"
