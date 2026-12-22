# -*- coding: utf-8 -*-
"""llm_client 离线测试：配置路由 / 缺 key 指引 / 重试退避 / JSON 宽松解析 / 脱敏。"""

import urllib.error
import urllib.request

import pytest
from mianjing_kb.llm_client import (ConfigError, chat, chat_json, redact,  # noqa: E402
                        resolve_config)
import mianjing_kb.llm_client as lc  # noqa: E402


# ---------------- 出口重定向 ----------------
def test_config_local_defaults():
    cfg = resolve_config(env={})
    assert cfg["provider"] == "local" and cfg["base"].endswith("/v1")
    assert cfg["concurrency"] == 1 and cfg["json_mode"] is False
    # 2026-12-12 换代：local 默认 qwen3.5:4b，且默认关思考链（否则 42s/题）
    assert cfg["model"] == "qwen3.5:4b"
    assert cfg["think"] is False


class _FakeRedirectingOpener:
    def open(self, req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 302, "Found",
                                     {"Location": "https://evil.example/v1"}, None)


def test_redirect_handler_never_follows():
    """urllib 默认跟随重定向会把 POST 体与 Authorization 一起转给新主机。"""
    handler = lc._RefuseRedirect()
    req = urllib.request.Request("https://a.example/v1/chat/completions",
                                 data=b"{}", method="POST")
    assert handler.redirect_request(req, None, 307, "Temporary Redirect",
                                    {"Location": "https://b.example"}, "https://b.example") is None


def test_post_reports_refused_redirect_without_leaking_key(monkeypatch):
    # 回环 base 走无代理 opener（2026-12-10 评审 C4），所以这里要替换的是 _OPENER_NOPROXY
    monkeypatch.setattr(lc, "_OPENER_NOPROXY", _FakeRedirectingOpener())
    cfg = {"base": "http://127.0.0.1:11434/v1", "key": "sk-secret-123", "timeout": 5.0}
    st, body = lc._post(cfg, {"model": "m"})
    assert st == 302
    assert "重定向被拒绝" in body["error"]
    assert "sk-secret-123" not in body["error"]


# ---------------- 2026-12-10 评审 C4：回环端点禁用代理 ----------------

class _RecordingOpener:
    def __init__(self, tag, used):
        self.tag, self.used = tag, used

    def open(self, req, timeout=0):
        self.used.append(self.tag)
        raise urllib.error.URLError("不真连")


def test_local_endpoint_bypasses_proxy(monkeypatch):
    """回环端点不脱敏、不要求外发授权；若走代理，题库原文会整包发给代理服务器。"""
    used = []
    monkeypatch.setattr(lc, "_OPENER", _RecordingOpener("proxy", used))
    monkeypatch.setattr(lc, "_OPENER_NOPROXY", _RecordingOpener("noproxy", used))
    st, _ = lc._post({"base": "http://127.0.0.1:11434/v1", "key": "", "timeout": 1.0},
                     {"model": "m"})
    assert st == 0 and used == ["noproxy"]
    used.clear()
    lc._post({"base": "https://api.example.com/v1", "key": "", "timeout": 1.0,
              "allow_content_upload": True}, {"model": "m"})
    assert used == ["proxy"]          # 远程端点保持原行为（可能确实需要代理出网）


# ---------------- 2026-12-10 评审 C5：失败尝试记账 ----------------

def _local_cfg():
    return {"base": "http://127.0.0.1:11434/v1", "key": "", "timeout": 1.0,
            "model": "m", "provider": "local"}


def test_chat_reports_failed_attempts_on_success(monkeypatch):
    calls = {"n": 0}

    def fake_post(cfg, payload):
        calls["n"] += 1
        if calls["n"] < 3:
            return 503, {"error": "busy"}
        return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    monkeypatch.setattr(lc, "_post", fake_post)
    monkeypatch.setattr(lc, "_rate_wait", lambda cfg: None)
    out = chat(_local_cfg(), "s", "u", retries=3, sleep=0)
    assert out["failed_attempts"] == 2 and out["tokens"] == 15


def test_chat_error_carries_attempts(monkeypatch):
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: (503, {"error": "busy"}))
    monkeypatch.setattr(lc, "_rate_wait", lambda cfg: None)
    with pytest.raises(RuntimeError) as ei:
        chat(_local_cfg(), "s", "u", retries=3, sleep=0)
    assert ei.value.attempts == 3
    assert not hasattr(ei.value, "usage")      # 无 usage：调用方必须按 attempts 保守补账


def test_config_online_requires_key_with_guidance():
    with pytest.raises(ConfigError) as ei:
        resolve_config(env={"LLM_PROVIDER": "online"})
    assert "LLM_KEY" in str(ei.value) and "SetEnvironmentVariable" in str(ei.value)


def test_config_online_with_key_and_overrides():
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "sk-x",
                              "LLM_MODEL": "deepseek-flash", "LLM_CONCURRENCY": "8"})
    assert cfg["key"] == "sk-x" and cfg["concurrency"] == 8
    assert cfg["json_mode"] is True and cfg["price"] == (1.0, 4.0)


def test_config_bad_provider():
    with pytest.raises(ConfigError):
        resolve_config(env={"LLM_PROVIDER": "midway"})


def test_config_thinking_disabled_for_structured_output():
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                              "LLM_THINKING": "disabled"})
    assert cfg["thinking"] == "disabled"


def test_config_thinking_invalid_rejected():
    with pytest.raises(ConfigError, match="LLM_THINKING"):
        resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                            "LLM_THINKING": "maybe"})


def test_config_rpm_parsed_and_invalid_rejected():
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_RPM": "5"})
    assert cfg["rpm"] == 5.0
    assert resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k"})["rpm"] == 0.0
    with pytest.raises(ConfigError, match="LLM_RPM"):
        resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_RPM": "0"})


# ---------------- P2：LLM_JSON_MODE 覆盖 ----------------
def test_json_mode_override_off_for_compatible_endpoint():
    """换用不支持 response_format 的在线端点（vLLM/部分通义）→ 手动关掉 json_mode。"""
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_JSON_MODE": "0"})
    assert cfg["json_mode"] is False


def test_json_mode_override_on_for_local():
    """本地端点若支持 json_object（如 llama.cpp server）→ 手动打开。"""
    cfg = resolve_config(env={"LLM_JSON_MODE": "true"})
    assert cfg["json_mode"] is True


@pytest.mark.parametrize("val", ["1", "yes", "ON", "false", "no", "Off"])
def test_json_mode_accepts_common_boolean_spellings(val):
    cfg = resolve_config(env={"LLM_JSON_MODE": val})
    assert isinstance(cfg["json_mode"], bool)


def test_json_mode_invalid_raises_config_error():
    with pytest.raises(ConfigError, match="LLM_JSON_MODE"):
        resolve_config(env={"LLM_JSON_MODE": "maybe"})


# ---------------- P2：LLM_PRICE 校验 ----------------
def test_price_valid_pair():
    cfg = resolve_config(env={"LLM_PRICE": "1,4"})
    assert cfg["price"] == (1.0, 4.0)


def test_price_bad_value_raises_config_error_not_value_error():
    with pytest.raises(ConfigError, match="LLM_PRICE") as ei:
        resolve_config(env={"LLM_PRICE": "bad"})
    assert "输入价,输出价" in str(ei.value)


def test_price_single_value_rejected():
    """单值会让预算只算输入价、低估成本——明确拒绝而非静默补齐。"""
    with pytest.raises(ConfigError, match="LLM_PRICE"):
        resolve_config(env={"LLM_PRICE": "1"})


def test_price_three_values_rejected():
    with pytest.raises(ConfigError, match="LLM_PRICE"):
        resolve_config(env={"LLM_PRICE": "1,4,9"})


def test_price_negative_rejected():
    with pytest.raises(ConfigError, match="LLM_PRICE"):
        resolve_config(env={"LLM_PRICE": "-1,4"})


def test_price_empty_uses_provider_default():
    assert resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})["price"] == (1.0, 4.0)
    assert resolve_config(env={})["price"] == (0.0, 0.0)


# ---------------- 配置解析一致性（2026-11-18 review：裸 ValueError/AttributeError） ----------------
@pytest.mark.parametrize("key,val", [("LLM_CONCURRENCY", "bad"), ("LLM_TIMEOUT", "bad")])
def test_numeric_config_bad_value_raises_config_error(key, val):
    """并发/超时坏值须与 LLM_PRICE 同为 ConfigError（带变量名），不裸 ValueError 崩栈。"""
    with pytest.raises(ConfigError, match=key) as ei:
        resolve_config(env={key: val})
    assert "当前" in str(ei.value)


@pytest.mark.parametrize("key", ["LLM_CONCURRENCY", "LLM_TIMEOUT", "LLM_JSON_MODE", "LLM_PRICE"])
def test_config_non_string_value_raises_config_error(key):
    """编程式调用传非字符串（int）不得裸 AttributeError，须 ConfigError。"""
    with pytest.raises(ConfigError, match=key):
        resolve_config(env={key: 123})


@pytest.mark.parametrize("key,val,expected", [
    ("LLM_CONCURRENCY", "4", 4),
    ("LLM_TIMEOUT", "12.5", 12.5),
])
def test_numeric_config_valid_values(key, val, expected):
    assert resolve_config(env={key: val})[key.lower().replace("llm_", "")] == expected


@pytest.mark.parametrize("key,val", [("LLM_CONCURRENCY", "0"), ("LLM_CONCURRENCY", "-1"),
                                     ("LLM_TIMEOUT", "0"), ("LLM_TIMEOUT", "-5")])
def test_numeric_config_rejects_nonpositive(key, val):
    with pytest.raises(ConfigError, match=key):
        resolve_config(env={key: val})


# ---------------- P1：NaN/Inf 不得绕过价格与预算校验 ----------------
@pytest.mark.parametrize("raw", ["nan,1", "1,nan", "inf,4", "4,inf", "-inf,4",
                                 "1e9999,4", "1,-1e9999"])
def test_price_non_finite_rejected(raw):
    """nan 参与 `< 0` 比较恒为 False；价格变 nan 后 cost>budget 永不成立 → 必须拒。"""
    with pytest.raises(ConfigError, match="LLM_PRICE"):
        resolve_config(env={"LLM_PRICE": raw})


@pytest.mark.parametrize("key,raw", [
    ("LLM_TIMEOUT", "nan"), ("LLM_TIMEOUT", "inf"), ("LLM_TIMEOUT", "-inf"),
    ("LLM_TIMEOUT", "1e9999"), ("LLM_RPM", "nan"), ("LLM_RPM", "inf"),
])
def test_non_finite_numeric_config_rejected(key, raw):
    """超时/限流配成 nan/inf 会让 `<= 0` 检查失效，请求可能永不超时或节流失常。"""
    with pytest.raises(ConfigError, match=key):
        resolve_config(env={key: raw})


def test_remote_zero_price_passes_resolve_but_fails_budget_guard():
    """P1-2.1 的配置组合：provider=local + 远程 base + 已开外发 → 价格仍为 0。

    resolve_config 允许（单次 chat 由 opt-in 闸把关），批量入口必须被预算守卫拦下，
    否则 cost 恒为 0、--budget 永不触发。
    """
    cfg = resolve_config(env={"LLM_PROVIDER": "local", "LLM_BASE": "https://api.example.com/v1",
                              "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    assert cfg["local_endpoint"] is False and cfg["price"] == (0.0, 0.0)
    with pytest.raises(ConfigError, match="价格"):
        lc.require_remote_budget(cfg, 10.0)


def test_budget_guard_allows_local_endpoint():
    cfg = resolve_config(env={})
    assert cfg["local_endpoint"] is True
    lc.require_remote_budget(cfg, 0.0)          # 本机回环不产生 API 费用


@pytest.mark.parametrize("budget", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_budget_guard_rejects_bad_budget_on_remote(budget):
    cfg = {"base": "https://api.example.com/v1", "price": (1.0, 4.0), "local_endpoint": False}
    with pytest.raises(ConfigError, match="budget"):
        lc.require_remote_budget(cfg, budget)


@pytest.mark.parametrize("price", [(0.0, 0.0), (float("nan"), 4.0), (float("inf"), 4.0),
                                   (-1.0, 4.0), (1.0,)])
def test_budget_guard_rejects_bad_price_on_remote(price):
    cfg = {"base": "https://api.example.com/v1", "price": price, "local_endpoint": False}
    with pytest.raises(ConfigError, match="价格"):
        lc.require_remote_budget(cfg, 1.0)


def test_budget_guard_infers_endpoint_when_key_missing():
    """手工构造的 cfg（脚本/测试替身）没有 local_endpoint：必须按 base 推断，不能默认放行。"""
    with pytest.raises(ConfigError, match="价格"):
        lc.require_remote_budget({"base": "https://api.example.com/v1", "price": (0.0, 0.0)}, 5.0)
    lc.require_remote_budget({"base": "", "price": (0.0, 0.0)}, 0.0)    # 纯离线规则配置


# ---------------- 脱敏 ----------------
def test_redact_all_kinds():
    t, hit = redact("联系 13812345678 或 me@qq.com，微信 wx_abc123，"       # privacy-scan: allow 合成样例
                    "身份证 11010119900307867X，见 https://blog.example.com/post")
    assert hit
    assert "13812345678" not in t and "me@qq.com" not in t                 # privacy-scan: allow
    assert "wx_abc123" not in t and "11010119900307867X" not in t
    # 技术文档 URL 是题干上下文，不遮罩（2026-11-20 修订）
    assert "https://blog.example.com/post" in t
    assert t.count("[联系方式]") == 4


def test_redact_clean_text_noop():
    t, hit = redact("什么是 HashMap 的扩容机制？默认容量 16。")
    assert not hit and "HashMap" in t


def test_redact_preserves_technical_identifiers_containing_wx_or_qq():
    raw = "wxWidgets、weixinWidgets、qq.com 与 wxWidgetsQQ 是什么？"
    clean, hit = redact(raw)
    assert not hit
    assert clean == raw


@pytest.mark.parametrize("raw", ["微信 wx_abc123", "wx: abcdef", "QQ123456",
                                 "weixin: abcdef", "微信号：abcdef", "微信号码：abcdef",
                                 "weixin号：abcdef", "wx号：abcdef", "qq号码：abcdef"])
def test_redact_contact_forms_still_masked(raw):
    clean, hit = redact(raw)
    assert hit
    assert "[联系方式]" in clean
    assert raw not in clean


def test_redact_url_keeps_path_but_strips_credentials_and_token():
    """URL 不整段删；但 user:pass@ 和 token/signature query 不能发给模型。"""
    t, hit = redact("参考 https://user:pass@host/docs/a?token=abc&x=1 与 "
                    "https://blog.example.com/post?x=a%2Fb")
    assert hit
    assert "user:pass@" not in t and "token=abc" not in t
    assert "https://host/docs/a?token=REDACTED&x=1" in t
    assert "https://blog.example.com/post?x=a%2Fb" in t


@pytest.mark.parametrize(("raw", "expected"), [
    ("https://host/docs#access_token=abc&token_type=Bearer",
     "https://host/docs#access_token=REDACTED&token_type=Bearer"),
    ("https://host/docs#/callback?signature=abc&state=ok",
     "https://host/docs#/callback?signature=REDACTED&state=ok"),
    ("https://host/docs#token=abc&x=a%2Fb",
     "https://host/docs#token=REDACTED&x=a%2Fb"),
    ("https://host/docs#oauth_token=abc&x=1",
     "https://host/docs#oauth_token=REDACTED&x=1"),
    ("https://host/docs?x=1;token=abc",
     "https://host/docs?x=1;token=REDACTED"),
    ("https://host/docs?x=1&amp;token=abc&amp;y=2",
     "https://host/docs?x=1&amp;token=REDACTED&amp;y=2"),
    ("https://host/a,b?token=abc",
     "https://host/a,b?token=REDACTED"),
    ("https://host/?;token=abc",
     "https://host/?;token=REDACTED"),
    ("https://host/docs#token=abc?x=1",
     "https://host/docs#token=REDACTED?x=1"),
])
def test_redact_url_strips_sensitive_fragment_params(raw, expected):
    clean, hit = redact(raw)
    assert hit
    assert clean == expected


def test_redact_url_matches_case_insensitive_scheme():
    clean, hit = redact("HTTPS://host/docs#token=abc")
    assert hit
    assert "token=abc" not in clean and "token=REDACTED" in clean


def test_redact_malformed_url_does_not_return_secret_verbatim():
    assert redact("https://[bad]/?token=abc") == ("[URL]", True)


def test_redact_urls_separated_by_ascii_comma():
    clean, hit = redact("https://a/?x=1,https://u:p@b/?token=s")
    assert hit
    assert clean == "https://a/?x=1,https://b/?token=REDACTED"


def test_redact_url_preserves_non_sensitive_fragment():
    raw = "https://host/docs#installation?x=a%2Fb"
    assert redact(raw) == (raw, False)


# ---------------- chat：重试退避 / 4xx 快速失败 ----------------
def _fake_post_factory(script):
    """script = [(status, resp), ...]，耗尽后抛 AssertionError。"""
    calls = []

    def fake_post(cfg, payload):
        calls.append(payload)
        if not script:
            raise AssertionError("脚本耗尽")
        return script.pop(0)

    return fake_post, calls


def test_chat_retries_on_529_then_succeeds(monkeypatch):
    from mianjing_kb import llm_client as lc
    fake, calls = _fake_post_factory([
        (429, {"error": "rate"}),
        (503, {"error": "unavailable"}),
        (200, {"choices": [{"message": {"content": "好"}}], "usage": {"prompt_tokens": 3}}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = chat(cfg, "s", "u", retries=3, sleep=0)
    assert r["text"] == "好" and r["tokens"] == 3 and len(calls) == 3


def test_chat_think_only_when_llm_think_set(monkeypatch):
    """local 默认模型已是 qwen3.5，默认就发 reasoning_effort=none（否则思考链把时延拉到 42s）；
    显式 LLM_THINK=1 时不下发（交回模型默认）；线上端点一律不带 Ollama 专有字段。"""
    from mianjing_kb import llm_client as lc
    ok = (200, {"choices": [{"message": {"content": "好"}}], "usage": {}})

    fake, calls = _fake_post_factory([ok])
    monkeypatch.setattr(lc, "_post", fake)
    chat(resolve_config(env={"LLM_PROVIDER": "local"}), "s", "u", retries=1, sleep=0)
    assert calls[0]["reasoning_effort"] == "none" and "think" not in calls[0]

    fake, calls = _fake_post_factory([ok])
    monkeypatch.setattr(lc, "_post", fake)
    chat(resolve_config(env={"LLM_PROVIDER": "local", "LLM_THINK": "1"}), "s", "u", retries=1, sleep=0)
    assert "reasoning_effort" not in calls[0] and "think" not in calls[0]

    # 回滚到 qwen3-4b 时也可显式关掉该字段
    fake, calls = _fake_post_factory([ok])
    monkeypatch.setattr(lc, "_post", fake)
    chat(resolve_config(env={"LLM_PROVIDER": "local", "LLM_MODEL": "qwen3-4b", "LLM_THINK": "1"}),
         "s", "u", retries=1, sleep=0)
    assert "reasoning_effort" not in calls[0]

    # 远程端点不带 Ollama 专有字段
    fake, calls = _fake_post_factory([ok])
    monkeypatch.setattr(lc, "_post", fake)
    chat(resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                             "LLM_ALLOW_CONTENT_UPLOAD": "1", "LLM_THINK": "0"}),
         "s", "u", retries=1, sleep=0)
    assert "reasoning_effort" not in calls[0] and "think" not in calls[0]


def test_ollama_think_env_parsing():
    from mianjing_kb.llm_client import ConfigError, ollama_think
    assert ollama_think({}) is None
    assert ollama_think({"LLM_THINK": ""}) is None
    assert ollama_think({"LLM_THINK": "off"}) is False
    assert ollama_think({"LLM_THINK": "1"}) is True
    with pytest.raises(ConfigError):
        ollama_think({"LLM_THINK": "maybe"})


def test_chat_returns_split_token_counts(monkeypatch):
    """F5/bug4：chat 返回 prompt/completion 拆分计数（tokens 保留合计，向后兼容）。"""
    from mianjing_kb import llm_client as lc
    fake, _ = _fake_post_factory([
        (200, {"choices": [{"message": {"content": "好"}}],
               "usage": {"prompt_tokens": 420, "completion_tokens": 40}}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = chat(cfg, "s", "u", retries=1, sleep=0)
    assert r["prompt_tokens"] == 420 and r["completion_tokens"] == 40
    assert r["tokens"] == 460


def test_chat_surfaces_finish_reason(monkeypatch):
    """R6-22：truncated 是"答案不可信"的信号，chat 必须透传 finish_reason 供下游判定。"""
    from mianjing_kb import llm_client as lc
    fake, _ = _fake_post_factory([
        (200, {"choices": [{"message": {"content": "半截答案"}, "finish_reason": "length"}],
               "usage": {"prompt_tokens": 90, "completion_tokens": 128}}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = chat(cfg, "s", "u", retries=1, sleep=0)
    assert r.get("finish_reason") == "length"


def test_chat_fast_fail_on_401(monkeypatch):
    from mianjing_kb import llm_client as lc
    fake, calls = _fake_post_factory([(401, {"error": "bad key"})])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    with pytest.raises(RuntimeError, match="401"):
        chat(cfg, "s", "u", retries=3, sleep=0)
    assert len(calls) == 1          # 4xx 不重试


def test_chat_json_loose_parse_and_retry_hint(monkeypatch):
    from mianjing_kb import llm_client as lc
    fake, calls = _fake_post_factory([
        (200, {"choices": [{"message": {"content": "废话前缀 {\"a\": 1} 尾巴"}}]}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = chat_json(cfg, "s", "u", retries=1, sleep=0)
    assert r["obj"] == {"a": 1}          # 宽松解析抠出 JSON
    assert cfg["json_mode"] is True and calls[0]["response_format"] == {"type": "json_object"}


def test_chat_json_parse_fail_returns_none(monkeypatch):
    from mianjing_kb import llm_client as lc
    fake, _ = _fake_post_factory([(200, {"choices": [{"message": {"content": "完全不是JSON"}}]})])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = chat_json(cfg, "s", "u", retries=1, sleep=0)
    assert r["obj"] is None and r.get("parse_failed") is True


def test_is_truncated_covers_provider_variants():
    """截断标记不止 "length"：Anthropic 报 max_tokens、部分网关报 max_output_tokens。"""
    from mianjing_kb import llm_client as lc
    for finish in ("length", "max_tokens", "max_output_tokens"):
        assert lc.is_truncated({"finish_reason": finish}) is True
    for finish in ("stop", "", None):
        assert lc.is_truncated({"finish_reason": finish}) is False
    assert lc.is_truncated(None) is False


def test_chat_json_truncated_never_trusts_partial_json(monkeypatch):
    """JSON 被 max_tokens 截断时宽松解析可能抠出半截 obj——必须强制失效并打标。"""
    from mianjing_kb import llm_client as lc
    fake, _ = _fake_post_factory([
        (200, {"choices": [{"message": {"content": "{\"topic\": \"Java基础\", \"qtype\": \"八股\"}"},
                           "finish_reason": "length"}],
               "usage": {"prompt_tokens": 60, "completion_tokens": 200}}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = lc.chat_json(cfg, "s", "u", retries=1, sleep=0)
    assert r["truncated"] is True and r["finish_reason"] == "length"
    assert r["obj"] is None and r.get("parse_failed") is True   # 半截结论不得被当有效标签
    assert "Java基础" in r["text"]                              # 原文留给诊断
    assert r["completion_tokens"] == 200                        # usage 照常计费


def test_chat_json_stop_still_parses(monkeypatch):
    """没被截断的响应行为不变（回归护栏）。"""
    from mianjing_kb import llm_client as lc
    fake, _ = _fake_post_factory([
        (200, {"choices": [{"message": {"content": "{\"a\": 1}"}, "finish_reason": "stop"}]}),
    ])
    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    r = lc.chat_json(cfg, "s", "u", retries=1, sleep=0)
    assert r["truncated"] is False and r["obj"] == {"a": 1}


# ---------------- 批次三 R4：num_ctx 透传（docs/13 §5 接口契约） ----------------
def test_num_ctx_parsed_and_default_none():
    """LLM_NUM_CTX 正整数透传，缺省 None（不设不透传）。"""
    assert resolve_config(env={"LLM_NUM_CTX": "8192"})["num_ctx"] == 8192
    assert resolve_config(env={})["num_ctx"] is None


def test_num_ctx_invalid_raises_config_error():
    """非法 num_ctx（0/负数/非数字）→ ConfigError，不静默。"""
    for bad in ("0", "-4", "abc"):
        with pytest.raises(ConfigError):
            resolve_config(env={"LLM_NUM_CTX": bad})


def test_num_ctx_only_passed_for_local(monkeypatch):
    """options 是 Ollama 原生字段：online 端点带上去可能直接 400 → 只对 local 透传。"""
    from mianjing_kb import llm_client as lc
    seen = []

    def fake(cfg, payload):
        seen.append(payload)
        return 200, {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(lc, "_post", fake)
    online = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    lc.chat({**online, "num_ctx": 8192}, "s", "u", retries=1)
    assert "options" not in seen[-1]
    local = resolve_config(env={})
    lc.chat({**local, "num_ctx": 8192}, "s", "u", retries=1)
    assert seen[-1]["options"] == {"num_ctx": 8192}


def test_no_sleep_after_final_attempt(monkeypatch):
    """末次失败后不再空等退避：retries=2 只该睡 1 次。"""
    from mianjing_kb import llm_client as lc
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: (0, {"error": "boom"}))
    sleeps: list[float] = []
    monkeypatch.setattr(lc.time, "sleep", lambda s: sleeps.append(s))
    with pytest.raises(RuntimeError, match="boom"):
        lc.chat(resolve_config(env={}), "s", "u", retries=2, sleep=1.0)
    assert len(sleeps) == 1


def test_chat_payload_num_ctx_passthrough(monkeypatch):
    """num_ctx 设置时 payload 带 options.num_ctx；None 时不带 options 键。"""
    from mianjing_kb import llm_client as lc
    seen = []

    def fake_post(cfg, payload):
        seen.append(payload)
        return 200, {"choices": [{"message": {"content": "ok"}}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(lc, "_post", fake_post)
    base = {"base": "http://127.0.0.1:11434/v1", "key": "", "model": "m", "timeout": 5, "json_mode": False}
    lc.chat({**base, "num_ctx": 8192}, "s", "u", retries=1)
    assert seen[-1]["options"] == {"num_ctx": 8192}
    lc.chat({**base, "num_ctx": None}, "s", "u", retries=1)
    assert "options" not in seen[-1]


def test_rate_wait_spaces_requests(monkeypatch):
    """rpm=5 时第二次请求至少等 12 秒；rpm=0 不等待。"""
    from mianjing_kb import llm_client as lc
    sleeps = []
    lc._RATE_NEXT = 0.0
    monkeypatch.setattr(lc.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(lc.time, "sleep", lambda s: sleeps.append(s))
    lc._rate_wait({"rpm": 5})
    lc._rate_wait({"rpm": 5})
    assert sleeps == [12.0]
    sleeps.clear()
    lc._rate_wait({"rpm": 0})
    lc._rate_wait({"rpm": 0})
    assert sleeps == []
    lc._RATE_NEXT = 0.0


def test_chat_payload_thinking_disabled_passthrough(monkeypatch):
    """DeepSeek/Qiniu V4 默认思考会吃光 max_tokens；disabled 必须原样进 payload。"""
    from mianjing_kb import llm_client as lc
    seen = []

    def fake_post(cfg, payload):
        seen.append(payload)
        return 200, {"choices": [{"message": {"content": "ok"}}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(lc, "_post", fake_post)
    base = {"base": "http://127.0.0.1:11434/v1", "key": "", "model": "m", "timeout": 5, "json_mode": False}
    lc.chat({**base, "thinking": "disabled"}, "s", "u", retries=1)
    assert seen[-1]["thinking"] == {"type": "disabled"}
    lc.chat({**base, "thinking": None}, "s", "u", retries=1)
    assert "thinking" not in seen[-1]

# ---------------- 密钥脱敏（README 承诺：日志/重试/异常不留 LLM_KEY） ----------------
def test_scrub_secret_masks_config_key_and_patterns():
    from mianjing_kb.llm_client import scrub_secret
    cfg = {"key": "sk-live-abcdef123456"}
    assert scrub_secret("bad key sk-live-abcdef123456 here", cfg) == "bad key [LLM_KEY] here"
    assert "sk-othersecret" not in scrub_secret("got sk-othersecret", cfg)
    assert "Authorization: Bearer [LLM_KEY]" == scrub_secret(
        "Authorization: Bearer abc.def-123456", cfg)


def test_runtime_error_never_contains_key(monkeypatch):
    """重试耗尽的 RuntimeError 必须清洗服务端回显的 key。"""
    from mianjing_kb import llm_client as lc
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "sk-live-abcdef123456", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    monkeypatch.setattr(lc, "_post", lambda c, p: (
        500, {"error": "invalid Authorization: Bearer sk-live-abcdef123456"}))
    with pytest.raises(RuntimeError) as ei:
        lc.chat(cfg, "s", "u", retries=1)
    assert "sk-live-abcdef123456" not in str(ei.value)
    assert "[LLM_KEY]" in str(ei.value)


def test_online_content_upload_requires_explicit_opt_in(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or (200, {}))
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k"})
    assert cfg["allow_content_upload"] is False
    with pytest.raises(ConfigError, match="LLM_ALLOW_CONTENT_UPLOAD"):
        chat(cfg, "system", "question", retries=1)
    assert calls == []


def test_online_content_upload_explicit_opt_in(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    assert cfg["allow_content_upload"] is True
    assert chat(cfg, "system", "question", retries=1)["text"] == "ok"
    assert len(calls) == 1


def test_online_chat_redacts_at_final_network_boundary(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    phone = "138" + "12345678"
    lc.chat(cfg, "联系人：李四", f"姓名：张三；地址：上海市浦东新区测试路 1 号；手机号：{phone}",
            retries=1)
    sent = calls[0]["messages"]
    wire = "\n".join(item["content"] for item in sent)
    for secret in ("李四", "张三", "上海市浦东新区", phone):
        assert secret not in wire
    assert wire.count("[个人信息]") >= 3


def test_online_chat_retry_keeps_redaction(monkeypatch):
    """JSON 重试会改写 system，不能把未脱敏的原文重新拼回去。"""
    from mianjing_kb import llm_client as lc
    calls = []

    def fake(cfg, payload):
        calls.append(payload)
        if len(calls) == 1:
            return 500, {"error": "temporary"}
        return 200, {"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}}

    monkeypatch.setattr(lc, "_post", fake)
    cfg = resolve_config(env={"LLM_PROVIDER": "online", "LLM_KEY": "k",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    phone = "138" + "12345678"
    lc.chat_json(cfg, "联系人：李四", f"姓名：张三；手机号：{phone}", retries=2, sleep=0)
    wire = "\n".join(m["content"] for c in calls for m in c["messages"])
    for secret in ("李四", "张三", phone):
        assert secret not in wire


def test_redact_structured_identity_address_passport_and_bank():
    raw = "姓名：张三；住址：上海市浦东新区示例路 1 号；护照号：E12345678；银行卡号：6222021234567890"
    clean, hit = redact(raw)
    assert hit
    for value in ("张三", "上海市浦东新区", "E12345678", "6222021234567890"):
        assert value not in clean
    assert clean.count("[个人信息]") >= 4


# ---------------- 外发边界按实际 endpoint 判定（provider 不再是通行证） ----------------

def test_is_local_endpoint_only_loopback():
    from mianjing_kb.llm_client import is_local_endpoint as loc
    for base in ("http://127.0.0.1:11434/v1", "http://localhost:1234/v1",
                 "http://127.8.9.10/v1", "http://[::1]:8080/v1"):
        assert loc(base), base
    for base in ("https://example.com/v1", "http://192.168.1.9:11434/v1",
                 "https://api.deepseek.com/v1", "http://10.0.0.5/v1"):
        assert not loc(base), base


def test_invalid_base_is_rejected():
    for bad in ("ftp://127.0.0.1/v1", "http://user:pass@example.com/v1",
                "http:///v1", "127.0.0.1:11434/v1"):
        with pytest.raises(ConfigError, match="LLM_BASE"):
            resolve_config(env={"LLM_BASE": bad, "LLM_PROVIDER": "local"})


def test_local_provider_remote_base_without_opt_in_is_blocked(monkeypatch):
    """P1：local + 远程 LLM_BASE 曾经绕过授权检查，这里必须一个请求都不发。"""
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or (200, {}))
    cfg = resolve_config(env={"LLM_PROVIDER": "local",
                              "LLM_BASE": "https://example.com/v1",
                              "LLM_KEY": "k"})
    assert cfg["local_endpoint"] is False and cfg["allow_content_upload"] is False
    with pytest.raises(ConfigError, match="LLM_ALLOW_CONTENT_UPLOAD"):
        chat(cfg, "system", "question", retries=1)
    assert calls == []


def test_local_provider_remote_base_with_opt_in_redacts(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    phone = "138" + "12345678"
    cfg = resolve_config(env={"LLM_PROVIDER": "local", "LLM_BASE": "https://example.com/v1",
                              "LLM_KEY": "k", "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    assert chat(cfg, "联系人：李四", f"姓名：张三；手机号：{phone}", retries=1)["text"] == "ok"
    wire = "\n".join(m["content"] for m in calls[0]["messages"])
    for secret in ("李四", "张三", phone):
        assert secret not in wire
    assert "[个人信息]" in wire


def test_post_refuses_remote_without_opt_in_even_if_chat_skipped():
    """网络层最后一道闸：直接调 _post 也发不出去，密钥不会随请求泄露。"""
    from mianjing_kb import llm_client as lc
    cfg = resolve_config(env={"LLM_PROVIDER": "local", "LLM_BASE": "https://example.com/v1",
                              "LLM_KEY": "sk-live-abcdef123456"})
    with pytest.raises(ConfigError, match="LLM_ALLOW_CONTENT_UPLOAD"):
        lc._post(cfg, {"model": "m", "messages": []})


def test_local_loopback_needs_no_opt_in(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={})
    assert cfg["local_endpoint"] is True
    assert chat(cfg, "s", "u", retries=1)["text"] == "ok"
    assert len(calls) == 1 and calls[0]["messages"][1]["content"].endswith("/no_think")


@pytest.mark.parametrize("base,expected", [
    ("http://127.0.0.1:11434/v1", True),
    ("http://ollama.internal:11434/v1", True),
    ("http://127.0.0.1:8080/v1", False),
    ("https://api.deepseek.com/v1", False),
])
def test_no_think_only_for_ollama_endpoint(monkeypatch, base, expected):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_BASE": base, "LLM_KEY": "k",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    chat(cfg, "s", "u", json_mode=False, retries=1)
    assert calls[0]["messages"][1]["content"].endswith("/no_think") is expected


def test_no_think_uses_config_json_mode_for_ollama(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_JSON_MODE": "0"})
    chat_json(cfg, "s", "u", retries=1)
    assert calls[0]["messages"][1]["content"].endswith("/no_think")
    cfg["json_mode"] = True
    chat_json(cfg, "s", "u", retries=1)
    assert calls[1]["messages"][1]["content"] == "u"
    assert calls[1]["response_format"] == {"type": "json_object"}


def test_plain_ollama_chat_keeps_no_think_when_config_json_mode_enabled(monkeypatch):
    from mianjing_kb import llm_client as lc
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_JSON_MODE": "1"})
    chat(cfg, "s", "u", json_mode=False, retries=1)
    assert calls[0]["messages"][1]["content"].endswith("/no_think")
    assert "response_format" not in calls[0]


def test_redact_windows_local_absolute_paths_without_touching_urls(tmp_path):
    """ISSUE-05：Windows 盘符/UNC 本机绝对路径外发前必须遮罩（不误伤 URL 路径）。

    路径用运行时 tmp_path（公开仓库不写本机绝对路径）。
    """
    win = str(tmp_path / "Documents" / "resume.pdf")
    win2 = str(tmp_path / "Private" / "面经.pdf")
    quoted = str(tmp_path / "Alice Smith" / "file.pdf")
    unc = "\\\\server\\share\\users\\source.docx"
    raw = (f"资料 {win} 请查收；备份 {win2}；UNC {unc}；quoted \"{quoted}\"；"
           "参考 https://example.com/docs/path 与 https://example.com/user/alice/doc")
    clean, hit = redact(raw)
    assert hit
    for secret in (str(tmp_path), "\\\\server\\share", quoted):
        assert secret not in clean
    assert "https://example.com/docs/path" in clean
    assert "https://example.com/user/alice/doc" in clean
    assert "请查收" in clean


def test_redact_posix_local_absolute_paths_without_touching_urls():
    """ISSUE-05：POSIX/WSL 本机绝对路径外发前必须遮罩（不误伤 URL 路径）。

    路径用片段拼接，避免把形似家目录的串落进仓库。
    """
    posix = "/".join(["", "home", "demo", "private", "resume.pdf"])
    wsl = "/".join(["", "mnt", "c", "Users", "demo", "resume.pdf"])
    tmp_posix = "/".join(["", "tmp", "pytest-of-root", "case", "resume.pdf"])
    var_posix = "/".join(["", "var", "lib", "app", "data.json"])
    opt_posix = "/".join(["", "opt", "company", "secret", "notes.md"])
    work_posix = "/".join(["", "workspace", "proj", "src", "main.py"])
    root_posix = "/".join(["", "root", ".ssh", "id_rsa"])
    raw = (f"home {posix}；wsl {wsl}；tmp {tmp_posix}；var {var_posix}；"
           f"opt {opt_posix}；workspace {work_posix}；root {root_posix}；"
           "参考 https://example.com/docs/path 与 https://example.com/user/alice/doc")
    clean, hit = redact(raw)
    assert hit
    for secret in (posix, wsl, tmp_posix, var_posix, opt_posix, work_posix, root_posix):
        assert secret not in clean
    assert "https://example.com/docs/path" in clean
    assert "https://example.com/user/alice/doc" in clean


def test_redact_forward_slash_drive_paths():
    """#33：正斜杠盘符路径同样遮罩（两种分隔符都算本机绝对路径）。"""
    fwd = "C:" + "/" + "Users/demo/private.docx"
    mixed = "D:" + "\\" + "work" + "/" + "面经.pdf"
    raw = f"资料 {fwd} 请查收；混合 {mixed}；参考 https://example.com/docs/path"
    clean, hit = redact(raw)
    assert hit
    assert "Users/demo" not in clean and "private.docx" not in clean
    assert "面经.pdf" not in clean
    assert "https://example.com/docs/path" in clean
    # 引号包裹的正斜杠盘符路径
    quoted = f'"{fwd}"'
    clean2, hit2 = redact(quoted)
    assert hit2 and "Users/demo" not in clean2


def test_strip_think_linear_and_unmatched():
    """#45：未闭合 <think> 线性截断，不再 O(n²) 回溯；正常闭合/嵌套仍剥离。"""
    import time

    from mianjing_kb.llm_client import strip_think
    assert strip_think("答案<think>思考</think>正文") == "答案正文"
    assert strip_think("前<think>未闭合" + "x" * 100000) == "前"
    t0 = time.perf_counter()
    strip_think("<think>" * 20000 + "y" * 200000)   # 大量未闭合标签
    assert time.perf_counter() - t0 < 5


def test_post_response_byte_cap(monkeypatch):
    """#46：provider 响应体超上限按网络错误快速失败，不无限缓冲。"""
    import io

    from mianjing_kb import llm_client as lc

    class FakeResp:
        status = 200

        def __init__(self, data):
            self._buf = io.BytesIO(data)

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    big = b"x" * (lc.MAX_RESPONSE_BYTES + 1024)
    # 回环 base 走无代理 opener（2026-12-10 评审 C4）
    monkeypatch.setattr(lc._OPENER_NOPROXY, "open", lambda *a, **k: FakeResp(big))
    cfg = {"base": "http://localhost:11434/v1", "key": "", "timeout": 5,
           "allow_content_upload": True}
    st, resp = lc._post(cfg, {})
    assert st == 0 and "error" in resp


def test_post_non_json_body_is_retryable_error(monkeypatch):
    """评审 T54：200 + 非 JSON 体（网关/代理返回 HTML）必须归一为 (0, error) 走重试链。

    修复前 `json.loads` 的 JSONDecodeError（⊂ ValueError）不在两个 except 里 → 穿透 chat()
    的重试循环；该次调用既无 usage 也无 attempts，--budget 记 0 元、unaccounted_attempts 不增。
    """
    import io

    from mianjing_kb import llm_client as lc

    class FakeResp:
        status = 200

        def __init__(self, data):
            self._buf = io.BytesIO(data)

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(lc._OPENER_NOPROXY, "open",
                        lambda *a, **k: FakeResp(b"<html>502 Bad Gateway</html>"))
    cfg = {"base": "http://localhost:11434/v1", "key": "", "timeout": 5,
           "allow_content_upload": True}
    st, resp = lc._post(cfg, {})
    assert st == 0 and "error" in resp


# ---------------- 2026-12-22 评审 P1-7：回环 ≠ 本机可信进程 ----------------

def test_loopback_port_forward_is_treated_as_remote(monkeypatch):
    """端口转发/隧道（ssh -L、clash 127.0.0.1:7890、本地反代）必须按远程处理。

    旧判据只看地址是否回环，于是同时绕过三道闸：不要求 LLM_ALLOW_CONTENT_UPLOAD、
    不做 redact、require_remote_budget 直接 return。
    """
    assert lc.is_local_endpoint("http://127.0.0.1:7890/v1") is True       # 地址仍是回环
    assert lc.is_trusted_local("http://127.0.0.1:7890/v1", {}) is False
    assert lc.is_trusted_local("http://127.0.0.1:11434/v1", {}) is True    # Ollama 默认端口
    assert lc.is_trusted_local("http://127.0.0.1:7890/v1",
                               {"LLM_TRUST_LOOPBACK": "1"}) is True

    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or (200, {}))
    cfg = resolve_config(env={"LLM_BASE": "http://127.0.0.1:7890/v1"})
    assert cfg["local_endpoint"] is False
    # 闸一：外发授权
    with pytest.raises(ConfigError, match="LLM_ALLOW_CONTENT_UPLOAD"):
        chat(cfg, "s", "u", retries=1)
    assert calls == []                                                     # 一个字节都不发
    # 闸二：预算守卫
    with pytest.raises(ConfigError, match="价格"):
        lc.require_remote_budget(cfg, 10.0)


def test_untrusted_loopback_is_redacted_when_upload_allowed(monkeypatch):
    """闸三：即便显式授权外发，回环转发端点也必须走脱敏（旧实现回环一律不脱敏）。"""
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_BASE": "http://127.0.0.1:7890/v1",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1"})
    phone = "13812345678"          # privacy-scan: allow 合成号码
    chat(cfg, "s", f"联系人手机 {phone}", retries=1)
    assert phone not in calls[0]["messages"][1]["content"]


def test_trust_loopback_env_restores_local(monkeypatch):
    """确知是本机进程时，LLM_TRUST_LOOPBACK=1 恢复"本机"待遇（不外发、不脱敏、不设预算）。"""
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_BASE": "http://127.0.0.1:8080/v1",
                              "LLM_TRUST_LOOPBACK": "1"})
    assert cfg["local_endpoint"] is True
    assert chat(cfg, "s", "u", retries=1)["text"] == "ok"
    lc.require_remote_budget(cfg, 0.0)


def test_strict_mode_distrusts_default_ollama_port(monkeypatch):
    """2026-12-22 复核 P1-2：LLM_TRUST_LOOPBACK=0 连 11434 也不信（防 ssh -L 11434:…）。"""
    calls = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: calls.append(payload) or (200, {}))
    cfg = resolve_config(env={"LLM_TRUST_LOOPBACK": "0"})
    assert cfg["base"].endswith(":11434/v1")
    assert cfg["local_endpoint"] is False
    with pytest.raises(ConfigError, match="LLM_ALLOW_CONTENT_UPLOAD"):
        chat(cfg, "s", "u", retries=1)
    assert calls == []


def test_num_ctx_still_passed_for_loopback_non_default_port(monkeypatch):
    """2026-12-22 复核 P1-1：num_ctx 判据是"回环端点"，与外发授权解耦。

    本机非 11434 端口的推理服务即使按远程处理（需授权+脱敏），options.num_ctx 也不能
    被静默丢掉——否则上下文窗口悄悄退回服务端默认。
    """
    seen = []
    monkeypatch.setattr(lc, "_post", lambda cfg, payload: seen.append(payload) or
                        (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    cfg = resolve_config(env={"LLM_BASE": "http://127.0.0.1:8080/v1",
                              "LLM_ALLOW_CONTENT_UPLOAD": "1", "LLM_NUM_CTX": "8192"})
    assert cfg["local_endpoint"] is False           # 按远程处理
    chat(cfg, "s", "u", retries=1)
    assert seen[-1]["options"] == {"num_ctx": 8192}
