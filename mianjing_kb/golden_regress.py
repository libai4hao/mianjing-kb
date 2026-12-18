# -*- coding: utf-8 -*-
"""G9 回归门：把「Recall@5 ≥ 0.40」的绝对兜底线，补成「相对上次发布不能明显变差」。

为什么需要：绝对阈值 0.40 远低于实测（hybrid 0.53~0.60），检索质量掉 7 个点也照样 PASS；
且 50 条金标的总分标准误约 0.07，只看均值会被噪声淹没。这里改用逐条 paired 对比：

- 只比较「基线和本次都可记分」的同名查询（期望项 stale/hidden 的条目已由 G9 原有逻辑 FAIL）；
- 判定看两个量：均值降幅 `mean_drop`、以及单条变差的条数 `regressed`（本次 < 基线 - eps）；
- 检索通道降级（基线 hybrid、本次 kw）直接算回归——向量表丢了不能靠均值蒙混；
- 基线不存在（首次）、可比查询不足（金标集大改）→ 不判失败，只在 details 说明，
  由发布成功后 `save_baseline` 建立新基线。

接入方式见 refresh.g9_golden_queries / refresh.main：门禁通过后调用 `check_regression`；
切换成功（published）后用 G9 门禁里的 `detail["per_query"]` 调 `save_baseline`。
有意改动检索口径时可用 `refresh --accept-golden-regression "<原因>"` 显式放行并留痕。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

DEFAULT_BASELINE_NAME = "golden_baseline.json"
MAX_MEAN_DROP = 0.05        # 均值降幅超过 5 个百分点 → FAIL
MAX_REGRESSED_RATIO = 0.12  # 单条变差的条数 / 可比条数 超过 12% → FAIL（44 条约 6 条）
MIN_REGRESSED_ABS = 3       # 且至少 3 条，避免 1~2 条抖动触发
EPS = 1e-9
MIN_COMPARABLE_RATIO = 0.8  # 可比查询 < 基线查询数的 80%：金标集已大改，不做回归比较

_MODE_RANK = {"kw": 0, "vec": 1, "hybrid": 2}


def per_query_recalls(res: dict) -> dict[str, float]:
    """从 `evaluate_golden` 返回值取 {query: recall_at_5}，只含可记分的条目。"""
    out: dict[str, float] = {}
    for d in res.get("details") or []:
        r = d.get("recall_at_5")
        if r is not None and d.get("query"):
            out[str(d["query"])] = float(r)
    return out


def load_baseline(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("per_query"), dict):
        return None
    return data


def save_baseline(path: Path, per_query: dict[str, float], mode: str, *, note: str = "") -> Path:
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
        "note": note,
    }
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
            min_regressed_abs: int = MIN_REGRESSED_ABS) -> dict:
    """纯函数：返回 {fails, details, summary}；不碰文件和库，方便单测。"""
    fails: list[str] = []
    details: list[str] = []
    base_pq: dict[str, float] = baseline.get("per_query") or {}
    base_mode = baseline.get("mode") or "kw"
    summary: dict = {"baseline_created_at": baseline.get("created_at"),
                     "baseline_mode": base_mode, "mode": mode}

    if _MODE_RANK.get(mode, 0) < _MODE_RANK.get(base_mode, 0):
        fails.append(f"检索通道降级：基线 {base_mode} → 本次 {mode}（向量表缺失或不可用）")
        summary["comparable"] = False
        return {"fails": fails, "details": details, "summary": summary}
    if _MODE_RANK.get(mode, 0) > _MODE_RANK.get(base_mode, 0):
        details.append(f"regression=skipped（通道升级 {base_mode}→{mode}，基线不可比，发布后重建）")
        summary["comparable"] = False
        return {"fails": fails, "details": details, "summary": summary}

    common = sorted(set(base_pq) & set(current))
    summary["baseline_queries"] = len(base_pq)
    summary["comparable_queries"] = len(common)
    if not base_pq or len(common) < MIN_COMPARABLE_RATIO * len(base_pq):
        details.append(f"regression=skipped（可比查询 {len(common)}/{len(base_pq)}，金标集变动较大）")
        summary["comparable"] = False
        return {"fails": fails, "details": details, "summary": summary}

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
    details += [f"regression: mean {mean_base:.4f}→{mean_cur:.4f}（降 {mean_drop:+.4f}）",
                f"regression: 变差 {len(regressed)} / 变好 {len(improved)} / 可比 {len(common)}"]
    if mean_drop > max_mean_drop:
        fails.append(f"Recall@5 均值较上次发布下降 {mean_drop:.4f}（> {max_mean_drop}）")
    if len(regressed) >= limit:
        fails.append(f"逐条变差 {len(regressed)} 条（≥ {limit}）：" +
                     "；".join(f"{q[:20]} {base_pq[q]:.2f}→{current[q]:.2f}" for q in regressed[:3]))
    return {"fails": fails, "details": details, "summary": summary}


def check_regression(res: dict, mode: str, baseline_path: Path) -> dict:
    """`g9_golden_queries` 调用入口：读基线 → 对 `evaluate_golden` 结果做比较。"""
    current = per_query_recalls(res)
    bp = Path(baseline_path)
    if not bp.exists():
        return {"fails": [], "details": ["regression=skipped（无基线，首次发布后建立）"],
                "summary": {"comparable": False, "baseline": None}, "per_query": current}
    base = load_baseline(bp)
    if base is None:
        # 文件在但读不出/结构不对：不能静默当成"首次无基线"跳过硬门，否则坏基线会永久关掉回归保护
        return {"fails": [f"G9 回归基线损坏或格式非法：{bp.name}（请用 seed_golden_baseline.py 重建）"],
                "details": [f"regression=FAIL（基线文件无法解析：{bp}）"],
                "summary": {"comparable": False, "baseline": None, "baseline_error": True},
                "per_query": current}
    out = compare(base, current, mode)
    out["per_query"] = current
    return out
