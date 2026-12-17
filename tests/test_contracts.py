# -*- coding: utf-8 -*-
"""契约 1–4 正本校验 + 四仓 fixture 互解析（S1）。

- 正本：`docs/contracts/contract-*.schema.json`，`schema_version: "1"`。
- 本仓示例：`docs/contracts/examples/`。
- 兄弟仓 fixture：`kb-tools`、`Infra-work`（localrag）、`mj-chunk-repair`；
  通过 `CONTRACT_REPOS_ROOT` 指定父目录（默认仓库上一级 `vibe-work`），
  兄弟仓不在时（如 CI 单仓检出）该组用例 skip。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CONTRACTS = REPO / "docs" / "contracts"
EXAMPLES = CONTRACTS / "examples"
REPOS_ROOT = Path(os.environ.get("CONTRACT_REPOS_ROOT", str(REPO.parent)))
EXPECTED_VERSION = "1"

SCHEMA_FILES = {
    "1": CONTRACTS / "contract-1-staging.schema.json",
    "2": CONTRACTS / "contract-2-retrieval.schema.json",
    "3": CONTRACTS / "contract-3-answer.schema.json",
    "4": CONTRACTS / "contract-4-import-pack.schema.json",
}
EXAMPLE_FILES = {
    "1": EXAMPLES / "contract1_staging_manifest.jsonl",
    "2": EXAMPLES / "contract2_retrieval.json",
    "3": EXAMPLES / "contract3_answer.json",
    "4": EXAMPLES / "contract4_pack.json",
}


# ---------- 无依赖的最小 JSON Schema 校验器（覆盖本目录 schema 用到的关键字） ----------

def _resolve_ref(ref: str, root: dict) -> dict:
    assert ref.startswith("#/"), f"only local refs supported: {ref}"
    node = root
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _is_type(value, t: str) -> bool:
    if t == "null":
        return value is None
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "string":
        return isinstance(value, str)
    if t == "array":
        return isinstance(value, list)
    if t == "object":
        return isinstance(value, dict)
    raise AssertionError(f"unsupported type keyword: {t}")


def validate(instance, schema: dict, root: dict | None = None, path: str = "$") -> list[str]:
    root = schema if root is None else root
    errors: list[str] = []
    if "$ref" in schema:
        return validate(instance, _resolve_ref(schema["$ref"], root), root, path)
    for sub in schema.get("allOf", []):
        errors += validate(instance, sub, root, path)
    if "oneOf" in schema:
        ok = sum(1 for sub in schema["oneOf"] if not validate(instance, sub, root, path))
        if ok != 1:
            errors.append(f"{path}: expected exactly one oneOf branch, got {ok}")
    if "anyOf" in schema:
        if not any(not validate(instance, sub, root, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: no anyOf branch matched")
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(instance, t) for t in types):
            errors.append(f"{path}: expected type {types}, got {type(instance).__name__}")
            return errors
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum {schema['enum']!r}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors += validate(item, schema["items"], root, f"{path}[{i}]")
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in instance:
                errors += validate(instance[key], sub, root, f"{path}.{key}")
        extra = schema.get("additionalProperties", True)
        if extra is False:
            for key in instance:
                if key not in props:
                    errors.append(f"{path}: unexpected key {key!r}")
        elif isinstance(extra, dict):
            for key, value in instance.items():
                if key not in props:
                    errors += validate(value, extra, root, f"{path}.{key}")
    return errors


def _load_schema(n: str) -> dict:
    return json.loads(SCHEMA_FILES[n].read_text(encoding="utf-8"))


def _load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _load_jsonl(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _canonical_pack_id(ops: list) -> str:
    canon = json.dumps(ops, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ---------- 正本自身 ----------

def test_schemas_are_valid_json_and_pin_schema_version():
    for n, path in SCHEMA_FILES.items():
        schema = _load_json(path)
        assert schema["properties"]["schema_version"]["const"] == EXPECTED_VERSION, path
    for n, path in EXAMPLE_FILES.items():
        assert path.exists(), path


def test_contract1_example_valid_and_semantics():
    schema = _load_schema("1")
    rows = _load_jsonl(EXAMPLE_FILES["1"])
    assert len(rows) >= 3
    for i, row in enumerate(rows):
        assert validate(row, schema) == [], f"contract1 line {i}"
        assert row["schema_version"] == EXPECTED_VERSION
    actions = {r["action"] for r in rows}
    assert {"staged", "renamed", "skipped_duplicate"} <= actions
    staged = [r for r in rows if r["action"] == "staged"]
    dup = [r for r in rows if r["action"] == "skipped_duplicate"]
    assert any(d["sha256"] in {s["sha256"] for s in staged} for d in dup)
    for r in rows:
        if r["action"] == "renamed":
            assert r.get("renamed_from")
        if r.get("assets_dir"):
            assert r["assets_dir"].endswith(".assets")


def test_contract2_example_valid_and_semantics():
    schema = _load_schema("2")
    doc = _load_json(EXAMPLE_FILES["2"])
    assert validate(doc, schema) == []
    assert doc["schema_version"] == EXPECTED_VERSION
    assert doc["max_context_chars"] is None
    assert doc["insufficient"] is False and doc["relevance_checked"] is True
    assert len(doc["contexts"]) >= 2
    assert {c["answer_source"] for c in doc["contexts"]} >= {"", "llm"}


def test_contract3_example_valid_and_semantics():
    schema = _load_schema("3")
    doc = _load_json(EXAMPLE_FILES["3"])
    assert validate(doc, schema) == []
    assert doc["schema_version"] == EXPECTED_VERSION
    assert [c["n"] for c in doc["citations"]] == list(range(1, len(doc["citations"]) + 1))
    sources = {c["answer_source"] for c in doc["citations"]}
    expected_basis = ("source" if sources <= {"", "llm_refused"}
                      else "llm_only" if sources == {"llm"} else "mixed")
    assert doc["answer_basis"] == expected_basis
    assert set(doc["diagnostics"]) >= {"retrieval", "rerank", "budget", "grounding"}


def test_contract4_example_valid_and_semantics():
    schema = _load_schema("4")
    doc = _load_json(EXAMPLE_FILES["4"])
    assert validate(doc, schema) == []
    assert doc["schema_version"] == EXPECTED_VERSION
    assert doc["pack_id"] == _canonical_pack_id(doc["ops"])
    op_ids = [op["op_id"] for op in doc["ops"]]
    assert len(op_ids) == len(set(op_ids))
    assert {op["op"] for op in doc["ops"]} == {"insert", "update", "replace", "split", "retire"}
    for op in doc["ops"]:
        if op["op"] == "retire":
            assert op.get("note")
        else:
            assert op.get("source_batch") in {"mjrepair-fill", "mjrepair-repair"}


# ---------- 四仓 fixture 互解析 ----------

KB_TOOLS_FIXTURE = REPOS_ROOT / "kb-tools" / "tests" / "fixtures" / "contract1_staging_manifest.jsonl"
LOCALRAG_FIXTURES = REPOS_ROOT / "Infra-work" / "tests" / "fixtures" / "contracts"
MJ_FIXTURE = REPOS_ROOT / "mj-chunk-repair" / "tests" / "fixtures" / "contract4_pack.json"


def test_cross_repo_fixtures_are_version_1_and_valid():
    missing = [str(p) for p in (KB_TOOLS_FIXTURE, LOCALRAG_FIXTURES, MJ_FIXTURE) if not p.exists()]
    if missing:
        pytest.skip(f"兄弟仓 fixture 不在当前工作区: {missing}")

    c1 = _load_schema("1")
    rows = _load_jsonl(KB_TOOLS_FIXTURE)
    assert rows and all(r["schema_version"] == EXPECTED_VERSION for r in rows)
    assert all(validate(r, c1) == [] for r in rows)

    c2 = _load_schema("2")
    doc2 = _load_json(LOCALRAG_FIXTURES / "contract2_retrieval.json")
    assert doc2["schema_version"] == EXPECTED_VERSION
    assert validate(doc2, c2) == []

    c3 = _load_schema("3")
    doc3 = _load_json(LOCALRAG_FIXTURES / "contract3_answer.json")
    assert doc3["schema_version"] == EXPECTED_VERSION
    assert validate(doc3, c3) == []

    c4 = _load_schema("4")
    doc4 = _load_json(MJ_FIXTURE)
    assert doc4["schema_version"] == EXPECTED_VERSION
    assert validate(doc4, c4) == []
    assert doc4["pack_id"] == _canonical_pack_id(doc4["ops"])
