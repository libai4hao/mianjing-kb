# -*- coding: utf-8 -*-
"""llm_client：OpenAI 兼容 LLM 客户端（docs/15 §3.4——一份代码，两种 provider）。

环境变量路由（key 一配置就可以用，全部可覆盖）：
    LLM_PROVIDER     local | online（默认 local；只决定 base/并发/超时的缺省，不决定是否外发）
    LLM_BASE         local: http://127.0.0.1:11434/v1 | online: https://api.deepseek.com/v1
                     非回环地址一律按"内容离开本机"处理：需 LLM_ALLOW_CONTENT_UPLOAD=1 且上传前脱敏
                     回环地址也不等于"本机可信进程"（端口转发/隧道同样是回环）：只有 Ollama 默认
                     端口 11434 默认可信；其它回环端口按远程处理，LLM_TRUST_LOOPBACK=1 信任全部
                     回环、=0 连 11434 也不信（严格模式）
    LLM_KEY          online 必填（用户级环境变量，绝不进 git；local 留空）
    LLM_ALLOW_CONTENT_UPLOAD=1  显式同意把已脱敏文本发送到非本地 endpoint；默认拒绝
    LLM_MODEL        local: qwen3.5:4b | online: deepseek-flash
    LLM_CONCURRENCY  local: 1 | online: 8
    LLM_PRICE        输入价,输出价（¥/百万 token；如 "1,4"）
    LLM_JSON_MODE    覆盖 provider 默认的 json_object 支持开关（1/0 true/false yes/no on/off）
    LLM_NUM_CTX      上下文窗口透传（正整数，如 8192；缺省不透传——docs/13 §5）
                     keep_alive 是服务端部署项（OLLAMA_KEEP_ALIVE），客户端不实现
    LLM_THINKING     思考模式 enabled|disabled（缺省不传；V4 系列结构化输出需 disabled）
    LLM_THINK        Ollama 思考链 1/0（缺省 local=False；qwen3.5 不关会 42s/题、json_ok 0.75）
    LLM_RPM          全局请求/分钟上限（正整数；缺省不限。网关限流时设 5 等低值）

降级策略（docs/15 §3.4）：429/5xx/超时/网络 → 指数退避重试 3 次；单题 3 次失败由
batch_label 落 failed.jsonl 不阻塞整批。JSON 解析失败由 chat_json 这一层重试并
强化"只输出 JSON"（chat 本身不解析 JSON）。

用法：
    from mianjing_kb.llm_client import resolve_config, chat_json
    cfg = resolve_config()                 # online 缺 key → ConfigError（带配置指引）
    obj = chat_json(cfg, system, user)     # 严格 JSON：response_format + 围栏/前后缀宽松解析
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit, urlunsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.probe_provider import parse_json_loose  # noqa: E402  探针同款宽松解析（围栏/前后缀/嵌套抠取）


class ConfigError(Exception):
    """配置缺失/非法——消息带可执行的配置指引。"""


DEFAULTS = {
    "local": {
        "base": "http://127.0.0.1:11434/v1",
        # ollama 实际模型名（连字符）。2026-12-12 换代 qwen3-4b → qwen3.5:4b：
        # 50 题同库对照 qtype_acc 0.66 vs 0.70（差 2 题）、json_ok 均 1.00、
        # T1 5.78→8.52s、答案 454→788 字。旧模型 qwen3-4b 已于 2026-12-25 从 Ollama 库清理，回滚需先重新拉取。
        "model": "qwen3.5:4b",
        "concurrency": 1,
        "timeout": 300.0,          # 本地小模型慢
        "json_mode": False,        # ollama 不支持强制 json schema，靠提示词锁枚举
        # 思考链开关（仅 Ollama）：qwen3.5 默认开思考，不关的话 T1 会从 8.5s 涨到 42s、
        # json_ok 掉到 0.75（2026-12-12 实测）。默认关；LLM_THINK 可覆盖，见 ollama_think()。
        "think": False,
    },
    "online": {
        "base": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "concurrency": 8,
        "timeout": 60.0,
        "json_mode": True,         # 原生 response_format json_object
        "price": (1.0, 4.0),       # ¥/百万 token（闲时口径，预算估算用）
    },
}


def _as_str(name: str, raw) -> str:
    """配置值统一转字符串（os.environ 本就是 str；编程式调用传 int 等不得裸 AttributeError）。"""
    if not isinstance(raw, str):
        raise ConfigError(f"{name} 须为字符串，当前: {raw!r}（类型 {type(raw).__name__}）")
    return raw


def _parse_bool(name: str, raw: str) -> bool:
    """配置布尔解析（1/0 true/false yes/no on/off，大小写不敏感）；非法抛 ConfigError。"""
    v = _as_str(name, raw).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} 只接受 1/0 true/false yes/no on/off，当前: {raw!r}")


def ollama_think(env: dict | None = None) -> bool | None:
    """读取 LLM_THINK（只管 Ollama）：True/False 显式开关思考链，未设返回 None。

    为什么需要：qwen3.5 这类模型走 Ollama 默认开思考，prompt 里的 `/no_think`
    对它无效（2026-12-12 实测），思考链会把时延抬到 40 s 量级、并挤掉结构化输出的预算。
    关闭方式在 OpenAI 兼容端点上是 `reasoning_effort="none"`（原生 /api/chat 才认
    `think`，而 /v1 会忽略它）。未设时不发任何字段，保持旧模型行为。
    """
    e = env if env is not None else os.environ
    raw = e.get("LLM_THINK")
    return _parse_bool("LLM_THINK", raw) if raw else None


def _parse_positive_int(name: str, raw: str) -> int:
    """正整数配置（并发数）；非法/非正数抛 ConfigError 带指引。"""
    v = _as_str(name, raw).strip()
    try:
        n = int(v)
    except ValueError:
        raise ConfigError(f"{name} 须为正整数，当前: {raw!r}") from None
    if n <= 0:
        raise ConfigError(f"{name} 须为正整数，当前: {raw!r}")
    return n


def _parse_positive_float(name: str, raw: str) -> float:
    """正浮点配置（超时秒/限流）；非法、非正数、非有限（NaN/±Inf）抛 ConfigError。"""
    v = _as_str(name, raw).strip()
    try:
        f = float(v)
    except ValueError:
        raise ConfigError(f"{name} 须为正数，当前: {raw!r}") from None
    # P1：nan <= 0 恒为 False 会绕过下面的非正检查；inf 则让超时/限流失去意义。
    if not math.isfinite(f) or f <= 0:
        raise ConfigError(f"{name} 须为有限正数，当前: {raw!r}")
    return f


def _parse_price(raw: str) -> tuple[float, float]:
    """配置价格解析：必须恰好"输入价,输出价"两个非负浮点数；非法抛 ConfigError。"""
    parts = [p.strip() for p in _as_str("LLM_PRICE", raw).split(",")]
    if len(parts) != 2:
        raise ConfigError(f'LLM_PRICE 格式须为 "输入价,输出价"（如 "1,4"），当前: {raw!r}')
    try:
        pin, pout = float(parts[0]), float(parts[1])
    except ValueError:
        raise ConfigError(f'LLM_PRICE 须为数字对（如 "1,4"），当前: {raw!r}') from None
    # P1：nan 参与 < 0 比较恒为 False，价格变 nan 后累计费用也是 nan，
    # `cost > budget` 永远不成立——预算保护静默失效。inf 同样让费用估算失真。
    if not (math.isfinite(pin) and math.isfinite(pout)) or pin < 0 or pout < 0:
        raise ConfigError(f"LLM_PRICE 须为有限的非负数，当前: {raw!r}")
    return pin, pout


def _endpoint_host(base: str) -> str:
    """校验 LLM_BASE 并取出 host。

    只看真正要连的地址，不看 LLM_PROVIDER：provider 只是缺省值选择器，用户可以
    把 LLM_BASE 指到任何地方，用 provider 名判断"是否外发"会留后门。
    """
    raw = _as_str("LLM_BASE", base).strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise ConfigError(f"LLM_BASE 无法解析，当前: {raw!r}") from None
    if parts.scheme not in ("http", "https"):
        raise ConfigError(f"LLM_BASE 只允许 http/https，当前: {raw!r}")
    if "@" in parts.netloc:
        raise ConfigError("LLM_BASE 不允许带 user:pass@ 形式的凭证，请改用 LLM_KEY")
    if not parts.hostname:
        raise ConfigError(f"LLM_BASE 缺少主机名，当前: {raw!r}")
    if any(c.isspace() for c in raw):
        raise ConfigError(f"LLM_BASE 不允许包含空白字符，当前: {raw!r}")
    return parts.hostname


_LOOPBACK_NAMES = {"localhost", "localhost."}


def is_local_endpoint(base: str) -> bool:
    """目标地址是否为本机回环（localhost / 127.0.0.0/8 / ::1）。

    判定以实际地址为准：非回环一律按"内容会离开本机"处理，与 provider 叫什么无关。
    注意这只是**地址**判据，不等于"本机可信进程"——端口转发/隧道同样是回环地址，
    外发边界请用 `is_trusted_local`（2026-12-22 评审 P1-7）。
    """
    host = _endpoint_host(base).strip("[]").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:              # 域名（api.deepseek.com 等）→ 远程
        return False


TRUSTED_LOCAL_PORT = 11434          # Ollama 默认端口：默认唯一信任的本机端点
TRUST_LOOPBACK_ENV = "LLM_TRUST_LOOPBACK"


def _endpoint_port(base: str) -> int | None:
    try:
        return urlsplit(base).port
    except ValueError:
        return None


def is_trusted_local(base: str, env: dict | None = None) -> bool:
    """回环地址 **且** 是可信本机进程，才算"内容不出本机"（2026-12-22 评审 P1-7）。

    旧判据只看地址：本机端口转发（`ssh -L`、clash/v2ray 的 `127.0.0.1:7890`、本地 nginx
    反代到公网）同样是回环地址，于是同时绕过三道闸——不要求 `LLM_ALLOW_CONTENT_UPLOAD`、
    不做 `redact`、`require_remote_budget` 直接 return，题库原文整包出网且不留预算账。

    `LLM_TRUST_LOOPBACK` 三态：
      - 未设（缺省）：只有 Ollama 默认端口 11434 可信，其余回环按远程（fail-closed）；
      - `1`：信任任意回环端点（本机其它端口的推理服务）；
      - `0`：严格模式——连 11434 也不信（防 `ssh -L 11434:…` 这类把默认端口转发出去的场景）。

    局限：端口不是进程身份证明，缺省口径下"11434 上的隧道"仍会被信任；要完全闭合需
    `LLM_TRUST_LOOPBACK=0`（复核 P1-2）。
    """
    if not is_local_endpoint(base):
        return False
    e = env if env is not None else os.environ
    raw = e.get(TRUST_LOOPBACK_ENV)
    if raw:
        return _parse_bool(TRUST_LOOPBACK_ENV, raw)     # 1 → 全信；0 → 全不信
    return _endpoint_port(base) == TRUSTED_LOCAL_PORT


def _trust_env(cfg: dict | None) -> dict | None:
    """把 cfg 里解析好的信任开关还原成 env 形态（缺字段时返回 None → 读 os.environ）。

    `resolve_config(env=...)` 允许传入环境字典（测试/脚本），而 `chat` / `_post` /
    `cfg_is_local` 只拿到 cfg——信任开关必须跟着 cfg 走，否则"解析时放行、调用时按
    os.environ 判远程"。地址判据仍然每次按 base 现算（T99：缓存标志顶不掉守卫）。
    """
    if cfg is not None and "trust_loopback" in cfg:
        flag = cfg["trust_loopback"]
        if flag is None:
            return {}                                  # 缺省：按端口规则
        return {TRUST_LOOPBACK_ENV: "1" if flag else "0"}
    return None


def resolve_config(env: dict | None = None) -> dict:
    """环境变量 → 完整配置。online 缺 key 抛 ConfigError（带指引，不静默降级烧本地 GPU）。"""
    e = env if env is not None else os.environ
    provider = _as_str("LLM_PROVIDER", e.get("LLM_PROVIDER") or "local").strip().lower()
    if provider not in DEFAULTS:
        raise ConfigError(f"LLM_PROVIDER 只允许 local|online，当前: {provider!r}")
    d = DEFAULTS[provider]
    # P2 修复：json_mode 可由环境变量覆盖——换不支持 response_format 的兼容端点时可关；
    # 本地端点（如 llama.cpp server）支持时也可开。默认仍由 provider 类型决定。
    json_mode = _parse_bool("LLM_JSON_MODE", e["LLM_JSON_MODE"]) \
        if e.get("LLM_JSON_MODE") else bool(d["json_mode"])
    cfg = {
        "provider": provider,
        "base": _as_str("LLM_BASE", e.get("LLM_BASE") or d["base"]).rstrip("/"),
        "model": _as_str("LLM_MODEL", e.get("LLM_MODEL") or d["model"]),
        "key": _as_str("LLM_KEY", e.get("LLM_KEY") or ""),
        "concurrency": _parse_positive_int(
            "LLM_CONCURRENCY", e.get("LLM_CONCURRENCY") or str(d["concurrency"])),
        "timeout": _parse_positive_float(
            "LLM_TIMEOUT", e.get("LLM_TIMEOUT") or str(d["timeout"])),
        "json_mode": json_mode,
        "price": _parse_price(e["LLM_PRICE"]) if e.get("LLM_PRICE") else d.get("price", (0.0, 0.0)),
        # 在线 provider 不因配置 API key 就默认获得题库内容外发授权。
        "allow_content_upload": _parse_bool("LLM_ALLOW_CONTENT_UPLOAD", e["LLM_ALLOW_CONTENT_UPLOAD"])
        if e.get("LLM_ALLOW_CONTENT_UPLOAD") else False,
        # 批次三 R4：上下文窗口透传（docs/13 §5：批量打标 8192）；缺省 None 不透传
        "num_ctx": _parse_positive_int("LLM_NUM_CTX", e["LLM_NUM_CTX"])
        if e.get("LLM_NUM_CTX") else None,
        # DeepSeek/Qiniu V4 系列默认开思考，会把 max_tokens 吃光并返回空 content；
        # 显式 disabled 用于结构化打标。留空则不传，保持各家默认。
        "thinking": _as_str("LLM_THINKING", e.get("LLM_THINKING") or "").strip().lower() or None,
        # 网关 RPM 限流（七牛实测 5 次/分钟即触发 429）：>0 时按最小间隔 60/rpm 全局节流
        "rpm": _parse_positive_float("LLM_RPM", e["LLM_RPM"]) if e.get("LLM_RPM") else 0.0,
        # Ollama 专用思考链开关：None=不发字段（沿用模型默认），False/True=显式下发。
        # 未设 LLM_THINK 时用 provider 默认（local 默认 False，因为默认模型是 qwen3.5）。
        # 与上面的 thinking（openai_compat 的 {"type": ...}）不是同一个字段，别混用。
        "think": ollama_think(e) if e.get("LLM_THINK") else d.get("think"),
    }
    if cfg["thinking"] not in (None, "enabled", "disabled"):
        raise ConfigError(
            f"LLM_THINKING 只允许 enabled|disabled，当前: {cfg['thinking']!r}")
    # 外发边界以实际 endpoint 判定：local + 远程 LLM_BASE 同样属于外发。
    # 2026-12-22 评审 P1-7：回环但非 Ollama 默认端口（端口转发/隧道）同样按外发处理。
    raw_trust = e.get(TRUST_LOOPBACK_ENV)
    cfg["trust_loopback"] = _parse_bool(TRUST_LOOPBACK_ENV, raw_trust) if raw_trust else None
    cfg["local_endpoint"] = is_trusted_local(cfg["base"], e)
    if is_local_endpoint(cfg["base"]) and not cfg["local_endpoint"]:
        print(f"[warn] {cfg['base']} 是回环地址但端口不是 Ollama 默认 {TRUSTED_LOCAL_PORT}："
              "本轮按远程处理（需 LLM_ALLOW_CONTENT_UPLOAD + 脱敏 + 预算）。"
              f"确认它是本机进程后设 {TRUST_LOOPBACK_ENV}=1。", file=sys.stderr)
    if provider == "online" and not cfg["key"]:
        raise ConfigError(
            "online provider 需要 API key：请设用户级环境变量 LLM_KEY "
            "（PowerShell: [Environment]::SetEnvironmentVariable('LLM_KEY','sk-xxx','User')），"
            "或临时 $env:LLM_KEY='sk-xxx'。key 绝不进 git。")
    return cfg


def cfg_is_local(cfg: dict) -> bool:
    """配置是否指向本机回环——**唯一判据**（T99）。

    有 `base` 一律以 `base` 为准：缓存字段 `local_endpoint` 只是 `load_config` 的产物，
    复用本地 cfg 换掉 `base` 后它仍是 True，守卫与 `chat()` 若各用各的判据就会互相打脸。
    没有 `base` 时看显式 `local_endpoint`：`False` 按远程（fail-closed），缺省按离线。
    """
    base = (cfg.get("base") or "").strip()
    if base:
        return is_trusted_local(base, _trust_env(cfg))
    # 没有 base：显式 local_endpoint=False 仍按远程（fail-closed，整库补答这类入口靠它拦）；
    # 缺省则视为纯规则/离线配置（没有端点可外发）。
    flag = cfg.get("local_endpoint")
    return True if flag is None else bool(flag)


def require_remote_budget(cfg: dict, budget: float | None, *, tool: str = "LLM 批量调用") -> None:
    """远程端点费用守卫：非可信本机端点（远程地址或非 11434 回环端口）必须有有效单价与非零预算上限。

    fail-closed：只要内容会离开本机，就不能因为"provider 写的是 local""LLM_PRICE 没配"
    "价格配成 0/NaN"等原因让 --budget 静默失效。所有会累计费用的批量入口都必须调用。
    可信本机端点（回环 11434、`LLM_TRUST_LOOPBACK=1`，或显式 local_endpoint=True 的离线规则调用）不产生 API 费用，不做限制。
    判据统一走 `cfg_is_local`：有 `base` 就只看 `base`，缓存标志顶不掉守卫。
    """
    if cfg_is_local(cfg):
        return
    price = cfg.get("price") or (0.0, 0.0)
    if (len(price) != 2
            or not all(isinstance(p, (int, float)) and not isinstance(p, bool)
                       and math.isfinite(p) and p >= 0 for p in price)
            or not any(p > 0 for p in price)):
        raise ConfigError(
            f"{tool}：远程端点（{cfg.get('base') or '?'}）必须配置有效的每百万 token 价格"
            '（LLM_PRICE="输入价,输出价"，有限的非负数且至少一项大于 0）。'
            "零价/缺价/非法价格时费用估算恒为 0，--budget 形同虚设；请先配置真实单价，"
            "或把 LLM_BASE 改回本机回环端点")
    if (budget is None or not isinstance(budget, (int, float)) or isinstance(budget, bool)
            or not math.isfinite(budget) or budget <= 0):
        raise ConfigError(
            f"{tool}：远程端点必须设置有限且大于 0 的预算上限"
            "（--budget，单位元）。缺省或 NaN/Infinity 会让费用封顶失效，"
            "确认外发费用后再跑，如 --budget 2")


# ---------------- 脱敏（docs/15 §3.7：上传前必做） ----------------
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_WECHAT = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:"
    r"微信(?:号码?)?\s*[:：]?\s*"
    r"|(?:weixin|wx|qq)(?:(?:号|号码)\s*[:：]?\s*|\s*[:：]\s*|\s+|(?=[0-9_-]))"
    r")[A-Za-z0-9_-]{5,20}(?![A-Za-z0-9_-])"
)
_RE_IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_RE_NAMED_PERSON = re.compile(
    r"(?i)(?:姓名|联系人|收件人|候选人|面试者|作者|负责人|户主)\s*[:：=]\s*"
    r"[\u4e00-\u9fff·]{2,20}"
)
_RE_ADDRESS = re.compile(
    r"(?i)(?:家庭住址|联系地址|通信地址|住址|地址)\s*[:：=]\s*[^\r\n，。；;]{4,100}"
)
_RE_PASSPORT = re.compile(
    r"(?i)(?:护照(?:号码|号)?|passport(?:\s*(?:no|number))?)\s*[:：#=]?\s*[A-Z0-9]{6,20}"
)
_RE_BANK_ACCOUNT = re.compile(
    r"(?i)(?:银行卡号|银行账号|银行账户|bank\s*account|account\s*(?:no|number))"
    r"\s*[:：#=]?\s*[0-9 -]{10,30}"
)
REDACT_MARK = "[联系方式]"
PERSON_MARK = "[个人信息]"
PATH_MARK = "[本机路径]"
KEY_MARK = "[LLM_KEY]"
# 本机绝对路径（ISSUE-05）：题干/答案里常带盘符路径（`<盘符>:\<用户目录>\…`）或 POSIX 家目录前缀。
# 这类路径既是个人信息（用户名）又是本机目录结构，外发前必须遮罩。
# 前一个字符不能是字母/数字/下划线/斜杠/冒号——避免把 URL 里同名家目录片段当成路径；
# 中文字符不在排除集里，所以"路径是" + 盘符开头仍能命中。带空格的路径需原文加引号。
# #33：盘符路径也接受正斜杠（盘符 + 斜杠 + 用户目录）——Windows 绝对路径两种分隔符都遮罩。
# 前一字符排除集不含正斜杠于盘符分支前，避免把 URL 里同形片段误判（盘符后须紧跟分隔符）。
_RE_LOCAL_PATH_QUOTED = re.compile(r'''(["'])((?:[A-Za-z]:[\\/]|\\\\)[^\r\n]*?)\1''')
_RE_LOCAL_PATH = re.compile(
    r"""(?<![A-Za-z0-9_/\\:])"""
    r"""(?:[A-Za-z]:[\\/][^\s<>"'，,。；;、）)】]+"""
    r"""|\\\\[^\s\\/]+\\[^\s\\/]+\\[^\s<>"'，,。；;、）)】]+"""
    r"""|/(?:home|Users|root|tmp|var|opt|workspace|etc|usr|srv|data|mnt|media|private|Volumes|run|dev|proc|sys|boot)/[^\s<>"'，,。；;、）)】]+)""")
# 技术文档 URL 是题干上下文，保留 host/path；只清洗 userinfo、敏感 query 与 fragment。
_RE_URL = re.compile(r"https?://[^\s，。；）)】]+", re.I)
_RE_SENSITIVE_QUERY = re.compile(
    r"(?i)^(?:access[_-]?token|oauth[_-]?token|id[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|token|api[_-]?key|apikey|key|secret|sign|signature|"
    r"auth|authorization|password|passwd|pwd|session|sessionid|sig|x-amz-signature|"
    # T98：云厂商预签名/OAuth 的凭据参数名（列不全，故另有"值形状"兜底）
    r"x-amz-credential|x-amz-security-token|x-amz-signedheaders|"
    r"x-goog-credential|x-goog-signature|x-goog-security-token|googleaccessid|"
    r"x-oss-credential|x-oss-signature|x-oss-security-token|ossaccesskeyid|"
    r"x-cos-security-token|q-ak|q-signature|key-pair-id|policy|code|ticket|"
    r"sessiontoken|session[_-]token|credential|accesskeyid|awsaccesskeyid)$"
)
_RE_TOKEN_VALUE = re.compile(r"[A-Za-z0-9+/=_\-]{16,}")


def _looks_like_secret(value: str) -> bool:
    """参数名不在名单里时按**值形状**兜底（T98）。

    预签名/临时凭据的参数名每个云都在变，名单永远漏；但这类值有共性：够长、
    无空白、由 base64/hex/URL-safe 字符组成、同时含字母与数字。分页/排序/枚举
    这类正常参数的值都很短（`page=2`、`x=a%2Fb`），不会误伤。
    """
    text = unquote_plus(value or "")
    if len(text) < 16 or not _RE_TOKEN_VALUE.fullmatch(text):
        return False
    return any(c.isdigit() for c in text) and any(c.isalpha() for c in text)
_RE_URL_PARAM = re.compile(r"(?i)(^|&amp;|[&;])([^=&#;]+)=([^&#;]*)")
_RE_ADJACENT_URL = re.compile(r"(?<=[,;])(?=https?://)", re.I)
_URL_SECRET_MARK = "REDACTED"
_MAX_LOCATION_CHARS = 120


def _short_location(raw: str) -> str:
    """重定向地址只保留 scheme://host[:port]/path（T109）。

    3xx 响应头由对端控制，可以塞预签名 query（`X-Amz-Signature=…`）或任意长度内容；
    原文进错误串会同时污染日志与 `--budget` 报告，`scrub_secret` 只认本机 key，认不出这些。
    故先剥 query/fragment 再截断。
    """
    loc = (raw or "").strip()
    if not loc:
        return "未知地址"
    try:
        parts = urlsplit(loc)
    except ValueError:
        text = loc
    else:
        text = (urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
                if parts.scheme and parts.netloc
                else loc.split("#", 1)[0].split("?", 1)[0])
    if len(text) > _MAX_LOCATION_CHARS:
        return text[:_MAX_LOCATION_CHARS] + "…"
    return text


def _sanitize_params(raw: str) -> tuple[str, bool]:
    changed = False

    def _replace(match: re.Match) -> str:
        nonlocal changed
        # 参数名可能被多层百分号编码（`%256Bey` 解一层仍是 `%6Bey`），最多解 3 层再判（T98）
        name = match.group(2)
        decoded = name
        for _ in range(3):
            nxt = unquote_plus(decoded)
            if nxt == decoded:
                break
            decoded = nxt
        if (not _RE_SENSITIVE_QUERY.match(decoded.strip())
                and not _looks_like_secret(match.group(3))):
            return match.group(0)
        changed = True
        return f"{match.group(1)}{name}={_URL_SECRET_MARK}"

    return _RE_URL_PARAM.sub(_replace, raw), changed


def _sanitize_url(raw: str) -> tuple[str, bool]:
    """保留技术 URL，但去掉 userinfo 与 query/fragment 中的敏感参数。"""
    chunks = _RE_ADJACENT_URL.split(raw)
    if len(chunks) > 1:
        cleaned = []
        changed = False
        for chunk in chunks:
            clean, hit = _sanitize_url(chunk)
            cleaned.append(clean)
            changed = changed or hit
        return "".join(cleaned), changed
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[URL]", True
    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]       # 去掉 userinfo，保留 host:port
        changed = True
    query, query_changed = _sanitize_params(parts.query)
    changed = changed or query_changed
    fragment = parts.fragment
    prefix, separator, params = fragment.partition("?")
    clean_prefix, prefix_changed = _sanitize_params(prefix)
    fragment_changed = prefix_changed
    if separator:
        clean_params, params_changed = _sanitize_params(params)
        fragment_changed = prefix_changed or params_changed
        if fragment_changed:
            fragment = clean_prefix + separator + clean_params
    else:
        fragment = clean_prefix
    changed = changed or fragment_changed
    if not changed:
        return raw, False
    clean = urlunsplit((parts.scheme, netloc, parts.path, query, fragment))
    return clean, True


def scrub_secret(text: str, cfg: dict | None = None) -> str:
    """异常/日志出口统一清洗密钥：配置里的原值、`sk-...`、Bearer 头都不留。

    key 只应出现在 Authorization 请求头里；HTTPError 响应体、URLError 文本、重试
    汇总都可能把它带回来（有的网关会把请求头回显到错误 JSON），所以在**拼错误
    字符串时**清洗，而不是指望调用方记得脱敏。
    """
    if text is None:
        return ""
    s = str(text)
    key = (cfg or {}).get("key") or ""
    if key:
        s = s.replace(key, KEY_MARK)
    s = re.sub(r"sk-[A-Za-z0-9_\-]{6,}", KEY_MARK, s)
    s = re.sub(r"(?i)(authorization\s*:\s*bearer\s*)\S+", r"\1" + KEY_MARK, s)
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1" + KEY_MARK, s)
    return s



def redact(text: str) -> tuple[str, bool]:
    """遮罩本机绝对路径及常见结构化联系方式、姓名/地址标签、护照和银行账号。

    这不是通用 NER：无法保证识别没有字段标签的自由文本姓名/住址；online 请求另需显式
    LLM_ALLOW_CONTENT_UPLOAD=1，授权后仍只发送本函数处理过的文本。
    """
    hit = False

    def _sub(rx: re.Pattern) -> None:
        nonlocal text, hit
        new = rx.sub(REDACT_MARK, text)
        if new != text:
            hit = True
            text = new

    for rx in (_RE_NAMED_PERSON, _RE_ADDRESS, _RE_PASSPORT, _RE_BANK_ACCOUNT):
        new_text = rx.sub(PERSON_MARK, text)
        if new_text != text:
            hit = True
            text = new_text

    # 先遮引号路径（允许空格），再遮裸路径；都保留原引号/边界字符，避免把句子吞掉。
    def _quoted(m: re.Match) -> str:
        nonlocal hit
        hit = True
        return f"{m.group(1)}{PATH_MARK}{m.group(1)}"

    text = _RE_LOCAL_PATH_QUOTED.sub(_quoted, text)
    new_text = _RE_LOCAL_PATH.sub(PATH_MARK, text)
    if new_text != text:
        hit = True
        text = new_text

    for rx in (_RE_IDCARD, _RE_PHONE, _RE_EMAIL, _RE_WECHAT):
        _sub(rx)

    def _url_sub(m: re.Match) -> str:
        nonlocal hit
        clean, changed = _sanitize_url(m.group(0))
        if changed:
            hit = True
        return clean

    # 2026-11-20：URL 不再整体遮罩——技术题常带文档/仓库链接，整段删掉会丢上下文；
    # 只清洗 userinfo 与 query/fragment 中的敏感参数，host/path 保留。
    text = _RE_URL.sub(_url_sub, text)
    return text, hit


# ---------------- 网络层 ----------------
_RATE_LOCK = threading.Lock()
_RATE_NEXT = 0.0


def _rate_wait(cfg: dict) -> None:
    """按 cfg["rpm"] 全局节流（跨线程共享下一次可发时刻）。429 网关多为滑动窗口，
    单纯并发 1 仍会超；必须保证相邻请求间隔 >= 60/rpm。"""
    rpm = float(cfg.get("rpm") or 0)
    if rpm <= 0:
        return
    global _RATE_NEXT
    with _RATE_LOCK:
        now = time.monotonic()
        wait = max(0.0, _RATE_NEXT - now)
        _RATE_NEXT = max(now, _RATE_NEXT) + 60.0 / rpm
    if wait > 0:
        time.sleep(wait)


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝自动跟随 3xx。

    urllib 默认会跟随重定向；307/308 连 POST 体一起重发、并带上原 Authorization 头。
    出口地址一旦被改写，`allow_content_upload` 的端点授权就失效了，凭据也可能被转到
    另一台主机。这里直接拒绝，交给调用方快速失败。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirect())
# 2026-12-10 评审 C4：回环端点在 chat() 里既不脱敏也不要求 LLM_ALLOW_CONTENT_UPLOAD
# （remote=False），而 build_opener 只换掉了重定向 handler，默认 ProxyHandler 仍在——
# 本机或注册表一旦配了代理（HTTP_PROXY/HTTPS_PROXY/IE 代理），"本地端点"的请求体
# （题库原文 + 相邻题上下文）会整包发给代理服务器，两道闸同时被绕过。
# 回环端点显式禁用代理；远程端点保持原行为（用户可能确实需要代理出网）。
_OPENER_NOPROXY = urllib.request.build_opener(_RefuseRedirect(),
                                             urllib.request.ProxyHandler({}))


# #46：provider 响应体字节上限——正常 chat 响应远小于此；超限按网络错误快速失败，
# 不无限缓冲（urllib timeout 只管 socket，不管总传输量）。
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def _read_capped(resp, cap: int = MAX_RESPONSE_BYTES) -> bytes:
    """有界读取响应体；超过 cap 抛 OSError（调用方归一为网络错误）。"""
    buf = bytearray()
    while True:
        chunk = resp.read(min(1 << 20, cap + 1 - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > cap:
            raise OSError(f"provider 响应体超过 {cap} 字节上限")
    return bytes(buf)


def _post(cfg: dict, payload: dict) -> tuple[int, dict]:
    """POST /chat/completions。返回 (status, resp)；网络层异常归一为 (0, {"error": ...})。

    网络出口处的最后一道闸：非回环地址且没有内容外发授权，直接拒绝，不发一个字节。
    3xx 不跟随：重定向等于换出口，授权与凭据都不再成立。
    """
    if not is_trusted_local(cfg["base"], _trust_env(cfg)) and not cfg.get("allow_content_upload", False):
        raise ConfigError(
            f"LLM_BASE（{cfg['base']}）不是可信本机端点，上传题库内容需显式授权："
            "确认风险后设置 LLM_ALLOW_CONTENT_UPLOAD=1，再重新启动命令。"
            f"（回环但非 {TRUSTED_LOCAL_PORT} 端口时，确知是本机进程可设 {TRUST_LOOPBACK_ENV}=1）")
    req = urllib.request.Request(
        cfg["base"] + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {cfg['key']}"} if cfg["key"] else {})},
        method="POST")
    opener = _OPENER_NOPROXY if is_local_endpoint(cfg["base"]) else _OPENER
    try:
        with opener.open(req, timeout=cfg["timeout"]) as resp:
            raw = _read_capped(resp).decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw or "{}")
            except ValueError as ex:
                # 评审 T54：200 + 非 JSON 体（网关/代理返回 HTML）——JSONDecodeError ⊂ ValueError，
                # 原先不在下面两个 except 里，会穿透 chat() 的重试循环；该次调用既无 usage 也无
                # attempts，--budget 记 0 元、unaccounted_attempts 不增。归一为网络错误走既有重试链。
                return 0, {"error": scrub_secret(
                    f"响应体不是 JSON（{type(ex).__name__}）", cfg)}
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            loc = _short_location(e.headers.get("Location", "") if e.headers else "")
            return e.code, {"error": scrub_secret(
                f"HTTP {e.code} 重定向被拒绝（禁止把请求与凭据转发到 {loc}）", cfg)}
        try:
            body = json.loads(_read_capped(e).decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            body = {"raw": scrub_secret(str(e), cfg)}
        if isinstance(body, dict) and body.get("error"):
            body["error"] = scrub_secret(body["error"], cfg)
        return e.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {"error": scrub_secret(f"{type(e).__name__}: {e}", cfg)}


# 各提供方把"输出被 max_tokens 截断"报成不同值：OpenAI 兼容端点与 Ollama 用 "length"，
# Anthropic 用 "max_tokens"，部分网关用 "max_output_tokens"。三者都是截断，不能只认 length。
TRUNCATED_FINISH = frozenset({"length", "max_tokens", "max_output_tokens"})


def is_truncated(result: dict | None) -> bool:
    """LLM 返回是否因 max_tokens 被截断（finish_reason 命中 TRUNCATED_FINISH）。

    截断的文本/JSON 是"看起来完整"的残句：下游要么拒收（answer_backfill / 打标），
    要么必须显式降级，不许当正常结果落库。
    """
    return bool(result) and (result.get("finish_reason") or "") in TRUNCATED_FINISH


def strip_think(text: str) -> str:
    """线性剥离 <think>...</think> 思考链（#45）。

    旧实现 re.sub(r"<think>.*?</think>", DOTALL) 对未闭合标签是 O(n²) 回溯：
    每个 <think> 都要扫到串尾找闭合。这里用 find 顺序消费，未闭合的 <think>
    直接截到串尾（思考链无闭合即丢弃其后内容），嵌套按最近闭合配对。
    """
    out = []
    i = 0
    n = len(text)
    while i < n:
        start = text.find("<think>", i)
        if start < 0:
            out.append(text[i:])
            break
        out.append(text[i:start])
        end = text.find("</think>", start + 7)
        if end < 0:
            break               # 未闭合：丢弃其后全部内容
        i = end + 8
    return "".join(out).strip()


def chat(cfg: dict, system: str, user: str, *, json_mode: bool = False,
         max_tokens: int = 128, temperature: float = 0.1,
         retries: int = 3, sleep: float = 1.0) -> dict:
    """一次对话（含重试退避）。返回 {text, latency_ms, tokens, prompt_tokens,
    completion_tokens[, finish_reason]}（F5：in/out 拆分，tokens 为两者合计；
    finish_reason="length" 表示答案被 max_tokens 截断，调用方需自行判定可信度，
    统一判据用 `is_truncated()`）；
    重试耗尽抛 RuntimeError。cfg["num_ctx"] 设置时 payload 透传 options.num_ctx
    （Ollama 上下文窗口，R4）。

    降级链：429/5xx/超时/网络 → 指数退避重试。"解析失败换强化 prompt 重试"发生在
    chat_json 层，本函数不解析 JSON。
    """
    remote = not is_trusted_local(cfg["base"], _trust_env(cfg))
    if remote and not cfg.get("allow_content_upload", False):
        raise ConfigError(
            f"LLM_BASE（{cfg['base']}）不是可信本机端点，题库内容会离开本机；"
            "确认外发风险后显式设置 LLM_ALLOW_CONTENT_UPLOAD=1，再重新启动命令。"
            f"（只看实际地址与端口，不看 LLM_PROVIDER；回环但非 {TRUSTED_LOCAL_PORT} 端口时，"
            f"确知是本机进程可设 {TRUST_LOOPBACK_ENV}=1）")
    # 最终网络边界再次脱敏，避免新增调用方绕过 batch_label 的预处理。
    # 该规则只覆盖可识别格式，不构成自由文本匿名化保证。
    outbound_system = redact(system)[0] if remote else system
    outbound_user = redact(user)[0] if remote else user
    try:
        ollama_endpoint = urlsplit(cfg["base"]).port == 11434
    except ValueError:
        raise ConfigError(f"LLM_BASE 端口无法解析，当前: {cfg['base']!r}") from None
    sys_prompt = outbound_system
    last_err = ""
    failed_attempts = 0
    attempts_made = 0
    for attempt in range(1, retries + 1):
        attempts_made = attempt
        if attempt > 1 and json_mode:
            sys_prompt = outbound_system + "\n只输出严格 JSON，不要任何其他文字、围栏或解释。"
        # /no_think 是 Ollama 专用控制标记；只有本次 JSON 调用且服务端支持时可省略。
        u_text = (outbound_user if (json_mode and cfg.get("json_mode")) or not ollama_endpoint
                  else outbound_user + "\n/no_think")
        payload = {
            "model": cfg["model"],
            "messages": [{"role": "system", "content": sys_prompt},
                         {"role": "user", "content": u_text}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode and cfg.get("json_mode"):
            payload["response_format"] = {"type": "json_object"}
        if cfg.get("thinking"):
            payload["thinking"] = {"type": cfg["thinking"]}
        # Ollama 的思考链开关（LLM_THINK）：OpenAI 兼容端点（/v1/chat/completions）
        # 不认原生 /api/chat 的 "think" 字段（2026-12-12 实测被忽略、思考照跑），
        # 只认 reasoning_effort="none"。故这里发 reasoning_effort，且只对 Ollama 端点，
        # 别把它发给线上 provider（DeepSeek 等对未知 values 可能 400）。
        if cfg.get("think") is False and ollama_endpoint:
            payload["reasoning_effort"] = "none"
        # R4：num_ctx 设置时透传（Ollama 上下文窗口）；keep_alive 是服务端部署项
        # （OLLAMA_KEEP_ALIVE），客户端不实现——docs/13:76
        # options 是 Ollama 原生字段，OpenAI 兼容端点遇未知键可能直接 400 → 只对回环端点透传。
        # 判据与其余外发判断一致：看实际地址（T110），不看 LLM_PROVIDER 标签。
        # 2026-12-22 复核 P1-1：`num_ctx` 的判据是"回环端点"（T110：options 是 Ollama 原生
        # 字段，非回环端点带上去可能 400），与外发授权判据解耦——否则本机非 11434 端口的
        # 推理服务即使显式授权外发，也会静默丢掉上下文窗口设置。
        if cfg.get("num_ctx") and is_local_endpoint(cfg["base"]):
            payload["options"] = {"num_ctx": cfg["num_ctx"]}
        t0 = time.perf_counter()
        _rate_wait(cfg)
        st, resp = _post(cfg, payload)
        latency = round((time.perf_counter() - t0) * 1000)
        if st == 200:
            finish = None
            try:
                ch0 = resp["choices"][0]
                text = ch0["message"]["content"] or ""
                finish = ch0.get("finish_reason")
            except (KeyError, IndexError, TypeError):
                text = ""
            text = strip_think(text)  # 思考链兜底剥离（线性，#45）
            u = resp.get("usage") or {}
            out = {"text": text, "latency_ms": latency,
                   "prompt_tokens": int(u.get("prompt_tokens") or 0),
                   "completion_tokens": int(u.get("completion_tokens") or 0),
                   "tokens": int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0),
                   # 2026-12-10 评审 C5：本次成功前的失败尝试（429/5xx/超时）没有 usage，
                   # 但服务商可能已计费。调用方据此保守补账，否则 --budget 是假封顶。
                   "failed_attempts": failed_attempts}
            if finish:
                out["finish_reason"] = finish
            return out
        last_err = scrub_secret(
            f"status={st} {str(resp.get('error') or resp)[:160]}", cfg)
        if st and st not in (429, 500, 502, 503, 504) and st != 0:
            break               # 4xx（鉴权/参数）重试无意义，快速失败
        failed_attempts += 1
        if attempt < retries:   # 末次失败不再空等（随后就 raise）
            time.sleep(sleep * (2 ** (attempt - 1)) + random.uniform(0, sleep / 2))
    err = RuntimeError(scrub_secret(f"LLM 调用重试 {retries} 次耗尽: {last_err}", cfg))
    # 实际发出的尝试数（含 4xx 快速失败的那一次）：batch_label 按本轮平均用量保守补账
    # （#37 只覆盖了带 usage 的异常）。
    err.attempts = attempts_made
    raise err


def chat_json(cfg: dict, system: str, user: str, **kw) -> dict:
    """JSON 对话：chat + 宽松解析。解析失败返回 r（parse_failed=True, obj=None），
    调用方按 r.get("obj") 判（obj=None 即失败，落 failed 队列）。

    截断即不可信（与 R6-22 同口径）：`finish_reason` 命中 TRUNCATED_FINISH 时置
    `truncated=True` 并强制 `obj=None`。宽松解析能从半截 JSON 里抢救出部分字段，
    照常校验会把缺字段/被切半的结论当成有效标签落库；原文仍留在 r["text"] 供诊断。
    """
    r = chat(cfg, system, user, json_mode=True, **kw)
    r["truncated"] = is_truncated(r)
    obj = None if r["truncated"] else parse_json_loose(r["text"])
    if obj is None:
        r["parse_failed"] = True
    r["obj"] = obj
    return r
