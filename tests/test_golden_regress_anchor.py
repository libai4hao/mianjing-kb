# -*- coding: utf-8 -*-
"""G9 回归门补强用例：锚点基线（累计漂移）、金标哈希、不可记分查询点名。

来源：12-19 复核跟进包 tests/test_golden_regress_anchor.py（10 项）+ 本轮复核补充 2 项。
"""
from __future__ import annotations

import json
from pathlib import Path

from mianjing_kb import golden_regress as GR


def _pq(n=44, v=0.6):
    return {f"q{i:02d}": v for i in range(n)}


def _lower(pq, k, by):
    out = dict(pq)
    for q in list(out)[:k]:
        out[q] = round(out[q] - by, 4)
    return out


def _res(pq, unscorable=()):
    d = [{"query": q, "recall_at_5": r} for q, r in pq.items()]
    d += [{"query": u, "recall_at_5": None} for u in unscorable]
    return {"details": d}


def test_save_baseline_records_golden_hash(tmp_path):
    p = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid", golden_sha="abc")
    assert json.loads(p.read_text(encoding="utf-8"))["golden_sha256"] == "abc"


def test_golden_sha256_ignores_crlf(tmp_path):
    a, b = tmp_path / "a.yaml", tmp_path / "b.yaml"
    a.write_bytes("x: 1\ny: 2\n".encode()); b.write_bytes("x: 1\r\ny: 2\r\n".encode())
    assert GR.golden_sha256(a) == GR.golden_sha256(b)
    assert GR.golden_sha256(tmp_path / "missing") is None


def test_golden_change_makes_baseline_incomparable():
    base = {"mode": "hybrid", "per_query": _pq(), "golden_sha256": "old"}
    cur = _lower(_pq(), 30, 0.5)            # 惨烈下降，但金标集已换 → 不可比、不判失败
    out = GR.compare(base, cur, "hybrid", golden_sha="new")
    assert out["fails"] == [] and out["summary"]["golden_changed"] is True


def test_legacy_baseline_without_hash_still_compared():
    base = {"mode": "hybrid", "per_query": _pq()}
    cur = _lower(_pq(), 30, 0.5)
    out = GR.compare(base, cur, "hybrid", golden_sha="new")
    assert out["fails"]                      # 旧基线无哈希：照常比较，并提示
    assert any("未记金标哈希" in d for d in out["details"])


def test_channel_downgrade_not_masked_by_golden_change():
    """本轮复核补：金标集变更只该让「均值/逐条」不可比，不能把向量表丢失的通道降级一起跳过。"""
    base = {"mode": "hybrid", "per_query": _pq(), "golden_sha256": "old"}
    out = GR.compare(base, _pq(), "kw", golden_sha="new")
    assert any("通道降级" in f for f in out["fails"])


def test_anchor_catches_cumulative_drift_rolling_misses(tmp_path):
    """每次发布 3 条查询各掉 0.5：单次 mean 降 0.034 / 变差 3 条，滚动门（5pp / 6 条）次次放行；
    累计到第 3 次 9 条、mean 降 0.102，锚点门（8pp / 9 条）才抓到。"""
    v0 = _pq(v=0.60)
    anchor = GR.save_baseline(tmp_path / GR.ANCHOR_BASELINE_NAME, v0, "hybrid", golden_sha="g")
    rolling = tmp_path / GR.DEFAULT_BASELINE_NAME
    qs = list(v0)
    cur, with_anchor, without_anchor = v0, [], []
    for step in range(3):
        nxt = dict(cur)
        for q in qs[step * 3:(step + 1) * 3]:
            nxt[q] = round(nxt[q] - 0.5, 4)
        GR.save_baseline(rolling, cur, "hybrid", golden_sha="g")      # 模拟"发布成功后滚动基线被覆盖"
        with_anchor.append(bool(GR.check_regression(_res(nxt), "hybrid", rolling,
                                                    anchor_path=anchor)["fails"]))
        without_anchor.append(bool(GR.check_regression(_res(nxt), "hybrid", rolling)["fails"]))
        cur = nxt
    assert without_anchor == [False, False, False]    # 旧接口：漏洞真实存在
    assert with_anchor == [False, False, True]        # 补丁：第 3 次被锚点抓到


def test_missing_anchor_is_skipped_not_failed(tmp_path):
    rolling = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid")
    r = GR.check_regression(_res(_pq()), "hybrid", rolling, anchor_path=tmp_path / "none.json")
    assert r["fails"] == []


def test_corrupt_anchor_fails(tmp_path):
    rolling = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid")
    (tmp_path / "a.json").write_text("{bad", encoding="utf-8")
    r = GR.check_regression(_res(_pq()), "hybrid", rolling, anchor_path=tmp_path / "a.json")
    assert any("锚点基线损坏" in f for f in r["fails"])


def test_channel_degradation_not_reported_twice(tmp_path):
    rolling = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid")
    anchor = GR.save_baseline(tmp_path / "a.json", _pq(), "hybrid")
    r = GR.check_regression(_res(_pq()), "kw", rolling, anchor_path=anchor)
    assert len([f for f in r["fails"] if "通道降级" in f]) == 1


def test_anchor_checked_even_when_rolling_baseline_missing(tmp_path):
    """本轮复核补：滚动基线被删/首次迁移但锚点在时，仍要对锚点比较，不能让删文件关掉累计漂移保护。"""
    anchor = GR.save_baseline(tmp_path / GR.ANCHOR_BASELINE_NAME, _pq(v=0.6), "hybrid")
    r = GR.check_regression(_res(_pq(v=0.5)), "hybrid", tmp_path / "none.json", anchor_path=anchor)
    assert any("锚点" in f and "均值" in f for f in r["fails"])


def test_unscorable_queries_are_named():
    r = GR.check_regression(_res(_pq(), unscorable=["域外题A", "域外题B"]), "hybrid",
                            Path("/nonexistent/baseline.json"))
    assert r["summary"]["unscorable"] == ["域外题A", "域外题B"]
    assert any("unscorable=2" in d for d in r["details"])


def test_golden_path_hash_flows_into_result(tmp_path):
    g = tmp_path / "g.yaml"; g.write_text("a: 1\n", encoding="utf-8")
    r = GR.check_regression(_res(_pq()), "hybrid", tmp_path / "none.json", golden_path=g)
    assert r["golden_sha256"] == GR.golden_sha256(g)


def test_stale_anchor_after_golden_change_warns_instead_of_silent_skip(tmp_path):
    """金标重锚后锚点不可比：不能静默 skipped，必须 WARN 并点名 --rebase-anchor 重建。"""
    rolling = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid", golden_sha="old")
    anchor = GR.save_baseline(tmp_path / GR.ANCHOR_BASELINE_NAME, _pq(), "hybrid", golden_sha="old")
    g = tmp_path / "new.yaml"; g.write_text("queries:\n- q: new\n", encoding="utf-8")
    r2 = GR.check_regression(_res(_pq()), "hybrid", rolling, anchor_path=anchor, golden_path=g)
    assert r2["fails"] == []
    assert len(r2["warns"]) == 1 and "--rebase-anchor" in r2["warns"][0]
    assert r2["summary"]["anchor_warning"] is True
    assert any("WARN" in d for d in r2["details"])


def test_anchor_mode_upgrade_also_warns(tmp_path):
    """通道升级让锚点不可比同样要 WARN（同一静默失效路径）。"""
    rolling = GR.save_baseline(tmp_path / "b.json", _pq(), "kw")
    anchor = GR.save_baseline(tmp_path / GR.ANCHOR_BASELINE_NAME, _pq(), "kw")
    r = GR.check_regression(_res(_pq()), "hybrid", rolling, anchor_path=anchor)
    assert r["fails"] == [] and r["warns"] and r["summary"]["anchor_warning"] is True


# ---------- 2026-12-20：6 条无期望查询的弃答回归与 relevance_floor 阈值保护 ----------

def _refusal_res(insufficient=True, floor=0.85, *, false_positive=False, unchecked=False):
    d = [{"query": q, "recall_at_5": r} for q, r in _pq().items()]
    for i in range(6):
        d.append({
            "query": f"no_answer_{i}",
            "recall_at_5": None,
            "no_answer_false_positive": false_positive if i == 0 else False,
            "insufficient": (None if unchecked else insufficient),
            "relevance_checked": not unchecked,
            "relevance_floor": floor,
            "best_distance": 0.90 if insufficient else 0.60,
        })
    return {"details": d, "relevance_floor": floor, "no_answer_queries": 6}


def test_refusal_baseline_roundtrip_and_pass(tmp_path):
    res = _refusal_res()
    bl = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid",
                          refusal=GR.extract_refusal(res))
    payload = json.loads(bl.read_text(encoding="utf-8"))
    assert payload["refusal"]["relevance_floor"] == 0.85
    assert len(payload["refusal"]["per_query"]) == 6
    r = GR.check_regression(res, "hybrid", bl)
    assert r["fails"] == []
    assert r["summary"]["refusal"]["queries"] == 6
    assert r["summary"]["refusal"]["insufficient"] == 6
    assert any("refusal: 6/6 insufficient" in d for d in r["details"])


def test_refusal_false_sufficient_fails(tmp_path):
    base = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid",
                            refusal=GR.extract_refusal(_refusal_res()))
    r = GR.check_regression(_refusal_res(insufficient=False, false_positive=True),
                            "hybrid", base)
    assert any("弃答回归" in f for f in r["fails"])
    assert r["summary"]["refusal"]["false_sufficient"] == 6


def test_refusal_false_sufficient_fails_even_without_baseline(tmp_path):
    r = GR.check_regression(_refusal_res(insufficient=False),
                            "hybrid", tmp_path / "missing.json")
    assert any("弃答回归" in f for f in r["fails"])


def test_refusal_unchecked_warns_not_fails(tmp_path):
    base = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid",
                            refusal=GR.extract_refusal(_refusal_res()))
    r = GR.check_regression(_refusal_res(unchecked=True), "hybrid", base)
    assert r["fails"] == []
    assert any("未做弃答判定" in w for w in r["warns"])
    assert r["summary"]["refusal"]["unchecked"] == 6
    assert r["summary"].get("refusal_warning") is True


def test_refusal_relevance_floor_drift_fails(tmp_path):
    base = GR.save_baseline(tmp_path / "b.json", _pq(), "hybrid",
                            refusal=GR.extract_refusal(_refusal_res(floor=0.85)))
    r = GR.check_regression(_refusal_res(floor=0.80), "hybrid", base)
    assert any("relevance_floor 变化" in f for f in r["fails"])


def test_kw_mode_does_not_enforce_refusal_check(tmp_path):
    """kw 通道没有相关性下限（insufficient=None），不能按 hybrid 口径判失败。"""
    base = GR.save_baseline(tmp_path / "b.json", _pq(), "kw")
    res = _refusal_res(insufficient=None, unchecked=True, floor=None)
    r = GR.check_regression(res, "kw", base)
    assert r["fails"] == []
