# -*- coding: utf-8 -*-
"""T44 #61：embedding 模型的 artifact 身份——钉住的 revision/sha256 必须与 CI 缓存键一致。"""
import hashlib
from pathlib import Path

from mianjing_kb import embed_questions as eq

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "bge-integration.yml"


def _fake_cache(tmp_path: Path, payload: bytes) -> Path:
    """造一个 fastembed 同构缓存（org 与 MODEL 的 org 不同，靠名字段匹配）。"""
    name = eq.MODEL.partition("/")[2]
    snap = tmp_path / f"models--Qdrant--{name}" / "snapshots" / eq.MODEL_REVISION
    snap.mkdir(parents=True)
    (snap / "model_optimized.onnx").write_bytes(payload)
    return tmp_path


def test_verify_model_artifact_accepts_pinned_hash(tmp_path, monkeypatch):
    payload = b"onnx-weights"
    monkeypatch.setattr(eq, "MODEL_ONNX_SHA256", hashlib.sha256(payload).hexdigest())
    res = eq.verify_model_artifact(_fake_cache(tmp_path, payload))
    assert res["ok"] is True and res["sha256"] == hashlib.sha256(payload).hexdigest()


def test_verify_model_artifact_rejects_swapped_weights(tmp_path, monkeypatch):
    """缓存被换件时不能静默通过：换过的权重算出的向量和库里现存向量不在一个空间。"""
    monkeypatch.setattr(eq, "MODEL_ONNX_SHA256", "0" * 64)
    res = eq.verify_model_artifact(_fake_cache(tmp_path, b"tampered"))
    assert res["ok"] is False and "sha256" in res["reason"]


def test_verify_model_artifact_reports_missing_cache(tmp_path):
    res = eq.verify_model_artifact(tmp_path / "nope")
    assert res["ok"] is False and "没有 onnx" in res["reason"]


def test_ci_cache_key_carries_model_revision():
    """CI 缓存键必须含 revision，否则换了权重仍命中旧缓存（#61 的实际触发面）。"""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert eq.MODEL_REVISION in text
    assert "fastembed-" in text and "${{ env.FASTEMBED_MODEL_REVISION }}" in text
    assert "--verify-model" in text


def test_main_verify_model_exit_codes(tmp_path, monkeypatch):
    payload = b"x"
    monkeypatch.setattr(eq, "MODEL_ONNX_SHA256", hashlib.sha256(payload).hexdigest())
    cache = _fake_cache(tmp_path, payload)
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(cache))
    assert eq.main(["--verify-model"]) == 0
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "empty"))
    assert eq.main(["--verify-model"]) == 3
