# -*- coding: utf-8 -*-
"""probe_provider 的离线单测：不联网，用假的 post 覆盖 4 项探针与兼容性开关。

覆盖点：
  1. build_chat_payload —— SCNet 的 system 独立字段 / max_tokens 必填；DeepSeek 的 messages system
  2. parse_json_loose —— 带围栏、带前后缀、嵌套、坏 JSON
  3. estimate_cost —— 价格换算
  4. probe —— P1..P4 全通过 / system 不生效 / json 不生效 / 缺 key / 网络错
  5. resolve_key —— --key 优先于环境变量
"""
from __future__ import annotations


from mianjing_kb import probe_provider as pp  # noqa: E402


# ---------- 1. payload 兼容性 ----------
def test_scnet_payload_uses_system_field_and_max_tokens():
    p = pp.build_chat_payload(pp.PROVIDERS["scnet"], "deepseek-v4.1-flash",
                              "系统提示", "用户问题", max_tokens=64)
    assert p["system"] == "系统提示"
    assert p["messages"] == [{"role": "user", "content": "用户问题"}]
    assert p["max_tokens"] == 64
    assert "response_format" not in p


def test_deepseek_payload_keeps_system_message():
    p = pp.build_chat_payload(pp.PROVIDERS["deepseek"], "deepseek-flash",
                              "系统提示", "用户问题", max_tokens=64)
    assert "system" not in p
    assert p["messages"][0] == {"role": "system", "content": "系统提示"}
    assert p["messages"][1]["role"] == "user"


def test_json_mode_adds_response_format():
    p = pp.build_chat_payload(pp.PROVIDERS["scnet"], "m", "s", "u", json_mode=True)
    assert p["response_format"] == {"type": "json_object"}


# ---------- 2. JSON 抠取 ----------
def test_parse_json_plain():
    assert pp.parse_json_loose('{"qtype":"八股"}') == {"qtype": "八股"}


def test_parse_json_with_fence():
    txt = "```json\n{\"qtype\":\"算法\",\"difficulty\":4}\n```"
    assert pp.parse_json_loose(txt)["difficulty"] == 4


def test_parse_json_with_prefix_and_suffix():
    txt = '好的，结果如下：{"a":1} 希望有帮助'
    assert pp.parse_json_loose(txt) == {"a": 1}


def test_parse_json_nested_braces():
    txt = 'prefix {"a":{"b":2}} suffix'
    assert pp.parse_json_loose(txt)["a"]["b"] == 2


def test_parse_json_broken_returns_none():
    assert pp.parse_json_loose('{"a":') is None
    assert pp.parse_json_loose("") is None
    assert pp.parse_json_loose("[1,2]") is None      # 只接受对象


# ---------- 3. 成本 ----------
def test_estimate_cost():
    assert pp.estimate_cost(1_000_000, 1_000_000, (1.0, 4.0)) == 5.0
    assert pp.estimate_cost(420, 40, (1.0, 4.0)) == 0.0006
    assert pp.estimate_cost(1000, 1000, (0.0, 0.0)) == 0.0


# ---------- 4. key 解析 ----------
def test_resolve_key_prefers_arg(monkeypatch):
    monkeypatch.setenv("SCNET_KEY", "from-env")
    assert pp.resolve_key(pp.PROVIDERS["scnet"], "from-arg") == "from-arg"


def test_resolve_key_env_fallback(monkeypatch):
    monkeypatch.setenv("SCNET_KEY", "from-env")
    assert pp.resolve_key(pp.PROVIDERS["scnet"], None) == "from-env"


def test_resolve_key_missing(monkeypatch):
    monkeypatch.delenv("SCNET_KEY", raising=False)
    assert pp.resolve_key(pp.PROVIDERS["scnet"], None) == ""


# ---------- 5. probe 全链路（假 post） ----------
def _fake_ok(url, payload, key, timeout=30.0):
    if url.endswith("/models"):
        return 200, {"data": [{"id": "deepseek-v4.1-flash"}, {"id": "qwen-plus"}]}
    system = ""
    if payload and payload.get("system"):
        system = payload["system"]
    elif payload and payload["messages"][0]["role"] == "system":
        system = payload["messages"][0]["content"]
    user = payload["messages"][-1]["content"]
    if "暗号" in user or "暗号" in system:
        content = pp.DARK_MARK if pp.DARK_MARK in system else "我不知道"
    elif payload.get("response_format"):
        content = '{"qtype":"八股","difficulty":3}'
    else:
        content = "好"
    return 200, {"choices": [{"message": {"content": content}}],
                 "usage": {"prompt_tokens": 11, "completion_tokens": 2}}


def test_probe_all_green(monkeypatch):
    monkeypatch.setattr(pp, "post", _fake_ok)
    r = pp.probe("scnet", "deepseek-v4.1-flash", key="k")
    assert r["p1_models"]["ok"] and r["p1_models"]["model_in_list"]
    assert r["p2_text"]["ok"] and r["p2_text"]["tokens"] == [11, 2]
    assert r["p3_system"]["ok"]
    assert r["p4_json"]["ok"] and r["p4_json"]["parsed"]["qtype"] == "八股"
    assert r["verdict"]["可用"] is True


def test_probe_detects_system_not_honored(monkeypatch):
    def fake(url, payload, key, timeout=30.0):
        if url.endswith("/models"):
            return 200, {"data": [{"id": "m"}]}
        # provider 忽略独立 system 字段：回固定话术
        return 200, {"choices": [{"message": {"content": '{"qtype":"八股"}'}}],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 5}}
    monkeypatch.setattr(pp, "post", fake)
    r = pp.probe("scnet", "m", key="k")
    assert r["p3_system"]["ok"] is False
    assert "system_field" in r["verdict"]["需要改配置"]
    assert r["verdict"]["可用"] is False


def test_probe_detects_json_not_honored(monkeypatch):
    def fake(url, payload, key, timeout=30.0):
        if url.endswith("/models"):
            return 200, {"data": [{"id": "m"}]}
        if "暗号" in payload["messages"][-1]["content"]:
            return 200, {"choices": [{"message": {"content": pp.DARK_MARK}}]}
        if payload.get("response_format"):
            return 200, {"choices": [{"message": {"content": "抱歉，我不能输出 JSON。"}}]}
        return 200, {"choices": [{"message": {"content": "好"}}]}
    monkeypatch.setattr(pp, "post", fake)
    r = pp.probe("deepseek", "m", key="k")
    assert r["p4_json"]["ok"] is False
    assert "json_mode" in r["verdict"]["需要改配置"]


def test_probe_missing_key():
    r = pp.probe("scnet", "m", key="")
    assert "缺 key" in r["fatal"]


def test_probe_network_error(monkeypatch):
    monkeypatch.setattr(pp, "post", lambda *a, **k: (0, {"error": "URLError: timeout"}))
    r = pp.probe("deepseek", "m", key="k")
    assert r["p1_models"]["ok"] is False
    assert r["p2_text"]["status"] == 0
    assert r["verdict"]["可用"] is False


def test_local_provider_skips_json():
    r = pp.probe("local", "qwen3-4b", key="", skip_json=False)
    # local 的 json_mode=unsupported，应为 skipped；无 key 也允许（非 local 才要求 key）
    assert r.get("p4_json", {}).get("skipped") is True


# ---------- 6. 输出脱敏 ----------
def test_scrub_masks_key_anywhere():
    assert pp.scrub("Bearer sk-abc / sk-abc", "sk-abc") == "Bearer *** / ***"
    assert pp.scrub("no secret here", "") == "no secret here"


def test_main_masks_key_in_printed_json(monkeypatch, capsys):
    """provider 错误体回显 key 时，探针输出不能原样打印。"""

    def fake_probe(provider, model, key=None, timeout=30.0, skip_json=False):
        return {"provider": provider,
                "p2_text": {"error": f"401 invalid key {key}"},
                "verdict": {"可用": False}}

    monkeypatch.setattr(pp, "probe", fake_probe)
    assert pp.main(["--provider", "deepseek", "--model", "m", "--key", "sk-secret-123"]) == 1
    out = capsys.readouterr().out
    assert "sk-secret-123" not in out
    assert "***" in out


# ---------- 7. 网络出口加固（候选 R6-21） ----------

def test_post_uses_hardened_opener(monkeypatch):
    """R6-21：探针必须复用 llm_client._OPENER（禁 file:// 等协议、防 redirect）并走
    _read_capped 封顶读取，而不是裸 urlopen。"""
    import io
    import json as _json
    import urllib.error
    import urllib.request

    from mianjing_kb import llm_client

    def no_bare_urlopen(*a, **k):
        raise AssertionError("probe 不应再走裸 urlopen（未经 _OPENER 协议/重定向加固）")

    monkeypatch.setattr(urllib.request, "urlopen", no_bare_urlopen)

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            if not hasattr(self, "_stream"):
                self._stream = io.BytesIO(b'{"ok": 1}')
            return self._stream.read(n)

    seen = []

    def fake_urlopen(req, timeout=None, **kw):
        seen.append((req.full_url, timeout))
        return FakeResp()

    def boom(*a, **k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(llm_client._OPENER, "open", fake_urlopen)
    st, resp = pp.post("https://api.example.com/v1/chat/completions", {"a": 1}, "sk-k1", timeout=3.0)
    assert st == 200 and resp == {"ok": 1}
    assert seen and seen[0][0].startswith("https://") and seen[0][1] == 3.0

    monkeypatch.setattr(llm_client._OPENER, "open", boom)
    st, resp = pp.post("https://api.example.com", {}, "k")
    assert st == 0 and resp["error"].startswith("URLError")

    # 密钥出现在 URL 或 payload 里都不能外泄（_OPENER.reset 会换掉旧 opener，这里直接验请求头）
    captured = {}

    def capture(req, timeout=None, **kw):
        captured["hdr"] = req.get_header("Authorization")
        captured["body"] = req.data
        return FakeResp()

    monkeypatch.setattr(llm_client._OPENER, "open", capture)
    pp.post("https://api.example.com", {"q": "hello"}, "sk-secret-9")
    assert captured["hdr"] == "Bearer sk-secret-9"
    assert _json.loads(captured["body"])["q"] == "hello"



# ---------- 评审 T84 回归 ----------

def test_parse_json_tolerates_leading_stray_brace():
    """T84：前导多余 `}` 会让 depth 变负、整段扫描失效（后续 `{` 只能把 depth 归零）。

    本实现是 llm_client 引用的唯一一份（`llm_client.py:47`），修这里同时修 `chat_json`。
    """
    assert pp.parse_json_loose('} {"a": 1}') == {"a": 1}
    assert pp.parse_json_loose('}} 前言 {"a": {"b": 2}} 尾巴') == {"a": {"b": 2}}
    assert pp.parse_json_loose('} 没有对象') is None


def test_post_non_json_body_normalized_to_network_error(monkeypatch):
    """T84：200 + 非 JSON（网关返回 HTML）必须归一为 (0, {"error"})，不能抛 ValueError 穿透。

    T54 只在 `llm_client._post` 修了这一类，probe 的副本没跟上。
    """
    import io

    from mianjing_kb import llm_client

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            if not hasattr(self, "_s"):
                self._s = io.BytesIO(b"<html>bad gateway sk-abc123</html>")
            return self._s.read(n)

    monkeypatch.setattr(llm_client._OPENER, "open", lambda req, timeout=None, **kw: FakeResp())
    st, resp = pp.post("https://api.example.com", {"a": 1}, "sk-abc123")
    assert st == 0
    assert "不是 JSON" in resp["error"]
    assert "sk-abc123" not in resp["error"]        # 本次 key 必须被抹掉


def test_post_error_body_capped_and_double_scrubbed(monkeypatch):
    """T84：错误体也要封顶读取 + 双重脱敏（通用 sk-/Bearer 规则 + 本次 key）。"""
    import io
    import json
    import urllib.error

    from mianjing_kb import llm_client

    def raise_http(body: bytes):
        def fake_open(req, timeout=None, **kw):
            raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {},
                                        io.BytesIO(body))
        monkeypatch.setattr(llm_client._OPENER, "open", fake_open)

    # 1) 正常长度的错误体：本次 key 与通用 sk- 规则都必须抹掉
    raise_http('{"error": "Bearer sk-leaked-token 无效"}'.encode("utf-8"))
    st, resp = pp.post("https://api.example.com", {"a": 1}, "sk-leaked-token")
    assert st == 401
    dumped = json.dumps(resp, ensure_ascii=False)
    assert "sk-leaked-token" not in dumped
    assert "***" in dumped or "[LLM_KEY]" in dumped   # 通用规则生效（具体占位符由 llm_client 决定）

    # 2) 超长错误体：封顶读取，不把整个 body 读进内存（原先 e.read() 无上限）
    raise_http(b"y" * (llm_client.MAX_RESPONSE_BYTES + 1024))
    st, resp = pp.post("https://api.example.com", {"a": 1}, "k")
    assert st == 401
    assert "上限" in resp["error"]
