# -*- coding: utf-8 -*-
"""冻结评测数据集清单：哈希与元数据必须和仓库文件一致（改动须发布新版本）。"""
import hashlib
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "eval" / "datasets" / "manifest.json"
REQUIRED = {"dataset_id", "dataset_version", "kind", "status", "frozen_at",
            "path", "schema_version", "hash_algorithm", "sha256", "size_bytes"}


def _load():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_frozen_dataset_manifest_matches_files():
    data = _load()
    assert data["kind"] == "eval_dataset_manifest"
    datasets = data["datasets"]
    assert datasets
    for key, rec in datasets.items():
        assert REQUIRED <= set(rec), key
        assert rec["dataset_id"] == key and rec["status"] == "frozen"
        assert rec["hash_algorithm"] == "sha256"
        p = REPO_ROOT / rec["path"]
        assert p.exists(), rec["path"]
        raw = p.read_bytes()
        assert len(raw) == rec["size_bytes"], key
        assert hashlib.sha256(raw).hexdigest() == rec["sha256"], (
            f"{key} 内容变了；冻结数据集不可原地修改，请发布新版本并更新清单")


def test_frozen_dataset_paths_are_unique_and_inside_eval():
    datasets = _load()["datasets"]
    paths = [rec["path"] for rec in datasets.values()]
    assert len(paths) == len(set(paths))
    assert all(p.startswith("eval/") for p in paths)
