# -*- coding: utf-8 -*-
"""代码 ↔ 文档一致性核对：把文档里的断言逐条回到代码/库/报告上验。

和 `doc_audit` 的分工：`doc_audit` 管"文档结构与互相引用"（README 收录、状态头、
迁移区间、命令表），本模块管**数字与状态**——文档里写的读数、facts 分布、门禁标记、
台账条目标题，必须等于库内实况与代码事实。

两种口径：
- 默认（全集）：需要生产库（`KB_BUILD_DIR`），核读数与库内计数；
- `--docs-only`：不碰库，只核代码常量、台账状态、用例事实与"残留旧读数"，
  可放进 CI（`python -m mianjing_kb.consistency_check --docs-only`）。

退出码 0=全部一致，1=有项不一致（打印明细）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

from mianjing_kb.kb import config, db

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
LEDGER = DOCS / "项目审核报告" / "待办清单-2026-11-19.md"
# 认定"已修完"的批次：台账标题必须带【已完成】，且只允许这些条目仍未做
DONE_ITEMS = ["T96", "T98", "T99", "T101", "T102", "T103", "T105", "T106",
              "T109", "T110", "T111", "T112"]
# 旧读数允许出现在"历史对照"行里（→ / §9.x / 存量重跑 / 0.8114 这类时点标记）
HIST_MARKERS = ("→", "修", "§9.", "存量重跑", "第一轮", "时点", "回灌前", "0.8114")


class Checker:
    def __init__(self) -> None:
        self.ok: list[str] = []
        self.bad: list[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        (self.ok if cond else self.bad).append(f"{name} {detail}".strip())


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_script(name: str):
    """按路径加载维护脚本。

    包内不允许 `import scripts.*`：`scripts/` 是维护脚本、依赖 dev extras，
    `test_dependency_manifest` 会把"包依赖 scripts"判成运行期依赖缺失。
    """
    import importlib.util
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_consistency_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_code_and_ledger(c: Checker, docs_only: bool) -> None:
    """不依赖库的部分：代码常量 vs 文档、台账状态、用例事实、残留旧读数。"""
    docs33 = _read(DOCS / "33-代码地图与维护索引-2026-11-19.md")
    docs68 = _read(DOCS / "68-金标口径与外发只读审阅方案-2026-12-14.md")
    ledger = _read(LEDGER)

    # 1 迁移：代码 MIGRATIONS 与 docs/33 声明的区间
    from mianjing_kb.kb import db as kbdb
    versions = [v for v, _ in kbdb.MIGRATIONS]
    c.check("迁移数一致", f"001–{versions[-1][:3]}" in docs33,
            f"代码 {len(versions)} 条 / 末条 {versions[-1]}")

    # 2 枚举：代码 vs CSV 脚本 vs 文档
    from mianjing_kb import batch_label as bl
    gtc = _load_script("golden_todo_csv")
    c.check("verdict 枚举两侧同值", tuple(gtc.VERDICTS) == tuple(bl.GOLDEN_VERDICTS),
            f"{gtc.VERDICTS} vs {bl.GOLDEN_VERDICTS}")
    c.check("docs/68 写明 keep", "keep" in docs68 and "agree|disagree|skip|keep" in docs68)

    # 3 台账状态：本批条目全部【已完成】，且只剩 T107 未做
    heads = {m.group(1): m.group(0) for m in re.finditer(r"^### (T\d+).*$", ledger, re.M)}
    for tid in DONE_ITEMS:
        h = heads.get(tid, "")
        c.check(f"台账 {tid} 已完成", "【已完成】" in h, h[:50] or "无该条目")
    pending = [k for k, v in heads.items() if "【未做】" in v]
    c.check("台账无【未做】条目", not pending, str(pending))
    # T107 是"口径复核后判不成立、不改代码"的收口，不是漏做——必须写明结论
    c.check("T107 口径复核有结论",
            "【已完成】" in heads.get("T107", "") and "不成立" in ledger)
    c.check("台账有第二批落地表", "第二批修复落地" in ledger)

    # 4 用例事实：不要 xfail，本批每条都有对应用例
    t_erf = _read(REPO / "tests/test_ext_review_findings.py")
    c.check("test_ext_review_findings 无 xfail 标记", "pytest.mark.xfail" not in t_erf)
    c.check("十一条各有对应用例", all(k in t_erf for k in [
        "test_redact_covers_aws_presign_and_double_encoding",
        "test_require_remote_budget_ignores_stale_local_flag",
        "test_safe_join_rejects_windows_reserved_names",
        "test_open_verified_rejects_escape_when_root_given",
        "test_lock_dir_refuses_symlinked_locks_dir",
        "test_write_lock_is_reentrant_in_same_thread",
        "test_write_lock_rejects_path_in_name",
        "test_short_location_strips_query_and_truncates",
        "test_num_ctx_only_passed_to_loopback_endpoint",
        "test_git_env_does_not_redirect_scan_scope",
        "test_scan_worktree_skips_symlink"]))

    # 5 残留旧读数：整行判定，带时点标记的历史对照放行
    stale = []
    for p in sorted(DOCS.rglob("*.md")):
        for line in _read(p).splitlines():
            if re.search(r"0\.8171|0\.7826|0\.7565", line) and not any(
                    k in line for k in HIST_MARKERS):
                stale.append(f"{p.name}: {line.strip()[:80]}")
    c.check("无残留旧读数", not stale, "; ".join(stale[:3]))

    # 6 CHANGELOG / README 记了本批
    chg = _read(DOCS / "CHANGELOG.md")
    c.check("CHANGELOG 有本轮节", "十一条修复" in chg and "T96 第二轮扩词重跑" in chg)

    # 7 门禁口径：代码常量 vs 文档门禁表；现行文档不得残留 G9 软门/WARN 旧口径（2026-12-19 评审 P1-3）
    from mianjing_kb import refresh as rf
    from mianjing_kb import verify_ledger as vl
    docs15 = _read(DOCS / "15-检验门禁与线上打标方案-2026-11-17.md")
    docs32 = _read(DOCS / "32-当前口径总表-2026-11-19.md")
    c.check("REQUIRED_GATES 与 ENFORCED_GATES 同源",
            tuple(rf.REQUIRED_GATES) == tuple(vl.ENFORCED_GATES),
            f"{rf.REQUIRED_GATES} vs {vl.ENFORCED_GATES}")
    g9_base = rf._g9_base()
    c.check("G9 代码级别=硬", g9_base.get("level") == "硬", str(g9_base.get("level")))
    c.check("G9 级别/阈值出现在 docs/15 §2 与 docs/32 门禁表",
            f"{rf.GOLDEN_MIN_RECALL:.2f}" in docs15 and f"{rf.GOLDEN_MIN_RECALL:.2f}" in docs32
            and "`golden_regress`" in docs15 and "`golden_regress`" in docs32)
    rows32 = [ln for ln in docs32.splitlines() if ln.lstrip().startswith("|")]
    for gid in rf.REQUIRED_GATES:
        row = next((ln for ln in rows32 if re.match(rf"^\|\s*\**{gid}\**\s*\|", ln)), "")
        c.check(f"docs/32 门禁表 {gid} 标 refresh 执行", "✅" in row and "refresh" in row,
                row[:60] or "无行")
    g9_row32 = next((ln for ln in rows32 if re.match(r"^\|\s*\**G9\**\s*\|", ln)), "")
    c.check("docs/32 G9 行写明硬门与回归门",
            "硬" in g9_row32 and "golden_regress" in g9_row32, g9_row32[:60])
    g9_row15 = next((ln for ln in docs15.splitlines() if re.match(r"^\|\s*\**G9\**\s*\|", ln)), "")
    c.check("docs/15 G9 行写明硬门与回归门",
            "硬" in g9_row15 and "golden_regress" in g9_row15, g9_row15[:60])
    # 现行规格文档不得再写 G9 软门 / WARN / 不单独阻塞（历史时点记录由 docs/71 的"当时"措辞规避）
    spec_docs = ["15-检验门禁与线上打标方案-2026-11-17.md", "19-功能流程图.md",
                 "32-当前口径总表-2026-11-19.md", "33-代码地图与维护索引-2026-11-19.md",
                 "34-关键技术决策ADR-2026-11-19.md", "68-金标口径与外发只读审阅方案-2026-12-14.md",
                 "71-产品需求文档-PRD-2026-12-16.md",
                 "73-切题逐篇重抽与发布护栏-2026-12-17.md", "README.md"]
    stale_g9 = re.compile(
        r"G9[^\n|]{0,40}(?:软门|软告警|WARN|不单独阻塞|不阻断)"
        r"|(?:软门|软告警|WARN)[^\n|]{0,24}G9"
        r"|G9 按既有口径|G9 在 refresh 内为软门")
    hits = []
    # 带日期/实施记录标记的是历史时点事实（当时确是软门），只查现行口径是否残留旧话术
    hist_ok = ("实施记录", "2026-11-19", "2026-12-15", "18:02")
    for name in spec_docs:
        p = DOCS / name
        if not p.is_file():
            continue
        for i, line in enumerate(_read(p).splitlines(), 1):
            if stale_g9.search(line) and not any(k in line for k in hist_ok):
                hits.append(f"{name}:{i}: {line.strip()[:70]}")
    c.check("现行规格文档无 G9 软门/WARN 旧口径", not hits, "; ".join(hits[:4]))
    rf_src = _read(REPO / "mianjing_kb" / "refresh.py")
    c.check("refresh.py 注释无 G9 软门旧口径",
            "G9 软门" not in rf_src and "G9 软告警" not in rf_src)


def _check_db(c: Checker) -> None:
    """依赖生产库的部分：文档读数 vs `label_eval.json` / 库内计数。"""
    build = Path(config.BUILD_DIR)
    evald = json.loads(_read(build / "label_eval.json"))
    detail = evald["detail"]
    docs68 = _read(DOCS / "68-金标口径与外发只读审阅方案-2026-12-14.md")
    docs29 = _read(DOCS / "29-数据基线与统计口径-2026-11-19.md")
    ledger = _read(LEDGER)

    for key in ("topic_acc", "qtype_acc", "difficulty_acc"):
        v = detail[key]
        c.check(f"docs/68 读数 {key}", f"{v:.4f}" in docs68, f"报告 {v}")
        c.check(f"台账读数 {key}", f"{v:.4f}" in ledger, f"报告 {v}")
    c.check("docs/68 区间与报告一致",
            f"{detail['topic_acc_lower95']:.4f}" in docs68
            and f"{detail['topic_acc_upper95']:.4f}" in docs68,
            f"[{detail['topic_acc_lower95']}, {detail['topic_acc_upper95']}]")
    c.check("门禁状态 PASS", '"_state": "PASS"' in json.dumps(evald)
            or '"state": "PASS"' in json.dumps(evald))

    conn = sqlite3.connect(build / "kb.sqlite")
    conn.row_factory = sqlite3.Row
    golden = conn.execute("SELECT COUNT(*) FROM golden_labels").fetchone()[0]
    c.check("docs/68 写的金标条数与库内一致", str(golden) in docs68, str(golden))
    top = conn.execute("SELECT version FROM schema_version ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    # 与代码里的迁移表比对，而不是钉死版本号：钉死意味着每加一条迁移都要手改这里
    latest = db.MIGRATIONS[-1][0]
    c.check("工作库 schema 顶到最新迁移", top == latest, f"{top}（代码 {latest}）")

    # docs/29 §0.2 基线表：读数与 facts 分布必须等于库内实况
    s02 = docs29.split("### 0.2")[1].split("## 1.")[0]
    c.check("docs/29 §0.2 写当前 topic_acc", f"{detail['topic_acc']:.4f}" in s02)
    rows = dict(conn.execute("SELECT source, COUNT(*) FROM label_facts "
                             "GROUP BY source").fetchall())
    c.check("docs/29 facts 分布=库内",
            all(f"{v:,}" in s02 for v in rows.values()), f"库内 {rows}")
    c.check("docs/29 hash_conflict 与报告一致", f"**{detail['hash_conflict']}**" in s02)
    c.check("docs/29 孤儿数一致", f"**{detail['golden_orphan']}**" in s02)
    # 分叉组敏感性（docs/68 §9.9 C）：只在存在分叉组时才有这份读数，且不能替代主读数
    sens = detail.get("topic_acc_sensitivity")
    c.check("分叉组敏感性读数存在或已说明",
            sens is not None or detail["hash_conflict"] == 0,
            json.dumps(sens, ensure_ascii=False)[:80])
    if sens is not None:
        c.check("docs/68 记了敏感性读数", "敏感性" in docs68)
    hr = detail["matrix"].get("HR与求职", {}).get("HR与求职", 0)
    c.check("HR 金标命中数与 docs/68 一致", f"{hr}/16" in docs68, f"矩阵 {hr}")
    c.check("weak_topics 首项是 HR", detail["weak_topics"][0] == "HR与求职",
            str(detail["weak_topics"]))
    conn.close()


def run(docs_only: bool = False) -> dict:
    c = Checker()
    _check_code_and_ledger(c, docs_only)
    if not docs_only:
        _check_db(c)
    return {"ok": c.ok, "bad": c.bad, "docs_only": docs_only}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="consistency_check",
                                 description="代码 ↔ 文档一致性核对")
    ap.add_argument("--docs-only", action="store_true",
                    help="不读库，只核代码常量/台账/用例/旧读数（可进 CI）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)
    res = run(docs_only=args.docs_only)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"通过 {len(res['ok'])} 项")
        for x in res["ok"]:
            print("  [ok]", x)
        if res["bad"]:
            print(f"\n不一致 {len(res['bad'])} 项")
            for x in res["bad"]:
                print("  [!!]", x)
    return 1 if res["bad"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
