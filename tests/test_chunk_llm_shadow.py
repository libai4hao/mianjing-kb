# -*- coding: utf-8 -*-
"""LLM 只返回题目起始行号：prompt/校验/影子对比。"""
import json
import sqlite3

import pytest

from mianjing_kb import chunk_llm_shadow


def test_parse_starts_window_and_types():
    starts, invalid = chunk_llm_shadow.parse_starts(
        {"starts": [3, 3, "5", True, 2, 99]}, ws=2, we=10)
    assert starts == [2, 3]
    assert {x["reason"] for x in invalid} == {"not_int", "out_of_window"}
    try:
        chunk_llm_shadow.parse_starts({"bad": []}, 1, 10)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_compare_starts_metrics():
    r = chunk_llm_shadow.compare_starts([2, 5, 9], [5, 9, 12])
    assert r["matched"] == [5, 9]
    assert r["rule_only"] == [2] and r["llm_only"] == [12]
    assert r["jaccard"] == 0.5
    empty = chunk_llm_shadow.compare_starts([], [])
    assert empty["jaccard"] == 1.0


def test_run_shadow_rejects_non_positive_window(tmp_path):
    conn = sqlite3.connect(tmp_path / "empty.sqlite")
    try:
        for bad in (0, -1):
            with pytest.raises(ValueError, match="window_lines"):
                chunk_llm_shadow.run_shadow(conn, tmp_path, [], lambda s, u: None,
                                            window_lines=bad)
    finally:
        conn.close()
    # 合法窗口下空集比较仍沿用 jaccard=1.0，不与非法窗口混淆。
    assert chunk_llm_shadow.compare_starts([], [])["jaccard"] == 1.0


def test_cli_rejects_non_positive_window():
    with pytest.raises(SystemExit) as ex:
        chunk_llm_shadow.main(["--window-lines", "0"])
    assert ex.value.code == 2
    with pytest.raises(SystemExit) as ex:
        chunk_llm_shadow.main(["--window-lines", "-5"])
    assert ex.value.code == 2


def test_run_shadow_marks_empty_text_without_llm_call(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    (md_dir / "e.md").write_text("", encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('e1', '教程', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('e1', 'e.md')")
    conn.commit()
    conn.close()
    from mianjing_kb.kb import db as kbdb
    conn = sqlite3.connect(kbdb.ro_uri(db), uri=True)
    called = []
    try:
        data = chunk_llm_shadow.run_shadow(
            conn, tmp_path, [{"doc_hash": "e1", "doc_shape_guess": "教程叙述"}],
            lambda s, u: called.append(1), window_lines=120)
    finally:
        conn.close()
    d = data["docs"]["e1"]
    assert d["status"] == "empty_text"
    assert data["summary"]["docs_ok"] == 0 and data["summary"]["docs_empty"] == 1
    assert called == []


def test_run_shadow_only_uses_line_numbers(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    md = ("# 题库\n\n## 1. 什么是 JVM？\nJVM 是 Java 虚拟机，这段答案足够长以通过切题门槛检查。\n\n"
          "## 2. Redis 为什么快？\n纯内存操作、单线程模型配合 IO 多路复用，这段答案也足够长。\n")
    (md_dir / "a.md").write_text(md, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    conn.close()
    from mianjing_kb.kb import db as kbdb
    conn = sqlite3.connect(kbdb.ro_uri(db), uri=True)
    seen = {}

    def fake_ask(system, user):
        seen["user"] = user
        assert "只返回严格 JSON" in system
        assert "1 | " in user
        # LLM 只返回行号；越界项被丢弃
        return {"starts": [3, 999]}

    try:
        data = chunk_llm_shadow.run_shadow(
            conn, tmp_path, [{"doc_hash": "dh1", "doc_shape_guess": "标题问答"}],
            fake_ask, window_lines=120)
    finally:
        conn.close()
    d = data["docs"]["dh1"]
    assert d["status"] == "ok" and d["window_start_line"] == 1
    assert 3 in d["llm_starts"]
    assert all(item["reason"] == "out_of_window" for item in d["invalid_start_items"])
    assert d["matched_count"] == 1
    assert data["summary"]["docs_ok"] == 1
    assert "JVM 是 Java" not in json.dumps(data, ensure_ascii=False)
