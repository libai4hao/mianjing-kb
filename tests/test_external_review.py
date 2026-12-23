# -*- coding: utf-8 -*-
"""`scripts/external_review.py`（外发只读审阅通道）的用例：单元划分、脱敏、prompt 约束、
本地 schema、归并、报告自检、传输护栏、dry-run 不联网。"""
import importlib.util
import io
import json
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def er():
    spec = importlib.util.spec_from_file_location("external_review",
                                                  REPO / "scripts" / "external_review.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["external_review"] = mod
    spec.loader.exec_module(mod)
    return mod


def _finding(**over):
    f = {
        "fingerprint": "kb/paths.py::safe_join::path_traversal",
        "title": "safe_join 未拒绝 ..",
        "description": "d", "claimed_root_cause": "r",
        "trace": ["L1"], "evidence": ["x = 1"], "blockers": [], "validation_plan": ["跑 X"],
        "confidence": "medium", "module": "mianjing_kb/kb/paths.py",
    }
    f.update(over)
    return f


# ------------------------------------------------------------------ 单元划分

def test_units_match_real_import_relations(er):
    ids = [u["id"] for u in er.UNITS]
    assert ids == ["privacy_scan", "paths", "llm_client", "wlock"]
    by_id = {u["id"]: u for u in er.UNITS}
    # open_verified 定义在 paths.py，hashing 是它的消费方 → 只能作只读上下文
    assert by_id["paths"]["primary"] == "mianjing_kb/kb/paths.py"
    assert by_id["paths"]["deps"] == ["mianjing_kb/kb/hashing.py"]
    # llm_client 依赖 probe_provider.parse_json_loose
    assert by_id["llm_client"]["deps"] == ["mianjing_kb/probe_provider.py"]
    # wlock 不被任何被审模块 import → 自成信任边界单元，不作依赖
    assert by_id["wlock"]["deps"] == []
    assert by_id["privacy_scan"]["deps"] == []
    for u in er.UNITS:
        assert (REPO / u["primary"]).is_file()
        for d in u["deps"]:
            assert (REPO / d).is_file()


def test_wlock_is_not_imported_by_other_units(er):
    for u in er.UNITS:
        src = (REPO / u["primary"]).read_text(encoding="utf-8")
        assert "wlock" not in src or u["id"] == "wlock"


def test_payload_roles_and_line_counts(er):
    payloads = {p["unit"]: p for p in er.build_all()}
    assert len(payloads) == 4
    roles = {f["role"] for f in payloads["llm_client"]["files"]}
    assert roles == {"primary", "context"}
    # 行数与 docs/68 §2.2 的六文件表一致（单元化后依赖只随主模块发一次）。
    # 这是"载荷快照"钉值：改了被审模块就要同步这里，并重跑该单元的外发审阅。
    # 2026-12-22 评审：P0-4 给 wlock 补锁文件防链接（282 → 305），复核再加句柄级复核
    # （→ 337）；P1-7 给 llm_client 补"回环≠本机可信进程"（766 → 819），复核再补严格模式
    # 与 num_ctx 解耦（→ 833）。
    # 2026-12-24：privacy_scan 补 JSON 哈希字段/哈希对象键不按 cn_mobile 扫（261 → 269），
    # 该单元需重跑一次外发审阅。
    lines = {f["path"]: f["lines"] for p in payloads.values() for f in p["files"]}
    assert lines == {
        "mianjing_kb/privacy_scan.py": 269,
        "mianjing_kb/kb/paths.py": 410,
        "mianjing_kb/kb/hashing.py": 110,
        "mianjing_kb/llm_client.py": 833,
        "mianjing_kb/probe_provider.py": 288,
        "mianjing_kb/kb/wlock.py": 337,
    }


# ------------------------------------------------------------------ 脱敏

def test_redact_masks_local_roots_and_secrets(er):
    text = (f"root={REPO} home={Path.home()} build={REPO / 'build'}\n"
            'k = "sk-abcdefghijklmnopqrstuvwxyz012345"\n'          # privacy-scan: allow 合成假 key
            'Authorization: Bearer abcdefghijklmnop.qrstuv\n'
            'MY_TOKEN = "0123456789abcdefghij"\n'      # privacy_scan.secret 不认这个变量名
            'mail = someone@163.com  tel = 138-1234-5678\n')      # privacy-scan: allow 合成邮箱/号码
    out, counts = er.redact(text)
    assert str(REPO).lower() not in out.lower()
    assert str(Path.home()).lower() not in out.lower()
    assert "<REPO>" in out and "<HOME>" in out and "<BUILD>" in out
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in out       # privacy-scan: allow 合成假 key
    assert "abcdefghijklmnop.qrstuv" not in out
    assert "0123456789abcdefghij" not in out
    assert "someone@163.com" not in out and "138-1234-5678" not in out  # privacy-scan: allow 合成邮箱/号码
    assert counts["local_root"] >= 3 and counts["secret"] >= 1
    assert counts["bearer"] >= 1 and counts["key_literal"] >= 1


def test_redact_has_no_exemption_hatch(er):
    """不设豁免：privacy_scan 自身的规则示例也被遮蔽，payload 附 MASK_NOTE 说明。"""
    p = er.build_payload(next(u for u in er.UNITS if u["id"] == "privacy_scan"))
    assert p["masked"] > 0
    user = p["messages"][1]["content"]
    win_example = "C:" + "\\" + "Users" + "\\" + "x"                  # 拼出来，避免源码里出现盘符路径
    assert win_example not in user and "138-1234-5678" not in user    # privacy-scan: allow 合成号码
    assert "发送方隐私过滤" in user and "不要当成代码缺陷" in user
    # 没被遮蔽的单元不带这条说明
    q = er.build_payload(next(u for u in er.UNITS if u["id"] == "wlock"))
    assert q["masked"] == 0 and "发送方隐私过滤" not in q["messages"][1]["content"]


def test_payload_never_contains_machine_roots(er):
    for p in er.build_all():
        blob = json.dumps(p, ensure_ascii=False)
        assert str(REPO).lower() not in blob.lower()
        assert str(Path.home()).lower() not in blob.lower()


# ------------------------------------------------------------------ prompt 约束

def test_prompt_forbids_severity_and_confirmed(er):
    user = er.build_payload(er.UNITS[1])["messages"][1]["content"]
    assert "不许给 severity" in user
    assert "needs_validation" in user
    assert "空数组" in user
    assert "<module>::<函数或符号>::<缺陷类别>" in user
    assert "不要复述源码里的端点域名" in user
    assert er.SYSTEM_PROMPT.startswith("你是只读安全审阅员")


# ------------------------------------------------------------------ 本地 schema

def test_validate_accepts_minimal_finding(er):
    assert er.validate_finding(_finding(), ["mianjing_kb/kb/paths.py"]) == []


@pytest.mark.parametrize("over,needle", [
    ({"severity": "high"}, "severity"),
    ({"confirmed": True}, "confirmed"),
    ({"verdict": "confirmed"}, "needs_validation"),
    ({"confidence": "critical"}, "confidence"),
    ({"module": "mianjing_kb/other.py"}, "不在本次审阅单元"),
    ({"fingerprint": "nocolons"}, "fingerprint"),
    ({"trace": "not-a-list"}, "trace"),
])
def test_validate_rejects(er, over, needle):
    errs = er.validate_finding(_finding(**over), ["mianjing_kb/kb/paths.py"])
    assert any(needle in e for e in errs), errs


def test_validate_reports_missing_fields(er):
    f = _finding()
    f.pop("validation_plan")
    errs = er.validate_finding(f, ["mianjing_kb/kb/paths.py"])
    assert any("缺字段 validation_plan" in e for e in errs)


def test_extract_json_array_tolerates_fence_and_prose(er):
    assert er.extract_json_array('```json\n[{"a": 1}]\n```') == [{"a": 1}]
    assert er.extract_json_array('好的，结果如下：[{"a": 1}] 以上。') == [{"a": 1}]
    assert er.extract_json_array("没有找到问题") == []
    assert er.extract_json_array('{"a": 1}') == []          # 只接受数组


# ------------------------------------------------------------------ 归并

def test_merge_dedups_and_keeps_single_model(er, tmp_path):
    raw = tmp_path / "raw"
    for model, fps in (("ds", ["A::f::c", "B::f::c"]), ("glm", ["a :: f :: c"])):
        (raw / model).mkdir(parents=True)
        rec = {"model": model, "unit": "paths",
               "findings": [_finding(fingerprint=fp) for fp in fps]}
        (raw / model / "paths.json").write_text(json.dumps(rec, ensure_ascii=False),
                                                encoding="utf-8")
    res = er.merge_raw(raw)
    assert res["stats"]["candidates"] == 3 and res["stats"]["merged"] == 2
    assert res["stats"]["single_model"] == 1               # 只被一个模型命中的也保留
    both = next(f for f in res["findings"] if f["fingerprint"].lower().startswith("a"))
    assert both["sources"] == ["ds", "glm"]                # 归一化后大小写/空格不同也算同一条
    assert all(f["verdict"] == "needs_validation" for f in res["findings"])


def test_merge_skips_invalid_entries(er, tmp_path):
    raw = tmp_path / "raw"
    (raw / "ds").mkdir(parents=True)
    (raw / "ds" / "paths.json").write_text(json.dumps(
        {"model": "ds", "unit": "paths", "findings": [{"title": "无 fingerprint"}, "字符串"]}),
        encoding="utf-8")
    res = er.merge_raw(raw)
    assert res["findings"] == [] and res["stats"]["invalid"] == 2


# ------------------------------------------------------------------ 报告自检

def test_report_check_blocks_path_url_and_key(er):
    sep = chr(92)                                     # 反斜杠拼出来，避免源码里出现 UNC 形态
    bad = f"报告里写了 {REPO}{sep}mianjing_kb{sep}kb{sep}paths.py，"
    bad += '端点 https://api.example.com/v1，key = "sk-abcdefghijklmnopqrstuvwx"\n'  # privacy-scan: allow 合成假 key
    res = er.report_check(bad)
    assert not res["ok"]
    assert {h["rule"] for h in res["hits"]} & {"abs_path", "secret"}
    assert res["urls"] and res["urls"][0]["rule"] == "url"


def test_report_check_allows_marked_url_only(er):
    res = er.report_check("参考 https://example.com/doc  external-review: allow-url\n")
    assert res["ok"] and res["urls"] == []
    assert er.report_check("参考 https://example.com/doc\n")["urls"]


def test_report_check_masks_hit_text(er):
    res = er.report_check(f"路径 {REPO}{chr(92)}x\n")
    assert all("***" in h["text"] for h in res["hits"])


# ------------------------------------------------------------------ 传输护栏

def test_resolve_model_cfg_requires_https_and_env(er, monkeypatch):
    for k in ("EXT_REVIEW_DS_KEY", "EXT_REVIEW_DS_BASE", "EXT_REVIEW_DS_MODEL"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError, match="缺少环境变量"):
        er.resolve_model_cfg("ds")
    monkeypatch.setenv("EXT_REVIEW_DS_KEY", "sk-test-key-0123456789")
    monkeypatch.setenv("EXT_REVIEW_DS_MODEL", "deepseek-chat")
    monkeypatch.setenv("EXT_REVIEW_DS_BASE", "http://api.example.com/v1")
    with pytest.raises(RuntimeError, match="https"):
        er.resolve_model_cfg("ds")
    monkeypatch.setenv("EXT_REVIEW_DS_BASE", "https://api.example.com/v1")
    cfg = er.resolve_model_cfg("ds")
    assert cfg["model"] == "deepseek-chat" and cfg["key"].startswith("sk-")


def test_opener_disables_proxy_and_redirect(er):
    op = er._opener()
    # 空 dict 的 ProxyHandler 不会被 add_handler 挂上 → opener 里没有任何代理处理，
    # 环境里的 http_proxy/https_proxy 一律不生效
    assert not [h for h in op.handlers
                if isinstance(h, urllib.request.ProxyHandler) and h.proxies]
    assert any(isinstance(h, er._NoRedirect) for h in op.handlers)   # 重定向处理器确实在位
    with pytest.raises(urllib.error.HTTPError):
        er._NoRedirect().redirect_request(
            urllib.request.Request("https://a.example/x"), io.BytesIO(b""),
            302, "Found", {}, "https://evil.example/y")


class _Resp:
    def __init__(self, obj):
        self._b = json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def read(self, n=None):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _cfg(er, monkeypatch):
    monkeypatch.setenv("EXT_REVIEW_DS_KEY", "sk-live-0123456789abcdef")
    monkeypatch.setenv("EXT_REVIEW_DS_MODEL", "deepseek-chat")
    monkeypatch.setenv("EXT_REVIEW_DS_BASE", "https://api.example.com/v1")
    return er.resolve_model_cfg("ds")


def test_send_keeps_key_out_of_record_and_disk(er, monkeypatch, tmp_path):
    cfg = _cfg(er, monkeypatch)
    seen = {}

    def fake_open(req, timeout=None):
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp({"choices": [{"message": {"content":
                                               "[]\n顺便回显 sk-live-0123456789abcdef"}}],
                      "usage": {"total_tokens": 10}})

    monkeypatch.setattr(er, "_opener", lambda: types.SimpleNamespace(open=fake_open))
    payload = er.build_payload(er.UNITS[3])
    rec = er.send_payload(payload, "ds", cfg)
    assert seen["auth"] == "Bearer sk-live-0123456789abcdef"     # key 只在请求头
    assert seen["body"]["temperature"] == 0 and seen["body"]["stream"] is False
    assert "sk-live-0123456789abcdef" not in json.dumps(rec, ensure_ascii=False)
    assert rec["findings"] == [] and rec["errors"] == []


def test_send_no_thinking_option_is_opt_in(er, monkeypatch):
    """思考型模型（GLM-5.x）会把输出预算烧在 reasoning 上：默认不发该参数，=1 才带。"""
    cfg = _cfg(er, monkeypatch)
    seen = []

    def fake_open(req, timeout=None):
        seen.append(json.loads(req.data.decode("utf-8")))
        return _Resp({"choices": [{"message": {"content": "[]"}}], "usage": {}})

    monkeypatch.setattr(er, "_opener", lambda: types.SimpleNamespace(open=fake_open))
    payload = er.build_payload(er.UNITS[0])
    rec = er.send_payload(payload, "ds", cfg)
    assert "thinking" not in seen[-1] and rec["request_options"] == {}

    monkeypatch.setenv("EXT_REVIEW_NO_THINKING", "1")
    rec = er.send_payload(payload, "ds", cfg)
    assert seen[-1]["thinking"] == {"type": "disabled"}
    assert rec["request_options"] == {"thinking": {"type": "disabled"}}


def test_send_error_body_is_capped_and_scrubbed(er, monkeypatch):
    cfg = _cfg(er, monkeypatch)

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {},
            io.BytesIO(b'{"error":"invalid key sk-live-0123456789abcdef ' + b"x" * 2000 + b'"}'))

    monkeypatch.setattr(er, "_opener", lambda: types.SimpleNamespace(open=boom))
    with pytest.raises(RuntimeError) as ei:
        er.send_payload(er.build_payload(er.UNITS[3]), "ds", cfg)
    msg = str(ei.value)
    assert "sk-live-0123456789abcdef" not in msg and "HTTP 401" in msg and len(msg) < 800


def test_send_without_gate_refuses(er, monkeypatch, tmp_path):
    monkeypatch.delenv(er.ALLOW_UPLOAD_ENV, raising=False)
    monkeypatch.setattr(er, "_opener", lambda: pytest.fail("外发闸未放行却发起了请求"))
    with pytest.raises(RuntimeError, match="外发闸未放行"):
        er.cmd_send(tmp_path, "ds", [], False)


def test_send_does_not_reuse_llm_client_gate(er):
    src = (REPO / "scripts" / "external_review.py").read_text(encoding="utf-8")
    assert "LLM_ALLOW_CONTENT_UPLOAD" in src          # 只在注释里说明"不复用"
    assert 'os.environ.get("LLM_ALLOW_CONTENT_UPLOAD"' not in src
    assert "from mianjing_kb.llm_client" not in src and "import llm_client" not in src


# ------------------------------------------------------------------ dry-run

def test_dry_run_writes_payloads_without_network(er, monkeypatch, tmp_path, capsys):
    def no_net(*a, **k):
        raise AssertionError("dry-run 不允许联网")

    monkeypatch.setattr(er.urllib.request, "build_opener", no_net)
    monkeypatch.setattr(er.urllib.request, "urlopen", no_net)
    rc = er.main(["--dry-run", "--out-dir", str(tmp_path)])
    assert rc == 0
    man = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert man["sent"] is False and len(man["units"]) == 4
    assert man["total_est_tokens"] > 0
    for u in ("privacy_scan", "paths", "llm_client", "wlock"):
        p = json.loads((tmp_path / "payloads" / f"{u}.json").read_text(encoding="utf-8"))
        assert p["messages"][0]["role"] == "system" and p["messages"][1]["role"] == "user"
    assert "sent" in capsys.readouterr().out


def test_cli_validate_and_report_check(er, tmp_path, capsys):
    good = tmp_path / "findings.json"
    good.write_text(json.dumps({"findings": [_finding()]}, ensure_ascii=False), encoding="utf-8")
    assert er.main(["--validate", str(good)]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([_finding(severity="high")], ensure_ascii=False), encoding="utf-8")
    assert er.main(["--validate", str(bad)]) == 1
    md = tmp_path / "r.md"
    md.write_text(f"路径 {REPO}{chr(92)}x\n", encoding="utf-8")
    assert er.main(["--report-check", str(md)]) == 1
    capsys.readouterr()


def test_cli_errors_return_2(er, tmp_path, capsys):
    assert er.main(["--report-check", str(tmp_path / "nope.md")]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "err" in out
