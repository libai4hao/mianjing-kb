# -*- coding: utf-8 -*-
"""qcheck：固定种子抽样集 —— 建一次样本，之后每次改动都用同一批题快速校验。

为什么要有它
------------
`docs/43` 的 55 题抽检是一次性的：样本随机抽完就没了，下轮改动无法对比。固定样本集可以让
"改前 / 改后"落在同一批题上，只看标签变化，省掉重复抽样和口径漂移。

样本按 `questions.answer_state` 分层（018 迁移的标记）：
- `ok`               有答案题，是准确率的主分母；
- `boundary_gap`     疑似切块缺陷，重点盯修复效果；
- `no_answer_source` 源文档没答案，算"口径外"（不该拿它扣准确率，但要看占比）；
- `toc_noise`        目录噪声，看退役进展。

用法
----
    python -m mianjing_kb.qcheck make --db <kb.sqlite> --n 200 --seed 20261123 \
        --out eval/qcheck/set-20261123.json
    python -m mianjing_kb.qcheck render --db <kb.sqlite> --set <set.json> --out <dir>
    python -m mianjing_kb.qcheck stats --set <set.json> --labels <labels.json> --db <kb.sqlite>

`labels.json` 形如 `{"<qid>": {"label": "pass|partial|fail", "reason": "..."}}`；
未标注的题在统计里记 `unlabeled`，不混进准确率。`--db` 可省略，但省略后不做身份复核：
qid 是可变行号，重抽过的库上准确率可能把旧标签算到新题上（M23）。
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mianjing_kb.kb import config, db as kbdb  # noqa: E402
from mianjing_kb.question_freq import normalize  # noqa: E402

STATES = ("ok", "boundary_gap", "no_answer_source", "toc_noise")


def _qnorm(text: str) -> str:
    """样本里的归一题干身份：完整串，不截断（与 `extract` 落库的 `q_norm` 同口径）。

    旧样本存的是 `[:500]` 截断值；extract 自 2026-12-05 取消截断后（B3-3：hash 按完整串算，
    落库截断就再也复现不出 `q_norm_hash`），样本身份也必须跟着改成完整串，否则同一题在
    样本和库里是两个值。
    """
    return normalize(text or "")


def _qnorm_matches(stored: str, text: str) -> bool:
    """stored 是否指向 text 这一题；兼容旧样本的 500 字截断值。"""
    full = _qnorm(text)
    return stored == full or stored == full[:500]


LABELS = ("pass", "partial", "fail")
DEFAULT_QUOTAS = {"ok": 120, "boundary_gap": 40, "no_answer_source": 30, "toc_noise": 10}


def _open_ro(db_path: str) -> sqlite3.Connection | None:
    """R6-33：只读打开。缺库/坏库返回 None——可写 connect 会静默新建空库，把"路径拼错"
    伪装成"0 题"。"""
    try:
        conn = sqlite3.connect(kbdb.ro_uri(Path(db_path)), uri=True)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _rows(conn) -> list[dict]:
    docs = {r[0]: r[1] for r in conn.execute(
        "select doc_hash, file_name from source_documents")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    qkey_col = ", coalesce(q_key,'')" if "q_key" in cols else ", ''"
    out = []
    for qid, dh, qt, q, a, st, qk in conn.execute(
        "select qid, doc_hash, qtype, q_text, coalesce(a_text,''), coalesce(answer_state,'')"
        + qkey_col + " from questions"
    ):
        out.append({"qid": qid, "doc_hash": dh, "qtype": qt,
                    "doc": docs.get(dh, ""), "answer_state": st,
                    "q": q, "a": a, "q_key": qk})
    return out


def make_set(rows: list[dict], n: int = 200, seed: int = 20261123,
             quotas: dict | None = None) -> dict:
    """按 answer_state 分层抽样；总数按 `n` 等比缩放配额。"""
    quotas = dict(quotas or DEFAULT_QUOTAS)
    total_quota = sum(quotas.values())
    if n != total_quota:
        factor = n / total_quota
        quotas = {k: max(1, round(v * factor)) for k, v in quotas.items()}
    rnd = random.Random(seed)
    by_state: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_state[r["answer_state"] or "unmarked"].append(r)
    picked = []
    for st, want in quotas.items():
        pool = sorted(by_state.get(st, []), key=lambda x: x["qid"])
        take = min(want, len(pool))
        picked += rnd.sample(pool, take)
    picked.sort(key=lambda x: (x["answer_state"], x["qid"]))
    return {
        "seed": seed,
        "n": len(picked),
        "quotas_requested": quotas,
        "pool_sizes": {k: len(v) for k, v in by_state.items()},
        "items": [{"qid": p["qid"], "doc_hash": p["doc_hash"], "qtype": p["qtype"],
                   "doc": p["doc"], "answer_state": p["answer_state"],
                   "q_key": p.get("q_key", ""), "q_norm": _qnorm(p["q"]),
                   "label": None, "reason": ""} for p in picked],
    }


def render(conn, items: list[dict]) -> tuple[str, list[dict]]:
    """把样本渲染成可通读的 md + 明细 json（含题干/答案/来源文档）。

    #69：样本身份绑定——qid 是可变行号，重抽后会指向别的题。
    样本记录了 q_key/q_norm 时按它复核当前行；不一致或缺失的样本显式标 stale，
    不得把旧标签/旧 answer_state 渲染到新题上。旧样本（无身份字段）保持旧行为。
    """
    detail = []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    qkey_col = ", coalesce(q_key,'')" if "q_key" in cols else ", ''"
    for it in items:
        row = conn.execute(
            "select q_text, coalesce(a_text,''), qtype, doc_hash" + qkey_col
            + " from questions where qid=?",
            (it["qid"],),
        ).fetchone()
        if not row:
            detail.append({"qid": it["qid"], "q": "", "a": "", "qtype": it.get("qtype", ""),
                           "doc": "", "answer_state": it.get("answer_state"),
                           "label": None, "reason": "", "stale": "qid_missing"})
            continue
        if it.get("q_key") and row[4] and it["q_key"] != row[4]:
            detail.append({"qid": it["qid"], "q": row[0], "a": "", "qtype": row[2],
                           "doc": "", "answer_state": it.get("answer_state"),
                           "label": None, "reason": "", "stale": "q_key_mismatch"})
            continue
        if it.get("q_norm") and not _qnorm_matches(it["q_norm"], row[0]):
            detail.append({"qid": it["qid"], "q": row[0], "a": "", "qtype": row[2],
                           "doc": "", "answer_state": it.get("answer_state"),
                           "label": None, "reason": "", "stale": "q_norm_mismatch"})
            continue
        doc = conn.execute(
            "select file_name from source_documents where doc_hash=?", (row[3],)
        ).fetchone()
        detail.append({"qid": it["qid"], "q": row[0], "a": row[1], "qtype": row[2],
                       "doc": doc[0] if doc else "", "answer_state": it.get("answer_state"),
                       "label": it.get("label"), "reason": it.get("reason", "")})
    lines = ["# 固定抽样校验集", "", f"共 {len(detail)} 题", ""]
    for i, d in enumerate(detail, 1):
        if d.get("stale"):
            lines += [f"## {i}. [{d['qid']}] ⚠ 样本已失效（{d['stale']}）——重抽后身份变化，"
                      "旧标签不作数", "", f"**Q（当前行）**：{d['q'] or '（行已不存在）'}", ""]
            continue
        lines += [f"## {i}. [{d['qid']}] {d['qtype']} · {d['answer_state']} · {d['doc'][:60]}",
                  "", f"**Q**：{d['q']}", "", f"**A**：{d['a'] or '（空）'}", ""]
    return "\n".join(lines), detail


def stale_items(conn, items: list[dict]) -> dict[str, str]:
    """样本自带身份（q_key / q_norm）对当前行的复核：{str(qid): 原因}，只读。

    M23：`stats` 旧实现直接按 `qid` 取标签。qid 是 AUTOINCREMENT 行号，重抽一次就变，
    同一个 qid 会指向另一道题——旧标签被静默算到新题头上，准确率"看起来没变"其实已经错了。
    这里复用 `render` 的身份判据（q_key 优先、其次归一题干），把对不上的样本单列成 stale。
    """
    out: dict[str, str] = {}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    qkey_col = ", coalesce(q_key,'')" if "q_key" in cols else ", ''"
    for it in items:
        row = conn.execute("select q_text" + qkey_col + " from questions where qid=?",
                           (it["qid"],)).fetchone()
        if not row:
            out[str(it["qid"])] = "qid_missing"
            continue
        if it.get("q_key") and row[1] and it["q_key"] != row[1]:
            out[str(it["qid"])] = "q_key_mismatch"
            continue
        if it.get("q_norm") and not _qnorm_matches(it["q_norm"], row[0]):
            out[str(it["qid"])] = "q_norm_mismatch"
    return out


def stats(items: list[dict], labels: dict, stale: dict[str, str] | None = None) -> dict:
    """算三档分布、严格准确率/可用率，并按 answer_state 分层。

    - 严格准确率 = pass / (pass+partial+fail)
    - 可用率     = (pass+partial) / (pass+partial+fail)
    - `no_answer_source` 另列"口径外"：它答不出来不是切块缺陷，但会影响用户体验。
    - `stale`（M23）：给了身份复核结果时，对不上的样本既不进分子也不进分母，
      单独计数——把旧标签算到新题上是最坏的一种"静默失真"。
    """
    counts = Counter()
    per_state = defaultdict(Counter)
    unlabeled = 0
    stale_count = 0
    stale_reasons = Counter()
    for it in items:
        key = str(it["qid"])
        if stale and key in stale:
            stale_count += 1
            stale_reasons[stale[key]] += 1
            continue
        lab = (labels.get(key) or {}).get("label") or it.get("label")
        st = it.get("answer_state") or "unmarked"
        if lab not in LABELS:
            unlabeled += 1
            per_state[st]["unlabeled"] += 1
            continue
        counts[lab] += 1
        per_state[st][lab] += 1
    judged = sum(counts[l] for l in LABELS)
    out = {
        "items": len(items),
        "judged": judged,
        "unlabeled": unlabeled,
        "stale": stale_count,
        "identity_verified": stale is not None,
        "counts": {l: counts.get(l, 0) for l in LABELS},
        "strict_accuracy": round(counts["pass"] / judged, 4) if judged else None,
        "usable_rate": round((counts["pass"] + counts["partial"]) / judged, 4) if judged else None,
        "by_state": {st: dict(per_state[st]) for st in sorted(per_state)},
    }
    if stale_count:
        out["stale_reasons"] = dict(stale_reasons)
    # 有答案口径：把"源文档没答案"排除在分母外，用于衡量切块/抽取质量本身
    answered = Counter()
    for st in ("ok", "boundary_gap", "toc_noise"):
        answered.update(per_state[st])
    aj = sum(answered.get(l, 0) for l in LABELS)
    out["answered_scope"] = {
        "judged": aj,
        "strict_accuracy": round(answered.get("pass", 0) / aj, 4) if aj else None,
        "usable_rate": round((answered.get("pass", 0) + answered.get("partial", 0)) / aj, 4)
        if aj else None,
        "states": ["ok", "boundary_gap", "toc_noise"],
    }
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="固定抽样校验集（make / render / stats）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("make", help="生成固定样本集")
    m.add_argument("--db", default=str(config.DB_PATH))
    m.add_argument("--n", type=int, default=200)
    m.add_argument("--seed", type=int, default=20261123)
    m.add_argument("--out", required=True)
    m.add_argument("--carry", default=None,
                   help="旧抽检 result.json：把已判定过的 qid 与标签带进新样本（保连续性）")

    r = sub.add_parser("render", help="按样本集导出 md + json（人工通读用）")
    r.add_argument("--db", default=str(config.DB_PATH))
    r.add_argument("--set", required=True)
    r.add_argument("--out", required=True)

    s = sub.add_parser("stats", help="按标注算准确率（分层）")
    s.add_argument("--set", required=True)
    s.add_argument("--labels", default=None)
    s.add_argument("--db", default=None,
                   help="可选：只读复核样本身份（q_key/q_norm）。给了才把对不上的样本记为 stale，"
                        "不给则沿用旧口径（identity_verified=false，准确率可能被串题污染）")
    s.add_argument("--out", default=None)

    args = ap.parse_args(argv)
    if args.cmd == "make":
        conn = _open_ro(args.db)
        if conn is None:
            print(json.dumps({"error": f"无法以只读方式打开 {args.db}（缺库？）"},
                             ensure_ascii=False))
            return 2
        rows = _rows(conn)
        payload = make_set(rows, n=args.n, seed=args.seed)
        if args.carry:
            carried = json.loads(Path(args.carry).read_text(encoding="utf-8"))
            # #69：carry 按稳定身份（q_key 优先，其次归一题干）匹配，不再只认 qid——
            # 重抽后 qid 会指向别的题，旧标签不得挂到新题上。
            by_qkey = {r["q_key"]: r for r in rows if r.get("q_key")}
            by_norm = {}
            by_norm_trunc = {}
            for r in rows:
                key = _qnorm(r["q"])
                by_norm.setdefault(key, r)
                by_norm_trunc.setdefault(key[:500], r)
            have = {it["qid"] for it in payload["items"]}
            by_sample_qid = {it["qid"]: it for it in payload["items"]}
            stale = 0
            for x in carried.get("items", []):
                if not x.get("label"):
                    continue
                r = None
                if x.get("q_key"):
                    r = by_qkey.get(x["q_key"])
                elif x.get("q_norm"):
                    # 新样本是完整串；旧样本是 500 字截断值，回退到截断索引
                    r = by_norm.get(x["q_norm"]) or by_norm_trunc.get(x["q_norm"])
                else:
                    # 旧样本无身份字段：退回 qid，但必须题干归一一致才认
                    cand = next((c for c in rows if c["qid"] == x.get("qid")), None)
                    if cand is not None and _qnorm_matches(_qnorm(x.get("q", "")), cand["q"]):
                        r = cand
                if r is None:
                    stale += 1
                    continue
                if r["qid"] in have:
                    # 同一题已被抽进样本：把旧判定带上去（连续性），不重复追加
                    it = by_sample_qid[r["qid"]]
                    it["label"] = x["label"]
                    it["reason"] = x.get("reason", "")
                    continue
                payload["items"].append({
                    "qid": r["qid"], "doc_hash": r["doc_hash"], "qtype": r["qtype"],
                    "doc": r["doc"], "answer_state": r["answer_state"],
                    "q_key": r.get("q_key", ""), "q_norm": _qnorm(r["q"]),
                    "label": x["label"], "reason": x.get("reason", "")})
                have.add(r["qid"])
            payload["carried"] = len(payload["items"]) - payload["n"]
            payload["carry_stale"] = stale
            payload["items"].sort(key=lambda x: (x["answer_state"], x["qid"]))
            payload["n"] = len(payload["items"])
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps({"n": payload["n"], "quotas": payload["quotas_requested"],
                          "pool_sizes": payload["pool_sizes"], "out": str(out)},
                         ensure_ascii=False, indent=1))
        return 0

    payload = json.loads(Path(args.set).read_text(encoding="utf-8"))
    if isinstance(payload, list):
        # 2026-11 之前的历史样本集是裸列表（无 items/quotas 包装），照样能吃。
        payload = {"items": payload}
    if args.cmd == "render":
        conn = _open_ro(args.db)
        if conn is None:
            print(json.dumps({"error": f"无法以只读方式打开 {args.db}（缺库？）"},
                             ensure_ascii=False))
            return 2
        md, detail = render(conn, payload["items"])
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "sample.md").write_text(md, encoding="utf-8")
        (out / "sample.json").write_text(json.dumps(detail, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
        print(json.dumps({"rendered": len(detail), "out": str(out)}, ensure_ascii=False))
        return 0

    labels = json.loads(Path(args.labels).read_text(encoding="utf-8")) if args.labels else {}
    stale = None
    if args.db:
        conn = _open_ro(args.db)
        if conn is None:
            print(json.dumps({"error": f"无法以只读方式打开 {args.db}（缺库？）"},
                             ensure_ascii=False))
            return 2
        try:
            stale = stale_items(conn, payload["items"])
        finally:
            conn.close()
    res = stats(payload["items"], labels, stale=stale)
    text = json.dumps(res, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    raise SystemExit(main())
