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
