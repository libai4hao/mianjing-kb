# -*- coding: utf-8 -*-
"""extract（P1-1 题块落表）回归测试：临时语料 + 临时库，端到端。"""
import json
from pathlib import Path

import pytest

from mianjing_kb import extract
from mianjing_kb.kb import config, events


@pytest.fixture()
def tmp_env(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    build = corpus / "21-面经数据库" / "build"
    build.mkdir(parents=True)
    monkeypatch.setattr(config, "CORPUS_ROOT", corpus)
    monkeypatch.setattr(config, "BUILD_DIR", build)
    monkeypatch.setattr(config, "DB_PATH", build / "kb.sqlite")
    monkeypatch.setattr(config, "QUESTION_MD_DIR", corpus / "20-题库MD")
    (corpus / "20-题库MD").mkdir()
    from mianjing_kb.kb import db as kbdb
    conn = kbdb.connect(build / "kb.sqlite")   # 完整迁移（001-007，与生产 connect 同路径）
    yield corpus, conn
    conn.close()


def _seed_doc(conn, corpus: Path, name: str, text: str):
    import hashlib
    raw = text.encode("utf-8")
    p = corpus / name
    p.write_text(text, encoding="utf-8")
    h = hashlib.sha256(raw).hexdigest()[:16]
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (h, h, name, ".md", len(raw), str(p), "", "classified", "t", "now", "now"))
    conn.commit()
    return h, p


MD_A = """# 面试整理

1. 什么是 Redis 持久化？

RDB 快照与 AOF 日志两种方式。

2. Redis 为什么这么快？

纯内存操作加 IO 多路复用，单线程模型避免了锁竞争，减少了上下文切换开销。
"""

MD_B = """# 另一份资料

1、请简单介绍一下自己？

我有三年后端经验，主要负责订单与支付系统的服务端开发，熟悉高并发场景下的缓存与消息队列落地实践。

2、什么是 Redis 持久化？

同前一份，RDB 与 AOF。RDB 按策略定期落盘快照，AOF 追加写命令日志，重启时回放恢复数据。
"""


def test_extract_end_to_end(tmp_env):
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "b.md", MD_B)
    rows1 = extract.extract_doc(h1, corpus / "a.md")
    rows2 = extract.extract_doc(h2, corpus / "b.md")
    # a.md：2 题号题；b.md：2 题号题
    assert [r["seq"] for r in rows1] == [1, 2]
    assert len(rows2) == 2
    assert all(r["conf"] == "high" for r in rows1)
    assert rows1[0]["qtype"] in ("八股", "场景")
    # 落库 + 频次视图：两份文档都有"什么是 Redis 持久化"→ n_distinct_docs=2
    extract.store(conn, h1, rows1)
    extract.store(conn, h2, rows2)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    assert n == 4
    freq = conn.execute(
        "SELECT sample_q, n_distinct_docs FROM question_freq ORDER BY n_distinct_docs DESC").fetchall()
    assert len(freq) >= 1 and freq[0]["n_distinct_docs"] == 2
    assert "持久化" in freq[0]["sample_q"]
    # 幂等：重跑同 doc 不翻倍
    extract.store(conn, h1, rows1)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 4


def test_store_reattaches_label_facts(tmp_env):
    """B1 修复：重切（删了重插，qid 变）后按 q_norm_hash 重挂 label_facts 里的打标。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    rows1 = extract.extract_doc(h1, corpus / "a.md")
    n = extract.store(conn, h1, rows1)
    conn.commit()
    assert n == 0                                       # 首次落表无事实可挂
    q = conn.execute("SELECT qid, q_norm_hash FROM questions WHERE doc_hash=?", (h1,)).fetchone()
    conn.execute("INSERT INTO label_facts (q_norm_hash, topic, qtype, difficulty, tags, merged_at) "
                 "VALUES (?,?,?,?,?,?)", (q["q_norm_hash"], "Redis", "八股", 3, '["缓存"]', "now"))
    conn.commit()
    old_qid = q["qid"]
    # 模拟全量重切：同 doc 再 store（DELETE+INSERT，qid 换新，q_norm_hash 不变）
    n2 = extract.store(conn, h1, rows1)
    conn.commit()
    assert n2 == 1                                      # 重挂 1 题
    row = conn.execute("SELECT qid, topic, qtype, difficulty, tags FROM questions "
                       "WHERE doc_hash=?", (h1,)).fetchone()
    assert row["qid"] != old_qid                        # qid 确实漂移（B1 根因）
    assert row["topic"] == "Redis" and row["qtype"] == "八股"
    assert row["difficulty"] == 3 and row["tags"] == '["缓存"]'


def test_store_keeps_inherited_labels_when_label_facts_is_null(tmp_env):
    """label_facts 的 NULL 不得清掉已继承的治理值。

    `qtype` 早就用了 COALESCE，difficulty/tags 却直接覆盖：label_facts 里该 hash 只补了
    topic/qtype（difficulty、tags 留空）时，重切会把题目上已有的值抹成 NULL。
    `batch_label` 自己的 UPDATE 对这几列都 COALESCE，口径必须一致。
    """
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    rows1 = extract.extract_doc(h1, corpus / "a.md")
    extract.store(conn, h1, rows1)
    conn.commit()
    q = conn.execute("SELECT qid, q_norm_hash FROM questions WHERE doc_hash=? "
                     "ORDER BY seq LIMIT 1", (h1,)).fetchone()
    conn.execute("UPDATE questions SET topic=?, difficulty=?, tags=? WHERE qid=?",
                 ("旧主题", 3, '["缓存"]', q["qid"]))
    conn.execute("INSERT INTO label_facts (q_norm_hash, topic, qtype, difficulty, tags, merged_at) "
                 "VALUES (?,?,?,?,?,?)", (q["q_norm_hash"], "Redis", "八股", None, None, "now"))
    conn.commit()

    extract.store(conn, h1, rows1)
    conn.commit()

    row = conn.execute("SELECT topic, qtype, difficulty, tags FROM questions WHERE doc_hash=? "
                       "ORDER BY seq LIMIT 1", (h1,)).fetchone()
    assert row["topic"] == "Redis"            # label_facts 有值 → 覆盖
    assert row["qtype"] == "八股"
    assert row["difficulty"] == 3, row["difficulty"]      # label_facts 为 NULL → 保留原值
    assert row["tags"] == '["缓存"]', row["tags"]


def test_store_keeps_inherited_value_when_label_facts_field_is_empty(tmp_env):
    """label_facts 的空串/空数组等于"没打这个字段"，不得覆盖题目上已有的治理值。

    COALESCE 只挡 NULL：`qtype=''`、`tags='[]'` 这类占位值仍会抹掉已有值。四个字段
    统一成 NULLIF + COALESCE 后，空占位与 NULL 同待遇。
    """
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    rows1 = extract.extract_doc(h1, corpus / "a.md")
    extract.store(conn, h1, rows1)
    conn.commit()
    q = conn.execute("SELECT qid, q_norm_hash FROM questions WHERE doc_hash=? "
                     "ORDER BY seq LIMIT 1", (h1,)).fetchone()
    conn.execute("UPDATE questions SET topic=?, qtype=?, difficulty=?, tags=? WHERE qid=?",
                 ("旧主题", "算法", 4, '["并发"]', q["qid"]))
    conn.execute("INSERT INTO label_facts (q_norm_hash, topic, qtype, difficulty, tags, merged_at) "
                 "VALUES (?,?,?,?,?,?)", (q["q_norm_hash"], "Redis", "", "", "[]", "now"))
    conn.commit()

    extract.store(conn, h1, rows1)
    conn.commit()

    row = conn.execute("SELECT topic, qtype, difficulty, tags FROM questions WHERE doc_hash=? "
                       "ORDER BY seq LIMIT 1", (h1,)).fetchone()
    assert row["topic"] == "Redis"           # 有值 → 覆盖
    assert row["qtype"] == "算法", row["qtype"]          # 空串 → 保留
    assert row["difficulty"] == 4, row["difficulty"]
    assert row["tags"] == '["并发"]', row["tags"]        # 空数组 → 保留


def test_main_reports_label_facts_lost(tmp_env, capsys):
    """main 输出 label_reattached / label_facts_lost：重切后真正丢失的打标要可见。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    conn.execute("INSERT INTO label_facts (q_norm_hash, topic, merged_at) "
                 "VALUES ('deadbeefdeadbeef', 'X', 'now')")
    conn.commit()
    rc = extract.main(["--db", str(config.DB_PATH)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["label_reattached"] == 0
    assert out["label_facts_lost"] == 1                 # facts 里的 hash 已无对应题


def test_extract_empty_doc(tmp_env):
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "empty.md", "太短")
    assert extract.extract_doc(h, p) == []


def test_exclusion_pool(tmp_env, tmp_path, monkeypatch):
    """P2-⑤：exclusions.json 命中的源件与 md 镜像都不进题池。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "被排除.md", MD_A)
    (config.QUESTION_MD_DIR / "镜像.md").write_text(MD_A, encoding="utf-8")
    ex = tmp_path / "ex.json"
    ex.write_text(json.dumps({"items": [
        {"rel": "被排除.md", "md_rel": "镜像.md", "reason": "test"}]}, ensure_ascii=False),
        encoding="utf-8")
    monkeypatch.setattr(config, "EXCLUSIONS_FILE", ex)
    pool, _mapping = extract.doc_pool(conn)
    paths = {v.name for _, v in pool}
    assert "被排除.md" not in paths and "镜像.md" not in paths
    monkeypatch.setattr(config, "EXCLUSIONS_FILE", tmp_path / "不存在.json")
    pool2, _m2 = extract.doc_pool(conn)
    paths2 = {v.name for _, v in pool2}
    assert "被排除.md" in paths2 and "镜像.md" in paths2


def test_pool_hash_stable_across_content_change(tmp_env, monkeypatch):
    """md 镜像 doc_hash 按路径稳定：md 内容被改写（OCR 合并/懒加载）hash 不变，不产生孤儿行。"""
    corpus, conn = tmp_env
    md_dir = config.QUESTION_MD_DIR
    p = md_dir / "子目录"
    p.mkdir()
    f = p / "题库.md"
    f.write_text("# 第一版\n\n" + "1. 什么是索引？" * 5, encoding="utf-8")
    pool1, _m1 = extract.doc_pool(conn)
    key1 = next(k for k, v in pool1 if v == f)
    f.write_text("# 第二版（内容变了，懒加载改写）\n\n" + "1. 什么是索引？" * 5, encoding="utf-8")
    pool2, _m2 = extract.doc_pool(conn)
    key2 = next(k for k, v in pool2 if v == f)
    assert key1 == key2
    # 孤儿清理：写入一个不在池里的 doc_hash 的题行，purge 应删掉
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, "
        "q_norm, q_norm_hash, simhash, extracted_at) VALUES (?, 1, 'x', '', 0, 1, 'x', 'x', 0, 'now')",
        ("deadbeefdeadbeef",))
    conn.commit()
    removed = extract.purge_orphans(conn, {key2})
    assert removed == 1
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash='deadbeefdeadbeef'").fetchone()[0] == 0


def test_pool_skips_old_md_when_hash_sibling_exists(tmp_env):
    """旧 x.md 与 reconvert 生成的 x_<hash8>.md 共存时，只抽带哈希的新版，避免重复计题。"""
    corpus, conn = tmp_env
    md_dir = config.QUESTION_MD_DIR
    (md_dir / "题库").mkdir(parents=True)
    old = md_dir / "题库" / "x.md"
    new = md_dir / "题库" / "x_abcd1234.md"
    old.write_text(MD_A, encoding="utf-8")
    new.write_text(MD_A, encoding="utf-8")
    pool, _m = extract.doc_pool(conn)
    names = {v.name for _, v in pool}
    assert new.name in names and old.name not in names


def test_incremental_skips_unchanged_and_picks_new(tmp_env, capsys):
    """Q-3：增量按 document_products 的 size/mtime 跳过未变件；新件照常处理。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1 and out["incremental"] is False
    st = conn.execute("SELECT status FROM source_documents WHERE doc_hash=?", (h1,)).fetchone()[0]
    assert st == "processed"
    assert conn.execute("SELECT questions_n, extracted_at FROM document_products "
                        "WHERE doc_hash=?", (h1,)).fetchone()["questions_n"] == 2

    # 第二次增量：没变 → 全跳过
    assert extract.main(["--db", str(config.DB_PATH), "--incremental"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 0 and out["skipped_unchanged"] == 1
    # 跳过不代表清零：未重抽文档的题数必须原样保留。
    assert conn.execute("SELECT questions_n FROM document_products "
                        "WHERE doc_hash=?", (h1,)).fetchone()["questions_n"] == 2

    # 新文件 → 只处理 1 篇
    _seed_doc(conn, corpus, "b.md", MD_B)
    assert extract.main(["--db", str(config.DB_PATH), "--incremental"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1 and out["skipped_unchanged"] == 1
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 4


def test_incremental_reextracts_changed_mapped_md_after_mapping_sync(tmp_env, capsys):
    """映射扫描不能抢先覆盖成功抽取指纹；即使 size/mtime 不变，也要识别 MD 内容变化。"""
    import hashlib
    import os
    from mianjing_kb.kb import products

    corpus, conn = tmp_env
    source = corpus / "a.pdf"
    source.write_bytes(b"source-placeholder")
    doc_hash = "a1b2c3d4e5f60718"
    conn.execute(
        "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
        "dir_path, status, batch_id, first_seen_at, last_seen_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (doc_hash, hashlib.sha256(b"source-placeholder").hexdigest(), "a.pdf", ".pdf",
         source.stat().st_size, str(source), "", "classified", "t", "now", "now"))
    md = config.QUESTION_MD_DIR / "题库" / "a.md"
    md.parent.mkdir(parents=True)
    md.write_text(MD_A, encoding="utf-8")
    conn.commit()

    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    before = products.get(conn, doc_hash)
    assert before["text_source"] == "md"
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?", (doc_hash,)).fetchone()[0] == 2

    # 保持字节长度与 mtime 不变，验证 md_hash 才是最终兜底指纹。
    old_stat = md.stat()
    md.write_text(MD_A.replace("Redis", "Kafka"), encoding="utf-8")
    assert md.stat().st_size == old_stat.st_size
    os.utime(md, (old_stat.st_atime, old_stat.st_mtime))

    # 与 extract.main 的映射同步阶段相同：不能把“待处理的新指纹”写成“上次成功指纹”。
    from mianjing_kb.kb import mdmap
    mapping = mdmap.build(conn, config.QUESTION_MD_DIR)
    products.sync_mapping(conn, mapping)
    conn.commit()
    after_sync = products.get(conn, doc_hash)
    assert after_sync["md_hash"] == before["md_hash"]
    assert after_sync["input_size"] == before["input_size"]
    assert products.needs_work(conn, doc_hash, md) is True

    assert extract.main(["--db", str(config.DB_PATH), "--incremental"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1 and out["skipped_unchanged"] == 0
    questions = conn.execute("SELECT q_text FROM questions WHERE doc_hash=?", (doc_hash,)).fetchall()
    assert questions and any("Kafka" in r["q_text"] for r in questions)
    assert products.get(conn, doc_hash)["md_hash"] != before["md_hash"]


def test_exclusion_source_rel_suppresses_mapped_md(tmp_env, tmp_path, monkeypatch):
    """源文件 rel 命中排除表就整篇不抽，即使 md 产物本身未被排除。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    (config.QUESTION_MD_DIR / "a.md").write_text(MD_A, encoding="utf-8")
    ex = tmp_path / "ex_src.json"
    ex.write_text(json.dumps({"items": [{"rel": "a.md", "reason": "test"}]},
                             ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(config, "EXCLUSIONS_FILE", ex)
    pool, _m = extract.doc_pool(conn)
    assert pool == []


def test_non_ingested_md_mirror_does_not_reenter_pool(tmp_env):
    """隔离/废弃源留下的 md 产物不能被当成孤儿重新进池。"""
    corpus, conn = tmp_env
    h, _p = _seed_doc(conn, corpus, "q.md", MD_A)
    conn.execute("UPDATE source_documents SET status='quarantined' WHERE doc_hash=?", (h,))
    conn.commit()
    (config.QUESTION_MD_DIR / "q.md").write_text(MD_A, encoding="utf-8")
    pool, _m = extract.doc_pool(conn)
    assert pool == []


def test_limit_skips_purge(tmp_env, capsys):
    """--limit 是抽样试跑，不能把未处理文档的题当成孤儿清掉。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    _seed_doc(conn, corpus, "b.md", MD_B)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, "
        "q_norm, q_norm_hash, simhash, extracted_at) VALUES (?, 1, 'x', '', 0, 1, 'x', 'x', 0, 'now')",
        ("deadbeefdeadbeef",))
    conn.commit()
    assert extract.main(["--db", str(config.DB_PATH), "--limit", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["purge_skipped"] == "limit" and out["purged_orphan_docs"] == 0
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash='deadbeefdeadbeef'"
                        ).fetchone()[0] == 1
    # 限量抽取同样不得把未处理文档的题数清零。
    rows = conn.execute("SELECT questions_n FROM document_products").fetchall()
    assert len(rows) == 2 and all(r["questions_n"] == 2 for r in rows)


def test_doc_list_processes_only_listed_docs(tmp_env, tmp_path, capsys):
    """--doc-list 定向补切：只动清单里的 doc，别的不重切；孤儿清理必须跳过。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "b.md", MD_B)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    # a 的题先留一条"孤儿"哨兵，验证 doc-list 运行也不会删它
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, "
        "q_norm, q_norm_hash, simhash, extracted_at) VALUES (?, 1, 'x', '', 0, 1, 'x', 'x', 0, 'now')",
        ("deadbeefdeadbeef",))
    conn.commit()
    lst = tmp_path / "docs.txt"
    lst.write_text(f"# 只补 b\n{h2}\nnot-a-real-hash\n", encoding="utf-8")
    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1
    assert out["purge_skipped"] == "doc-list"
    assert out["purged_orphan_docs"] == 0
    assert out["skipped_doc_list_missing"] == 1
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash='deadbeefdeadbeef'"
                        ).fetchone()[0] == 1
    # 只重切了 b：b 仍是 2 题，a 的 2 题原样保留
    per = dict(conn.execute("SELECT doc_hash, COUNT(*) FROM questions GROUP BY 1").fetchall())
    assert per.get(h1) == 2 and per.get(h2) == 2


@pytest.mark.parametrize("plan", [False, True])
def test_doc_list_all_missing_returns_nonzero_and_lists_hashes(tmp_env, tmp_path, capsys, plan):
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    before = [tuple(r) for r in conn.execute("SELECT * FROM questions ORDER BY qid")]
    lst = tmp_path / "missing-docs.txt"
    lst.write_text("# 全部不存在\nnot-a-real-hash\nanother-unknown\n", encoding="utf-8")
    argv = ["--db", str(config.DB_PATH), "--doc-list", str(lst)]
    if plan:
        argv.append("--plan")

    assert extract.main(argv) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 0 if not plan else out["pool_after_gate"] == 0
    assert out["doc_list_no_match"] is True
    assert out["doc_list_missing_hashes"] == ["another-unknown", "not-a-real-hash"]
    assert out["doc_list_gate_skipped"] == []
    assert out["skipped_doc_list_missing"] == 2
    assert [tuple(r) for r in conn.execute("SELECT * FROM questions ORDER BY qid")] == before


@pytest.mark.parametrize("plan", [False, True])
def test_doc_list_empty_returns_usage_error_before_writes(tmp_env, tmp_path, capsys, plan):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    lst = tmp_path / "empty-docs.txt"
    lst.write_text("# 没有有效条目\n\n", encoding="utf-8")
    argv = ["--db", str(config.DB_PATH), "--doc-list", str(lst)]
    if plan:
        argv.append("--plan")

    assert extract.main(argv) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["doc_list_no_match"] is True
    assert out["doc_list_missing_hashes"] == []
    assert out["skipped_doc_list_missing"] == 0
    assert conn.execute("SELECT status FROM source_documents WHERE doc_hash=?", (h,)).fetchone()[0] == "classified"


@pytest.mark.parametrize("content", ["\ufeff# 空清单\n", "\ufeff"])
@pytest.mark.parametrize("plan", [False, True])
def test_empty_doc_list_does_not_create_missing_database(tmp_path, capsys, plan, content):
    target = tmp_path / "missing" / "kb.sqlite"
    lst = tmp_path / "empty-docs.txt"
    lst.write_text(content, encoding="utf-8")
    argv = ["--db", str(target), "--doc-list", str(lst)]
    if plan:
        argv.append("--plan")
    assert extract.main(argv) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["doc_list_no_match"] is True
    assert out["skipped_doc_list_missing"] == 0
    assert not target.exists()
    assert not target.parent.exists()


def test_doc_list_gate_skips_are_identified_per_document(tmp_env, tmp_path, capsys):
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "b.md", MD_B)
    conn.execute("UPDATE source_documents SET gate_result='review' WHERE doc_hash=?", (h2,))
    conn.commit()
    lst = tmp_path / "mixed-docs.txt"
    lst.write_text(f"{h1}\n{h2}\nunknown\n", encoding="utf-8")

    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1
    assert out["doc_list_no_match"] is False
    assert out["doc_list_missing_hashes"] == ["unknown"]
    assert out["doc_list_gate_skipped"] == [{"doc_hash": h2, "gate": "review"}]
    assert out["skipped_doc_list_missing"] == 2


def test_doc_list_all_gated_returns_nonzero(tmp_env, tmp_path, capsys):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    conn.execute("UPDATE source_documents SET gate_result='fail' WHERE doc_hash=?", (h,))
    conn.commit()
    lst = tmp_path / "gated-docs.txt"
    lst.write_text(f"{h}\n", encoding="utf-8")

    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst),
                         "--require-gate"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["doc_list_no_match"] is True
    assert out["doc_list_missing_hashes"] == []
    assert out["doc_list_gate_skipped"] == [{"doc_hash": h, "gate": "fail"}]
    assert out["skipped_doc_list_missing"] == 1


def test_doc_list_valid_but_incrementally_unchanged_is_not_no_match(tmp_env, tmp_path, capsys):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    lst = tmp_path / "unchanged-docs.txt"
    lst.write_text(f"{h}\n", encoding="utf-8")

    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst),
                         "--incremental"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["doc_list_no_match"] is False
    assert out["docs"] == 0 and out["skipped_unchanged"] == 1


def test_doc_list_preserves_llm_answers_by_hash(tmp_env, tmp_path, capsys):
    corpus, conn = tmp_env
    h1, p1 = _seed_doc(conn, corpus, "a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "b.md", MD_B)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    conn.execute("UPDATE questions SET a_text='模型补答正文', answer_source='llm', answer_model='m', "
                 "answered_at='t' WHERE doc_hash=? AND seq=2", (h1,))
    p1.write_text(MD_A.replace("纯内存操作加 IO 多路复用，单线程模型避免了锁竞争，减少了上下文切换开销。", ""),
                  encoding="utf-8")
    conn.commit()
    capsys.readouterr()
    lst = tmp_path / "docs.txt"
    lst.write_text(f"{h1}\n{h2}\n", encoding="utf-8")

    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 2 and out["answer_provenance_skipped"] == 0
    assert out["answer_provenance_lost"] == 0
    row = conn.execute("SELECT a_text, answer_source FROM questions WHERE doc_hash=? AND seq=2",
                       (h1,)).fetchone()
    assert row["a_text"] == "模型补答正文" and row["answer_source"] == "llm"

    assert extract.main(["--db", str(config.DB_PATH), "--doc-list", str(lst),
                         "--allow-answer-loss"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 2 and out["answer_provenance_lost"] == 0
    assert conn.execute("SELECT a_text FROM questions WHERE doc_hash=? AND seq=2", (h1,)
                        ).fetchone()[0] == "模型补答正文"
    assert extract.main(["--db", str(config.DB_PATH), "--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["answer_provenance_docs"] == 1


def test_plan_reports_answer_provenance_docs(tmp_env, capsys):
    """只读 --plan 把"带补答溯源的文档数"报出来，补切前先看风险面。"""
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    conn.execute("UPDATE questions SET answer_source='llm_refused' WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    capsys.readouterr()
    assert extract.main(["--db", str(config.DB_PATH), "--plan"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["answer_provenance_docs"] == 1 and out["pool_after_gate"] == 1


def test_many_read_errors_skip_purge(tmp_env, capsys):
    """报错文档超过 5% 阈值时也不能清理，避免把未处理部分误判为孤儿。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    _seed_doc(conn, corpus, "b.md", MD_B)
    for i in range(2):
        bad = corpus / f"bad{i}.md"
        bad.mkdir()
        h = f"bad{i:08d}"
        conn.execute(
            "INSERT INTO source_documents (doc_hash, sha256, file_name, ext, size_bytes, src_path, "
            "dir_path, status, batch_id, first_seen_at, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (h, h, bad.name, ".md", 1, str(bad), "", "classified", "t", "now", "now"))
    conn.commit()
    # 有文档解析失败：即使做了保护性跳过 purge，退出码也必须非零
    assert extract.main(["--db", str(config.DB_PATH)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["errors"] == 2 and out["purge_skipped"] == "errors"
    assert out["purged_orphan_docs"] == 0


def test_empty_result_preserves_old_questions(tmp_env, capsys):
    """已有题的文档本次 0 题：默认保留旧题并告警，显式 --allow-empty-overwrite 才清空。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    p.write_text("太短", encoding="utf-8")
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["empty_preserved"] == 1
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?", (h,)).fetchone()[0] == 2
    assert extract.main(["--db", str(config.DB_PATH), "--allow-empty-overwrite"]) == 0
    capsys.readouterr()
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?", (h,)).fetchone()[0] == 0


def test_stats_does_not_create_missing_db(tmp_env, tmp_path):
    """--stats 路径写错必须报错，不能悄悄建一个空库。"""
    with pytest.raises(FileNotFoundError):
        extract.main(["--stats", "--db", str(tmp_path / "不存在" / "kb.sqlite")])
    assert not (tmp_path / "不存在" / "kb.sqlite").exists()


def test_plan_does_not_write_identity_report(tmp_env, capsys):
    """--plan 是只读模式：不落 md_identity_report.json。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--plan", "--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["report"] is None
    assert not (config.BUILD_DIR / "md_identity_report.json").exists()


def test_extract_heading_numbered_questions(tmp_env):
    """保留 `## 2.` 后，chunker 能把标题题与上一题分开（不再当列表项）。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "head.md",
                     "1. 什么是TCP？\n\nTCP 是面向连接的协议。\n\n"
                     "## 2. 什么是UDP？\n\nUDP 无连接，开销小，适合实时传输。\n" + "补充说明。" * 20)
    rows = extract.extract_doc(h, p)
    assert [r["seq"] for r in rows] == [1, 2]
    assert "UDP" in rows[1]["q_text"]


def test_extract_cleans_bold_numbering_but_keeps_identity_and_answers(tmp_env):
    """F4：题干洗掉 `**` 与题号，答案一字不动；身份按清洗后的题干算（v3 口径）。

    原口径（v2）q_norm 按 chunker 原串算，题号留在身份里。实测它与 qsalvage._identity
    （docstring 自称"按 extract 同口径"）和 migrate_norm._plan_questions 对不上：两者都
    只有已清洗的 q_text，只能按清洗后重算，51521 题里 316 题（0.61%）两侧 hash 分叉，
    跨文档同题去重与 label_facts 重挂落空。v3 统一为"身份可由 q_text 复现"。
    """
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "bold.md",
                     "**1** 、什么是 **Redis** ?\n\nRedis 是内存数据库，指针 int** p 不该被改。\n"
                     + "补充说明。" * 20)
    rows = extract.extract_doc(h, p)
    assert len(rows) == 1
    assert rows[0]["q_text"] == "什么是 Redis?"
    assert "**" not in rows[0]["q_text"]
    assert "int** p" in rows[0]["a_text"]                  # 代码块/答案不受影响
    assert rows[0]["q_norm"] == "什么是redis"               # 题号不进身份


def test_full_run_keeps_processed_docs(tmp_env, capsys):
    """processed 不能把文档踢出题池：全量重跑仍要覆盖，且不 purge 已处理的题。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "a.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    capsys.readouterr()
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs"] == 1 and out["purged_orphan_docs"] == 0
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 2


def test_text_of_gb18030_and_bom(tmp_env):
    """GB18030 md 不能解成 U+FFFD；UTF-8 BOM 不能留在首行。"""
    corpus, _conn = tmp_env
    gb = corpus / "gb.md"
    gb.write_bytes(("# 题\n\n" + "1. 什么是缓存穿透？\n\n" + "大量不存在的键查询打到数据库。" * 8)
                   .encode("gb18030"))
    text = extract.text_of(gb)
    assert text and "\ufffd" not in text and "缓存穿透" in text
    bom = corpus / "bom.md"
    bom.write_text("\ufeff# 题\n\n" + "1. 什么是索引？\n\n" + "B+ 树按页组织数据。" * 10,
                   encoding="utf-8")
    text = extract.text_of(bom)
    assert text and not text.startswith("\ufeff") and "索引" in text


def test_text_of_nfkc(tmp_env):
    """康熙部首/全角字符先 NFKC 再入库，避免检索与去重被异体字打断。"""
    corpus, _conn = tmp_env
    p = corpus / "nfkc.md"
    p.write_text("1. ⼤⼚的缓存怎么设计？\n\n" + "分片、副本与热点隔离。" * 12, encoding="utf-8")
    text = extract.text_of(p)
    assert text and "⼤" not in text and "大厂" in text


def test_text_of_preserves_heading_markers(tmp_env):
    """text_of 不再剥 #：chunker 要靠标题块/R9/块间空行识别题目。"""
    corpus, _conn = tmp_env
    p = corpus / "head.md"
    text = ("para\n\n## 2. 什么是UDP\n\nUDP 无连接，开销小。" * 8
            + "\n\n# 供服务自动注册、自动发现等高效服务治理方案\n\n正文")
    p.write_text(text, encoding="utf-8")
    out = extract.text_of(p)
    assert out and "## 2." in out
    assert "para\n\n## 2." in out.replace("\r\n", "\n")
    assert "# 供服务" not in out and "供服务自动注册" in out



def test_negative_limit_is_rejected_before_database_access(tmp_env):
    """ISSUE-07：--limit -1 会被切片解释成"除最后一件外全做"，必须在解析后立刻拒绝。"""
    with pytest.raises(SystemExit) as exc:
        extract.main(["--db", str(config.DB_PATH), "--limit", "-1", "--dry-run"])
    assert exc.value.code == 2


def test_zero_limit_still_means_unlimited(tmp_env):
    """0 保持"不限制"语义，不能被误拦。"""
    assert extract.main(["--db", str(config.DB_PATH), "--limit", "0", "--dry-run"]) == 0


def test_store_preserves_answers_state_and_labels_by_hash(tmp_env):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "preserve.md", MD_A)
    rows = extract.extract_doc(h, corpus / "preserve.md")
    rows[0]["a_text"] = ""
    extract.store(conn, h, rows)
    old = conn.execute(
        "SELECT qid, q_norm_hash FROM questions WHERE doc_hash=? ORDER BY qid LIMIT 1", (h,)
    ).fetchone()
    conn.execute(
        "UPDATE questions SET a_text='LLM 答案', answer_state='ok', answer_source='llm', "
        "answer_model='m', answered_at='t', topic='Redis', qtype='算法', difficulty=4, "
        "tags='[\"缓存\"]', position='[\"后端\"]', quality='[\"残缺\"]', canonical_q='标准问句' "
        "WHERE qid=?", (old["qid"],))
    conn.commit()

    extract.store(conn, h, rows)
    row = conn.execute(
        "SELECT qid, a_text, answer_state, answer_source, answer_model, answered_at, topic, "
        "qtype, difficulty, tags, position, quality, canonical_q FROM questions "
        "WHERE doc_hash=? AND q_norm_hash=?", (h, old["q_norm_hash"])).fetchone()

    assert row["qid"] != old["qid"]
    assert tuple(row)[1:6] == ("LLM 答案", "ok", "llm", "m", "t")
    assert tuple(row)[6:] == ("Redis", "算法", 4, '["缓存"]', '["后端"]', '["残缺"]', "标准问句")


def test_store_new_source_answer_replaces_old_llm_answer(tmp_env):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "new-answer.md", MD_A)
    rows = extract.extract_doc(h, corpus / "new-answer.md")
    extract.store(conn, h, rows)
    conn.execute(
        "UPDATE questions SET a_text='旧模型答案', answer_state='no_answer_source', "
        "answer_source='llm', answer_model='m', answered_at='t' WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    rows[0]["a_text"] = "本次源文档答案"

    extract.store(conn, h, rows)
    row = conn.execute(
        "SELECT a_text, answer_state, answer_source, answer_model, answered_at FROM questions "
        "WHERE doc_hash=? AND seq=1", (h,)).fetchone()

    assert tuple(row) == ("本次源文档答案", "ok", "", None, None)


def test_literal_bracket_answer_is_real_content(tmp_env):
    """#24：字面 "[]" 是合法答案/模型名，不得被当空值丢弃或覆盖。"""
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "bracket.md", MD_A)
    rows = extract.extract_doc(h, corpus / "bracket.md")
    extract.store(conn, h, rows)
    conn.execute(
        "UPDATE questions SET a_text='旧模型答案', answer_source='llm', answer_model='m' "
        "WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    # 新源答案是字面 []：必须替换旧模型答案并清溯源
    rows[0]["a_text"] = "[]"
    extract.store(conn, h, rows)
    row = conn.execute(
        "SELECT a_text, answer_source, answer_model FROM questions WHERE doc_hash=? AND seq=1",
        (h,)).fetchone()
    assert tuple(row) == ("[]", "", None)
    # 模型名为字面 [] 的旧行：属于硬溯源，hash 变化时默认拒绝替换
    conn.execute("UPDATE questions SET answer_source='', answer_model='[]' "
                 "WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "different-hash"
    with pytest.raises(extract.StateLossError):
        extract.store(conn, h, changed)


@pytest.mark.parametrize("source", ["llm_refused", "llm_error"])
def test_store_inherits_empty_answer_terminal_state(tmp_env, source):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "empty-answer.md", MD_A)
    rows = extract.extract_doc(h, corpus / "empty-answer.md")
    rows[0]["a_text"] = ""
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(
        "UPDATE questions SET answer_state='no_answer_source', answer_source=?, "
        "answer_model='m', answered_at='t' WHERE qid=?", (source, old["qid"]))
    conn.commit()

    extract.store(conn, h, rows)
    row = conn.execute(
        "SELECT a_text, answer_state, answer_source, answer_model, answered_at FROM questions "
        "WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    assert tuple(row) == ("", "no_answer_source", source, "m", "t")


def test_store_refuses_unmatched_governed_question_and_rolls_back(tmp_env):
    from mianjing_kb.extract import StateLossError

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "changed.md", MD_A)
    rows = extract.extract_doc(h, corpus / "changed.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(
        "UPDATE questions SET a_text='已治理答案', answer_state='ok', answer_source='llm', "
        "answer_model='m', answered_at='t' WHERE qid=?", (old["qid"],))
    conn.commit()
    before = [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))]
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "different-hash"

    with pytest.raises(StateLossError, match="allow-state-loss"):
        extract.store(conn, h, changed)
    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))] == before

    extract.store(conn, h, changed, allow_state_loss=True)
    assert conn.execute(
        "SELECT COUNT(*) FROM questions WHERE doc_hash=? AND a_text='已治理答案'", (h,)
    ).fetchone()[0] == 0


def test_store_allows_unmatched_source_answer_and_derived_state(tmp_env):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "source-only.md", MD_A)
    rows = extract.extract_doc(h, corpus / "source-only.md")
    extract.store(conn, h, rows)
    conn.execute("UPDATE questions SET answer_state='boundary_gap' WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "changed-source-hash"

    extract.store(conn, h, changed)
    assert conn.execute(
        "SELECT COUNT(*) FROM questions WHERE doc_hash=? AND q_norm_hash=?",
        (h, "changed-source-hash")).fetchone()[0] == 1


@pytest.mark.parametrize("field,value", [
    ("answer_state", "boundary_gap"),
    ("answered_at", "2026-11-26T12:00:00"),
])
def test_store_allows_unmatched_recomputable_state_with_audit(tmp_env, field, value):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "recomputable.md", MD_A)
    rows = extract.extract_doc(h, corpus / "recomputable.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(f"UPDATE questions SET {field}=? WHERE qid=?", (value, old["qid"]))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "changed-recomputable-hash"
    report = {}

    extract.store(conn, h, changed, loss_report=report)

    assert report["count"] == 0 and report["provenance_count"] == 0
    assert report["recomputable_state_count"] == 1
    assert report["recomputable_state_qids"] == [old["qid"]]
    # `answer_state` 现在对每行都有值（有答案 → `ok`），所以它总会出现在"可重算"清单里；
    # 被测的那个字段本身也必须在清单里（说明它被识别成"可重算"而不是"真丢失"）。
    assert field in report["recomputable_state_fields"]
    assert set(report["recomputable_state_fields"]) <= {field, "answer_state"}
    row = conn.execute(
        f"SELECT {field} FROM questions WHERE doc_hash=? AND q_norm_hash=?",
        (h, "changed-recomputable-hash")).fetchone()
    # 这些字段**不继承**旧值（旧值不再代表当前答案），而是按当前 a_text 重算：
    # `answer_state` 有答案 → `ok`（2026-12-15 起新行也定标，不再留 NULL）；
    # `answered_at` 不可从文本推出，只能留空。
    assert row[field] == ("ok" if field == "answer_state" else None)


@pytest.mark.parametrize("source,model", [("", "m"), ("llm", "")])
def test_store_refuses_answered_at_with_answer_provenance(tmp_env, source, model):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "provenance.md", MD_A)
    rows = extract.extract_doc(h, corpus / "provenance.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(
        "UPDATE questions SET answer_source=?, answer_model=?, answered_at='t' WHERE qid=?",
        (source, model, old["qid"]))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "changed-provenance-hash"

    with pytest.raises(extract.StateLossError) as exc:
        extract.store(conn, h, changed)
    assert exc.value.details["provenance_qids"] == [old["qid"]]


@pytest.mark.parametrize("field,value", [
    ("topic", "Redis"),
    ("qtype", "算法"),
    ("difficulty", 4),
    ("tags", '["缓存"]'),
    ("position", '["后端"]'),
    ("quality", '["残缺"]'),
    ("canonical_q", "标准问句"),
])
def test_store_refuses_unmatched_governance_field(tmp_env, field, value):
    from mianjing_kb.extract import StateLossError

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "governed.md", MD_A)
    rows = extract.extract_doc(h, corpus / "governed.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(f"UPDATE questions SET {field}=? WHERE qid=?", (value, old["qid"]))
    conn.commit()
    before = [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))]
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "different-hash"

    with pytest.raises(StateLossError, match="allow-state-loss"):
        extract.store(conn, h, changed)
    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))] == before

    loss_report = {}
    extract.store(conn, h, changed, allow_state_loss=True, loss_report=loss_report)
    assert loss_report["count"] == 1 and loss_report["provenance_count"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM questions WHERE doc_hash=? AND q_norm_hash=?",
        (h, "different-hash")).fetchone()[0] == 1


def test_store_snapshot_state_allows_replacement_and_keeps_fields(tmp_env):
    """T43 方案 A：显式 `snapshot_state` 时，对不齐的治理字段先落快照再替换，事后可重挂。

    默认（不给开关）仍是 fail-closed——上面几条用例已经把那条契约钉住了；
    这里验证"愿意换一条路"时数据不丢：快照进库 → 替换成功 → reattach 挂回新题。
    """
    from mianjing_kb import remap_state as rs

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "snap.md", MD_A)
    rows = extract.extract_doc(h, corpus / "snap.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute("UPDATE questions SET topic='Redis', tags='[\"RDB\"]' WHERE qid=?",
                 (old["qid"],))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "snapped-hash"

    report: dict = {}
    extract.store(conn, h, changed, snapshot_state=True, loss_report=report)
    assert report["state_snapshotted"] == 1
    assert "state_snapshot_note" in report
    assert rs.pending(conn)["rows"] == 1

    res = rs.reattach(conn, apply=True)
    assert res["rows_updated"] == 1
    row = conn.execute(
        "SELECT topic, tags, q_norm_hash FROM questions WHERE doc_hash=? AND seq=1", (h,)
    ).fetchone()
    assert row["topic"] == "Redis" and row["tags"] == '["RDB"]'
    assert row["q_norm_hash"] == "snapped-hash"     # 新题的 hash 没被旧值改回去
    assert rs.pending(conn)["rows"] == 0


def test_store_snapshot_state_without_table_stays_fail_closed(tmp_env):
    """没有迁移 025 的库：明确拒绝，而不是把"落不了快照"当成"不用落"。"""
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "snap2.md", MD_A)
    rows = extract.extract_doc(h, corpus / "snap2.md")
    extract.store(conn, h, rows)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute("UPDATE questions SET topic='Redis' WHERE qid=?", (old["qid"],))
    conn.commit()
    conn.execute("DROP TABLE governed_snapshots")
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "no-table-hash"

    with pytest.raises(extract.StateLossError, match="governed_snapshots"):
        extract.store(conn, h, changed, snapshot_state=True)


def test_store_does_not_inherit_default_qtype(tmp_env):
    """M2：`八股` 是抽取默认值，不是治理证据——它不许覆盖 chunker 新判的题型。

    旧实现按"非空"继承，重切后新判的"场景/算法"会被库里的默认"八股"顶回去，
    题型分布看起来永远没变。
    """
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "qtype.md", MD_A)
    rows = extract.extract_doc(h, corpus / "qtype.md")
    extract.store(conn, h, rows)
    conn.execute("UPDATE questions SET qtype='八股' WHERE doc_hash=?", (h,))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["qtype"] = "场景"
    extract.store(conn, h, changed)
    got = conn.execute(
        "SELECT qtype FROM questions WHERE doc_hash=? ORDER BY seq LIMIT 1", (h,)).fetchone()
    assert got["qtype"] == "场景"


def test_store_inherits_real_governed_qtype(tmp_env):
    """反过来：人工/模型判过的题型（非默认值）仍要继承，别把 M2 修成"永不继承"。"""
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "qtype2.md", MD_A)
    rows = extract.extract_doc(h, corpus / "qtype2.md")
    extract.store(conn, h, rows)
    conn.execute("UPDATE questions SET qtype='算法' WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["qtype"] = "八股"
    extract.store(conn, h, changed)
    got = conn.execute(
        "SELECT qtype FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    assert got["qtype"] == "算法"


MD_NO_ANSWER = """# 分布式系统面试题整理

1. 什么是一致性哈希？

一致性哈希把节点和键都映射到同一个环上，扩缩容时只影响相邻区间，因此大部分键的归属不变。虚拟节点可以缓解数据倾斜问题，通常一个物理节点对应上百个虚拟节点，这样环上的分布更均匀，节点的加入和退出对整体影响也更小。实践中还会配合副本因子来保证可用性，避免单个节点故障导致整个区间不可用。

2. Redis 的持久化方式有哪些？

RDB 是快照，AOF 是追加日志。RDB 恢复快但可能丢数据，AOF 更安全但文件更大，生产一般两者混用，AOF 采用 everysec 策略在性能和安全之间取平衡。RDB 的 fork 会造成内存翻倍，大实例要控制快照频率，AOF 重写同样依赖 fork，需要关注主线程的卡顿。

3. 什么是布隆过滤器？
"""


def test_store_labels_new_row_answer_state_by_actual_text(tmp_env):
    """全新行 + 空答案必须写 `answer_state='missing'`，不能留 NULL。

    旧实现只在"旧行存在且新答案非空"时写 `ok`，全新行直接 continue，于是空答案留 NULL，
    与"未知"不可区分：下游按 `answer_state` 过滤无答案题时过滤不到（docs/70 §七）。
    """
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "no-answer.md", MD_NO_ANSWER)
    rows = extract.extract_doc(h, corpus / "no-answer.md")
    extract.store(conn, h, rows)
    got = dict(conn.execute(
        "SELECT q_text, answer_state FROM questions WHERE doc_hash=?", (h,)).fetchall())
    assert len(got) == 3
    assert got["什么是一致性哈希?"] == "ok"
    assert got["什么是布隆过滤器?"] == "missing"


def test_store_refuses_to_orphan_last_label_fact(tmp_env):
    from mianjing_kb.extract import StateLossError

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "fact.md", MD_A)
    rows = extract.extract_doc(h, corpus / "fact.md")
    extract.store(conn, h, rows)
    old_hash = rows[0]["q_norm_hash"]
    conn.execute("UPDATE questions SET a_text='', answer_state=NULL WHERE doc_hash=? AND seq=1", (h,))
    conn.execute(
        "INSERT INTO label_facts (q_norm_hash, topic, merged_at) VALUES (?, 'Redis', 'now')",
        (old_hash,))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "new-hash"

    with pytest.raises(StateLossError, match="label_facts 1 条"):
        extract.store(conn, h, changed)
    assert conn.execute("SELECT topic FROM label_facts WHERE q_norm_hash=?", (old_hash,)
                        ).fetchone()[0] == "Redis"


def test_store_allows_orphan_fact_when_another_document_keeps_reference(tmp_env):
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "fact-a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "fact-b.md", MD_B)
    rows1 = extract.extract_doc(h1, corpus / "fact-a.md")
    rows2 = extract.extract_doc(h2, corpus / "fact-b.md")
    extract.store(conn, h1, rows1)
    extract.store(conn, h2, rows2)
    shared = {r["q_norm_hash"] for r in rows1} & {r["q_norm_hash"] for r in rows2}
    old_hash = next(iter(shared))
    conn.execute("UPDATE questions SET a_text='', answer_state=NULL "
                 "WHERE doc_hash=? AND q_norm_hash=?", (h1, old_hash))
    conn.execute(
        "INSERT INTO label_facts (q_norm_hash, topic, merged_at) VALUES (?, 'Redis', 'now')",
        (old_hash,))
    conn.commit()
    changed = [dict(r) for r in rows1]
    next(r for r in changed if r["q_norm_hash"] == old_hash)["q_norm_hash"] = "new-hash"

    extract.store(conn, h1, changed)
    assert conn.execute("SELECT topic FROM label_facts WHERE q_norm_hash=?", (old_hash,)
                        ).fetchone()[0] == "Redis"


def test_store_refuses_conflicting_duplicate_hash(tmp_env):
    from mianjing_kb.extract import StateLossError

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "duplicate.md", MD_A)
    rows = extract.extract_doc(h, corpus / "duplicate.md")
    extract.store(conn, h, rows)
    first = rows[0]
    conn.execute("DROP INDEX uq_questions_qkey")
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, span_start, span_end, q_norm, "
        "q_norm_hash, simhash, extracted_at, q_key) VALUES (?,99,?,?,0,1,?,?,0,'now',?)",
        (h, first["q_text"], "冲突答案", first["q_norm"], first["q_norm_hash"], first["q_key"]))
    conn.commit()

    with pytest.raises(StateLossError, match="冲突"):
        extract.store(conn, h, rows)


def test_store_accepts_plain_sqlite_connection(tmp_env):
    import sqlite3

    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "plain.md", MD_A)
    rows = extract.extract_doc(h, corpus / "plain.md")
    raw = sqlite3.connect(str(config.DB_PATH))
    try:
        assert extract.store(raw, h, rows) == 0
    finally:
        raw.close()


def test_purge_orphans_refuses_governed_rows_without_explicit_authorization(tmp_env):
    from mianjing_kb.extract import StateLossError

    _corpus, conn = tmp_env
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, answer_state, answer_source, "
        "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
        "VALUES ('stale',1,'旧题','治理答案','ok','llm','旧题','old-hash',0,0,1,'now')")
    conn.commit()

    with pytest.raises(StateLossError):
        extract.purge_orphans(conn, set())
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash='stale'").fetchone()[0] == 1
    assert extract.purge_orphans(conn, set(), allow_state_loss=True) == 1


def test_purge_orphans_allows_recomputable_state_with_audit(tmp_env):
    _corpus, conn = tmp_env
    cur = conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, qtype, answer_state, answered_at, "
        "q_norm, q_norm_hash, simhash, span_start, span_end, extracted_at) "
        "VALUES ('stale-soft',1,'旧题','', '八股','boundary_gap','t','旧题','old-soft-hash',0,0,1,'now')")
    conn.commit()
    report = {}

    assert extract.purge_orphans(conn, set(), loss_report=report) == 1
    assert report["recomputable_state_count"] == 1
    assert report["recomputable_state_qids"] == [cur.lastrowid]
    assert report["recomputable_state_fields"] == {
        "answer_state": [cur.lastrowid], "answered_at": [cur.lastrowid]}
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash='stale-soft'").fetchone()[0] == 0


def test_purge_orphans_refuses_fact_shared_only_by_multiple_stale_docs(tmp_env):
    from mianjing_kb.extract import StateLossError

    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "stale-a.md", MD_A)
    h2, _ = _seed_doc(conn, corpus, "stale-b.md", MD_B)
    rows1 = extract.extract_doc(h1, corpus / "stale-a.md")
    rows2 = extract.extract_doc(h2, corpus / "stale-b.md")
    extract.store(conn, h1, rows1)
    extract.store(conn, h2, rows2)
    shared = {r["q_norm_hash"] for r in rows1} & {r["q_norm_hash"] for r in rows2}
    old_hash = next(iter(shared))
    conn.execute(
        "INSERT INTO label_facts (q_norm_hash, topic, merged_at) VALUES (?, 'Redis', 'now')",
        (old_hash,))
    conn.commit()

    with pytest.raises(StateLossError, match="label_facts 1 条"):
        extract.purge_orphans(conn, set())
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash IN (?,?)",
                        (h1, h2)).fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM label_facts WHERE q_norm_hash=?",
                        (old_hash,)).fetchone()[0] == 1


def test_main_reports_structured_state_loss_and_returns_nonzero(tmp_env, monkeypatch, capsys):
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "loss.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    rows = extract.extract_doc(h, p)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute("UPDATE questions SET a_text='治理答案', answer_source='llm' WHERE qid=?",
                 (old["qid"],))
    conn.commit()
    before = [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))]
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "different-hash"
    real_extract = extract.extract_doc_audit
    monkeypatch.setattr(extract, "extract_doc_audit",
                        lambda doc_hash, path: {"status": "ok", "rows": changed, **extract._new_stats()}
                        if path == p else real_extract(doc_hash, path))
    capsys.readouterr()

    assert extract.main(["--db", str(config.DB_PATH)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["state_loss_blocked"] == 1
    assert out["state_loss"][0]["qids"] == [old["qid"]]
    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM questions WHERE doc_hash=? ORDER BY qid", (h,))] == before

    assert extract.main(["--db", str(config.DB_PATH), "--allow-state-loss"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state_loss_blocked"] == 0 and out["answer_provenance_lost"] == 1


def test_main_reports_recomputable_state_reset_without_override(tmp_env, monkeypatch, capsys):
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "reset.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    rows = extract.extract_doc(h, p)
    old = conn.execute("SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(
        "UPDATE questions SET answer_state='boundary_gap', answered_at='t' WHERE qid=?",
        (old["qid"],))
    conn.commit()
    changed = [dict(r) for r in rows]
    changed[0]["q_norm_hash"] = "different-reset-hash"
    real_extract = extract.extract_doc_audit
    monkeypatch.setattr(extract, "extract_doc_audit",
                        lambda doc_hash, path: {"status": "ok", "rows": changed, **extract._new_stats()}
                        if path == p else real_extract(doc_hash, path))
    capsys.readouterr()

    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state_loss_blocked"] == 0 and out["answer_provenance_lost"] == 0
    assert out["recomputable_state_reset"] == 1
    assert out["recomputable_state_resets"] == [
        {
            "doc_hash": h,
            "count": 1,
            "qids": [old["qid"]],
            "fields": {
                "answer_state": [old["qid"]],
                "answered_at": [old["qid"]],
            },
        },
    ]
    assert conn.execute(
        "SELECT COUNT(*) FROM questions WHERE doc_hash=? AND q_norm_hash=?",
        (h, "different-reset-hash")).fetchone()[0] == 1


def test_allow_empty_overwrite_no_longer_authorizes_state_loss(tmp_env, capsys):
    """2026-12-10 评审 C2：0 题覆盖只放行"删题行"；补答溯源/治理字段仍需 --allow-state-loss。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "empty-loss.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    conn.execute("UPDATE questions SET answer_source='llm' WHERE doc_hash=? AND seq=1", (h,))
    p.write_text("太短", encoding="utf-8")
    conn.commit()
    capsys.readouterr()

    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    assert json.loads(capsys.readouterr().out)["empty_preserved"] == 1
    before = conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?",
                          (h,)).fetchone()[0]
    assert before >= 1
    # 只加 --allow-empty-overwrite：状态保护拦下（n_err>0 → 退出码 1），旧题保留
    assert extract.main(["--db", str(config.DB_PATH), "--allow-empty-overwrite"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["state_loss_blocked"] == 1
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?",
                        (h,)).fetchone()[0] == before
    # 显式授权状态损失后才真正清空
    assert extract.main(["--db", str(config.DB_PATH), "--allow-empty-overwrite",
                         "--allow-state-loss"]) == 0
    capsys.readouterr()
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?", (h,)).fetchone()[0] == 0


def test_write_run_backs_up_before_rewriting(tmp_env, capsys):
    """2026-12-10 评审 C1：写库前必须热备份（含 WAL），路径进 JSON 输出。"""
    corpus, conn = tmp_env
    _seed_doc(conn, corpus, "backup.md", MD_A)
    capsys.readouterr()
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    backup = Path(out["backup"])
    assert backup.exists() and backup.parent.name == "backups"
    # --no-backup 显式豁免
    capsys.readouterr()
    assert extract.main(["--db", str(config.DB_PATH), "--no-backup"]) == 0
    assert json.loads(capsys.readouterr().out)["backup"] is None


def test_plan_ignores_answered_at_without_provenance(tmp_env, capsys):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "soft-plan.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    conn.execute("UPDATE questions SET answered_at='t' WHERE doc_hash=?", (h,))
    conn.commit()
    capsys.readouterr()

    assert extract.main(["--db", str(config.DB_PATH), "--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["answer_provenance_docs"] == 0


def test_plan_detects_answer_model_without_source(tmp_env, capsys):
    corpus, conn = tmp_env
    h, _ = _seed_doc(conn, corpus, "model-only.md", MD_A)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    conn.execute("UPDATE questions SET answer_model='m' WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()
    capsys.readouterr()

    assert extract.main(["--db", str(config.DB_PATH), "--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["answer_provenance_docs"] == 1


MD_QNUM_A = """# 面试整理

9：链表和数组的优缺点？

数组在内存里连续存放，支持按下标随机访问，查找是 O(1)；但插入和删除要搬移元素，
代价是 O(n)。链表节点分散，靠指针串起来，插入删除只改指针是 O(1)，但访问第 k 个
节点必须从头遍历，是 O(n)。所以读多写少用数组，写多读少用链表。
"""

MD_QNUM_B = """# 另一份资料

链表和数组的优缺点？

数组支持随机访问，查找快，但插入删除要搬移元素；链表插入删除只需改指针，
代价低，代价是没法按下标随机访问，必须从头遍历。实际选型看读写比例：
读多写少用数组，写多读少用链表，同时还要考虑内存连续性带来的缓存友好度。
"""


def test_q_norm_reproducible_from_stored_q_text(tmp_env):
    """库内 q_norm 必须能由 q_text 复现——migrate_norm / qsalvage 都按这个口径重算 hash。

    实测生产库 51521 题里 316 题（0.61%）chunker 的 q 带全角冒号题号（`9：`），
    extract 直接 `normalize(raw_q)` 把题号留在 q_norm 里，而 migrate_norm/qsalvage 按
    已清洗的 q_text 重算，两侧 hash 对不上：跨文档同题去重失效、label_facts 重挂落空。
    """
    import hashlib

    from mianjing_kb.kb.qtext import clean_question_text
    from mianjing_kb.question_freq import normalize

    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "qnum.md", MD_QNUM_A)
    rows = extract.extract_doc(h, p)
    extract.store(conn, h, rows)
    conn.commit()

    row = conn.execute(
        "SELECT q_text, q_norm, q_norm_hash FROM questions WHERE doc_hash=?", (h,)
    ).fetchone()
    assert row["q_text"] == clean_question_text(row["q_text"])
    assert row["q_norm"] == normalize(row["q_text"]), (row["q_norm"], normalize(row["q_text"]))
    assert row["q_norm_hash"] == hashlib.sha256(row["q_norm"].encode("utf-8")).hexdigest()[:16]


def test_same_question_with_different_numbering_shares_hash(tmp_env):
    """同题不同题号必须落到同一个 q_norm_hash，否则跨文档去重与标签重挂全断。"""
    corpus, conn = tmp_env
    ha, pa = _seed_doc(conn, corpus, "a.md", MD_QNUM_A)
    hb, pb = _seed_doc(conn, corpus, "b.md", MD_QNUM_B)
    extract.store(conn, ha, extract.extract_doc(ha, pa))
    extract.store(conn, hb, extract.extract_doc(hb, pb))
    conn.commit()

    hashes = {r[0] for r in conn.execute("SELECT q_norm_hash FROM questions")}
    assert len(hashes) == 1, hashes


def test_long_question_norm_hash_matches_stored_norm(tmp_env):
    """q_norm 落库时不得与算 hash 的串不一致。

    实测生产库 51521 题里有 9 题 q_norm 超 500 字符：hash 按完整串算、落库却截到 500，
    之后任何按 q_norm 复算 hash 的环节（qsalvage / migrate_norm / 审计）对这 9 题全部失配。
    """
    import hashlib

    corpus, conn = tmp_env
    long_q = "请详细说明 " + "分布式事务的最终一致性方案与落地细节" * 30 + "？"
    md = f"# 面试整理\n\n1. {long_q}\n\n" + "答案正文。" * 40
    h, p = _seed_doc(conn, corpus, "long.md", md)
    rows = extract.extract_doc(h, p)
    assert len(rows) == 1, [r["q_text"][:40] for r in rows]
    row = rows[0]
    assert len(row["q_norm"]) > 500
    assert row["q_norm_hash"] == hashlib.sha256(row["q_norm"].encode("utf-8")).hexdigest()[:16]


def test_extract_doc_audit_reports_silent_drops(tmp_env):
    """短归一、同题重复、超长截断三类静默丢弃必须留痕。

    实测全量 51521 items：613 条因归一后不足 MIN_NORM 被丢、1572 条因同文档 q_key 重复被
    丢、75 条答案被截到 20000 字符——`extract_doc` 只返回留下的行，脚本与 CI 看不到这些。
    """
    corpus, conn = tmp_env
    md = ("# 面试整理\n\n"
          "1. 什么是 Redis 持久化？\n\n" + "RDB 与 AOF 两种方式。" * 20 + "\n\n"
          "2. 什么是 Redis 持久化？\n\n" + "RDB 快照加 AOF 日志，另有混合持久化。" * 20 + "\n\n"
          "3. 呢？\n\n" + "太短的题干归一后不足 4 字符。" * 20 + "\n")
    h, p = _seed_doc(conn, corpus, "audit.md", md)
    audit = extract.extract_doc_audit(h, p)
    assert audit["status"] == "ok"
    assert audit["dropped_dup_qkey"] == 1, audit
    assert audit["dropped_short_norm"] == 1, audit
    assert len(audit["rows"]) == 1


# ---------- 评审 T56 / T57 回归 ----------

def test_count_lost_label_facts_excludes_marked_orphans():
    """T56：已标 orphaned_at 的孤儿事实不计入"重切后真正丢失"（否则告警被噪声淹没）。"""
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE questions(q_norm_hash TEXT);
        CREATE TABLE label_facts(q_norm_hash TEXT, orphaned_at TEXT);
        INSERT INTO questions VALUES('keep');
        INSERT INTO label_facts VALUES('keep', NULL);
        INSERT INTO label_facts VALUES('lost', NULL);
        INSERT INTO label_facts VALUES('marked', '2026-12-11T10:00:00');
    """)
    assert extract._count_lost_label_facts(conn) == 1      # 修复前为 2
    conn.close()
    old = sqlite3.connect(":memory:")                      # 旧库缺列 → 退化为旧口径
    old.executescript("CREATE TABLE questions(q_norm_hash TEXT);"
                      "CREATE TABLE label_facts(q_norm_hash TEXT);"
                      "INSERT INTO label_facts VALUES('lost');")
    assert extract._count_lost_label_facts(old) == 1
    old.close()


def test_extract_missing_db_does_not_create(tmp_path, capsys):
    """T57：写模式 --db 指向不存在的库时必须退出 2 且不建空库。

    修复前 create=True 会 mkdir + 跑全部迁移建出空库，再把整批题写进去、退出 0。
    """
    missing = tmp_path / "missing.sqlite"
    assert extract.main(["--db", str(missing)]) == 2
    assert not missing.exists()
    assert "数据库不存在" in capsys.readouterr().err

# ---------------- 031 source_batch: 补漏行重抽保留（2026-12-16） ----------------

def _insert_supplement(conn, doc_hash, seq, q_text, *, q_norm="", q_norm_hash="",
                       topic=None, answer_state="missing", source_batch="mjrepair-fill"):
    conn.execute(
        "INSERT INTO questions(doc_hash, seq, q_text, a_text, q_norm, q_norm_hash,"
        " q_key, simhash, span_start, span_end, extracted_at, answer_state,"
        " source_batch, topic) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (doc_hash, seq, q_text, "", q_norm, q_norm_hash, f"{doc_hash}:sup{seq}",
         0, 0, 0, "now", answer_state, source_batch, topic))


def test_migration_031_adds_source_batch_column(tmp_env):
    _corpus, conn = tmp_env
    cols = {r[1] for r in conn.execute("PRAGMA table_info(questions)")}
    assert "source_batch" in cols


def test_store_preserves_supplement_rows_on_reextract(tmp_env):
    """重抽文档时，mjrepair-fill 补充行不能被 DELETE 掉；seq 顺延到新题之后。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    for seq, q in enumerate(["补充题一？", "补充题二？", "补充题三？"], 1):
        _insert_supplement(conn, h1, seq, q, q_norm=f"补充题{seq}",
                           q_norm_hash=f"sup{seq:016d}", topic=("旧主题" if seq == 1 else None))
    conn.commit()

    rows = extract.extract_doc(h1, corpus / "a.md")
    assert [r["seq"] for r in rows] == [1, 2]
    # 补充行带 govened 字段（topic）也不得触发 StateLossError
    extract.store(conn, h1, rows)
    conn.commit()

    got = [dict(r) for r in conn.execute(
        "SELECT seq, q_text, source_batch, topic, qid FROM questions "
        "WHERE doc_hash=? ORDER BY seq", (h1,))]
    assert len(got) == 5
    extracted = [g for g in got if not (g["source_batch"] or "")]
    supplements = [g for g in got if g["source_batch"] == "mjrepair-fill"]
    assert [g["seq"] for g in extracted] == [1, 2]
    assert [g["seq"] for g in supplements] == [3, 4, 5]      # 顺延，避开 UNIQUE(doc_hash,seq)
    assert [g["q_text"] for g in supplements] == ["补充题一？", "补充题二？", "补充题三？"]
    assert supplements[0]["topic"] == "旧主题"                # 原来的治理值还在


def test_store_supersedes_supplement_when_reextract_finds_same_question(tmp_env):
    """新抽取结果里出现同 q_norm_hash 的题 → 补充行转正覆盖，不留下重复题。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    rows = extract.extract_doc(h1, corpus / "a.md")
    target = rows[0]
    _insert_supplement(conn, h1, 1, target["q_text"], q_norm=target["q_norm"],
                       q_norm_hash=target["q_norm_hash"])
    conn.commit()

    extract.store(conn, h1, rows)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?", (h1,)).fetchone()[0]
    assert n == len(rows)
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=? AND "
                        "COALESCE(source_batch,'')<>''", (h1,)).fetchone()[0] == 0


def test_store_delete_still_replaces_extracted_rows(tmp_env):
    """回归：没有补充行时，store 仍然整篇替换抽取行（计数不翻倍）。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "a.md", MD_A)
    rows = extract.extract_doc(h1, corpus / "a.md")
    extract.store(conn, h1, rows)
    extract.store(conn, h1, rows)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM questions WHERE doc_hash=?",
                        (h1,)).fetchone()[0] == len(rows)


MD_QLIST = """# 题单样本

一面

- 讲讲缓存一致性的实现方式
- Redis 持久化方式有哪些
- JVM 垃圾回收算法有哪些
- MySQL 索引为什么用 B+ 树
- 线程池的核心参数有哪些
- TCP 三次握手的过程是什么

二面

- 消息队列如何保证消息不丢
"""


def test_extract_records_qlist_gate_hits_and_only_first_time_is_new(tmp_env, capsys):
    """命中整篇题单门控的文档写 document_events；二次抽取不算新命中、不再弹人工核对提示。"""
    corpus, conn = tmp_env
    h1, _ = _seed_doc(conn, corpus, "qlist.md", MD_QLIST)
    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert out["qlist_gate"]["hits"] == 1 and out["qlist_gate"]["new_hits"] == 1
    assert out["qlist_gate"]["review_sample"][0]["doc_hash"] == h1
    assert "[review]" in cap.err
    assert extract.extract_doc_audit(h1, corpus / "qlist.md")["qlist_mode"] == 1
    ev = conn.execute("SELECT payload FROM document_events WHERE doc_hash=? AND kind=?",
                      (h1, events.KIND_QLIST_GATE)).fetchall()
    assert len(ev) == 1 and json.loads(ev[0][0])["questions"] == 7

    assert extract.main(["--db", str(config.DB_PATH)]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["qlist_gate"]["hits"] == 1 and out2["qlist_gate"]["new_hits"] == 0
    assert out2["qlist_gate"]["review_sample"] == []


def _state_of(conn, doc_hash):
    """seq → (answer_state, record_status, a_text)。"""
    return {r["seq"]: (r["answer_state"], r["record_status"], r["a_text"])
            for r in conn.execute(
                "SELECT seq, answer_state, record_status, a_text FROM questions WHERE doc_hash=?",
                (doc_hash,))}


def test_reextract_keeps_retired_record_status(tmp_env):
    """2026-12-22 评审 P0-1：重抽必须继承 record_status。

    旧实现既不读也不写这一列，新行落库时吃 DB 默认 'active'——`retire_questions`
    的软退役与 `answer_backfill --reject` 的排除结论会被一次重抽静默复活，
    重新进 canonical / question_freq / 检索库。
    """
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "state.md", MD_A)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    assert {seq: st[1] for seq, st in _state_of(conn, h).items()} == {1: "active", 2: "active"}

    conn.execute("UPDATE questions SET record_status='retired' WHERE doc_hash=? AND seq=2", (h,))
    conn.commit()

    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    got = _state_of(conn, h)
    assert got[1][1] == "active"
    assert got[2][1] == "retired"


def test_reextract_keeps_human_rejected_state(tmp_env):
    """2026-12-22 评审 P0-1：源文这次切出了答案，也不得把人工 rejected 翻回 ok。

    旧实现在"新 a_text 非空"分支无条件写 `answer_state='ok'`，把 `rejected` /
    `toc_noise` 的人工判定丢掉；034 的不变式（这类行 record_status 不得为 active）
    随之失效，且 `reconcile_record_status` 查不出来（状态已经变回 ok）。
    """
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "reject.md", MD_A)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    # 模拟 `answer_backfill --reject --allow-source-answer`：清答案 + 标 rejected/excluded
    conn.execute(
        "UPDATE questions SET a_text='', answer_state='rejected', record_status='excluded' "
        "WHERE doc_hash=? AND seq=1", (h,))
    conn.commit()

    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    got = _state_of(conn, h)
    assert got[1][0] == "rejected" and got[1][1] == "excluded"
    # 没被驳回的那题不受影响
    assert got[2][0] == "ok" and got[2][1] == "active"


def test_reextract_new_row_defaults_to_active(tmp_env):
    """全新题（无旧行可继承）必须显式写 record_status='active'，不能留 NULL。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "fresh.md", MD_A)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    rows = conn.execute(
        "SELECT record_status FROM questions WHERE doc_hash=?", (h,)).fetchall()
    assert rows and all(r[0] == "active" for r in rows)


def test_reextract_explicit_none_record_status_does_not_violate_not_null(tmp_env):
    """2026-12-22 复核 P2-2：调用方显式传 None 时不能写 NULL（列是 NOT NULL）。"""
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "none.md", MD_A)
    rows = extract.extract_doc(h, p)
    for r in rows:
        r["record_status"] = None
    extract.store(conn, h, rows)
    conn.commit()
    got = conn.execute(
        "SELECT record_status FROM questions WHERE doc_hash=?", (h,)).fetchall()
    assert got and all(r[0] == "active" for r in got)


def test_reextract_conflicting_record_status_takes_conservative(tmp_env):
    """2026-12-22 复核 P1-6：同 hash 多行 record_status 冲突时取最保守的那个。

    旧实现按 qid 最小那行静默取一条——等于随机"复活退役题"或"把有效题静默退役"。
    """
    corpus, conn = tmp_env
    h, p = _seed_doc(conn, corpus, "conflict.md", MD_A)
    extract.store(conn, h, extract.extract_doc(h, p))
    conn.commit()
    # 造一条同 q_norm_hash、治理字段一致但 record_status='retired' 的重复行（q_key 不同以避开唯一索引）
    q = conn.execute(
        "SELECT qid FROM questions WHERE doc_hash=? AND seq=1", (h,)).fetchone()
    conn.execute(
        "INSERT INTO questions (doc_hash, seq, q_text, a_text, qtype, conf, q_norm, q_norm_hash, "
        "q_key, simhash, span_start, span_end, extracted_at, answer_state, answer_source, "
        "answer_model, answered_at, topic, difficulty, tags, position, quality, canonical_q, "
        "record_status) "
        "SELECT doc_hash, 99, q_text, a_text, qtype, conf, q_norm, q_norm_hash, q_key || '-dup', "
        "simhash, span_start, span_end, extracted_at, answer_state, answer_source, answer_model, "
        "answered_at, topic, difficulty, tags, position, quality, canonical_q, 'retired' "
        "FROM questions WHERE qid=?",
        (q["qid"],))
    conn.commit()

    loss: dict = {}
    extract.store(conn, h, extract.extract_doc(h, p), loss_report=loss)
    conn.commit()

    got = _state_of(conn, h)
    assert got[1][1] == "retired"                      # 保守：退役态不被复活
    assert loss["record_status_conflicts"]             # 冲突如实上报
    assert loss["record_status_inherited"].get("retired") == 1
