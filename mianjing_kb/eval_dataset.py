"""S3a-C 评估数据加载器：读取最终冻结数据集 rag_eval_dataset_v1.yaml。

职责（v4 方案 S3a-C）：
- 校验 dataset_sha256（samples 的 canonical JSON：ensure_ascii=False,
  sort_keys=True, separators=(",",":")），防止冻结后被悄悄改动；
- 校验字段完整性：kind/split/difficulty/expect_q_keys/topic_keys/reviewed，
  负样本 expect_q_keys 必须为空、正样本与变体必须非空；
- 主题隔离：任何 topic_key 不得跨 split；非空 expect_q_keys 不得跨 split
  （变体与父题同 split、共享证据是合法的）；
- 86 条基础样本与 12 条变体分开取用：变体不作为新增知识点扩大样本量；
- 按 split / kind / difficulty / gate_role / retrieval_false_sufficient 过滤。

用法：
    from mianjing_kb.eval_dataset import load_dataset
    ds = load_dataset()                          # 默认 eval/rag_eval_dataset_v1.yaml
    cal = ds.select(split="calibration", base_only=True)   # 标定只用 calibration
    hold = ds.select(split="holdout", base_only=True)      # 留出一次性评估
    vars_ = ds.select(variants_only=True)                  # 变体单独统计

CLI：python -m mianjing_kb.eval_dataset --stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Optional

import yaml

DEFAULT_DATASET = Path(__file__).resolve().parents[1] / "eval" / "rag_eval_dataset_v1.yaml"

SPLITS = ("calibration", "holdout")
KINDS = ("golden_positive", "existing_no_answer", "new_negative_easy",
         "near_hard_negative", "variant")
BASE_KINDS = tuple(k for k in KINDS if k != "variant")
NEGATIVE_KINDS = ("existing_no_answer", "new_negative_easy", "near_hard_negative")
DIFFICULTIES = ("easy", "near_domain", "hard")
GATE_ROLES = ("core_gate", "observation")

# 每种 kind 的必需字段（在公共字段之外）
_COMMON_FIELDS = ("sample_id", "kind", "split", "query", "expect_q_keys",
                  "topic_key", "topic_keys", "reviewed")
_KIND_FIELDS = {
    "golden_positive": ("golden_index", "category", "topic"),
    "existing_no_answer": ("golden_index", "difficulty", "no_answer_reason"),
    "new_negative_easy": ("difficulty", "domain", "no_answer_reason"),
    "near_hard_negative": ("difficulty", "domain", "no_answer_reason",
                           "search_insufficient", "retrieval_false_sufficient"),
    "variant": ("parent_index", "gate_role", "variant_type"),
}


class DatasetError(ValueError):
    """数据集不满足冻结契约（哈希不符 / 字段缺失 / 隔离被破坏等）。"""


def canonical_sha256(samples: list) -> str:
    payload = json.dumps(samples, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class EvalDataset:
    def __init__(self, meta: dict, samples: list[dict], path: Path):
        self.meta = meta
        self.samples = samples
        self.path = path

    # ---------- 取数 ----------

    def select(self, *, split: Optional[str] = None,
               kind: Optional[str] = None,
               difficulty: Optional[str] = None,
               gate_role: Optional[str] = None,
               base_only: bool = False,
               variants_only: bool = False,
               false_sufficient: Optional[bool] = None) -> list[dict]:
        if base_only and variants_only:
            raise ValueError("base_only 与 variants_only 互斥")
        if split is not None and split not in SPLITS:
            raise ValueError(f"split 只能是 {SPLITS}，收到 {split!r}")
        if kind is not None and kind not in KINDS:
            raise ValueError(f"kind 只能是 {KINDS}，收到 {kind!r}")
        out = []
        for s in self.samples:
            if split is not None and s["split"] != split:
                continue
            if kind is not None and s["kind"] != kind:
                continue
            if base_only and s["kind"] == "variant":
                continue
            if variants_only and s["kind"] != "variant":
                continue
            if difficulty is not None and s.get("difficulty") != difficulty:
                continue
            if gate_role is not None and s.get("gate_role") != gate_role:
                continue
            if false_sufficient is not None and \
                    bool(s.get("retrieval_false_sufficient")) != false_sufficient:
                continue
            out.append(s)
        return out

    def base_samples(self, *, split: Optional[str] = None) -> list[dict]:
        return self.select(split=split, base_only=True)

    def variant_samples(self, *, split: Optional[str] = None) -> list[dict]:
        return self.select(split=split, variants_only=True)

    def stats(self) -> dict:
        by_kind = Counter(s["kind"] for s in self.samples)
        by_split_kind = Counter((s["split"], s["kind"]) for s in self.samples)
        return {
            "dataset_id": self.meta.get("dataset_id"),
            "dataset_version": self.meta.get("dataset_version"),
            "dataset_sha256": self.meta.get("dataset_sha256"),
            "total": len(self.samples),
            "by_kind": dict(by_kind),
            "base_total": sum(by_kind[k] for k in BASE_KINDS),
            "variants_total": by_kind["variant"],
            "base_by_split": {sp: sum(by_split_kind[(sp, k)] for k in BASE_KINDS)
                              for sp in SPLITS},
            "variants_by_split": {sp: by_split_kind[(sp, "variant")] for sp in SPLITS},
            "retrieval_false_sufficient": sum(
                1 for s in self.samples if s.get("retrieval_false_sufficient")),
            "observation_variants": sum(
                1 for s in self.samples if s.get("gate_role") == "observation"),
        }


def _validate_samples(samples: list[dict]) -> None:
    if not isinstance(samples, list) or not samples:
        raise DatasetError("samples 必须是非空列表")
    seen_ids: set[str] = set()
    golden_indices: dict[int, dict] = {}
    for s in samples:
        sid = s.get("sample_id")
        if not sid or sid in seen_ids:
            raise DatasetError(f"sample_id 缺失或重复: {sid!r}")
        seen_ids.add(sid)
        kind = s.get("kind")
        if kind not in KINDS:
            raise DatasetError(f"{sid}: 非法 kind {kind!r}")
        for f in _COMMON_FIELDS + _KIND_FIELDS[kind]:
            if f not in s:
                raise DatasetError(f"{sid}: 缺少必需字段 {f}")
        if s["split"] not in SPLITS:
            raise DatasetError(f"{sid}: 非法 split {s['split']!r}")
        if s["reviewed"] is not True:
            raise DatasetError(f"{sid}: reviewed 必须为 true（冻结数据集全量人工复核）")
        if not str(s["query"]).strip():
            raise DatasetError(f"{sid}: query 为空")
        keys = s["expect_q_keys"]
        if not isinstance(keys, list) or any(not isinstance(k, str) or not k for k in keys):
            raise DatasetError(f"{sid}: expect_q_keys 必须是非空字符串列表（可为空数组）")
        if kind in NEGATIVE_KINDS:
            if keys:
                raise DatasetError(f"{sid}: 负样本 expect_q_keys 必须为空数组")
            if s["difficulty"] not in DIFFICULTIES:
                raise DatasetError(f"{sid}: 非法 difficulty {s['difficulty']!r}")
            if not str(s["no_answer_reason"]).strip():
                raise DatasetError(f"{sid}: no_answer_reason 为空")
        elif not keys:
            raise DatasetError(f"{sid}: 正样本/变体 expect_q_keys 不能为空")
        tks = s["topic_keys"]
        if not isinstance(tks, list) or not tks or s["topic_key"] not in tks:
            raise DatasetError(f"{sid}: topic_keys 必须非空且包含 topic_key")
        if kind in ("golden_positive", "existing_no_answer"):
            gi = s["golden_index"]
            if not isinstance(gi, int) or gi in golden_indices:
                raise DatasetError(f"{sid}: golden_index 缺失或重复: {gi!r}")
            golden_indices[gi] = s
        if kind == "variant":
            if s["gate_role"] not in GATE_ROLES:
                raise DatasetError(f"{sid}: 非法 gate_role {s['gate_role']!r}")

    # 变体必须挂在存在的 golden 父题上，且与父题同 split、共享证据
    for s in samples:
        if s["kind"] != "variant":
            continue
        parent = golden_indices.get(s["parent_index"])
        if parent is None:
            raise DatasetError(f"{s['sample_id']}: parent_index {s['parent_index']} 无对应 golden")
        if parent["split"] != s["split"]:
            raise DatasetError(f"{s['sample_id']}: 变体与父题 split 不一致")
        if parent["expect_q_keys"] != s["expect_q_keys"]:
            raise DatasetError(f"{s['sample_id']}: 变体 expect_q_keys 与父题不一致")

    # 主题隔离：topic_key 与非空证据不得跨 split
    topic_split: dict[str, str] = {}
    evidence_split: dict[str, str] = {}
    for s in samples:
        for tk in s["topic_keys"]:
            prev = topic_split.setdefault(tk, s["split"])
            if prev != s["split"]:
                raise DatasetError(f"topic_key {tk!r} 跨 split（{prev} / {s['split']}）")
        for k in s["expect_q_keys"]:
            prev = evidence_split.setdefault(k, s["split"])
            if prev != s["split"]:
                raise DatasetError(f"expect_q_key {k!r} 跨 split（{prev} / {s['split']}）")


def _validate_counts(meta: dict, samples: list[dict]) -> None:
    counts = meta.get("counts") or {}
    by_split_kind = Counter((s["split"], s["kind"]) for s in samples)
    expect = {
        "total_base": sum(1 for s in samples if s["kind"] != "variant"),
        "variants_total": sum(1 for s in samples if s["kind"] == "variant"),
        "total_base_calibration": sum(by_split_kind[("calibration", k)] for k in BASE_KINDS),
        "total_base_holdout": sum(by_split_kind[("holdout", k)] for k in BASE_KINDS),
        "variants_calibration": by_split_kind[("calibration", "variant")],
        "variants_holdout": by_split_kind[("holdout", "variant")],
        "golden_relevant_calibration": by_split_kind[("calibration", "golden_positive")],
        "golden_relevant_holdout": by_split_kind[("holdout", "golden_positive")],
        "existing_no_answer_calibration": by_split_kind[("calibration", "existing_no_answer")],
        "existing_no_answer_holdout": by_split_kind[("holdout", "existing_no_answer")],
        "new_negatives_calibration": sum(by_split_kind[("calibration", k)]
                                         for k in ("new_negative_easy", "near_hard_negative")),
        "new_negatives_holdout": sum(by_split_kind[("holdout", k)]
                                     for k in ("new_negative_easy", "near_hard_negative")),
        "retrieval_false_sufficient_hard": sum(
            1 for s in samples if s.get("retrieval_false_sufficient")),
    }
    for key, val in expect.items():
        if counts.get(key) != val:
            raise DatasetError(f"counts.{key}={counts.get(key)!r} 与实际 {val} 不符")


def load_dataset(path: Optional[str | Path] = None, *, verify_hash: bool = True) -> EvalDataset:
    p = Path(path) if path is not None else DEFAULT_DATASET
    if not p.is_file():
        raise DatasetError(f"数据集文件不存在: {p}")
    meta = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or meta.get("schema_version") != "1":
        raise DatasetError("数据集 schema_version 必须是 '1'")
    samples = meta.get("samples")
    _validate_samples(samples)
    _validate_counts(meta, samples)
    if verify_hash:
        declared = meta.get("dataset_sha256")
        actual = canonical_sha256(samples)
        if declared != actual:
            raise DatasetError(
                f"dataset_sha256 不符：声明 {declared}，实算 {actual}（冻结数据被改动？）")
    return EvalDataset(meta, samples, p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="评估数据集加载与统计")
    ap.add_argument("--dataset", default=None, help="数据集 yaml 路径（默认冻结版 v1）")
    ap.add_argument("--split", choices=SPLITS, default=None)
    ap.add_argument("--kind", choices=KINDS, default=None)
    ap.add_argument("--difficulty", choices=DIFFICULTIES, default=None)
    ap.add_argument("--gate-role", choices=GATE_ROLES, default=None)
    ap.add_argument("--base-only", action="store_true")
    ap.add_argument("--variants-only", action="store_true")
    ap.add_argument("--stats", action="store_true", help="只输出统计")
    ap.add_argument("--no-verify-hash", action="store_true")
    args = ap.parse_args(argv)
    try:
        ds = load_dataset(args.dataset, verify_hash=not args.no_verify_hash)
    except DatasetError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    if args.stats:
        print(json.dumps(ds.stats(), ensure_ascii=False, indent=1))
        return 0
    rows = ds.select(split=args.split, kind=args.kind, difficulty=args.difficulty,
                     gate_role=args.gate_role, base_only=args.base_only,
                     variants_only=args.variants_only)
    print(json.dumps({"count": len(rows), "samples": rows}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
