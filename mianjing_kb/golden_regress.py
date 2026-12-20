# -*- coding: utf-8 -*-
"""G9 回归门：把「Recall@5 ≥ 0.40」的绝对兜底线，补成「相对上次发布不能明显变差」。

为什么需要：绝对阈值 0.40 远低于实测（hybrid 0.53~0.60），检索质量掉 7 个点也照样 PASS；
且 50 条金标的总分标准误约 0.07，只看均值会被噪声淹没。这里改用逐条 paired 对比：

- 只比较「基线和本次都可记分」的同名查询（期望项 stale/hidden 的条目已由 G9 原有逻辑 FAIL）；
- 判定看两个量：均值降幅 `mean_drop`、以及单条变差的条数 `regressed`（本次 < 基线 - eps）；
- 检索通道降级（基线 hybrid、本次 kw）直接算回归——向量表丢了不能靠均值蒙混；
- 基线不存在（首次）、可比查询不足（金标集大改）→ 不判失败，只在 details 说明，
  由发布成功后 `save_baseline` 建立新基线。

2026-12-19 补强（12-19 复核跟进）：
- 滚动基线（上次发布，5pp / 12%）之外可再对一个固定锚点基线 `golden_anchor.json`（8pp / 20%）
  比较，专抓「每次降一点、累积起来很大」的棘轮式漂移；
- 基线记录金标文件 sha256（统一 LF），金标集重锚/增删后判不可比，避免同名 query 期望已变仍硬比；
- 不可记分查询（无期望项的 no_answer 题）在 details / summary 里点名，提示这部分没有回归保护。

2026-12-20 补强（拒答回归与阈值保护）：
- 6 条无期望（域外弃答类）查询在 hybrid 下必须有 `insufficient=True`；一旦返回结果或判成
  `insufficient=False` → 直接 FAIL（弃答回归），没判过（三态 None）记 WARN 并在 details 点名；
- 基线记录 `relevance_floor` 弃答阈值：与基线不一致即 FAIL，需人工放行/重建基线留痕。

接入方式见 refresh.g9_golden_queries / refresh.main：门禁通过后调用 `check_regression`；
切换成功（published）后用 G9 门禁里的 `detail["per_query"]` 调 `save_baseline`。
有意改动检索口径时可用 `refresh --accept-golden-regression "<原因>"` 显式放行并留痕。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

DEFAULT_BASELINE_NAME = "golden_baseline.json"
ANCHOR_BASELINE_NAME = "golden_anchor.json"   # 固定锚点：只在有意重置时才换，专抓逐次小幅漂移
MAX_MEAN_DROP = 0.05        # 均值降幅超过 5 个百分点 → FAIL
MAX_REGRESSED_RATIO = 0.12  # 单条变差的条数 / 可比条数 超过 12% → FAIL（44 条约 6 条）
MIN_REGRESSED_ABS = 3       # 且至少 3 条，避免 1~2 条抖动触发
EPS = 1e-9
# 锚点比较用更宽的阈值：滚动基线抓单次突变（5pp），锚点抓累计漂移（8pp / 20%）。
ANCHOR_MAX_MEAN_DROP = 0.08
ANCHOR_MAX_REGRESSED_RATIO = 0.20
MIN_COMPARABLE_RATIO = 0.8  # 可比查询 < 基线查询数的 80%：金标集已大改，不做回归比较

_MODE_RANK = {"kw": 0, "vec": 1, "hybrid": 2}


def golden_sha256(path: Path) -> str | None:
    """金标文件内容哈希（统一 LF，避免 Windows 换行漂移）；文件不可读返回 None。"""
    try:
        raw = Path(path).read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


def unscorable_queries(res: dict) -> list[str]:
    """不可记分的查询（无期望项的 no_answer 题，或期望项全失效）。它们不进 Recall@5，
    需要在 details 里点名，否则这部分检索行为完全没有回归保护。"""
    return [str(d["query"]) for d in (res.get("details") or [])
            if d.get("query") and d.get("recall_at_5") is None]


def per_query_recalls(res: dict) -> dict[str, float]:
    """从 `evaluate_golden` 返回值取 {query: recall_at_5}，只含可记分的条目。"""
    out: dict[str, float] = {}
    for d in res.get("details") or []:
        r = d.get("recall_at_5")
        if r is not None and d.get("query"):
            out[str(d["query"])] = float(r)
    return out


def extract_refusal(res: dict) -> dict | None:
    """提取无期望（弃答类）查询的不足判定快照；旧版结果没有该字段时返回 None。

    返回 {relevance_floor, queries, per_query: {query: {insufficient, false_positive,
    checked, best_distance}}}；只收 `no_answer_false_positive` 非空的行（即无期望项的查询）。
    """
    per: dict[str, dict] = {}
    floor = res.get("relevance_floor")
    for d in res.get("details") or []:
        if "no_answer_false_positive" not in d or d.get("no_answer_false_positive") is None:
            continue
        q = str(d.get("query") or "")
        if not q:
            continue
        if floor is None and d.get("relevance_floor") is not None:
            floor = d.get("relevance_floor")
        per[q] = {
            "insufficient": d.get("insufficient"),
            "false_positive": bool(d.get("no_answer_false_positive")),
            "checked": bool(d.get("relevance_checked")),
            "best_distance": d.get("best_distance"),
        }
    if not per and res.get("no_answer_queries") in (None, 0):
        return None
    return {"relevance_floor": floor, "queries": len(per), "per_query": per}


def load_baseline(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("per_query"), dict):
        return None
    return data


def save_baseline(path: Path, per_query: dict[str, float], mode: str, *, note: str = "",
                  golden_sha: str | None = None, refusal: dict | None = None) -> Path:
    """原子写基线（临时文件 + os.replace），切换成功后才调用。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    vals = list(per_query.values())
    payload = {
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": mode,
        "queries": len(vals),
        "mean_recall_at_5": round(sum(vals) / len(vals), 4) if vals else None,
        "per_query": {k: round(float(v), 4) for k, v in sorted(per_query.items())},
        "golden_sha256": golden_sha,
        "note": note,
    }
    if refusal is not None:
        payload["refusal"] = refusal
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def compare(baseline: dict, current: dict[str, float], mode: str, *,
            max_mean_drop: float = MAX_MEAN_DROP,
            max_regressed_ratio: float = MAX_REGRESSED_RATIO,
            min_regressed_abs: int = MIN_REGRESSED_ABS,
            golden_sha: str | None = None, label: str = "",
            refusal: dict | None = None) -> dict:
    """纯函数：返回 {fails, warns, details, summary}；不碰文件和库，方便单测。"""
    fails: list[str] = []
    details: list[str] = []
    warns: list[str] = []
    base_pq: dict[str, float] = baseline.get("per_query") or {}
    base_mode = baseline.get("mode") or "kw"
    summary: dict = {"baseline_created_at": baseline.get("created_at"),
                     "baseline_mode": base_mode, "mode": mode}
    tag = f"[{label}] " if label else ""

    # 通道降级必须最先判：它跟金标集是否变更无关，"金标变了 → 跳过比较" 不能把向量表丢失一起跳过。
    if _MODE_RANK.get(mode, 0) < _MODE_RANK.get(base_mode, 0):
        fails.append(f"检索通道降级：基线 {base_mode} → 本次 {mode}（向量表缺失或不可用）")
        summary["comparable"] = False
        return {"fails": fails, "warns": warns, "details": details, "summary": summary}

    # 弃答回归保护（2026-12-20）：6 条无期望查询在 hybrid 下必须 insufficient=True；
    # 同时锁住 relevance_floor，阈值有意改动必须人工放行/重建基线。
    if refusal is not None and mode == "hybrid":
        cur_pq = refusal.get("per_query") or {}
        checked = [r for r in cur_pq.values() if r.get("insufficient") is not None]
        insufficient = sum(1 for r in cur_pq.values() if r.get("insufficient") is True)
        false_sufficient = sorted(
            q for q, r in cur_pq.items()
            if r.get("false_positive") or r.get("insufficient") is False)
        unchecked = sorted(q for q, r in cur_pq.items() if r.get("insufficient") is None)
        cur_floor = refusal.get("relevance_floor")
        base_ref = baseline.get("refusal") if isinstance(baseline.get("refusal"), dict) else None
        base_floor = base_ref.get("relevance_floor") if base_ref else None
        summary["refusal"] = {
            "queries": len(cur_pq), "checked": len(checked), "insufficient": insufficient,
            "false_sufficient": len(false_sufficient), "unchecked": len(unchecked),
            "relevance_floor": cur_floor,
        }
        floor_txt = f"（floor={cur_floor}）" if cur_floor is not None else ""
        details.append(f"{tag}refusal: {insufficient}/{len(cur_pq)} insufficient{floor_txt}")
        if false_sufficient:
            fails.append(
                f"{tag}弃答回归：{len(false_sufficient)} 条无期望查询未判 insufficient"
                f"（{'；'.join(false_sufficient[:3])}）")
        if unchecked:
            msg = (f"{tag}{len(unchecked)} 条无期望查询未做弃答判定"
                   "（relevance_checked=false），弃答保护未生效")
            warns.append(msg)
            details.append(msg)
        if base_floor is not None and cur_floor is not None \
                and abs(float(base_floor) - float(cur_floor)) > EPS:
            fails.append(
                f"{tag}弃答阈值 relevance_floor 变化：{base_floor} → {cur_floor}"
                "（有意调整检索口径请人工放行并重建基线）")
        elif base_ref is None and cur_floor is not None and base_pq:
            details.append(f"{tag}refusal=note（旧基线未记弃答阈值 {cur_floor}，下次发布写入）")

    # 金标集变更（期望项重锚 / 增删条目）后，同名 query 的期望已不同，不可直接比较。
    # 旧基线没存哈希（升级前生成）→ 放行比较并提示，下次发布写入哈希后生效。
    base_sha = baseline.get("golden_sha256")
    if golden_sha and base_sha and golden_sha != base_sha:
        details.append(f"{tag}regression=skipped（金标集已变更，基线不可比；发布后重建）")
        summary.update({"comparable": False, "golden_changed": True,
                        "skipped_reason": "golden_changed"})
        return {"fails": fails, "warns": warns, "details": details, "summary": summary}
    if golden_sha and not base_sha:
        details.append(f"{tag}regression=note（基线未记金标哈希，本次按同一金标集比较）")

    if _MODE_RANK.get(mode, 0) > _MODE_RANK.get(base_mode, 0):
        details.append(f"{tag}regression=skipped（通道升级 {base_mode}→{mode}，基线不可比，发布后重建）")
        summary.update({"comparable": False, "skipped_reason": "mode_upgraded"})
        return {"fails": fails, "warns": warns, "details": details, "summary": summary}

    common = sorted(set(base_pq) & set(current))
    summary["baseline_queries"] = len(base_pq)
    summary["comparable_queries"] = len(common)
    if not base_pq or len(common) < MIN_COMPARABLE_RATIO * len(base_pq):
        details.append(f"{tag}regression=skipped（可比查询 {len(common)}/{len(base_pq)}，金标集变动较大）")
        summary.update({"comparable": False, "skipped_reason": "too_few_common"})
        return {"fails": fails, "warns": warns, "details": details, "summary": summary}

    deltas = {q: current[q] - base_pq[q] for q in common}
    mean_base = sum(base_pq[q] for q in common) / len(common)
    mean_cur = sum(current[q] for q in common) / len(common)
    mean_drop = mean_base - mean_cur
    regressed = sorted((q for q, d in deltas.items() if d < -EPS), key=lambda q: deltas[q])
    improved = [q for q, d in deltas.items() if d > EPS]
    # 严格按「变差占比 > 12% 且至少 3 条」判定：最小触发条数 = floor(ratio*n)+1
    limit = max(min_regressed_abs, int(max_regressed_ratio * len(common)) + 1)
    summary.update({
        "comparable": True, "mean_baseline": round(mean_base, 4), "mean_current": round(mean_cur, 4),
        "mean_drop": round(mean_drop, 4), "regressed": len(regressed), "improved": len(improved),
        "regressed_ratio": round(len(regressed) / len(common), 4),
        "regressed_limit": limit,
        "worst": [{"query": q, "from": base_pq[q], "to": current[q]} for q in regressed[:5]],
    })
    details += [f"{tag}regression: mean {mean_base:.4f}→{mean_cur:.4f}（降 {mean_drop:+.4f}）",
                f"{tag}regression: 变差 {len(regressed)} / 变好 {len(improved)} / 可比 {len(common)}"]
    if mean_drop > max_mean_drop:
        fails.append(f"{tag}Recall@5 均值较{label or '上次发布'}下降 {mean_drop:.4f}（> {max_mean_drop}）")
    if len(regressed) >= limit:
        fails.append(f"{tag}逐条变差 {len(regressed)} 条（≥ {limit}）：" +
                     "；".join(f"{q[:20]} {base_pq[q]:.2f}→{current[q]:.2f}" for q in regressed[:3]))
    return {"fails": fails, "warns": warns, "details": details, "summary": summary}


def check_regression(res: dict, mode: str, baseline_path: Path, *,
                     anchor_path: Path | None = None, golden_path: Path | None = None) -> dict:
    """`g9_golden_queries` 调用入口：读基线 → 对 `evaluate_golden` 结果做比较。

    - 滚动基线（上次发布）：抓单次突变，阈值 MAX_MEAN_DROP / MAX_REGRESSED_RATIO；
    - 锚点基线（可选，固定不随发布更新）：抓累计漂移，阈值更宽；缺失则跳过（不判失败），
      滚动基线缺失时仍照常比较锚点，避免删掉滚动基线就一起关掉累计漂移保护；
    - `golden_path` 给出时把金标集哈希带入比较，金标集变更则不可比（通道降级仍 FAIL）。
    """
    current = per_query_recalls(res)
    sha = golden_sha256(golden_path) if golden_path else None
    unsc = unscorable_queries(res)
    extra = [f"unscorable={len(unsc)}（不计入 Recall@5，无回归保护）"] if unsc else []
    refusal = extract_refusal(res)
    fails: list[str] = []
    details: list[str] = []
    warns: list[str] = []
    bp = Path(baseline_path)
    if not bp.exists():
        details.append("regression=skipped（无基线，首次发布后建立）")
        summary: dict = {"comparable": False, "baseline": None}
        if refusal is not None and mode == "hybrid" and refusal.get("per_query"):
            # 首次无基线也先做弃答/阈值自检：不能等基线建立后才开始保护 6 条域外查询。
            out = compare({"mode": mode, "per_query": {}}, current, mode, refusal=refusal)
            fails += out["fails"]
            details += out["details"]
            warns += out["warns"]
            if out["summary"].get("refusal") is not None:
                summary["refusal"] = out["summary"]["refusal"]
    else:
        base = load_baseline(bp)
        if base is None:
            # 文件在但读不出/结构不对：不能静默当成"首次无基线"跳过硬门，否则坏基线会永久关掉回归保护
            fails.append(f"G9 回归基线损坏或格式非法：{bp.name}（请用 seed_golden_baseline.py 重建）")
            details.append(f"regression=FAIL（基线文件无法解析：{bp}）")
            summary = {"comparable": False, "baseline": None, "baseline_error": True}
        else:
            out = compare(base, current, mode, golden_sha=sha, label="", refusal=refusal)
            for f in out["fails"]:
                if f not in fails:
                    fails.append(f)
            details += out["details"]
            warns += out.get("warns") or []
            summary = out["summary"]
    if anchor_path is not None and Path(anchor_path).exists():
        anc = load_baseline(Path(anchor_path))
        if anc is None:
            fails.append(f"G9 锚点基线损坏或格式非法：{Path(anchor_path).name}")
        else:
            a = compare(anc, current, mode, max_mean_drop=ANCHOR_MAX_MEAN_DROP,
                        max_regressed_ratio=ANCHOR_MAX_REGRESSED_RATIO,
                        golden_sha=sha, label="锚点", refusal=refusal)
            fails += [f for f in a["fails"] if f not in fails]
            details += a["details"]
            warns += [w for w in (a.get("warns") or []) if w not in warns]
            summary["anchor"] = a["summary"]
            # 锚点在但被判不可比（金标重锚/通道升级/可比查询太少）：累计漂移保护静默失效，
            # 不能只留一行 details 就 PASS；升级为 WARN，要求显式重建锚点留痕。
            if not a["fails"] and a["summary"].get("comparable") is False:
                reason = a["summary"].get("skipped_reason") or "unknown"
                msg = (f"G9 锚点基线失效（{reason}，累计漂移保护未生效）；"
                       "确认后运行 scripts/seed_golden_baseline.py --anchor --rebase-anchor "
                       "--note \"重建原因\" 重建锚点")
                warns.append(msg)
                details.append(f"锚点 regression=WARN（{reason}）")
    details += extra
    summary["unscorable"] = unsc
    if refusal is not None:
        summary["refusal"] = summary.get("refusal") or {
            "queries": refusal.get("queries", 0),
            "relevance_floor": refusal.get("relevance_floor"),
        }
    if warns:
        summary["anchor_warning"] = summary.get("anchor_warning") or bool(
            any("锚点" in str(w) for w in warns))
        if any("弃答" in str(w) or "未做弃答" in str(w) for w in warns):
            summary["refusal_warning"] = True
    return {"fails": fails, "warns": warns, "details": details, "summary": summary,
            "per_query": current, "golden_sha256": sha, "refusal": refusal}
