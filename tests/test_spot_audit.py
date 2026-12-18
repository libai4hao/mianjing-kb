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
