# -*- coding: utf-8 -*-
"""空答案批量补答（迁移 019 配套）：本地模型逐题作答，写回 `questions.a_text` 并留痕。

口径（docs/49）：
- 目标 = `ANSWER_BLANK_SQL`（空白含 `\n`/`\t`）且 `answer_source=''`，默认排除 `toc_noise`（目录伪题）
  与**题干碎片**（`quality_rules.fragment_q_reason`，见 pick_targets 文档）；
- 模型输出 `NO_ANSWER` → 不写正文，记 `answer_source='llm_refused'`，下轮不再重试；
- 答案写回带 `answer_source='llm_unverified'`、`answer_model`、`answered_at`，人工复核后
  `--accept <qid,...|文件>` 转 `llm`；可用一条 SQL 全量回滚；
- 可断点续跑：已 `answer_source != ''` 的题自动跳过。

写库口径（评审 P1-2，2026-11-25）：
- 不写库的预览以只读连接打开，且默认最多调 20 条模型（`--limit 0` 才全量预览）；
- 写库持 kb 写锁覆盖目标选择、模型调用与写回，事务仍按 50 条一批即开即提交；
- 写回带状态守卫：只有"此刻仍为空答案"的行才更新，选题之后被别的工具（如 qsalvage 拆分）
  填上原文答案的题不会被模型答案覆盖。

费用口径（第六轮审查 R6-9/22/47）：
- 在线端点 `--apply` 必须配 `--budget`（元），否则拒跑；价格缺失/为 0 同样拒跑
  （估不了费=封不了顶）；local 端点默认免费可不限；
- 按 usage 累计 `est_cost_yuan`，超预算取消排队请求并停发；
- `finish_reason=length` 的截断答案按 llm_error 处理，不写终态、下轮可重试。

    python -m mianjing_kb.answer_backfill --stats
    python -m mianjing_kb.answer_backfill --limit 300 --concurrency 4 --apply
    python -m mianjing_kb.answer_backfill --apply --budget 2            # 在线端点必带
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import llm_client  # noqa: E402
from mianjing_kb.answer_state import REJECTED as REJECTED_STATE  # noqa: E402
from mianjing_kb.kb import config, db, wlock  # noqa: E402
from mianjing_kb.kb.db import ANSWER_BLANK_SQL  # noqa: E402
from mianjing_kb.quality_rules import fragment_q_reason  # noqa: E402

SYSTEM = (
    "你是 Java/后端面试题答题助手。只输出答案正文，不要复述题目、不要加编号、不要客套。"
    "基于通用知识作答，控制在 150 字以内；若题目信息不足以确定要问什么、或明显不是一道题，"
    "只输出一行：NO_ANSWER"
)
MIN_Q_CHARS = 6
REFUSED = "llm_refused"
# 写入口径（2026-12-15）：模型答案默认记 `llm_unverified`（未经人工复核），
# `--accept` 人工看过再转 `llm`。抽查证实模型会给出形态完全正常但事实错误的答案
# （qid 216189 把去哪儿上市时间编成 2009-08-27），"模型写的"和"人看过"必须是两个状态。
UNVERIFIED = "llm_unverified"
VERIFIED = "llm"
ANSWERED_SOURCES = (UNVERIFIED, VERIFIED)
DRY_RUN_LIMIT = 20      # 不写库的预览默认上限：旧实现对全部目标调一遍模型再把结果丢掉
WRITE_BATCH = 50
# 状态守卫：选题与写回之间可能隔很久（等模型），期间答案可能已被别的工具补上。
_UPDATE_GUARDED = (
    "UPDATE questions SET a_text=?, answer_source=?, answer_model=?, answered_at=?, "
    "answer_state=CASE WHEN ? <> '' THEN 'ok' ELSE answer_state END "
    f"WHERE qid=? AND q_text=? AND {ANSWER_BLANK_SQL} "
    "AND COALESCE(answer_source,'') IN ('', 'llm_error') "
    # 选题到写回之间可能有人把这题判成 rejected（或识别为目录噪声）：人工结论优先
    "AND COALESCE(answer_state,'') NOT IN ('rejected', 'toc_noise')"
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


_ms_lock = threading.Lock()
_last_ms = datetime.min


def _now_ms() -> str:
    """驳回日志的时间戳：到毫秒，且进程内严格递增。

    `q_reject_log` 主键是 (qid, created_at)：秒级会让同一秒的两次判定互相覆盖；
    纯毫秒在快机器上同一题连续两次驳回会落在同一毫秒 → UNIQUE 冲突（测试里随机失败）。
    同一毫秒内再取时顺延 1ms，格式不变。
    """
    global _last_ms
    with _ms_lock:
        now = datetime.now()
        now = now.replace(microsecond=now.microsecond // 1000 * 1000)
        if now <= _last_ms:
            now = _last_ms + timedelta(milliseconds=1)
        _last_ms = now
        return now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]


def pick_targets(conn, limit: int = 0, states: tuple[str, ...] | None = None,
                 skip_fragment: bool = True) -> list[tuple]:
    """待补答：空答案、未留痕（或历史遗留的 llm_error）、非目录伪题。

    `skip_fragment=True`（默认）先剔掉题干碎片：XML 标签残片、"的教育和生长环境）?"、
    "…因为 "这种从中间切开的半句。这类题补出来的答案没有检索意义——实测模型有时
    正确拒答、有时硬答，没有稳定判据，所以选题阶段就挡掉（`quality_rules.fragment_q_reason`）。
    给定 limit 时实际返回可能少于 limit（碎片被跳过），下一次调用会继续往后选。
    """
    if int(limit) < 0:
        raise ValueError("limit 必须大于等于 0（0 表示不限制）")
    states = states or ("missing", "boundary_gap", "no_answer_source", "ok")
    marks = ",".join("?" * len(states))
    sql = ("SELECT qid, q_text FROM questions "
           f"WHERE {ANSWER_BLANK_SQL} "
           f"AND (COALESCE(answer_source,'')='' OR COALESCE(answer_source,'')='llm_error') "
           f"AND COALESCE(answer_state,'') IN ({marks}) "
           "ORDER BY answer_state, qid")
    params = list(states)
    if limit and not skip_fragment:
        sql += " LIMIT ?"
        params.append(int(limit))
    elif limit:
        # 多取一截，供碎片过滤后仍能凑到 limit（池子远大于 limit 时不会把全表拉进来）
        sql += " LIMIT ?"
        params.append(max(int(limit) * 4, int(limit) + 200))
    rows = conn.execute(sql, params).fetchall()
    if not skip_fragment:
        return rows
    kept = [r for r in rows if fragment_q_reason(r["q_text"]) is None]
    return kept[:limit] if limit else kept


def accept(conn, qids: list[int | str], *, confirmer: str = "") -> dict:
    """人工复核通过：`llm_unverified` → `llm`（只动未复核且有正文的行，重复执行无副作用）。

    `ANSWER_BLANK_SQL` 的否定是防"复核一个空壳"：异常的 `llm_unverified` 空行转正后会
    变成 `llm`，而 G10 只对 `llm_unverified` 查"必须有正文"，转正即逃出该硬判据。

    `confirmer` 记谁背的书（迁移 030 的 `answer_confirmer`，对称 028 给金标加的
    `human_confirmer`）：只改来源不留人的话，"复核过"在库内不可审计。空串表示调用方
    没传，此时只写时间戳——把"没有人名但确实有人跑了命令"和"没人复核"区分开。
    """
    done = 0
    with conn:
        for q in qids:
            cur = conn.execute(
                "UPDATE questions SET answer_source=?, answer_confirmed_at=?, "
                f"answer_confirmer=? WHERE qid=? AND answer_source=? AND NOT {ANSWER_BLANK_SQL}",
                (VERIFIED, _now_ms(), confirmer or None, q, UNVERIFIED))
            done += max(0, cur.rowcount)
    return {"requested": len(qids), "accepted": done,
            "not_unverified": len(qids) - done}


REJECT_MAX_RATIO = 0.01
REJECT_MAX_MIN = 20


def reject_cap(conn) -> int:
    """单次 --reject 的增量上限：max(20, 活跃题量的 1%)（2026-12-16 复核 #7）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    where = (" WHERE COALESCE(record_status,'active')<>'retired'"
             if "record_status" in cols else "")
    total = conn.execute(f"SELECT COUNT(*) FROM questions{where}").fetchone()[0] or 0
    return max(REJECT_MAX_MIN, math.ceil(total * REJECT_MAX_RATIO))


def reject(conn, items: dict[int, str], *, source: str = "manual", allow_source_answer: bool = False) -> dict:
    """回滚一条补答并记下"为什么不补"：清正文、标 `rejected`、写 `q_reject_log`。

    守卫：默认只动"LLM 写的"或"本来就空"的行，绝不碰有原文答案的题；
    `allow_source_answer=True` 是显式的人工清理通道，用于驳回缺标签池中
    本就非问题（答案小标题/答案句/碎片）的原文题，须单独传 --allow-source-answer。
    背书字段 `answer_confirmed_at`/`answer_confirmer` 故意不清：它们是"最近一次
    人工确认"的历史记录，答案是否有效由 `answer_state` 表达（驳回后为 rejected）；
    清掉会让"谁在何时放行过"不可追溯（2026-12-16 调整，原为清空）。
    留痕是重点——`rejected` 状态本身不解释原因，理由只存这里（迁移 029）。
    """
    rolled = 0
    logged = 0
    has_record = "record_status" in {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    # retired（源文档已退役）优先于 excluded：驳回不能把 retired 降级（与 answer_state.apply_state 同口径）。
    rec_sql = (", record_status=CASE WHEN COALESCE(record_status,'active')='retired' "
               "THEN 'retired' ELSE 'excluded' END") if has_record else ""
    with conn:
        for qid, reason in items.items():
            qrow = conn.execute(
                "SELECT q_key, q_text FROM questions WHERE qid=?", (qid,)).fetchone()
            if qrow is None:
                continue                        # qid 不存在：不写孤儿日志
            if allow_source_answer:
                rolled += conn.execute(
                    "UPDATE questions SET a_text='', answer_source='', answer_model=NULL, "
                    "answered_at=NULL, answer_state=?" + rec_sql + " WHERE qid=?",
                    (REJECTED_STATE, qid)).rowcount
            else:
                rolled += conn.execute(
                    "UPDATE questions SET a_text='', answer_source='', answer_model=NULL, "
                    "answered_at=NULL, answer_state=?" + rec_sql + " WHERE qid=? "
                    # 判空必须走 ANSWER_BLANK_SQL：`a_text='\r'` 这类只含空白字符的行
                    # 用 `COALESCE(a_text,'')=''` 会判成"有答案"，于是要点句被守卫挡下、
                    # 状态改不成 rejected（2026-12-15 实测 9 条）。
                    "AND (COALESCE(answer_source,'') IN (?, ?) OR " + ANSWER_BLANK_SQL + ")",
                    (REJECTED_STATE, qid, UNVERIFIED, VERIFIED)).rowcount
            conn.execute(
                # append-only：同一题可以被驳回多次（先驳回、后来放宽再驳回），每次理由都要留下。
                # 主键 (qid, created_at) 配毫秒时间戳，重复执行不会互相覆盖。
                "INSERT INTO q_reject_log (qid, q_key, q_text, reason, source, created_at) "
                "VALUES (?,?,?,?,?,?)", (qid, qrow[0], qrow[1], reason, source, _now_ms()))
            logged += 1
    return {"rejected": rolled, "logged": logged}


def preview_source_answer_reject(conn, items: dict[int, str], *, sample_limit: int = 10) -> dict:
    """`--allow-source-answer` 的默认预览：只读统计将被清理的题，不写库。"""
    existing = 0
    source_answer = 0
    sample = []
    for qid in items:
        row = conn.execute(
            "SELECT q_text, a_text, answer_source, answer_state FROM questions WHERE qid=?",
            (qid,)).fetchone()
        if row is None:
            continue
        existing += 1
        src = (row["answer_source"] or "")
        has_source_answer = src not in (UNVERIFIED, VERIFIED) and bool((row["a_text"] or "").strip())
        if has_source_answer:
            source_answer += 1
        if len(sample) < sample_limit:
            sample.append({
                "qid": qid,
                "q_text": (row["q_text"] or "")[:80],
                "answer_state": row["answer_state"],
                "answer_source": src,
                "source_answer": has_source_answer,
            })
    return {"apply": False, "requested": len(items), "existing": existing,
            "source_answer": source_answer, "sample": sample,
            "hint": "预览未写库；确认后加 --apply 执行"}


def pick_by_qids(conn, qids: list[int], skip_fragment: bool = True) -> tuple[list[tuple], dict]:
    """按 qid 显式点名，绕过 `MIN_Q_CHARS`（`自我介绍`/`手写快排` 这类 4–5 字题干）。

    自动选题按长度截断是为了挡碎片，但"短"本身不是坏事：`自我介绍` 补一段开场模板
    对 HR 题（G10 里空答案率最高的一层）是有用的。长度判据挡不住"答案小标题"
    （`受众分析`/`痛点剖析`），那类只能人工 `--reject`——结构判据分不开它与
    `项目介绍`，所以这里只提供点名通道，不做自动放宽。

    返回 (可补的 (qid, q_text), 被挡的 {"why": qid})。
    """
    out: list[tuple] = []
    skipped: dict[str, list[int]] = {}
    for q in dict.fromkeys(int(x) for x in qids):
        row = conn.execute(
            "SELECT qid, q_text FROM questions WHERE qid=? "
            f"AND {ANSWER_BLANK_SQL} "
            "AND (COALESCE(answer_source,'')='' OR COALESCE(answer_source,'')='llm_error') "
            "AND COALESCE(answer_state,'') NOT IN ('rejected', 'toc_noise')", (q,)).fetchone()
        if row is None:
            skipped.setdefault("not_empty_or_settled", []).append(q)
            continue
        why = fragment_q_reason(row["q_text"]) if skip_fragment else None
        if why:
            skipped.setdefault(why, []).append(q)
            continue
        if not (row["q_text"] or "").strip():
            skipped.setdefault("empty", []).append(q)
            continue
        out.append((row["qid"], row["q_text"]))
    return out, skipped


def stats(conn) -> dict:
    rows = conn.execute(
        "SELECT COALESCE(answer_source,'') AS src, COUNT(*) FROM questions "
        f"WHERE {ANSWER_BLANK_SQL} GROUP BY src").fetchall()
    by = {k or "(原文空)": v for k, v in rows}
    left = conn.execute(
        f"SELECT COUNT(*) FROM questions WHERE {ANSWER_BLANK_SQL} "
        "AND (COALESCE(answer_source,'')='' OR COALESCE(answer_source,'')='llm_error') "
        "AND COALESCE(answer_state,'') "
        "IN ('boundary_gap','no_answer_source','ok','missing')").fetchone()[0]
    pool = pick_targets(conn, 0, skip_fragment=False)
    frag = [r for r in pool if fragment_q_reason(r["q_text"])]
    try:
        whole = dict(conn.execute(
            "SELECT COALESCE(NULLIF(answer_source,''),'(源文档)') AS src, COUNT(*) "
            "FROM questions GROUP BY 1 ORDER BY 2 DESC").fetchall())
    except sqlite3.OperationalError:      # 旧库没有 answer_source 列：只报空答案分布
        whole = {}
    return {"empty_by_source": by, "todo": left,
            "todo_skipped_fragment": len(frag),
            "todo_after_fragment": len(pool) - len(frag),
            "fragment_samples": [{"qid": r["qid"], "why": fragment_q_reason(r["q_text"])}
                                 for r in frag[:10]],
            "by_source": whole}


# 模型没用哨兵、改用自然语言说"我答不了"的情况（2026-12-15 实跑命中 218010）：
# "该文本并非一道完整的面试题……因此无法作答。"整段被当答案写库。
# 只在文本开头 60 字内找拒答措辞，避免长答案里偶尔提到"信息不足"被误杀。
_REFUSAL_HEAD = re.compile(
    r"(无法回答|无法作答|不能回答|无法给出答案|并非一道|不是一道|"
    r"该文本(?:并非|不是)|未提出具体问题|信息不足[，,]\s*无法|缺(?:少|乏)(?:足够)?的?上下文|"
    r"描述(?:模糊|不清)|表述不完整|未指明具体|无法确定(?:需要|要)回答|请补充(?:详细)?(?:信息|背景))")
# 正文任意位置命中即判拒答的**强**措辞：这些短语的主语只能是"这次回答"，正常答案里
# 不会出现。刻意不含 `请补充`/`信息不足`——正常答案末尾常写"若信息不足请补充"，
# 那是给用户的建议，不是拒答（实测 60 字窗口外的误杀就出在这里）。
_REFUSAL_STRONG = re.compile(
    r"(无法作答|无法给出答案|无法回答这个问题|并非一道完整的?面试题|"
    r"不是一道完整的?面试题|该文本并非|未提出具体问题|无法据此作答)")


def _looks_like_refusal(text: str) -> bool:
    t = text or ""
    return bool(_REFUSAL_HEAD.search(t[:60]) or _REFUSAL_STRONG.search(t))


def _ask(cfg, q_text: str) -> tuple[str, str, dict, str]:
    """返回 (答案文本, source, usage, err)；拒答/截断/失败都给空文本 + 对应 source。

    finish_reason 命中 `llm_client.TRUNCATED_FINISH`（length / max_tokens /
    max_output_tokens）的半截答案按不可信处理（R6-22）：llm_error 不落库、
    不写终态标记，下一轮仍可重试。max_tokens 抬到 400：默认 128 token 装不下
    SYSTEM 要求的 150 字中文答案，会把正常回答截成"可信外观"的残句。
    """
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    try:
        r = llm_client.chat(cfg, SYSTEM, q_text, max_tokens=400)
        usage = {"prompt_tokens": int(r.get("prompt_tokens") or 0),
                 "completion_tokens": int(r.get("completion_tokens") or 0)}
        text = (r.get("text") or "").strip()
    except Exception as ex:  # noqa: BLE001 —— 单条失败不拖垮整批
        return "", "llm_error", usage, llm_client.scrub_secret(
            f"{type(ex).__name__}: {ex}", cfg)[:160]
    if not text:
        return "", "llm_error", usage, "empty_text"
    if llm_client.is_truncated(r):
        return "", "llm_error", usage, f"truncated(finish_reason={r.get('finish_reason')})"
    if text.upper().startswith("NO_ANSWER"):
        return "", REFUSED, usage, ""
    # 哨兵出现在句中/句尾（"信息不足……仅输出一行：NO_ANSWER"）时，旧实现只判 startswith，
    # 于是整段"我没法回答"的说明被当成答案写进库——实测命中 qid 218010。
    # 只要正文里出现这个哨兵，语义就是"拒答"，按拒答处理，别让垃圾进库。
    if "NO_ANSWER" in text.upper():
        return "", REFUSED, usage, ""
    if _looks_like_refusal(text):
        return "", REFUSED, usage, "refusal_text"
    return text, UNVERIFIED, usage, ""


def run(conn, qids: list[tuple], *, concurrency: int = 2, dry_run: bool = False,
        out_dir: Path | None = None, lock=None, lock_held: bool = False,
        budget: float = 0.0, min_q_chars: int = MIN_Q_CHARS) -> dict:
    """lock 是写锁上下文工厂；lock_held 表示调用方已持锁，不能重复获取。

    budget>0 且 provider 配了单价时：按 usage 累计费用，超限后取消排队中的请求、
    不再提交新请求（R6-9）。提交是"补一个、收一个"，不是先全量铺开——一次性
    submit 会让 cancel 永远来不及。
    """
    cfg = llm_client.resolve_config()
    # P1：预览（dry-run）同样会真实调用模型，远程端点下也必须先过价格/预算守卫。
    llm_client.require_remote_budget(cfg, budget, tool="answer_backfill 补答")
    price = cfg.get("price") or (0.0, 0.0)
    # min_q_chars=0 供 `--qids` 点名用：人已经点了名，长度判据不该再挡一次
    todo = [(q, t) for q, t in qids if len((t or "").strip()) >= min_q_chars]
    skipped_short = len(qids) - len(todo)
    stats_out = {"todo": len(qids), "skipped_short": skipped_short, "answered": 0,
                 "refused": 0, "error": 0, "written": 0, "guard_skipped": 0,
                 "prompt_tokens": 0, "completion_tokens": 0, "est_cost_yuan": 0.0,
                 "budget_stopped": 0,
                 "elapsed_sec": 0, "model": cfg.get("model")}

    def cost_now() -> float:
        return (stats_out["prompt_tokens"] * price[0]
                + stats_out["completion_tokens"] * price[1]) / 1e6

    t0 = time.time()
    log = []
    pending: list[tuple] = []

    def flush() -> None:
        if dry_run or not pending:
            return
        ctx = nullcontext() if lock_held else (lock() if lock else nullcontext())
        with ctx, conn:
            for text, src, model, answered_at, q, q_text, entry in pending:
                cur = conn.execute(
                    _UPDATE_GUARDED, (text, src, model, answered_at, text, q, q_text))
                if cur.rowcount == 1:
                    stats_out["written"] += 1
                    if src in ANSWERED_SOURCES:
                        stats_out["answered"] += 1
                    else:
                        stats_out["refused"] += 1
                else:
                    stats_out["guard_skipped"] += 1
                    stats_out["error"] += 1
                    entry["source"] = "stale_target"
                    entry["write_status"] = "stale_target"
        pending.clear()

    workers = max(1, concurrency)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        it = iter(todo)
        futures_q: deque = deque()
        stopped = False

        def handle(q, q_text, fut) -> None:
            text, src, usage, err = fut.result()
            stats_out["prompt_tokens"] += usage["prompt_tokens"]
            stats_out["completion_tokens"] += usage["completion_tokens"]
            entry = {"qid": q, "source": src, "chars": len(text)}
            if err:
                entry["err"] = err
            log.append(entry)
            if src in (REFUSED, *ANSWERED_SOURCES):
                if dry_run:
                    if src in ANSWERED_SOURCES:
                        stats_out["answered"] += 1
                    else:
                        stats_out["refused"] += 1
                else:
                    pending.append((text, src, cfg.get("model"), _now(), q, q_text, entry))
                    if len(pending) >= WRITE_BATCH:
                        flush()
            else:
                stats_out["error"] += 1

        done = 0
        while True:
            while not stopped and len(futures_q) < workers:
                nxt = next(it, None)
                if nxt is None:
                    break
                futures_q.append((nxt[0], nxt[1], pool.submit(_ask, cfg, nxt[1])))
            if not futures_q:
                break
            q, q_text, fut = futures_q.popleft()
            handle(q, q_text, fut)
            done += 1
            if budget and price != (0.0, 0.0) and cost_now() > budget and not stopped:
                stopped = True
                rest, futures_q = list(futures_q), deque()
                for q2, t2, f2 in rest:
                    if f2.cancel():
                        stats_out["budget_stopped"] += 1
                    else:            # 已开跑：照常收口记账，不能假装没发生
                        handle(q2, t2, f2)
                stats_out["budget_stopped"] += sum(1 for _ in it)
            if done % 200 == 0:
                print(json.dumps({"done": done, "of": len(todo), **{k: stats_out[k] for k in
                                  ("answered", "refused", "error")}}, ensure_ascii=False))
    flush()
    stats_out["est_cost_yuan"] = round(cost_now(), 4)
    stats_out["elapsed_sec"] = round(time.time() - t0, 1)
    stats_out["per_q_sec"] = round(stats_out["elapsed_sec"] / max(1, len(todo)), 2)
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        # 追加写：断点续跑的多次记录不能互相覆盖（code review P2-8）
        with open(out_dir / "backfill-log.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            for r in log:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return stats_out


def _parse_qids(spec: str) -> list[int]:
    """`--accept` 的参数：逗号分隔 qid，或文件路径（从文本里提取所有整数，兼容 review CSV）。"""
    text = spec
    try:
        p = Path(spec)
        if p.is_file():
            text = p.read_text(encoding="utf-8")
    except OSError:                        # 含 `:` 等非法路径字符的纯参数，按字面解析
        text = spec
    seen: list[int] = []
    for tok in re.findall(r"\d{1,8}", text):
        q = int(tok)
        if q and q not in seen:
            seen.append(q)
    return seen


def _parse_rejects(spec: str) -> dict[int, str]:
    """`--reject` 的参数：CSV（每行 `qid,理由`），或文件路径。理由允许含逗号（只按首个逗号切）。"""
    text = spec
    try:
        p = Path(spec)
        if p.is_file():
            text = p.read_text(encoding="utf-8")
    except OSError:
        text = spec
    out: dict[int, str] = {}
    for line in text.splitlines():
        line = line.strip().strip("'\"")
        if not line or not line[0].isdigit() or "," not in line:
            continue
        qid_part, reason = line.split(",", 1)
        if qid_part.strip().isdigit():
            out[int(qid_part.strip())] = reason.strip().strip("'\"") or "manual"
    return out


def _default_confirmer() -> str:
    """没传 `--confirmer` 时的兜底：git 用户名，再不行记 `unattributed`。

    故意不编造人名：`unattributed` 至少说明"确实有人跑了命令但没留名"，
    与"没人复核（`answer_confirmed_at` 为空）"是两件事。
    """
    try:
        out = subprocess.run(["git", "config", "user.name"], capture_output=True,
                             text=True, timeout=5)
        name = (out.stdout or "").strip()
        if name:
            return name
    except (OSError, subprocess.SubprocessError):
        pass
    return "unattributed"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="空答案批量补答（本地模型，留痕可回滚）")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--limit", type=int, default=None,
                    help="最多补 N 条（0=全部）。不写库的预览默认只跑 %d 条，全量预览请显式 --limit 0"
                         % DRY_RUN_LIMIT)
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--apply", action="store_true", help="写库（默认只跑不写）")
    ap.add_argument("--stats", action="store_true", help="只看还剩多少、分布如何")
    ap.add_argument("--state", action="append", default=None,
                    help="只补这些 answer_state（默认 boundary_gap/no_answer_source/ok）")
    ap.add_argument("--out", default="", help="日志目录（默认 <build>/answer-backfill）")
    ap.add_argument("--budget", type=float, default=0.0,
                    help="写库补答的人民币费用上限（0=不限，仅 local 端点适用）；"
                         "超限取消排队请求并停发")
    ap.add_argument("--keep-fragment", action="store_true",
                    help="不跳过题干碎片（默认跳过 XML 标签残片、断句半句等）")
    ap.add_argument("--accept", default="",
                    help="人工复核通过：把 llm_unverified 转 llm。传逗号分隔 qid 或文件路径"
                         "（文件里提取所有整数，兼容 review CSV）")
    ap.add_argument("--confirmer", default="",
                    help="配合 --accept：记谁背的书（写入 answer_confirmer，迁移 030）。"
                         "默认取 git config user.name")
    ap.add_argument("--qids", default="",
                    help="显式点名补这些题（逗号分隔 qid 或文件路径），绕过 MIN_Q_CHARS；"
                         "仍走碎片过滤与写库守卫。用于 `自我介绍` 这类短题干")
    ap.add_argument("--reject", default="",
                    help="人工判定不补答：清正文、标 rejected、写 q_reject_log。"
                         "传 CSV（每行 `qid,理由`），或文件路径")
    ap.add_argument("--source", default="manual",
                    help="配合 --reject：写进 q_reject_log.source 的批次标记（默认 manual）")
    ap.add_argument("--allow-source-answer", action="store_true",
                    help="配合 --reject：显式允许清理带原文答案的非问题（如答案小标题/答案句/碎片），"
                         "默认守卫绝不碰原文答案；不配 --apply 时只预览")
    ap.add_argument("--allow-mass-reject", action="store_true",
                    help="配合 --reject：放行超过单次增量上限（默认 max(20, 活跃题量 1%%)）的批量驳回")
    args = ap.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        # SQL 的 LIMIT -1 等于不限制：--limit -1 会把"预览"变成全量调用（ISSUE-07 同类）
        ap.error("--limit 必须大于等于 0（0 表示不限制）")
    if not math.isfinite(args.budget) or args.budget < 0:
        ap.error("--budget 必须是有限的非负数（0 表示不限制）")
    apply = bool(args.apply)
    limit = args.limit if args.limit is not None else (0 if apply else DRY_RUN_LIMIT)
    path = Path(args.db)
    want_accept = bool(args.accept.strip())
    want_reject = bool(args.reject.strip())
    want_qids = bool(args.qids.strip())
    if want_accept and want_reject:
        # 两个分支各自 return，同时给会静默丢掉后者——人以为驳回了，库里其实还留着答案
        ap.error("--accept 与 --reject 不能同时使用，请分两次执行")
    if want_qids and (want_accept or want_reject):
        ap.error("--qids 是补答选题通道，不能与 --accept / --reject 同时使用")
    if args.allow_source_answer and not want_reject:
        ap.error("--allow-source-answer 只对 --reject 生效")
    if args.source.strip() != "manual" and not want_reject:
        # --source 只写进 q_reject_log；配 --accept 用会被静默忽略，明确报错
        ap.error("--source 只对 --reject 生效")
    if args.stats and (want_accept or want_reject or want_qids):
        ap.error("--stats 不写库，不能与 --accept / --reject / --qids 同时使用")
    # --allow-source-answer 会清空原文答案且不可逆：默认只走只读预览，必须显式 --apply 才写库。
    source_reject_preview = bool(args.allow_source_answer and not apply)
    write = bool((apply and not args.stats) or want_accept
                 or (want_reject and not source_reject_preview))
    if write and not (want_accept or want_reject):
        cfg = llm_client.resolve_config()
        # R6-47 + P1：远程端点价格/预算守卫统一到 llm_client.require_remote_budget，
        # 避免各入口口径分叉（零价、缺价、NaN 价格都会让费用累计失真、封顶失效）。
        llm_client.require_remote_budget(cfg, args.budget, tool="answer_backfill 写库补答")
    lock = (lambda: wlock.write_lock("kb", tool="answer_backfill", build_dir=path.parent,
                                     wait_sec=30.0, target=path)) if write else None
    try:
        with (lock() if lock else nullcontext()):
            conn = db.connect(path, create=False, readonly=not write)
            try:
                if write:
                    db.migrate(conn)
                if args.stats:
                    print(json.dumps(stats(conn), ensure_ascii=False))
                    return 0
                if want_accept:
                    qids = _parse_qids(args.accept)
                    if not qids:
                        ap.error("--accept 里没解析到 qid")
                    confirmer = args.confirmer.strip() or _default_confirmer()
                    print(json.dumps({**accept(conn, qids, confirmer=confirmer),
                                      "confirmer": confirmer}, ensure_ascii=False))
                    return 0
                if want_reject:
                    items = _parse_rejects(args.reject)
                    if not items:
                        ap.error("--reject 里没解析到 `qid,理由` 行")
                    if source_reject_preview:
                        print(json.dumps(preview_source_answer_reject(conn, items),
                                         ensure_ascii=False))
                        return 0
                    cap = reject_cap(conn)
                    if len(items) > cap and not args.allow_mass_reject:
                        print(json.dumps({
                            "verdict": "ABORT",
                            "why": f"单次驳回 {len(items)} 条超过上限 {cap}（max(20, 活跃题量 1%)）；"
                                   "确认要批量驳回请加 --allow-mass-reject",
                            "requested": len(items), "cap": cap,
                        }, ensure_ascii=False))
                        return 2
                    print(json.dumps(reject(conn, items, source=args.source.strip() or "manual",
                                         allow_source_answer=args.allow_source_answer),
                                     ensure_ascii=False))
                    return 0
                if want_qids:
                    picked, blocked = pick_by_qids(conn, _parse_qids(args.qids),
                                                   skip_fragment=not args.keep_fragment)
                    print(json.dumps({"picked": len(picked), "blocked": blocked,
                                      "apply": apply, "by_qids": True}, ensure_ascii=False))
                    if not picked:
                        return 0
                    targets = picked
                else:
                    targets = pick_targets(conn, limit, tuple(args.state) if args.state else None,
                                           skip_fragment=not args.keep_fragment)
                    print(json.dumps({"picked": len(targets), "limit": limit, "apply": apply,
                                      "skip_fragment": not args.keep_fragment},
                                     ensure_ascii=False))
                    if not targets:
                        return 0
                out = Path(args.out or (path.parent / "answer-backfill"))
                res = run(conn, targets, concurrency=args.concurrency, dry_run=not write,
                          out_dir=out, lock=lock, lock_held=write, budget=args.budget,
                          min_q_chars=0 if want_qids else MIN_Q_CHARS)
                print(json.dumps(res, ensure_ascii=False))
                return 0
            finally:
                conn.close()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex),
                          "note": "另有工具在写这个库；answer_backfill 未执行，稍后重试"},
                         ensure_ascii=False))
        return 2


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
