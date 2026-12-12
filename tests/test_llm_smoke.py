# -*- coding: utf-8 -*-
"""llm_smoke 抽样回归（候选 R6-8）：库里可用行少于 --n 时不得死循环。"""
import json
import sqlite3
import threading

import pytest

from mianjing_kb import llm_smoke as ls


def _make_db(tmp_path, n_rows):
    p = tmp_path / "kb.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE questions (qid INTEGER PRIMARY KEY, q_text TEXT, "
                "a_text TEXT, qtype TEXT, conf TEXT)")
    types = ["八股", "算法", "HR", "场景", "项目"]
    for i in range(1, n_rows + 1):
        con.execute("INSERT INTO questions VALUES (?,?,?,?,?)",
                    (i, f"面试题{i}？", "答" * 120, types[i % len(types)], "high"))
    con.commit()
    con.close()
    return p


def test_sample_questions_returns_all_when_rows_fewer_than_n(tmp_path):
    """旧实现 while len(picked)<n and rows: rng.choice 在候选耗尽后原地打转（永动循环）。"""
    p = _make_db(tmp_path, 3)
    box = {}

    def work():
        box["picked"] = ls.sample_questions(10, db_path=p)

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout=15)
    if th.is_alive():
        pytest.fail("sample_questions 在候选不足时死循环（R6-8）")
    assert len(box["picked"]) == 3
    assert len({q["qid"] for q in box["picked"]}) == 3      # 不重复


def test_sample_questions_caps_at_n(tmp_path):
    p = _make_db(tmp_path, 30)
    picked = ls.sample_questions(10, db_path=p)
    assert len(picked) == 10
    assert len({q["qid"] for q in picked}) == 10


def test_t2_prompt_renders_without_touching_json_braces():
    """模板里带 JSON 示例，只能用显式替换渲染（format 会 KeyError）。"""
    out = ls._t2_prompt("basic", "题目X", "答案Y")
    assert "题目X" in out and "答案Y" in out
    assert '{"qtype":' in out          # JSON 示例原样保留
    assert "{q}" not in out and "{a}" not in out


def test_t2_prompt_versions_are_distinct():
    """rubric 版要带五类判别口径，basic 版保持历史口径；未知名字直接拒绝。"""
    assert "判别口径" in ls.T2_PROMPTS["rubric"]
    assert "判定顺序" in ls.T2_PROMPTS["rubric"]
    assert "判别口径" not in ls.T2_PROMPTS["basic"]
    with pytest.raises(ValueError):
        ls.run("m", 1, 1, tasks=("t2",), t2_prompt="nope")


def _patch_urlopen(monkeypatch, seen):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data)
        return _Resp()

    monkeypatch.setattr(ls.urllib.request, "urlopen", fake_urlopen)


def test_chat_sends_think_only_when_configured(monkeypatch):
    """qwen3.5 不认 /no_think：必须发 reasoning_effort=none（/v1 不认原生 think 字段）。"""
    seen = {}
    _patch_urlopen(monkeypatch, seen)
    monkeypatch.delenv("LLM_THINK", raising=False)

    ls.chat("qwen3-4b", "问")
    assert "reasoning_effort" not in seen["body"] and "think" not in seen["body"]

    ls.chat("qwen3.5:4b", "问", think=False)
    assert seen["body"]["reasoning_effort"] == "none"

    monkeypatch.setenv("LLM_THINK", "0")
    ls.chat("qwen3.5:4b", "问")
    assert seen["body"]["reasoning_effort"] == "none"
