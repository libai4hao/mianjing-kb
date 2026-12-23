# -*- coding: utf-8 -*-
"""verify_ledger 门禁测试（docs/15 §2.2 验收：≥6 条 + 人为故障各自报警）。

覆盖：G1 全覆盖/FAIL/清单/skip_log 豁免、G2 转换链三段（含 350道 ocr_text 回归样本）、
G3 空串口径、G4 vec 缺失 WARN / 不一致 FAIL、G5 台账-磁盘、exit code、G7 文档一致性。
"""
import hashlib
import json
import sqlite3

import pytest
from mianjing_kb import verify_ledger as vl  # noqa: E402
from mianjing_kb.kb import config, db  # noqa: E402

REAL_META = config.META_DIR  # patch 前抓真 schema 路径

MD_A = "题库/综合/甲.md"
MD_B = "题库/综合/乙.md"

OUT_SCHEMA = """
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER,
  q_text TEXT, a_text TEXT, qtype TEXT, conf TEXT, q_norm_hash TEXT, topic TEXT, category TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT,
  mirror_hash TEXT, content TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text);
"""


def _h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


@pytest.fixture()
def mini_env(tmp_path, monkeypatch):
    """迷你双库 + md 树 + 99 区：默认 G1-G5 全 PASS（G4 因无 vec 表为 WARN）。"""
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_dir = corpus / "20-题库MD" / "题库" / "综合"
    src_dir = corpus / "02-Java进阶"
    q99 = corpus / "99-重复文件待删"
    for d in (build, md_dir, src_dir, q99, tmp_path / "meta"):
        d.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")
    monkeypatch.setattr(config, "META_DIR", tmp_path / "meta")

    (src_dir / "甲.pdf").write_bytes(b"jia")
    (src_dir / "乙.pdf").write_bytes(b"yi")
    (q99 / "丙.pdf").write_bytes(b"bing")            # 99 区件，内容 hash 进台账
    (md_dir / "甲.md").write_text("# 甲\n\n什么是 JVM？", encoding="utf-8")
    (md_dir / "乙.md").write_text("# 乙\n\n什么是 MySQL？", encoding="utf-8")

    kb = sqlite3.connect(build / "kb.sqlite")
    kb.row_factory = sqlite3.Row
    kb.executescript((REAL_META / "schema" / "001_init.sql").read_text(encoding="utf-8"))
    kb.executescript((REAL_META / "schema" / "004_questions.sql").read_text(encoding="utf-8"))
    kb.executescript((REAL_META / "schema" / "005_labels_staging.sql").read_text(encoding="utf-8"))
    # 012（T21）：staging 新维度列（mini 库不走 db.connect，手工补）
    for col, decl in (("position", "TEXT"), ("quality", "TEXT"), ("canonical_q", "TEXT"),
                      ("tag_norm_hits", "INTEGER")):
        if not any(r[1] == col for r in kb.execute("PRAGMA table_info(labels_staging)")):
            kb.execute(f"ALTER TABLE labels_staging ADD COLUMN {col} {decl}")
    if not any(r[1] == "topic" for r in kb.execute("PRAGMA table_info(questions)")):
        kb.execute("ALTER TABLE questions ADD COLUMN topic TEXT")   # 006 题级 topic（db.py 同款）
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?)",
               (_h(b"jia"), _h(b"jia") + "0" * 48, "甲.pdf", ".pdf", 3, str(src_dir / "甲.pdf"),
                "02-Java进阶", "classified", "t", "now", "now", None))
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?)",
               (_h(b"yi"), _h(b"yi") + "0" * 48, "乙.pdf", ".pdf", 2, str(src_dir / "乙.pdf"),
                "02-Java进阶", "classified", "t", "now", "now", None))
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?)",
               (_h(b"gone"), _h(b"gone") + "0" * 48, "丙.pdf", ".pdf", 4,
                str(corpus / "03" / "丙.pdf"), "03-数据库", "superseded", "t", "now", "now",
                "converted_to:丙.docx"))                       # 已删 + 留痕 → G5 过
    # 历史裸格式的接替件（T19）：converted_to 只写文件名，按名字解析到这条 rejected 记录
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?)",
               (_h(b"bing-docx"), _h(b"bing-docx") + "0" * 48, "丙.docx", ".docx", 5,
                str(corpus / "03" / "丙.docx"), "03-数据库", "rejected", "t", "now", "now", None))
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?)",
               (_h(b"bing"), _h(b"bing") + "0" * 48, "丙.pdf", ".pdf", 4, str(q99 / "丙.pdf"),
                "99-重复文件待删", "quarantined", "t", "now", "now", None))
    kb.commit()

    out = sqlite3.connect(build / "面经库.db")
    out.row_factory = sqlite3.Row
    out.executescript(OUT_SCHEMA)
    out.execute("INSERT INTO doc_contents (md_rel, doc_hash, mirror_hash, content) VALUES (?,?,?,?)",
                (MD_A, _h(b"jia"), vl.mirror_hash_of(MD_A), "# 甲"))
    out.execute("INSERT INTO doc_contents (md_rel, doc_hash, mirror_hash, content) VALUES (?,?,?,?)",
                (MD_B, _h(b"yi"), vl.mirror_hash_of(MD_B), "# 乙"))
    # P0-1 单身份：md 产物题行也用源 doc_hash（不再挂 md-mirror 身份）
    # G10（2026-12-15）：题行必须带 a_text/qtype，否则迷你库空答案率 100% 会把门禁打 FAIL
    out.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, q_norm_hash, topic) "
                "VALUES (1, ?, 1, '什么是 JVM？', 'JVM 内存区域。', '八股', 'x', 'JVM')", (_h(b"jia"),))
    out.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, q_norm_hash, topic) "
                "VALUES (2, ?, 1, '什么是 MySQL？', 'InnoDB 索引。', '八股', 'y', 'MySQL')", (_h(b"yi"),))
    out.execute("INSERT INTO questions_fts (rowid, q_text, a_text) VALUES (1, '什么是 JVM？', 'JVM 内存区域。')")
    out.execute("INSERT INTO questions_fts (rowid, q_text, a_text) VALUES (2, '什么是 MySQL？', 'InnoDB 索引。')")
    out.commit()

    yield {"corpus": corpus, "build": build, "kb": kb, "out": out,
           "hA": _h(b"jia"), "hB": _h(b"yi")}
    kb.close()
    out.close()


# ---------------- G1 ----------------
def test_g1_pass(mini_env):
    g = vl.g1_coverage(mini_env["kb"], mini_env["out"], {})
    assert g["state"] == "PASS" and g["fails"] == []
    assert g["detail"]["classified"] == 2


def test_g1_survives_kb_without_questions_table(mini_env):
    """缺 questions 表的工作库：三库对账的差额必须是 None，不能拿 None 相减把 G1 打崩。

    2026-12-15 复核：`_count` 缺表时返回 None 是为了"缺表不崩 G1"，但 `delta_questions`
    直接 `n_ledger_q - n_out_q` → TypeError，守卫等于没生效。
    """
    import sqlite3
    kb2 = sqlite3.connect(":memory:")
    kb2.row_factory = sqlite3.Row
    kb2.execute("CREATE TABLE source_documents(doc_hash TEXT, file_name TEXT, dir_path TEXT, "
                "src_path TEXT, category TEXT, ext TEXT, status TEXT)")
    kb2.execute("INSERT INTO source_documents VALUES(?,?,?,?,?,?,?)",
                (mini_env["hA"], "甲.pdf", "02-Java进阶", "", "cat", ".pdf", "classified"))
    g = vl.g1_coverage(kb2, mini_env["out"], {})
    d = g["detail"]["three_db_reconcile"]
    assert d["ledger_questions"] is None and d["delta_questions"] is None
    assert d["retrieval_questions"] == 2
    kb2.close()


def test_g1_reports_stem_fallback_and_borrowed_docs(mini_env):
    """2026-12-10 评审 S4（按推荐先只读评估）：G1 detail 给出同名族兜底与"借用"计数。

    判据不变（仍 PASS/FAIL 照旧），只是把"同名多源下靠同名族才算已覆盖"的文档数摆出来，
    生产上先看这个数再决定要不要把 G1 改成纯按身份校验。
    """
    kb, out = mini_env["kb"], mini_env["out"]
    g0 = vl.g1_coverage(kb, out, {})
    assert g0["detail"]["stem_fallback_docs"] == 2        # 无精确映射 → 两篇都走同名族
    assert g0["detail"]["stem_borrowed_doc"] == 0         # 各自 stem 唯一，没有借用

    # 造一份同名不同源的件：03-数据库/甲.pdf（stem 与 02-Java进阶/甲.pdf 相同）
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, note) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               ("duphash", "duphash" + "0" * 56, "甲.pdf", ".pdf", 3,
                str(mini_env["corpus"] / "03" / "甲.pdf"), "03-数据库", "classified",
                "t", "now", "now", None))
    kb.commit()
    g = vl.g1_coverage(kb, out, {})
    d = g["detail"]
    assert d["stem_borrowed_doc"] == 1                    # 自身无 doc_contents，靠同名族算覆盖
    assert d["stem_borrowed_pass"] == 0                   # 但没有题 → G1 仍 FAIL，不放行
    assert d["stem_borrowed_samples"][0]["rel"] == "03-数据库/甲.pdf"
    assert d["stem_borrowed_samples"][0]["shared_sources"] == 2
    assert g["state"] == "FAIL"                           # 判据未变


def test_g1_fail_and_backfill_plan(mini_env):
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")          # 乙：有 doc 无题
    out.commit()
    g = vl.g1_coverage(mini_env["kb"], out, {})
    assert g["state"] == "FAIL"
    f = [x for x in g["fails"] if x["rel"] == "02-Java进阶/乙.pdf"]
    assert f and f[0]["has_doc_contents"] == "Y" and f[0]["suggest"] == "extract 重跑"


def test_g1_skip_log_exempts(mini_env):
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")
    out.commit()
    skip = {"02-Java进阶/乙.pdf": "garbled"}
    g = vl.g1_coverage(mini_env["kb"], out, skip)
    assert g["state"] == "PASS"
    assert g["detail"]["skipped_by_log"] == 1


# ---------------- G2 ----------------
def test_g2_ocr_text_without_md(mini_env):
    """350道 回归样本：OCR 全文在、md 无 → G2 必须报。"""
    ocr = mini_env["build"] / "ocr_text" / "02-Java进阶"
    ocr.mkdir(parents=True)
    (ocr / "戊.pdf.txt").write_text("===== page 1 =====\nOCR 全文", encoding="utf-8")
    g = vl.g2_chain(mini_env["out"], mini_env["corpus"] / "20-题库MD",
                    mini_env["build"] / "ocr_text", {})
    assert g["state"] == "FAIL"
    assert any(x["kind"] == "ocr_text_no_md" and "戊" in x["rel"] for x in g["fails"])


def test_g2_zero_questions(mini_env):
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")
    out.commit()
    g = vl.g2_chain(out, mini_env["corpus"] / "20-题库MD",
                    mini_env["build"] / "ocr_text", {})
    assert any(x["kind"] == "md_zero_questions" and x["rel"] == MD_B for x in g["fails"])
    # 标 no_question 后豁免
    g2 = vl.g2_chain(out, mini_env["corpus"] / "20-题库MD",
                     mini_env["build"] / "ocr_text", {MD_B: "no_question"})
    assert not any(x.get("rel") == MD_B for x in g2["fails"])


# ---------------- G3 ----------------
def test_g3_empty_topic(mini_env):
    out = mini_env["out"]
    assert vl.g3_topic(out)["state"] == "PASS"
    out.execute("UPDATE questions SET topic='' WHERE qid=1")
    out.commit()
    g = vl.g3_topic(out)
    assert g["state"] == "FAIL" and g["detail"]["empty"] == 1


# ---------------- G4 ----------------
def test_g4_vec_missing_warns(mini_env):
    g = vl.g4_index(mini_env["out"])
    assert g["state"] == "WARN"          # 向量层可选：未建不阻断


def test_g4_vec_mismatch_fails(mini_env):
    out = mini_env["out"]
    out.execute("CREATE TABLE vec_questions(rowid INTEGER PRIMARY KEY)")
    out.execute("INSERT INTO vec_questions (rowid) VALUES (1)")   # 缺 qid=2
    out.commit()
    g = vl.g4_index(out)
    assert g["state"] == "FAIL"
    assert any(x["kind"] == "vec_mismatch" for x in g["fails"])


def test_g4_vec_metadata_pass_and_mismatch():
    """T1：vec0 带 topic/qtype/difficulty 且逐行一致才 PASS；旧表/值不一致都 FAIL。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, topic TEXT, qtype TEXT, difficulty INTEGER, q_key TEXT);"
        "CREATE VIRTUAL TABLE questions_fts USING fts5(q_text);"
        "INSERT INTO questions VALUES (1,'JVM','八股',3,'h:jvm'),"
        "(2,'MySQL','八股',2,'h:mysql'),(3,'Redis','八股',NULL,'h:redis');"
        "INSERT INTO questions_fts(rowid, q_text) VALUES (1,'jvm'),(2,'mysql'),(3,'redis');")
    E.create_vec_table(con)
    for qid, topic, diff, key in ((1, "JVM", 3, "h:jvm"), (2, "MySQL", 2, "h:mysql"),
                                  (3, "Redis", -1, "h:redis")):
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                   "VALUES (?,?,?,?,?,?)",
                    (qid, sqlite_vec.serialize_float32([0.0] * E.DIM), topic, "八股", diff, key))
    con.commit()
    assert vl.g4_index(con)["state"] == "PASS"
    con.execute("UPDATE vec_questions SET topic='Redis' WHERE rowid=1")
    con.commit()
    g = vl.g4_index(con)
    assert g["state"] == "FAIL"
    assert any(x["kind"] == "vec_metadata_mismatch" for x in g["fails"])
    con.close()


def test_g4_external_content_fts_checks_docsize_not_content():
    """P2-1：external content FTS 下 `SELECT rowid FROM questions_fts` 恒等于 questions，
    G4 必须查 questions_fts_docsize 才能发现索引少行。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, a_text TEXT, topic TEXT, qtype TEXT, difficulty INTEGER, q_key TEXT);"
        "CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram',"
        " content='questions', content_rowid='qid');"
        "INSERT INTO questions VALUES (1,'jvm','a','JVM','八股',3,'h:jvm'),(2,'mysql','b','MySQL','八股',2,'h:mysql');"
        "INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1,'jvm','a'),(2,'mysql','b');")
    E.create_vec_table(con)
    for qid, topic, diff, key in ((1, "JVM", 3, "h:jvm"), (2, "MySQL", 2, "h:mysql")):
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                    "VALUES (?,?,?,?,?,?)",
                    (qid, sqlite_vec.serialize_float32([0.0] * E.DIM), topic, "八股", diff, key))
    con.commit()
    assert vl.g4_index(con)["state"] == "PASS"
    con.execute("DELETE FROM questions_fts WHERE rowid=2")   # content 行仍在，索引少一行
    con.commit()
    g = vl.g4_index(con)
    assert g["state"] == "FAIL" and any(x["kind"] == "fts_mismatch" for x in g["fails"])
    con.close()


def test_g4_probe_detects_fts_content_drift_when_rowset_intact():
    """2026-12-23 复核补强：external content 正文已改但索引未重建（docsize 行集不变）也要 FAIL。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, a_text TEXT, topic TEXT, qtype TEXT, difficulty INTEGER, q_key TEXT);"
        "CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram',"
        " content='questions', content_rowid='qid');"
        "INSERT INTO questions VALUES (1,'jvm','a','JVM','八股',3,'h:jvm'),(2,'mysql','b','MySQL','八股',2,'h:mysql');"
        "INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1,'jvm','a'),(2,'mysql','b');")
    E.create_vec_table(con)
    for qid, topic, diff, key in ((1, "JVM", 3, "h:jvm"), (2, "MySQL", 2, "h:mysql")):
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                    "VALUES (?,?,?,?,?,?)",
                    (qid, sqlite_vec.serialize_float32([0.0] * E.DIM), topic, "八股", diff, key))
    con.commit()
    assert vl.g4_index(con)["state"] == "PASS"
    # 只改 questions 正文、不动 FTS：docsize 行集仍相等，integrity-check 不报，靠 MATCH 探针抓
    con.execute("UPDATE questions SET q_text='redis 持久化机制' WHERE qid=1")
    con.commit()
    g = vl.g4_index(con)
    assert g["state"] == "FAIL"
    bad = [x for x in g["fails"] if x["kind"] == "fts_content_mismatch"]
    assert bad and any(s["qid"] == 1 for s in bad[0]["samples"])
    assert g["detail"]["fts_probe_misses"] == 1
    con.close()


def test_g4_probe_is_readonly_safe_on_file_db(tmp_path):
    """verify_ledger CLI 用 mode=ro 打开线上库：G4 抽样探针必须只读可跑、不写库。"""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from mianjing_kb import embed_questions as E

    p = tmp_path / "out.db"
    con = sqlite3.connect(str(p))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript(
        "CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, a_text TEXT, topic TEXT, qtype TEXT, difficulty INTEGER, q_key TEXT);"
        "CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram',"
        " content='questions', content_rowid='qid');"
        "INSERT INTO questions VALUES (1,'jvm','a','JVM','八股',3,'h:jvm'),(2,'mysql','b','MySQL','八股',2,'h:mysql');"
        "INSERT INTO questions_fts(rowid, q_text, a_text) VALUES (1,'jvm','a'),(2,'mysql','b');")
    E.create_vec_table(con)
    for qid, topic, diff, key in ((1, "JVM", 3, "h:jvm"), (2, "MySQL", 2, "h:mysql")):
        con.execute("INSERT INTO vec_questions(rowid, embedding, topic, qtype, difficulty, q_key) "
                    "VALUES (?,?,?,?,?,?)",
                    (qid, sqlite_vec.serialize_float32([0.0] * E.DIM), topic, "八股", diff, key))
    con.commit()
    con.close()
    ro = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
    ro.enable_load_extension(True)
    sqlite_vec.load(ro)
    ro.enable_load_extension(False)
    try:
        g = vl.g4_index(ro)
    finally:
        ro.close()
    assert g["state"] == "PASS"
    assert g["detail"]["fts_probe_checked"] == 2
    assert g["detail"]["fts_probe_misses"] == 0


# ---------------- G8 单身份（P0-1） ----------------
def test_g8_pass_when_single_identity(mini_env):
    g = vl.g8_single_identity(mini_env["out"])
    assert g["id"] == "G8" and g["state"] == "PASS"
    assert g["detail"]["bad_products"] == 0


def test_g8_fails_when_mirror_rows_survive(mini_env):
    """有源回链的产物若还挂着 md-mirror 题行 → 同一原文抽了两遍，必须 FAIL。"""
    out = mini_env["out"]
    out.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, q_norm_hash, topic) "
                "VALUES (3, ?, 1, '什么是 JVM？', 'x', 'JVM')", (vl.mirror_hash_of(MD_A),))
    out.commit()
    g = vl.g8_single_identity(out)
    assert g["state"] == "FAIL"
    assert g["fails"][0]["md"] == MD_A and g["fails"][0]["mirror_rows"] == 1


def test_g8_ignores_orphan_md(mini_env):
    """没有源文档的孤儿 md（doc_hash IS NULL）保留自身身份，不属于双份。"""
    out = mini_env["out"]
    rel = "题库/综合/孤儿.md"
    out.execute("INSERT INTO doc_contents (md_rel, doc_hash, mirror_hash, content) VALUES (?,?,?,?)",
                (rel, None, vl.mirror_hash_of(rel), "# 孤儿"))
    out.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, q_norm_hash, topic) "
                "VALUES (4, ?, 1, '孤儿题', 'z', '综合')", (vl.mirror_hash_of(rel),))
    out.commit()
    assert vl.g8_single_identity(out)["state"] == "PASS"


# ---------------- G10 答案可用性（P1-6） ----------------
def _g10_db(rows):
    """rows: [(qtype, a_text)]"""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, qtype TEXT, a_text TEXT)")
    con.executemany("INSERT INTO questions(qtype, a_text) VALUES(?,?)", rows)
    con.commit()
    return con


def test_g10_pass_when_empty_rate_under_caps():
    con = _g10_db([("八股", None)] + [("八股", "答案")] * 98 + [("HR", None), ("HR", "答案")])
    g = vl.g10_answer_availability(con)
    assert g["id"] == "G10" and g["state"] == "PASS"
    assert g["detail"]["by_qtype"]["HR"]["judged"] is False      # n<50 不单独判定
    con.close()


def test_g10_fails_when_qtype_layer_exceeds_cap():
    con = _g10_db([("八股", None)] * 6 + [("八股", "答案")] * 94)   # 6% > 4.5%，全局 6% < 9%
    g = vl.g10_answer_availability(con)
    assert g["state"] == "FAIL"
    assert g["fails"][0]["scope"] == "qtype=八股" and g["fails"][0]["max"] == 0.045
    con.close()


def test_g10_counts_whitespace_only_answer_as_empty():
    """`a_text="\n\n"` 在 SQLite 的 `TRIM(a_text)` 下不算空（默认只去空格）。

    旧判据因此漏掉"只有换行的空壳"：生产库实测 1,017 → 1,226 行，八股分层 0.012 → 0.0306。
    判据改成显式空白字符集后必须算成空——否则门禁看不见、补答也永远选不到（docs/70 §七）。
    """
    con = _g10_db([("八股", "\n\n")] * 6 + [("八股", "答案")] * 94)
    g = vl.g10_answer_availability(con)
    assert g["detail"]["by_qtype"]["八股"]["empty"] == 6
    assert g["state"] == "FAIL"
    con.close()


def test_g10_fails_on_global_rate():
    con = _g10_db([("其它", None)] * 20 + [("其它", "答案")] * 180)   # 10% > 9% 全局
    g = vl.g10_answer_availability(con)
    assert g["state"] == "FAIL" and g["fails"][0]["scope"] == "全局"
    con.close()


def test_g10_excludes_rejected_rows_even_without_record_status():
    """没有 `record_status` 的库（如检索库 `面经库.db`）靠 `answer_state` 做发布池过滤。

    2026-12-18 口径修正：`rejected`/`toc_noise` 被检索隐藏，不得计入分母；
    20 条驳回空答案只进 `detail.excluded`，判定只看剩下 80 条有答案的行 → PASS。
    """
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, qtype TEXT, a_text TEXT, "
                "answer_state TEXT DEFAULT '')")
    con.executemany("INSERT INTO questions(qtype,a_text,answer_state) VALUES(?,?,?)",
                    [("八股", None, "rejected")] * 20 + [("八股", "答案", "ok")] * 80)
    g = vl.g10_answer_availability(con)
    assert g["state"] == "PASS"
    assert g["detail"]["by_qtype"]["八股"]["questions"] == 80
    assert g["detail"]["excluded"] == {"rows": 20, "empty": 20}
    con.close()


def test_g10_skips_when_table_missing():
    con = sqlite3.connect(":memory:")
    g = vl.g10_answer_availability(con)
    assert g["state"] == "SKIP"                                   # 缺表不伪造 PASS
    con.close()


def _g10_src_db(rows):
    """rows: [(qtype, a_text, answer_source)]；旧库由调用方自己建不带 answer_source 的表。"""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, qtype TEXT, a_text TEXT, "
                "answer_source TEXT)")
    con.executemany("INSERT INTO questions(qtype, a_text, answer_source) VALUES(?,?,?)", rows)
    con.commit()
    return con


def test_g10_passes_when_source_column_present_and_clean():
    con = _g10_src_db([("八股", "答案", "")] * 90 + [("八股", "答案", "llm")] * 9
                      + [("八股", "答案", "llm_unverified")])
    g = vl.g10_answer_availability(con)
    assert g["state"] == "PASS"
    assert g["detail"]["by_source"]["llm_unverified"] == 1
    assert g["detail"]["source_detail"]["unverified_ratio"] == 0.01
    con.close()


def test_g10_warns_when_unverified_ratio_too_high():
    """未复核补答铺开而没人复核 → WARN（不阻断），提醒安排 --accept。"""
    con = _g10_src_db([("八股", "答案", "")] * 70 + [("八股", "答案", "llm_unverified")] * 30)
    g = vl.g10_answer_availability(con)
    assert g["state"] == "WARN" and not g["fails"]
    assert g["detail"]["warnings"][0]["kind"] == "unverified_backfill_ratio"
    con.close()


def test_g10_records_refused_ratio_without_extra_threshold():
    """拒答行本身没有答案，占比已被空答案分层阈值覆盖：只记读数，不再叠一条告警。

    首版曾给拒答率设 0.10 软阈值，实测任何触发它的数据都必然先撞上 4.5% 的八股硬线
    （拒答率 ≤ 空答案率），属重复判据。
    """
    con = _g10_src_db([("八股", "答案", "llm")] * 88 + [("八股", "", "llm_refused")] * 12)
    g = vl.g10_answer_availability(con)
    assert g["state"] == "FAIL"
    assert {f["scope"] for f in g["fails"]} == {"全局", "qtype=八股"}
    assert g["detail"]["source_detail"]["refused_ratio"] == 0.12
    assert not g["detail"]["warnings"]
    con.close()


def test_g10_fails_when_unverified_row_has_no_answer():
    """`llm_unverified` 却是空答案 = 写库逻辑矛盾，属于硬失败。"""
    con = _g10_src_db([("八股", "答案", "")] * 99 + [("八股", "", "llm_unverified")])
    g = vl.g10_answer_availability(con)
    assert g["state"] == "FAIL"
    assert g["fails"][0]["scope"] == "answer_source=llm_unverified"
    con.close()


def test_g10_tolerates_old_db_without_source_column():
    """旧库没 answer_source 列：只记 why，不因缺列改判定、也不伪造读数。"""
    con = _g10_db([("八股", None)] + [("八股", "答案")] * 98)
    g = vl.g10_answer_availability(con)
    assert g["state"] == "PASS"
    assert "why" in g["detail"]["source_detail"]
    con.close()


def _g10_status_db(rows):
    """rows: [(qtype, a_text, answer_state, record_status)]，模拟事实源 kb.sqlite 的双写列。"""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, qtype TEXT, a_text TEXT, "
                "answer_state TEXT, record_status TEXT)")
    con.executemany("INSERT INTO questions(qtype, a_text, answer_state, record_status) "
                    "VALUES(?,?,?,?)", rows)
    con.commit()
    return con


def test_g10_fails_when_record_status_inconsistent_with_answer_state():
    """事实源上 answer_state=rejected/toc_noise 却仍 record_status=active → 硬 FAIL。"""
    out = _g10_db([("八股", "答案")] * 100)
    kb = _g10_status_db([("八股", "答案", "ok", "active")] * 100
                        + [("八股", "", "rejected", "active"),
                           ("八股", "", "toc_noise", "active")])
    g = vl.g10_answer_availability(out, kb_conn=kb)
    assert g["state"] == "FAIL"
    hit = [f for f in g["fails"] if f.get("scope") == "record_status"]
    assert hit and hit[0]["count"] == 2 and hit[0]["sample_qids"] == [101, 102]
    assert g["detail"]["status_consistency"]["should_be_excluded"] == 2
    out.close()
    kb.close()


def test_g10_warns_on_excluded_rows_whose_state_is_no_longer_noise():
    """反向遗留（已 excluded 但状态已不是噪声）只 WARN 报数，不自动复活也不阻断。"""
    out = _g10_db([("八股", "答案")] * 100)
    kb = _g10_status_db([("八股", "答案", "ok", "active")] * 100
                        + [("八股", "答案", "ok", "excluded")])
    g = vl.g10_answer_availability(out, kb_conn=kb)
    assert g["state"] == "WARN" and not g["fails"]
    assert g["detail"]["status_consistency"]["excluded_but_state_ok"] == 1
    assert g["detail"]["warnings"][-1]["kind"] == "record_status_excluded_but_state_ok"
    out.close()
    kb.close()


def test_g10_ignores_missing_record_status_columns_on_kb():
    """旧事实源没有 record_status 列：状态一致性检查报 unsupported，不改判定。"""
    out = _g10_db([("八股", "答案")] * 100)
    kb = _g10_db([("八股", "答案")] * 100)
    g = vl.g10_answer_availability(out, kb_conn=kb)
    assert g["state"] == "PASS"
    assert g["detail"]["status_consistency"]["supported"] is False
    out.close()
    kb.close()


# ---------------- G5 ----------------
def test_g5_src_missing_and_orphan_99(mini_env):
    kb = mini_env["kb"]
    kb.execute("UPDATE source_documents SET src_path='不存在.pdf' WHERE file_name='甲.pdf'")
    kb.commit()
    (mini_env["corpus"] / "99-重复文件待删" / "孤儿.pdf").write_bytes(b"orphan")
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    assert g["state"] == "FAIL"
    kinds = {x["kind"] for x in g["fails"]}
    assert "classified_src_missing" in kinds and "orphan_in_99" in kinds


def test_g5_converted_to_exempts(mini_env):
    """superseded 在正式区 + note 有留痕（converted_to / review_cli 退役）→ 合法；
    note 清空 → FAIL（真孤儿：标退役却无任何记录）。"""
    kb = mini_env["kb"]
    p = mini_env["corpus"] / "02-Java进阶" / "丙.pdf"
    p.write_bytes(b"bing2")
    kb.execute("UPDATE source_documents SET src_path=? WHERE file_name='丙.pdf'", (str(p),))
    kb.commit()
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    assert not any(x["kind"] == "superseded_not_quarantined" for x in g["fails"])
    kb.execute("UPDATE source_documents SET note=NULL WHERE file_name='丙.pdf'")
    kb.commit()
    g2 = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    assert any(x["kind"] == "superseded_not_quarantined" for x in g2["fails"])


def test_g5_retire_log_exempts_mirror(mini_env):
    """退役 md 镜像进 99 区：台账不登记派生件，retire_log 有记录即合法（v1.0/v2.0 口径）。"""
    q99 = mini_env["corpus"] / "99-重复文件待删"
    (q99 / "旧镜像.md").write_text("x", encoding="utf-8")
    rl = mini_env["build"] / "retire_log.csv"
    rl.write_text("t1,retire 旧镜像,旧镜像.md,99-重复文件待删\\旧镜像.md",
                  encoding="utf-8-sig")
    g = vl.g5_disk(mini_env["kb"], mini_env["corpus"], mini_env["build"])
    assert not any(x["kind"] == "orphan_in_99" for x in g["fails"])


# ---------------- G6 ----------------
def test_g6_skip_and_pass_and_fail(mini_env):
    kb = mini_env["kb"]
    # staging 空 → SKIP
    g = vl.g6_label(kb)
    assert g["state"] == "SKIP"
    # 合格打标 → PASS（先给 kb.questions 插基线 topic 行，防漂移软指标误触发）
    kb.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
               "q_norm_hash, simhash, span_start, span_end, topic, extracted_at) VALUES "
               "(1,'h1',1,'什么是JVM？','','八股','high','x','y',0,0,1,'JVM','now')")
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(1,'JVM','八股',3,'[\"类加载\"]','p','m',0,1,1,'now')")
    kb.commit()
    g2 = vl.g6_label(kb)
    assert g2["state"] == "PASS" and g2["detail"]["ok_rate"] == 1.0
    # schema 不合格（qtype 越枚举 + difficulty 越界 + tags 非 JSON）→ FAIL
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(2,'','玄学',9,'oops','p','m',0,1,1,'now')")
    kb.commit()
    g3 = vl.g6_label(kb)
    assert g3["state"] == "FAIL"
    assert g3["detail"]["ok_rate"] == 0.5          # 1/2 合格 < 0.95
    assert any(f.get("kind") == "schema_ok_rate" for f in g3["fails"])


def test_g6_extended_dims_coverage_and_validation(mini_env):
    """T21：position/quality/canonical_q 有值时校验枚举与长度；覆盖率进 detail，不误伤历史行。"""
    kb = mini_env["kb"]
    for qid in range(1, 21):
        kb.execute(
            "INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, position, quality, "
            "canonical_q, tag_norm_hits, provider, model, redacted, latency_ms, tokens, labeled_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (qid, "JVM", "八股", 3, '["类加载"]', '["后端"]', '["重复"]',
             "JVM 类加载过程是什么", 1 if qid <= 5 else 0, "p", "m", 0, 1, 1, "now"))
    kb.commit()
    g = vl.g6_label(kb)
    assert g["state"] == "PASS"
    cov = g["detail"]["coverage"]
    assert cov["canonical_q"] == 1.0 and cov["position"] == 1.0 and cov["quality"] == 1.0
    assert g["detail"]["tag_norm_hits"] == 5

    # 2/20 违法 → ok_rate 0.9 < 0.95 FAIL，且 bad_fields 标明具体维度
    kb.execute("UPDATE labels_staging SET position='[\"火星\"]' WHERE qid=1")
    kb.execute("UPDATE labels_staging SET canonical_q=? WHERE qid=2", ("长" * 70,))
    kb.commit()
    g2 = vl.g6_label(kb)
    assert g2["state"] == "FAIL"
    fields = {f for row in g2["fails"] if "bad_fields" in row for f in row["bad_fields"]}
    assert {"position", "canonical_q"} <= fields


def test_g6_first_batch_no_drift_warn(mini_env, monkeypatch):
    """F8/bug1：首批打标（questions 现有 topic 全空=无基线）不得因 drift 误报。

    原实现 drift 基线=questions 现有非空 topic，首批打标前必空 → 所有 topic 都算
    "新主题" → drift=1.0 必 WARN。无基线时漂移指标无意义，应跳过并留痕。
    批次三 R2 后该分支仅在词表不可用（topic_vocab 空）时可达——monkeypatch 模拟。

    2026-12-10 评审 S3 收紧：词表不可用时 G6 不能再给 PASS（词表外校验整段失效，
    drift 退回 questions 分布无判别力），改为 FAIL + `vocab_unavailable`；F8 的
    "首批不误报 drift" 仍然成立（ratio=0.0、baseline=none(首批)）。
    """
    monkeypatch.setattr(vl, "topic_vocab", lambda: ())
    kb = mini_env["kb"]
    kb.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
               "q_norm_hash, simhash, span_start, span_end, topic, extracted_at) VALUES "
               "(1,'h1',1,'什么是JVM？','','八股','high','x','y',0,0,1,'','now')")
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(1,'JVM','八股',3,'[\"类加载\"]','p','m',0,1,1,'now')")
    kb.commit()
    g = vl.g6_label(kb)
    assert g["state"] == "FAIL"
    assert any(f.get("kind") == "vocab_unavailable" for f in g["fails"])
    assert g["detail"]["new_topic_ratio"] == 0.0
    assert g["detail"].get("drift_baseline") == "none(首批)"


def test_g6_drift_vocab_baseline(mini_env, monkeypatch):
    """批次三 R2：词表非空 → drift 基线=词表——词表外主题算漂移（捕捉 prompt 锁失败）。"""
    monkeypatch.setattr(vl, "topic_vocab", lambda: ("JVM", "Redis", "其他"))
    kb = mini_env["kb"]
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(1,'JVM','八股',3,'[]','p','m',0,1,1,'now'),"
               "(2,'玄学','八股',3,'[]','p','m',0,1,1,'now'),"
               "(3,'怪谈','八股',3,'[]','p','m',0,1,1,'now')")
    kb.commit()
    g = vl.g6_label(kb)
    assert g["detail"]["drift_baseline"] == "vocab"
    assert g["state"] == "WARN"                    # 2/3 词表外 > 0.15
    # 全部落回词表内 → 漂移归零
    kb.execute("UPDATE labels_staging SET topic='Redis' WHERE qid IN (2,3)")
    kb.commit()
    g2 = vl.g6_label(kb)
    assert g2["state"] == "PASS" and g2["detail"]["new_topic_ratio"] == 0.0


# ---------------- main / exit code ----------------
def test_main_exit_codes(mini_env, capsys):
    assert vl.main([]) == 0                       # 干净环境（G4 WARN 不阻断）
    capsys.readouterr()                            # 清第一次输出，避免两段 JSON 叠加
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")
    out.commit()
    assert vl.main([]) == 1                       # 硬门禁 FAIL → 非 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["verdict"] == "FAIL" and "G1" in summary["hard_fail"]
    # 门禁即清单：backfill_plan.csv 已产出
    plan = (mini_env["build"] / "backfill_plan.csv").read_text(encoding="utf-8-sig")
    assert "02-Java进阶/乙.pdf" in plan


# ---------------- G7 ----------------
def test_g7_docs_warns(tmp_path):
    (tmp_path / "README.md").write_text(
        "# t\n\n- tests/                    36 个用例\n\n"
        "- docs/  方案与决策（00 决策记录 ~ 16 复核）\n\n"
        "## 尚未实现\n\n- `verify_ledger.py`（G1-G7 门禁）未落地；\n\n## 下一节\n",
        encoding="utf-8")
    (tmp_path / "mianjing_kb").mkdir()
    (tmp_path / "mianjing_kb" / "verify_ledger.py").write_text("", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "17-审核.md").write_text("x", encoding="utf-8")
    g = vl.g7_docs(tmp_path, actual_tests=99)
    assert g["state"] == "WARN"
    kinds = {x["kind"] for x in g["fails"]}
    # README 锚点判据仍生效（锚点存在时）；M26 起 doc_audit 的问题也进 G7
    assert {"tests_count_stale", "unimplemented_listed_but_exists", "docs_index_stale"} <= kinds
    assert any(k.startswith("doc_audit:") for k in kinds)
    assert g["detail"]["doc_audit_issues"] > 0


def test_g7_delegates_to_doc_audit_on_real_repo():
    """M26：真实仓库上 G7 必须与 `python -m mianjing_kb.doc_audit` 同结论（单一来源）。"""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    g = vl.g7_docs(repo, actual_tests=0)
    assert g["state"] == "PASS"
    assert g["detail"]["doc_audit_issues"] == 0
    # 历史/一次性文档归档到 docs/archive/ 后，docs/*.md 基线约 56 份
    assert g["detail"]["doc_audit_docs"] >= 50


# ---- 批次二 G3：G6b 金标抽检门禁（docs/15 G6 规格"抽检准确率 ≥0.8"自动化）----

def _golden_db(tmp_path):
    from mianjing_kb.kb import db as kbdb
    return kbdb.connect(tmp_path / "kb.sqlite")     # 全迁移：labels_staging + golden_labels


def _pair(conn, i: int, gold: str = "JVM", pred=None):
    """插一对金标 + staging 行（q_norm_hash=gh{i}）；pred=None 表示标注与金标一致。

    候选 #60 后 G6b 只计 merge 合格样本：staging 行必须有当前 questions 行
    （qid + q_norm_hash 都对得上），否则不算抽检样本。
    """
    h = f"gh{i}"
    conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                 "VALUES (?,?,?, 'now')", (h, f"题{i}", gold))
    conn.execute("INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm, simhash, "
                 "span_start, span_end, q_norm_hash, extracted_at) "
                 "VALUES(?,?,?,?,?,?,?,?,?, 'now')",
                 (1000 + i, "d" * 16, i, f"题{i}", f"题{i}", 0, 0, 1, h))
    conn.execute("INSERT INTO labels_staging(qid, q_norm_hash, topic, qtype, difficulty, "
                 "tags, provider, model, redacted, latency_ms, tokens, labeled_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'now')",
                 (1000 + i, h, gold if pred is None else pred,
                  "八股", 3, "[]", "local", "m", 0, 1, 10))


def test_g6b_skip_no_golden(tmp_path):
    conn = _golden_db(tmp_path)
    g = vl.g6b_golden(conn)
    assert g["state"] == "SKIP"
    conn.close()


def test_g6b_warn_small_sample(tmp_path):
    """matched < 20 → WARN（样本不足，未判；不挡 merge，但不再静默 SKIP）。"""
    conn = _golden_db(tmp_path)
    for i in range(5):
        _pair(conn, i)
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["state"] == "WARN" and g["detail"]["matched"] == 5
    assert "样本不足" in g["detail"]["note"]
    conn.close()


def test_g6b_warn_no_overlap(tmp_path):
    """金标与 staging 零交集也是 WARN，不能读成"通过"。"""
    conn = _golden_db(tmp_path)
    for i in range(25):
        conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                     "VALUES (?,?,?, 'now')", (f"only{i}", f"题{i}", "JVM"))
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["state"] == "WARN" and g["detail"]["matched"] == 0
    conn.close()


def test_g6b_falls_back_to_questions_after_merge(tmp_path):
    """merge 清空 staging 后，金标仍应按 questions 的最终标签判 —— 否则门禁建好即失效。"""
    conn = _golden_db(tmp_path)
    for i in range(50):
        h = f"q{i}"
        conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                     "VALUES (?,?,?, 'now')", (h, f"题{i}", "JVM"))
        conn.execute("INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm, simhash, "
                     "span_start, span_end, q_norm_hash, topic, extracted_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (2000 + i, "d" * 16, i, f"题{i}", f"题{i}", 0, 0, 1, h, "JVM", "now"))
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["state"] == "PASS" and g["detail"]["source"] == "questions"
    assert g["detail"]["matched"] == 50
    conn.execute("UPDATE questions SET topic='数据库' WHERE qid < 2012")
    conn.commit()
    g2 = vl.g6b_golden(conn)
    assert g2["state"] == "FAIL" and g2["detail"]["topic_acc"] == 0.76
    conn.close()


def test_g6b_family_acc_is_reported_but_not_gated(tmp_path):
    """粗细口径只作参考：gold=消息队列、pred=RabbitMQ 时 exact=0（门禁 FAIL），family=1.0。

    2026-11-24 code review P2-5：族谱等价会把"粗粒度对"掩盖成"对"，
    所以门禁只认字面准确率，family 口径单列在 detail 里供人判断。
    """
    conn = _golden_db(tmp_path)
    for i in range(50):
        _pair(conn, i, gold="消息队列", pred="RabbitMQ")
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["detail"]["topic_acc"] == 0.0
    assert g["detail"]["topic_acc_family"] == 1.0
    assert g["state"] == "FAIL"
    conn.close()


def test_g6b_conflict_sensitivity_is_separate_from_gate(tmp_path):
    """docs/68 §9.9 C：同 hash 分叉组单报敏感性，不参与门禁判定。

    分叉组里的金标"取哪份拷贝"决定对错，剔掉后的读数只作参考；
    主读数与 PASS/FAIL 仍按全样本，避免用剔样本把 FAIL 洗成 PASS。
    """
    conn = _golden_db(tmp_path)
    for i in range(50):
        _pair(conn, i)                 # 50 条全对 → 主读数 1.0
    # qid 3000/3001 同 hash：一份 JVM、一份 数据库 → 分叉组；金标只对最小 qid 那行成立
    h = "conflict-hash"
    conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                 "VALUES (?,?,?, 'now')", (h, "题x", "JVM"))
    for qid, topic in ((3000, "数据库"), (3001, "JVM")):
        conn.execute("INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm, simhash, "
                     "span_start, span_end, q_norm_hash, topic, extracted_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?, 'now')",
                     (qid, "d" * 16, qid, "题x", "题x", 0, 0, 1, h, topic))
    conn.commit()
    g = vl.g6b_golden(conn)
    d = g["detail"]
    assert d["hash_conflict"] >= 1
    assert d["matched"] == 51 and d["topic_acc"] == round(50 / 51, 4)   # 主读数含分叉组
    sens = d["topic_acc_sensitivity"]
    assert sens["excluded"] == 1 and sens["n"] == 50 and sens["topic_acc"] == 1.0
    conn.close()


def test_g6b_pass_and_fail(tmp_path):
    """50 matched：全对 PASS；12 题标错 → 0.76 FAIL + weak_topics + 混淆矩阵。"""
    conn = _golden_db(tmp_path)
    for i in range(50):
        _pair(conn, i)
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["state"] == "PASS" and g["detail"]["topic_acc"] == 1.0
    assert g["detail"]["weak_topics"] == []
    for i in range(12):
        conn.execute("UPDATE labels_staging SET topic='数据库' WHERE qid=?", (1000 + i,))
    conn.commit()
    g2 = vl.g6b_golden(conn)
    assert g2["state"] == "FAIL" and g2["detail"]["topic_acc"] == 0.76
    assert g2["detail"]["weak_topics"] == ["JVM"]
    assert g2["detail"]["matrix"]["JVM"] == {"数据库": 12, "JVM": 38}
    conn.close()


def test_g6b_excludes_identity_unbound_staging_rows(tmp_path):
    """#60：孤儿 staging 行（qid 不在 questions / hash 不符 / pending）不得给准确率凑分。

    50 对合格样本准确率 0.70（应 FAIL），25 条全对的孤儿行不能把它抬过 0.8。
    """
    conn = _golden_db(tmp_path)
    for i in range(50):
        _pair(conn, i, pred="JVM" if i < 35 else "MySQL")
    for i in range(50, 75):                     # 孤儿：只有 staging + golden，无 questions
        h = f"gh{i}"
        conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                     "VALUES (?,?,?, 'now')", (h, f"题{i}", "JVM"))
        conn.execute("INSERT INTO labels_staging(qid, q_norm_hash, topic, qtype, difficulty, "
                     "tags, provider, model, redacted, latency_ms, tokens, labeled_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'now')",
                     (1000 + i, h, "JVM", "八股", 3, "[]", "local", "m", 0, 1, 10))
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["detail"]["matched"] == 50         # 孤儿行不计
    assert g["detail"]["topic_acc"] == 0.7
    assert g["state"] == "FAIL"
    conn.close()


def test_g6b_excludes_pending_and_disagree_rows(tmp_path):
    """#60：pending/disagree 行不参与 merge，也不得参与 G6b 评分。"""
    conn = _golden_db(tmp_path)
    for i in range(50):
        _pair(conn, i)
    conn.execute("UPDATE labels_staging SET review_state='pending' WHERE qid=1000")
    conn.execute("UPDATE labels_staging SET review_state='disagree' WHERE qid=1001")
    conn.commit()
    g = vl.g6b_golden(conn)
    assert g["detail"]["matched"] == 48
    conn.close()


def test_g6b_union_source_keeps_full_sample(tmp_path):
    """staging 碰巧含 1 条金标题时，n 不能塌到 1（docs/68 §6.3④）。

    旧实现"staging 有交集就用 staging"：一个重标批次只要命中一条金标题，门禁就从
    全量样本退化成个位数 → WARN → 静默失效。现在按 hash 取并集、同 hash 优先 staging。
    """
    conn = _golden_db(tmp_path)
    for i in range(50):
        h = f"u{i}"
        conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at) "
                     "VALUES (?,?,?, 'now')", (h, f"题{i}", "JVM"))
        conn.execute("INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm, simhash, "
                     "span_start, span_end, q_norm_hash, topic, extracted_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (3000 + i, "d" * 16, i, f"题{i}", f"题{i}", 0, 0, 1, h, "JVM", "now"))
    conn.execute("INSERT INTO labels_staging(qid, q_norm_hash, topic, qtype, difficulty, "
                 "tags, provider, model, redacted, latency_ms, tokens, labeled_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'now')",
                 (3000, "u0", "数据库", "八股", 3, "[]", "local", "m", 0, 1, 10))
    conn.commit()
    g = vl.g6b_golden(conn)
    d = g["detail"]
    assert d["matched"] == 50
    assert d["source"] == "staging+questions"
    assert d["n_staging"] == 1 and d["n_questions"] == 50
    assert d["topic_acc"] == 0.98          # 只有 u0 按 staging 的新标签判错
    assert g["state"] == "PASS"
    conn.close()


def test_g6b_dual_weak_thresholds_and_ci(tmp_path):
    """weak_topics@5 与 weak_topics_strict@8 双报；detail 带区间与 provisional。"""
    conn = _golden_db(tmp_path)
    for i in range(10):                    # JVM 10 条全错 → 两个门槛都报
        _pair(conn, i, gold="JVM", pred="数据库")
    for i in range(10, 16):                # MySQL 6 条错 3 → 只进 @5
        _pair(conn, i, gold="MySQL", pred="数据库" if i < 13 else "MySQL")
    for i in range(16, 50):                # Redis 34 条全对
        _pair(conn, i, gold="Redis", pred="Redis")
    conn.commit()
    d = vl.g6b_golden(conn)["detail"]
    assert d["matched"] == 50
    assert d["weak_topics"] == ["JVM", "MySQL"]
    assert d["weak_topics_strict"] == ["JVM"]
    assert d["weak_min_n"] == {"base": 5, "strict": 8}
    detail = {x["topic"]: x for x in d["weak_topics_detail"]}
    assert detail["JVM"]["n"] == 10 and detail["JVM"]["acc_exact"] == 0.0
    assert detail["MySQL"]["n"] == 6 and detail["MySQL"]["acc_exact"] == 0.5
    assert "acc_family" in detail["JVM"]
    assert "topic_acc_upper95" in d and "provisional" in d
    conn.close()


def test_g6b_bias_check_flags_anchoring(tmp_path):
    """非盲标 agree 率显著高于盲标一致率 → bias_detected + acc_corrected（docs/68 §6.3⑤）。"""
    conn = _golden_db(tmp_path)

    def _row(i, pred, verdict, blind):
        h = f"b{i}"
        conn.execute("INSERT INTO golden_labels(q_norm_hash, q_text, topic_gold, created_at, "
                     "sample_source, verdict, blind) "
                     "VALUES (?,?,?, 'now', 'questions_export', ?, ?)",
                     (h, f"题{i}", "JVM", verdict, blind))
        conn.execute("INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm, simhash, "
                     "span_start, span_end, q_norm_hash, topic, extracted_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (4000 + i, "d" * 16, i, f"题{i}", f"题{i}", 0, 0, 1, h, pred, "now"))

    for i in range(20):                    # 盲标：一半对一半错 → p_blind=0.5
        _row(i, "JVM" if i < 10 else "数据库", "gold", 1)
    for i in range(20, 40):                # 非盲标全 agree → a_nb=1.0
        _row(i, "JVM", "agree", 0)
    for i in range(40, 50):                # 历史行：直接填 gold
        _row(i, "JVM", "gold", 0)
    conn.commit()
    g = vl.g6b_golden(conn)
    d = g["detail"]
    assert d["matched"] == 50
    assert d["bias"]["n_blind"] == 20 and d["bias"]["acc_blind"] == 0.5
    assert d["bias"]["n_verdict"] == 20 and d["bias"]["acc_agree"] == 1.0
    assert d["bias"]["bias_detected"] is True
    # 命中 40（10 盲标对 + 20 agree + 10 历史），扣掉漏判 0.5×20=10 → 30/50
    assert d["bias"]["acc_corrected"] == 0.6
    assert d["provisional"] is True
    assert g["state"] == "PASS"            # 门禁仍判 topic_acc=0.8，不新增 FAIL
    conn.close()


def test_g5_legacy_bare_same_name_multiple_candidates_is_ambiguous(mini_env):
    """裸 converted_to:同名.docx 若在库里有多条同名记录，不能挑一条合格的就算 PASS。"""
    kb = mini_env["kb"]
    for d, st in (("08-前端", "classified"), ("09-其他", "classified")):
        (mini_env["corpus"] / d).mkdir(parents=True, exist_ok=True)
        (mini_env["corpus"] / d / "同名.docx").write_bytes(b"x")
        kb.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
            "dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"dup{d[:2]}".ljust(16, "0"), "0" * 64, "同名.docx", ".docx", 1,
             str(mini_env["corpus"] / d / "同名.docx"), d, st, "t", "now", "now", None))
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("eeeeeeeeeeeeeeee", "0" * 64, "己.doc", ".doc", 4,
         str(mini_env["corpus"] / "03" / "己.doc"), "03-数据库", "superseded", "t", "now", "now",
         "converted_to:同名.docx"))
    kb.commit()
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    fails = [f for f in g["fails"] if f["kind"] == "converted_target_missing"]
    assert g["state"] == "FAIL"
    assert any(f.get("why") == "ambiguous" for f in fails)


def test_g5_new_converted_note_requires_target_record(mini_env):
    """新格式 converted_to:<dir>/<name>#<hash> 必须能解析到一条未退役的后继记录。"""
    kb = mini_env["kb"]
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("deadbeefdeadbeef", "0" * 64, "丁.doc", ".doc", 4, str(mini_env["corpus"] / "03" / "丁.doc"),
         "03-数据库", "superseded", "t", "now", "now",
         "converted_to:03-数据库/丁.docx#abcd1234 | needs_convert"))
    kb.commit()
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    assert g["state"] == "FAIL"
    assert any(f["kind"] == "converted_target_missing" for f in g["fails"])



# ---------------- T19：历史裸 converted_to ----------------
def test_g5_legacy_bare_converted_to_without_target_fails(mini_env):
    """历史裸格式 converted_to:丙.docx 不再被跳过：找不到后继记录必须 FAIL。"""
    kb = mini_env["kb"]
    kb.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("feedfacefeedface", "0" * 64, "戊.doc", ".doc", 4,
         str(mini_env["corpus"] / "03" / "戊.doc"), "03-数据库", "superseded", "t", "now", "now",
         "converted_to:根本没有这个.docx"))
    kb.commit()
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    fails = [f for f in g["fails"] if f["kind"] == "converted_target_missing"]
    assert g["state"] == "FAIL"
    assert fails and fails[0]["legacy"] is True
    assert fails[0]["target"]["name"] == "根本没有这个.docx"
    assert g["detail"]["legacy_converted_checked"] >= 2      # 夹具里的丙 + 本测试的戊


def test_audit_converted_reports_unresolved_and_legacy(mini_env):
    """`--audit-converted` 的底层盘点：逐行给出 targets / resolved / legacy。"""
    kb = mini_env["kb"]
    kb.execute(
        "UPDATE source_documents SET note='converted_to:也没有这个.docx' "
        "WHERE file_name='丙.pdf' AND status='superseded'")
    kb.commit()
    rows = vl.audit_converted(kb)
    bad = [r for r in rows if not r["resolved"]]
    assert bad and bad[0]["rel"] == "03-数据库/丙.pdf"
    assert bad[0]["legacy"] is True and bad[0]["no_target"] is False


def test_audit_converted_cli_exit_code_only_counts_real_targets(tmp_path, monkeypatch, capsys):
    """99 区里"从未写过 converted_to"的 superseded 行不该让审计退 1（它们本来就没后继）；
    只有"写了目标却解析不到"才是真问题。"""
    import json as _json
    db_path = tmp_path / "kb.sqlite"
    conn = db.connect(db_path)
    for h, name, status_, note in (("aa" * 8, "a.pdf", "superseded", "duplicate"),
                                   ("bb" * 8, "b.doc", "superseded", "converted_to:没有.docx")):
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path,"
            " dir_path, status, batch_id, first_seen_at, last_seen_at, note) VALUES"
            " (?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, "0" * 64, name, ".pdf", 1, str(tmp_path / name), "99-重复文件待删", status_,
             "t", "now", "now", note))
    conn.commit()
    conn.close()
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "BUILD_DIR", tmp_path)
    monkeypatch.setattr(config, "CORPUS_ROOT", tmp_path)
    monkeypatch.setattr(config, "QUESTION_MD_DIR", tmp_path)
    from mianjing_kb import verify_ledger as vl
    assert vl.main(["--audit-converted"]) == 1          # b.doc 写了目标却解析不到
    out = _json.loads(capsys.readouterr().out)
    assert out["superseded_rows"] == 2
    assert out["unresolved_with_target"] == 1 and out["no_target_rows"] == 1

    conn = db.connect(db_path, create=False)            # 把 b.doc 也改成无目标，应放行
    conn.execute("UPDATE source_documents SET note='duplicate' WHERE doc_hash=?", ("bb" * 8,))
    conn.commit()
    conn.close()
    assert vl.main(["--audit-converted"]) == 0
    out = _json.loads(capsys.readouterr().out)
    assert out["unresolved_with_target"] == 0 and out["no_target_rows"] == 2

def test_g7_flags_missing_doc_link(tmp_path):
    """README 引用的 docs 路径被归档/改名后必须报警（2026-11-19 R3 归档踩过）。"""
    (tmp_path / "README.md").write_text("# t\n\n- `docs/99-missing.md`\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    g = vl.g7_docs(tmp_path, actual_tests=0)
    assert g["state"] == "WARN"
    kinds = [x["kind"] for x in g["fails"]]
    assert "readme_doc_missing" in kinds                     # 旧判据仍生效
    assert any(k.startswith("doc_audit:") for k in kinds)   # M26：doc_audit 同源问题也在

def test_g1_invalid_skip_reason_does_not_exempt(mini_env):
    """空/拼错的 skip reason 不能放行；必须报 skip_reason_invalid。"""
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")
    out.commit()
    g = vl.g1_coverage(mini_env["kb"], out, {"02-Java进阶/乙.pdf": "typo_reason"})
    assert g["state"] == "FAIL"
    assert any(f.get("skip_reason") == "typo_reason" for f in g["fails"])


def test_g5_empty_src_path_counts_as_missing(mini_env):
    """Path('') == Path('.') 会把空 src_path 判成存在；必须先判空。"""
    kb = mini_env["kb"]
    kb.execute("UPDATE source_documents SET src_path='' WHERE file_name='甲.pdf'")
    kb.commit()
    g = vl.g5_disk(kb, mini_env["corpus"], mini_env["build"])
    assert any(f["kind"] == "classified_src_missing" for f in g["fails"])


def test_g6_schema_fail_is_hard_level(mini_env):
    """G6 的 schema 不合格必须能进 hard_fail（不再用 '软→硬' 裸字符串）。"""
    kb = mini_env["kb"]
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(2,'','玄学',9,'oops','p','m',0,1,1,'now')")
    kb.commit()
    g = vl.g6_label(kb)
    assert g["state"] == "FAIL" and g["level"] == vl.LEVEL_HARD

def test_g1_duplicate_of_target_must_exist(mini_env):
    """duplicate_of 带 target 且目标存在 → 可豁免；目标不存在 → FAIL。"""
    out = mini_env["out"]
    out.execute("DELETE FROM questions WHERE qid=2")
    out.commit()
    rel = "02-Java进阶/乙.pdf"
    good = {rel: {"rel": rel, "reason": "duplicate_of", "target": "02-Java进阶/甲.pdf"}}
    g = vl.g1_coverage(mini_env["kb"], out, {rel: "duplicate_of"}, good)
    assert g["state"] == "PASS"
    bad = {rel: {"rel": rel, "reason": "duplicate_of", "target": "02-Java进阶/不存在.pdf"}}
    g2 = vl.g1_coverage(mini_env["kb"], out, {rel: "duplicate_of"}, bad)
    assert g2["state"] == "FAIL"
    assert any(f.get("target") == "02-Java进阶/不存在.pdf" for f in g2["fails"])


def test_g1_duplicate_of_self_and_cycle_are_rejected(mini_env):
    """#59：自指与循环 duplicate_of 豁免不得放行——没有覆盖证据的互相担保等于没担保。"""
    out = mini_env["out"]
    out.execute("DELETE FROM questions")        # 甲乙都无题：只能靠豁免
    out.commit()
    rel_a, rel_b = "02-Java进阶/甲.pdf", "02-Java进阶/乙.pdf"
    # 自指
    self_ref = {rel_a: {"rel": rel_a, "reason": "duplicate_of", "target": rel_a}}
    g = vl.g1_coverage(mini_env["kb"], out, {rel_a: "duplicate_of"}, self_ref)
    assert any(f.get("rel") == rel_a and "自身" in f.get("suggest", "") for f in g["fails"])
    # A→B→A 循环（两条都没有真实覆盖）
    cyc = {rel_a: {"rel": rel_a, "reason": "duplicate_of", "target": rel_b},
           rel_b: {"rel": rel_b, "reason": "duplicate_of", "target": rel_a}}
    g2 = vl.g1_coverage(mini_env["kb"], out,
                        {rel_a: "duplicate_of", rel_b: "duplicate_of"}, cyc)
    assert g2["state"] == "FAIL"
    assert sum(1 for f in g2["fails"] if "循环" in f.get("suggest", "")) == 2


# ---------------- 2026-12-10 评审：强制硬门 SKIP 阻断（S2） ----------------

def test_enforced_gates_match_refresh_required_gates():
    """两处门禁清单必须同源，否则 verify 报 PASS 而 refresh 拒切换。"""
    from mianjing_kb import refresh
    assert set(vl.ENFORCED_GATES) == set(refresh.REQUIRED_GATES)


def test_blocking_gates_counts_skip_only_for_enforced():
    gates = [
        {"id": "G8", "level": "硬", "state": "SKIP"},
        {"id": "G6", "level": "硬", "state": "SKIP"},   # 不拦切换，SKIP 是文档化正常态
        {"id": "G4", "level": "硬", "state": "WARN"},   # 未建向量表，放行
        {"id": "G1", "level": "硬", "state": "PASS"},
    ]
    assert [g["id"] for g in vl.blocking_gates(gates)] == ["G8"]


def test_write_report_verdict_fail_on_enforced_skip(tmp_path):
    gates = [{"id": "G8", "name": "单身份", "level": "硬", "state": "SKIP",
              "fails": [], "detail": {}, "sql": ""}]
    js, md = vl.write_report(tmp_path, gates, 0.1, {"kb": {}, "out": {}})
    summary = json.loads(js.read_text(encoding="utf-8"))["summary"]
    assert summary["verdict"] == "FAIL" and summary["blocking"] == ["G8"]
    assert summary["hard_skip"] == ["G8"]
    assert "SKIP" in md.read_text(encoding="utf-8")


def test_g6_fails_when_vocab_unavailable(mini_env, monkeypatch):
    """词表为空 = 词表外校验失效，G6 不得给 PASS/WARN 放行 merge（S3）。"""
    kb = mini_env["kb"]
    kb.execute("INSERT INTO labels_staging (qid, topic, qtype, difficulty, tags, provider, "
               "model, redacted, latency_ms, tokens, labeled_at) VALUES "
               "(1,'Redis','八股',3,'[]','p','m',0,1,1,'now')")
    kb.commit()
    monkeypatch.setattr(vl, "topic_vocab", lambda: ())
    g = vl.g6_label(kb)
    assert g["state"] == "FAIL"
    assert any(f.get("kind") == "vocab_unavailable" for f in g["fails"])


# ---------- 评审 T73 回归 ----------

def test_write_report_uses_atomic_write(tmp_path, monkeypatch):
    """T73：verify_report.json/.md 必须走原子写——写到一半被杀会留下截断 JSON，
    status 与消费方读到直接 JSONDecodeError，门禁结论变成"读不出来"。"""
    from mianjing_kb import verify_ledger as vl

    calls = []
    real = vl.atomic.atomic_write_text

    def spy(path, text, encoding="utf-8"):
        calls.append(str(path))
        return real(path, text, encoding)

    monkeypatch.setattr(vl.atomic, "atomic_write_text", spy)
    gates = [{"id": "G1", "name": "源-库全覆盖", "level": "硬", "state": "PASS",
              "fails": [], "detail": {}, "sql": ""}]
    js, md = vl.write_report(tmp_path, gates, 0.1)
    assert len(calls) == 2                              # 修复前为 0（直接 write_text）
    assert any(c.endswith("verify_report.json") for c in calls)
    assert js.exists() and md.exists()


# ---------- G10 发布池口径（2026-12-18） ----------

def _g10_pool_db(rows, *, cols=("record_status", "answer_state")):
    """rows: [(a_text, record_status, qtype, answer_state)]；cols 控制建哪些列（模拟旧库）。"""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    decl = {"record_status": "TEXT", "answer_state": "TEXT"}
    extra = "".join(f", {c} {decl[c]}" for c in cols)
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_text TEXT, a_text TEXT, "
                f"qtype TEXT, answer_source TEXT{extra})")
    for i, (a, st, qt, astate) in enumerate(rows):
        rec = {"record_status": st, "answer_state": astate}
        names = ["qid", "q_text", "a_text", "qtype", "answer_source"] + list(cols)
        vals = [i + 1, f"q{i}", a, qt, "llm"] + [rec[c] for c in cols]
        con.execute(f"INSERT INTO questions({','.join(names)}) "
                    f"VALUES({','.join('?' * len(names))})", vals)
    con.commit()
    return con


def test_g10_population_is_publish_pool_only():
    """被检索隐藏的 rejected/toc_noise 不进分母：否则每驳回一条就抬高一次空答案率。

    迁移 034 把这两类计入分母后，生产读数恒定 13.0% > 9%，`refresh` 永久 FAIL
    （docs/29 §0.0.36）——口径错位而非回归。5 条 excluded 空答案不得影响判定。
    """
    rows = [("答案正文", "active", "八股", "ok")] * 8 + [("", "excluded", "八股", "rejected")] * 5
    g = vl.g10_answer_availability(_g10_pool_db(rows))
    assert g["state"] == "PASS", g["fails"]
    assert g["detail"]["global_rate"] == 0.0
    assert g["detail"]["excluded"] == {"rows": 5, "empty": 5}   # 只报数，不判定


def test_g10_publish_pool_without_record_status():
    """检索库 `面经库.db` 没有 record_status：只靠 answer_state 也要把驳回行挡在分母外。"""
    rows = [("答案正文", None, "八股", "ok")] * 8 + [("", None, "八股", "rejected")] * 4 \
        + [("", None, "八股", "toc_noise")] * 1
    g = vl.g10_answer_availability(_g10_pool_db(rows, cols=("answer_state",)))
    assert g["state"] == "PASS", g["fails"]
    assert "answer_state" in g["detail"]["population"]
    assert g["detail"]["excluded"] == {"rows": 5, "empty": 5}


def test_g10_pool_blanks_still_fail():
    """口径修正只针对隐藏行：发布池自己的空答案率照旧按阈值 FAIL。"""
    rows = [("", "active", "八股", "ok")] * 2 + [("答案正文", "active", "八股", "ok")] * 8
    g = vl.g10_answer_availability(_g10_pool_db(rows))
    assert g["state"] == "FAIL"
    assert any(f["scope"] == "全局" for f in g["fails"])
    assert g["detail"]["global_rate"] == 0.2


def test_g10_legacy_db_without_pool_columns_uses_full_population():
    """两列都没有的旧库：按全量判，不伪造 PASS，也不因缺列崩。"""
    rows = [("", None, "八股", None), ("答案正文", None, "八股", None)]
    g = vl.g10_answer_availability(_g10_pool_db(rows, cols=()))
    assert g["detail"]["population"] == "all"
    assert g["detail"]["excluded"] == {}
    assert g["detail"]["global_rate"] == 0.5 and g["state"] == "FAIL"
