# -*- coding: utf-8 -*-
"""补答题（迁移 019）：目标筛选、写回留痕、拒答/失败分流。"""
import json
import time

import pytest
from pathlib import Path

from mianjing_kb import answer_backfill as ab
from mianjing_kb import llm_client
from mianjing_kb.kb import config, db, wlock


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "kb.sqlite")
    rows = [
        (1, "什么是 JVM 类加载？", "", "boundary_gap"),
        (2, "Redis 为什么快？", "", "ok"),
        (3, "目录伪题", "", "toc_noise"),
        (4, "短", "", "boundary_gap"),
        (5, "已补过的题", "已有答案", "boundary_gap"),
    ]
    for qid, q, a, st in rows:
        c.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                  "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (qid, f"h{qid}", qid, q, a, st, f"n{qid}", f"h{qid}", 0, 0, 1, "now"))
    c.commit()
    yield c
    c.close()


def test_pick_targets_skips_toc_noise_answered_and_marked(conn):
    got = [q for q, _ in ab.pick_targets(conn)]
    assert got == [1, 4, 2]       # 3 目录伪题、5 已有答案被排除；4 太短留给 run 里筛


def test_pick_targets_includes_unclassified_missing(conn):
    """`missing` 是"未归因的空答案"，补答不该因为它没分类就跳过。"""
    conn.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                 "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                 "VALUES (6,'h6',6,'新抽出来的空答案题','','missing','n6','h6',0,0,1,'now')")
    conn.commit()
    assert 6 in [q for q, _ in ab.pick_targets(conn)]


def test_run_writes_answer_with_provenance(conn, monkeypatch):
    def fake_chat(cfg, system, user, **kw):
        if "Redis" in user:
            return {"text": "NO_ANSWER"}
        return {"text": "类加载分五个阶段。"}
    monkeypatch.setattr(ab.llm_client, "chat", fake_chat)

    res = ab.run(conn, [(1, "什么是 JVM 类加载？"), (2, "Redis 为什么快？")], concurrency=1)
    assert res["answered"] == 1 and res["refused"] == 1
    row = conn.execute("SELECT a_text, answer_source, answer_model, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "类加载分五个阶段。" and row["answer_source"] == "llm_unverified"
    assert row["answer_model"]
    assert row["answer_state"] == "ok"
    refused = conn.execute("SELECT a_text, answer_source, answer_state FROM questions WHERE qid=2").fetchone()
    assert refused["a_text"] == "" and refused["answer_source"] == "llm_refused"
    assert refused["answer_state"] == "ok"


def test_run_treats_sentinel_inside_text_as_refusal(conn, monkeypatch):
    """哨兵写在句中（"…仅输出一行：NO_ANSWER"）也该按拒答处理，不能当答案写库。

    实测命中 qid 218010：模型把"我没法回答"的理由连哨兵一起输出，旧实现只判
    `startswith`，整段说明成了答案。
    """
    monkeypatch.setattr(
        ab.llm_client, "chat",
        lambda *a, **k: {"text": "该文本未提出具体问题，信息不足。仅输出一行：NO_ANSWER"})
    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["answered"] == 0 and res["refused"] == 1
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "llm_refused"


def test_pick_targets_skips_fragment_question(conn):
    """题干碎片不补答：XML 标签残片补出来的答案没有检索意义（实测 216471 一类）。"""
    conn.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                 "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                 "VALUES (7,'h7',7,'<servlet-mapping>','','boundary_gap','n7','h7',0,0,1,'now')")
    conn.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                 "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                 "VALUES (8,'h8',8,'的教育和生长环境)?','','boundary_gap','n8','h8',0,0,1,'now')")
    conn.commit()
    picked = [q for q, _ in ab.pick_targets(conn)]
    assert 7 not in picked and 8 not in picked
    assert 1 in picked                      # 正常题照旧
    kept = [q for q, _ in ab.pick_targets(conn, skip_fragment=False)]
    assert 7 in kept and 8 in kept          # 显式关闭筛选时才选


def test_pick_targets_limit_still_reaches_limit_after_fragment_filter(conn):
    """limit 生效时也要尽量凑满——碎片只在取回的一截里被剔掉，不能把整页让给碎片。"""
    for qid in range(20, 30):
        conn.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                     "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                     "VALUES (?,?,'x','<props>','','boundary_gap',?,?,0,0,1,'now')",
                     (qid, f"h{qid}", f"n{qid}", f"h{qid}"))
    conn.commit()
    got = ab.pick_targets(conn, limit=2)
    assert len(got) == 2 and all(t != "<props>" for _, t in got)


def test_reject_clears_backfill_and_logs_reason(conn):
    """判定不该补答：清正文 + 标 rejected + 写下理由（迁移 029 的 q_reject_log）。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.execute("UPDATE questions SET a_text='原文答案', answer_source='' WHERE qid=2")
    conn.commit()
    res = ab.reject(conn, {1: "事实错误：上市时间", 2: "不该动的有答案题"}, source="test")
    # 守卫生效：qid=2 有原文答案，不被清空，所以只回滚了 1 行（日志照记，便于事后发现误判）
    assert res == {"rejected": 1, "logged": 2}
    row = conn.execute("SELECT a_text, answer_source, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "" and row["answer_state"] == "rejected"
    # 有原文答案的题绝不能被清空——守卫只看"LLM 写的"或"本来就空"
    kept = conn.execute("SELECT a_text FROM questions WHERE qid=2").fetchone()
    assert kept["a_text"] == "原文答案"
    logs = {r[0]: r[1] for r in conn.execute("SELECT qid, reason FROM q_reject_log")}
    assert logs[1] == "事实错误：上市时间"


def test_reject_log_records_q_key_and_q_text(conn):
    """033：驳回日志带 q_key 与题干，重抽换 qid 后理由仍对得上题。"""
    conn.execute("UPDATE questions SET q_key='doc1:hash1', q_text='HashMap 扩容机制？', "
                 "a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    ab.reject(conn, {1: "答非所问"}, source="test")
    row = conn.execute("SELECT q_key, q_text, reason FROM q_reject_log WHERE qid=1").fetchone()
    assert tuple(row) == ("doc1:hash1", "HashMap 扩容机制？", "答非所问")


def test_parse_rejects_accepts_csv_text_and_file(tmp_path):
    assert ab._parse_rejects("1,事实错误, 补充\n2,题干碎片") == {1: "事实错误, 补充", 2: "题干碎片"}
    p = tmp_path / "rej.csv"
    p.write_text("qid,reason\n12,含糊\n", encoding="utf-8")
    assert ab._parse_rejects(str(p)) == {12: "含糊"}   # 表头行不是数字开头 → 跳过


def test_accept_promotes_only_unverified(conn):
    """人工复核把 llm_unverified 转 llm；已确认的、拒答的、原文答案的都不受影响。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.execute("UPDATE questions SET a_text='老答案', answer_source='llm' WHERE qid=2")
    conn.execute("UPDATE questions SET answer_source='llm_refused' WHERE qid=4")
    conn.commit()
    res = ab.accept(conn, [1, 2, 4, 999], confirmer="li")
    assert res == {"requested": 4, "accepted": 1, "not_unverified": 3}
    assert conn.execute("SELECT answer_source FROM questions WHERE qid=1").fetchone()[0] == "llm"
    assert conn.execute("SELECT answer_source FROM questions WHERE qid=4").fetchone()[0] == "llm_refused"


def test_parse_qids_accepts_list_and_file(tmp_path):
    assert ab._parse_qids("216189, 216471,216189") == [216189, 216471]
    p = tmp_path / "review.csv"
    p.write_text("qid,q_text\n12,abc\n34,\"x, y\"\n", encoding="utf-8")
    assert ab._parse_qids(str(p))[:2] == [12, 34]


def test_run_treats_natural_language_refusal_as_refused(conn, monkeypatch):
    """模型没用哨兵、用自然语言说答不了（218010 实况）也不能入库。"""
    monkeypatch.setattr(
        ab.llm_client, "chat",
        lambda *a, **k: {"text": "该文本并非一道完整的面试题，缺乏具体的问题（如“为什么 IO 多路复用快？”）。"
                                 "仅凭这段描述无法确定需要回答的核心知识点，因此无法作答。"})
    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["answered"] == 0 and res["refused"] == 1
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "llm_refused"


def test_run_keeps_normal_answer_mentioning_uncertainty(conn, monkeypatch):
    """正常答案里出现"不确定/信息不足"不能误判成拒答——只认开头 60 字的拒答措辞。"""
    body = ("事务传播行为决定新事务与当前事务的关系，共有 REQUIRED、REQUIRES_NEW、NESTED 等七种。"
            "当存在事务时沿用当前事务；不存在时按配置创建新事务，信息不足时应结合实际场景确认。")
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": body})
    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["answered"] == 1
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == body and row["answer_source"] == "llm_unverified"


def test_run_dry_run_does_not_write(conn, monkeypatch):
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": "答案"})
    ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1, dry_run=True)
    row = conn.execute("SELECT a_text FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == ""


def test_run_does_not_overwrite_answer_filled_after_pick(conn, monkeypatch):
    """P1-2（2026-11-25 review）：选题与写回之间答案被别的工具补上（如 qsalvage 拆分），
    模型答案不得覆盖它，也不改写 answer_source。"""
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": "模型答案"})
    targets = ab.pick_targets(conn)
    conn.execute("UPDATE questions SET a_text='原文拆出的答案' WHERE qid=1")
    conn.commit()
    res = ab.run(conn, targets, concurrency=1)
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "原文拆出的答案" and row["answer_source"] == ""
    assert res["answered"] == 1 and res["written"] == 1
    assert res["guard_skipped"] == 1 and res["error"] == 1


def tmp_file(conn):
    """fixture 的库文件：从已打开的连接上问出来，避免测试自己再拼路径。"""
    return Path(conn.execute("PRAGMA database_list").fetchone()[2])


def test_preview_defaults_to_small_limit_and_rejects_negative(conn, monkeypatch):
    """不写库的预览不写库、不迁移；--limit -1 直接拒绝（SQL 的 LIMIT -1 等于不限制）。"""
    calls = []
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: calls.append(1) or {"text": "答案"})
    db_file = tmp_file(conn)
    assert ab.main(["--db", str(db_file), "--limit", "1"]) == 0
    assert len(calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE answer_source<>''").fetchone()[0] == 0
    with pytest.raises(SystemExit) as exc:
        ab.main(["--db", str(db_file), "--limit", "-1"])
    assert exc.value.code == 2


def test_dry_run_limit_applies_only_when_limit_omitted(conn, monkeypatch):
    """省略 --limit 的预览只调 DRY_RUN_LIMIT 条；显式 --limit 0 才全量预览。"""
    calls = []
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: calls.append(1) or {"text": "答案"})
    for i in range(100, 130):
        conn.execute("INSERT INTO questions (qid, doc_hash, seq, q_text, a_text, answer_state, "
                     "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (i, f"h{i}", i, f"足够长的问题{i}是什么", "", "boundary_gap", f"n{i}",
                      f"h{i}", 0, 0, 1, "now"))
    conn.commit()
    db_file = tmp_file(conn)
    assert ab.main(["--db", str(db_file)]) == 0
    assert len(calls) == ab.DRY_RUN_LIMIT - 1                 # 20 条目标里 1 条太短不送模型
    assert ab.main(["--db", str(db_file), "--limit", "0"]) == 0
    assert len(calls) == (ab.DRY_RUN_LIMIT - 1) + 32          # 全量 33 条目标，同样 1 条太短
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE answer_source<>''").fetchone()[0] == 0


def test_stats_reports_remaining(conn):
    s = ab.stats(conn)
    assert s["todo"] == 3                 # 1/4/2 仍待补；3 目录伪题不计
    assert s["empty_by_source"]["(原文空)"] >= 4


def test_run_does_not_persist_llm_error(conn, monkeypatch):
    """P1-2：单条调用失败不能把题记成终态，否则一次掉线就永久跳过（code review 2026-11-24）。"""
    def boom(*a, **k):
        raise RuntimeError("URLError: connection refused")
    monkeypatch.setattr(ab.llm_client, "chat", boom)

    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["error"] == 1
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["answer_source"] == "" and row["a_text"] == ""
    assert [q for q, _ in ab.pick_targets(conn)][0] == 1      # 仍可被下一轮选中


def test_pick_targets_retries_legacy_llm_error(conn):
    """历史遗留 llm_error 行（旧版本写进去的）也要能重试。"""
    conn.execute("UPDATE questions SET answer_source='llm_error' WHERE qid=2")
    conn.commit()
    assert 2 in [q for q, _ in ab.pick_targets(conn)]


def test_pick_targets_rejects_negative_limit(conn):
    with pytest.raises(ValueError, match="大于等于 0"):
        ab.pick_targets(conn, -1)


def test_apply_holds_custom_db_lock_during_selection_and_model_call(tmp_path, monkeypatch, capsys):
    build = tmp_path / "custom-build"
    build.mkdir()
    path = build / "kb.sqlite"
    monkeypatch.setattr(config, "BUILD_DIR", tmp_path / "other-build")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "other-build" / "kb.sqlite")
    conn = db.connect(path)
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, answer_state, q_norm, "
        "q_norm_hash, simhash, span_start, span_end, extracted_at) "
        "VALUES ('doc',1,'什么是 JVM？','','boundary_gap','jvm','h1',0,0,1,'now')")
    conn.commit()
    conn.close()

    seen = []
    real_pick = ab.pick_targets

    def observe(name, fn):
        def wrapper(*args, **kwargs):
            locked, holder = wlock.inspect_lock(build / "locks" / "kb.lock")
            seen.append((name, locked, (holder or {}).get("tool")))
            return fn(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(ab, "pick_targets", observe("pick", real_pick))
    monkeypatch.setattr(ab.llm_client, "chat",
                        observe("chat", lambda *a, **k: {"text": "模型答案"}))
    assert ab.main(["--db", str(path), "--apply", "--concurrency", "1"]) == 0
    capsys.readouterr()
    assert seen == [(name, True, "answer_backfill") for name in ("pick", "chat")]
    conn = db.connect(path, create=False, readonly=True)
    assert conn.execute("SELECT a_text FROM questions").fetchone()[0] == "模型答案"
    conn.close()


@pytest.mark.parametrize("mutation", ["delete", "question", "source"])
def test_run_does_not_count_stale_target_as_answered(conn, monkeypatch, mutation):
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": "模型答案"})
    if mutation == "delete":
        conn.execute("DELETE FROM questions WHERE qid=1")
    elif mutation == "question":
        conn.execute("UPDATE questions SET q_text='已经变化的题干' WHERE qid=1")
    else:
        conn.execute("UPDATE questions SET answer_source='llm_refused' WHERE qid=1")
    conn.commit()

    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)

    assert res["answered"] == 0 and res["written"] == 0
    assert res["guard_skipped"] == 1 and res["error"] == 1


@pytest.mark.parametrize("extra", [[], ["--stats"], ["--stats", "--apply"]])
def test_read_only_modes_do_not_acquire_write_lock(conn, monkeypatch, extra):
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": "答案"})

    def forbidden(*args, **kwargs):
        raise AssertionError("read-only mode took write lock")

    monkeypatch.setattr(ab.wlock, "write_lock", forbidden)
    assert ab.main(["--db", str(tmp_file(conn)), *extra]) == 0


# ---------- 第六轮审查回归（候选 R6-9/22/32） ----------

def test_truncated_answer_is_error_not_authoritative(conn, monkeypatch):
    """R6-22：finish_reason=length 的半截答案不得以 answer_source='llm' 落库；
    _ask 必须显式抬高 max_tokens（默认 128 装不下 SYSTEM 要求的 150 字）。"""
    seen = {}

    def fake_chat(cfg, system, user, **kw):
        seen.update(kw)
        return {"text": "半截答案被截", "finish_reason": "length",
                "prompt_tokens": 90, "completion_tokens": 128}

    monkeypatch.setattr(ab.llm_client, "chat", fake_chat)
    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["answered"] == 0 and res["error"] >= 1
    assert seen.get("max_tokens", 0) >= 300
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and (row["answer_source"] or "") == ""


def test_truncated_answer_via_max_tokens_also_rejected(conn, monkeypatch):
    """截断信号不止 length：Anthropic/网关报 max_tokens / max_output_tokens 同样是残句。"""
    def fake_chat(cfg, system, user, **kw):
        return {"text": "半截答案", "finish_reason": "max_tokens",
                "prompt_tokens": 90, "completion_tokens": 400}

    monkeypatch.setattr(ab.llm_client, "chat", fake_chat)
    res = ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1)
    assert res["answered"] == 0 and res["error"] >= 1
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and (row["answer_source"] or "") == ""


def test_run_tracks_usage_and_stops_on_budget(conn, monkeypatch):
    """R6-9：付费链路要有 token/费用口径，超预算后不再提交新请求。"""
    calls = []

    def fake_chat(cfg, system, user, **kw):
        calls.append(user)
        time.sleep(0.02)
        return {"text": "答案正文", "prompt_tokens": 500, "completion_tokens": 200}

    monkeypatch.setattr(ab.llm_client, "chat", fake_chat)
    monkeypatch.setattr(ab.llm_client, "resolve_config",
                        lambda: {"model": "m", "price": (1000.0, 1000.0),
                                 "local_endpoint": True, "base": "http://x"})
    res = ab.run(conn, [(i, f"请详解 JVM 内存模型区域{i}") for i in range(1, 6)],
                 concurrency=1, budget=0.0005)   # 单题 (500+200)tok×1000¥/M = 0.0007 > 预算
    assert res["prompt_tokens"] >= 500 and res["est_cost_yuan"] > 0
    assert len(calls) < 5 and res["budget_stopped"] >= 1   # 取消未开跑的排队请求


def test_online_endpoint_requires_budget(conn, monkeypatch):
    """R6-9：在线端点写库补答无 --budget 直接拒跑（整库补答可烧数十元，默认应安全）。"""
    monkeypatch.setattr(ab.llm_client, "resolve_config",
                        lambda: {"model": "m", "price": (1.0, 4.0),
                                 "local_endpoint": False})
    with pytest.raises(llm_client.ConfigError, match="budget"):
        ab.main(["--db", str(tmp_file(conn)), "--apply", "--limit", "2"])


def test_error_log_carries_scrubbed_reason(conn, monkeypatch, tmp_path):
    """R6-32：吞错也要留诊断——失败原因（脱敏后）进 backfill-log。"""
    def boom(cfg, system, user, **kw):
        raise ValueError("status=401 invalid api_key='sk-abcdefghijklmnop1234'")  # privacy-scan: allow 合成假 key，非真实凭据

    monkeypatch.setattr(ab.llm_client, "chat", boom)
    ab.run(conn, [(1, "什么是 JVM 类加载？")], concurrency=1, out_dir=tmp_path / "ob")
    rec = json.loads((tmp_path / "ob" / "backfill-log.jsonl").read_text(encoding="utf-8"))
    assert rec["source"] == "llm_error"
    assert "ValueError" in rec.get("err", "")
    assert "sk-abcdefghijklmnop1234" not in rec.get("err", "")  # privacy-scan: allow 断言合成假 key 被脱敏


def test_online_endpoint_zero_price_cannot_defeat_budget(conn, monkeypatch):
    """R6-47：price 显式 (0,0) 时旧口径能过"--budget 必配"闸，但运行期
    `price != (0,0)` 守卫让封顶永不生效（cost 恒 0）——在线端点价格缺失/
    为 0 等于无法估费，必须拒跑而不是假封顶。"""
    for price in ((0.0, 0.0), None):
        cfg = {"model": "m", "local_endpoint": False}
        if price is not None:
            cfg["price"] = price
        monkeypatch.setattr(ab.llm_client, "resolve_config", lambda c=cfg: c)
        with pytest.raises(llm_client.ConfigError, match="价格"):
            ab.main(["--db", str(tmp_file(conn)), "--apply", "--limit", "2",
                     "--budget", "1"])


# ---------------- P1：非有限价格/预算不得让封顶失效 ----------------
def test_online_endpoint_nan_price_rejected(conn, monkeypatch):
    """P1-2.2：price=(nan,4) 能过旧口径 any(p>0) 闸，但累计 cost 恒 nan、预算永不触发。"""
    cfg = {"model": "m", "local_endpoint": False, "price": (float("nan"), 4.0)}
    monkeypatch.setattr(ab.llm_client, "resolve_config", lambda: cfg)
    with pytest.raises(llm_client.ConfigError, match="价格"):
        ab.main(["--db", str(tmp_file(conn)), "--apply", "--limit", "2", "--budget", "1"])


def test_cli_budget_nan_rejected(conn):
    """--budget nan 在参数层就被拒绝（argparse 的 type=float 本身允许 nan）。"""
    with pytest.raises(SystemExit) as ei:
        ab.main(["--db", str(tmp_file(conn)), "--apply", "--budget", "nan"])
    assert ei.value.code == 2


def test_reject_skips_unknown_qid_and_accept_skips_blank(conn):
    """两个守卫：不存在的 qid 不写孤儿日志；空壳的 llm_unverified 不被转正。"""
    conn.execute("UPDATE questions SET a_text='', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    res = ab.reject(conn, {9999: "库里没这题"})
    assert res == {"rejected": 0, "logged": 0}
    assert conn.execute("SELECT COUNT(*) FROM q_reject_log WHERE qid=9999").fetchone()[0] == 0
    # 空壳转正会逃出 G10「llm_unverified 必须有正文」的硬判据
    assert ab.accept(conn, [1], confirmer="li")["accepted"] == 0
    assert conn.execute("SELECT answer_source FROM questions WHERE qid=1").fetchone()[0] == "llm_unverified"


def test_refusal_strong_phrase_anywhere_in_body():
    """模型先铺垫两句再拒答：措辞落在 60 字之后也要判拒答。"""
    body = ("这个问题需要结合具体场景来看。先说明一下背景：不同版本的实现差异较大，"
            "单看这句话无法给出答案。" + "补充说明。" * 20 + "综合以上，无法作答。")
    assert ab._looks_like_refusal(body)
    # 正常答案末尾写"若信息不足请补充"是给用户的建议，不是拒答
    ok = ("事务传播行为有七种。REQUIRED 沿用当前事务，REQUIRES_NEW 挂起当前事务。"
          "若业务上信息不足，请补充调用链上下文再判断。")
    assert not ab._looks_like_refusal(ok)


def test_reject_log_keeps_multiple_verdicts_for_same_qid(conn):
    """同一题被驳回两次（先驳回、后来放宽再驳回），两条理由都要留下。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm' WHERE qid=1")
    conn.commit()
    ab.reject(conn, {1: "第一次：事实错误"}, source="t1")
    conn.execute("UPDATE questions SET a_text='模型答案2', answer_source='llm' WHERE qid=1")
    conn.commit()
    ab.reject(conn, {1: "第二次：仍然不对"}, source="t2")
    reasons = [r[0] for r in conn.execute(
        "SELECT reason FROM q_reject_log WHERE qid=1 ORDER BY created_at").fetchall()]
    assert reasons == ["第一次：事实错误", "第二次：仍然不对"]


def test_pick_by_qids_bypasses_length_but_keeps_guards(conn):
    """--qids 点名可以补短题干，但已被驳回/非空的题不能被点回来。"""
    conn.execute("UPDATE questions SET q_text='自我介绍' WHERE qid=1")
    conn.execute("UPDATE questions SET q_text='受众分析', answer_state='rejected' WHERE qid=2")
    conn.execute("UPDATE questions SET a_text='有原文答案' WHERE qid=3")
    conn.commit()
    picked, blocked = ab.pick_by_qids(conn, [1, 2, 3])
    assert [q for q, _ in picked] == [1]
    assert blocked["not_empty_or_settled"] == [2, 3]
    # 碎片仍然被挡
    conn.execute("UPDATE questions SET q_text='</list>' WHERE qid=1")
    conn.commit()
    picked, blocked = ab.pick_by_qids(conn, [1])
    assert picked == [] and "xml_tag_only" in blocked


def test_reject_treats_whitespace_only_answer_as_empty(conn):
    """`a_text='\r'` 只含空白：判空要走 ANSWER_BLANK_SQL，否则要点句被守卫挡下、状态改不成 rejected。"""
    conn.execute("UPDATE questions SET a_text='\r', answer_source='' WHERE qid=1")
    conn.commit()
    res = ab.reject(conn, {1: "答案小标题不是题干"}, source="t")
    assert res == {"rejected": 1, "logged": 1}
    row = conn.execute("SELECT a_text, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_state"] == "rejected"


def test_accept_records_who_confirmed(conn):
    """迁移 030：转正要留下"谁在哪一刻背的书"，只改来源等于复核不可审计。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    assert ab.accept(conn, [1], confirmer="li@review-20261215")["accepted"] == 1
    row = conn.execute("SELECT answer_source, answer_confirmed_at, answer_confirmer "
                       "FROM questions WHERE qid=1").fetchone()
    assert row["answer_source"] == "llm"
    assert row["answer_confirmed_at"] and row["answer_confirmer"] == "li@review-20261215"


def test_reject_keeps_previous_confirmation_as_history(conn):
    """驳回后答案失效由 answer_state 表达；背书字段保留为最近一次确认的历史，便于审计追溯。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    ab.accept(conn, [1], confirmer="li")
    ab.reject(conn, {1: "事实错误"}, source="t")
    row = conn.execute("SELECT answer_source, answer_state, answer_confirmed_at, answer_confirmer "
                       "FROM questions WHERE qid=1").fetchone()
    assert row["answer_source"] == ""
    assert row["answer_state"] == "rejected"
    assert row["answer_confirmed_at"] and row["answer_confirmer"] == "li"


def test_reject_allow_source_answer_clears_original_answer_question(conn):
    """显式清理通道：缺标签池里带原文答案的非问题（答案小标题等）可被人工驳回。"""
    conn.execute("UPDATE questions SET a_text='原文答案', answer_source='' WHERE qid=1")
    conn.commit()
    denied = ab.reject(conn, {1: "默认守卫不动原文答案"}, source="test")
    assert denied == {"rejected": 0, "logged": 1}
    assert conn.execute("SELECT a_text FROM questions WHERE qid=1").fetchone()[0] == "原文答案"
    res = ab.reject(conn, {1: "答案小标题，非问题"}, source="test", allow_source_answer=True)
    assert res == {"rejected": 1, "logged": 1}
    row = conn.execute("SELECT a_text, answer_source, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "" and row["answer_state"] == "rejected"


def test_cli_allow_source_answer_previews_by_default_and_applies_with_flag(conn, tmp_path, capsys):
    """--allow-source-answer 默认只预览不写库；加 --apply 后才真正清空原文答案。"""
    conn.execute("UPDATE questions SET a_text='原文答案', answer_source='' WHERE qid=1")
    conn.commit()
    db_file = tmp_file(conn)
    args = ["--db", str(db_file), "--reject", "1,答案小标题，非问题",
            "--source", "test", "--allow-source-answer"]
    assert ab.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["apply"] is False and preview["source_answer"] == 1
    assert preview["sample"][0]["qid"] == 1
    row = conn.execute("SELECT a_text, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "原文答案" and row["answer_state"] == "boundary_gap"
    assert ab.main([*args, "--apply"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"rejected": 1, "logged": 1}
    row = conn.execute("SELECT a_text, answer_source, answer_state FROM questions WHERE qid=1").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "" and row["answer_state"] == "rejected"


def test_run_refusal_keeps_answer_state(conn, monkeypatch):
    """拒答不写答案，也不能把状态改成 ok（避免空答案伪装成已作答）。"""
    conn.execute("UPDATE questions SET answer_state='boundary_gap' WHERE qid=2")
    conn.commit()
    monkeypatch.setattr(ab.llm_client, "chat", lambda *a, **k: {"text": "NO_ANSWER"})
    ab.run(conn, [(2, "Redis 为什么快？")], concurrency=1)
    row = conn.execute("SELECT a_text, answer_source, answer_state FROM questions WHERE qid=2").fetchone()
    assert row["a_text"] == "" and row["answer_source"] == "llm_refused"
    assert row["answer_state"] == "boundary_gap"


# ---------- 2026-12-22 第三批：人工背书主体必须显式且可归因 ----------

def test_accept_requires_explicit_confirmer(conn):
    """没有 confirmer 就不许转正——`answer_source=llm` 意味着"人工复核通过"。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    with pytest.raises(ValueError, match="为空"):
        ab.accept(conn, [1])
    for placeholder in ("human", "unattributed", "assistant-review"):
        with pytest.raises(ValueError, match="不可归因"):
            ab.accept(conn, [1], confirmer=placeholder)
    # 仍然停在 llm_unverified，没被"无人认领的复核"转正
    assert conn.execute("SELECT answer_source FROM questions WHERE qid=1").fetchone()[0] == "llm_unverified"


def test_cli_accept_without_confirmer_is_rejected(conn, monkeypatch):
    """CLI 层同样拒绝（退出码 2），不再回落 git config user.name。"""
    conn.execute("UPDATE questions SET a_text='模型答案', answer_source='llm_unverified' WHERE qid=1")
    conn.commit()
    path = tmp_file(conn)
    with pytest.raises(SystemExit) as exc:
        ab.main(["--db", str(path), "--accept", "1"])
    assert exc.value.code == 2
    assert conn.execute("SELECT answer_source FROM questions WHERE qid=1").fetchone()[0] == "llm_unverified"
