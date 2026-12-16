# -*- coding: utf-8 -*-
"""切题金标（docs/40 v2）：旧标注行号重锚、legacy/gold 两口径评分。"""
import json
import sqlite3


from mianjing_kb import chunk_gold as cg
from mianjing_kb import chunker, extract

MD = """# 面经题库

## 1. 什么是 JVM 类加载？
类加载分为加载、验证、准备、解析、初始化五步。每一步都会做不同的事情，这段答案足够长，确保管线文本超过最小字符门槛而不会被判为空内容。

## 2. Redis 为什么快？
纯内存操作、单线程模型配合 IO 多路复用，并且避免了多线程上下文切换与锁竞争带来的开销，这段答案同样足够长。

## 3. TCP 三次握手是什么？
客户端发送 SYN，服务端回复 SYN+ACK，客户端再回 ACK，连接建立完成。这段答案同样写得足够长以通过门槛检查。
"""


def _make_doc(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    p = md_dir / "a.md"
    p.write_text(MD, encoding="utf-8")
    return p


def _make_db(tmp_path, rows):
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.executemany("INSERT INTO document_products VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    return db


def _setup(tmp_path):
    p = _make_doc(tmp_path)
    db = _make_db(tmp_path, [("dh1", "a.md"), ("dh_missing", "nope.md")])
    conn = cg._ro_conn(db)
    prod = extract.text_of(p)
    items = chunker.chunk_v2(prod)["items"]
    assert len(items) >= 2, "夹具文本应能切出题"
    return conn, tmp_path, p, prod, items


def test_item_bounds_strips_trailing_blank_lines():
    text = "q1\nanswer\n\nq2\n\n"
    lines = text.splitlines()
    # span 覆盖 "q1\nanswer\n\n"（含尾部空行）
    start, end = cg.item_bounds(text, lines, (0, len("q1\nanswer\n\n")))
    assert (start, end) == (1, 2)


def test_line_of_and_digest_format():
    assert cg.line_of("a\nb\nc", 0) == 1
    assert cg.line_of("a\nb\nc", 4) == 3
    d = cg._digest_text("abc")
    assert len(d.split("_")) == 16


def test_migrate_exact_unique_and_boundary(tmp_path):
    conn, _root, _p, _prod, items = _setup(tmp_path)
    try:
        rows = []
        for i, it in enumerate(items):
            rows.append({"sample_id": f"S{i}", "doc_hash": "dh1", "md_rel": "a.md",
                         "source_kind": "question_bank", "q_text": it["q"], "a_text": it["a"],
                         "q_verdict": "correct", "a_verdict": "correct", "quality": "good",
                         "decision": "accept"})
        rows.append({"sample_id": "S99", "doc_hash": "dh1", "md_rel": "a.md",
                     "source_kind": "question_bank", "q_text": "不存在的题目内容 xyzxyz",
                     "a_text": "", "q_verdict": "wrong", "a_verdict": "missing",
                     "quality": "bad", "decision": "exclude"})
        rows.append({"sample_id": "S98", "doc_hash": "dh_missing", "md_rel": "nope.md",
                     "source_kind": "exam", "q_text": "任意", "a_text": ""})
        out = cg.migrate_data(conn, tmp_path, rows)
        assert out["schema"] == 2 and out["coordinate"] == "text_of"
        assert out["docs"]["dh_missing"]["status"] == "unresolved"
        ok_items = [r for r in out["items"] if r["doc_hash"] == "dh1" and r["status"] == "exact_unique"]
        assert len(ok_items) == len(items)
        assert all(r["q_line_start"] >= 1 and r["a_end_line"] >= r["q_line_start"] for r in ok_items)
        manual = next(r for r in out["items"] if r["sample_id"] == "S99")
        assert manual["status"] == "manual" and manual["a_status"] is None
        retired = next(r for r in out["items"] if r["sample_id"] == "S98")
        assert retired["status"] == "retired"
        assert set(out["docs"]["dh1"]) >= {"md_sha256", "text_sha256", "extractor_version"}
    finally:
        conn.close()


def test_anchor_in_lines_ambiguous_and_unique():
    norm = ["什么是 jvm", "什么是 redis", "其他内容"]
    assert cg._anchor_in_lines(norm, "什么是 jvm") == [1]
    assert cg._anchor_in_lines(["重复题干内容", "重复题干内容"], "重复题干内容") == [1, 2]
    assert cg._anchor_in_lines(norm, "完全不存在") == []


def test_answer_end_rejects_late_repeat(tmp_path):
    """尾串在后文重复出现时，靠长度预算/前缀约束不应误锚到后文。"""
    conn, _root, _p, _prod, items = _setup(tmp_path)
    try:
        pref = "前缀内容" * 3          # 12 字前缀锚点
        tail = "TAILANCHOR12"          # 12 字尾锚点
        old_a = pref + tail
        norm_lines = [pref, "x" * 200, tail]
        # 尾串在最后一行，但片段长度远超旧答案预算 → 拒绝，不误锚到后文
        got, status = cg._answer_end_from_text(norm_lines, 1, old_a)
        assert got is None and status == "tail_prefix_mismatch"
    finally:
        conn.close()


def test_score_legacy_no_pr_and_stale_detection(tmp_path):
    conn, root, _p, _prod, items = _setup(tmp_path)
    try:
        rows = [{"sample_id": f"S{i}", "doc_hash": "dh1", "md_rel": "a.md",
                 "source_kind": "question_bank", "q_text": it["q"], "a_text": it["a"]}
                for i, it in enumerate(items)]
        mig = cg.migrate_data(conn, root, rows)
        res = cg.score_legacy(mig, conn, root)
        s = res["summary"]
        assert s["docs_scored"] == 1 and s["precision"] is None and s["recall"] is None
        assert s["gold_found_rate"] == 1.0
        assert s["boundary_checked"] >= 1 and s["boundary_accuracy"] == 1.0
        # text_sha256 变化 → stale，不静默用旧标打分
        mig["docs"]["dh1"]["text_sha256"] = "bad_hash"
        res2 = cg.score_legacy(mig, conn, root)
        assert res2["summary"]["docs_stale"] == 1 and res2["summary"]["docs_scored"] == 0
        assert res2["per_doc"]["dh1"]["status"] == "stale"
    finally:
        conn.close()


def test_score_gold_window_pr_boundary_and_shape(tmp_path):
    conn, root, _p, prod, items = _setup(tmp_path)
    try:
        preds = cg.predict_lines(prod)
        assert len(preds) >= 2
        n_lines = len(prod.splitlines())
        meta = {"text_sha256": cg._digest_text(prod), "doc_shape": "编号题库", "split": "dev",
                "source_kind": "question_bank", "window_start_line": 1, "window_end_line": n_lines}
        # 只标前两题，全窗口穷尽 → 第 3 个预测算 FP
        gold = [{"doc_hash": "dh1", "q_line_start": preds[0]["line_start"],
                 "a_end_line": preds[0]["line_end"]},
                {"doc_hash": "dh1", "q_line_start": preds[1]["line_start"],
                 "a_end_line": 1}]  # 故意错的边界
        ann = {"docs": {"dh1": meta}, "items": gold}
        res = cg.score_gold(ann, conn, root)
        s = res["summary"]
        assert s["n_gold"] == 2 and s["n_pred"] == len(preds) and s["matched"] == 2
        assert s["precision"] == round(2 / len(preds), 4)
        assert s["recall"] == 1.0
        assert s["boundary_checked"] == 2 and s["boundary_exact"] == 1
        assert s["boundary_accuracy"] == 0.5
        assert s["by_doc_shape"]["编号题库"]["docs"] == 1
        # 窗口收窄到第一题之前 → 第 3 题及以后预测不计入
        meta2 = dict(meta, window_end_line=preds[0]["line_end"])
        res2 = cg.score_gold({"docs": {"dh1": meta2}, "items": gold[:1]}, conn, root)
        assert res2["summary"]["n_pred"] == 1 and res2["summary"]["precision"] == 1.0
    finally:
        conn.close()


def test_cli_migrate_and_score_legacy(tmp_path):
    conn, root, _p, prod, items = _setup(tmp_path)
    conn.close()
    legacy = tmp_path / "legacy.json"
    rows = [{"sample_id": f"S{i}", "doc_hash": "dh1", "md_rel": "a.md",
             "source_kind": "question_bank", "q_text": it["q"], "a_text": it["a"]}
            for i, it in enumerate(items)]
    legacy.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "mig.json"
    db = tmp_path / "kb.sqlite"
    rc = cg.main(["--migrate", "--legacy", str(legacy), "--out", str(out),
                  "--db", str(db), "--corpus-root", str(tmp_path)])
    assert rc == 0 and out.exists()
    rc2 = cg.main(["--score-legacy", "--set", str(out), "--db", str(db),
                   "--corpus-root", str(tmp_path), "--json"])
    assert rc2 == 0
