# -*- coding: utf-8 -*-
"""chunk_drift_report.classify 判定用例（纯函数，不碰库/语料）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "chunk_drift_report", ROOT / "scripts" / "chunk_drift_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CD = _load()
classify, structured = CD.classify, CD.structured


def F(**k):
    base = {"nonempty": 50, "bullets": 0, "numbered": 0, "qmarks": 0}
    base.update(k); return base


def test_stale_fewer_needs_both_abs_and_ratio():
    assert "STALE_FEWER" in classify(16, 4, 4, F(), 3, 0.2)
    assert "STALE_FEWER" not in classify(34, 33, 33, F(), 3, 0.2)       # 差 1：噪声
    assert "STALE_FEWER" not in classify(103, 100, 100, F(), 3, 0.2)    # 差 3 但占比 3%


def test_stale_more_flags_rows_current_chunker_cannot_reproduce():
    assert "STALE_MORE" in classify(31, 53, 42, F(), 3, 0.2)


def test_zero_both_requires_structure():
    assert "ZERO_BOTH_STRUCTURED" in classify(0, 0, 0, F(bullets=35), 3, 0.2)
    assert "ZERO_BOTH_STRUCTURED" in classify(0, 0, 0, F(numbered=4), 3, 0.2)
    assert "ZERO_BOTH_STRUCTURED" not in classify(0, 0, 0, F(), 3, 0.2)       # 真·无题文档
    assert "ZERO_BOTH_STRUCTURED" not in classify(0, 5, 5, F(bullets=35), 3, 0.2)


def test_giant_answer_and_unrecognized_numbered():
    fl = classify(8, 5, 5, F(), 3, 0.2, {"max_a": 9382, "unrec": 25})
    assert "GIANT_ANSWER" in fl and "UNREC_NUMBERED" in fl
    assert "UNREC_NUMBERED" not in classify(48, 48, 48, F(), 3, 0.2, {"max_a": 500, "unrec": 39})  # 题数更多：不报


def test_all_inactive():
    assert "ALL_INACTIVE" in classify(5, 5, 0, F(), 3, 0.2)


def test_structured_thresholds():
    assert structured(F(qmarks=3)) and not structured(F(qmarks=2, bullets=7, numbered=2))
