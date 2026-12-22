# -*- coding: utf-8 -*-
"""P1-2 reconcile：convert_log ok 件 vs 20-题库MD 实存 md 逐一对账。

输出路径约定：20-题库MD/<category>/<topic>/<stem>.md（转换时的 category/topic）。
差额归因顺序：
1. 输出在别的主题目录（按 stem 全树搜——转换后被重分类/移动过）
2. 源件退役 superseded（V1.1 乱码替换 / 99 区判重删除等，note 有留痕）
3. 源件在 99 隔离区或删除留痕
4. 源件物理不存在
其余 → 人工核对。

输出：build/reconcile_p12.json + 控制台摘要
"""
import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from mianjing_kb.kb import db, config, status  # noqa: E402

# P1-3 修复（2026-11-17 审核）：原为硬编码绝对路径且定义在 kb import 之前，
# KB_* 环境变量覆盖对本脚本完全失效；统一走 config，换机器不再坏。
BUILD = Path(config.BUILD_DIR)
MD_ROOT = Path(config.QUESTION_MD_DIR)


def _ledger_lookup(sd_pair: dict[tuple[str, str], dict], sd_name: dict[str, list[dict]]):
    """R6-19：台账按 (dir_path, file_name) 匹配，同名不同目录互不覆盖；
    仅当该 file_name 全局只有一条时才退回名字兜底。"""
    def lookup(rel: str) -> dict | None:
        p = Path(rel)
        rec = sd_pair.get((str(p.parent).replace("\\", "/"), p.name))
        if rec:
            return rec
        rows = sd_name.get(p.name)
        return rows[0] if rows and len(rows) == 1 else None
    return lookup


def main(argv=None) -> int:
    # 2026-12-22 评审 P0-6：cli.py 分发时统一 `entry(rest)`，本模块原先 `main()` 无形参，
    # `kb reconcile` 一跑就 TypeError（`python -m mianjing_kb.reconcile` 仍可用，所以长期
    # 没被发现）。这里接住 argv 并交给 argparse：显式传参时未知参数直接报错。
    # 只解析显式传入的 argv：进程内调用 `reconcile.main()`（如 tests/test_readonly_modes.py）
    # 不能去读 sys.argv，否则会把 pytest 的参数当未知参数。
    ap = argparse.ArgumentParser(description="convert_log ok 件 vs 20-题库MD 实存 md 对账")
    if argv is not None:
        ap.parse_args(argv)
    log = json.loads((BUILD / "convert_log.json").read_text(encoding="utf-8"))
    ok = [r for r in log if r.get("ok")]
    actual_paths = {p.relative_to(MD_ROOT).as_posix() for p in MD_ROOT.rglob("*.md")}
    by_stem: dict[str, list[str]] = {}
    for rel in actual_paths:
        by_stem.setdefault(Path(rel).stem, []).append(rel)
    # R6-19：stem 对应多个来源目录时，"别的主题目录有同名 md"不能证明是本件的产物
    stem_src_dirs: dict[str, set[str]] = {}
    for r in ok:
        stem_src_dirs.setdefault(Path(r["rel"]).stem, set()).add(
            str(Path(r["rel"]).parent).replace("\\", "/"))
    conn = db.connect(config.DB_PATH, create=False, readonly=True)
    sd_pair: dict[tuple[str, str], dict] = {}
    sd_name: dict[str, list[dict]] = {}
    for r in conn.execute(
            "SELECT file_name, status, dir_path, note FROM source_documents").fetchall():
        rec = dict(r)
        sd_pair[((r["dir_path"] or "").replace("\\", "/"), r["file_name"])] = rec
        sd_name.setdefault(r["file_name"], []).append(rec)
    ledger_for = _ledger_lookup(sd_pair, sd_name)

    del_log = set()
    try:
        with open(BUILD / "99_deletion_log.csv", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                for k in ("file_name", "文件名", "name", "rel", "path"):
                    v = (row.get(k) or "").strip()
                    if v:
                        del_log.add(Path(v).name)
    except Exception:
        pass

    missing, matched = [], 0
    for r in ok:
        stem = Path(r["rel"]).stem
        expected = f"{r['category']}/{r['topic']}/{stem}.md"
        if expected in actual_paths:
            matched += 1
            continue
        hits = by_stem.get(stem, [])
        if hits and len(stem_src_dirs[stem]) == 1:
            reason = "输出在别的主题目录（转换后被重分类/移动）：" + "; ".join(hits[:2])
        elif hits:
            # R6-19：不同目录同名源共用一个 stem——同名 md 可能是别的源的产物，
            # 不能拿它掩盖本件缺件，交下面台账链归因，兜不住再人工。
            hits = []
        if not hits:
            src_name = Path(r["rel"]).name
            rec = ledger_for(r["rel"])
            if rec and rec["status"] == status.SUPERSEDED:
                reason = f"源件退役 superseded：{(rec['note'] or '')[:90]}"
            elif rec and (rec["dir_path"] or "").startswith("99-重复文件待删"):
                reason = "源件在99隔离区待物理删"
            elif src_name in del_log or stem in del_log:
                reason = "源件在删除留痕（99_deletion_log/origin_deleted）"
            elif not (config.CORPUS_ROOT / r["rel"]).exists():
                reason = "源件物理不存在（已移动/删除）"
            elif by_stem.get(stem):
                reason = ("需人工核对（同名源多目录，stem 命中无法归本件）："
                          + "; ".join(by_stem[stem][:2]))
            else:
                reason = "需人工核对"
        missing.append({"rel": r["rel"], "expected_md": expected, "reason": reason})

    logged_stems = {Path(r["rel"]).stem for r in ok}
    extra = sorted(rel for rel in actual_paths if Path(rel).stem not in logged_stems)

    out = {"ok_in_log": len(ok), "md_files": len(actual_paths),
           "matched_by_path": matched, "missing": missing, "extra_unexpected": extra}
    (BUILD / "reconcile_p12.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"ok_in_log": len(ok), "md_files": len(actual_paths),
                      "matched": matched, "missing": len(missing),
                      "reason_dist": dict(Counter(m["reason"].split("：")[0] for m in missing)),
                      "extra": extra}, ensure_ascii=False, indent=1))
    conn.close()
    return 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio
    configure_utf8_stdio()
    # 2026-12-22 复核 P2-10：显式传 argv——`python -m mianjing_kb.reconcile --xxx` 的参数
    # 不再被静默忽略（进程内 `main()` 调用仍不读 sys.argv，见 main docstring）。
    raise SystemExit(main(sys.argv[1:]))
