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


def test_diagnostic_flags_are_independent_not_one_hot():
    # F3：label_as_question 主类下 weak 独立信号同时成立（旧 one-hot flags 会漏掉）。
    f = chunk_errors.diagnostic_flags("答案", "这里是一段足够长的答案正文。")
    assert f["q_label"] is True and f["weak"] is True

    # ghost_answer 主类下 weak 也独立成立。
    f = chunk_errors.diagnostic_flags("随便一段陈述句，而且很长很长", "运行时常量池\n直接内存")
    assert f["a_ghost"] is True and f["weak"] is True

    # 无问号长陈述：只应命中 weak。
    f = chunk_errors.diagnostic_flags("随便一段没有问号的陈述句子，而且很长很长", "答案正文。")
    assert f["weak"] is True
    assert not any(f[k] for k in ("q_multi", "q_tail", "q_tail_label",
                                  "q_label", "q_narr", "a_bleed", "a_ghost"))

    # 多问但首问后不足 10 字：q_multi 成立、q_tail 不成立。
    f = chunk_errors.diagnostic_flags("什么是 A？为什么 B？", "正文")
    assert f["q_multi"] is True and f["q_tail"] is False
    # a_bleed 与主类一致：答案区吞下一题。
    f = chunk_errors.diagnostic_flags("什么是 Redis？", "答案正文。\n10、下一题是什么？\n")
    assert f["a_bleed"] is True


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


def _setup_doc(tmp_path):
    """写一篇可切题的 md + 最小台账，返回 (db_path, md_path)。"""
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    md = ("# 题库\n\n## 1. 什么是 JVM？\nJVM 是 Java 虚拟机，这段答案足够长以通过切题门槛检查。\n\n"
          "## 2. Redis 为什么快？为什么单线程还快？\n纯内存操作、单线程模型配合 IO 多路复用，这段答案也足够长。\n")
    md_path = md_dir / "a.md"
    md_path.write_text(md, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    conn.close()
    return db, md_path


def test_collect_candidates_requires_frozen_text(tmp_path):
    from mianjing_kb import chunk_gold, extract

    db, md_path = _setup_doc(tmp_path)
    frozen_hash = chunk_gold._digest_text(extract.text_of(md_path))
    conn = sqlite3.connect(db)
    try:
        ok_manifest = {"docs": {"dh1": {"status": "ok", "text_sha256": frozen_hash,
                                        "doc_shape_guess": "标题问答"}}}
        cands, stats = chunk_errors.collect_candidates(conn, tmp_path, ok_manifest)
        assert cands and stats["docs_frozen"] == 1
        assert stats["docs_stale"] == 0 and stats["docs_unfrozen"] == 0
        assert stats["docs"]["dh1"]["frozen"] is True
        # 同一冻结文本重复采集，候选顺序与内容保持确定。
        cands2, _stats2 = chunk_errors.collect_candidates(conn, tmp_path, ok_manifest)
        assert [r["q_sha256"] for r in cands] == [r["q_sha256"] for r in cands2]

        # 文本已变（哈希不符）→ stale，默认不进入抽样池。
        stale_manifest = {"docs": {"dh1": {"status": "ok", "text_sha256": "0" * 16,
                                           "doc_shape_guess": "标题问答"}}}
        cands, stats = chunk_errors.collect_candidates(conn, tmp_path, stale_manifest)
        assert cands == [] and stats["docs_stale"] == 1
        assert stats["docs"]["dh1"]["state"] == "stale"

        # 显式允许当前文本时才采样，并保留 stale 标记。
        cands, stats = chunk_errors.collect_candidates(
            conn, tmp_path, stale_manifest, allow_current_text=True)
        assert cands and stats["docs_stale"] == 1
        assert stats["docs"]["dh1"]["frozen"] is False

        # 缺 text_sha256 记 unfrozen，同样默认不采样。
        unfrozen = {"docs": {"dh1": {"status": "ok"}}}
        cands, stats = chunk_errors.collect_candidates(conn, tmp_path, unfrozen)
        assert cands == [] and stats["docs_unfrozen"] == 1
    finally:
        conn.close()


def test_cli_outputs_no_text(tmp_path):
    db, md_path = _setup_doc(tmp_path)
    from mianjing_kb import chunk_gold, extract
    manifest = tmp_path / "dev.json"
    manifest.write_text(json.dumps({"docs": {"dh1": {
        "status": "ok", "doc_shape_guess": "标题问答",
        "text_sha256": chunk_gold._digest_text(extract.text_of(md_path))}}}),
        encoding="utf-8")
    out = tmp_path / "out.json"
    detail = tmp_path / "detail.json"
    rc = chunk_errors.main(["--db", str(db), "--corpus-root", str(tmp_path),
                            "--manifest", str(manifest), "--out", str(out),
                            "--detail", str(detail), "--sample-size", "10", "--json"])
    assert rc == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["summary"]["sample_size"] <= 10
    assert saved["frozen_text"] is True
    assert saved["docs_stale"] == 0 and saved["docs_unfrozen"] == 0
    assert saved["docs_text_sha256"]["dh1"]["frozen"] is True
    assert "Redis 为什么快" not in json.dumps(saved, ensure_ascii=False)
    assert detail.exists()
