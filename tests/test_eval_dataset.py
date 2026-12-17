"""S3a-C 评估数据加载器测试：真实冻结数据集 + 篡改/隔离负例。"""

from __future__ import annotations

import copy
import json

import pytest
import yaml

from mianjing_kb.eval_dataset import (
    DEFAULT_DATASET,
    DatasetError,
    canonical_sha256,
    load_dataset,
)


@pytest.fixture(scope="module")
def ds():
    return load_dataset()


def _write_tmp(tmp_path, meta):
    p = tmp_path / "dataset.yaml"
    p.write_text(yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return p


def _mutated(ds, fn):
    meta = copy.deepcopy(ds.meta)
    fn(meta)
    return meta


# ---------- 真实冻结数据集 ----------

def test_load_real_dataset(ds):
    assert len(ds.samples) == 98
    assert ds.meta["dataset_id"] == f"rag-eval-v{ds.meta['dataset_version']}"
    assert ds.meta["dataset_sha256"] == canonical_sha256(ds.samples)
    assert all(s["reviewed"] is True for s in ds.samples)


def test_base_and_variants_separated(ds):
    assert len(ds.base_samples()) == 86
    assert len(ds.variant_samples()) == 12
    assert len(ds.base_samples(split="calibration")) == 58
    assert len(ds.base_samples(split="holdout")) == 28
    assert len(ds.variant_samples(split="calibration")) == 6
    assert len(ds.variant_samples(split="holdout")) == 6


def test_filters(ds):
    assert len(ds.select(kind="near_hard_negative")) == 12
    assert len(ds.select(kind="new_negative_easy")) == 24
    assert len(ds.select(difficulty="easy", base_only=True)) == 30  # 6 existing + 24 easy
    assert len(ds.select(false_sufficient=True)) == 8
    assert len(ds.select(gate_role="observation")) == 1
    assert len(ds.select(split="calibration", kind="golden_positive")) == 30
    with pytest.raises(ValueError):
        ds.select(base_only=True, variants_only=True)
    with pytest.raises(ValueError):
        ds.select(split="train")


def test_stats(ds):
    st = ds.stats()
    assert st["total"] == 98 and st["base_total"] == 86 and st["variants_total"] == 12
    assert st["base_by_split"] == {"calibration": 58, "holdout": 28}
    assert st["retrieval_false_sufficient"] == 8
    assert st["observation_variants"] == 1


def test_topic_and_evidence_isolation(ds):
    # 加载即校验；这里再显式断言一遍口径
    topic_split, ev_split = {}, {}
    for s in ds.samples:
        for tk in s["topic_keys"]:
            assert topic_split.setdefault(tk, s["split"]) == s["split"]
        for k in s["expect_q_keys"]:
            assert ev_split.setdefault(k, s["split"]) == s["split"]


def test_cli_stats(capsys):
    from mianjing_kb.eval_dataset import main
    assert main(["--stats"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == 98


# ---------- 篡改与隔离负例 ----------

def test_hash_mismatch_rejected(ds, tmp_path):
    meta = _mutated(ds, lambda m: m["samples"][0].__setitem__("query", "被改过的问题"))
    with pytest.raises(DatasetError, match="dataset_sha256"):
        load_dataset(_write_tmp(tmp_path, meta))


def test_unreviewed_rejected(ds, tmp_path):
    def fn(m):
        m["samples"][0]["reviewed"] = False
        m["dataset_sha256"] = canonical_sha256(m["samples"])
    with pytest.raises(DatasetError, match="reviewed"):
        load_dataset(_write_tmp(tmp_path, _mutated(ds, fn)))


def test_negative_with_evidence_rejected(ds, tmp_path):
    def fn(m):
        s = next(x for x in m["samples"] if x["kind"] == "new_negative_easy")
        s["expect_q_keys"] = ["deadbeef:0123456789abcdef"]
        m["dataset_sha256"] = canonical_sha256(m["samples"])
    with pytest.raises(DatasetError, match="负样本"):
        load_dataset(_write_tmp(tmp_path, _mutated(ds, fn)))


def test_cross_split_topic_rejected(ds, tmp_path):
    def fn(m):
        # 把一个 holdout 样本的 topic_key 改成 calibration 已有的主题
        cal_tk = next(x["topic_key"] for x in m["samples"] if x["split"] == "calibration")
        s = next(x for x in m["samples"] if x["split"] == "holdout")
        s["topic_key"] = cal_tk
        s["topic_keys"] = [cal_tk]
        m["dataset_sha256"] = canonical_sha256(m["samples"])
    with pytest.raises(DatasetError, match="跨 split"):
        load_dataset(_write_tmp(tmp_path, _mutated(ds, fn)))


def test_variant_parent_split_mismatch_rejected(ds, tmp_path):
    def fn(m):
        s = next(x for x in m["samples"] if x["kind"] == "variant")
        s["split"] = "holdout" if s["split"] == "calibration" else "calibration"
        m["dataset_sha256"] = canonical_sha256(m["samples"])
        # counts 也会随之不符，但隔离/父题校验先触发
    with pytest.raises(DatasetError):
        load_dataset(_write_tmp(tmp_path, _mutated(ds, fn)))


def test_counts_mismatch_rejected(ds, tmp_path):
    def fn(m):
        m["counts"]["total_base"] = 999
    with pytest.raises(DatasetError, match="counts"):
        load_dataset(_write_tmp(tmp_path, _mutated(ds, fn)))


def test_missing_file_rejected(tmp_path):
    with pytest.raises(DatasetError, match="不存在"):
        load_dataset(tmp_path / "nope.yaml")


def test_default_path_is_frozen_v2():
    assert DEFAULT_DATASET.name == "rag_eval_dataset_v2.yaml"


def test_golden1_reannotated_to_real_evidence(ds):
    """v2.2 重标注：golden#1/var01 期望为 3 条真实证据，页脚坏块不再被引用。"""
    new = {"5f97801529d6416f:2c7446345d90e25f", "26a37758676a1a4d:cdc47877b4511d34",
           "9ba1ff06738998bb:ed0a2895a5cdb98c"}
    for sid in ("golden#1", "var01"):
        s = next(x for x in ds.samples if x["sample_id"] == sid)
        assert set(s["expect_q_keys"]) == new
    assert not any("34cf2454aebfe34d:8b1954aa57287894" in x["expect_q_keys"]
                   for x in ds.samples)
