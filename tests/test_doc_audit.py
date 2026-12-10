# -*- coding: utf-8 -*-
"""`doc_audit` 的回归测试（评审 M20 的"零测试"部分 + M11 的新检查）。

真实仓库只需断言"当前一致"，漂移检测用最小临时仓库手工造——
不复制整个 docs（近 1 MB），只放被检查的那几份。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from mianjing_kb import doc_audit
from mianjing_kb.kb import db as kbdb
from mianjing_kb.kb import status

REPO = Path(__file__).resolve().parents[1]
NEEDED_CODE = ("verify_ledger.py", "refresh.py")


def _mini_repo(tmp_path: Path) -> Path:
    """最小仓库：只抄被 check_repo 读取的文件，其余空着。"""
    repo = tmp_path / "repo"
    (repo / "meta" / "schema").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "mianjing_kb").mkdir()
    shutil.copy(REPO / "meta" / "schema" / "001_init.sql", repo / "meta" / "schema")
    for name in NEEDED_CODE:
        shutil.copy(REPO / "mianjing_kb" / name, repo / "mianjing_kb")
    for name in ("19-功能流程图.md", "03-未分类文档入库方案.md",
                 "15-检验门禁与线上打标方案-2026-11-17.md",
                 "33-代码地图与维护索引-2026-11-19.md", "README.md"):
        shutil.copy(REPO / "docs" / name, repo / "docs")
    return repo


def test_real_repo_passes():
    """仓库当前状态必须通过——CI 已在跑这一步，这里再钉一层，防止退回。"""
    res = doc_audit.check_repo(REPO)
    assert res["ok"], res["issues"]


def test_migration_range_uses_code_as_source_of_truth(tmp_path):
    repo = _mini_repo(tmp_path)
    doc33 = repo / "docs" / "33-代码地图与维护索引-2026-11-19.md"
    text = doc33.read_text(encoding="utf-8")
    last = kbdb.MIGRATIONS[-1][0].split("_", 1)[0]
    stale = "001–021" if last != "021" else "001–020"
    doc33.write_text(text.replace(f"迁移 `001–{last}`", f"迁移 `{stale}`"), encoding="utf-8")

    kinds = {it["kind"] for it in doc_audit.check_repo(repo)["issues"]}
    assert "migration_range_stale" in kinds


def test_schema_sql_outside_migrations_is_flagged(tmp_path):
    repo = _mini_repo(tmp_path)
    (repo / "meta" / "schema" / "099_ghost.sql").write_text("-- 孤儿\n", encoding="utf-8")
    issues = doc_audit.check_repo(repo)["issues"]
    assert {"kind": "schema_file_not_in_migrations", "file": "099_ghost.sql"} in issues


def test_status_enum_mismatch_is_flagged(tmp_path):
    repo = _mini_repo(tmp_path)
    p = repo / "meta" / "schema" / "001_init.sql"
    p.write_text(p.read_text(encoding="utf-8").replace("'superseded'", "'retired'"),
                 encoding="utf-8")
    issues = doc_audit.check_repo(repo)["issues"]
    assert any(it["kind"] == "status_enum_mismatch" for it in issues)


def test_cli_commands_match_docs33_table():
    """M20：`cli.COMMANDS` 与 docs/33 §3 命令表必须一一对应。"""
    from mianjing_kb import cli

    doc = (REPO / "docs" / "33-代码地图与维护索引-2026-11-19.md").read_text(encoding="utf-8")
    body = doc.split("## 3. 入口与 CLI 命令", 1)[1].split("## 4.", 1)[0]
    assert set(doc_audit.CMD_ROW_RE.findall(body)) == set(cli.COMMANDS)


def test_missing_command_row_is_flagged(tmp_path):
    repo = _mini_repo(tmp_path)
    doc33 = repo / "docs" / "33-代码地图与维护索引-2026-11-19.md"
    text = doc33.read_text(encoding="utf-8")
    doc33.write_text(text.replace("| 维护 | `status` | `status.py` |\n", ""), encoding="utf-8")
    kinds = {it["kind"] for it in doc_audit.check_repo(repo)["issues"]}
    assert "cli_command_not_in_docs33" in kinds


def test_status_schema_parser_reads_check_enum():
    text = (REPO / "meta" / "schema" / "001_init.sql").read_text(encoding="utf-8")
    assert doc_audit.status_schema(text) == set(status.ALL)


def test_migration_range_regex_matches_forms():
    for text in ("迁移 `001–022`", "迁移 `001-022`"):
        m = doc_audit.MIGRATION_RANGE_RE.search(text)
        assert m and m.group(1) == "022"


@pytest.mark.parametrize("version", [v for v, _fn in kbdb.MIGRATIONS])
def test_every_migration_has_callable(version):
    fns = dict(kbdb.MIGRATIONS)
    assert callable(fns[version])
