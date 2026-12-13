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


def _patch_opener(monkeypatch, seen, content="ok"):
    """把 `llm_client._OPENER_NOPROXY` 换成假 opener，记录请求体。

    T50（H4）之前 `chat()` 走裸 `urllib.request.urlopen`，这里改 patch opener；
    `_read_capped` 按块读，所以假响应要能多次 `read()` 并在第二次返回空。
    """
    from mianjing_kb import llm_client

    payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    class _Resp:
        def __init__(self):
            self._done = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=-1):
            if self._done:
                return b""
            self._done = True
            return payload

    class _Opener:
        def open(self, req, timeout=None):
            seen["body"] = json.loads(req.data)
            seen["url"] = req.full_url
            return _Resp()

    monkeypatch.setattr(llm_client, "_OPENER_NOPROXY", _Opener())


def test_chat_sends_think_only_when_configured(monkeypatch):
    """qwen3.5 不认 /no_think：必须发 reasoning_effort=none（/v1 不认原生 think 字段）。"""
    seen = {}
    _patch_opener(monkeypatch, seen)
    monkeypatch.delenv("LLM_THINK", raising=False)

    ls.chat("qwen3-4b", "问")
    assert "reasoning_effort" not in seen["body"] and "think" not in seen["body"]

    ls.chat("qwen3.5:4b", "问", think=False)
    assert seen["body"]["reasoning_effort"] == "none"

    monkeypatch.setenv("LLM_THINK", "0")
    ls.chat("qwen3.5:4b", "问")
    assert seen["body"]["reasoning_effort"] == "none"


# ---------- 评审 T50（H4）回归 ----------

def test_chat_uses_no_proxy_opener_not_bare_urlopen(monkeypatch):
    """不得再用裸 `urlopen`（默认 opener 带 ProxyHandler，配代理时题库原文整包外发）。"""
    from mianjing_kb import llm_client
    seen = {}
    _patch_opener(monkeypatch, seen)

    def boom(*a, **k):
        raise AssertionError("chat 仍在用裸 urllib.request.urlopen（默认 opener 带代理）")

    monkeypatch.setattr(ls.urllib.request, "urlopen", boom)
    monkeypatch.setattr(llm_client, "_OPENER", boom)          # 走 _OPENER（带默认代理）同样不行

    text, _lat = ls.chat("qwen3-4b", "题目：什么是 JVM？")
    assert text == "ok"
    assert seen["url"].endswith("/v1/chat/completions")


def test_chat_redacts_prompt_before_sending(monkeypatch):
    """发送前必须过 `llm_client.redact`：联系方式与 URL 敏感参数不得原样进请求体。

    样本刻意用 `example.com` 这类合成值——既走 `redact` 的两条遮罩路径（邮箱 → `[联系方式]`、
    URL 敏感参数 → `REDACTED`），又不会命中 `privacy_scan` 的本机路径/手机号规则。
    """
    seen = {}
    _patch_opener(monkeypatch, seen)

    def boom(*a, **k):
        raise AssertionError("chat 仍在用裸 urllib.request.urlopen（既不脱敏也不封顶）")

    monkeypatch.setattr(ls.urllib.request, "urlopen", boom)
    ls.chat("qwen3-4b",
            "题目：什么是 JVM？\n联系：zhangsan@example.com\n"
            "参考：https://example.com/api?token=abc123")
    content = seen["body"]["messages"][0]["content"]
    assert "zhangsan@example.com" not in content
    assert "token=abc123" not in content


def test_chat_reads_response_through_cap(monkeypatch):
    """响应体必须走 `_read_capped`（32MB 上限），不能 `resp.read()` 无界缓冲。"""
    from mianjing_kb import llm_client
    seen = {}
    _patch_opener(monkeypatch, seen)

    def boom(*a, **k):
        raise AssertionError("chat 仍在用裸 urllib.request.urlopen（响应体无上限）")

    monkeypatch.setattr(ls.urllib.request, "urlopen", boom)
    calls = []
    real = llm_client._read_capped

    def spy(resp, cap=llm_client.MAX_RESPONSE_BYTES):
        calls.append(cap)
        return real(resp, cap)

    monkeypatch.setattr(llm_client, "_read_capped", spy)
    ls.chat("qwen3-4b", "问")
    assert calls == [llm_client.MAX_RESPONSE_BYTES]
