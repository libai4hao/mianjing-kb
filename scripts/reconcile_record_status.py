# -*- coding: utf-8 -*-
"""对账 `questions.answer_state` 与 `record_status`（迁移 034 不变式）。

默认只读：统计 `should_be_excluded`（rejected/toc_noise 却仍 active，会被 canonical/频次/检索库当有效题）
与 `excluded_but_state_ok`（已 excluded 但状态不再是噪声，仅报告）。
`--apply`：先拿写锁、热备份，再把前者标成 excluded（幂等；不碰 retired，不复活 excluded）。

用法：
  python scripts/reconcile_record_status.py [--db <kb.sqlite>] [--apply]
退出码：0 一致或已修复；1 只读发现不一致（便于接 CI/门禁）；2 参数/锁/库错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mianjing_kb import answer_state  # noqa: E402
from mianjing_kb.kb import config, db as kbdb, wlock  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="对账 answer_state 与 record_status")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--apply", action="store_true", help="写库（默认只读）")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"数据库不存在：{path}"}, ensure_ascii=False))
        return 2
    lock = nullcontext()
    backup = None
    try:
        if args.apply:
            lock = wlock.write_lock("kb", tool="reconcile_record_status",
                                    build_dir=path.parent, wait_sec=30.0, target=path)
        with lock:
            if args.apply:
                probe = kbdb.connect(path, create=False, readonly=True)
                try:
                    dirty = answer_state.status_inconsistencies(probe)["should_be_excluded"]
                finally:
                    probe.close()
                if dirty:
                    backup = str(kbdb.backup_db(path, label="pre-reconcile-record-status"))
            conn = kbdb.connect(path, create=False, readonly=not args.apply)
            try:
                if args.apply:
                    kbdb.migrate(conn)
                    with conn:
                        res = answer_state.reconcile_record_status(conn, apply=True)
                else:
                    res = answer_state.reconcile_record_status(conn, apply=False)
            finally:
                conn.close()
    except wlock.LockHeld as ex:
        print(json.dumps({"verdict": "ABORT", "why": str(ex)}, ensure_ascii=False, indent=1))
        return 2
    except Exception as ex:  # noqa: BLE001 —— 坏库/权限/备份失败按退出码 2，不冒泡成 1（与"发现脏行"区分）
        print(json.dumps({"verdict": "ABORT",
                          "why": f"{type(ex).__name__}: {ex}"}, ensure_ascii=False, indent=1))
        return 2
    res["db"] = str(path)
    if backup:
        res["backup"] = backup
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if args.apply:
        return 0
    return 1 if res["should_be_excluded"] else 0


if __name__ == "__main__":
    from mianjing_kb.kb.stdio import configure_utf8_stdio

    configure_utf8_stdio()
    sys.exit(main())
