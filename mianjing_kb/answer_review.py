# -*- coding: utf-8 -*-
"""人工复核补答答案：把"事实点筛 + 概念题抽样"这套手法固化成工具。

背景（`docs/70` §12.3）：262 条 `llm_unverified` 是逐条读不完的，上一轮的做法是先用正则
筛出**含可核验事实点**的答案（年份/百分比/倍数/默认/唯一/不支持/版本号），逐条对照官方
文档核；再从无事实点的概念题里随机抽一批看表述有没有硬伤。实测 44 条命中里包住了 13 条
驳回中的 11 条——约 1/4 的阅读量覆盖 85% 的风险。

那个流程当时代价是"手写脚本 + 手动对齐 CSV"，所以这里固化成两段：

1. `--out review.csv`：出待核清单，`verdict`/`reason` 两列留空给人工填
   （`ok` = 通过，`bad` = 驳回，留空 = 还没看）。
2. `--apply review.csv --confirmer <确认人>`：按填好的判定分流——`bad` 走 `answer_backfill.reject`
   （清正文 + 标 rejected + 写理由），`ok` 走 `accept`（转 `llm` + 记复核人）。
   **留空的行一律不动**：没判定不等于通过，自动转正会把"没看"伪装成"看过且认可"。
   2026-12-22 起 `--confirmer` 必须显式且可归因（`kb/attribution.require_confirmer`，
   不再回落 git 用户名），缺参/占位值 CLI 直接报错退出 2。
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
from pathlib import Path

from mianjing_kb import answer_backfill as ab
from mianjing_kb.kb import config, db, wlock
from mianjing_kb.kb.db import ANSWER_BLANK_SQL

# 可核验的事实点：这些说法对错是二元的，值得花时间逐条核。
# 上一轮实测 262 条命中 44 条（17%），驳回的 13 条里 11 条落在其中。
_FACT_PATTERNS = (
    ("year", re.compile(r"(?:19|20)\d{2}\s*年?")),
    ("percent", re.compile(r"\d+(?:\.\d+)?\s*%|百分之[一二三四五六七八九十百\d]+")),
    ("multiple", re.compile(r"\d+(?:\.\d+)?\s*倍")),
    # 版本号用 `(?<![\d.])` 而不是 `\b`：汉字在 Python re 里算 `\w`，"版本为5.3" 里
    # `5` 前面没有 `\b` 边界，首版因此漏掉了这类写法（实测 old=False / new=True）。
    ("version", re.compile(r"(?<![\d.])\d+\.\d+(?:\.\d+)?")),
    ("default", re.compile(r"默认(?:是|为|使用|采用)?")),
    # `不小于/不低于/不大于` 这类界限表述是实测补上的：
    # `链表长度达到 8 且容量不小于 64 才树化` 首版没命中（原正则只有"至少/最多"），
    # 于是这条最该核的答案被归到抽样池里了。
    ("extreme", re.compile(
        r"最多|最少|最大|最小|上限|下限|不超过|至少|不(?:少|小|大|低|高)于|阈值")),
    ("unique", re.compile(r"唯一|仅有|只有一个")),
    ("support", re.compile(r"不支持|只支持|仅支持|必须(?:是|为)")),
)
_MAX_A_CHARS = 600        # CSV 里答案截断：整段答案动辄上千字，核对时看前 600 字够了
_DEFAULT_SAMPLE = 16
# 人工填判定时最容易带进来的空白：半角/全角空格、Tab、NBSP
_PAD = " \t\u3000\u00a0"


def fact_hits(text: str | None) -> list[str]:
    """返回命中的事实点类型（去重、保持判定顺序）。"""
    t = text or ""
    return [name for name, pat in _FACT_PATTERNS if pat.search(t)]


def collect(conn, *, states: tuple[str, ...] = ("llm_unverified",),
            sample: int = _DEFAULT_SAMPLE, seed: int = 0,
            limit: int = 0, stats: dict | None = None) -> list[dict]:
    """挑出待核行：先按事实点全取，再按 seed 抽 `sample` 条无事实点的作对照。

    `states` 默认只看 `llm_unverified`——已转正的 `llm` 不再重复复核。
    但**发现问题后要按文档区间回扫**（`docs/70` §13.3 的教训）：上一轮只核未复核池，
    漏掉了同文档里早已转正的同形态题。这里给 `--state llm` 让回扫能复用同一套工序。
    """
    marks = ",".join("?" * len(states))
    rows = conn.execute(
        "SELECT qid, doc_hash, seq, q_text, a_text FROM questions "
        f"WHERE COALESCE(answer_source,'') IN ({marks}) "
        f"AND NOT {ANSWER_BLANK_SQL} "
        "ORDER BY doc_hash, seq", tuple(states)).fetchall()
    facts, others = [], []
    for r in rows:
        item = {"qid": r["qid"], "doc_hash": r["doc_hash"], "seq": r["seq"],
                "q_text": (r["q_text"] or "").strip(),
                "a_text": (r["a_text"] or "").strip()[:_MAX_A_CHARS],
                "verdict": "", "reason": ""}
        hits = fact_hits(r["a_text"])
        if hits:
            item["kind"] = "fact"
            item["hit"] = "+".join(hits)
            facts.append(item)
        else:
            item["kind"] = "sample"
            item["hit"] = ""
            others.append(item)
    picked = list(facts)
    if sample > 0 and others:
        rng = random.Random(seed)
        picked += rng.sample(others, min(sample, len(others)))
        picked.sort(key=lambda x: (x["doc_hash"], x["seq"]))
    total = len(picked)
    if limit and total > limit:
        # 截断时**保住抽样**：按 doc_hash 排序后直接切前 N，会把抽样整段砍掉
        # （实测 `--limit 20 --sample 8` 只剩 1 条 sample），等于这趟没抽样。
        samples = [r for r in picked if r["kind"] == "sample"][:limit]
        budget = max(0, limit - len(samples))
        kept_facts = [r for r in picked if r["kind"] == "fact"][:budget]
        picked = sorted(kept_facts + samples, key=lambda x: (x["doc_hash"], x["seq"]))
    if stats is not None:
        stats.update({"total": total, "truncated": len(picked) < total,
                      "dropped": total - len(picked)})
    return picked


def write_csv(rows: list[dict], path: Path) -> int:
    """写待核清单。`utf-8-sig` 为了 Excel 直接双击不乱码。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["qid", "kind", "hit", "q_text", "a_text", "verdict", "reason", "doc_hash", "seq"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows)


def read_verdicts(path: Path) -> tuple[list[int], dict[int, str], int]:
    """读回人工判定：返回 (通过列表, {驳回 qid: 理由}, 未判定条数)。

    判定只认 `ok` / `bad`（大小写、半角/全角空格、NBSP 都容忍）；留空既不算通过也不算驳回。
    """
    ok: list[int] = []
    bad: dict[int, str] = {}
    pending = 0
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            raw = (row.get("qid") or "").strip(_PAD)
            if not raw.isdigit():
                continue
            qid = int(raw)
            # 全角空格真的会进来：从飞书/微信粘一行"　ok"到 Excel，strip() 去不掉 `\u3000`
            verdict = (row.get("verdict") or "").strip(_PAD).strip('"').lower()
            if verdict == "ok":
                ok.append(qid)
            elif verdict == "bad":
                bad[qid] = (row.get("reason") or "").strip(_PAD) or "review:bad"
            else:
                pending += 1
    return ok, bad, pending


def apply(conn, path: Path, *, confirmer: str = "", source: str = "review") -> dict:
    """按 CSV 分流。留空的行不动——没判定 ≠ 通过。

    2026-12-22 第三批：`confirmer` 必须显式给出且可归因（不再回落 git 用户名），
    否则 `ok` 行不会转正——"人工复核通过"必须能指认到人。
    2026-12-22 提交后 review：校验前置到分流之前——否则 CSV 里既有 ok 又有 bad 时，
    `bad` 行会先被驳回写库、再在 `ok` 转正处抛 ValueError（半截写入）。
    """
    confirmer = ab.attribution.require_confirmer(confirmer)
    ok, bad, pending = read_verdicts(path)
    out = {"csv": str(path), "ok": len(ok), "bad": len(bad), "pending": pending}
    if bad:
        out["reject"] = ab.reject(conn, bad, source=source)
    if ok:
        out["accept"] = ab.accept(conn, ok, confirmer=confirmer)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="补答答案人工复核：出待核清单 → 填 verdict → 按判定分流转正/驳回")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--out", default="", help="写出待核 CSV（不写库）")
    ap.add_argument("--apply", default="", help="读回填好 verdict 的 CSV 并落库")
    ap.add_argument("--state", action="append", default=None,
                    help="只核这些 answer_source（默认 llm_unverified；回扫用 llm）")
    ap.add_argument("--sample", type=int, default=_DEFAULT_SAMPLE,
                    help="无事实点的概念题抽多少条（0 = 不抽）")
    ap.add_argument("--seed", type=int, default=None,
                    help="抽样种子；缺省每次随机轮换（输出 seed 便于复现），同种子同结果")
    ap.add_argument("--limit", type=int, default=0, help="清单最多多少行（0 = 不限）")
    ap.add_argument("--confirmer", default="",
                    help="配合 --apply：记谁背的书（必须显式给出且可归因，2026-12-22 起无回落）")
    ap.add_argument("--source", default="review", help="配合 --apply：只作用于被驳回的行，写进 q_reject_log.source")
    args = ap.parse_args(argv)

    if bool(args.out) == bool(args.apply):
        ap.error("--out 与 --apply 二选一：先出清单，人工填完再 --apply 读回")
    if args.sample < 0 or args.limit < 0:
        ap.error("--sample / --limit 必须大于等于 0")

    path = Path(args.db)
    if args.apply:
        review_csv = Path(args.apply)
        if not review_csv.is_file():
            ap.error(f"--apply 指向的清单不存在：{review_csv}")
        try:
            confirmer = ab.attribution.require_confirmer(args.confirmer)
        except ValueError as ex:
            ap.error(str(ex))
        lock = (lambda: wlock.write_lock("kb", tool="answer_review", build_dir=path.parent,
                                         wait_sec=30.0, target=path))
        try:
            with lock():
                conn = db.connect(path, create=False)
                try:
                    db.migrate(conn)
                    res = apply(conn, review_csv, confirmer=confirmer, source=args.source)
                finally:
                    conn.close()
        except wlock.LockHeld as ex:
            print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False))
            return 2
        print(json.dumps(res, ensure_ascii=False))
        return 0

    conn = db.connect(path, create=False, readonly=True)
    stats: dict = {}
    used_seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1 << 30)
    try:
        states = tuple(args.state) if args.state else ("llm_unverified",)
        rows = collect(conn, states=states, sample=args.sample, seed=used_seed,
                       limit=args.limit, stats=stats)
    finally:
        conn.close()
    out = Path(args.out)
    write_csv(rows, out)
    print(json.dumps({"csv": str(out), "rows": len(rows),
                      "fact": sum(1 for r in rows if r["kind"] == "fact"),
                      "sample": sum(1 for r in rows if r["kind"] == "sample"),
                      "seed": used_seed,
                      "candidates": stats.get("total"),
                      "truncated": stats.get("truncated", False),
                      "states": list(states),
                      "note": "填 verdict 列：ok=通过 / bad=驳回（reason 写理由）/ 留空=未判定，"
                              "留空的行 --apply 时不动"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys

    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main(sys.argv[1:]))
