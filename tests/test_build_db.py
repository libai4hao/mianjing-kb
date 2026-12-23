# -*- coding: utf-8 -*-
"""P2-④ build_db 测试：stem 剥壳 + 查询路由（LIKE 兜底 / FTS trigram）+ 镜像题 topic 继承链。"""
import hashlib
import sqlite3

import pytest
from mianjing_kb.build_db import _base_stem, demo_query  # noqa: E402


def test_base_stem():
    assert _base_stem("面试题") == "面试题"
    assert _base_stem("面试题_a1b2c3d4") == "面试题"
    assert _base_stem("面试题__a1b2c3d4") == "面试题"    # backfill 双下划线口径（审核修复：先判两位）
    assert _base_stem("ab_cdef123") == "ab_cdef123"          # 后缀不足 8 位十六进制
    assert _base_stem("面试题_12345678") == "面试题"           # 纯数字 8 位也在 hex 空间，会被剥掉（可接受）
    assert _base_stem("ab") == "ab"
    assert _base_stem("ab__cdef1234") == "ab"


@pytest.fixture()
def mini_db(tmp_path):
    """手工建最小检索库：2 题 + FTS，验证两条查询路径。"""
    p = tmp_path / "mini.db"
    con = sqlite3.connect(str(p))
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO documents VALUES('h1', 'Java面试题.pdf');
INSERT INTO questions VALUES(1, 'h1', 'HashMap的扩容机制是什么？', '扩容发生在put时…', '八股', 'Java基础', '题库');
INSERT INTO questions VALUES(2, 'h1', 'Tomcat缺省端口是多少？', '缺省端口是8080。', '八股', '中间件', '题库');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(1, 'HashMap的扩容机制是什么？', '扩容发生在put时…');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(2, 'Tomcat缺省端口是多少？', '缺省端口是8080。');
""")
    con.commit()
    con.close()
    return p


def test_query_like_fallback_2char(mini_db):
    hits = demo_query(mini_db, "端口", 5)
    assert len(hits) == 1
    assert hits[0]["q_text"].startswith("Tomcat")
    assert hits[0]["file_name"] == "Java面试题.pdf"


def test_query_fts_trigram(mini_db):
    hits = demo_query(mini_db, "HashMap", 5)
    assert len(hits) == 1 and "扩容" in hits[0]["q_text"]
    assert demo_query(mini_db, "不存在的词", 5) == []


def test_build_drops_stale_vec_table(tmp_path, monkeypatch):
    """直跑 build_db 时旧 vec_questions 必须清掉——否则旧向量按 qid 贴到重建后的题上，
    新题永远没有向量、检索静默少召回（2026-11-19 审核修复）。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)      # 不存在 → 0 个 md 镜像

    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) "
        "VALUES ('h1', ?, '甲.pdf', '.pdf', 1, 'x/甲.pdf', '02', 'classified', 't', 'now', 'now')",
        ("h1" + "0" * 48,))
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, 'h1', 1, '什么是JVM？', '答案', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')")
    kb.commit()
    kb.close()

    out_db = build / "面经库.db"
    con = sqlite3.connect(str(out_db))
    con.execute("CREATE TABLE vec_questions(qid INTEGER PRIMARY KEY, embedding BLOB)")
    con.execute("INSERT INTO vec_questions VALUES (1, x'00')")
    con.commit()
    con.close()

    bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "vec_questions" not in tables
    assert "questions" in tables and "doc_contents" in tables


def test_build_slims_doc_contents_and_uses_external_content_fts(tmp_path, monkeypatch):
    """P2-1：doc_contents.content 写空串（正文不落检索库）；questions_fts 改 external content。

    external content 下 `SELECT rowid FROM questions_fts` 读的是 questions 本身，G4 改查
    `questions_fts_docsize`；索引由直接写入建立，建库末尾跑 FTS5 integrity-check。
    """
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb

    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_dir = corpus / "20-题库MD" / "题库" / "JVM"
    build.mkdir(parents=True)
    md_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)

    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) "
        "VALUES ('h1', ?, '甲.pdf', '.pdf', 1, 'x/甲.pdf', '题库/JVM', 'classified', 't', 'now', 'now')",
        ("h1" + "0" * 48,))
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, 'h1', 1, '什么是JVM？', 'JVM 是 Java 虚拟机。', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')")
    kb.commit()
    kb.close()
    (md_dir / "甲.md").write_text("# 甲\n\n正文不落检索库。", encoding="utf-8")

    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    try:
        fts_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE name='questions_fts'").fetchone()[0]
        assert "content='questions'" in fts_sql and "content_rowid='qid'" in fts_sql
        assert con.execute("SELECT content FROM doc_contents").fetchone()[0] == ""
        assert {r[0] for r in con.execute("SELECT id FROM questions_fts_docsize")} == {1}
        assert con.execute("SELECT q_text FROM questions_fts WHERE rowid=1").fetchone()[0] == "什么是JVM？"
    finally:
        con.close()
    assert demo_query(out_db, "JVM", 5)[0]["qid"] == 1
    assert demo_query(out_db, "虚拟机", 5)[0]["qid"] == 1          # 外部内容表按 questions 原文命中


def test_question_tags_and_label_columns_sink(tmp_path, monkeypatch):
    """T22：difficulty/tags/position/quality 必须进检索库，tags 另建规范化索引。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)

    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) "
        "VALUES ('h1', ?, '甲.pdf', '.pdf', 1, 'x/甲.pdf', '02', 'classified', 't', 'now', 'now')",
        ("h1" + "0" * 48,))
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at, difficulty, tags, position, quality) "
        "VALUES (1, 'h1', 1, '什么是JVM？', '答案', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now', "
        "3, '[\"类加载\",\"JVM GC\"]', '[\"后端\"]', '[\"重复\"]')")
    kb.commit()
    kb.close()

    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    row = con.execute("SELECT difficulty, tags_json, position, quality FROM questions WHERE qid=1").fetchone()
    tags = con.execute("SELECT tag, tag_norm FROM question_tags WHERE qid=1 ORDER BY tag_norm").fetchall()
    con.close()
    assert row == (3, '["类加载", "JVM GC"]', '["后端"]', '["重复"]')
    assert tags == [("JVM GC", "jvm gc"), ("类加载", "类加载")]


def test_build_publishes_only_ingested_questions_and_valid_orphan_md(tmp_path, monkeypatch):
    """REJECTED/SUPERSEDED 旧题不得泄漏；合法 md-mirror 孤儿仍保留。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb, mdmap

    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_root = corpus / "20-题库MD" / "题库"
    src_root = corpus / "sources"
    for p in (build, md_root, src_root):
        p.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")

    kb = kbdb.connect(build / "kb.sqlite")
    sources = [
        ("a" * 16, "active.pdf", "classified"),
        ("b" * 16, "rejected.pdf", "rejected"),
        ("c" * 16, "superseded.pdf", "superseded"),
    ]
    for h, name, state in sources:
        source = src_root / name
        source.write_bytes(b"source")
        kb.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
            "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, h + "0" * 48, name, ".pdf", 6, str(source), "sources", state,
             "t", "now", "now", state))

    (md_root / "active.md").write_text("active content", encoding="utf-8")
    (md_root / "rejected.md").write_text("rejected content", encoding="utf-8")
    (md_root / "superseded.md").write_text("superseded content", encoding="utf-8")
    orphan_rel = "题库/independent-orphan.md"
    orphan_path = corpus / "20-题库MD" / orphan_rel
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_text("orphan content", encoding="utf-8")
    orphan_hash = mdmap.mirror_hash(orphan_rel)

    for qid, doc_hash, q_text in (
        (1, "a" * 16, "active question"),
        (2, "b" * 16, "rejected stale question"),
        (3, "c" * 16, "superseded stale question"),
        (4, orphan_hash, "valid orphan question"),
    ):
        kb.execute(
            "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, "
            "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at, q_key) "
            "VALUES (?,?,1,?,'answer','八股','high',?,'hash',0,0,1,'now',?)",
            (qid, doc_hash, q_text, q_text, f"{doc_hash}:hash"))
    kb.commit()
    kb.close()

    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)
    out = sqlite3.connect(str(out_db))
    rows = out.execute("SELECT qid, q_text FROM questions ORDER BY qid").fetchall()
    out.close()
    assert rows == [(1, "active question"), (4, "valid orphan question")]


def test_mirror_topic_inheritance(tmp_path, monkeypatch):
    """G3/K12 修复：镜像题（无台账行）topic 落空串 → 继承链 源文档 topic → md_rel 目录段。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_dir = corpus / "20-题库MD" / "题库" / "JVM"
    build.mkdir(parents=True)
    md_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)

    mirror_rel = "题库/JVM/甲.md"
    mirror_h = hashlib.sha256(("md-mirror:" + mirror_rel).encode()).hexdigest()[:16]
    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, topic, category) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("h1", "h1" + "0" * 48, "甲.pdf", ".pdf", 1, "x/甲.pdf", "02", "classified", "t",
         "now", "now", "JVM", "题库"))
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, 'h1', 1, '什么是JVM？', '', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')")
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(2, ?, 1, '什么是类加载？', '', '八股', 'high', '什么是类加载', 'y', 0, 0, 1, 'now')",
        (mirror_h,))
    kb.commit()
    kb.close()
    (md_dir / "甲.md").write_text("# 甲\n\n什么是JVM？", encoding="utf-8")

    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    rows = {r[0]: (r[1], r[2]) for r in con.execute("SELECT qid, topic, category FROM questions")}
    con.close()
    assert rows[1] == ("JVM", "题库")      # 源题：走台账 topic（不变）
    assert rows[2] == ("JVM", "题库")      # 镜像题：无台账行 → md_rel 目录段继承，不再空串


def test_two_segment_path_topic_guess_empty(tmp_path, monkeypatch):
    """F10：两段 md 路径（<category>/<stem>.md）没有 topic 段——不得把 category 误当 topic。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_dir = corpus / "20-题库MD" / "JVM"        # rel 只有两段：JVM/甲.md
    build.mkdir(parents=True)
    md_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)

    mirror_rel = "JVM/甲.md"
    mirror_h = hashlib.sha256(("md-mirror:" + mirror_rel).encode()).hexdigest()[:16]
    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, ?, 1, '什么是JVM？', '', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')",
        (mirror_h,))
    kb.commit()
    kb.close()
    (md_dir / "甲.md").write_text("# 甲\n\n什么是JVM？", encoding="utf-8")

    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    topic, category = con.execute("SELECT topic, category FROM questions WHERE qid=1").fetchone()
    con.close()
    assert topic == ""            # 两段路径无 topic 段，不再误取 parts[-2]==category
    assert category == "JVM"      # category 仍取 parts[0]，不受影响


# ---------- 第六轮审查回归（候选 R6-16/43/44） ----------

def _seed_env(tmp_path, monkeypatch):
    from mianjing_kb.kb import config, db as kbdb
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) "
        "VALUES ('h1', ?, '甲.pdf', '.pdf', 1, 'x/甲.pdf', '02', 'classified', 't', 'now', 'now')",
        ("h1" + "0" * 48,))
    kb.execute(
        "INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) VALUES "
        "(1, 'h1', 1, 'HashMap扩容？', '答案', '八股', 'high', 'hashmap', 'x', 0, 0, 1, 'now')")
    kb.commit()
    kb.close()
    return build


def test_build_failure_keeps_old_tables_intact(tmp_path, monkeypatch):
    """R6-16：executescript 隐式提交让 DROP 先落地——灌数中途失败，线上库只剩空表。
    DDL 与 INSERT 必须同事务：失败回滚，旧数据原样保留。"""
    from mianjing_kb import build_db as bdb
    build = _seed_env(tmp_path, monkeypatch)
    out_db = build / "面经库.db"
    bdb.build(out_db=out_db)

    def boom(_raw):
        raise RuntimeError("模拟灌数中途失败")

    monkeypatch.setattr(bdb, "_tags_json", boom)
    with pytest.raises(RuntimeError, match="模拟灌数"):
        bdb.build(out_db=out_db)
    con = sqlite3.connect(str(out_db))
    n = con.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    con.close()
    assert n == 1               # 旧实现：DROP 已提交 → 0 行空表


def test_demo_query_quotes_fts_metachars(mini_db):
    """R6-43：`--query` 带 `"` 或 `:` 不再炸 FTS5 语法（与 search 同款引号短语口径）。"""
    assert demo_query(mini_db, 'HashMap" OR qid:2', 5) == []
    hits = demo_query(mini_db, "HashMap", 5)
    assert len(hits) == 1 and hits[0]["qid"] == 1


def test_main_query_uses_current_build_dir(tmp_path, monkeypatch, capsys):
    """R6-44：main 的 --query 用调用时的 config.BUILD_DIR，不再吃导入期冻结的 OUT_DB。"""
    from pathlib import Path
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config
    build = tmp_path / "other-build"
    build.mkdir()
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(bdb, "build", lambda: {"vec_rows_before": 0, "questions": 0,
                                               "documents": 0, "doc_contents": 0,
                                               "question_tags": 0, "size_mb": 0,
                                               "elapsed_sec": 0, "db": str(build / "面经库.db")})
    called = {}

    def spy_query(p, q, limit=5):
        called["path"] = Path(p)
        return []

    monkeypatch.setattr(bdb, "demo_query", spy_query)
    assert bdb.main(["--direct", "--query", "HashMap"]) == 0
    capsys.readouterr()
    assert called["path"] == build / "面经库.db"


def test_build_skips_retired_owned_orphan_md(tmp_path, monkeypatch):
    """2026-12-10：退役源产物的孤儿 md 不进 doc_contents（与 extract 同口径）。

    extract 用 `_orphan_owned_by_retired_source` 拒绝抽它们（防隔离/废弃件以 md-mirror 复活），
    但 build_db 仍写进 doc_contents → G2 判 md_zero_questions 且永远无法通过。
    真正的孤儿（无退役源对应）仍须进 doc_contents。
    """
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb

    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_root = corpus / "20-题库MD" / "题库"
    src_root = corpus / "sources"
    for p in (build, md_root, src_root):
        p.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")

    kb = kbdb.connect(build / "kb.sqlite")
    src = src_root / "superseded.pdf"
    src.write_bytes(b"source")
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
        "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("c" * 16, "c" * 64, "superseded.pdf", ".pdf", 6, str(src), "sources",
         "superseded", "t", "now", "now", "x"))
    kb.commit()
    kb.close()

    (md_root / "superseded.md").write_text("retired product", encoding="utf-8")
    (md_root / "independent.md").write_text("real orphan", encoding="utf-8")

    out_db = build / "面经库.db"
    info = bdb.build(out_db=out_db)
    out = sqlite3.connect(str(out_db))
    rels = {r[0] for r in out.execute("SELECT md_rel FROM doc_contents")}
    out.close()
    assert "题库/superseded.md" not in rels          # 退役源产物：排除
    assert "题库/independent.md" in rels             # 真孤儿：保留
    assert info["doc_contents_skipped_retired"] == 1


# ---------- 评审 T63 回归 ----------

def test_build_closes_connections_on_exception(tmp_path, monkeypatch):
    """T63：构建中途异常也要关 out/src 连接——否则影子库句柄被占，Windows 下
    refresh 的 _cleanup(shadow) 删不掉影子库，输出 leftover_locked 误导排查。"""
    from mianjing_kb import build_db as bdb
    from mianjing_kb.kb import config, db as kbdb

    kb = tmp_path / "kb.sqlite"
    conn = kbdb.connect(kb)
    conn.execute("DROP TABLE source_documents")        # 让构建中途抛异常
    conn.commit()
    conn.close()
    monkeypatch.setattr(config, "DB_PATH", kb)
    monkeypatch.setattr(config, "CORPUS_ROOT", tmp_path / "corpus")
    (tmp_path / "corpus" / "20-题库MD").mkdir(parents=True)
    out_db = tmp_path / "out.db"

    with pytest.raises(Exception):
        bdb.build(out_db=out_db)
    out_db.unlink()                                     # 修复前句柄未关，Windows 下删除失败
