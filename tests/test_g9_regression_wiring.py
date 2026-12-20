# -*- coding: utf-8 -*-
"""G9 回归门接线测试：baseline_path 显式开关、放行原因、清单摘要与基线历史。

不依赖真实库：eval_retrieval 用假实现替换，REPO_ROOT 指到临时目录。
"""
from __future__ import annotations

import sys
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mianjing_kb import eval_retrieval as ER  # noqa: E402
from mianjing_kb import golden_regress as GR  # noqa: E402
from mianjing_kb import refresh as R  # noqa: E402


def _res(recall: float, n: int = 50, *, per: dict | None = None, **over) -> dict:
    per = per if per is not None else {f"q{i}": recall for i in range(n)}
    out = {"recall_at_5": round(sum(per.values()) / len(per), 4), "reviewed_count": n,
           "queries": n, "scored_queries": n, "stale_expectations": [],
           "hidden_expectations": [], "reanchored_expectations": [],
           "details": [{"query": q, "recall_at_5": v} for q, v in per.items()]}
    out.update(over)
    return out


@pytest.fixture()
def env(tmp_path, monkeypatch):
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "golden_queries.yaml").write_text("queries: []\n", encoding="utf-8")
    monkeypatch.setattr(R, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(ER, "load_queries", lambda p: [])
    state = {"res": _res(0.6)}
    monkeypatch.setattr(ER, "evaluate_golden", lambda *a, **k: state["res"])
    return tmp_path, state


def test_without_baseline_path_no_regression_and_no_per_query(env):
    """发布后写 verify_report 的调用不传 baseline_path：不做回归比较，也不带逐条明细。"""
    tmp, state = env
    g = R.g9_golden_queries(tmp / "shadow.db")
    assert g["state"] == "PASS"
    assert "per_query" not in g["detail"] and "regression" not in g["detail"]
    assert not any("regression=" in d for d in g["details"])


def test_first_publish_with_baseline_path_passes_and_records_per_query(env):
    tmp, state = env
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=tmp / "golden_baseline.json")
    assert g["state"] == "PASS"
    assert len(g["detail"]["per_query"]) == 50
    assert any("regression=skipped" in d for d in g["details"])


def test_regression_fails_and_message_points_to_override(env):
    tmp, state = env
    bl = tmp / "golden_baseline.json"
    GR.save_baseline(bl, {f"q{i}": 0.6 for i in range(50)}, "kw")
    state["res"] = _res(0.5)                                   # 均值降 0.1，仍高于 0.40
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl)
    assert g["state"] == "FAIL"
    assert any("均值" in f for f in g["fails"])
    assert any("--accept-golden-regression" in f for f in g["fails"])


def test_accept_reason_overrides_regression_only(env):
    tmp, state = env
    bl = tmp / "golden_baseline.json"
    GR.save_baseline(bl, {f"q{i}": 0.6 for i in range(50)}, "kw")
    state["res"] = _res(0.5)
    reason = "换嵌入模型，已复核"
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl, accept_regression=reason)
    assert g["state"] == "PASS"
    assert g["detail"]["regression_accepted"] == reason
    assert any("ACCEPTED" in d or "accepted" in d for d in g["details"])
    # 绝对线不可放行
    state["res"] = _res(0.3)
    g2 = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl, accept_regression=reason)
    assert g2["state"] == "FAIL" and any("< 0.4" in f for f in g2["fails"])
    # stale / hidden / 未全审不可放行
    state["res"] = _res(0.6, stale_expectations=["x"])
    g3 = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl, accept_regression=reason)
    assert g3["state"] == "FAIL" and any("已不在库内" in f for f in g3["fails"])
    state["res"] = _res(0.6, hidden_expectations=["x"])
    g4 = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl, accept_regression=reason)
    assert g4["state"] == "FAIL" and any("隐藏" in f for f in g4["fails"])
    state["res"] = _res(0.6, reviewed_count=2)
    g5 = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl, accept_regression=reason)
    assert g5["state"] == "FAIL" and any("尚未全量人工审核" in f for f in g5["fails"])


def test_save_baseline_only_after_pass_and_prunes_history(tmp_path, monkeypatch):
    gates = [{"id": "G9", "state": "PASS",
              "detail": {"mode": "hybrid", "per_query": {"a": 0.5, "b": 1.0}}}]
    hist = tmp_path / R.GOLDEN_BASELINE_DIR
    hist.mkdir()
    for i in range(R.GOLDEN_BASELINE_KEEP + 2):
        (hist / f"golden_baseline-20200101-0000{i:02d}.json").write_text("{}", encoding="utf-8")
    assert R._save_golden_baseline(tmp_path, gates, note="t") is None
    files = sorted(p.name for p in hist.glob("golden_baseline-*.json"))
    assert len(files) == R.GOLDEN_BASELINE_KEEP
    assert "golden_baseline-20200101-000000.json" not in files    # 最旧的历史被裁掉
    base = GR.load_baseline(tmp_path / GR.DEFAULT_BASELINE_NAME)
    assert base["mode"] == "hybrid" and base["per_query"] == {"a": 0.5, "b": 1.0}

    before = (tmp_path / GR.DEFAULT_BASELINE_NAME).read_text(encoding="utf-8")
    bad = [{"id": "G9", "state": "FAIL", "detail": {"per_query": {"a": 0.0}}}]
    assert "未更新" in R._save_golden_baseline(tmp_path, bad, note="t")
    assert (tmp_path / GR.DEFAULT_BASELINE_NAME).read_text(encoding="utf-8") == before

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(R.GR, "save_baseline", boom)
    msg = R._save_golden_baseline(tmp_path, gates, note="t")
    assert msg and "写入失败" in msg and "disk full" in msg


def test_g9_passes_golden_sha_into_detail_and_baseline(env):
    """复核跟进：G9 把金标哈希带进 detail，_save_golden_baseline 写进主基线与历史基线。"""
    tmp, _state = env
    bl = tmp / "golden_baseline.json"
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl)
    assert g["state"] == "PASS"
    sha = GR.golden_sha256(tmp / "eval" / "golden_queries.yaml")
    assert g["detail"]["golden_sha256"] == sha
    assert R._save_golden_baseline(tmp, [g], note="t") is None
    assert GR.load_baseline(bl)["golden_sha256"] == sha
    hist = list((tmp / R.GOLDEN_BASELINE_DIR).glob("golden_baseline-*.json"))
    assert len(hist) == 1 and GR.load_baseline(hist[0])["golden_sha256"] == sha


def test_g9_compares_sibling_anchor_baseline_even_without_rolling(env):
    """复核跟进：锚点基线按滚动基线同目录的 golden_anchor.json 自动发现，滚动基线缺失也照常比较。"""
    tmp, state = env
    GR.save_baseline(tmp / GR.ANCHOR_BASELINE_NAME, {f"q{i}": 0.6 for i in range(50)},
                     "kw", golden_sha=GR.golden_sha256(tmp / "eval" / "golden_queries.yaml"))
    state["res"] = _res(0.5)                                   # 降 10pp > 锚点 8pp；滚动基线缺失只跳过
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=tmp / "golden_baseline.json")
    assert g["state"] == "FAIL"
    assert any("锚点" in f and "均值" in f for f in g["fails"])
    assert any("regression=skipped" in d for d in g["details"])
    assert g["detail"]["regression"]["anchor"]["mean_drop"] == 0.1


def test_g9_warns_when_anchor_invalidated_by_golden_change(env):
    """金标重锚后锚点基线不可比：G9 状态 WARN（不阻断），提示显式 --rebase-anchor 重建。"""
    tmp, state = env
    GR.save_baseline(tmp / GR.ANCHOR_BASELINE_NAME, {f"q{i}": 0.6 for i in range(50)},
                     "kw", golden_sha="old-hash")
    state["res"] = _res(0.6)
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=tmp / "golden_baseline.json")
    assert g["state"] == "WARN" and g["fails"] == []
    assert any("--rebase-anchor" in w for w in g["detail"]["regression_warnings"])
    assert any("regression=WARN" in d for d in g["details"])
    # 硬门 WARN 不阻止切换（与非锚点告警口径一致）
    others = [{"id": gid, "state": "PASS", "level": "硬"} for gid in R.REQUIRED_GATES if gid != "G9"]
    assert R.check_gates(others + [g]) == []


def test_manifest_summary_has_no_per_query():
    gates = [{"id": "G9", "state": "PASS",
              "detail": {"recall_at_5": 0.6, "mode": "hybrid", "per_query": {"a": 1.0},
                         "regression": {"mean_drop": 0.0}, "regression_accepted": "换模型原因说明"}}]
    s = R._golden_summary(gates)
    assert "per_query" not in s and s["recall_at_5"] == 0.6 and "regression" in s
    assert s["regression_accepted"] == "换模型原因说明"


def test_short_accept_reason_is_rejected_before_any_lock(capsys):
    assert R.main(["--accept-golden-regression", "短"]) == 2
    out = capsys.readouterr().out
    assert "至少 8 个字符" in out and "ABORT" in out


def test_g9_fails_on_no_answer_refusal_regression(env):
    """6 条无期望查询在 hybrid 下未判 insufficient → 直接 FAIL（不是 WARN/不阻断）。"""
    tmp, state = env
    con = sqlite3.connect(str(tmp / "shadow.db"))
    con.execute("CREATE TABLE vec_questions(x)")
    con.commit()
    con.close()
    res = _res(0.6, no_answer_queries=6, refusal_checked=6, refusal_insufficient=5,
               refusal_false_sufficient=["域外题A"], relevance_floor=0.85)
    res["details"].append({
        "query": "域外题A", "recall_at_5": None, "no_answer_false_positive": True,
        "insufficient": False, "relevance_checked": True, "relevance_floor": 0.85,
        "best_distance": 0.6,
    })
    state["res"] = res
    g = R.g9_golden_queries(tmp / "shadow.db")
    assert g["state"] == "FAIL"
    assert any("弃答回归" in f for f in g["fails"])
    assert g["detail"]["refusal"]["insufficient"] == 5
    assert g["detail"]["refusal"]["relevance_floor"] == 0.85


def test_save_baseline_persists_refusal_snapshot_and_manifest_hides_it(tmp_path):
    snap = {"relevance_floor": 0.85, "queries": 1,
            "per_query": {"域外题": {"insufficient": True, "false_positive": False,
                                     "checked": True, "best_distance": 0.9}}}
    gates = [{"id": "G9", "state": "PASS",
              "detail": {"mode": "hybrid", "per_query": {"a": 0.5}, "golden_sha256": "h",
                         "refusal": {"queries": 1, "insufficient": 1, "relevance_floor": 0.85},
                         "refusal_snapshot": snap}}]
    assert R._save_golden_baseline(tmp_path, gates, note="t") is None
    base = GR.load_baseline(tmp_path / GR.DEFAULT_BASELINE_NAME)
    assert base["refusal"] == snap
    manifest_summary = R._golden_summary(gates)
    assert "refusal_snapshot" not in manifest_summary and manifest_summary["refusal"]["queries"] == 1


def test_warn_records_pending_baseline_event_and_pass_clears_it(tmp_path):
    """G9 WARN 不覆盖旧滚动基线，但必须落待处理事件；下次 PASS 更新基线并清除事件。"""
    import json
    bl = tmp_path / GR.DEFAULT_BASELINE_NAME
    GR.save_baseline(bl, {"a": 0.4}, "hybrid", golden_sha="h")
    warn_gate = {"id": "G9", "state": "WARN",
                 "warns": ["G9 锚点基线失效（too_few_common，累计漂移保护未生效）"],
                 "detail": {"mode": "hybrid", "per_query": {"a": 0.5},
                            "golden_sha256": "h",
                            "regression_warnings": ["G9 锚点基线失效（too_few_common，累计漂移保护未生效）"]}}
    msg = R._save_golden_baseline(tmp_path, [warn_gate], note="t")
    assert "WARN" in msg and "未更新" in msg and R.GOLDEN_PENDING_NAME in msg
    assert GR.load_baseline(bl)["per_query"] == {"a": 0.4}       # 旧快照保留
    pending_file = tmp_path / R.GOLDEN_PENDING_NAME
    pending = json.loads(pending_file.read_text(encoding="utf-8"))
    assert pending["state"] == "WARN" and "锚点" in pending["warnings"][0]
    assert pending["golden_sha256"] == "h"
    pass_gate = {"id": "G9", "state": "PASS",
                 "detail": {"mode": "hybrid", "per_query": {"a": 0.5},
                            "golden_sha256": "h"}}
    assert R._save_golden_baseline(tmp_path, [pass_gate], note="t") is None
    assert GR.load_baseline(bl)["per_query"] == {"a": 0.5}
    assert not pending_file.exists()


def test_g9_refusal_unchecked_warn_message_is_not_anchor_wording(env):
    """无期望查询未做弃答判定也会走 WARN，但提示必须写“弃答”，不能误报成锚点基线失效。"""
    tmp, state = env
    con = sqlite3.connect(str(tmp / "shadow.db"))
    con.execute("CREATE TABLE vec_questions(x)")
    con.commit()
    con.close()
    bl = tmp / "golden_baseline.json"
    GR.save_baseline(bl, {f"q{i}": 0.6 for i in range(50)}, "hybrid")
    res = _res(0.6, no_answer_queries=1, refusal_checked=0, refusal_insufficient=0,
               refusal_false_sufficient=[], relevance_floor=0.85)
    res["details"].append({
        "query": "域外题B", "recall_at_5": None, "no_answer_false_positive": False,
        "insufficient": None, "relevance_checked": False, "relevance_floor": 0.85,
        "best_distance": None,
    })
    state["res"] = res
    g = R.g9_golden_queries(tmp / "shadow.db", baseline_path=bl)
    assert g["state"] == "WARN" and g["fails"] == []
    assert any("弃答" in d and "regression=WARN" in d for d in g["details"])
    assert not any("锚点基线失效" in d for d in g["details"])
    assert g["detail"]["regression_warnings"]
