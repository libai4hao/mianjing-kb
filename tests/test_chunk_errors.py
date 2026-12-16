# -*- coding: utf-8 -*-
"""错误抽样归类：优先级、固定种子、输出不含原文。"""
import json
import sqlite3

from mianjing_kb import chunk_errors


def test_classify_priority_and_weak():
    assert chunk_errors.classify_item(
        {"q": "什么是 Redis？", "a": "答案正文。\n10、下一题是什么？\n"}) == "answer_bleed"
    assert chunk_errors.classify_item(
        {"q": "什么是 Redis？", "a": "Redis 是内存数据库。"}) is None
    assert chunk_errors.classify_item(
        {"q": "什么是 A？为什么 B？", "a": "A 和 B 都是常见的内存数据库概念。"}) == "multi_question_merged"
    assert chunk_errors.classify_item(
        {"q": "答案", "a": "这里是一段足够长的答案正文。"}) == "label_as_question"
    assert chunk_errors.classify_item(
        {"q": "然后面试官问了我 Redis 怎么用？", "a": "答：这里是一段足够长的答案正文。"}) == "narrative_as_question"
    assert chunk_errors.classify_item(
        {"q": "随便一段没有问号的陈述句子，而且很长很长", "a": "这里是一段足够长的答案正文。"}) == "weak_or_fragment_question"


def test_item_flags_reflect_classification():
    f = chunk_errors.item_flags("随便一段陈述句", "答案正文。", "weak_or_fragment_question")
    assert f["weak"] is True and f["a_bleed"] is False
    f = chunk_errors.item_flags("什么是 Redis？", "答案正文。\n10、下一题是什么？\n", "answer_bleed")
    assert f["a_bleed"] is True and f["weak"] is False
    f = chunk_errors.item_flags("什么是 A？为什么 B？", "正文", "multi_question_merged")
    assert f["q_multi"] is True


def test_sample_deterministic_and_order():
    cands = [{"doc_hash": f"d{i % 3}", "line_start": i + 1, "item_index": 0,
              "q_sha256": f"{i:016d}", "category": "weak_or_fragment_question",
              "doc_shape_guess": "标题问答"}
             for i in range(30)]
    a, sa = chunk_errors.sample_and_summarize(cands, sample_size=10, seed=5)
    b, sb = chunk_errors.sample_and_summarize(cands, sample_size=10, seed=5)
    assert [r["q_sha256"] for r in a] == [r["q_sha256"] for r in b]
    assert sa["sample_size"] == 10 and sa["pool_total"] == 30
    assert [r["sample_no"] for r in a] == list(range(1, 11))


def test_cli_outputs_no_text(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    md = ("# 题库\n\n## 1. 什么是 JVM？\nJVM 是 Java 虚拟机，这段答案足够长以通过切题门槛检查。\n\n"
          "## 2. Redis 为什么快？为什么单线程还快？\n纯内存操作、单线程模型配合 IO 多路复用，这段答案也足够长。\n")
    (md_dir / "a.md").write_text(md, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    conn.close()
    manifest = tmp_path / "dev.json"
    manifest.write_text(json.dumps({"docs": {"dh1": {"status": "ok",
                                                      "doc_shape_guess": "标题问答"}}}),
                        encoding="utf-8")
    out = tmp_path / "out.json"
    detail = tmp_path / "detail.json"
    rc = chunk_errors.main(["--db", str(db), "--corpus-root", str(tmp_path),
                            "--manifest", str(manifest), "--out", str(out),
                            "--detail", str(detail), "--sample-size", "10", "--json"])
    assert rc == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["summary"]["sample_size"] <= 10
    assert "Redis 为什么快" not in json.dumps(saved, ensure_ascii=False)
    assert detail.exists()
