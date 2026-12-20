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


# ---- 2026-12-20 复核 P1-01：md_rel 来自库内，必须走 kb.paths 安全边界 ----

import os          # noqa: E402
import subprocess  # noqa: E402

import pytest      # noqa: E402


def _products_db(path, md_rel, status="active"):
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
      a_text TEXT, qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, category TEXT);
    """)
    con.execute("INSERT INTO document_products VALUES ('d1', ?)", (md_rel,))
    con.execute("INSERT INTO questions VALUES (1,'d1',1,'问题？','答案','八股','中','Java','',"
                "'ok','source',?)", (status,))
    con.commit()
    con.close()
    return path


def _dir_link(link, target):
    """建目录链接（Windows 用 junction，免管理员权限）；失败返回 False 由用例 skip。"""
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True)
        return r.returncode == 0
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


@pytest.mark.parametrize("rel", [
    "../outside.md", "sub/../../outside.md", "/etc/passwd",
    "C:" + "\\" + "outside.md", "C:" + "/outside.md", "\\\\" + "server" + "\\share\\outside.md",
])
def test_source_excerpt_rejects_unsafe_rel(tmp_path, rel):
    """库内 md_rel 若是相对穿越/绝对路径/Windows 盘符/UNC，直接拒绝且不读出根外内容。"""
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside.md").write_text("SECRET-CONTENT", encoding="utf-8")
    db = _products_db(tmp_path / "kb.sqlite", rel)
    out = sa._source_excerpt(db, "d1", "问题？", source_root=root)
    assert "SECRET-CONTENT" not in out
    assert "拒绝" in out

    shapes = sa._guess_shapes(db, {"d1"}, source_root=root)
    assert shapes["d1"] == ("未知", "low")


def test_source_excerpt_rejects_link_escape(tmp_path):
    """指向根外的符号链接 / Windows junction 一律拒绝。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("SECRET-CONTENT", encoding="utf-8")
    link = root / "sub"
    if not _dir_link(link, outside):
        pytest.skip("本机不支持建目录链接/junction")
    try:
        db = _products_db(tmp_path / "kb.sqlite", "sub/secret.md")
        out = sa._source_excerpt(db, "d1", "问题？", source_root=root)
        assert "SECRET-CONTENT" not in out and "拒绝" in out
        # 文件级软链（POSIX 可直接建；Windows 无权限时跳过这一段）
        flink = root / "alias.md"
        try:
            os.symlink(outside / "secret.md", flink)
        except (OSError, NotImplementedError):
            flink = None
        if flink is not None:
            db2 = _products_db(tmp_path / "kb2.sqlite", "alias.md")
            out2 = sa._source_excerpt(db2, "d1", "问题？", source_root=root)
            assert "SECRET-CONTENT" not in out2 and "拒绝" in out2
    finally:
        try:
            link.rmdir()
        except OSError:
            pass


def test_unsafe_path_does_not_fall_back_to_second_root(tmp_path):
    """第一个根校验失败（链接越界）时不得换根重试同一条不可信路径。"""
    r1, r2 = tmp_path / "r1", tmp_path / "r2"
    r1.mkdir()
    (r2 / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "doc.md").write_text("SECRET-CONTENT", encoding="utf-8")
    (r2 / "sub" / "doc.md").write_text("FALLBACK-CONTENT", encoding="utf-8")
    link = r1 / "sub"
    if not _dir_link(link, outside):
        pytest.skip("本机不支持建目录链接/junction")
    try:
        root, path, text, reason = sa._load_source("sub/doc.md", [r1, r2])
        assert root is None and path is None and text == ""
        assert reason != "missing" and "FALLBACK-CONTENT" not in text
    finally:
        try:
            link.rmdir()
        except OSError:
            pass


def test_source_excerpt_rejects_oversized_file(tmp_path, monkeypatch):
    """超大源文件有界拒绝，不整读进内存。"""
    root = tmp_path / "root"
    root.mkdir()
    (root / "big.md").write_text("问题？\n" + "x" * 5000, encoding="utf-8")
    monkeypatch.setattr(sa, "MAX_SOURCE_BYTES", 1024)
    db = _products_db(tmp_path / "kb.sqlite", "big.md")
    out = sa._source_excerpt(db, "d1", "问题？", source_root=root)
    assert "超过读取上限" in out and "xxxx" not in out


def test_source_excerpt_valid_file_is_bounded(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "doc.md").write_text("问题一？\n" + "答" * 2000, encoding="utf-8")
    db = _products_db(tmp_path / "kb.sqlite", "doc.md")
    out = sa._source_excerpt(db, "d1", "问题一？", source_root=root)
    assert "问题一？" in out
    body = out.split("\n", 1)[1]
    assert len(body) <= sa.MAX_EXCERPT_CHARS


# ---- 2026-12-20 复核 P2-02：抽检范围与样本总体 ----

def test_sample_reports_population_and_governance_scope(tmp_path):
    p = tmp_path / "kb_pop.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
      a_text TEXT, qtype TEXT, difficulty TEXT, topic TEXT, tags TEXT, answer_state TEXT,
      answer_source TEXT, record_status TEXT);
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    """)
    rows = [(i, f"d{i}", 1, f"题{i}？", "答", "八股", "中", "Java", "", "ok", "source", "active")
            for i in range(1, 7)]
    rows += [(7, "d7", 1, "目录噪声", "", "八股", "中", "Java", "", "toc_noise", "", "excluded"),
             (8, "d8", 1, "驳回题", "", "八股", "中", "Java", "", "rejected", "", "excluded"),
             (9, "d9", 1, "退役题", "答", "八股", "中", "Java", "", "ok", "", "retired"),
             (10, "d10", 1, "退役题2", "答", "八股", "中", "Java", "", "ok", "", "retired")]
    con.executemany("INSERT INTO questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()

    active = sa.sample(p, n=3, seed=1, source_root=tmp_path)
    assert active["scope"] == "active"
    assert active["population"] == {
        "total": 10, "by_record_status": {"active": 6, "excluded": 2, "retired": 2},
        "eligible": 6}
    assert active["sampled"] == 3 == len(active["records"])
    assert all(r["record_status"] == "active" for r in active["records"])
    md = sa.render_markdown(active)
    assert "样本总体" in md and "实际抽样 3 题" in md and "当前题目质量抽检" in md

    gov = sa.sample(p, n=5, seed=1, source_root=tmp_path, scope="governance")
    assert gov["population"]["eligible"] == 4 and gov["sampled"] == 4
    assert {r["record_status"] for r in gov["records"]} == {"excluded", "retired"}
    assert {r["qid"] for r in gov["records"]} == {7, 8, 9, 10}
    assert "分类治理抽检" in sa.render_markdown(gov)
    with pytest.raises(ValueError):
        sa.sample(p, n=1, seed=1, source_root=tmp_path, scope="unknown")


# ---- 2026-12-20 复核 P3：NFKC 定位、IN 参数分批、冒烟口径 ----

def test_locate_matches_nfkc_normalized_question_and_returns_raw_offset():
    """库内题干已 NFKC，原文常是全角：两边归一后仍能定位，返回值是原文下标。"""
    raw = "封面\n前言内容\n问题：什么是ＪＶＭ？\n答：虚拟机。\n"
    q = "问题:什么是 JVM?"
    pos = sa._locate(raw, q, "虚拟机")
    assert pos == raw.index("问题：")
    assert raw[pos:pos + 5] == "问题：什么"


def test_locate_normalizes_combining_sequences_same_as_query():
    """组合字符（半角假名+浊点）必须整体归一：逐字符 NFKC 会匹配不上整体归一后的查询。"""
    raw = "封面\n前言\n说明：ｶﾞ 是什么？\n答案\n"
    assert sa._norm("ｶﾞ") == sa._norm("ガ") == "ガ"
    pos = sa._locate(raw, "ガ 是什么?", "")
    assert pos == raw.index("ｶﾞ")
    assert raw[pos:pos + 2] == "ｶﾞ"


def test_stored_shapes_and_doc_meta_batch_over_old_sqlite_in_limit(tmp_path, monkeypatch):
    """IN 参数超过 999 的旧 SQLite 上限不能报错：分批查询结果仍完整合并。"""
    p = tmp_path / "kb_many.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE source_documents(doc_hash TEXT PRIMARY KEY, category TEXT,
      doc_shape_guess TEXT DEFAULT '', doc_shape_confidence TEXT DEFAULT '');
    CREATE TABLE document_products(doc_hash TEXT PRIMARY KEY, md_rel TEXT);
    """)
    rows = [(f"d{i:04d}", "题库", "标题问答", "high") for i in range(12)]
    con.executemany("INSERT INTO source_documents VALUES (?,?,?,?)", rows)
    con.executemany("INSERT INTO document_products VALUES (?,?)",
                    [(r[0], f"{r[0]}.md") for r in rows])
    con.commit()
    con.close()
    monkeypatch.setattr(sa, "_IN_BATCH", 5)
    hashes = {r[0] for r in rows}
    shapes = sa._stored_shapes(p, hashes)
    meta = sa._doc_meta(p, hashes)
    assert len(shapes) == 12 and shapes["d0011"] == ("标题问答", "high")
    assert len(meta) == 12 and meta["d0011"]["md_rel"] == "d0011.md"
    assert meta["d0011"]["category"] == "题库"


def test_smoke_note_no_longer_claims_confidence_interval_for_rotation_sampling(tmp_path):
    """分层轮转不是简单随机抽样，不能宣称 95% 置信区间 ±13%。"""
    note = sa.SMOKE_NOTE.format(n=20)
    assert "±13%" not in note and "不计算置信区间" in note and "哨兵" in note
