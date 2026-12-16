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


def test_item_bounds_skips_trailing_separator_and_page_footer():
    text = "q1\nanswer here\n\n第12 页共485 页\n\n-----\n\nq2\n"
    lines = text.splitlines()
    start, end = cg.item_bounds(text, lines, (0, text.index("q2")))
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


def test_find_answer_end_requires_text_adjacent_to_question():
    """整段连续匹配：起点必须贴近 q 行，后文重复句不能误锚；页码差异时前缀+尾串兜底。"""
    na = "前缀内容尾部唯一字符串"
    norm_lines = ["问题行", "答案开始", "前缀内容尾部唯一字符串"]
    assert cg._find_answer_end(norm_lines, 1, na) == (3, 3, "ok")
    late = ["问题行"] + [f"无关{i}" for i in range(1, 16)] + ["前缀内容尾部唯一字符串"]
    end, start, why = cg._find_answer_end(late, 1, na)
    assert end is None and start == 17 and why == "late_match"
    assert cg._find_answer_end(norm_lines, 1, "完全不存在") == (None, None, "not_found")
    loose = cg._find_answer_end(["问题", "前缀内容", "第1页", "尾部唯一字符串"], 1,
                                "前缀内容尾部唯一字符串")
    assert loose[0] == 4 and loose[1] == 2 and loose[2] == "ok_loose"
    assert cg._find_answer_end(["问题", "前缀内容", "缺尾部"], 1,
                               "前缀内容尾部唯一字符串") == (None, 2, "tail_not_found")
    # 整段命中在很晚的位置，但题行附近有同内容的页码噪声副本 → 取近邻副本而非 late
    late_with_noisy = ["问题", "前缀内容", "第1页", "尾部唯一字符串"] + \
                      [f"无关{i}" for i in range(1, 15)] + ["前缀内容尾部唯一字符串"]
    end, start, why = cg._find_answer_end(late_with_noisy, 1, na)
    assert (end, start, why) == (4, 2, "ok_loose")


def test_score_legacy_no_pr_and_stale_detection(tmp_path):
    conn, root, _p, _prod, items = _setup(tmp_path)
    try:
        rows = [{"sample_id": f"S{i}", "doc_hash": "dh1", "md_rel": "a.md",
                 "source_kind": "question_bank", "q_text": it["q"], "a_text": it["a"],
                 "q_verdict": "correct", "decision": "accept"}
                for i, it in enumerate(items)]
        mig = cg.migrate_data(conn, root, rows)
        res = cg.score_legacy(mig, conn, root)
        s = res["summary"]
        assert s["docs_scored"] == 1 and s["precision"] is None and s["recall"] is None
        assert s["gold_found_rate"] == 1.0
        assert s["valid_gold_found_rate"] == 1.0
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
        meta = {"status": "ok", "text_sha256": cg._digest_text(prod), "doc_shape": "编号题库",
                "split": "dev", "source_kind": "question_bank",
                "window_start_line": 1, "window_end_line": n_lines}
        # 只标前两题，全窗口穷尽 → 第 3 个预测算 FP
        gold = [{"doc_hash": "dh1", "q_line_start": preds[0]["line_start"],
                 "a_end_line": preds[0]["line_end"]},
                {"doc_hash": "dh1", "q_line_start": preds[1]["line_start"],
                 "a_end_line": preds[1]["line_start"]}]  # 故意错的边界（合法行号，但过短）
        ann = {"docs": {"dh1": meta}, "items": gold}
        res = cg.score_gold(ann, conn, root)
        s = res["summary"]
        assert s["n_gold"] == 2 and s["n_pred"] == len(preds) and s["matched"] == 2
        assert s["precision"] == round(2 / len(preds), 4)
        assert s["recall"] == 1.0
        assert s["boundary_checked"] == 2 and s["boundary_exact"] == 1
        assert s["boundary_accuracy"] == 0.5
        assert s["macro_f1"] is not None
        assert s["by_doc_shape"]["编号题库"]["docs"] == 1
        # 窗口收窄到第一题之前 → 第 3 题及以后预测不计入
        meta2 = dict(meta, window_end_line=preds[0]["line_end"])
        res2 = cg.score_gold({"docs": {"dh1": meta2}, "items": gold[:1]}, conn, root)
        assert res2["summary"]["n_pred"] == 1 and res2["summary"]["precision"] == 1.0
    finally:
        conn.close()


def test_score_gold_rejects_unfrozen_unresolved_and_migration(tmp_path):
    conn, root, _p, prod, items = _setup(tmp_path)
    try:
        preds = cg.predict_lines(prod)
        gold = [{"doc_hash": "dh1", "q_line_start": preds[0]["line_start"],
                 "a_end_line": preds[0]["line_end"]}]
        good_meta = {"status": "ok", "text_sha256": cg._digest_text(prod),
                     "doc_shape": "编号题库", "split": "dev"}
        # 缺 text_sha256 → stale，不静默评分
        res = cg.score_gold({"docs": {"dh1": {**good_meta, "text_sha256": ""}}, "items": gold},
                            conn, root)
        assert res["summary"]["docs_stale"] == 1 and res["summary"]["docs_scored"] == 0
        assert res["per_doc"]["dh1"]["reason"] == "missing_text_sha256"
        # 非 ok 文档跳过
        res2 = cg.score_gold({"docs": {"dh1": {**good_meta, "status": "unresolved"}},
                              "items": gold}, conn, root)
        assert res2["summary"]["docs_scored"] == 0
        assert res2["per_doc"]["dh1"]["status"] == "unresolved"
        # 旧标注迁移产物不能当穷尽标注集
        legacy_like = {"annotation_kind": "legacy_migration", "docs": {"dh1": good_meta},
                       "items": [{**gold[0], "status": "exact_unique"}]}
        import pytest
        with pytest.raises(ValueError):
            cg.score_gold(legacy_like, conn, root)

        # 畸形 gold 标注：重复起点、窗口倒挂、a_end < q_line_start 都拒绝
        bad_dup = {"docs": {"dh1": good_meta},
                   "items": [gold[0], dict(gold[0])]}
        with pytest.raises(ValueError, match="重复"):
            cg.score_gold(bad_dup, conn, root)
        bad_window = {"docs": {"dh1": {**good_meta, "window_start_line": 10,
                                       "window_end_line": 2}}, "items": gold}
        with pytest.raises(ValueError, match="窗口"):
            cg.score_gold(bad_window, conn, root)
        bad_end = {"docs": {"dh1": good_meta},
                   "items": [{"doc_hash": "dh1", "q_line_start": preds[0]["line_start"],
                              "a_end_line": preds[0]["line_start"] - 1}]}
        with pytest.raises(ValueError, match="a_end_line"):
            cg.score_gold(bad_end, conn, root)
        bad_split = {"docs": {"dh1": {**good_meta, "split": ""}}, "items": gold}
        with pytest.raises(ValueError, match="split"):
            cg.score_gold(bad_split, conn, root)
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
    mig = json.loads(out.read_text(encoding="utf-8"))
    assert mig.get("annotation_kind") == "legacy_migration"
    rc2 = cg.main(["--score-legacy", "--set", str(out), "--db", str(db),
                   "--corpus-root", str(tmp_path), "--json"])
    assert rc2 == 0
    # --score 不允许默认读取迁移产物，必须显式 --set
    import pytest
    with pytest.raises(SystemExit) as exc:
        cg.main(["--score", "--db", str(db), "--corpus-root", str(tmp_path)])
    assert exc.value.code == 2
    rc4 = cg.main(["--score", "--set", str(out), "--db", str(db),
                   "--corpus-root", str(tmp_path)])
    assert rc4 == 2
