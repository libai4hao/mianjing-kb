# -*- coding: utf-8 -*-
"""检索评测：demo 查询集命中率 + Golden Query 分级指标（D-34）。

Golden Query 口径：
- 每条查询用 q_key 标注相关项及相关性等级（grade 0~3，缺省 1）；
- 指标：Recall@5、MRR@10、nDCG@10、无答案误命中率、分主题召回率；
- 检索策略/模型升级时跑全量 Golden Query，结果写入报告供 refresh 门禁人工复核。

2026-12-15 口径修正（评审 P0-1）：
- `topic` 只作标注（分主题统计），**不再**自动下推成硬过滤；要测"带筛选"必须显式写
  `filter_topic`。原因：金标 topic 与库内题级 topic 不同源（标注准确率 topic 0.83、
  qtype/difficulty 0.75），恒等值过滤把正确题直接滤掉——同一份金标
  hybrid Recall@5 带过滤 0.2955 / 不过滤 0.4773。
- 期望项按 `q_norm_hash` 校验是否仍在库内：归一器换版或定向重切会让旧 hash 失效，
  失效项从分母里剔除并计入 `stale_expectations`（`--strict-expectations` 下 exit 2），
  否则指标会在无人察觉的情况下被"死期望"压低。

2026-12-15 补口（完整键漂移）：
- 存活校验另按**完整键** `doc_hash:q_norm_hash` 复核一遍：源文档退役/重切后，金标写的
  完整键会失效，但同一归一题干仍在别的文档下。recall 按 `q_norm_hash` 匹配，**指标不受影响**，
  所以不剔除、不改退出码，只记入 `reanchored_expectations` 并提示重新锚定——否则人工审核清单
  会显示"库内找不到"，而门禁与指标都看不出来。

用法：
    python -m mianjing_kb.eval_retrieval --queries eval/demo_queries.yaml --db <面经库.db> --k 5
    python -m mianjing_kb.eval_retrieval --golden eval/golden_queries.yaml --db <面经库.db> --mode kw
    python -m mianjing_kb.eval_retrieval --golden eval/golden_queries.yaml --report build/golden_report.json
退出码：Golden 模式下 Recall@5 低于 --min-recall 时返回 1；demo 模式沿用 hit@k。
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "mianjing_kb"))
from mianjing_kb.kb import config  # noqa: E402
from mianjing_kb import search as S  # noqa: E402


def load_queries(path: Path) -> list[dict]:
    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = data.get("queries") or []
    if not rows:
        raise ValueError(f"{path} 里没有 queries")
    return rows


def hit(row: dict, expects: list[str]) -> bool:
    blob = " ".join(str(row.get(k) or "") for k in ("q_text", "a_text", "source"))
    return any(e in blob for e in expects)


def _search_kwargs(item: dict, k: int) -> dict:
    """检索参数。

    P0-1（2026-12-15）：`topic` 不再自动当硬过滤下推，只有显式的 `filter_topic` 才会。
    `topic` 保留为标注字段，供 `per_topic_recall_at_5` 分组统计。

    2026-12-15 补口：`qtype` / `difficulty` 同步改成只有 `filter_*` 才下推。
    原先它们仍会从标注字段自动变硬过滤（`item.get("filter_qtype", item.get("qtype"))`），
    与 topic 的修法不一致——标注准确率只有 0.75，将来给金标加 `qtype:` 标注做分题型统计时，
    指标会在无人察觉的情况下塌掉。`position` / `quality` / `tags` 仍按显式过滤处理。
    """
    return {
        "limit": k,
        "topic": item.get("filter_topic"),
        "qtype": item.get("filter_qtype"),
        "difficulty": item.get("filter_difficulty"),
        "position": item.get("position"),
        "quality": item.get("quality"),
        "tags": item.get("tags"),
    }


def evaluate(db: Path, queries: list[dict], k: int, mode: str) -> dict:
    """旧 demo 口径：expect_any / expect_ids 的 hit@k，保持向后兼容。"""
    con = S._con(db)
    fn = {"kw": S.keyword_search, "vec": S.vector_search, "hybrid": S.hybrid_search}[mode]
    details, hits, strict_hits = [], 0, 0
    try:
        for item in queries:
            q = item["q"]
            expects = item.get("expect_any") or []
            ids = item.get("expect_ids") or []
            rows = fn(con, q, **_search_kwargs(item, k))
            if expects:
                ok = any(hit(r, expects) for r in rows)
            elif ids:
                got = {str(r.get("doc_hash") or "") for r in rows}
                ok = any(i in got for i in ids)
            else:
                ok = bool(rows)     # 没给期望时只记"有没有返回"，用于冒烟，不代表质量
            hits += 1 if ok else 0
            if ids:
                strict_hits += 1 if any(i in {str(r.get("doc_hash") or "") for r in rows} for i in ids) else 0
            details.append({"q": q, "ok": ok, "top": (rows[0]["q_text"] if rows else None)})
    finally:
        con.close()                 # 异常路径也要释放连接（候选 #23 加固项）
    out = {"queries": len(queries), "k": k, "mode": mode,
           "hit_at_k": round(hits / len(queries), 4), "details": details}
    out["recall_at_k"] = out["hit_at_k"]      # 兼容旧字段名；只有给全相关项时才是严格 recall
    if any(item.get("expect_ids") for item in queries):
        n = sum(1 for item in queries if item.get("expect_ids"))
        out["strict_recall_at_k"] = round(strict_hits / n, 4)
    return out


def _qid(key: str) -> str:
    """q_key = <doc_hash>:<q_norm_hash>；同一归一题干跨文档应视为同一相关项。"""
    return str(key or "").split(":")[-1]


def _expected_keys(queries: list[dict]) -> list[str]:
    """全部**参与记分**的期望项 q_norm_hash（去重、排序）。

    2026-12-15 补口：`expect_q_keys` 与 `relevance` 的正分级键都要纳入——原先只查前者，
    将来若有题只用 `relevance` 标相关项，那些键就绕过存活校验，死期望会静默压低指标。
    """
    keys = {_qid(x) for it in queries for x in (it.get("expect_q_keys") or []) if x}
    for it in queries:
        keys |= {k for k, g in _relevance(it).items() if g > 0}
    return sorted(k for k in keys if k)


def _live_qnorm(con, keys: list[str]) -> set[str] | None:
    """库里仍存在的 q_norm_hash 集合。

    返回 None＝**没判过**：没有可校验的键，或库没有该列（测试小库/旧库）。
    注意空键集必须返回 None 而不是空 set——空 set 会让 `expectations_checked` 报 true，
    等于声称"已校验"而实际一个键都没查。

    降级条件必须**窄**（与 `embed_questions.question_set_hash` 同一口径）：只有"缺列"这一种
    情况可以退成 None，其它 SQL 错误一律抛出去。兜底过宽时，一次锁冲突/语法错误会被静默
    报成"没判过"，死期望不再被剔除，指标被压低而门禁显示 WARN——正是本校验要防的那种静默。
    """
    if not keys:
        return None
    try:
        rows = con.execute(
            "SELECT DISTINCT q_norm_hash FROM questions WHERE q_norm_hash IN (%s)"
            % ",".join("?" for _ in keys), keys).fetchall()
    except sqlite3.OperationalError as ex:
        if "q_norm_hash" not in str(ex):   # 缺列以外的错误不吞
            raise
        return None
    return {str(r[0]) for r in rows if r[0]}


def _visible_qnorm(con, keys: list[str]) -> set[str] | None:
    """库内**对检索可见**的 q_norm_hash 集合（至少有一行通过 search 的可见性过滤）。

    与 `search._visibility_filter` 同口径：答案非空，且 `answer_state` 不是
    rejected / toc_noise。给 `_live_qnorm` 补盲区：行在库里（live 有）但被可见性
    过滤隐藏时，检索永远拿不到，金标期望恒 0 分，却不会被记成 stale。
    返回 None＝没判过：没有可校验的键；旧库缺 q_norm_hash / answer_state 列
    （缺列以外的 SQL 错误照样抛出去）。
    """
    if not keys:
        return None
    try:
        sql = ("SELECT DISTINCT q_norm_hash FROM questions WHERE q_norm_hash IN (%s) "
               "AND NOT %s" % (",".join("?" for _ in keys), S.ANSWER_BLANK_SQL))
        if S._has_answer_state(con):
            sql += " AND COALESCE(answer_state,'') NOT IN ('rejected','toc_noise')"
        rows = con.execute(sql, keys).fetchall()
    except sqlite3.OperationalError as ex:
        if "q_norm_hash" not in str(ex):
            raise
        return None
    return {str(r[0]) for r in rows if r[0]}


def _relevance(item: dict) -> dict[str, float]:
    """分级相关表：grade 必须是 0..3 的数值（schema 口径）；重复键拒绝。

    #21：grade 0 表示"不相关"，保留在表里供 nDCG 零增益，但不得给 recall 记分。
    """
    rel = {}
    for entry in item.get("relevance") or []:
        key = _qid(entry.get("q_key") or "")
        if not key:
            continue
        grade = entry.get("grade", 1)
        if isinstance(grade, bool) or not isinstance(grade, (int, float)) \
                or not 0 <= grade <= 3:
            raise ValueError(f"relevance grade 非法（须 0..3）: {key}={grade!r}")
        if key in rel:
            raise ValueError(f"relevance 重复键: {key}")
        rel[key] = float(grade)
    return rel


def _dcg(grades: list[float]) -> float:
    return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(grades))


def _ndcg(ranked: list[str], rel: dict[str, float], k: int) -> float:
    gains = [rel.get(key, 0.0) for key in ranked[:k]]
    ideal = sorted(rel.values(), reverse=True)[:k]
    denom = _dcg(ideal)
    return _dcg(gains) / denom if denom else 0.0


def _expected_full_keys(item: dict) -> list[str]:
    """这条查询声明的**完整键**（`doc_hash:q_norm_hash`），含 expect_q_keys 与 relevance。"""
    raw = [str(x) for x in (item.get("expect_q_keys") or []) if x]
    raw += [str(e.get("q_key") or "") for e in (item.get("relevance") or []) if e.get("q_key")]
    return list(dict.fromkeys(k for k in raw if ":" in k))


def _live_full_keys(con, qnorm_keys: list[str]) -> dict[str, list[str]] | None:
    """{q_norm_hash: [库内完整键 ...]}；没法判定时返回 None＝没判过。

    用来发现 **doc_hash 漂移**：金标写的完整键已失效（源文档退役 / 定向重切），
    但同一归一题干仍在别的文档下。recall 按 `q_norm_hash` 匹配，**指标不受影响**，
    所以不能当失效项剔除；但金标指向了一份已退役的文档，人工审核清单会显示"库内找不到"，
    必须显式记成"重新锚定"警告，而不是静默通过。

    与 `_live_qnorm` 同口径：只有缺列（q_key / doc_hash / q_norm_hash）才退成 None，
    其它 SQL 错误抛出去——否则真实故障会被报成"没判过"，漂移检测静默失效。
    """
    if not qnorm_keys:
        return None
    try:
        rows = con.execute(
            "SELECT q_norm_hash, COALESCE(NULLIF(q_key,''), doc_hash || ':' || q_norm_hash) "
            "FROM questions WHERE q_norm_hash IN (%s)" % ",".join("?" for _ in qnorm_keys),
            qnorm_keys).fetchall()
    except sqlite3.OperationalError as ex:
        if not any(col in str(ex) for col in ("q_key", "doc_hash", "q_norm_hash")):
            raise
        return None
    out: dict[str, set] = {}
    for qn, full in rows:
        if qn:
            out.setdefault(str(qn), set()).add(str(full or ""))
    return {k: sorted(v) for k, v in out.items()}


def _one_query(con, item: dict, k: int, mode: str, live: set[str] | None = None,
               live_full: dict[str, list[str]] | None = None,
               visible: set[str] | None = None) -> dict:
    q = item["query"]
    fn = {"kw": S.keyword_search, "vec": S.vector_search, "hybrid": S.hybrid_search}[mode]
    diag: dict | None = {} if mode == "hybrid" else None
    if diag is not None:
        rows = fn(con, q, diagnostics=diag, **_search_kwargs(item, k))
    else:
        rows = fn(con, q, **_search_kwargs(item, k))
    # P0-3 弃答判定的三态（仅 hybrid 有相关性下限）：True 判过且不足 / False 判过且足够 /
    # None 没判过（kw、向量不可用、OOV 碰撞降级等）。基线/回归门据此保护 6 条域外查询，
    # 也保护 RELEVANCE_FLOOR 阈值不被静默改动。
    if mode == "hybrid":
        checked = bool(diag.get("relevance_checked"))
        insufficient = (True if diag.get("insufficient") else False) if checked else None
        relevance_floor = diag.get("relevance_floor", S.RELEVANCE_FLOOR)
        best_distance = diag.get("best_distance")
    else:
        checked = False
        insufficient = None
        relevance_floor = None
        best_distance = None
    keys = [str(r.get("q_key") or "") for r in rows]
    # #20：同一归一题干跨文档是同一相关项——按身份去重（保首次出现序），
    # 否则重复身份在 DCG 里多次记分而 IDCG 只算一份，nDCG 会超过 1。
    ids = list(dict.fromkeys(_qid(key) for key in keys))
    rel = _relevance(item)
    expected = [_qid(x) for x in (item.get("expect_q_keys") or []) if x]
    # 这条查询"本来有没有期望项"——决定它是 no_answer 题还是可记分题。
    # 必须先于失效剔除判定：期望项全失效的题不是"域外题"，不能算进误命中率。
    declared = bool(expected or item.get("relevance"))
    if not rel and expected:
        rel = {key: 1.0 for key in expected}
    elif rel and expected:
        # #21：分级表是权威——expect_q_keys 只在无分级表时兜底；
        # 两表矛盾（expect 里的键分级为 0 或缺席）说明标注不一致，拒绝该条。
        bad = [k for k in expected if rel.get(k, 0) <= 0]
        if bad:
            raise ValueError(f"expect_q_keys 与 relevance 矛盾（grade 0/缺席）: {bad}")
    # P0-1：期望项已不在库内（归一器换版 / 定向重切）→ 从分母剔除并单独记账。
    # 不剔除的话这些题永远 0 分，指标会被"死期望"静默压低。
    # 2026-12-15 补口：判定范围从 expect_q_keys 扩到 relevance 的正分级键——只查前者的话，
    # 只用 relevance 标相关项的题会绕过校验，死键静默记 0 分（还会虚高 IDCG）。
    scored_keys = set(expected) | {k for k, g in rel.items() if g > 0}
    stale = sorted({x for x in scored_keys if live is not None and x not in live})
    if stale:
        rel = {key: g for key, g in rel.items() if key not in stale}
    # 隐藏期望（2026-12-18，评估复核）：行还在库里但不是 stale——它被检索可见性过滤
    # （空答案 / rejected / toc_noise）挡住了，检索永远拿不到。与 stale 不同：**不从分母剔除**，
    # 让它按实得 0 分如实压低指标，同时点名要求人工重锚（快照里有金标指向 rejected 行）。
    hidden = sorted({x for x in scored_keys
                     if visible is not None and x in (live or set()) and x not in visible})
    # 完整键漂移：归一题干还在，但金标写的 doc_hash 已退役 → 记"重新锚定"警告。
    # 不剔除、不影响指标（recall 按 q_norm_hash 匹配），只把"金标指向已退役文档"这件事显式说出来。
    reanchored = []
    if live_full is not None:
        for raw in _expected_full_keys(item):
            qn = _qid(raw)
            if qn in live_full and raw not in live_full[qn]:
                reanchored.append({"q_key": raw, "live_q_keys": live_full[qn]})
    # recall 只认正分级（grade>0）；grade 0 的键不给召回记分
    relevant = {k for k, g in rel.items() if g > 0}
    top5 = set(ids[:5])
    recall5 = len(relevant & top5) / len(relevant) if relevant else None
    mrr10 = 0.0
    for i, key in enumerate(ids[:10], 1):
        if key in relevant:
            mrr10 = 1.0 / i
            break
    ndcg10 = _ndcg(ids, rel, 10) if relevant else None
    return {
        "query": q, "topic": item.get("topic"), "category": item.get("category"),
        # #22：只有布尔 True 才算已人工审核；"yes"/1 等 truthy 值不得满足 G9 前提
        "reviewed": item.get("reviewed") is True,
        "expected": sorted(relevant), "top_q_keys": keys[:10],
        "recall_at_5": recall5, "mrr_at_10": mrr10, "ndcg_at_10": ndcg10,
        "no_answer_false_positive": (bool(rows) if not relevant and not declared else None),
        "insufficient": insufficient,
        "relevance_checked": checked,
        "relevance_floor": relevance_floor,
        "best_distance": best_distance,
        "stale_expectations": stale,
        "hidden_expectations": hidden,
        "reanchored_expectations": reanchored,
        "top_question": (rows[0].get("q_text") if rows else None),
    }


def evaluate_golden(db: Path, queries: list[dict], k: int = 10, mode: str = "kw") -> dict:
    con = S._con(db)
    try:
        keys = _expected_keys(queries)
        live = _live_qnorm(con, keys)
        live_full = _live_full_keys(con, keys)
        visible = _visible_qnorm(con, keys)
        details = [_one_query(con, item, k, mode, live=live, live_full=live_full,
                              visible=visible)
                   for item in queries]
    finally:
        con.close()
    answered = [d for d in details if d["recall_at_5"] is not None]
    no_answer = [d for d in details if d["no_answer_false_positive"] is not None]
    recalls = [d["recall_at_5"] for d in answered]
    mrr = [d["mrr_at_10"] for d in answered]
    ndcg = [d["ndcg_at_10"] for d in answered]
    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None  # noqa: E731
    topics: dict[str, list] = {}
    for d in answered:
        topics.setdefault(d.get("topic") or "未分类", []).append(d["recall_at_5"])
    per_topic = {t: {"queries": len(v), "recall_at_5": mean(v)} for t, v in topics.items()}
    stale = [{"query": d["query"], "q_norm_hash": h}
             for d in details for h in d.get("stale_expectations") or []]
    hidden = [{"query": d["query"], "q_norm_hash": h}
              for d in details for h in d.get("hidden_expectations") or []]
    # 完整键漂移（doc_hash 退役、归一题干仍在）：指标不受影响，只做警告，不剔除分母
    reanchored = [{"query": d["query"], **r}
                  for d in details for r in d.get("reanchored_expectations") or []]
    # 期望项全失效 → 该条不可记分（分母剔除），单列出来避免"少了几条"无人察觉
    unscoreable = [d["query"] for d in details
                   if d.get("stale_expectations") and d["recall_at_5"] is None
                   and d["no_answer_false_positive"] is None]
    refusal_false_sufficient = [
        d["query"] for d in no_answer
        if d.get("no_answer_false_positive") or d.get("insufficient") is False]
    return {
        "queries": len(queries), "k": k, "mode": mode,
        "recall_at_5": mean(recalls), "mrr_at_10": mean(mrr), "ndcg_at_10": mean(ndcg),
        "no_answer_false_positive_rate": mean(
            [1.0 if d["no_answer_false_positive"] else 0.0 for d in no_answer]),
        "relevance_floor": S.RELEVANCE_FLOOR if mode == "hybrid" else None,
        "no_answer_queries": len(no_answer),
        "refusal_checked": sum(1 for d in no_answer if d.get("insufficient") is not None),
        "refusal_insufficient": sum(1 for d in no_answer if d.get("insufficient") is True),
        "refusal_false_sufficient": refusal_false_sufficient,
        "per_topic_recall_at_5": per_topic,
        "reviewed_count": sum(1 for d in details if d.get("reviewed") is True),
        "scored_queries": len(answered),
        "expectations_checked": live is not None,
        "visibility_checked": visible is not None,
        "doc_keys_checked": live_full is not None,
        "stale_expectations": stale,
        "hidden_expectations": hidden,
        "reanchored_expectations": reanchored,
        "unscoreable_queries": unscoreable,
        "details": details,
    }


def _vec_unavailable(ex: Exception) -> int:
    """评审 T72：`--mode vec` 向量通道不可用按"无法评估"返回 2，不抛栈。

    退出码语义保持 1=不达标 / 2=无法评估；非 vec 模式不吞异常（kw/hybrid 自身有降级链）。
    """
    print(json.dumps({"error": f"向量通道不可用，无法评估：{ex}",
                      "hint": "改用 --mode kw/hybrid，或先跑 python -m mianjing_kb.embed_questions"},
                     ensure_ascii=False))
    return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="检索评测（demo hit@k / Golden Query 分级指标）")
    ap.add_argument("--queries", default=str(REPO / "eval" / "demo_queries.yaml"))
    ap.add_argument("--golden", default=None, help="Golden Query 文件；设置后启用 Recall/MRR/nDCG")
    ap.add_argument("--db", default=str(Path(config.BUILD_DIR) / "面经库.db"))
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--mode", choices=["kw", "hybrid", "vec"], default="kw")
    ap.add_argument("--min-recall", type=float, default=0.0, help="低于此值 exit 1")
    ap.add_argument("--strict-expectations", action="store_true",
                    help="金标期望项已不在库内（stale_expectations）或被检索可见性过滤隐藏（hidden_expectations）时 exit 2")
    ap.add_argument("--report", default=None, help="Golden 报告 JSON 输出路径")
    args = ap.parse_args(argv)

    db = Path(args.db)
    if not db.exists():
        print(json.dumps({"error": f"库不存在：{db}", "hint": "先跑 kb demo 或 kb build-db"},
                         ensure_ascii=False))
        return 2
    if args.golden:
        try:
            res = evaluate_golden(db, load_queries(Path(args.golden)), max(args.k, 10), args.mode)
        except S.VectorUnavailable as ex:
            if args.mode != "vec":
                raise
            return _vec_unavailable(ex)
        if args.report:
            out = Path(args.report)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(res, ensure_ascii=False, indent=1))
        stale = res.get("stale_expectations") or []
        hidden = res.get("hidden_expectations") or []
        if stale:
            # 期望项失效＝指标口径已漂移，不能当"跑通了"。默认只提示，严格模式按无法评估退出。
            msg = {"warning": f"{len(stale)} 个金标期望项已不在库内（归一器换版或定向重切），"
                              "已从分母剔除",
                   "stale_expectations": stale[:20],
                   "hint": "重新锚定 eval/golden_queries.yaml 的 expect_q_keys/relevance"}
            print(json.dumps(msg, ensure_ascii=False))
        if hidden:
            # 2026-12-18：行在库内但被检索可见性过滤（空答案/rejected/toc_noise）隐藏——
            # 检索永远拿不到、期望恒 0 分。不剔分母（指标如实偏低），但必须点名、严格模式退出。
            print(json.dumps({
                "warning": f"{len(hidden)} 个金标期望项在库内存在但被检索可见性过滤隐藏"
                           "（answer_state=rejected/toc_noise 或答案为空），检索拿不到、期望恒 0 分",
                "hidden_expectations": hidden[:20],
                "hint": "人工复核后重锚 expect_q_keys/relevance 到可见行，或删掉该期望条目"}, ensure_ascii=False))
        if args.strict_expectations and (stale or hidden):
            return 2
        reanchored = res.get("reanchored_expectations") or []
        if reanchored:
            # doc_hash 漂移：指标不受影响（recall 按 q_norm_hash 匹配），所以只提示、不改退出码。
            # 但金标指向已退役文档会让人工审核清单显示"库内找不到"，必须显式说出来。
            print(json.dumps({
                "warning": f"{len(reanchored)} 个金标期望项的完整键已失效（源文档退役/重切），"
                           "同一归一题干仍在库内——指标不受影响，金标需重新锚定 doc_hash",
                "reanchored_expectations": reanchored[:20],
                "hint": "把 expect_q_keys/relevance 的 q_key 改指 live_q_keys 里的现值"}, ensure_ascii=False))
        score = res["recall_at_5"]
        if score is None:
            # R6-30：全部 golden 题都无可记分相关项（recall 为空）时旧口径 `or 0.0`
            # 会在默认 --min-recall 0 下把"无法评估"洗成 exit 0 假绿。必须报错退出。
            print(json.dumps({"error": "golden 集没有任何可记分题目（recall_at_5 为空），"
                                       "评估无效"}, ensure_ascii=False))
            return 2
        return 0 if score >= args.min_recall else 1

    try:
        res = evaluate(db, load_queries(Path(args.queries)), args.k, args.mode)
    except S.VectorUnavailable as ex:
        if args.mode != "vec":
            raise
        return _vec_unavailable(ex)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res["hit_at_k"] >= args.min_recall else 1


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
