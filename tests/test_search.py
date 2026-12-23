# -*- coding: utf-8 -*-
"""P3-① search 测试：RRF 融合 + kw 双路由 + hybrid 降级。"""
import json
import sqlite3

import pytest

from mianjing_kb import search as S
from mianjing_kb.search import has_vec_table, hybrid_search, keyword_search, rag_contexts, rrf_fuse

MIRROR_REL = "题库/综合/手写题.md"
MIRROR_HASH = __import__("hashlib").sha256(("md-mirror:" + MIRROR_REL).encode()).hexdigest()[:16]


@pytest.fixture()
def mini_db(tmp_path):
    p = tmp_path / "mini.db"
    con = sqlite3.connect(str(p))
    con.row_factory = sqlite3.Row
    con.executescript(f"""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT, PRIMARY KEY(qid, tag_norm));
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO documents VALUES('h1', 'MySQL面试题.pdf');
INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content) VALUES('{MIRROR_REL}', NULL, '{MIRROR_HASH}', 'x');
INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, category, difficulty, tags_json, position, quality, q_key) VALUES
(1, 'h1', 'InnoDB索引为什么用B+树不用B树？', '叶子节点链表利于范围查询。', '八股', 'MySQL', '题库', 3, '["B+树","索引"]', '["后端"]', NULL, 'h1:q1'),
(2, 'h1', 'MySQL的主从复制原理是什么？', 'binlog 传输到从库回放。', '八股', 'MySQL', '题库', 4, '["复制"]', '["后端","数据"]', '["重复"]', 'h1:q2'),
(3, 'h1', 'Redis持久化有哪几种方式？', 'RDB 与 AOF。', '八股', 'Redis', '题库', 2, '["持久化"]', '["后端"]', NULL, 'h1:q3'),
(4, '{MIRROR_HASH}', '手写LRU缓存如何实现？', '哈希表加双向链表。', '算法', '数据结构', '镜像', 5, '["LRU"]', '["算法"]', NULL, 'm:q4');
INSERT INTO question_tags(qid, tag, tag_norm) VALUES
(1,'B+树','b+树'),(1,'索引','索引'),(2,'复制','复制'),(3,'持久化','持久化'),(4,'LRU','lru');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(1, 'InnoDB索引为什么用B+树不用B树？', '叶子节点链表利于范围查询。');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(2, 'MySQL的主从复制原理是什么？', 'binlog 传输到从库回放。');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(3, 'Redis持久化有哪几种方式？', 'RDB 与 AOF。');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(4, '手写LRU缓存如何实现？', '哈希表加双向链表。');
""")
    yield con
    con.close()


def test_rrf_fuse():
    fused = rrf_fuse([1, 2, 3], [3, 1])
    assert fused[0][0] == 1            # 两路都靠前 → 融合第一
    assert fused[0][1] > fused[1][1]
    assert len(fused) == 3
    assert rrf_fuse([], [5])[0] == (5, 1 / 61)


def test_kw_search_routes(mini_db):
    hits = keyword_search(mini_db, "主从复制", 10)          # ≥3 字走 FTS
    assert len(hits) == 1 and hits[0]["qid"] == 2
    hits = keyword_search(mini_db, "B树", 10)               # 2 字走 LIKE
    assert len(hits) == 1 and hits[0]["qid"] == 1
    hits = keyword_search(mini_db, "主从", 10, topic="MySQL")
    assert len(hits) == 1 and hits[0]["topic"] == "MySQL"


def test_short_query_like_ranks_by_relevance_not_qid():
    """P2：两字查询走 LIKE 兜底时，必须先按相关度再截断，而不是取 qid 最小的前 N。"""
    import sqlite3 as s3
    con = s3.connect(":memory:")
    con.row_factory = s3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT, PRIMARY KEY(qid, tag_norm));
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
""")
    rows = [
        # qid 越小越"早入库"，但相关度都更差：答案里才出现 / 题干只出现一次
        (1, "h1", "Redis持久化有哪几种方式？", "与缓存无关但答案提到缓存", "八股"),
        (2, "h1", "手写LRU缓存如何实现？", "哈希表加双向链表。", "算法"),
        (3, "h1", "MySQL主从复制原理？", "binlog 回放。", "八股"),
        # qid 大但相关度高：题干两次出现关键词
        (9, "h1", "多级缓存怎么设计？缓存穿透如何避免？", "布隆过滤器。", "八股"),
        # 题干与关键词完全相等 → 最高优先
        (10, "h1", "缓存", "一句话答案。", "八股"),
    ]
    for qid, dh, qt, at, typ in rows:
        con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, category) "
                    "VALUES(?,?,?,?,?,'题库')", (qid, dh, qt, at, typ))
    top2 = [r["qid"] for r in keyword_search(con, "缓存", 2)]
    assert top2 == [10, 9], top2          # 完全相等 > 两次出现；qid=1/2 虽小但排在后面
    con.close()


def test_hybrid_degrades_to_kw(mini_db):
    """无向量表时降级成纯 kw；返回行仍带 rrf（与主路径同契约，基线 0.0）。

    2026-12-15：早前降级路径直接返回 kw 行、不带 rrf，与主路径契约不一致
    （下游读 row["rrf"] 会 KeyError），已改为补 rrf。
    """
    assert has_vec_table(mini_db) is False
    hits = hybrid_search(mini_db, "主从复制", 5)
    assert len(hits) == 1 and hits[0]["rrf"] == 0.0


def test_source_resolution(mini_db):
    """P3-③：documents 命中给 file_name；md 镜像题回链 doc_contents.md_rel。"""
    hits = keyword_search(mini_db, "主从复制", 5)
    assert hits[0]["source"] == "MySQL面试题.pdf"
    hits = keyword_search(mini_db, "手写LRU", 5)
    assert len(hits) == 1 and hits[0]["source"] == MIRROR_REL


def test_source_path_resolves_by_doc_hash(mini_db):
    """F2：正常文档（questions.doc_hash=源 doc_hash）也要能回链到 md，而不是恒空。"""
    mini_db.execute("INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content) "
                    "VALUES('题库/MySQL/MySQL面试题.md','h1','r'*16,'x')")
    mini_db.commit()
    hits = keyword_search(mini_db, "主从复制", 5)
    assert hits[0]["source_path"] == "题库/MySQL/MySQL面试题.md"
    hits = keyword_search(mini_db, "手写LRU", 5)          # 孤儿 md：doc_hash 为空，走 mirror 兜底
    assert hits[0]["source_path"] == MIRROR_REL


def test_duplicate_md_rows_do_not_multiply_hits(mini_db):
    """同一 doc_hash 有多份 md（生产 48 组）时只挑一条，且优先题库/ 路径、行数不翻倍。"""
    mini_db.execute("INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content) VALUES"
                    "('面经/MySQL/MySQL面试题.md','h1','a'*16,'x'),"
                    "('题库/MySQL/MySQL面试题.md','h1','b'*16,'x')")
    mini_db.commit()
    hits = keyword_search(mini_db, "主从复制", 5)
    assert len(hits) == 1
    assert hits[0]["source_path"] == "题库/MySQL/MySQL面试题.md"


def test_rag_contexts(mini_db):
    out = rag_contexts(mini_db, "手写LRU", 3)
    ctx = out["contexts"]
    assert out["query"] == "手写LRU"
    assert len(ctx) == 1
    assert ctx[0]["answer"].startswith("哈希表加双向链表")
    assert ctx[0]["source"] == MIRROR_REL
    assert ctx[0]["has_answer"] is True         # 有答案：消费方可以直接渲染答案块


def test_rag_contexts_exposes_answer_source(mini_db):
    """答案出处要随 context 出来：`llm` = 本地模型补答，消费方据此降权/加标注。

    生产库 2026-12-15 起带 `answer_source`；老库没有这一列时退化成空串，检索不受影响。
    """
    mini_db.execute("ALTER TABLE questions ADD COLUMN answer_source TEXT")
    mini_db.execute("UPDATE questions SET answer_source='llm' WHERE q_text LIKE '%手写LRU%'")
    mini_db.commit()
    ctx = rag_contexts(mini_db, "手写LRU", 3)["contexts"]
    assert ctx and ctx[0]["answer_source"] == "llm"


def test_rag_contexts_flags_whitespace_answer_as_no_answer(mini_db):
    """只剩换行的 `a_text`（`char(10)||char(10)`）在库里非空、strip 后为空。

    context 必须标 `has_answer=False`，否则上游把空壳当"有答案但很短"塞进 prompt，
    或给用户渲染一个空答案块（docs/70 §七）。
    """
    mini_db.execute("UPDATE questions SET a_text=char(10) || char(10) "
                    "WHERE q_text LIKE '%手写LRU%'")
    mini_db.commit()
    # 2026-12-16 起空答案默认在检索层隐藏，不再进入 context。
    ctx = rag_contexts(mini_db, "手写LRU", 3)["contexts"]
    assert ctx == []


def test_keyword_filters_difficulty_position_quality_tags(mini_db):
    hits = keyword_search(mini_db, "主从复制", 10, difficulty=4, position="后端",
                          quality="重复", tags=["复制"])
    assert len(hits) == 1 and hits[0]["qid"] == 2
    assert hits[0]["difficulty"] == 4 and hits[0]["tags_json"] == '["复制"]'


def test_keyword_tags_are_and(mini_db):
    assert keyword_search(mini_db, "InnoDB", 10, tags=["B+树", "索引"])[0]["qid"] == 1
    assert keyword_search(mini_db, "InnoDB", 10, tags=["B+树", "复制"]) == []


def test_vector_old_schema_filter_oversamples(tmp_path, monkeypatch):
    """旧向量表没有 metadata：topic 只能后过滤，必须过采样，不能只取 limit 条后过滤成 0。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT, "
        "qtype TEXT, topic TEXT, difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, "
        "q_key TEXT);"
        "CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);"
        "CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, "
        "mirror_hash TEXT, content TEXT);"
        "CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);"
        f"CREATE VIRTUAL TABLE vec_questions USING vec0(embedding float[{E.DIM}]);")

    def vec(first: float, second: float) -> list[float]:
        vals = [0.0] * E.DIM
        vals[0], vals[1] = first, second
        return vals

    for i in range(1, 21):
        topic = "B" if i <= 10 else "A"
        con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key) "
                    "VALUES (?, 'h', ?, '答案', '八股', ?, 3, ?)", (i, f"题{i}", topic, f"h:{i}"))
        near = 0.01 if topic == "B" else 0.5 + i / 1000
        con.execute("INSERT INTO vec_questions(rowid, embedding) VALUES (?,?)",
                    (i, sqlite_vec.serialize_float32(vec(1.0, near))))
    con.commit()
    monkeypatch.setattr(E, "embed_texts", lambda texts: [vec(1.0, 0.0) for _ in texts])
    rows = S.vector_search(con, "任意", 5, topic="A")
    assert len(rows) == 5
    assert {r["topic"] for r in rows} == {"A"}
    con.close()


def test_hybrid_model_failure_degrades_to_kw(mini_db, monkeypatch):
    """向量表在但模型不可用：hybrid 必须降级关键词，而不是整体失败。"""
    from mianjing_kb import embed_questions as E

    def boom(texts):
        raise RuntimeError("model not ready")

    monkeypatch.setattr(E, "embed_texts", boom)
    diag = {}
    # 伪造 vec_questions 存在；当前 mini_db 没有 vec 扩展，has_vec_table 只查 sqlite_master
    mini_db.execute("CREATE TABLE vec_questions(x)")
    hits = hybrid_search(mini_db, "主从复制", 5, diagnostics=diag)
    assert len(hits) == 1 and hits[0]["qid"] == 2
    assert diag["vector"] == "unavailable" and "model not ready" in diag["why"]


def test_vector_filter_pushed_into_knn(tmp_path, monkeypatch):
    """T1 核心：B 类向量更近，topic=A 过滤必须在 KNN 内完成，否则后过滤会 0 条。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT, "
        "qtype TEXT, topic TEXT, difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, "
        "q_key TEXT);"
        "CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);"
        "CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, "
        "mirror_hash TEXT, content TEXT);"
        "CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);")
    E.create_vec_table(con)

    def vec(first: float, second: float) -> list[float]:
        vals = [0.0] * E.DIM
        vals[0], vals[1] = first, second
        return vals

    # 10 条 B 更靠近查询，10 条 A 更远：后过滤会拿不到 A，metadata 下推才正确。
    for i in range(1, 21):
        topic = "B" if i <= 10 else "A"
        qid = i
        con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key) "
                    "VALUES (?, 'h', ?, '答案', '八股', ?, 3, ?)", (qid, f"题{qid}", topic, f"h:{qid}"))
        near = 0.01 if topic == "B" else 0.5 + i / 1000
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                    "VALUES (?,?,?,?,?,?)",
                    (qid, sqlite_vec.serialize_float32(vec(1.0, near)), topic, "八股", 3, f"h:{qid}"))
    con.commit()

    monkeypatch.setattr(E, "embed_texts", lambda texts: [vec(1.0, 0.0) for _ in texts])
    rows = S.vector_search(con, "任意", 5, topic="A")
    assert len(rows) == 5
    assert {r["topic"] for r in rows} == {"A"}
    con.close()


def _dedupe_db(path):
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT, q_norm_hash TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
""")
    return con


def _insert_dedupe_row(con, qid, doc, text, answer, qkey, norm, topic="Java基础"):
    con.execute("INSERT INTO documents VALUES(?,?)", (doc, f"{doc}.pdf"))
    con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key, q_norm_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (qid, doc, text, answer, "八股", topic, 3, qkey, norm))
    con.execute("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (?,?,?)", (qid, text, answer))


def test_rag_exact_dedupe_by_qnorm_hash(tmp_path):
    con = _dedupe_db(tmp_path / "dedupe.db")
    _insert_dedupe_row(con, 1, "d1", "HashMap 的工作原理是什么", "数组加链表。", "d1:q1", "norm1")
    _insert_dedupe_row(con, 2, "d2", "HashMap 的工作原理是什么？", "数组加链表。", "d2:q2", "norm1")
    con.commit()
    out = rag_contexts(con, "HashMap", 5)
    assert len(out["contexts"]) == 1
    assert out["contexts"][0]["sources"] == ["d1.pdf", "d2.pdf"]
    assert out["contexts"][0]["duplicates"] == 2
    con.close()


def test_rag_exact_dedupe_does_not_merge_different_topics(tmp_path):
    con = _dedupe_db(tmp_path / "topic.db")
    _insert_dedupe_row(con, 1, "d1", "Java 集合题", "答案", "d1:q1", "same", topic="Java基础")
    _insert_dedupe_row(con, 2, "d2", "Java 集合题", "答案", "d2:q2", "same", topic="MySQL")
    con.commit()
    out = rag_contexts(con, "Java 集合", 5)
    assert len(out["contexts"]) == 2
    con.close()


def test_rag_cluster_dedupe_keeps_one_representative(tmp_path):
    con = _dedupe_db(tmp_path / "cluster.db")
    con.executescript("CREATE TABLE canonical_dependents(q_key TEXT PRIMARY KEY, canonical_id TEXT);")
    _insert_dedupe_row(con, 1, "d1", "Java 集合 List 和 Set 区别", "List 有序。", "d1:q1", "n1")
    _insert_dedupe_row(con, 2, "d2", "Java 集合 List 与 Set 有什么不同", "List 有序。", "d2:q2", "n2")
    con.executemany("INSERT INTO canonical_dependents VALUES(?,?)",
                    [("d1:q1", "cluster-1"), ("d2:q2", "cluster-1")])
    con.commit()
    out = rag_contexts(con, "Java 集合", 5)
    assert len(out["contexts"]) == 1
    assert out["contexts"][0]["duplicates"] == 2
    con.close()


def test_rag_cluster_keeps_second_variant_when_answer_differs(tmp_path):
    con = _dedupe_db(tmp_path / "variant.db")
    con.executescript("CREATE TABLE canonical_dependents(q_key TEXT PRIMARY KEY, canonical_id TEXT);")
    _insert_dedupe_row(con, 1, "d1", "Java 集合 List 和 Set 区别", "List 有序，Set 无序。", "d1:q1", "n1")
    _insert_dedupe_row(con, 2, "d2", "Java 集合 List 与 Set 有什么不同", "底层实现完全不同，一个数组一个哈希。", "d2:q2", "n2")
    con.executemany("INSERT INTO canonical_dependents VALUES(?,?)",
                    [("d1:q1", "cluster-1"), ("d2:q2", "cluster-1")])
    con.commit()
    out = rag_contexts(con, "Java 集合", 5)
    assert len(out["contexts"]) == 2          # 答案明显不同 → 最多保留两个变体
    con.close()


def test_rag_cluster_multi_membership_is_deterministic(tmp_path):
    """M10：同一 q_key 挂在多个簇时，取字典序最小的 canonical_id，且与行顺序无关。"""
    con = _dedupe_db(tmp_path / "multi.db")
    con.executescript("CREATE TABLE canonical_dependents(q_key TEXT, canonical_id TEXT);")
    _insert_dedupe_row(con, 1, "d1", "Java 集合 List 和 Set 区别", "List 有序。", "d1:q1", "n1")
    _insert_dedupe_row(con, 2, "d2", "Java 集合 List 与 Set 有什么不同", "List 有序。", "d2:q2", "n2")
    con.executemany("INSERT INTO canonical_dependents VALUES(?,?)", [
        ("d1:q1", "cluster-9"), ("d1:q1", "cluster-2"),
        ("d2:q2", "cluster-2"), ("d2:q2", "cluster-7")])
    con.commit()
    out_a = rag_contexts(con, "Java 集合", 5)
    # 两题都归到 cluster-2 → 同簇去重只留一条代表
    assert len(out_a["contexts"]) == 1
    assert out_a["contexts"][0]["duplicates"] == 2

    con.execute("DELETE FROM canonical_dependents")
    con.executemany("INSERT INTO canonical_dependents VALUES(?,?)", [
        ("d1:q1", "cluster-2"), ("d1:q1", "cluster-9"),
        ("d2:q2", "cluster-7"), ("d2:q2", "cluster-2")])
    con.commit()
    out_b = rag_contexts(con, "Java 集合", 5)
    assert [c["q_key"] for c in out_b["contexts"]] == [c["q_key"] for c in out_a["contexts"]]
    con.close()


def test_rag_context_budget_keeps_rank_order(tmp_path):
    con = _dedupe_db(tmp_path / "budget.db")
    for i in range(1, 4):
        _insert_dedupe_row(con, i, f"d{i}", f"Java 集合题{i}", "长答案" * 400, f"d{i}:q{i}", f"n{i}")
    con.commit()
    out = rag_contexts(con, "Java 集合", 3, max_context_chars=500)
    ctx = out["contexts"]
    assert out["context_chars"] <= 500
    assert len(ctx) == 3
    assert len(ctx[0]["answer"]) > len(ctx[1]["answer"])   # 预算优先给排序靠前的
    assert ctx[0]["qid"] == 1
    con.close()


def test_rag_context_budget_drops_only_unaffordable(tmp_path):
    con = _dedupe_db(tmp_path / "drop.db")
    _insert_dedupe_row(con, 1, "d1", "Java 集合长题", "长答案" * 400, "d1:q1", "n1")
    _insert_dedupe_row(con, 2, "d2", "Java 集合短题", "短答案", "d2:q2", "n2")
    con.commit()
    out = rag_contexts(con, "Java 集合", 2, max_context_chars=300)
    by_id = {c["qid"]: c for c in out["contexts"]}
    assert set(by_id) == {1, 2}            # 短答案不会被预算误丢
    assert len(by_id[1]["answer"]) < 800
    assert out["context_chars"] <= 300
    con.close()


def test_rag_context_rejects_negative_budget(tmp_path):
    con = _dedupe_db(tmp_path / "negative.db")
    _insert_dedupe_row(con, 1, "d1", "Java 集合", "答案", "d1:q1", "n1")
    con.commit()
    with pytest.raises(ValueError):
        rag_contexts(con, "Java 集合", 1, max_context_chars=-1)
    con.close()


@pytest.fixture()
def entity_db(tmp_path):
    """两个英文实体各一条：整句“X 是什么”在原文里不存在，只能靠实体词命中。"""
    con = sqlite3.connect(str(tmp_path / "entity.db"))
    con.row_factory = sqlite3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO documents VALUES('h1', 'Java面试题.pdf');
INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, category, difficulty, tags_json, position, quality, q_key) VALUES
(1, 'h1', 'Kafka 是什么？', '分布式消息队列。', '八股', 'Kafka', '题库', 2, NULL, NULL, NULL, 'h1:q1'),
(2, 'h1', '什么是 ThreadLocal?', '线程本地变量。', '八股', '并发编程', '题库', 3, NULL, NULL, NULL, 'h1:q2');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(1, 'Kafka 是什么？', '分布式消息队列。');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(2, '什么是 ThreadLocal?', '线程本地变量。');
""")
    yield con
    con.close()


def test_latin_terms_extracts_entities():
    """F1：查询里的拉丁实体词单独抽出来（≥3 字符，按出现顺序去重）。"""
    assert S.latin_terms("ThreadLocal 是什么") == ["ThreadLocal"]
    assert S.latin_terms("HashMap 和 ConcurrentHashMap 有什么区别") == [
        "HashMap", "ConcurrentHashMap"]
    assert S.latin_terms("Redis 持久化 redis 方式") == ["Redis"]      # 大小写去重
    assert S.latin_terms("B树与红黑树") == []                          # 单字母/中文不抽


def test_entity_route_terms_only_single_entity_short_query():
    """F1 闸门：只对"单实体 + 少量中文"启用词项路由/实体聚焦。"""
    assert S.entity_route_terms("ThreadLocal 是什么") == ["ThreadLocal"]
    assert S.entity_route_terms("Redis 持久化") == ["Redis"]
    assert S.entity_route_terms("JVM 内存区域划分") == ["JVM"]
    assert S.entity_route_terms("Spring Boot 好在哪里") == []            # 双实体
    assert S.entity_route_terms("GET POST 区别和 HTTP 状态码") == []       # 三实体
    assert S.entity_route_terms("什么是 Spring 框架，它有哪些主要模块") == []  # 长中文


def test_keyword_entity_phrase_falls_back_to_term_route(entity_db):
    """F1 核心：整句“ThreadLocal 是什么”匹配不到原文，必须回退到实体词命中。"""
    hits = keyword_search(entity_db, "ThreadLocal 是什么", 10)
    assert [h["qid"] for h in hits] == [2]
    hits = keyword_search(entity_db, "Kafka 是什么", 10)
    assert [h["qid"] for h in hits] == [1]


def test_keyword_entity_term_route_handles_space_variant(mini_db):
    """'Redis 持久化'（带空格）与原文 'Redis持久化…' 不同串，整句 LIKE 也救不了。"""
    assert keyword_search(mini_db, "Redis 持久化", 10)[0]["qid"] == 3


def test_keyword_entity_route_does_not_flood_long_queries(entity_db):
    """长问句不启用**词项路由**：否则 'Spring' 这类泛实体会用 30 条噪声行淹掉向量结果。

    P0-2（2026-12-15）之后长问句仍不走路线路由，但末尾多了一层"拉丁词项 + 中文 3-gram"
    的 OR 降级——它按 bm25 排序，只在前面几级全空时兜底，不会退化成泛实体行洪泛。
    """
    q = "什么是 Spring 框架，它有哪些主要模块"
    assert S.entity_route_terms(q) == []                       # 路由仍然关闭
    assert keyword_search(entity_db, q, 10, allow_ngram_fallback=False) == []
    hits = keyword_search(entity_db, q, 10)                   # 降级层按 bm25 给出候选
    assert [h["qid"] for h in hits] == [2]                    # 命中"什么是"那一行，不是噪声洪泛


def test_ngram_terms_and_or_query():
    """P0-2：OR 词项 = 拉丁实体词 + 中文 3-gram；单个词项不触发降级。"""
    assert S.ngram_terms("HashMap 的工作原理是什么") == [
        "HashMap", "的工作", "工作原", "作原理", "原理是", "理是什", "是什么"]
    assert S.ngram_terms("MySQL 中有哪几种锁") == [
        "MySQL", "中有哪", "有哪几", "哪几种", "几种锁"]
    assert S.ngram_terms("并发") == []                        # 2 字跑不出 3-gram
    assert S._or_fts_query(["a", "b"]) == '"a" OR "b"'
    assert S._or_fts_query(['say "hi"']) == '"say ""hi"""'


def test_ngram_fallback_rescues_natural_language_query(entity_db):
    """P0-2 核心：整句短语/实体路由/LIKE 全空的自然语言问句，降级层必须给出候选。

    OR 组合按 bm25 排序，泛 gram（如"是什么"）命中的行也会进候选——这里只断言目标题在候选里，
    排序质量由金标基线（kw Recall@5 0.1667→0.5）把关。
    """
    q = "ThreadLocal 的工作原理是什么"
    assert keyword_search(entity_db, q, 10, allow_ngram_fallback=False) == []
    hits = keyword_search(entity_db, q, 10)
    assert 2 in [h["qid"] for h in hits]


def test_query_is_radical_normalized(entity_db):
    """索引侧归一后，查询侧也必须归一：康熙部首"⼀"要能匹配规范汉字"一"。"""
    con = entity_db
    con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, q_key) "
                "VALUES (3, 'h1', '说⼀下 GET 和 POST 的区别？', '幂等性。', '八股', '计算机网络', 'h1:q3')")
    con.execute("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (3, '说一下 GET 和 POST 的区别？', '幂等性。')")
    con.commit()
    assert [h["qid"] for h in keyword_search(con, "说⼀下 GET 和 POST 的区别", 5)] == [3]


# ---------- P0-3 相关性下限 / 弃答 ----------

def _fake_vec(distance: float):
    def _search(con, query, limit=10, *a, **k):
        return [{"qid": 2, "q_key": "h1:q2", "doc_hash": "h1", "q_text": "什么是 ThreadLocal?",
                 "a_text": "线程本地变量。", "topic": "并发编程", "distance": distance}]
    return _search


def test_hybrid_relevance_floor_rejects_out_of_domain(mini_db, monkeypatch):
    """域外问题：向量最近距离高于下限 → 空结果 + diagnostics.insufficient。"""
    mini_db.execute("CREATE TABLE vec_questions(x)")       # 让 has_vec_table 为真
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.95))
    diag = {}
    assert hybrid_search(mini_db, "海水稻在火星上的种植方案", 5, diagnostics=diag) == []
    assert diag["insufficient"] is True and diag["best_distance"] == 0.95


def test_hybrid_relevance_floor_keeps_in_domain(mini_db, monkeypatch):
    mini_db.execute("CREATE TABLE vec_questions(x)")
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.31))
    diag = {}
    hits = hybrid_search(mini_db, "ThreadLocal 是什么", 5, diagnostics=diag)
    assert [h["qid"] for h in hits] == [2]
    assert "insufficient" not in diag


def test_hybrid_relevance_floor_can_be_disabled(mini_db, monkeypatch):
    mini_db.execute("CREATE TABLE vec_questions(x)")
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.95))
    hits = hybrid_search(mini_db, "域外问题", 5, relevance_floor=None)
    assert [h["qid"] for h in hits] == [2]


def test_rag_contexts_reports_insufficient(mini_db, monkeypatch):
    mini_db.execute("CREATE TABLE vec_questions(x)")
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.99))
    out = rag_contexts(mini_db, "如何训练一只猫做微积分", 3)
    assert out["insufficient"] is True and out["contexts"] == []
    assert out["relevance_checked"] is True


# ---------- P0-3 补口：降级成纯 kw 时必须如实说"没判过" ----------

def test_hybrid_kw_only_degradation_marks_relevance_unchecked(mini_db):
    """没有向量表 → 降级纯 kw：没有做任何相关性判定，diagnostics 必须写明。"""
    diag = {}
    hits = hybrid_search(mini_db, "ThreadLocal 是什么", 5, diagnostics=diag)
    assert hits and diag["vector"] == "absent"
    assert diag["relevance_checked"] is False
    assert "insufficient" not in diag          # 不是"判过且足够"，而是根本没判


def test_rag_contexts_insufficient_is_none_when_unchecked(mini_db):
    """rag_contexts 的 insufficient 是三态：没判过 → None，不能静默返回 False。"""
    out = rag_contexts(mini_db, "ThreadLocal 是什么", 3)
    assert out["relevance_checked"] is False
    assert out["insufficient"] is None
    assert out["contexts"]                     # 纯 kw 照常给结果，只是没有弃答保证


def test_rag_contexts_insufficient_false_when_checked_and_enough(mini_db, monkeypatch):
    mini_db.execute("CREATE TABLE vec_questions(x)")
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.31))
    out = rag_contexts(mini_db, "ThreadLocal 是什么", 3)
    assert out["relevance_checked"] is True and out["insufficient"] is False


def test_relevance_floor_disabled_marks_unchecked(mini_db, monkeypatch):
    """调用方主动关掉下限 = 主动放弃判定，同样如实标注。"""
    mini_db.execute("CREATE TABLE vec_questions(x)")
    monkeypatch.setattr(S, "vector_search", _fake_vec(0.99))
    diag = {}
    hybrid_search(mini_db, "域外问题", 5, diagnostics=diag, relevance_floor=None)
    assert diag["relevance_checked"] is False


def test_quality_filter_refuses_when_field_unpopulated():
    """P1-2：quality 覆盖率过低时必须显式报错，不能静默返回空结果。"""
    con = _dup_db()                                   # 3 行，quality 列全空
    with pytest.raises(S.FilterUnavailable, match="quality"):
        keyword_search(con, "ThreadLocal", 5, quality="重复")
    # 不带 quality 过滤时照常可用
    assert keyword_search(con, "ThreadLocal", 5)


def test_quality_filter_works_when_populated(mini_db):
    """字段有数据时过滤照常生效（mini_db 里 1/4 行带 quality）。"""
    hits = keyword_search(mini_db, "主从", 10, quality="重复")
    assert [h["qid"] for h in hits] == [2]


# ---------- P1-4 qtype/difficulty 偏好加权 ----------

def test_preference_boosts_without_filtering(monkeypatch):
    """偏好是提权不是过滤：未命中的题仍在结果里，只是排在后面。"""
    con = _dup_db()
    con.execute("UPDATE questions SET qtype='算法' WHERE qid=3")
    con.commit()
    monkeypatch.setattr(S, "vector_search", lambda c, q, limit=10, *a, **k: [
        {"qid": 1, "q_key": "d1:same", "q_text": "什么是 ThreadLocal?", "a_text": "副本一。",
         "topic": "并发编程", "qtype": "八股", "difficulty": 3, "distance": 0.2},
        {"qid": 3, "q_key": "d3:other", "q_text": "volatile 的用途", "a_text": "可见性。",
         "topic": "并发编程", "qtype": "算法", "difficulty": 4, "distance": 0.4}])
    plain = hybrid_search(con, "线程本地变量", 5)
    assert [h["qid"] for h in plain] == [1, 3]
    boosted = hybrid_search(con, "线程本地变量", 5, prefer_qtype="算法")
    assert [h["qid"] for h in boosted] == [3, 1]          # 提权后换位
    assert boosted[0]["rrf"] > plain[1]["rrf"]            # 奖励分确实加上了
    assert len(boosted) == len(plain)                     # 没有题被剔除


# ---------- P1-3 融合后按归一题干去重 ----------

def _dup_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
        CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT,
                                  mirror_hash TEXT, content TEXT);
        CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT, PRIMARY KEY(qid, tag_norm));
        CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT,
            a_text TEXT, qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
            tags_json TEXT, position TEXT, quality TEXT, q_norm_hash TEXT, q_key TEXT);
        CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
        CREATE TABLE vec_questions(x);
    """)
    con.executemany(
        "INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, q_norm_hash, q_key) "
        "VALUES(?,?,?,?,?,?,?,?)",
        [(1, "d1", "什么是 ThreadLocal?", "副本一。", "八股", "并发编程", "same", "d1:same"),
         (2, "d2", "什么是 ThreadLocal?", "副本二。", "八股", "并发编程", "same", "d2:same"),
         (3, "d3", "volatile 的用途", "可见性。", "八股", "并发编程", "other", "d3:other")])
    con.executemany("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(?,?,?)",
                    [(1, "什么是 ThreadLocal?", "副本一。"), (2, "什么是 ThreadLocal?", "副本二。"),
                     (3, "volatile 的用途", "可见性。")])
    con.commit()
    return con


def test_hybrid_dedupes_same_normalized_question(monkeypatch):
    """同一归一题干的两个副本在融合后只留一条，并聚合来源。"""
    con = _dup_db()

    def _vs(c, query, limit=10, *a, **k):
        return [{"qid": 1, "q_key": "d1:same", "q_text": "什么是 ThreadLocal?", "a_text": "副本一。",
                 "topic": "并发编程", "distance": 0.2},
                {"qid": 2, "q_key": "d2:same", "q_text": "什么是 ThreadLocal?", "a_text": "副本二。",
                 "topic": "并发编程", "distance": 0.25},
                {"qid": 3, "q_key": "d3:other", "q_text": "volatile 的用途", "a_text": "可见性。",
                 "topic": "并发编程", "distance": 0.4}]
    monkeypatch.setattr(S, "vector_search", _vs)
    diag = {}
    # 查询用中文：含单个拉丁实体词会触发 F1 实体聚焦，把不含该实体的候选剔掉
    hits = hybrid_search(con, "线程本地变量", 5, diagnostics=diag)
    assert [h["qid"] for h in hits] == [1, 3]
    assert hits[0]["_duplicates"] == 2
    assert diag["deduped"] == 2


def test_hybrid_dedupe_can_be_disabled(monkeypatch):
    con = _dup_db()
    monkeypatch.setattr(S, "vector_search", lambda c, q, limit=10, *a, **k: [
        {"qid": 1, "q_key": "d1:same", "q_text": "什么是 ThreadLocal?", "a_text": "副本一。",
         "topic": "并发编程", "distance": 0.2},
        {"qid": 2, "q_key": "d2:same", "q_text": "什么是 ThreadLocal?", "a_text": "副本二。",
         "topic": "并发编程", "distance": 0.25}])
    assert len(hybrid_search(con, "线程本地变量", 5, dedupe=False)) == 2


def test_entity_tiebreak_only_breaks_ties():
    """F1 并列破除：同分时命中实体词的题优先；分差存在时顺序不动。"""
    by_qid = {1: {"qid": 1, "q_text": "Kafka 是什么？", "a_text": ""},
              2: {"qid": 2, "q_text": "什么是 ThreadLocal?", "a_text": ""}}
    assert [q for q, _ in S.entity_tiebreak([(1, 0.01), (2, 0.01)], by_qid,
                                            ["ThreadLocal"])] == [2, 1]
    assert [q for q, _ in S.entity_tiebreak([(1, 0.02), (2, 0.01)], by_qid,
                                            ["ThreadLocal"])] == [1, 2]
    assert S.entity_tiebreak([(1, 0.01)], by_qid, []) == [(1, 0.01)]


# ---------- 评审 T53 / T71 回归 ----------

def test_rag_context_source_path_keeps_md_rel(mini_db):
    """T53：documents 有行时 source=file_name，source_path 必须是 md_rel，不能都取 sources[0]。"""
    mini_db.execute("INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content) "
                    "VALUES('题库/MySQL/MySQL面试题.md','h1','r'||'0'*15,'x')")
    mini_db.commit()
    ctxs = rag_contexts(mini_db, "主从复制", 3)["contexts"]
    ctx = next(c for c in ctxs if "主从复制" in c["question"])
    assert ctx["source"] == "MySQL面试题.pdf"
    assert ctx["source_path"] == "题库/MySQL/MySQL面试题.md"     # 修复前等于 source


def test_kw_survives_sqlite_vec_load_failure(tmp_path, monkeypatch):
    """T71：sqlite_vec 可 import 但 load() 抛 OperationalError 时，kw 模式仍必须可用。"""
    import sqlite_vec

    def boom(_con):
        raise sqlite3.OperationalError("no such module: vec0")

    monkeypatch.setattr(sqlite_vec, "load", boom)
    db = tmp_path / "kw.db"
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
                       qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER,
                       tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO documents VALUES('h1', 'MySQL面试题.pdf');
INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key)
VALUES (1, 'h1', 'MySQL的主从复制原理是什么？', 'binlog 传输到从库回放。', '八股', 'MySQL', 4, 'h1:q1');
INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1, 'MySQL的主从复制原理是什么？', 'binlog 传输到从库回放。');
""")
    con.commit()
    con.close()

    con = S._con(db)
    try:
        assert [h["qid"] for h in keyword_search(con, "主从复制", 5)] == [1]
    finally:
        con.close()


def test_vector_search_unavailable_when_extension_not_loaded(monkeypatch):
    """T71：扩展没 load 成功时 vector_search 必须统一转 VectorUnavailable，hybrid 才能降级。"""
    from mianjing_kb import embed_questions as E

    monkeypatch.setattr(E, "embed_texts", lambda texts: [[0.0] * E.DIM for _ in texts])
    con = sqlite3.connect(":memory:")          # 从未 load 过 sqlite_vec 扩展
    con.row_factory = sqlite3.Row
    try:
        with pytest.raises(S.VectorUnavailable):
            S.vector_search(con, "任意", 5)
    finally:
        con.close()


def test_ngram_terms_caps_at_max_and_keeps_head():
    """超长查询按 NGRAM_MAX_TERMS 截断尾部（只检索前半句）——这是有意的噪声护栏。

    2026-12-15 实测：49 字查询不截断（38 项）时 top10 有 6 条变成无关题，OR 项变多会
    稀释 bm25 排序；耗时无差别。金标 50 条无一条触发上限。
    """
    long_q = "我在项目里用到了 Spring 的事务注解但是发现事务没有生效请问可能是什么原因导致的应该怎么排查"
    terms = S.ngram_terms(S.normalize_search_text(long_q))
    assert len(terms) == S.NGRAM_MAX_TERMS
    # 头部保留：拉丁实体词在前，随后是第一个中文 run 的 3-gram
    assert terms[0] == "Spring"
    assert terms[1] == "我在项"
    # 短查询不触发截断
    assert len(S.ngram_terms("事务失效怎么办")) < S.NGRAM_MAX_TERMS



def test_search_hides_blank_and_rejected_toc_noise(tmp_path):
    con = sqlite3.connect(str(tmp_path / "vis.db"))
    con.row_factory = sqlite3.Row
    con.executescript("""
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, mirror_hash TEXT, content TEXT);
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT,
  qtype TEXT, topic TEXT, category TEXT, difficulty INTEGER, tags_json TEXT,
  position TEXT, quality TEXT, q_key TEXT, answer_state TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, q_key, answer_state) VALUES
 (1,'h1','MySQL 主从复制原理是什么？','binlog 回放。','八股','MySQL','h1:q1','ok'),
 (2,'h1','MySQL 主从复制原理是什么？','binlog 回放。','八股','MySQL','h1:q2','rejected'),
 (3,'h1','MySQL 主从复制原理是什么？','binlog 回放。','八股','MySQL','h1:q3','toc_noise'),
 (4,'h1','MySQL 主从复制原理是什么？','','八股','MySQL','h1:q4','ok'),
 (5,'h1','MySQL 主从复制原理是什么？','   ','八股','MySQL','h1:q5','boundary_gap'),
 (6,'h1','MySQL 主从复制原理是什么？','补答内容。','八股','MySQL','h1:q6','boundary_gap');
INSERT INTO questions_fts(rowid, q_text, a_text)
SELECT qid, q_text, a_text FROM questions;
""")
    con.commit()
    assert {r["qid"] for r in keyword_search(con, "主从复制", 10)} == {1, 6}
    con.close()


# ---------- S3a 契约 2 参数（2026-12-18）：schema_version / 预算可关 / 答案不截断 ----------

def test_rag_output_validates_contract2(mini_db):
    from test_contracts import _load_schema, validate
    out = rag_contexts(mini_db, "手写LRU", 3)
    assert out["schema_version"] == "1"
    errors = validate(out, _load_schema("2"))
    assert errors == [], errors


def test_rag_no_context_budget_and_full_answer(mini_db):
    long_answer = "长" * 5000
    mini_db.execute("UPDATE questions SET a_text=? WHERE qid=4", (long_answer,))
    out = rag_contexts(mini_db, "手写LRU", 3, a_max=0, max_context_chars=None)
    assert out["max_context_chars"] is None
    ctx = out["contexts"][0]
    assert ctx["answer"] == long_answer          # 不截断
    assert "chars" not in ctx                    # 无预算路径不加 chars
    assert out["context_chars"] == len(ctx["question"]) + len(long_answer)


def test_rag_default_truncation_unchanged(mini_db):
    long_answer = "长" * 5000
    mini_db.execute("UPDATE questions SET a_text=? WHERE qid=4", (long_answer,))
    out = rag_contexts(mini_db, "手写LRU", 3)    # legacy 默认 a_max=800
    assert len(out["contexts"][0]["answer"]) == 800
    assert out["max_context_chars"] == 6000


def test_rag_none_budget_validates_contract2(mini_db):
    from test_contracts import _load_schema, validate
    mini_db.execute("UPDATE questions SET a_text=? WHERE qid=4", ("长" * 3000,))
    out = rag_contexts(mini_db, "手写LRU", 3, a_max=0, max_context_chars=None)
    errors = validate(out, _load_schema("2"))
    assert errors == [], errors


def test_append_query_log_records_hits_and_swallows_errors(tmp_path):
    p = tmp_path / "query_log.jsonl"
    S._append_query_log(p, "HashMap 扩容", "hybrid", "json",
                        {"hits": 1, "rows": [{"qid": 7}]})
    rec = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    assert rec["query"] == "HashMap 扩容" and rec["hits"] == 1 and rec["qids"] == [7]
    S._append_query_log(tmp_path, "bad", "kw", "json", {"hits": 0, "rows": []})
    assert not (tmp_path / "bad").exists()


def test_cli_rag_budget_params(mini_db, capsys):
    db_path = mini_db.execute("PRAGMA database_list").fetchone()[2]
    mini_db.execute("UPDATE questions SET a_text=? WHERE qid=4", ("长" * 3000,))
    mini_db.commit()
    rc = S.main(["手写LRU", "--format", "rag", "--db", db_path,
                 "--max-context-chars", "none", "--max-answer-chars", "0",
                 "--no-query-log"])
    assert rc == 0
    import json as _json
    out = _json.loads(capsys.readouterr().out)
    assert out["schema_version"] == "1"
    assert out["max_context_chars"] is None
    assert len(out["contexts"][0]["answer"]) == 3000


def test_cli_search_writes_query_log_next_to_db(mini_db, capsys):
    db_path = mini_db.execute("PRAGMA database_list").fetchone()[2]
    log = __import__("pathlib").Path(db_path).parent / "query_log.jsonl"
    rc = S.main(["手写LRU", "--db", db_path, "--format", "rag"])
    assert rc == 0
    capsys.readouterr()
    rec = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["query"] == "手写LRU" and "qids" in rec


def test_cli_rag_invalid_budget_fails(mini_db, capsys):
    db_path = mini_db.execute("PRAGMA database_list").fetchone()[2]
    assert S.main(["手写LRU", "--format", "rag", "--db", db_path,
                   "--max-context-chars", "abc"]) == 2
    assert S.main(["手写LRU", "--format", "rag", "--db", db_path,
                   "--max-context-chars", "-5"]) == 2
    assert S.main(["手写LRU", "--format", "rag", "--db", db_path,
                   "--max-answer-chars", "-1"]) == 2


def test_oversample_plan_scales_cap_with_pool():
    """2026-12-22 评审 P1-8：补采上限不能把初始请求截断。

    旧实现的补采循环条件是 `k < VEC_MAX_CANDIDATES`（512），而 RAG 路径 pool=300 时
    初始 k=1200 —— 循环永不进入（死代码），声明的"过采样上限"也被实际取数突破。
    """
    assert S._oversample_plan(10, False) == (10, 10)
    assert S._oversample_plan(10, True) == (40, 512)          # 小 pool：与旧行为一致
    k0, cap = S._oversample_plan(300, True)                    # RAG pool
    assert k0 == 1200 and cap == 2400                          # 不截断初始请求，且留补采余量
    assert cap > k0                                            # 补采循环真的能进
    # 2026-12-22 复核 P2-7：绝对硬顶，CLI --limit 无上界时也不能把 k 放大到全表
    assert S._oversample_plan(5000, True) == (S.VEC_HARD_CAP, S.VEC_HARD_CAP)
    # 2026-12-23 性能评审 P0-2：默认可见性过滤用 ×1.25 起步，补采上限仍按 ×4 口径保留
    assert S._oversample_plan(300, True, S.VEC_OVERSAMPLE_VISIBLE) == (375, 2400)


def _meta_vec_db(n: int, blank: int = 0, position: str = "[]"):
    """带 metadata 的 vec0 表：验证 ×1.25 与补采回退。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT, "
        "qtype TEXT, topic TEXT, difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, "
        "q_key TEXT);"
        "CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);"
        "CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, "
        "mirror_hash TEXT, content TEXT);"
        "CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);"
        f"CREATE VIRTUAL TABLE vec_questions USING vec0(embedding float[{E.DIM}], "
        "topic text, qtype text, difficulty integer, q_key text);")
    for qid in range(1, n + 1):
        a_text = "" if qid <= blank else "答案"
        con.execute(
            "INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, "
            "tags_json, position, quality, q_key) VALUES (?, 'h', ?, ?, '八股', 'A', 2, '[]', ?, '[]', ?)",
            (qid, f"题{qid}", a_text, position, f"h:{qid}"))
        vec = [0.0] * E.DIM
        vec[0], vec[1] = 1.0, qid / (n + 10)
        con.execute(
            "INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
            "VALUES (?,?,?,?,?,?)",
            (qid, sqlite_vec.serialize_float32(vec), "A", "八股", 2, f"h:{qid}"))
    con.commit()
    return con, E, lambda texts: [[1.0] + [0.0] * (E.DIM - 1) for _ in texts]


def test_vector_search_default_filter_uses_125_oversample(monkeypatch):
    """P0-2：只有默认可见性过滤时初始 k=limit×1.25；过滤不足时再按原上限补采。"""
    con, E, fake_embed = _meta_vec_db(500)
    monkeypatch.setattr(E, "embed_texts", fake_embed)
    diag: dict = {}
    try:
        rows = S.vector_search(con, "任意", 300, diagnostics=diag)
    finally:
        con.close()
    assert len(rows) == 300
    assert diag["vec_k"] == 375 and diag["vec_pool_short"] == 0


def test_vector_search_heavy_filter_keeps_x4(monkeypatch):
    """带 position 等后过滤字段时仍从 ×4 起步（与旧行为一致）。"""
    con, E, fake_embed = _meta_vec_db(500, position='["后端"]')
    monkeypatch.setattr(E, "embed_texts", fake_embed)
    diag: dict = {}
    try:
        rows = S.vector_search(con, "任意", 300, position="后端", diagnostics=diag)
    finally:
        con.close()
    assert len(rows) == 300
    assert diag["vec_k"] == 1200


def test_vector_search_125_falls_back_when_hidden_rows_consume_pool(monkeypatch):
    """×1.25 命中后过滤不足时补采循环照常兜底（初始 k 变小不改变最终可得条数）。"""
    con, E, fake_embed = _meta_vec_db(200, blank=30)
    monkeypatch.setattr(E, "embed_texts", fake_embed)
    diag: dict = {}
    try:
        rows = S.vector_search(con, "任意", 50, diagnostics=diag)
    finally:
        con.close()
    assert len(rows) == 50
    assert diag["vec_k"] == 124        # 62 不够 → 翻倍到 124
    assert diag["vec_pool_short"] == 0


def _post_filter_vec_db(n_near_other: int, n_far_match: int):
    """旧 schema 向量表（无 metadata → 全部后过滤）：近处全是别的 topic，远处才是目标 topic。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_text TEXT, a_text TEXT, "
        "qtype TEXT, topic TEXT, difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, "
        "q_key TEXT);"
        "CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);"
        "CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT, "
        "mirror_hash TEXT, content TEXT);"
        "CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT);"
        f"CREATE VIRTUAL TABLE vec_questions USING vec0(embedding float[{E.DIM}]);")

    def vec(first: float, second: float) -> list[float]:
        vals = [0.0] * E.DIM
        vals[0], vals[1] = first, second
        return vals

    qid = 0
    for i in range(n_near_other):
        qid += 1
        con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key) "
                    "VALUES (?, 'h', ?, '答案', '八股', 'B', 3, ?)", (qid, f"近{qid}", f"h:{qid}"))
        con.execute("INSERT INTO vec_questions(rowid, embedding) VALUES (?,?)",
                    (qid, sqlite_vec.serialize_float32(vec(1.0, 0.01 + i / 100000))))
    for i in range(n_far_match):
        qid += 1
        con.execute("INSERT INTO questions(qid, doc_hash, q_text, a_text, qtype, topic, difficulty, q_key) "
                    "VALUES (?, 'h', ?, '答案', '八股', 'A', 3, ?)", (qid, f"远{qid}", f"h:{qid}"))
        con.execute("INSERT INTO vec_questions(rowid, embedding) VALUES (?,?)",
                    (qid, sqlite_vec.serialize_float32(vec(1.0, 0.5 + i / 100000))))
    con.commit()
    return con, E, vec


def test_vector_search_rag_pool_can_grow_beyond_legacy_cap(monkeypatch):
    """RAG 规模（pool=300）下补采必须真的能发生，否则后过滤一重就静默返回 0 条。"""
    con, E, vec = _post_filter_vec_db(1500, 500)
    monkeypatch.setattr(E, "embed_texts", lambda texts: [vec(1.0, 0.0) for _ in texts])
    diag: dict = {}
    try:
        rows = S.vector_search(con, "任意", 300, topic="A", diagnostics=diag)
    finally:
        con.close()
    # 初始 k=1200 只够到 1500 条更近的 B；补采到 2400 才能覆盖到 A。
    assert len(rows) == 300
    assert {r["topic"] for r in rows} == {"A"}
    assert diag["vec_k"] == 2400 and diag["vec_pool_short"] == 0


def test_vector_search_reports_shortfall_in_diagnostics(monkeypatch):
    """候选不够时如实报出缺口，不再静默少给。"""
    con, E, vec = _post_filter_vec_db(30, 2)
    monkeypatch.setattr(E, "embed_texts", lambda texts: [vec(1.0, 0.0) for _ in texts])
    diag: dict = {}
    try:
        rows = S.vector_search(con, "任意", 5, topic="A", diagnostics=diag)
    finally:
        con.close()
    assert len(rows) == 2
    assert diag["vec_pool_short"] == 3
    assert diag["vec_k"] >= 40
