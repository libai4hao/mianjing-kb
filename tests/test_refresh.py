# -*- coding: utf-8 -*-
"""refresh 测试：全链路 PASS→原子切换 / 门禁 FAIL→影子删除线上不动 / 向量回填失败→中止。"""
import hashlib
import json
import multiprocessing
import os
import sqlite3
import time as _time
from datetime import datetime
from pathlib import Path

import pytest
from mianjing_kb import refresh as rf  # noqa: E402
from mianjing_kb.kb import config, db as kbdb, wlock  # noqa: E402

REAL_META = config.META_DIR
H1 = "a" * 16


def _hold_kb_lock_for_kill(build_dir, ready, release):
    with wlock.write_lock("kb", tool="refresh", build_dir=build_dir):
        ready.set()
        release.wait(30)


@pytest.fixture()
def mini_env(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    md_dir = corpus / "20-题库MD" / "题库" / "综合"
    src_dir = corpus / "02-Java进阶"
    for d in (build, md_dir, src_dir, corpus / "99-重复文件待删"):
        d.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")
    # 迷你库只有 1 题，跑真实 Golden Query 会因 50 条期望项全缺失而按硬门 FAIL；
    # refresh 链路测试只验证门禁接线，G9 自身行为由 test_golden_gate 单独覆盖。
    monkeypatch.setattr(rf, "g9_golden_queries", lambda _shadow, **_kw: {
        "id": "G9", "name": "Golden Query 检索质量", "level": "硬", "state": "PASS",
        "details": ["stub"], "detail": {}, "sql": "", "fails": []})

    (src_dir / "甲.pdf").write_bytes(b"jia")
    (md_dir / "甲.md").write_text("# 甲\n\n什么是 JVM？", encoding="utf-8")

    # 台账：走 db.connect 完整迁移（build_db SELECT 需要 parent_dir/source_count 列）；
    # 1 classified（有题、源在盘）→ G1-G5 应全过（G4 WARN：影子无向量表）
    kb = kbdb.connect(build / "kb.sqlite")
    kb.execute("INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, "
               "src_path, dir_path, status, batch_id, first_seen_at, last_seen_at, topic) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (H1, H1 + "0" * 48, "甲.pdf", ".pdf", 3, str(src_dir / "甲.pdf"),
                "02-Java进阶", "classified", "t", "now", "now", "JVM"))
    kb.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, conf, q_norm, "
               "q_norm_hash, simhash, span_start, span_end, extracted_at) "
               "VALUES (1, ?, 1, '什么是 JVM？', '答', '八股', 'high', '什么是jvm', 'x', 0, 0, 1, 'now')",
               (H1,))
    kb.commit()

    # 现行线上库（被切换的旧库）：同数据 + 无向量表
    online = sqlite3.connect(build / "面经库.db")
    online.executescript("CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT, "
                         "doc_hash TEXT, mirror_hash TEXT, content TEXT);"
                         "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER, "
                         "q_text TEXT, a_text TEXT, qtype TEXT, conf TEXT, q_norm_hash TEXT, "
                         "topic TEXT, category TEXT);")
    online.execute("INSERT INTO doc_contents (md_rel, doc_hash, mirror_hash, content) VALUES (?,?,?,?)",
                   ("题库/综合/甲.md", H1, "m" * 16, "# 甲"))
    # G10（2026-12-15）：题行必须带 a_text/qtype，否则空答案率 100% 会把硬门打 FAIL
    online.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, qtype, "
                   "q_norm_hash, topic, category) "
                   "VALUES (1, ?, 1, '什么是 JVM？', 'JVM 内存区域。', '八股', 'x', 'JVM', '题库')", (H1,))
    online.commit()
    online.close()

    yield {"build": build, "online": build / "面经库.db"}
    kb.close()


def _fail_gates(_shadow, **_kw):
    return [{"id": "G1", "name": "源-库全覆盖", "level": "硬", "state": "FAIL",
             "fails": [1], "detail": {}, "sql": ""}]


def test_full_path_swap(mini_env):
    assert rf.main([]) == 0
    build = mini_env["build"]
    assert not (build / "面经库_shadow.db").exists()          # 影子已换名
    assert mini_env["online"].exists()
    manifest = json.loads((build / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert "golden" in manifest and "per_query" not in manifest["golden"]
    con = sqlite3.connect(str(mini_env["online"]))
    assert con.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    con.close()
    # 旧库侧车已清（fixture 里 online 从未带侧车，切换后也不应出现）
    assert not Path(str(mini_env["online"]) + "-wal").exists()


def test_swap_only_revalidation_and_accept_reason_updates_manifest(mini_env, monkeypatch):
    """--swap-only 重跑 G9 时必须重新传放行原因；清单 golden 摘要以本次实跑为准。"""
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    calls = []

    def spy(_shadow, **kw):
        calls.append(kw)
        gates = _all_pass(None)
        if kw:                                   # 只给 swap-only 复核调用注入回归失败场景
            for g in gates:
                if g["id"] == "G9":
                    g["detail"] = {"recall_at_5": 0.5, "mode": "kw", "per_query": {"q1": 0.5}}
                    if kw.get("accept_golden_regression"):
                        g["detail"]["regression_accepted"] = kw["accept_golden_regression"]
                    else:
                        g["state"] = "FAIL"
                        g["fails"] = ["均值降幅 10pp"]
        return gates

    monkeypatch.setattr(rf, "run_gates", spy)
    assert rf.main(["--swap-only"]) == 2       # 不重新传原因 → 复核拦下
    assert shadow.exists()
    assert not (mini_env["build"] / "golden_baseline.json").exists()

    reason = "切换嵌入模型，已复核"
    assert rf.main(["--swap-only", "--accept-golden-regression", reason]) == 0
    assert calls[0]["baseline_path"] == mini_env["build"] / "golden_baseline.json"
    assert calls[0]["accept_golden_regression"] == ""
    assert calls[1]["accept_golden_regression"] == reason
    manifest = json.loads((mini_env["build"] / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["golden"]["regression_accepted"] == reason
    base = json.loads((mini_env["build"] / "golden_baseline.json").read_text(encoding="utf-8"))
    assert base["per_query"] == {"q1": 0.5}
    hist = list((mini_env["build"] / rf.GOLDEN_BASELINE_DIR).glob("golden_baseline-*.json"))
    assert len(hist) == 1
    last_log = json.loads((mini_env["build"] / rf.LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
    assert last_log["golden_regression_accepted"] == reason


def test_no_baseline_update_when_post_swap_rolls_back(mini_env, monkeypatch):
    """切换后校验异常回滚时不得重建基线（只有真正 published 才更新）。"""
    build = mini_env["build"]
    base = build / "golden_baseline.json"
    base.write_text('{"sentinel": true}', encoding="utf-8")

    def spy(_shadow, **_kw):
        gates = _all_pass(None)
        for g in gates:
            if g["id"] == "G9":
                g["detail"] = {"recall_at_5": 0.6, "mode": "kw", "per_query": {"q1": 0.6}}
        return gates

    monkeypatch.setattr(rf, "run_gates", spy)
    original = rf._counts

    def fail_after_swap(path):
        if Path(path) == mini_env["online"]:
            raise RuntimeError("injected counts failure after replace")
        return original(path)

    monkeypatch.setattr(rf, "_counts", fail_after_swap)
    assert rf.main([]) == 1
    assert base.read_text(encoding="utf-8") == '{"sentinel": true}'
    assert not (build / rf.GOLDEN_BASELINE_DIR).exists()


def test_main_wires_golden_baseline_history_and_accept_reason(mini_env, monkeypatch):
    """主路径显式传 baseline_path（回归门生效）、发布后写基线+历史；verify_report 复用第一遍门禁。"""
    calls = []

    def spy(shadow, **kw):
        calls.append(kw)
        gates = _all_pass(None)
        for g in gates:
            if g["id"] == "G9":
                detail = {"recall_at_5": 0.6, "mode": "kw", "per_query": {"q1": 0.6}}
                if kw.get("accept_golden_regression"):
                    detail["regression_accepted"] = kw["accept_golden_regression"]
                g["detail"] = detail
                # 模拟真实 G9 在带基线调用时附的无基线快照（verify_report 口径）
                g["_verify_view"] = {**g, "details": ["golden=0.60"],
                                     "detail": {"recall_at_5": 0.6, "mode": "kw"}}
        return gates

    monkeypatch.setattr(rf, "run_gates", spy)
    reason = "切换嵌入模型，已人工复核"
    assert rf.main(["--accept-golden-regression", reason]) == 0
    build = mini_env["build"]
    assert len(calls) == 1                                   # 只对影子跑一遍，切换后复用
    assert calls[0]["baseline_path"] == build / "golden_baseline.json"
    assert calls[0]["accept_golden_regression"] == reason
    base = json.loads((build / "golden_baseline.json").read_text(encoding="utf-8"))
    assert base["per_query"] == {"q1": 0.6}
    assert len(list((build / rf.GOLDEN_BASELINE_DIR).glob("golden_baseline-*.json"))) == 1
    manifest = json.loads((build / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["golden"]["recall_at_5"] == 0.6
    assert "per_query" not in manifest["golden"]
    rep = json.loads((build / "verify_report.json").read_text(encoding="utf-8"))
    g9 = next(g for g in rep["gates_detail"] if g["id"] == "G9")
    assert g9["state"] == "PASS"
    assert "per_query" not in g9["detail"] and "regression_accepted" not in g9["detail"]
    assert not any(str(k).startswith("_") for g in rep["gates_detail"] for k in g)
    last_log = json.loads((build / rf.LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
    assert last_log["golden_regression_accepted"] == reason
    assert last_log["verify_report"]["reused_gates"] is True


def test_accept_flag_without_regression_not_logged(mini_env, monkeypatch):
    """传了 --accept-golden-regression 但 G9 未真的放行时，日志与清单摘要都不记 regression_accepted。"""
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    reason = "只是带上，本次没有回归"
    assert rf.main(["--accept-golden-regression", reason]) == 0
    build = mini_env["build"]
    last_log = json.loads((build / rf.LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
    assert "golden_regression_accepted" not in last_log
    manifest = json.loads((build / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert "regression_accepted" not in manifest["golden"]


def test_swap_writes_verify_report_bound_to_post_swap_files(mini_env):
    """F3：切换 + indexed_at 回写之后再写报告，status 才能判 PASS 而不是恒 STALE。"""
    from mianjing_kb import status as st
    from mianjing_kb import verify_ledger as vl

    assert rf.main([]) == 0
    build = mini_env["build"]
    rep = json.loads((build / "verify_report.json").read_text(encoding="utf-8"))
    ids = rep["summary"]["db_identity"]

    def ident(p: Path) -> dict:
        return vl._db_identity(p)

    for key, path in (("kb", config.DB_PATH), ("out", mini_env["online"])):
        assert ids[key]["size_bytes"] == ident(path)["size_bytes"]
        assert ids[key]["mtime_ns"] == ident(path)["mtime_ns"]
    gate = st._gate_summary(build, ident(config.DB_PATH), ident(mini_env["online"]))
    assert gate["state"] == "PASS" and gate["stale"] is False
    assert (build / "verify_report.md").exists()


def test_stamp_verify_report_reuses_gates_only_when_online_sha_matches(mini_env, monkeypatch):
    """性能评审 P2-2：线上库 sha 与门禁时影子一致则复用第一遍门禁；不一致回退实跑。"""
    calls = []

    def spy(shadow, **kw):
        calls.append(shadow)
        return _all_pass(None)

    monkeypatch.setattr(rf, "run_gates", spy)
    build, online = mini_env["build"], mini_env["online"]
    first = _all_pass(None)
    first[0]["_internal"] = "不得落入 verify_report"
    for g in first:
        if g["id"] == "G9":
            g["details"] = ["regression=accepted"]
            g["detail"] = {"recall_at_5": 0.6, "mode": "kw",
                           "per_query": {"q1": 0.6}, "regression_accepted": "x"}
            g["_verify_view"] = {**g, "details": ["golden=0.60"],
                                 "detail": {"recall_at_5": 0.6, "mode": "kw"}}

    vr = rf._stamp_verify_report(build, online, reuse=(rf._db_sha256(online), first))
    assert vr["verdict"] == "PASS" and vr["reused_gates"] is True and calls == []
    rep = json.loads((build / "verify_report.json").read_text(encoding="utf-8"))
    assert not any(str(k).startswith("_") for g in rep["gates_detail"] for k in g)
    g9 = next(g for g in rep["gates_detail"] if g["id"] == "G9")
    assert g9["state"] == "PASS"
    assert g9["detail"] == {"recall_at_5": 0.6, "mode": "kw"}
    assert g9["details"] == ["golden=0.60"]
    assert (build / "verify_report.md").exists()

    vr2 = rf._stamp_verify_report(build, online, reuse=("0" * 64, first))
    assert vr2["verdict"] == "PASS" and vr2["reused_gates"] is False
    assert calls == [online]                      # sha 不一致 → 对线上库实跑
    rep2 = json.loads((build / "verify_report.json").read_text(encoding="utf-8"))
    assert all("_verify_view" not in g for g in rep2["gates_detail"])


def test_swap_keeps_rollback_snapshot(mini_env):
    """切换前必须留旧库快照，回滚窗口不能靠"再跑一次 refresh"。"""
    assert rf.main([]) == 0
    snaps = list((mini_env["build"] / rf.ROLLBACK_DIR).glob("面经库-*.db"))
    assert len(snaps) == 1
    con = sqlite3.connect(str(snaps[0]))          # 快照本身是可打开的有效库
    assert con.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    con.close()


def test_snapshot_keeps_only_last_n(tmp_path):
    """快照淘汰按文件名时间戳，不看 mtime（copy/恢复会继承旧 mtime，排序会失真）。"""
    online = tmp_path / "面经库.db"
    con = sqlite3.connect(online)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    d = tmp_path / rf.ROLLBACK_DIR
    d.mkdir()
    for i in range(5):
        p = d / f"面经库-2026010{i}-000000.db"
        p.write_bytes(b"old")
        os.utime(p, (1000, 1000))          # 全部同 mtime：只靠名字也能选出最新 3 份
    rf._snapshot_gc(online, keep=3)
    left = sorted(p.name for p in d.glob("面经库-*.db"))
    assert left == ["面经库-20260102-000000.db", "面经库-20260103-000000.db",
                    "面经库-20260104-000000.db"]


def test_snapshot_uses_backup_api_and_sees_wal(tmp_path):
    """快照必须用 backup API：WAL 里已提交未 checkpoint 的数据也要带上（copy2 会丢）。"""
    online = tmp_path / "面经库.db"
    con = sqlite3.connect(online)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE questions(qid INTEGER)")
    con.execute("INSERT INTO questions VALUES (1)")
    con.commit()                            # 连接保持打开，数据可能还在 -wal 里
    snap = rf._snapshot(online)
    con.close()
    assert snap is not None and snap.exists()
    s = sqlite3.connect(snap)
    assert s.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    s.close()


def test_snapshot_failure_leaves_no_partial_file(tmp_path):
    """M7：线上库读不了时，快照必须抛错且不留下半成品（否则 _restore 会拿它覆盖线上）。"""
    online = tmp_path / "面经库.db"
    online.write_bytes(b"not a sqlite database")
    with pytest.raises(Exception):
        rf._snapshot(online)
    d = tmp_path / rf.ROLLBACK_DIR
    assert not list(d.glob("*")), f"快照失败残留了文件：{[p.name for p in d.glob('*')]}"


def test_snapshot_quick_check_failure_cleans_up(tmp_path, monkeypatch):
    """M7：quick_check 不过的"快照"不许留在 rollback/，也不许当成回滚点返回。"""
    online = tmp_path / "面经库.db"
    con = sqlite3.connect(online)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    monkeypatch.setattr(rf, "_quick_check", lambda _p: "malformed")
    with pytest.raises(RuntimeError, match="快照完整性校验失败"):
        rf._snapshot(online)
    d = tmp_path / rf.ROLLBACK_DIR
    assert not list(d.glob("*"))


def test_snapshots_same_microsecond_do_not_overwrite(tmp_path, monkeypatch):
    """P2-04：同一秒（乃至同一微秒）连续生成两个快照不得覆盖前一个回滚点。"""
    online = tmp_path / "面经库.db"
    con = sqlite3.connect(online)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()

    fixed = rf.datetime(2026, 12, 20, 1, 2, 3, 456789)

    class _FrozenDateTime(rf.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(rf, "datetime", _FrozenDateTime)
    s1 = rf._snapshot(online)
    s2 = rf._snapshot(online)
    assert s1 != s2 and s1.exists() and s2.exists()
    assert s1.name == "面经库-20261220-010203-456789.db"
    assert s2.name == "面经库-20261220-010203-456790.db"
    for snap in (s1, s2):
        c = sqlite3.connect(str(snap))
        assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
        c.close()


def test_snapshot_reclaims_crash_leftover_tmp_and_names_in_utc(tmp_path):
    """崩溃残留的 .db.tmp 及其侧车要回收；快照名按 UTC，字典序不被本地时区/夏令时干扰。"""
    from datetime import datetime, timezone
    online = tmp_path / "面经库.db"
    con = sqlite3.connect(online)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    d = tmp_path / rf.ROLLBACK_DIR
    d.mkdir()
    stale_tmp = d / "面经库-20260101-000000-000000.db.tmp"
    stale_wal = d / "面经库-20260101-000000-000000.db.tmp-wal"
    fresh_tmp = d / "面经库-20260101-000000-000001.db.tmp"
    stale_tmp.write_bytes(b"partial")
    stale_wal.write_bytes(b"wal")
    fresh_tmp.write_bytes(b"in-progress")
    old = _time.time() - kbdb.STALE_TMP_AGE_SEC - 60
    os.utime(stale_tmp, (old, old))
    os.utime(stale_wal, (old, old))
    snap = rf._snapshot(online)
    assert snap is not None and snap.exists()
    assert not stale_tmp.exists() and not stale_wal.exists()
    # 龄期未到的临时文件可能属于并发刷新/备份，不能删
    assert fresh_tmp.exists()
    stamp = snap.name.removeprefix("面经库-").removesuffix(".db")
    snap_dt = datetime.strptime(stamp, "%Y%m%d-%H%M%S-%f").replace(tzinfo=timezone.utc)
    delta = abs((datetime.now(timezone.utc) - snap_dt).total_seconds())
    assert delta < 10, f"快照名不像 UTC 当前时间：{snap.name}"


def test_copy_vec_encodes_destination_path(tmp_path):
    """M6：目标路径含空格/`#` 时必须走百分号编码，不能连到另一个文件上。"""
    src = tmp_path / "src.db"
    sqlite3.connect(src).close()                 # 无向量表 → copy_vec 走 absent 分支
    dst_dir = tmp_path / "with space"
    dst_dir.mkdir()
    dst = dst_dir / "面经库 #1.db"
    got = rf.copy_vec(src, dst)
    assert got["kind"] == "absent"
    created = sorted(p.name for p in dst_dir.iterdir())
    assert created == [dst.name], f"路径未编码，SQLite 连到了别的文件：{created}"


def test_gate_fail_keeps_online(mini_env, monkeypatch, capsys):
    online = mini_env["online"]
    before = hashlib.sha256(online.read_bytes()).hexdigest()
    monkeypatch.setattr(rf, "run_gates", _fail_gates)
    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "FAIL"' in out and "线上 面经库.db 未动" in out
    assert hashlib.sha256(online.read_bytes()).hexdigest() == before   # 线上原封不动
    assert not (mini_env["build"] / "面经库_shadow.db").exists()        # 影子已删


def test_vec_error_aborts(mini_env, monkeypatch, capsys):
    online = mini_env["online"]
    before = hashlib.sha256(online.read_bytes()).hexdigest()
    monkeypatch.setattr(rf, "copy_vec", lambda src, dst: {"ok": False, "kind": "boom",
                                                          "detail": "boom"})
    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "ABORT"' in out
    assert hashlib.sha256(online.read_bytes()).hexdigest() == before
    assert not (mini_env["build"] / "面经库_shadow.db").exists()


def test_refresh_auto_reembed_reuses_online_vectors(mini_env, monkeypatch):
    """P1-1 接线：copy_vec 报 vec_set_mismatch 自动重嵌时传 reuse_from=线上库。"""
    import mianjing_kb.embed_questions as E
    calls = []

    def fake_embed(out_db, **kw):
        calls.append(kw)
        return {"vectors": 1}

    monkeypatch.setattr(rf, "copy_vec", lambda src, dst: {
        "ok": False, "kind": "vec_set_mismatch", "detail": "x"})
    monkeypatch.setattr(rf, "check_reembed", lambda shadow, emb: None)
    monkeypatch.setattr(E, "run", fake_embed)
    assert rf.main([]) == 0
    assert calls == [{"reuse_from": mini_env["online"]}]


def test_refresh_reembed_flag_forces_full_rebuild(mini_env, monkeypatch):
    """P1-1 接线：refresh --reembed 必须传 reuse=False，显式要求全量重嵌。"""
    import mianjing_kb.embed_questions as E
    calls = []

    def fake_embed(out_db, **kw):
        calls.append(kw)
        return {"vectors": 1}

    monkeypatch.setattr(rf, "check_reembed", lambda shadow, emb: None)
    monkeypatch.setattr(E, "run", fake_embed)
    assert rf.main(["--reembed"]) == 0
    assert calls == [{"reuse": False}]


def _mk_vec_pair(tmp_path, src_hash: str, dst_hash: str):
    """构造 (现行库, 影子库)：现行带 vec_questions（普通表过存在性检查），两边各一题。"""
    src = tmp_path / "old.db"
    dst = tmp_path / "shadow.db"
    s = sqlite3.connect(src)
    s.executescript("CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_norm_hash TEXT, "
                    "doc_hash TEXT, q_key TEXT);"
                    "CREATE TABLE vec_questions(rowid INTEGER PRIMARY KEY, embedding BLOB, "
                    "topic TEXT, qtype TEXT, difficulty INTEGER, q_key TEXT);"
                    "CREATE TABLE vec_meta(key TEXT PRIMARY KEY, value TEXT);")
    s.execute("INSERT INTO questions VALUES (1, ?, 'h', ?)", (src_hash, src_hash))
    s.execute("INSERT INTO vec_questions VALUES (1, x'00' * 4, 'JVM', '八股', 3, ?)", (src_hash,))
    from mianjing_kb.embed_questions import question_set_hash
    s.execute("INSERT INTO vec_meta VALUES ('question_set_hash', ?)", (question_set_hash(s),))
    s.commit()
    s.close()
    d = sqlite3.connect(dst)
    d.executescript("CREATE TABLE questions(qid INTEGER PRIMARY KEY, q_norm_hash TEXT, "
                    "doc_hash TEXT, q_key TEXT);")
    d.execute("INSERT INTO questions VALUES (1, ?, 'h', ?)", (dst_hash, dst_hash))
    d.commit()
    d.close()
    return src, dst


def test_copy_vec_aborts_on_misaligned_qids(tmp_path):
    """F2/B3：向量按 rowid=qid 拷，现行库题行与影子 qid 对不上（hash 不匹配）→ 拒拷。"""
    src, dst = _mk_vec_pair(tmp_path, src_hash="x", dst_hash="changed")
    out = rf.copy_vec(src, dst)
    assert out["ok"] is False and out["kind"] == "misaligned" and "不匹配" in out["detail"]


def test_copy_vec_qid_missing_in_shadow_aborts(tmp_path):
    """F2/B3：现行库 qid 在影子里不存在（存量库重切续号场景）→ 拒拷。"""
    src, dst = _mk_vec_pair(tmp_path, src_hash="x", dst_hash="x")
    d = sqlite3.connect(dst)
    d.execute("DELETE FROM questions")
    d.commit()
    d.close()
    out = rf.copy_vec(src, dst)
    assert out["ok"] is False and out["kind"] == "misaligned"


def test_copy_vec_rejects_both_null_q_norm_hash(tmp_path):
    """两侧 q_norm_hash 全为空时，COALESCE 对齐校验会假通过——必须显式拒绝。"""
    src, dst = _mk_vec_pair(tmp_path, src_hash="", dst_hash="")
    out = rf.copy_vec(src, dst)
    assert out["ok"] is False and out["kind"] == "null_hash"


def test_copy_vec_rejects_orphan_vectors(tmp_path):
    src, dst = _mk_vec_pair(tmp_path, src_hash="x", dst_hash="x")
    s = sqlite3.connect(src)
    s.execute("INSERT INTO vec_questions VALUES (99, x'00' * 4, 'JVM', '八股', 3, 'x')")   # rowid 99 无对应题
    s.commit()
    s.close()
    out = rf.copy_vec(src, dst)
    assert out["ok"] is False and out["kind"] == "orphan_vectors"


def test_copy_vec_aligned_not_misaligned(tmp_path):
    """对齐通过后不卡在对齐校验（后续成败取决于 sqlite_vec/表结构）。"""
    src, dst = _mk_vec_pair(tmp_path, src_hash="x", dst_hash="x")
    out = rf.copy_vec(src, dst)
    assert out["ok"] is False and out["kind"] in ("no_sqlite_vec", "error")
    assert "对齐" not in out.get("detail", "")


def _all_pass(_shadow, **_kw):
    return [{"id": gid, "name": gid, "level": "硬", "state": "PASS",
             "fails": [], "detail": {}, "sql": ""} for gid in rf.REQUIRED_GATES]


def test_unknown_gate_state_fails(mini_env, monkeypatch, capsys):
    """门禁不是黑名单：G2 返回 'ERROR' 这种未知状态必须判失败，不能放行。"""
    online = mini_env["online"]
    before = hashlib.sha256(online.read_bytes()).hexdigest()
    gates = _all_pass(None)
    gates[1]["state"] = "ERROR"

    monkeypatch.setattr(rf, "run_gates", lambda _s, **_kw: gates)
    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "FAIL"' in out and "未知状态" in out
    assert hashlib.sha256(online.read_bytes()).hexdigest() == before


def test_missing_gate_fails(mini_env, monkeypatch):
    monkeypatch.setattr(rf, "run_gates", lambda _s, **_kw: _all_pass(None)[:3])
    assert rf.main([]) == 1


def test_concurrent_refresh_blocked_by_kb_advisory_lock(mini_env, monkeypatch, capsys, held_lock):
    """并发 refresh 由同一把 kb advisory lock 拦住，不再依赖 O_EXCL refresh.lock。"""
    monkeypatch.setattr(rf, "KB_LOCK_WAIT_SEC", 0)
    with held_lock(mini_env["build"], tool="refresh"):
        assert rf.main([]) == 2
    out = capsys.readouterr().out
    assert "ABORT" in out and "refresh" in out
    assert not (mini_env["build"] / rf.SHADOW_NAME).exists()


def test_legacy_refresh_lock_file_does_not_block(mini_env):
    """旧版异常退出残留的 refresh.lock 只是普通文件，不再阻塞新一轮 refresh。"""
    (mini_env["build"] / "refresh.lock").write_text("99999", encoding="utf-8")
    assert rf.main([]) == 0


def test_killed_process_lock_releases_and_refresh_retries(mini_env, monkeypatch):
    """refresh 持锁进程被强杀后，OS 释放 advisory lock，下一次 refresh 可自动重试成功。"""
    monkeypatch.setattr(rf, "KB_LOCK_WAIT_SEC", 0.1)
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_kb_lock_for_kill,
                       args=(str(mini_env["build"]), ready, release))
    proc.start()
    try:
        assert ready.wait(8), "child did not acquire kb lock in time"
        assert rf.main([]) == 2          # 持锁期间 refresh 被拒
        proc.kill()                      # 模拟任务管理器强制结束
        proc.join(8)
    finally:
        if proc.is_alive():
            release.set()                # 已 terminate 的进程无需再 set（Windows 会卡在 Event）
            proc.join(3)
        if proc.is_alive():
            proc.terminate()
            proc.join(3)
    assert rf.main([]) == 0              # 无残留锁，自动重试成功
    assert not (mini_env["build"] / "refresh.lock").exists()


def test_swap_failure_keeps_shadow_for_retry(mini_env, monkeypatch, capsys):
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    real_replace = rf.os.replace

    def fake(src, dst, *a, **k):
        if Path(dst) == mini_env["online"]:
            raise PermissionError("in use")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(rf.os, "replace", fake)
    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert "--swap-only" in out and "未动" in out
    assert (mini_env["build"] / rf.SHADOW_NAME).exists()      # 影子留着，重试不用重建


@pytest.mark.parametrize("failing_check", ["_counts", "_quick_check"])
def test_post_swap_validation_exception_restores_online_snapshot(
        mini_env, monkeypatch, capsys, failing_check):
    """切换后 counts/quick_check 自身抛异常也必须恢复旧线上库并消费发布授权。"""
    online = mini_env["online"]
    old = sqlite3.connect(str(online))
    old.execute("UPDATE questions SET q_text='OLD_ONLINE_SENTINEL' WHERE qid=1")
    old.commit()
    old.close()

    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "copy_vec", lambda *_args, **_kwargs: {
        "ok": True, "kind": "absent", "detail": "test fixture has no vectors"})
    original = getattr(rf, failing_check)

    def fail_only_after_swap(path):
        if Path(path) == online:
            raise RuntimeError(f"injected {failing_check} failure after replace")
        return original(path)

    monkeypatch.setattr(rf, failing_check, fail_only_after_swap)
    assert rf.main([]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["verdict"] == "ROLLED_BACK"
    assert "已恢复切换前数据库" in output["note"]

    restored = sqlite3.connect(str(online))
    q_text = restored.execute("SELECT q_text FROM questions WHERE qid=1").fetchone()[0]
    restored.close()
    assert q_text == "OLD_ONLINE_SENTINEL"

    manifest = json.loads((mini_env["build"] / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["publish_status"] == "rolled_back"
    assert manifest["publishable"] is False


def test_post_swap_exception_removes_database_when_first_publish_has_no_snapshot(
        mini_env, monkeypatch, capsys):
    """首次发布前没有旧库时，切换后验证异常应恢复为“线上库不存在”。"""
    online = mini_env["online"]
    online.unlink()
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "copy_vec", lambda *_args, **_kwargs: {
        "ok": True, "kind": "absent", "detail": "test fixture has no vectors"})
    original = rf._counts

    def fail_after_swap(path):
        if Path(path) == online:
            raise RuntimeError("injected counts failure on first publish")
        return original(path)

    monkeypatch.setattr(rf, "_counts", fail_after_swap)
    assert rf.main([]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["verdict"] == "ROLLED_BACK"
    assert not online.exists()

    manifest = json.loads((mini_env["build"] / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["publish_status"] == "rolled_back"
    assert manifest["snapshot"] is None


def test_swap_only_rejects_unvalidated_shadow(mini_env):
    """没有发布清单的影子库不能凭"--swap-only"直接上线。"""
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    assert rf.main(["--swap-only"]) == 2
    assert shadow.exists()


def test_swap_only_rejects_tampered_shadow(mini_env):
    """清单存在但影子库 sha256 变了：拒绝切换。"""
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    shadow.write_bytes(shadow.read_bytes() + b"\x00")
    assert rf.main(["--swap-only"]) == 2
    assert shadow.exists()


def test_swap_only_reuses_shadow(mini_env, monkeypatch):
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    assert rf.main(["--swap-only"]) == 0
    assert not shadow.exists()


def test_publish_history_and_consumed_manifest(mini_env):
    """D-31：成功发布后当前授权被消费，历史清单独立保留且可追溯。"""
    assert rf.main([]) == 0
    build = mini_env["build"]
    hist = list((build / rf.PUBLISH_HISTORY_DIR).glob("*.json"))
    assert len(hist) == 1
    m = json.loads(hist[0].read_text(encoding="utf-8"))
    assert m["publish_status"] == "published" and m["publishable"] is False
    assert m["snapshot"] and m["gate_verdict"] == "PASS"

    cur = json.loads((build / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert cur["publish_status"] == "published"
    assert cur["consumed_at"] == cur["published_at"]
    assert cur["publishable"] is False


def test_swap_only_rejects_consumed_manifest(mini_env):
    """D-31：已发布过的当前清单不能再授权另一份影子库。"""
    import shutil
    assert rf.main([]) == 0
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    assert rf.main(["--swap-only"]) == 2
    assert shadow.exists()


def test_publish_history_does_not_authorize_old_shadow(mini_env):
    """D-31：历史文件只做追溯，--swap-only 只认当前清单。"""
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    shadow.write_bytes(shadow.read_bytes() + b"\x00")
    # 历史目录里有本次 build 的凭证，但影子已被篡改；授权校验仍必须失败。
    ok, why = rf._verify_publish_manifest(mini_env["build"], shadow)
    assert not ok and "sha256" in why


def test_sidecar_cleanup_failure_aborts_before_swap(mini_env, monkeypatch, capsys):
    """旧库 -wal 删不掉时必须拒绝切换（评审 H6 改口径）。

    原口径是"os.replace 已成功但 -wal 删不掉 → 报已切换 + warnings"：那正是崩溃窗口本身
    （旧 WAL 挂在新主文件旁）。现在侧车在替换前清，清不掉就不切换——线上原封不动、影子
    留着等 --swap-only 重试，不会出现"已切换却带着旧 WAL"的中间态。
    """
    online = mini_env["online"]
    before = hashlib.sha256(online.read_bytes()).hexdigest()
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    real_unlink = Path.unlink

    def fake(self, *a, **k):
        if str(self).endswith("面经库.db-wal"):
            raise PermissionError("locked sidecar")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", fake)
    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "ABORT"' in out and "locked sidecar" in out and "未动" in out
    assert hashlib.sha256(online.read_bytes()).hexdigest() == before
    assert (mini_env["build"] / rf.SHADOW_NAME).exists()


def test_refuses_when_kb_lock_held_by_other_writer(mini_env, monkeypatch, capsys, held_lock):
    """T15：refresh 与 intake/batch_label 共用写锁；别人持锁就别重建影子库。

    否则 refresh 在切换窗口内别人往线上库写的行会被覆盖掉。
    """
    monkeypatch.setattr(rf, "KB_LOCK_WAIT_SEC", 0)
    with held_lock(mini_env["build"], tool="intake"):
        assert rf.main([]) == 2
    out = capsys.readouterr().out
    assert "ABORT" in out and "intake" in out
    assert not (mini_env["build"] / rf.SHADOW_NAME).exists()  # 没动影子库


def test_log_traceback_writes_dated_file_and_prunes_old(tmp_path):
    """T4：完整栈落按日期日志，30 天前旧日志被清，控制台摘要不含栈。"""
    logs = tmp_path / "logs"
    logs.mkdir()
    stale = logs / "errors-2020-01-01.log"
    stale.write_text("old", encoding="utf-8")
    old_ts = _time.time() - 31 * 86400
    import os as _os
    _os.utime(stale, (old_ts, old_ts))          # 真把 mtime 调旧，才能测到清理
    try:
        raise ValueError("boom-context-marker")
    except ValueError as ex:
        rf.log_traceback(tmp_path, ex, "refresh主流程")
    today = datetime.now().strftime("%Y-%m-%d")
    cur = logs / f"errors-{today}.log"
    assert cur.exists()
    body = cur.read_text(encoding="utf-8")
    assert "ValueError: boom-context-marker" in body
    assert "refresh主流程" in body
    assert "Traceback (most recent call last)" in body
    assert not stale.exists()                   # 30 天前旧日志被清
    cap = logs / "errors-2030-01-01.log"        # 未来文件不动
    cap.write_text("x", encoding="utf-8")
    rf.log_traceback(tmp_path, ValueError("x"), "ctx")
    assert cap.exists()


# ---- 候选 #54/#58（P1-A）：发布凭证绑定非库输入；WAL-only 变更使报告过期 ----

def test_swap_only_rejects_changed_gate_inputs(mini_env, tmp_path, monkeypatch):
    """#54：skip_log 在门禁通过后被改动，--swap-only 不得复用旧 PASS。"""
    import shutil
    # 用临时 meta/，绝不读写仓库真实 meta/skip_log.json（崩溃即丢开发者数据）。
    meta = tmp_path / "meta"
    meta.mkdir()
    skip = meta / "skip_log.json"
    skip.write_text('{"items": []}', encoding="utf-8")
    monkeypatch.setattr(config, "META_DIR", meta)
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    skip.write_text(json.dumps({"items": [
        {"rel": "02-Java进阶/甲.pdf", "reason": "duplicate_of", "target": "x"}]}),
        encoding="utf-8")
    assert rf.main(["--swap-only"]) == 2
    assert shadow.exists()                      # 拒绝切换但影子保留


def test_manifest_records_gate_states_and_inputs(mini_env):
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    m = json.loads((mini_env["build"] / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert set(m["gate_states"]) == set(rf.REQUIRED_GATES)
    assert all(v == "PASS" for v in m["gate_states"].values())
    assert set(m["gate_inputs"]) == {"skip_log", "retire_log", "kb_db"}
    for name, item in m["gate_inputs"].items():
        assert item.get("algorithm") == "sha256", name
        if not item.get("missing"):
            assert len(item["sha256"]) == 64, name


def test_swap_only_rejects_same_size_mtime_content_change(mini_env, tmp_path, monkeypatch):
    """门禁输入内容变了但 size/mtime 保持不变，旧 PASS 也必须拒绝复用。"""
    import shutil
    meta = tmp_path / "meta"
    meta.mkdir()
    monkeypatch.setattr(config, "META_DIR", meta)
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    skip = meta / "skip_log.json"
    payload1 = json.dumps({"items": [
        {"rel": "02-Java进阶/甲.pdf", "reason": "duplicate_of", "target": "x"}]},
        ensure_ascii=False).encode("utf-8")
    payload2 = payload1.replace(b'"x"', b'"y"')  # 同长度，但内部内容不同
    assert len(payload1) == len(payload2) and payload1 != payload2
    skip.write_bytes(payload1)
    st = skip.stat()
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    skip.write_bytes(payload2)
    os.utime(skip, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert rf.main(["--swap-only"]) == 2
    assert shadow.exists()


def test_wal_only_change_marks_report_stale(tmp_path, monkeypatch):
    """#58：WAL 里已提交的变更不改主文件 size/mtime；报告仍须判 STALE/INVALID。"""
    from mianjing_kb import status as ks

    build = tmp_path / "build"
    build.mkdir()
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    path = build / "kb.sqlite"
    writer = sqlite3.connect(str(path))
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t(x)")
    writer.commit()
    # 主文件 checkpoint 一次后固定；之后的提交只进 WAL
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    kb_id = ks._identity(path)
    out_id = ks._identity(build / "missing.db")
    report = {"summary": {"at": "now", "verdict": "PASS", "hard_fail": 0, "gates": {},
                          "db_identity": {"kb": kb_id, "out": out_id}}, "gates_detail": []}
    (build / "verify_report.json").write_text(json.dumps(report), encoding="utf-8")
    assert ks._gate_summary(build, kb_id, out_id)["state"] == "PASS"
    writer.execute("INSERT INTO t VALUES (1)")
    writer.commit()                             # 只写 WAL，不 checkpoint
    cur_id = ks._identity(path)
    assert cur_id["size_bytes"] == kb_id["size_bytes"]      # 主文件确实没变
    assert cur_id.get("sidecars") != kb_id.get("sidecars")  # 但侧车变了
    gates = ks._gate_summary(build, cur_id, out_id)
    assert gates["state"] == "STALE" and gates["effective_verdict"] == "INVALID"
    assert any("侧车" in r for r in gates["stale_reasons"])
    writer.close()


def test_unreadable_db_invalidates_matching_pass_report(tmp_path, monkeypatch):
    """#56：库在盘但只读打开失败时，指纹匹配的 PASS 报告不作数。"""
    from mianjing_kb import status as ks

    build = tmp_path / "build"
    build.mkdir()
    path = build / "kb.sqlite"
    path.write_bytes(b"this is not a sqlite database" * 100)
    kb_id = ks._identity(path)
    out_id = ks._identity(build / "missing.db")
    report = {"summary": {"at": "now", "verdict": "PASS", "hard_fail": 0, "gates": {},
                          "db_identity": {"kb": kb_id, "out": out_id}}, "gates_detail": []}
    (build / "verify_report.json").write_text(json.dumps(report), encoding="utf-8")
    health = {"kb": ks._open_probe(path), "out": ks._open_probe(build / "missing.db")}
    assert health["kb"]["open_ok"] is False
    gates = ks._gate_summary(build, kb_id, out_id, health=health)
    assert gates["state"] == "STALE" and gates["effective_verdict"] == "INVALID"
    assert any("无法只读打开" in r for r in gates["stale_reasons"])


# ---- 候选 #75/#76（P1-B）：发布前影子指纹复核；swap-only 实跑门禁 ----

def test_shadow_swapped_after_manifest_check_is_refused(mini_env, monkeypatch, capsys):
    """#75：清单校验通过后、os.replace 前影子被换件 → 发布前 sha256 复核拦下。"""
    import shutil
    monkeypatch.setattr(rf, "run_gates", _all_pass)   # 隔离 #76 复核，专测换件窗口
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    real_counts = rf._counts

    def swap_after_counts(path):
        out = real_counts(path)
        if Path(path) == shadow and not swap_after_counts.done:
            swap_after_counts.done = True
            # 换件成另一份合法同构 SQLite（quick_check/counts 都过），只有指纹能识破
            other = mini_env["build"] / "other.db"
            con = sqlite3.connect(str(other))
            con.executescript(
                "CREATE TABLE doc_contents(doc_id INTEGER PRIMARY KEY, md_rel TEXT,"
                " doc_hash TEXT, mirror_hash TEXT, content TEXT);"
                "CREATE TABLE questions(qid INTEGER PRIMARY KEY, doc_hash TEXT, seq INTEGER,"
                " q_text TEXT, a_text TEXT, qtype TEXT, conf TEXT, q_norm_hash TEXT,"
                " topic TEXT, category TEXT);"
                "INSERT INTO doc_contents(md_rel, doc_hash, mirror_hash, content)"
                " VALUES('题库/综合/甲.md','x','y','z');"
                "INSERT INTO questions(qid, doc_hash, seq, q_text, q_norm_hash, topic, category)"
                " VALUES(1,'x',1,'伪造题','h','JVM','题库');")
            con.commit()
            con.close()
            shutil.copy2(other, shadow)
        return out

    swap_after_counts.done = False
    monkeypatch.setattr(rf, "_counts", swap_after_counts)
    assert rf.main(["--swap-only"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "ABORT" and "替换" in out["why"]
    # 线上库未被换件
    con = sqlite3.connect(str(mini_env["online"]))
    assert con.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    con.close()


def test_swap_only_reruns_gates_and_rejects_forged_pass(mini_env, monkeypatch, capsys):
    """#76：自洽的伪造 PASS 清单不算数——swap-only 实跑门禁 FAIL 即拒绝。"""
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    monkeypatch.setattr(rf, "run_gates", _fail_gates)
    assert rf.main(["--swap-only"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "ABORT" and "G1" in out["why"]
    assert shadow.exists()                          # 拒绝但影子保留
    con = sqlite3.connect(str(mini_env["online"]))
    assert con.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    con.close()


# ---- 评审 H6：切换前必须先清旧库侧车 ----

def test_swap_clears_old_sidecars_before_replace(mini_env, monkeypatch):
    """H6：旧库侧车必须在 os.replace 之前清掉。

    修复前是先 replace、再 `_remove_sidecars(online)`：替换成功而侧车未清时被 kill/断电，
    旧 -wal 就挂在新主文件旁边，下一次打开会让 SQLite 拿旧 WAL 恢复新库——线上检索库静默
    损坏，而 quick_check/行数比对都在替换之后，救不回这个窗口（_restore 本来就是先删后换）。
    """
    online = mini_env["online"]
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    calls: list[str] = []
    real_rm = rf._remove_sidecars
    real_replace = rf.os.replace

    def spy_rm(path):
        if Path(path) == online:
            calls.append("remove_sidecars")
        return real_rm(path)

    def spy_replace(src, dst, *a, **k):
        if Path(dst) == online:
            calls.append("replace")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(rf, "_remove_sidecars", spy_rm)
    monkeypatch.setattr(rf.os, "replace", spy_replace)
    assert rf.main([]) == 0
    assert calls == ["remove_sidecars", "replace"]      # 修复前是 ["replace", "remove_sidecars"]


def test_swap_refuses_to_strip_sidecars_of_online_db_in_use(mini_env, monkeypatch, capsys):
    """H6 护栏：旧线上库正被读（侧车被占用）时必须拒绝切换——不能"先删侧车、再发现 replace
    失败"，那样会破坏正在被读的线上库。旧库数据必须完好。"""
    online = mini_env["online"]
    holder = sqlite3.connect(str(online))
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA wal_autocheckpoint=0")
    holder.execute("UPDATE questions SET q_text='WAL_ONLY_SENTINEL' WHERE qid=1")
    holder.commit()                       # 连接保持打开：已提交帧可能只在 -wal 里
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    try:
        assert rf.main([]) == 1
        out = capsys.readouterr().out
        assert '"verdict": "ABORT"' in out
        assert holder.execute(
            "SELECT q_text FROM questions WHERE qid=1").fetchone()[0] == "WAL_ONLY_SENTINEL"
    finally:
        holder.close()
    con = sqlite3.connect(str(online))
    assert con.execute("SELECT q_text FROM questions WHERE qid=1").fetchone()[0] == "WAL_ONLY_SENTINEL"
    con.close()


def test_post_swap_verify_fail_is_not_reported_as_pass(mini_env, monkeypatch):
    """2026-12-22 评审 P0-2：切换后实跑门禁 FAIL 不得再报 verdict=PASS + 退出码 0。

    旧实现把 `_stamp_verify_report` 的 FAIL 塞进 summary 后，仍无条件
    `summary.update({"verdict": "PASS"})` 并 `return 0`——自动化只看退出码就会把
    "线上库没过门禁"当成发布成功，而 build/verify_report.json 里写着 FAIL。
    不回滚（切换已完成），但必须非零退出并把清单终态改成 published_verify_failed。
    """
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "_stamp_verify_report", lambda _build, _online, **_kw: {
        "verdict": "FAIL", "hard_fail": ["G1"], "gates": {"G1": "FAIL"},
        "report": "verify_report.json", "elapsed_sec": 0.1})

    assert rf.main([]) == 1
    build = mini_env["build"]
    last_log = json.loads((build / rf.LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
    assert last_log["verdict"] == "VERIFY_FAIL"
    assert last_log["publish_status"] == "published_verify_failed"
    assert "G1" in last_log["note"]
    manifest = json.loads((build / rf.PUBLISH_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["publish_status"] == "published_verify_failed"
    assert manifest["publishable"] is False
    # 同一 build_id 被标两次（pending → published → published_verify_failed），状态迁移要留痕
    assert [h["status"] for h in manifest.get("status_history", [])] == ["pending", "published"]
    # 线上库保持已切换状态（不回滚），但退出码已经把它标成需要人工复核
    assert mini_env["online"].exists()


def test_swap_only_aborts_when_shadow_wal_cannot_be_checkpointed(mini_env, monkeypatch, capsys):
    """2026-12-22 复核 P1-4：--swap-only 必须先 checkpoint 再删影子侧车。

    旧实现直接 `_remove_shadow_sidecars` —— 还没落回主文件的已提交帧会被一起删掉。
    """
    import shutil
    shadow = mini_env["build"] / rf.SHADOW_NAME
    shutil.copy2(mini_env["online"], shadow)
    rf._write_publish_manifest(mini_env["build"], shadow, _all_pass(None))
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "_checkpoint_shadow",
                        lambda _s: "影子库 WAL 正被其他连接占用，checkpoint 未完成")
    before = hashlib.sha256(mini_env["online"].read_bytes()).hexdigest()

    assert rf.main(["--swap-only"]) == 2
    out = capsys.readouterr().out
    assert '"verdict": "ABORT"' in out and "影子库 WAL" in out
    assert hashlib.sha256(mini_env["online"].read_bytes()).hexdigest() == before


def test_checkpoint_shadow_reports_busy_when_reader_holds_wal(tmp_path):
    """2026-12-22 评审 P1-10：影子库 WAL 被别的连接占用时必须报出来。

    旧实现 `PRAGMA wal_checkpoint(TRUNCATE)` 不看返回值：busy 时已提交帧仍留在 -wal，
    主文件并不完整，清单 sha256 却照记不误。
    """
    shadow = tmp_path / "shadow.db"
    writer = sqlite3.connect(str(shadow), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t(x)")
    writer.execute("INSERT INTO t VALUES (1)")
    holder = sqlite3.connect(str(shadow), isolation_level=None)
    holder.execute("BEGIN")
    holder.execute("SELECT * FROM t").fetchall()        # 读者钉住快照
    writer.execute("INSERT INTO t VALUES (2)")           # 新帧留在 WAL
    try:
        assert rf._checkpoint_shadow(shadow) is not None
    finally:
        holder.execute("COMMIT")
        holder.close()
        writer.close()
    assert rf._checkpoint_shadow(shadow) is None          # 读者走了就能落回主文件


def test_write_publish_manifest_refuses_uncheckpointed_shadow(mini_env, monkeypatch):
    """清单的 db_sha256 必须对应"可替换的单文件"：checkpoint 没落干净就不发凭证。"""
    monkeypatch.setattr(rf, "_checkpoint_shadow", lambda _s: "影子库 WAL 正被其他连接占用")
    with pytest.raises(RuntimeError, match="拒绝写发布清单"):
        rf._write_publish_manifest(mini_env["build"], mini_env["build"] / rf.SHADOW_NAME,
                                   _all_pass(None))


def test_main_aborts_when_shadow_wal_cannot_be_checkpointed(mini_env, monkeypatch, capsys):
    """主路径必须在 os.replace 之前收口影子库 WAL；线上库不动。"""
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "_checkpoint_shadow",
                        lambda _s: "影子库 WAL 正被其他连接占用，checkpoint 未完成")
    before = hashlib.sha256(mini_env["online"].read_bytes()).hexdigest()

    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "ABORT"' in out and "影子库 WAL" in out
    assert hashlib.sha256(mini_env["online"].read_bytes()).hexdigest() == before


def test_main_aborts_when_shadow_sidecars_cannot_be_removed(mini_env, monkeypatch, capsys):
    """影子库侧车删不掉时同样拒绝切换（旧实现只有 --swap-only 路径清影子侧车）。"""
    monkeypatch.setattr(rf, "run_gates", _all_pass)
    monkeypatch.setattr(rf, "_remove_shadow_sidecars",
                        lambda _s: ["面经库_shadow.db-wal: PermissionError"])
    before = hashlib.sha256(mini_env["online"].read_bytes()).hexdigest()

    assert rf.main([]) == 1
    out = capsys.readouterr().out
    assert '"verdict": "ABORT"' in out and "影子库侧车删不掉" in out
    assert hashlib.sha256(mini_env["online"].read_bytes()).hexdigest() == before
