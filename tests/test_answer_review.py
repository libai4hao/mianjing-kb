# -*- coding: utf-8 -*-
"""answer_review：待核清单 → 人工判定 → 分流落库。"""
import csv

import pytest

from mianjing_kb import answer_review as ar
from mianjing_kb.kb import db


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "kb.sqlite")
    rows = [
        (1, "Redis 默认过期策略是什么？", "默认是 noeviction，最多存 512MB。", "llm_unverified"),
        (2, "什么是线程池？", "线程池预先创建线程复用，降低频繁创建销毁的开销。", "llm_unverified"),
        (3, "HashMap 何时树化？", "链表长度达到 8 且容量不小于 64 时转为红黑树。", "llm_unverified"),
        (4, "已转正的题", "这是一段没有数字的说明。", "llm"),
    ]
    for qid, q, a, src in rows:
        c.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_source, "
                  "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (qid, f"h{qid}", qid, q, a, src, f"n{qid}", f"h{qid}", 0, 0, 1, "now"))
    c.commit()
    yield c
    c.close()


def test_fact_hits_picks_verifiable_claims():
    assert "default" in ar.fact_hits("默认是 noeviction")
    assert "extreme" in ar.fact_hits("最多存 512MB")
    assert ar.fact_hits("线程池复用线程以降低开销") == []


def test_collect_splits_fact_and_sample_and_respects_state(conn):
    rows = ar.collect(conn, sample=10)
    kinds = {r["qid"]: r["kind"] for r in rows}
    assert kinds[1] == "fact" and kinds[3] == "fact"
    assert kinds[2] == "sample"
    assert 4 not in kinds                    # 默认只看 llm_unverified
    # 回扫用 --state llm 能捞到已转正的行（sample=1 才会带上无事实点的那条）
    assert [r["qid"] for r in ar.collect(conn, states=("llm",), sample=1)] == [4]
    assert ar.collect(conn, states=("llm",), sample=0) == []   # 无事实点 + 不抽样 = 空


def test_collect_sampling_is_reproducible(conn):
    a = [r["qid"] for r in ar.collect(conn, sample=1, seed=7)]
    b = [r["qid"] for r in ar.collect(conn, sample=1, seed=7)]
    assert a == b


def test_write_and_read_verdicts_roundtrip(tmp_path):
    rows = [{"qid": 1, "kind": "fact", "hit": "default", "q_text": "q1", "a_text": "a1",
             "verdict": "", "reason": "", "doc_hash": "h1", "seq": 1},
            {"qid": 2, "kind": "sample", "hit": "", "q_text": "q2", "a_text": "a2",
             "verdict": "", "reason": "", "doc_hash": "h2", "seq": 2}]
    p = tmp_path / "r.csv"
    assert ar.write_csv(rows, p) == 2
    # 人工只填了一行 bad，另一行留空
    with p.open(encoding="utf-8-sig", newline="") as f:
        data = list(csv.DictReader(f))
    data[0]["verdict"] = " bad "
    data[0]["reason"] = "默认值说错了"
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(data[0].keys()))
        w.writeheader()
        w.writerows(data)
    ok, bad, pending = ar.read_verdicts(p)
    assert ok == [] and bad == {1: "默认值说错了"} and pending == 1


def test_apply_leaves_undecided_rows_untouched(conn, tmp_path):
    """留空 ≠ 通过：没判定的行必须原样留着，否则"没看"会被伪装成"看过且认可"。"""
    p = tmp_path / "r.csv"
    ar.write_csv([{"qid": 1, "verdict": "bad", "reason": "默认值是 noeviction 之外的",
                   "q_text": "", "a_text": "", "kind": "fact", "hit": "", "doc_hash": "", "seq": 0},
                  {"qid": 2, "verdict": "ok", "reason": "", "q_text": "", "a_text": "",
                   "kind": "sample", "hit": "", "doc_hash": "", "seq": 0},
                  {"qid": 3, "verdict": "", "reason": "", "q_text": "", "a_text": "",
                   "kind": "sample", "hit": "", "doc_hash": "", "seq": 0}], p)
    res = ar.apply(conn, p, confirmer="li", source="review-test")
    assert res["ok"] == 1 and res["bad"] == 1 and res["pending"] == 1
    got = {r["qid"]: (r["answer_source"], r["answer_state"], r["answer_confirmer"])
           for r in conn.execute("SELECT qid, answer_source, answer_state, answer_confirmer "
                                "FROM questions WHERE qid IN (1,2,3)")}
    assert got[1][1] == "rejected"                    # bad → 清正文 + 标 rejected
    assert got[2][0] == "llm" and got[2][2] == "li"   # ok → 转正并记复核人
    assert got[3][0] == "llm_unverified"              # 留空：一点没动


def test_apply_rejects_bad_confirmer_before_writing(conn, tmp_path):
    """confirmer 缺失/占位要在分流前拒：否则 ok+bad 混排时 bad 行先被驳回写库才抛错。"""
    p = tmp_path / "r.csv"
    ar.write_csv([{"qid": 1, "verdict": "bad", "reason": "默认值说错了",
                   "q_text": "", "a_text": "", "kind": "fact", "hit": "", "doc_hash": "", "seq": 0},
                  {"qid": 2, "verdict": "ok", "reason": "", "q_text": "", "a_text": "",
                   "kind": "sample", "hit": "", "doc_hash": "", "seq": 0}], p)
    for bad_confirmer in ("", "  ", "human", "assistant-review", "unknown"):
        with pytest.raises(ValueError):
            ar.apply(conn, p, confirmer=bad_confirmer, source="review-test")
    row = conn.execute("SELECT answer_source, answer_state FROM questions WHERE qid=1").fetchone()
    assert row[0] == "llm_unverified" and row[1] != "rejected"   # bad 行没被半截写入
    row2 = conn.execute("SELECT answer_source, answer_confirmer FROM questions WHERE qid=2").fetchone()
    assert row2[0] == "llm_unverified" and not row2[1]


def test_version_pattern_matches_cjk_adjacent_versions():
    """汉字在 re 里算 \\w，"版本为5.3" 没有 \\b 边界——首版因此漏判。"""
    assert "version" in ar.fact_hits("版本为5.3")
    assert "version" in ar.fact_hits("5.3版本")
    assert "version" in ar.fact_hits("Nginx 1.9.11 起支持")
    assert ar.fact_hits("JDK8 常用") == []


def test_verdict_tolerates_fullwidth_space(tmp_path):
    """从飞书/微信粘 "　ok" 进来，strip() 去不掉全角空格。"""
    p = tmp_path / "r.csv"
    ar.write_csv([{"qid": 1, "verdict": "　ok", "reason": "", "q_text": "", "a_text": "",
                   "kind": "fact", "hit": "", "doc_hash": "", "seq": 0},
                  {"qid": 2, "verdict": " BAD ", "reason": "　说错了", "q_text": "", "a_text": "",
                   "kind": "fact", "hit": "", "doc_hash": "", "seq": 0}], p)
    ok, bad, pending = ar.read_verdicts(p)
    assert ok == [1] and bad == {2: "说错了"} and pending == 0


def test_limit_keeps_sampling(conn):
    """--limit 小于候选数时要保住抽样，否则抽样等于没做（夹具里只有 1 条可抽样）。"""
    stats: dict = {}
    rows = ar.collect(conn, sample=1, limit=2, stats=stats)
    assert sum(1 for r in rows if r["kind"] == "sample") == 1
    assert sum(1 for r in rows if r["kind"] == "fact") == 1
    assert stats["truncated"] is True and stats["total"] == 3
