"""refresh 前独立随机抽检：可复现随机样本 + Markdown 工作表。"""
import sqlite3

from mianjing_kb import spot_audit as sa


def _db(tmp_path):
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(
      qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT, a_text TEXT,
      qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT, answer_source TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    """)
    con.executemany(
        "INSERT INTO questions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(i, f"d{i}", 1, f"问题{i}？", f"答案{i}", "八股", "中", "Java", "并发",
          "ok", "") for i in range(1, 11)])
    con.commit()
    con.close()
    return p


def test_sample_is_reproducible_and_renders_worksheet(tmp_path):
    p = _db(tmp_path)
    a = sa.sample(p, n=3, seed=7, source_root=tmp_path)
    b = sa.sample(p, n=3, seed=7, source_root=tmp_path)
    assert [r["qid"] for r in a["records"]] == [r["qid"] for r in b["records"]]
    assert a["seed"] == 7 and a["n"] == 3
    md = sa.render_markdown(a)
    assert "独立随机抽检工作表" in md and "复核：[ ] 切题正确" in md
    assert "问题" in md and "答案" in md


def test_sample_filters_inactive_and_marks_smoke(tmp_path):
    """评审 P2-7：迁移 034 后只抽 active；输出明确标注为冒烟检查。"""
    p = tmp_path / "kb2.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(
      qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT, a_text TEXT,
      qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT, span_start INTEGER);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    """)
    rows = [(i, f"d{i%2}", 1, f"问题{i}？", f"答案{i}", "八股", "中", "Java", "",
             "ok", "source" if i % 2 else "llm", "active", None) for i in range(1, 9)]
    rows += [(9, "d0", 1, "退役题？", "答", "八股", "中", "Java", "", "ok", "source",
              "retired", None),
             (10, "d1", 1, "排除题？", "答", "八股", "中", "Java", "", "ok", "source",
              "excluded", None)]
    con.executemany("INSERT INTO questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    data = sa.sample(p, n=6, seed=3, source_root=tmp_path)
    qids = {r["qid"] for r in data["records"]}
    assert len(qids) == 6 and qids <= set(range(1, 9))
    assert data["kind"] == "smoke" and "置信区间" in data["smoke_note"]
    # 分层：8 条 active 里 source/llm 各半，n=6 应按层轮转各取 3
    assert data["strata"] == {"source/ok": 3, "llm/ok": 3}
    md = sa.render_markdown(data)
    assert "冒烟检查" in md and "record_status" in md


def test_source_excerpt_locates_by_answer_beyond_toc(tmp_path):
    md = tmp_path / "doc.md"
    md.write_text("目录\n问题一？ .... 3\n正文\n问题一？\n这是答案开头：正文内容。\n",
                  encoding="utf-8")
    con = sqlite3.connect(tmp_path / "kb.sqlite")
    con.execute("CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT)")
    con.execute("INSERT INTO document_products VALUES ('d1', 'doc.md')")
    con.commit()
    con.close()
    pos = sa._locate(md.read_text(encoding="utf-8"), "问题一？", "这是答案开头：正文内容")
    assert pos > md.read_text(encoding="utf-8").find("目录")
    assert "这是答案开头" in md.read_text(encoding="utf-8")[pos:pos + 60]


def test_sample_reports_doc_shape_guess(tmp_path):
    """P2-7 续：样本文档附启发式 doc_shape_guess（非 gold），Markdown 可见。"""
    md_dir = tmp_path / "20-题库MD"
    md_dir.mkdir()
    (md_dir / "a.md").write_text("## 1. 什么是 JVM？\n\n答案\n\n## 2. 什么是 GC？\n\n答案\n",
                                 encoding="utf-8")
    p = tmp_path / "kb3.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
      a_text TEXT, qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, category TEXT);
    """)
    con.execute("INSERT INTO questions VALUES (1,'d1',1,'什么是 JVM？','答','八股','中','JVM','',"
                "'ok','source','active')")
    con.execute("INSERT INTO document_products VALUES ('d1','a.md')")
    con.execute("INSERT INTO source_documents VALUES ('d1','题库')")
    con.commit()
    con.close()
    from mianjing_kb.kb import config
    old = config.QUESTION_MD_DIR
    config.QUESTION_MD_DIR = md_dir
    try:
        data = sa.sample(p, n=1, seed=1, source_root=md_dir)
    finally:
        config.QUESTION_MD_DIR = old
    rec = data["records"][0]
    assert rec["doc_shape_guess"] in ("标题问答", "编号题库", "未知")
    assert rec["doc_shape_confidence"] in ("high", "medium", "low")
    assert data["strata_by_shape"][rec["doc_shape_guess"]] == 1
    assert "doc_shape_guess=" in sa.render_markdown(data)


def test_pick_stratified_uses_persisted_doc_shape(tmp_path):
    """035 回填列存在时，分层键含 doc_shape_guess；结果标 doc_shape_source=db。"""
    p = tmp_path / "kb4.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
      a_text TEXT, qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, category TEXT,
      doc_shape_guess TEXT DEFAULT '', doc_shape_confidence TEXT DEFAULT '');
    """)
    for i, (dh, shape) in enumerate([("d1", "编号题库"), ("d2", "编号题库"),
                                      ("d3", "标题问答"), ("d4", "标题问答")], 1):
        con.execute("INSERT INTO questions VALUES (?,?,1,'题干？','答','八股','中','Java','',"
                    "'ok','source','active')", (i, dh))
        con.execute("INSERT INTO document_products VALUES (?,NULL)", (dh,))
        con.execute("INSERT INTO source_documents VALUES (?, '题库', ?, 'high')", (dh, shape))
    con.commit()
    con.close()
    data = sa.sample(p, n=2, seed=5, source_root=tmp_path)
    assert {r["doc_shape_guess"] for r in data["records"]} == {"编号题库", "标题问答"}
    assert all(r["doc_shape_source"] == "db" for r in data["records"])
    assert data["strata_by_shape"] == {"编号题库": 1, "标题问答": 1}


def test_sample_does_not_leak_internal_stratify_key(tmp_path):
    """review 修复：doc_shape_persisted 只在抽样分层的内部行里使用，不写进输出记录。"""
    p = tmp_path / "kb5.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
      a_text TEXT, qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, category TEXT,
      doc_shape_guess TEXT DEFAULT '', doc_shape_confidence TEXT DEFAULT '');
    """)
    con.execute("INSERT INTO questions VALUES (1,'d1',1,'题干？','答','八股','中','Java','',"
                "'ok','source','active')")
    con.execute("INSERT INTO document_products VALUES ('d1',NULL)")
    con.execute("INSERT INTO source_documents VALUES ('d1','题库','编号题库','high')")
    con.commit()
    con.close()
    data = sa.sample(p, n=1, seed=1, source_root=tmp_path)
    assert "doc_shape_persisted" not in data["records"][0]
    assert data["records"][0]["doc_shape_guess"] == "编号题库"
