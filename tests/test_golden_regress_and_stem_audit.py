# -*- coding: utf-8 -*-
"""golden_regress（G9 回归门）与 audit_stem_repair（前缀修复抽检）的单测，全部用合成数据。"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mianjing_kb import golden_regress as GR  # noqa: E402


def _load_audit():
    spec = importlib.util.spec_from_file_location(
        "audit_stem_repair", ROOT / "scripts" / "audit_stem_repair.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


A = _load_audit()


# ---------------- golden_regress ----------------

def _base(mode="hybrid", n=50, v=0.6):
    return {"mode": mode, "created_at": "t", "per_query": {f"q{i}": v for i in range(n)}}


def test_no_change_passes():
    out = GR.compare(_base(), {f"q{i}": 0.6 for i in range(50)}, "hybrid")
    assert out["fails"] == [] and out["summary"]["regressed"] == 0


def test_mean_drop_fails_even_if_above_absolute_floor():
    cur = {f"q{i}": 0.6 - 0.08 for i in range(50)}        # 0.52 仍高于 0.40 兜底线
    out = GR.compare(_base(), cur, "hybrid")
    assert any("均值" in f for f in out["fails"])


def test_few_noisy_regressions_tolerated():
    cur = {f"q{i}": 0.6 for i in range(50)}
    cur["q0"], cur["q1"] = 0.0, 0.0                       # 2 条抖动，低于下限 3 条
    out = GR.compare(_base(), cur, "hybrid")
    assert out["fails"] == []


def test_many_single_regressions_fail():
    cur = {f"q{i}": 0.6 for i in range(50)}
    for i in range(8):
        cur[f"q{i}"] = 0.0                                # 8 条 > 12% (6) 且 ≥3 → FAIL
    cur.update({f"q{i}": 1.0 for i in range(40, 50)})     # 均值被拉回，仍应按条数判 FAIL
    out = GR.compare(_base(), cur, "hybrid")
    assert any("逐条变差" in f for f in out["fails"])


def test_regressed_ratio_boundary_is_strict():
    """50 条里 6 条 = 12.00% 不超过阈值（PASS），7 条 = 14% 才 FAIL。"""
    cur6 = {f"q{i}": 0.6 for i in range(50)}
    for i in range(6):
        cur6[f"q{i}"] = 0.5
    out6 = GR.compare(_base(), cur6, "hybrid")
    assert out6["fails"] == [] and out6["summary"]["regressed_limit"] == 7
    cur7 = dict(cur6)
    cur7["q6"] = 0.5
    out7 = GR.compare(_base(), cur7, "hybrid")
    assert any("逐条变差" in f for f in out7["fails"])


def test_channel_downgrade_is_regression():
    out = GR.compare(_base("hybrid"), {f"q{i}": 0.6 for i in range(50)}, "kw")
    assert any("降级" in f for f in out["fails"])


def test_channel_upgrade_skips():
    out = GR.compare(_base("kw"), {f"q{i}": 0.6 for i in range(50)}, "hybrid")
    assert out["fails"] == [] and out["summary"]["comparable"] is False


def test_golden_set_rewritten_skips():
    cur = {f"new{i}": 0.1 for i in range(50)}
    out = GR.compare(_base(), cur, "hybrid")
    assert out["fails"] == [] and out["summary"]["comparable"] is False


def test_baseline_roundtrip_and_missing(tmp_path):
    p = tmp_path / "golden_baseline.json"
    res = {"details": [{"query": "a", "recall_at_5": 0.5}, {"query": "b", "recall_at_5": None}]}
    assert GR.check_regression(res, "kw", p)["fails"] == []          # 无基线：不判失败
    GR.save_baseline(p, GR.per_query_recalls(res), "kw")
    assert GR.load_baseline(p)["per_query"] == {"a": 0.5}            # 不可记分条目不入基线
    assert not list(tmp_path.glob("*.tmp"))


# ---------------- audit_stem_repair ----------------

def _mk(path: Path, rows, overlay=()):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, q_key TEXT,"
                " q_text TEXT, a_text TEXT, answer_state TEXT, answer_source TEXT)")
    con.execute("CREATE TABLE answer_overlay(q_key TEXT PRIMARY KEY, a_text TEXT)")
    con.executemany("INSERT INTO questions VALUES(?,?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO answer_overlay VALUES(?,?)", overlay)
    con.commit()
    con.close()


def test_audit_flags_short_q_overlay_and_ghost(tmp_path):
    before, after = tmp_path / "b.db", tmp_path / "a.db"
    long_q = "什么是线程池？为什么要使用它？"
    _mk(before, [
        (1, "d", "k1", long_q, long_q + "\n线程池是一种复用线程的机制，能够降低创建销毁开销。", "ok", ""),
        (2, "d", "k2", "HashMap", "HashMap：是基于哈希表的 Map 实现，线程不安全。", "ok", "llm"),
        (3, "d", "k3", "什么是 CAS？", "什么是 CAS？", "ok", ""),
        (4, "d", "k4", "不变的题？", "正常答案", "ok", ""),
    ])
    _mk(after, [
        (1, "d", "k1", long_q, "线程池是一种复用线程的机制，能够降低创建销毁开销。", "ok", ""),
        (2, "d", "k2", "HashMap", "是基于哈希表的 Map 实现，线程不安全。", "ok", "llm"),
        (3, "d", "k3", "什么是 CAS？", "", "empty", ""),
        (4, "d", "k4", "不变的题？", "正常答案", "ok", ""),
    ], overlay=[("k2", "HashMap：旧覆盖版本仍带题干前缀")])
    summary, rows = A.run(before, after, short_q=8, min_rest=10,
                          trusted={"llm"}, sample=10, seed=1)
    assert summary["kinds"] == {"ghost": 1, "prefix": 2, "other": 0}
    by_qid = {r["qid"]: r for r in rows}
    assert {"short_q", "no_qmark", "trusted_src", "overlay_hit"} <= set(by_qid[2]["flags"])
    assert by_qid[1]["flags"] == ["sample"]            # 无风险的前缀修复进入抽样
    assert summary["overlay_polluted"] == 1            # 覆盖表仍带题干 → 下次重抽会复发
    assert summary["verdict"] == "ATTENTION"


def test_audit_reports_overlay_sha_mismatch(tmp_path):
    before, after = tmp_path / "b2.db", tmp_path / "a2.db"
    q = "什么是线程池？为什么要使用它？"
    _mk(before, [(1, "d", "k1", q, q + "\n正文内容足够长足够长", "ok", "")])
    _mk(after, [(1, "d", "k1", q, "正文内容足够长足够长", "ok", "")])
    con = sqlite3.connect(after)
    con.execute("ALTER TABLE answer_overlay ADD COLUMN a_text_sha256 TEXT")
    con.execute("INSERT INTO answer_overlay VALUES (?,?,?)", ("k1", "正文内容足够长足够长", "dead"))
    con.commit()
    con.close()
    summary, _rows = A.run(before, after, short_q=8, min_rest=10,
                           trusted=set(), sample=0, seed=1)
    assert summary["overlay_sha_mismatch"] == 1
    assert summary["verdict"] == "ATTENTION"


def test_classify_change_edge_cases():
    assert A.classify_change("题", "题", "题") is None
    assert A.classify_change("", "x", "") == "other"
    assert A.classify_change("Q", "Q 无分隔符答案", "无分隔符答案") == "other"


def test_audit_default_trusted_sources_align_with_answer_source_enum(tmp_path):
    """默认 trusted 来源对齐 docs/72 的 answer_source 枚举：llm / llm_unverified（空串=原文）。"""
    default = {s for s in A.DEFAULT_TRUSTED_SOURCES.split(",") if s}
    assert default == {"llm", "llm_unverified"}
    before, after = tmp_path / "bt.db", tmp_path / "at.db"
    _mk(before, [
        (1, "d", "k1", "HashMap", "HashMap：是基于哈希表的 Map 实现，线程安全。", "ok", "llm_unverified"),
        (2, "d", "k2", "什么是并发容器？", "什么是并发容器？\nConcurrentHashMap 等。", "ok", ""),
    ])
    _mk(after, [
        (1, "d", "k1", "HashMap", "是基于哈希表的 Map 实现，线程安全。", "ok", "llm_unverified"),
        (2, "d", "k2", "什么是并发容器？", "ConcurrentHashMap 等。", "ok", ""),
    ])
    _summary, rows = A.run(before, after, short_q=8, min_rest=10, trusted=default, sample=0, seed=1)
    by_qid = {r["qid"]: r for r in rows}
    assert "trusted_src" in by_qid[1]["flags"]
    assert "trusted_src" not in by_qid[2]["flags"]


def _load_seed_script():
    spec = importlib.util.spec_from_file_location(
        "seed_golden_baseline", ROOT / "scripts" / "seed_golden_baseline.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_baseline_validation_matches_g9():
    seed = _load_seed_script()
    good = {"queries": 50, "reviewed_count": 50, "recall_at_5": 0.53,
            "stale_expectations": [], "hidden_expectations": []}
    assert seed.validate_result(good) == []
    assert seed.validate_result({**good, "reviewed_count": 49})
    assert seed.validate_result({**good, "stale_expectations": [{"q": 1}]})
    assert seed.validate_result({**good, "hidden_expectations": [{"q": 1}]})
    assert seed.validate_result({**good, "recall_at_5": 0.39})


def test_corrupt_baseline_fails_instead_of_silently_skipping(tmp_path):
    """review 修复：基线文件存在但损坏/非法格式时，硬门必须 FAIL 而不是当作首次无基线跳过。"""
    p = tmp_path / "golden_baseline.json"
    res = {"details": [{"query": "a", "recall_at_5": 0.5}]}
    p.write_text("{not json", encoding="utf-8")
    out = GR.check_regression(res, "hybrid", p)
    assert out["fails"] and "损坏" in out["fails"][0]
    assert out["per_query"] == {"a": 0.5}
    p.write_text('{"mode": "hybrid"}', encoding="utf-8")   # 缺 per_query 也按非法处理
    assert GR.check_regression(res, "hybrid", p)["fails"]


def test_seed_rebase_anchor_requires_explicit_note(capsys):
    """--rebase-anchor 必须显式 --note 写明原因，否则不打基线、返回 2 留痕拒绝。"""
    seed = _load_seed_script()
    assert seed.main(["--rebase-anchor"]) == 2
    out = capsys.readouterr().out
    assert "--rebase-anchor" in out and "--note" in out
    # 带 note 时先被强制推到 --anchor/--force 路径，不存在库也明确报库不存在而不是“已存在请加 --force”
    assert seed.main(["--rebase-anchor", "--note", "金标重锚后重建",
                      "--db", "/nonexistent/kb.db"]) == 2
    assert "库不存在" in capsys.readouterr().out
