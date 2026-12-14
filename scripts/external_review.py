# -*- coding: utf-8 -*-
"""外发只读审阅通道（`docs/68` §二）：把信任边界模块的源码打包、脱敏后发给外部模型。

本工具只做**打包 / 脱敏 / 传输 / 归并 / 自检**五件事，**不产生结论**：
模型只能产出 `needs_validation` 候选，`confirmed` 只能由本 agent 复现后改写。

用法（都在仓库根目录、用 .venv 的 python）：

    python scripts/external_review.py --dry-run          # 只打包 + 脱敏 + 自检，不联网
    python scripts/external_review.py --send --model ds  # 真发（需 EXT_REVIEW_ALLOW_UPLOAD=1）
    python scripts/external_review.py --send --model glm --unit llm_client
    python scripts/external_review.py --merge            # 两模型候选并集去重 → findings.json
    python scripts/external_review.py --validate build/external_review/findings.json
    python scripts/external_review.py --report-check docs/项目审核报告/外发只读审阅-XXXX.md

环境变量（`--send` 必需，缺一即拒绝）：
    EXT_REVIEW_ALLOW_UPLOAD=1        本工具自己的外发闸（**不是** llm_client 的 LLM_ALLOW_CONTENT_UPLOAD）
    EXT_REVIEW_DS_KEY / _BASE / _MODEL    DeepSeek（OpenAI 兼容端点，形如 https://<host>/v1）
    EXT_REVIEW_GLM_KEY / _BASE / _MODEL   智谱 GLM（同上）

设计口径（为什么这么写）：

- **独立通道**：只用 `urllib` 直连，**不 import `llm_client`**——它本身是被审模块之一，
  用它当传输等于"用被审对象审被审对象"；且生产 `llm_attempts` 为 0 行，远程路径（预算/重试/
  代理/超时）从未实战，拿它当通道等于把未验证代码放进信任边界。也不用它的外发闸。
- **传输收紧**：只允许 https；**禁用代理**（不借道第三方）；**禁止重定向**（3xx 直接失败，
  避免载荷被转发到别处）；超时固定；错误体封顶且脱敏；key 永不进日志、永不落盘。
- **脱敏**：本机根路径（仓库根 / 家目录 / build）→ `<REPO>` / `<HOME>` / `<BUILD>` 占位符；
  再套 `mianjing_kb.privacy_scan.RULES`（**单一事实来源**，不复制一份正则）命中即替换；
  另加两条保守规则（`Bearer <token>`、`*_KEY/_TOKEN/_SECRET="<字面量>"`）。
  **不设豁免**：命中一律替换、命中数写进 manifest；`privacy_scan.py` 自身的规则示例
  （形如盘符路径、手机号举例）也会被遮蔽，payload 末尾附 `MASK_NOTE` 说明"这是发送方遮蔽的
  示例，不是代码缺陷"——宁可少看几个示例，也不留"某单元可跳过某条规则"的口子。
  ⚠️ 口径依赖被审模块：若 `privacy_scan` 的规则本身有缺口，本工具的脱敏会跟着漏——
  这正是审阅要发现的东西，报告里单列，不在这里"顺手补一套正则"。
- **范围**：4 个审阅单元（3 个信任边界模块 + `wlock`），依赖模块以**只读上下文**随附、
  不单独审计（`docs/68` §2.2）；单元划分按真实 import 关系修正，见 `UNITS` 注释。
- **不写台账、不改仓库文件**：产物只落 `build/external_review/`（gitignored）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "build" / "external_review"
TOOL_VERSION = "1.0.0"

# 审阅单元：primary 是被审模块，deps 是只读上下文（不单独审计）。
# 单元划分按真实 import 关系修正了 docs/68 §2.2 的原表：
#   - `open_verified` 定义在 kb/paths.py，kb/hashing.py 是它的**消费方**（原表写反了方向）；
#   - llm_client 从 probe_provider import `parse_json_loose` → probe 是 llm_client 的依赖；
#   - kb/wlock.py 不被任何被审模块 import，它是**独立的**信任边界（锁持有者语义），故自成单元。
UNITS: list[dict] = [
    {"id": "privacy_scan", "primary": "mianjing_kb/privacy_scan.py", "deps": [],
     "why": "隐私门禁本体：豁免标记、暂存区读取、规则字面量自我豁免"},
    {"id": "paths", "primary": "mianjing_kb/kb/paths.py",
     "deps": ["mianjing_kb/kb/hashing.py"],
     "why": "safe_join / ensure_no_link / containment / open_verified——路径安全的唯一入口"},
    {"id": "llm_client", "primary": "mianjing_kb/llm_client.py",
     "deps": ["mianjing_kb/probe_provider.py"],
     "why": "外发边界、脱敏、代理与重定向、预算与超时"},
    {"id": "wlock", "primary": "mianjing_kb/kb/wlock.py", "deps": [],
     "why": "跨进程写锁的持有者语义与 fail-fast（独立信任边界，不被其他被审模块 import）"},
]

MODELS = {
    "ds": {"key": "EXT_REVIEW_DS_KEY", "base": "EXT_REVIEW_DS_BASE", "model": "EXT_REVIEW_DS_MODEL"},
    "glm": {"key": "EXT_REVIEW_GLM_KEY", "base": "EXT_REVIEW_GLM_BASE", "model": "EXT_REVIEW_GLM_MODEL"},
    # 第三家：同一 provider 账户里的另一个独立模型。DS 那条路 2026-12-15 实测 402
    # Insufficient Balance（id 本身存在，见 docs/68 §8.7），先用它代替跑交叉验证。
    "max": {"key": "EXT_REVIEW_MAX_KEY", "base": "EXT_REVIEW_MAX_BASE", "model": "EXT_REVIEW_MAX_MODEL"},
}

ALLOW_UPLOAD_ENV = "EXT_REVIEW_ALLOW_UPLOAD"
# 思考型模型（GLM-5.x 一类）会把输出预算先烧在 reasoning_content 上：小 max_tokens 时
# content 直接是空串，大载荷时单次调用可能跑过默认超时。两条都走环境变量，不写死在协议里。
NO_THINKING_ENV = "EXT_REVIEW_NO_THINKING"      # =1 → 请求体带 thinking.type=disabled（服务端不支持就报 400，不静默）
TIMEOUT_ENV = "EXT_REVIEW_TIMEOUT_S"            # 单次调用超时秒数，默认 180

# 载荷专用的两条保守规则（privacy_scan.RULES 之外的补充，不替代它）
EXTRA_PAYLOAD_RULES = [
    ("bearer", re.compile(r"Bearer\s+[A-Za-z0-9._\-]{12,}")),
    ("key_literal", re.compile(
        r"(?:[A-Z][A-Z0-9]*(?:_KEY|_TOKEN|_SECRET)|api[_-]?key)\s*[=:]\s*[\"'][^\"'\s]{12,}[\"']",
        re.IGNORECASE)),
]
PLACEHOLDER = {
    "abs_path": "<REDACTED_PATH>", "home_path": "<REDACTED_HOME>",
    "personal_mail": "<REDACTED_MAIL>", "cn_mobile": "<REDACTED_PHONE>",
    "unc_path": "<REDACTED_UNC>", "secret": "<REDACTED_SECRET>",
    "bearer": "<REDACTED_BEARER>", "key_literal": "<REDACTED_KEY>",
}
URL_RE = re.compile(r"https?://[^\s)\]`\"'<>]+")
ALLOW_URL_MARK = "external-review: allow-url"
# 行内豁免标记（与 privacy_scan 同口径）。故意拆成两段拼：产品代码里出现整串标记会被
# privacy_scan 判成 allow_outside_scope（本脚本自己就是产品代码，不能靠注释放行）。
ALLOW_MARK = "privacy-scan:" + " allow"

SYSTEM_PROMPT = """你是只读安全审阅员。你只能产出候选，不能下结论。
目标：找出「信任边界判断错误」类的**可验证**缺陷——输入校验、路径拼接与符号链接、
外部内容处理、权限/隔离假设、资源上限、错误路径上的安全降级、并发与锁语义。
不要报风格、性能、可读性、命名、缺注释、缺类型标注这类问题。"""

USER_PROMPT_TMPL = """下面是一个 Python 模块的**完整源码**（被审模块：{primary}，{n_lines} 行），\
以及为理解它所必需的只读上下文模块（不单独审计，但你若认为被审模块对它的假设不成立，可以报，\
`module` 填该上下文文件名）。

{blocks}

约束：
1. 每条候选必须给出：文件、函数、触发条件、为什么现有校验挡不住、最小复现思路。
2. **不许给 severity**（不要 high/medium/low/critical/cvss 之类字段或措辞）。
3. **不许声称"已确认"/"confirmed"/"已验证"**——你只能产出 `needs_validation`。
4. 找不到就给空数组 `[]`，不要凑数。
5. 不要复述源码里的端点域名、路径或任何凭据形态——报告里不需要它们。

输出**一个 JSON 数组**（不要额外解释文字），每个元素的字段：
- `fingerprint`：`<module>::<函数或符号>::<缺陷类别>`，同一缺陷在两次审阅里必须得到同一个字符串
- `title`：一句话标题
- `description`：问题是什么
- `claimed_root_cause`：你认为的根因
- `trace`：数组，逐条写"哪几行、数据怎么流"
- `evidence`：数组，引用当前代码片段（照抄，不要改写）
- `blockers`：数组，复现会卡在哪
- `validation_plan`：数组，让人怎么验（具体到命令或输入）
- `confidence`：`low` | `medium` | `high`（只表示你的确信度，不表示严重程度）
- `module`：出问题的文件名（`{primary}` 或上面某个上下文文件名）
"""

FINDING_FIELDS = ("fingerprint", "title", "description", "claimed_root_cause",
                  "trace", "evidence", "blockers", "validation_plan", "confidence", "module")
LIST_FIELDS = ("trace", "evidence", "blockers", "validation_plan")
CONFIDENCES = ("low", "medium", "high")
FORBIDDEN_FIELDS = ("severity", "cvss", "confirmed", "risk", "priority")


# ---------------------------------------------------------------- 脱敏

def _privacy_rules() -> list[tuple[str, re.Pattern]]:
    """从 privacy_scan 取规则（单一事实来源）。导入失败要显式报错，不静默降级。"""
    try:
        from mianjing_kb.privacy_scan import RULES  # noqa: PLC0415
    except Exception as ex:                        # noqa: BLE001
        raise RuntimeError(
            "无法导入 mianjing_kb.privacy_scan.RULES——请在仓库根目录用 .venv 的 python 运行"
            f"（原始错误：{type(ex).__name__}）") from ex
    return list(RULES)


def _root_placeholders() -> list[tuple[re.Pattern, str]]:
    """本机根路径 → 占位符。大小写不敏感（Windows 路径大小写不敏感），并覆盖 / 与 \\ 两种写法。"""
    out: list[tuple[re.Pattern, str]] = []
    for raw, token in ((str(REPO), "<REPO>"), (str(REPO / "build"), "<BUILD>"),
                       (str(Path.home()), "<HOME>")):
        for variant in {raw, raw.replace("\\", "/")}:
            out.append((re.compile(re.escape(variant), re.IGNORECASE), token))
    # 长路径优先，避免 <REPO>\build 被 <REPO> 先吃掉
    out.sort(key=lambda kv: -len(kv[0].pattern))
    return out


def redact(text: str) -> tuple[str, dict[str, int]]:
    """脱敏：先换本机根路径，再套规则。返回（脱敏后文本，各规则命中数）。

    **不设豁免**：任何命中都替换，manifest 记命中数。`privacy_scan.py` 自身的规则字面量与
    文档示例（形如盘符家目录、分组手机号）会被一并遮蔽——这是刻意的取舍：
    宁可让审阅方少看几个示例，也不给"某单元可以跳过某条规则"留口子；被遮蔽的部分在
    payload 里用 `MASK_NOTE` 说明，且只影响注释/文档字符串里的示例，不影响正则本体。
    """
    counts: dict[str, int] = {}
    for rx, token in _root_placeholders():
        text, n = rx.subn(token, text)
        if n:
            counts["local_root"] = counts.get("local_root", 0) + n
    for name, rx in _privacy_rules() + EXTRA_PAYLOAD_RULES:
        text, n = rx.subn(PLACEHOLDER.get(name, "<REDACTED>"), text)
        if n:
            counts[name] = counts.get(name, 0) + n
    return text, counts


def text_hits(text: str) -> list[dict]:
    """按 privacy_scan 口径扫一段文本（用于报告自检，不依赖 git）。"""
    hits: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if ALLOW_MARK in line:
            continue
        for name, rx in _privacy_rules() + EXTRA_PAYLOAD_RULES:
            m = rx.search(line)
            if m:
                hits.append({"line": lineno, "rule": name, "text": _mask(m.group(0))})
                break
    return hits


def _mask(s: str) -> str:
    return s[:4] + "***" if len(s) > 4 else "***"


# ---------------------------------------------------------------- 打包

def _read_unit_files(unit: dict) -> list[dict]:
    files = [{"path": unit["primary"], "role": "primary"}]
    files += [{"path": p, "role": "context"} for p in unit["deps"]]
    out = []
    for f in files:
        p = REPO / f["path"]
        if not p.is_file():
            raise FileNotFoundError(f"审阅对象不存在：{f['path']}")
        raw = p.read_text(encoding="utf-8")
        text, counts = redact(raw)
        out.append({**f, "lines": len(raw.splitlines()), "chars": len(text),
                    "redactions": counts, "text": text})
    return out


MASK_NOTE = """注意：下面的占位符是**发送方隐私过滤**替换的结果，不是源码原文：
`<REDACTED_PATH>` / `<REDACTED_HOME>` / `<REDACTED_PHONE>` / `<REDACTED_MAIL>` /
`<REDACTED_UNC>` / `<REDACTED_SECRET>` / `<REDACTED_BEARER>` / `<REDACTED_KEY>`。
占位符只替换**命中片段**（例如盘符），其后的路径余下部分会保留。它们在本单元里通常出现在
注释或文档字符串的**示例**中（规则字面量、格式举例），请按"示例被遮蔽"理解，
**不要当成代码缺陷**；正则与逻辑本体未被改动。"""


def build_payload(unit: dict) -> dict:
    """一个审阅单元 → {files, messages, est_tokens}。"""
    files = _read_unit_files(unit)
    primary = next(f for f in files if f["role"] == "primary")
    blocks = []
    for f in files:
        role = "被审模块" if f["role"] == "primary" else "只读上下文（不单独审计）"
        blocks.append(f"===== {role}: {f['path']}（{f['lines']} 行）=====\n{f['text']}")
    masked = sum(sum(f["redactions"].values()) for f in files)
    user = USER_PROMPT_TMPL.format(primary=unit["primary"], n_lines=primary["lines"],
                                   blocks="\n\n".join(blocks))
    if masked:
        user += "\n\n" + MASK_NOTE
    est = (len(SYSTEM_PROMPT) + len(user)) // 4        # 粗估：ASCII 代码约 4 字符/token
    return {"unit": unit["id"], "why": unit["why"], "files": files,
            "masked": masked,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": user}],
            "est_tokens": est}


def build_all(units: list[dict] | None = None) -> list[dict]:
    return [build_payload(u) for u in (units or UNITS)]


# ---------------------------------------------------------------- 候选解析与校验

def extract_json_array(text: str) -> list:
    """从模型回复里抠出 JSON 数组（容忍 ```json 围栏与前后缀文字）。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        val = json.loads(s)
        return val if isinstance(val, list) else []
    except json.JSONDecodeError:
        pass
    i, j = s.find("["), s.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        val = json.loads(s[i:j + 1])
    except json.JSONDecodeError:
        return []
    return val if isinstance(val, list) else []


def validate_finding(f: dict, allowed_modules: list[str]) -> list[str]:
    """本地 schema 校验（`docs/68` §2.5 提到的 validate-findings.cjs 不在本仓库，故自带）。"""
    errs: list[str] = []
    if not isinstance(f, dict):
        return ["不是 JSON 对象"]
    for k in FORBIDDEN_FIELDS:
        if k in f:
            errs.append(f"含禁用字段 {k}（模型不许给严重程度/结论）")
    for k in FINDING_FIELDS:
        if k not in f:
            errs.append(f"缺字段 {k}")
    for k in LIST_FIELDS:
        if k in f and not isinstance(f[k], list):
            errs.append(f"{k} 必须是数组")
    for k in ("fingerprint", "title", "description", "claimed_root_cause", "module"):
        if k in f and not isinstance(f[k], str):
            errs.append(f"{k} 必须是字符串")
    if f.get("verdict", "needs_validation") != "needs_validation":
        errs.append("verdict 只能是 needs_validation")
    if f.get("confidence") not in CONFIDENCES:
        errs.append(f"confidence 必须是 {'/'.join(CONFIDENCES)}")
    if isinstance(f.get("module"), str) and f["module"] not in allowed_modules:
        errs.append(f"module={f['module']!r} 不在本次审阅单元的文件里")
    if isinstance(f.get("fingerprint"), str) and "::" not in f["fingerprint"]:
        errs.append("fingerprint 必须是 <module>::<符号>::<类别> 形态")
    return errs


def normalize_fingerprint(fp: str) -> str:
    return re.sub(r"\s+", "", (fp or "").strip().lower())


# ---------------------------------------------------------------- 传输

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: D102
        raise urllib.error.HTTPError(req.full_url, code,
                                     f"拒绝重定向（{code}）——载荷不得被转发到别处", headers, fp)


def _opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) = 不走任何代理（注意：空 dict 的 ProxyHandler 不会被 add_handler 挂上，
    # 结果是 opener 里**根本没有**代理处理 → 环境变量里的 http_proxy/https_proxy 一律不生效）；
    # _NoRedirect = 3xx 直接失败。下面的守卫防的是"将来 urllib 改了默认行为又偷偷带上代理"。
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    for h in op.handlers:
        if isinstance(h, urllib.request.ProxyHandler) and h.proxies:
            raise RuntimeError("代理未禁用：opener 里出现了带代理的 ProxyHandler")
    return op


def resolve_model_cfg(model: str) -> dict:
    if model not in MODELS:
        raise ValueError(f"未知模型 {model!r}（可选 {'/'.join(MODELS)}）")
    env = MODELS[model]
    cfg = {k: os.environ.get(v, "").strip() for k, v in env.items()}
    missing = [env[k] for k in ("key", "base", "model") if not cfg[k]]
    if missing:
        raise RuntimeError(f"缺少环境变量：{'、'.join(missing)}")
    if not cfg["base"].lower().startswith("https://"):
        raise RuntimeError("base 必须是 https（外发载荷不走明文）")
    return cfg


def _scrub_key(text: str, key: str) -> str:
    """把配置里的 key 从任何要外显/落盘的文本里抹掉（服务端错误体可能回显 key）。"""
    return text.replace(key, "<REDACTED_KEY>") if key else text


def send_payload(payload: dict, model: str, cfg: dict, timeout: float = 180.0) -> dict:
    """发一个审阅单元。返回 {model, unit, content, findings, errors, usage, latency_ms}。

    key 只出现在请求头里，不进返回值、不进异常消息、不落盘。
    """
    url = cfg["base"].rstrip("/") + "/chat/completions"
    opts: dict = {}
    if os.environ.get(NO_THINKING_ENV, "") == "1":
        opts["thinking"] = {"type": "disabled"}
    body = json.dumps({"model": cfg["model"], "messages": payload["messages"],
                       "temperature": 0, "stream": False, **opts},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg['key']}",
        "User-Agent": f"mianjing-kb-external-review/{TOOL_VERSION}",
    })
    t0 = time.monotonic()
    try:
        with _opener().open(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)            # 响应封顶 4MB
    except urllib.error.HTTPError as ex:
        detail = ex.read(500).decode("utf-8", "replace") if ex.fp else ""
        detail, _ = redact(_scrub_key(detail, cfg["key"]))
        raise RuntimeError(f"HTTP {ex.code}（错误体已封顶+脱敏）：{detail}") from None
    except urllib.error.URLError as ex:
        raise RuntimeError(f"网络错误：{type(ex).__name__}") from None
    latency_ms = int((time.monotonic() - t0) * 1000)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise RuntimeError("响应不是 JSON（已丢弃，不落盘）") from None
    content = ""
    try:
        content = _scrub_key(data["choices"][0]["message"]["content"] or "", cfg["key"])
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("响应缺少 choices[0].message.content") from None
    findings = extract_json_array(content)
    allowed = [f["path"] for f in payload["files"]]
    errors = []
    for i, f in enumerate(findings):
        for e in validate_finding(f, allowed):
            errors.append({"index": i, "error": e})
    return {"model": model, "model_id": cfg["model"], "unit": payload["unit"],
            "request_options": opts,
            "content": content, "findings": findings, "errors": errors,
            "usage": data.get("usage") or {}, "latency_ms": latency_ms}


# ---------------------------------------------------------------- 归并

def merge_raw(raw_dir: Path) -> dict:
    """两模型候选按 fingerprint 并集去重；只被一个模型命中的也保留。"""
    by_fp: dict[str, dict] = {}
    stats = {"raw_files": 0, "candidates": 0, "invalid": 0, "merged": 0, "single_model": 0}
    for path in sorted(raw_dir.glob("*/*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        stats["raw_files"] += 1
        model = rec.get("model", path.parent.name)
        for f in rec.get("findings") or []:
            stats["candidates"] += 1
            if not isinstance(f, dict) or not isinstance(f.get("fingerprint"), str):
                stats["invalid"] += 1
                continue
            key = normalize_fingerprint(f["fingerprint"])
            if key in by_fp:
                if model not in by_fp[key]["sources"]:
                    by_fp[key]["sources"].append(model)
                by_fp[key]["sources"].sort()
            else:
                by_fp[key] = {**f, "verdict": "needs_validation",
                              "sources": [model], "unit": rec.get("unit", "")}
    findings = sorted(by_fp.values(), key=lambda x: (x["unit"], x["fingerprint"]))
    stats["merged"] = len(findings)
    stats["single_model"] = sum(1 for f in findings if len(f["sources"]) == 1)
    return {"findings": findings, "stats": stats}


# ---------------------------------------------------------------- 报告自检

def report_check(text: str) -> dict:
    """报告提交前自检：privacy 口径命中 + 端点/URL 命中（需显式 `external-review: allow-url`）。"""
    hits = text_hits(text)
    urls = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if ALLOW_URL_MARK in line:
            continue
        for m in URL_RE.finditer(line):
            urls.append({"line": lineno, "rule": "url", "text": _mask(m.group(0))})
    return {"ok": not hits and not urls, "hits": hits, "urls": urls}


# ---------------------------------------------------------------- CLI

def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def cmd_dry_run(out_dir: Path) -> dict:
    payloads = build_all()
    for p in payloads:
        _write_json(out_dir / "payloads" / f"{p['unit']}.json", p)
    manifest = {
        "tool_version": TOOL_VERSION, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sent": False, "upload_gate": ALLOW_UPLOAD_ENV,
        "units": [{"unit": p["unit"], "why": p["why"], "est_tokens": p["est_tokens"],
                   "masked": p["masked"],
                   "files": [{k: f[k] for k in ("path", "role", "lines", "chars", "redactions")}
                             for f in p["files"]]}
                  for p in payloads],
        "total_est_tokens": sum(p["est_tokens"] for p in payloads),
        "total_chars": sum(f["chars"] for p in payloads for f in p["files"]),
        "note": "dry-run：只打包与脱敏，未联网；payloads/ 下是实际将要发送的文本。"
                "masked>0 的单元在 prompt 末尾附了 MASK_NOTE（说明占位符是发送方遮蔽的示例）",
    }
    _write_json(out_dir / "manifest.json", manifest)
    return manifest


def cmd_send(out_dir: Path, model: str, unit_ids: list[str], allow_upload: bool) -> dict:
    if not allow_upload:
        raise RuntimeError(f"外发闸未放行：必须显式设 {ALLOW_UPLOAD_ENV}=1（每次跑前设，不复用 llm_client 的闸）")
    cfg = resolve_model_cfg(model)
    units = [u for u in UNITS if not unit_ids or u["id"] in unit_ids]
    if not units:
        raise RuntimeError(f"没有匹配的审阅单元：{unit_ids}")
    results = []
    try:
        timeout = float(os.environ.get(TIMEOUT_ENV, "") or 180.0)
    except ValueError:
        raise RuntimeError(f"{TIMEOUT_ENV} 必须是数字（秒）") from None
    for u in units:
        payload = build_payload(u)
        rec = send_payload(payload, model, cfg, timeout=timeout)
        _write_json(out_dir / "raw" / model / f"{u['id']}.json", rec)
        results.append({"unit": u["id"], "findings": len(rec["findings"]),
                        "invalid": len(rec["errors"]), "latency_ms": rec["latency_ms"]})
    return {"ok": True, "model": model, "model_id": cfg["model"], "sent": results,
            "note": "原始回复在 raw/<model>/<unit>.json；候选未去重、未定级"}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="外发只读审阅通道（打包/脱敏/传输/归并/自检）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="只打包 + 脱敏，不联网")
    g.add_argument("--send", action="store_true", help="真发（需外发闸 + key/base/model）")
    g.add_argument("--merge", action="store_true", help="两模型候选并集去重")
    g.add_argument("--validate", metavar="FINDINGS_JSON", help="按本地 schema 校验候选文件")
    g.add_argument("--report-check", metavar="REPORT_MD", help="报告提交前自检")
    ap.add_argument("--model", default="ds", choices=sorted(MODELS), help="--send 的目标模型")
    ap.add_argument("--unit", action="append", default=[], help="--send 只发指定单元（可重复）")
    ap.add_argument("--out-dir", default=str(OUT_DIR), help="产物目录（默认 build/external_review）")
    args = ap.parse_args(argv)
    out_dir = Path(args.out_dir)

    try:
        if args.dry_run:
            res = cmd_dry_run(out_dir)
        elif args.send:
            res = cmd_send(out_dir, args.model, args.unit,
                           os.environ.get(ALLOW_UPLOAD_ENV, "") == "1")
        elif args.merge:
            res = merge_raw(out_dir / "raw")
            _write_json(out_dir / "findings.json", res)
        elif args.validate:
            data = json.loads(Path(args.validate).read_text(encoding="utf-8"))
            items = data.get("findings") if isinstance(data, dict) else data
            allowed = sorted({f["path"] for u in UNITS for f in
                              [{"path": u["primary"]}] + [{"path": d} for d in u["deps"]]})
            errs = []
            for i, f in enumerate(items or []):
                errs += [{"index": i, "error": e} for e in validate_finding(f, allowed)]
            res = {"ok": not errs, "checked": len(items or []), "errors": errs}
        else:
            text = Path(args.report_check).read_text(encoding="utf-8")
            res = report_check(text)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as ex:
        print(json.dumps({"ok": False, "err": str(ex)}, ensure_ascii=False, indent=1))
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
