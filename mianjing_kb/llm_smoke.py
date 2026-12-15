# -*- coding: utf-8 -*-
"""P3-④ 前置：本地 LLM 冒烟对比（docs/11 §4 的 0.5 天验证）。

对指定模型跑 20 题双任务并量化：
  T1 RAG 问答：rag_contexts top3 → 依据作答；指标 = 延迟、作答长度、grounded 率（答案是否引用 context 词面）
  T2 结构化抽取：题干+答案 → JSON {qtype, difficulty, tags}；指标 = JSON 解析成功率、qtype 准确率
用法：
    python -m mianjing_kb.llm_smoke --model qwen3:8b
    python -m mianjing_kb.llm_smoke --model glm4:9b --n 20
    python -m mianjing_kb.llm_smoke --model qwen3.5:4b --think off   # qwen3.5 必须关思考
输出：build/llm_smoke_<model>.json + 控制台 summary
前提：ollama serve 已在 11434。
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb import llm_client  # noqa: E402
from mianjing_kb.kb import config  # noqa: E402
from mianjing_kb.search import rag_contexts, _con  # noqa: E402

OUT_DB = Path(config.BUILD_DIR) / "面经库.db"
ENDPOINT = "http://localhost:11434/v1/chat/completions"
QTYPES = ["八股", "算法", "HR", "场景", "项目"]
THINK_RE = re.compile(r"<think>.*?</think>", re.S)

# T2 抽取用的两类 prompt：
#   basic  —— 只列枚举值（2026-11-17 冒烟与 2026-12-12 首轮对照用的口径，保留以便复现）
#   rubric —— 补五类判别口径 + 判定顺序，用于区分「模型分类能力」和「猜标签」
T2_PROMPTS = {
    "basic": (
        "你是面试题标注器。阅读题目与答案，只输出 JSON，不要解释。\n"
        '格式：{"qtype": <从 八股/算法/HR/场景/项目 中选恰好一个>, '
        '"difficulty": <1-5整数>, "tags": [<关键词>, ...]}\n\n'
        "题目：{q}\n答案：{a}"
    ),
    "rubric": (
        "你是面试题标注器。阅读题目与答案，只输出 JSON，不要解释。\n"
        '格式：{"qtype": <从 八股/算法/HR/场景/项目 中选恰好一个>, '
        '"difficulty": <1-5整数>, "tags": [<关键词>, ...]}\n\n'
        "五类的判别口径：\n"
        "1. 算法：要求写代码、讲解题思路或分析复杂度的题（排序、动态规划、链表、二叉树等），"
        "典型问法「如何实现/时间复杂度/手写」。\n"
        "2. 项目：围绕简历里做过的具体项目或实习追问，答案依赖个人经历（架构选型、难点、"
        "指标、职责边界），典型问法「你项目里/你负责的/你怎么设计」。\n"
        "3. 场景：给出一个开放情境要求设计方案或做取舍，无唯一标准答案（如「如何设计秒杀」"
        "「线上 CPU 飙高怎么排查」「如何保证缓存一致性」）。\n"
        "4. 八股：考通用技术知识点本身，有相对标准的说法（如「TCP 三次握手为什么不是两次」"
        "「JVM 内存分区」「Redis 持久化方式区别」）。\n"
        "5. HR：动机、性格、职业规划、薪资、面试与 offer 流程、团队协作感受等非技术或软性问题"
        "（含自我介绍、为什么离职、能否接受城市调整）。\n\n"
        "判定顺序：先判是否要代码/复杂度（算法）→ 是否围绕「你做过的东西」追问（项目）→ "
        "是否给情境要方案（场景）→ 是否考知识点（八股）→ 其余归 HR。\n\n"
        "题目：{q}\n答案：{a}"
    ),
}


def _strip_think(text: str) -> str:
    """线性剥离思考链（与 llm_client.strip_think 同口径，#45）。"""
    from mianjing_kb.llm_client import strip_think
    return strip_think(text)


def chat(model: str, prompt: str, timeout: float = 300.0,
         *, think: bool | None = None) -> tuple[str, float]:
    """OpenAI 兼容调用，返回 (回复文本, 延迟秒)。

    Qwen3 默认开思考链，会吃掉大量 token 且污染 JSON 抽取 → 统一追加 /no_think 关闭。
    但 `/no_think` 只对 Qwen3 有效：qwen3.5 不认这个标记（2026-12-12 实测：思考链照跑，
    T1 平均 42 s，结构化输出率掉到 0.75）。这类模型要发 `reasoning_effort="none"`
    （本文件走 /v1 兼容端点，原生 `think` 字段在这里会被忽略）。缺省按 LLM_THINK 环境变量。

    评审 T50（H4，2026-12-14）：原先用裸 `urllib.request.urlopen`——默认 opener 带
    ProxyHandler，本机/注册表配了代理且 `no_proxy` 未含 localhost 时，题库原文（题干 + 答案 +
    top3 上下文）会整包发给代理；且无脱敏、无响应体上限。现与 `llm_client` 同口径：回环端点走
    `_OPENER_NOPROXY`、发送前 `redact`、响应体 `_read_capped`。
    注意：脱敏会遮罩本机路径/联系方式/姓名地址标签，冒烟输入与修复前不再逐字节相同
    （grounded 率等指标可能有轻微变化）。
    """
    t = think
    if t is None:
        t = llm_client.ollama_think()
    safe_prompt, _ = llm_client.redact(prompt)
    body_obj = {"model": model,
                "messages": [{"role": "user", "content": safe_prompt + "\n/no_think"}],
                "stream": False, "temperature": 0.2}
    if t is False:
        body_obj["reasoning_effort"] = "none"
    body = json.dumps(body_obj).encode("utf-8")
    req = urllib.request.Request(ENDPOINT, data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with llm_client._OPENER_NOPROXY.open(req, timeout=timeout) as resp:
        data = json.loads(llm_client._read_capped(resp).decode("utf-8"))
    latency = time.perf_counter() - t0
    text = data["choices"][0]["message"]["content"]
    return _strip_think(text), latency


def sample_questions(n: int, seed: int = 42, db_path=None) -> list[dict]:
    con = _con(Path(db_path) if db_path else OUT_DB)
    rows = con.execute(
        "SELECT q.qid, q.q_text, q.a_text, q.qtype FROM questions q "
        "WHERE q.conf='high' AND length(q.a_text)>100 AND q.a_text NOT LIKE '%```%' "
        "ORDER BY q.qid").fetchall()
    rng = random.Random(seed)
    # 按 qtype 分层抽样，保证覆盖
    by_type: dict[str, list] = {}
    for r in rows:
        by_type.setdefault(r["qtype"], []).append(dict(r))
    picked: list[dict] = []
    for qt in QTYPES:
        pool = by_type.get(qt, [])
        picked += rng.sample(pool, min(len(pool), max(1, n // 5)))
    # 补齐到 n：候选不足就返回已有（R6-8：旧版 while+random.choice 在候选耗尽后原地打转，
    # --n 大于库存时进程永挂）。顺序遍历天然终止。
    have = {p["qid"] for p in picked}
    for r in rows:
        if len(picked) >= n:
            break
        if r["qid"] not in have:
            picked.append(dict(r))
            have.add(r["qid"])
    con.close()
    return picked[:n]


def grounded(answer: str, contexts: list[dict]) -> bool:
    """粗判：答案与 context 有词面交集（去掉停用词后取 2 字以上片段）。"""
    blob = " ".join(c["answer"][:600] for c in contexts)
    for i in range(0, len(answer) - 3, 8):
        frag = answer[i:i + 4]
        if len(frag) >= 3 and frag in blob:
            return True
    return False


def _t2_prompt(version: str, q_text: str, a_text: str) -> str:
    """渲染 T2 prompt。

    不能用 str.format：模板里带 JSON 示例的花括号，format 会把它当占位符
    （KeyError: '"qtype"'）。这里用显式替换，只认 {q}/{a} 两个占位符。
    """
    return T2_PROMPTS[version].replace("{q}", q_text).replace("{a}", a_text)


def run(model: str, n: int, seed: int, tasks: tuple[str, ...] = ("t1", "t2"),
        think: bool | None = None, t2_prompt: str = "basic") -> dict:
    if t2_prompt not in T2_PROMPTS:
        raise ValueError(f"t2_prompt 只支持 {sorted(T2_PROMPTS)}，当前: {t2_prompt!r}")
    qs = sample_questions(n, seed)
    con = _con(OUT_DB)
    t1_rows, t2_rows = [], []
    for i, q in enumerate(qs):
        # T1 RAG 问答
        if "t1" in tasks:
            ctx = rag_contexts(con, q["q_text"][:60], 3)
            # 空白答案（`has_answer=False`）不拼进参考资料：把空壳当资料等同"给了答案但空白"，
            # 模型会顺着编，评测出来的 grounded 也是假的。
            ctx_txt = "\n\n".join(
                f"[{j+1}] {c['question']}\n{c['answer'][:400]}"
                for j, c in enumerate(ctx["contexts"]) if c.get("has_answer", True))
            prompt = (f"根据以下参考资料回答面试题。若资料不足以回答，请明确说\"资料不足\"。\n\n"
                      f"题目：{q['q_text']}\n\n参考资料：\n{ctx_txt}")
            try:
                ans, lat = chat(model, prompt, think=think)
                t1_rows.append({"qid": q["qid"], "latency": round(lat, 2),
                                "chars": len(ans), "grounded": grounded(ans, ctx["contexts"]),
                                "answer": ans[:400]})
            except Exception as ex:  # noqa: BLE001
                t1_rows.append({"qid": q["qid"], "err": f"{type(ex).__name__}: {ex}"[:120]})
        # T2 结构化抽取（prompt 版本可切换，见 T2_PROMPTS）
        if "t2" in tasks:
            prompt2 = _t2_prompt(t2_prompt, q["q_text"][:300], q["a_text"][:800])
            try:
                out2, lat2 = chat(model, prompt2, think=think)
                m = re.search(r"\{.*\}", out2, re.S)
                parsed = json.loads(m.group(0)) if m else None
                ok = parsed is not None and parsed.get("qtype") in QTYPES
                t2_rows.append({"qid": q["qid"], "json_ok": ok,
                                "qtype_correct": bool(ok and parsed.get("qtype") == q["qtype"]),
                                "qtype_pred": (parsed or {}).get("qtype"),
                                "raw": out2[:200],
                                "latency": round(lat2, 2)})
            except Exception as ex:  # noqa: BLE001
                t2_rows.append({"qid": q["qid"], "json_ok": False, "err": f"{type(ex).__name__}"[:60]})
    con.close()

    def _stat(rows, key):
        """latency/chars → 数值均值；bool → 真值率。"""
        vals = [r[key] for r in rows if key in r and isinstance(r[key], (bool, int, float))]
        if not vals:
            return None
        if any(isinstance(v, bool) for v in vals):
            return round(sum(1 for v in vals if v) / len(vals), 3)
        return round(sum(vals) / len(vals), 2)

    summary = {
        "model": model, "n": len(qs), "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "t2_prompt": t2_prompt,
        "t1_rag": {"err": sum(1 for r in t1_rows if "err" in r),
                   "latency_avg": _stat(t1_rows, "latency"),
                   "grounded_rate": _stat(t1_rows, "grounded"),
                   "answer_chars_avg": _stat([r for r in t1_rows if "chars" in r], "chars")},
        "t2_extract": {"err": sum(1 for r in t2_rows if "err" in r),
                       "latency_avg": _stat(t2_rows, "latency"),
                       "json_ok_rate": _stat(t2_rows, "json_ok"),
                       "qtype_acc": _stat(t2_rows, "qtype_correct")},
    }
    out = {"summary": summary, "t1": t1_rows, "t2": t2_rows, "tasks": list(tasks)}
    suffix = "" if set(tasks) >= {"t1", "t2"} else "_" + "".join(tasks)
    outp = Path(config.BUILD_DIR) / f"llm_smoke_{model.replace(':', '_').replace('/', '_')}{suffix}.json"
    outp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"summary": summary, "out": str(outp)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="本地 LLM 冒烟对比")
    ap.add_argument("--model", required=True)
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tasks", default="t1,t2", help="t1/t2 或逗号组合，如 --tasks t2 只补测抽取")
    ap.add_argument("--think", choices=("auto", "off", "on"), default="auto",
                    help="Ollama 思考链开关：auto=按 LLM_THINK 环境变量；off/on=显式指定。"
                         "qwen3.5 必须 off，否则正文返回空串")
    ap.add_argument("--t2-prompt", choices=tuple(T2_PROMPTS), default="basic",
                    help="T2 抽取 prompt 版本：basic=只列枚举（历史口径）；"
                         "rubric=附五类判别口径，用于区分模型分类能力")
    args = ap.parse_args(argv)
    tasks = tuple(t.strip() for t in args.tasks.split(",") if t.strip())
    think = {"auto": None, "off": False, "on": True}[args.think]
    res = run(args.model, args.n, args.seed, tasks, think=think, t2_prompt=args.t2_prompt)
    print(json.dumps(res["summary"], ensure_ascii=False, indent=1))
    print("detail:", res["out"])
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
