# -*- coding: utf-8 -*-
"""切题 dev 种子文档画像（chunk_seed）：哈希冻结、结构特征与形态候选。"""
import json
import sqlite3


from mianjing_kb import chunk_gold, chunk_seed, extract


def test_guess_doc_shape_rules():
    base = {"n_nonempty": 500, "n_pred": 50, "n_heading_questions": 0,
            "n_numbered_questions": 0, "n_question_marks": 20, "n_narrative_hits": 0}
    assert chunk_seed.guess_doc_shape(base, "exam", "真题")[0] == "笔试卷"
    assert chunk_seed.guess_doc_shape(base, "", "面经")[0] == "面经清单"
    assert chunk_seed.guess_doc_shape({**base, "n_heading_questions": 20})[0] == "标题问答"
    assert chunk_seed.guess_doc_shape({**base, "n_numbered_questions": 20})[0] == "编号题库"
    assert chunk_seed.guess_doc_shape(base)[0] == "编号题库"  # 问号密度 0.04 且 ≥5 个
    assert chunk_seed.guess_doc_shape(
        {"n_nonempty": 1000, "n_pred": 5, "n_question_marks": 10,
         "n_heading_questions": 0, "n_numbered_questions": 0})[0] == "教程叙述"


def test_guess_doc_shape_ignores_prediction_count():
    base = {"n_nonempty": 500, "n_heading_questions": 0, "n_numbered_questions": 10,
            "n_question_marks": 30, "n_narrative_hits": 0}
    assert (chunk_seed.guess_doc_shape({**base, "n_pred": 0})
            == chunk_seed.guess_doc_shape({**base, "n_pred": 999}))


def test_profile_seed_docs_hashes_and_unresolved(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    md = ("# 题库\n\n## 1. 什么是 JVM？\nJVM 是 Java 虚拟机，这段答案足够长以通过切题门槛检查。\n\n"
          "## 2. Redis 为什么快？\n纯内存操作、单线程模型配合 IO 多路复用，这段答案也足够长。\n")
    (md_dir / "a.md").write_text(md, encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '真题', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    conn.close()
    conn = chunk_gold._ro_conn(db)
    try:
        prod = extract.text_of(md_dir / "a.md")
        data = chunk_seed.profile_seed_docs(conn, tmp_path, ["dh1", "missing"],
                                            legacy_by_doc={"dh1": {"source_kind": "exam"}},
                                            regress_hashes={"dh1"})
        assert data["summary"]["docs_total"] == 2
        assert data["summary"]["docs_ok"] == 1
        assert data["summary"]["docs_unresolved"] == 1
        d = data["docs"]["dh1"]
        assert d["status"] == "ok" and d["doc_shape_guess"] == "笔试卷"
        assert d["text_sha256"] == chunk_gold._digest_text(prod)
        assert d["features"]["n_pred"] >= 1
        assert data["docs"]["missing"]["status"] == "unresolved"
        assert data["docs"]["dh1"]["seed_sources"] == ["chunk_regress", "legacy_gold"]
    finally:
        conn.close()


def test_cli_chunk_seed_writes_manifest(tmp_path):
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    (md_dir / "a.md").write_text("# 标题\n\n## 1. 问题一？\n答案内容足够长以便切题器识别为一道题。\n",
                                encoding="utf-8")
    db = tmp_path / "kb.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE source_documents (doc_hash TEXT, category TEXT, collection TEXT)")
    conn.execute("CREATE TABLE document_products (doc_hash TEXT, md_rel TEXT)")
    conn.execute("INSERT INTO source_documents VALUES ('dh1', '题库', 'c')")
    conn.execute("INSERT INTO document_products VALUES ('dh1', 'a.md')")
    conn.commit()
    conn.close()
    reg = tmp_path / "docs.txt"
    reg.write_text("# comment\ndh1\n", encoding="utf-8")
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([{"doc_hash": "dh1", "q_text": "x", "a_text": ""}],
                                 ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "seed.json"
    rc = chunk_seed.main(["--legacy", str(legacy), "--regress-docs", str(reg),
                          "--db", str(db), "--corpus-root", str(tmp_path),
                          "--out", str(out), "--json"])
    assert rc == 0 and out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["summary"]["docs_total"] == 1 and data["docs"]["dh1"]["status"] == "ok"
