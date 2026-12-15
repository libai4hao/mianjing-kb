# -*- coding: utf-8 -*-
"""P1-7：仓库内检索回归夹具——不依赖生产库，CI 里锁住 top-k 命中下限。

全量 50 条金标（`eval/golden_queries.yaml`）要跑生产检索库（19,689 题），CI 拿不到，
所以这里用 `eval/retrieval_fixture/` 的 15 道合成题做同口径的回归护栏：
`eval_retrieval --mode kw --min-recall` 必须过线，期望项失效必须被 `--strict-expectations`
拦下（否则指标会在"死期望"下静默塌陷，见 2026-12-15 评审 P0-1）。
"""
import sqlite3
from pathlib import Path

import pytest
import yaml

from mianjing_kb import eval_retrieval as E
from mianjing_kb.kb.textnorm import normalize_search_text

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "eval" / "retrieval_fixture"
# 2026-12-15 实测 Recall@5 = 1.0；下限留 1 条余量（0.93 ≈ 14/15），
# 避免单条排序抖动就把 CI 打红，同时仍能拦住"整条路径失效"这类回归。
MIN_RECALL = 0.93

SCHEMA = """
CREATE TABLE documents(doc_hash TEXT PRIMARY KEY, file_name TEXT);
CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, doc_hash TEXT,
                          mirror_hash TEXT, content TEXT);
CREATE TABLE question_tags(qid INTEGER, tag TEXT, tag_norm TEXT, PRIMARY KEY(qid, tag_norm));
CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, q_text TEXT,
  a_text TEXT, qtype TEXT, conf TEXT, q_norm_hash TEXT, topic TEXT, category TEXT,
  difficulty INTEGER, tags_json TEXT, position TEXT, quality TEXT, q_key TEXT);
CREATE VIRTUAL TABLE questions_fts USING fts5(q_text, a_text, tokenize='trigram');
"""


def _questions() -> list[dict]:
    doc = yaml.safe_load((FIX / "questions.yaml").read_text(encoding="utf-8"))
    return doc["queries"] if "queries" in doc else doc["questions"]


def _build(db_path: Path, skip_qids: set[int] = frozenset()) -> Path:
    """按 build_db 同款口径建夹具库（写库前做部首归一）。"""
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    con.execute("INSERT INTO documents(doc_hash, file_name) VALUES('fixture', '夹具.md')")
    for q in _questions():
        if q["qid"] in skip_qids:
            continue
        q_text = normalize_search_text(q["q_text"])
        a_text = normalize_search_text(q["a_text"])
        con.execute(
            "INSERT INTO questions(qid, doc_hash, seq, q_text, a_text, qtype, q_norm_hash, "
            "topic, category, difficulty, tags_json, q_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (q["qid"], "fixture", q["qid"], q_text, a_text, q["qtype"], q["q_norm_hash"],
             q["topic"], "题库", 3, "[]", f"fixture:{q['q_norm_hash']}"))
        con.execute("INSERT INTO questions_fts(rowid, q_text, a_text) VALUES(?,?,?)",
                    (q["qid"], q_text, a_text))
    con.commit()
    con.close()
    return db_path


@pytest.fixture(scope="module")
def fixture_db(tmp_path_factory) -> Path:
    return _build(tmp_path_factory.mktemp("retrieval_fixture") / "fixture.db")


def test_fixture_shape_is_complete():
    """夹具本身不能腐烂：15 题 15 查询，期望项与题一一对应。"""
    questions = _questions()
    golden = E.load_queries(FIX / "golden.yaml")
    assert len(questions) == 15 and len(golden) == 15
    hashes = {q["q_norm_hash"] for q in questions}
    for item in golden:
        assert item.get("reviewed") is False           # 合成夹具，不是人工金标
        keys = {E._qid(k) for k in item["expect_q_keys"]}
        assert keys <= hashes, f"{item['query']} 的期望项不在夹具里：{keys - hashes}"


def test_fixture_recall_floor(fixture_db):
    """CI 回归护栏：kw 通道 Recall@5 不得低于下限。"""
    rc = E.main(["--golden", str(FIX / "golden.yaml"), "--db", str(fixture_db),
                 "--mode", "kw", "--min-recall", str(MIN_RECALL),
                 "--strict-expectations"])
    assert rc == 0


def test_fixture_stale_expectation_is_rejected(tmp_path):
    """期望项不在库内时必须 exit 2，而不是把指标悄悄算低。"""
    db = _build(tmp_path / "stale.db", skip_qids={15})     # 删掉康熙部首那题
    rc = E.main(["--golden", str(FIX / "golden.yaml"), "--db", str(db),
                 "--mode", "kw", "--min-recall", "0.0", "--strict-expectations"])
    assert rc == 2


def test_fixture_doc_hash_drift_is_reported_not_stale(tmp_path):
    """完整键漂移：归一题干还在、doc_hash 变了 → 记 reanchored 警告，指标不受影响、不 exit 2。

    模拟"源文档退役、同一归一题干换到别的文档下"：把库里所有题的 doc_hash/q_key 前缀
    从 fixture 改成 other。recall 按 q_norm_hash 匹配，所以指标必须不变；但金标写的是
    `fixture:fXX`，必须被点名成"重新锚定"，不能静默通过（人工审核清单会显示库内找不到）。
    """
    db = _build(tmp_path / "drift.db")
    con = sqlite3.connect(str(db))
    con.execute("UPDATE questions SET doc_hash='other', q_key='other:' || q_norm_hash")
    con.commit()
    con.close()

    res = E.evaluate_golden(db, E.load_queries(FIX / "golden.yaml"), k=10, mode="kw")
    assert res["doc_keys_checked"] is True
    assert res["stale_expectations"] == []          # 归一题干都在，不算失效
    assert res["reanchored_expectations"]            # 但必须点名
    first = res["reanchored_expectations"][0]
    assert first["q_key"].startswith("fixture:") and first["live_q_keys"] == [first["q_key"].replace("fixture:", "other:")]

    # 指标不受影响 → 严格模式也不该拦（stale 为空）
    rc = E.main(["--golden", str(FIX / "golden.yaml"), "--db", str(db),
                 "--mode", "kw", "--min-recall", "0.0", "--strict-expectations"])
    assert rc == 0
