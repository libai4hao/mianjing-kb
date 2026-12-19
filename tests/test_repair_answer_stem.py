"""存量 a_text 题干重复修复：ghost/prefix 两类与 answer_state 重算。"""
import sqlite3

from mianjing_kb import repair_answer_stem as ras


def _db(tmp_path):
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(
      qid INTEGER PRIMARY KEY AUTOINCREMENT, doc_hash TEXT, seq INTEGER,
      q_text TEXT, a_text TEXT, answer_state TEXT);
    """)
    rows = [
        ("d1", 1, "接口是否可继承的？", "接口是否可继承的？", "ok"),
        ("d1", 2, "HashMap 原理？", "HashMap 原理？\n\n数组加链表", "ok"),
        ("d1", 3, "正常题", "正常答案", "ok"),
    ]
    con.executemany("INSERT INTO questions(doc_hash,seq,q_text,a_text,answer_state) "
                    "VALUES (?,?,?,?,?)", rows)
    con.commit()
    return p, con


def test_repair_answer_stem_dry_run_and_apply(tmp_path):
    p, con = _db(tmp_path)
    dry = ras.repair_rows(con, False)
    assert dry["ghost"] == 1 and dry["prefix"] == 1 and dry["updated"] == 0
    out = ras.repair_rows(con, True)
    assert out["updated"] == 2
    rows = con.execute("select q_text, a_text, answer_state from questions order by qid").fetchall()
    assert rows[0][1] == ""
    assert rows[0][2] in ("no_answer_source", "boundary_gap", "toc_noise")
    assert rows[1][1] == "数组加链表" and rows[1][2] == "ok"
    assert rows[2][1] == "正常答案"
    assert ras.repair_rows(con, False)["candidates"] == 0
    con.close()


def test_prefix_colon_short_keyword_is_not_stripped():
    """评审 P1-2：短关键词题干 + 冒号（HashMap：是……）不能把答案首词当题干剥掉。"""
    q, a = "HashMap", "HashMap：是基于哈希表的 Map 实现"
    assert ras._repair_one(q, a) is None


def test_prefix_colon_question_like_is_stripped():
    q, a = "什么是线程池", "什么是线程池：线程池复用线程"
    hit = ras._repair_one(q, a)
    assert hit == ("prefix", "线程池复用线程")


def test_overlay_synced_on_apply_and_conflict_skipped(tmp_path):
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY AUTOINCREMENT, doc_hash TEXT, q_key TEXT,
      seq INTEGER, q_text TEXT, a_text TEXT, answer_state TEXT);
    CREATE TABLE answer_overlay(q_key TEXT PRIMARY KEY, a_text TEXT, a_text_sha256 TEXT);
    CREATE TABLE document_events(id INTEGER PRIMARY KEY AUTOINCREMENT, doc_hash TEXT,
      kind TEXT, payload TEXT, at TEXT, UNIQUE(doc_hash, kind, payload));
    """)
    con.executemany(
        "INSERT INTO questions(doc_hash,q_key,seq,q_text,a_text,answer_state) VALUES (?,?,?,?,?,?)",
        [("d1", "k1", 1, "什么是线程池？", "什么是线程池？\n复用线程的池化机制", "ok"),
         ("d1", "k2", 2, "什么是协程？", "什么是协程？\n用户态轻量线程", "ok")])
    con.executemany("INSERT INTO answer_overlay VALUES (?,?,?)", [
        ("k1", "什么是线程池？\n复用线程的池化机制", "oldsha"),
        ("k2", "完全不同的覆盖答案正文", "other")])
    con.commit()
    dry = ras.repair_rows(con, False)
    assert dry["candidates"] == 1 and dry["overlay_hits"] == 2
    assert dry["overlay_conflicts"] == 1
    out = ras.repair_rows(con, True)
    assert out["updated"] == 1 and out["overlay_updates"] == 1 and out["events_written"] == 1
    a1 = con.execute("select a_text from questions where q_key='k1'").fetchone()[0]
    ov1, sha1 = con.execute(
        "select a_text, a_text_sha256 from answer_overlay where q_key='k1'").fetchone()
    assert a1 == ov1 == "复用线程的池化机制"
    assert sha1 == ras._sha256(a1)
    # 冲突题 k2 不被修复，避免下次重抽套回不一致答案
    a2 = con.execute("select a_text from questions where q_key='k2'").fetchone()[0]
    assert a2.startswith("什么是协程？")
    ev = con.execute("select kind, payload from document_events").fetchone()
    assert ev[0] == "answer_stem_repair" and '"qids":[1]' in ev[1]
    con.close()


def test_ghost_to_toc_noise_syncs_record_status(tmp_path):
    """P2-01：ghost 清空后重分类为 toc_noise 时 record_status 必须同步为 excluded。"""
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY AUTOINCREMENT, doc_hash TEXT, seq INTEGER,
      q_text TEXT, a_text TEXT, answer_state TEXT, record_status TEXT);
    """)
    titles = ["基础语法", "数据类型", "运算符", "关键字", "变量与方法",
              "面向对象", "集合", "异常", "IO 流", "反射"]
    for i, t in enumerate(titles, 1):
        con.execute("INSERT INTO questions(doc_hash,seq,q_text,a_text,answer_state,record_status) "
                    "VALUES ('d1',?,?,?,'ok','active')", (i, t, t))
    con.commit()
    out = ras.repair_rows(con, True)
    assert out["ghost"] == 10
    rows = con.execute("select answer_state, record_status from questions").fetchall()
    assert {r[0] for r in rows} == {"toc_noise"}
    assert {r[1] for r in rows} == {"excluded"}
    con.close()


def test_apply_state_shared_entry_preserves_retired_and_rejected(tmp_path):
    """统一状态入口：toc_noise→excluded，retired 不降级，人工 rejected 不被覆盖。"""
    from mianjing_kb import answer_state as astate
    p = tmp_path / "kb.sqlite"
    con = sqlite3.connect(p)
    con.executescript("""
    CREATE TABLE questions(qid INTEGER PRIMARY KEY, answer_state TEXT, record_status TEXT);
    """)
    con.executemany("INSERT INTO questions VALUES (?,?,?)", [
        (1, "ok", "active"),          # 普通重分类为 toc_noise → excluded
        (2, "ok", "retired"),         # 已退役 → 保持 retired
        (3, "rejected", "excluded"),  # 人工 rejected → 不覆盖
    ])
    con.commit()
    assert astate.apply_state(con, 1, "toc_noise") == 1
    assert astate.apply_state(con, 2, "toc_noise") == 1
    assert astate.apply_state(con, 3, "toc_noise") == 0
    rows = dict((r[0], (r[1], r[2])) for r in con.execute(
        "select qid, answer_state, record_status from questions"))
    assert rows[1] == ("toc_noise", "excluded")
    assert rows[2] == ("toc_noise", "retired")
    assert rows[3] == ("rejected", "excluded")
    con.close()
