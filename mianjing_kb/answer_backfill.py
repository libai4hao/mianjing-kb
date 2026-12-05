# -*- coding: utf-8 -*-
"""空答案批量补答（迁移 019 配套）：本地模型逐题作答，写回 `questions.a_text` 并留痕。

口径（docs/49）：
- 目标 = `TRIM(a_text)=''` 且 `answer_source=''`，默认排除 `toc_noise`（目录伪题）；
- 模型输出 `NO_ANSWER` → 不写正文，记 `answer_source='llm_refused'`，下轮不再重试；
- 写回带 `answer_source='llm'`、`answer_model`、`answered_at`，可用一条 SQL 全量回滚；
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
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb import llm_client  # noqa: E402
from mianjing_kb.kb import config, db, wlock  # noqa: E402

SYSTEM = (
    "你是 Java/后端面试题答题助手。只输出答案正文，不要复述题目、不要加编号、不要客套。"
    "基于通用知识作答，控制在 150 字以内；若题目信息不足以确定要问什么、或明显不是一道题，"
    "只输出一行：NO_ANSWER"
)
MIN_Q_CHARS = 6
REFUSED = "llm_refused"
DRY_RUN_LIMIT = 20      # 不写库的预览默认上限：旧实现对全部目标调一遍模型再把结果丢掉
WRITE_BATCH = 50
# 状态守卫：选题与写回之间可能隔很久（等模型），期间答案可能已被别的工具补上。
_UPDATE_GUARDED = (
    "UPDATE questions SET a_text=?, answer_source=?, answer_model=?, answered_at=? "
    "WHERE qid=? AND q_text=? AND TRIM(COALESCE(a_text,''))='' "
    "AND COALESCE(answer_source,'') IN ('', 'llm_error')"
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def pick_targets(conn, limit: int = 0, states: tuple[str, ...] | None = None) -> list[tuple]:
    """待补答：空答案、未留痕（或历史遗留的 llm_error）、非目录伪题。"""
    if int(limit) < 0:
        raise ValueError("limit 必须大于等于 0（0 表示不限制）")
    states = states or ("boundary_gap", "no_answer_source", "ok")
    marks = ",".join("?" * len(states))
    sql = ("SELECT qid, q_text FROM questions "
           "WHERE TRIM(COALESCE(a_text,''))='' "
           f"AND (COALESCE(answer_source,'')='' OR COALESCE(answer_source,'')='llm_error') "
           f"AND COALESCE(answer_state,'') IN ({marks}) "
           "ORDER BY answer_state, qid")
    params = list(states)
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def stats(conn) -> dict:
    rows = conn.execute(
        "SELECT COALESCE(answer_source,'') AS src, COUNT(*) FROM questions "
        "WHERE TRIM(COALESCE(a_text,''))='' GROUP BY src").fetchall()
    by = {k or "(原文空)": v for k, v in rows}
    left = conn.execute(
        "SELECT COUNT(*) FROM questions WHERE TRIM(COALESCE(a_text,''))='' "
        "AND (COALESCE(answer_source,'')='' OR COALESCE(answer_source,'')='llm_error') "
        "AND COALESCE(answer_state,'') "
        "IN ('boundary_gap','no_answer_source','ok')").fetchone()[0]
    return {"empty_by_source": by, "todo": left}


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
    return text, "llm", usage, ""


def run(conn, qids: list[tuple], *, concurrency: int = 2, dry_run: bool = False,
        out_dir: Path | None = None, lock=None, lock_held: bool = False,
        budget: float = 0.0) -> dict:
    """lock 是写锁上下文工厂；lock_held 表示调用方已持锁，不能重复获取。

    budget>0 且 provider 配了单价时：按 usage 累计费用，超限后取消排队中的请求、
    不再提交新请求（R6-9）。提交是"补一个、收一个"，不是先全量铺开——一次性
    submit 会让 cancel 永远来不及。
    """
    cfg = llm_client.resolve_config()
    price = cfg.get("price") or (0.0, 0.0)
    todo = [(q, t) for q, t in qids if len((t or "").strip()) >= MIN_Q_CHARS]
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
                    _UPDATE_GUARDED, (text, src, model, answered_at, q, q_text))
                if cur.rowcount == 1:
                    stats_out["written"] += 1
                    if src == "llm":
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
            if src in (REFUSED, "llm"):
                if dry_run:
                    if src == "llm":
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
    args = ap.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        # SQL 的 LIMIT -1 等于不限制：--limit -1 会把"预览"变成全量调用（ISSUE-07 同类）
        ap.error("--limit 必须大于等于 0（0 表示不限制）")
    if args.budget < 0:
        ap.error("--budget 必须大于等于 0（0 表示不限制）")
    apply = bool(args.apply)
    limit = args.limit if args.limit is not None else (0 if apply else DRY_RUN_LIMIT)
    path = Path(args.db)
    write = bool(apply and not args.stats)
    if write:
        cfg = llm_client.resolve_config()
        if not cfg.get("local_endpoint"):
            price = cfg.get("price") or (0.0, 0.0)
            if not any(isinstance(p, (int, float)) and p > 0 for p in price):
                # R6-47：价格缺失/全 0 时旧口径要么不要求 --budget（缺键），要么要求了
                # 也封顶不了（run 里 price!=(0,0) 守卫短路）——付费链路裸奔，必须拒跑。
                raise llm_client.ConfigError(
                    "在线端点价格配置缺失或为 0（LLM_PRICE）：无法估算费用，--budget 封顶形同虚设。"
                    "请先配置真实每百万 token 单价，或改用 local 端点")
            if not args.budget:
                raise llm_client.ConfigError(
                    "在线端点写库补答必须设 --budget 上限（元）：全库空答案一次性补完"
                    "按现价可烧数十元。确认外发费用后再跑，如 --budget 2")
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
                targets = pick_targets(conn, limit, tuple(args.state) if args.state else None)
                print(json.dumps({"picked": len(targets), "limit": limit, "apply": apply},
                                 ensure_ascii=False))
                if not targets:
                    return 0
                out = Path(args.out or (path.parent / "answer-backfill"))
                res = run(conn, targets, concurrency=args.concurrency, dry_run=not write,
                          out_dir=out, lock=lock, lock_held=write, budget=args.budget)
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
