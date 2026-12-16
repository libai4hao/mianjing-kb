"""归一器迁移：先快照、再同事务改 questions + label_facts。"""
from __future__ import annotations

import hashlib
import json

from mianjing_kb.kb import config, db
from mianjing_kb.migrate_norm import run


def _q(conn, seq, text, answer="a", old_norm=None):
    norm = old_norm if old_norm is not None else text.lower().replace("+", "")
    h = hashlib.sha256(norm.encode()).hexdigest()[:16]
    conn.execute(
        "INSERT INTO questions(doc_hash,seq,q_text,a_text,span_start,span_end,q_norm,"
        "q_norm_hash,simhash,extracted_at,q_key) VALUES(?,?,?,?,0,1,?,?,?,?,?)",
        ("doc", seq, text, answer, norm, h, 0, "t", f"doc:{h}"),
    )
    return h


def test_dry_run_reports_changes_without_writing(tmp_path):
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    old = _q(conn, 1, "i++")
    conn.commit()
    conn.close()

    out = tmp_path / "snap.json"
    r = run(p, apply=False, out=out)
    assert r["dry_run"] is True
    assert r["questions_changed"] == 1
    assert r["old_to_new_count"] == 1
    assert out.exists()
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["old_to_new"][old] != old

    conn = db.connect(p, readonly=True)
    row = conn.execute("SELECT q_norm_hash FROM questions").fetchone()
    assert row["q_norm_hash"] == old
    conn.close()


def test_apply_rewrites_questions_and_label_facts(tmp_path):
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    old = _q(conn, 1, "i++")
    conn.execute(
        "INSERT INTO label_facts(q_norm_hash,topic,qtype,difficulty,tags,"
        "normalizer_version,q_norm_sample,source,labeled_at,confidence,merged_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (old, "C++", "八股", "中", "指针", "nfkc-clean-v1", "i", "model",
         "2026-01-01", 0.9, "2026-01-01"),
    )
    conn.commit()
    conn.close()

    r = run(p, apply=True, out=tmp_path / "snap.json")
    assert r["questions_changed"] == 1
    assert r["labels_rewritten"] == 1

    conn = db.connect(p, readonly=True)
    q = conn.execute("SELECT q_norm,q_norm_hash,q_key FROM questions").fetchone()
    assert q["q_norm"] == "ipostinc"
    assert q["q_key"] == f"doc:{q['q_norm_hash']}"
    lab = conn.execute("SELECT * FROM label_facts").fetchone()
    assert lab["q_norm_hash"] == q["q_norm_hash"]
    assert lab["normalizer_version"] == config.NORMALIZER_VERSION
    assert lab["q_norm_sample"] == "ipostinc"
    assert lab["topic"] == "C++"
    conn.close()


def test_collision_keeps_longest_answer_and_drops_other(tmp_path):
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    # 旧口径把兼容汉字 ㈱ 直接删掉（归一为 ""），与真正的「株」不同 hash；
    # NFKC 后两者都归一为「株」，落到同一新 hash。
    _q(conn, 1, "㈱", "short", old_norm="")
    _q(conn, 2, "株", "a much longer answer", old_norm="株")
    conn.commit()
    conn.close()

    r = run(p, apply=True, out=tmp_path / "snap.json")
    assert r["questions_dropped"] == 1

    conn = db.connect(p, readonly=True)
    rows = conn.execute("SELECT a_text,seq FROM questions").fetchall()
    assert len(rows) == 1
    assert rows[0]["a_text"] == "a much longer answer"
    assert rows[0]["seq"] == 2
    conn.close()


# ---------- 第六轮审查回归（候选 R6-20/42） ----------

def test_apply_backups_db_and_snapshot_carries_dropped_fulltext(tmp_path):
    """R6-20：--apply 删重复题、整表重写 label_facts，但既无工具级备份（retire 已强制
    backup_db），快照里 dropped_pairs 也只有 qid/doc_hash/new_hash——回滚全靠手抖。
    修复：apply 前 backup_db，被删行全文进快照。"""
    from pathlib import Path
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    _q(conn, 1, "㈱", "short", old_norm="")
    _q(conn, 2, "株", "a much longer answer", old_norm="株")
    conn.commit()
    conn.close()

    snap = tmp_path / "snap.json"
    r = run(p, apply=True, out=snap)
    assert r["questions_dropped"] == 1
    assert Path(r["backup"]).is_file()          # 与 retire_questions 同口径的强制备份
    data = json.loads(snap.read_text(encoding="utf-8"))
    dropped = data["dropped_pairs"]
    assert dropped and dropped[0]["qid"] == 1
    assert dropped[0]["q_text"] == "㈱"          # 全文可直接 INSERT 复原
    assert "old_q_norm_hash" in dropped[0] and "old_q_key" in dropped[0]


def test_hash_mapping_conflict_is_visible(tmp_path):
    """R6-42：旧 q_norm_hash 撞车（截断 16 位）时 mapping 首条胜出，标签归因会挂错；
    当前 label_facts=0 暂无实害，但冲突数必须进报告，不能静默。"""
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    clash = "dead" * 4
    for seq, text in ((1, "i++"), (2, "j++")):
        norm = "不同旧文" + str(seq)
        conn.execute(
            "INSERT INTO questions(doc_hash,seq,q_text,a_text,span_start,span_end,q_norm,"
            "q_norm_hash,simhash,extracted_at,q_key) VALUES(?,?,?,?,0,1,?,?,?,?,?)",
            ("doc", seq, text, "a", norm, clash, 0, "t", f"doc:{clash}:{seq}"))
    conn.commit()
    conn.close()
    r = run(p, apply=False, out=tmp_path / "snap.json")
    assert r["hash_mapping_conflicts"] == 1


# ---------- 评审 H5 回归 ----------

def test_apply_preserves_orphaned_at_and_later_columns(tmp_path):
    """H5：--apply 整表重写 label_facts 时，024 的 orphaned_at 必须保留。

    修复前 INSERT 列清单硬编码 11 列，而 _load_labels 用 SELECT * 读进来：orphaned_at
    被静默写成 NULL——"孤儿事实何时失效"的唯一溯源一次迁移就全丢，且不报错、不进报告。
    后加的其它列同样不能丢（列清单按库里的实际列动态取）。
    """
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    old = _q(conn, 1, "i++")
    conn.execute(
        "INSERT INTO label_facts(q_norm_hash,topic,qtype,difficulty,tags,"
        "normalizer_version,q_norm_sample,source,labeled_at,confidence,merged_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (old, "C++", "八股", "中", "指针", "nfkc-clean-v1", "i", "model",
         "2026-01-01", 0.9, "2026-01-01"),
    )
    conn.execute("UPDATE label_facts SET orphaned_at=? WHERE q_norm_hash=?",
                 ("2026-12-11T10:00:00", old))
    conn.execute("ALTER TABLE label_facts ADD COLUMN reviewer_note TEXT")
    conn.execute("UPDATE label_facts SET reviewer_note='人工复核过' WHERE q_norm_hash=?", (old,))
    conn.commit()
    conn.close()

    r = run(p, apply=True, out=tmp_path / "snap.json")
    assert r["labels_rewritten"] == 1

    conn = db.connect(p, readonly=True)
    lab = conn.execute("SELECT * FROM label_facts").fetchone()
    assert lab["q_norm_hash"] != old                      # 主键确实被重写
    assert lab["topic"] == "C++"
    assert lab["orphaned_at"] == "2026-12-11T10:00:00"    # 修复前为 None
    assert lab["reviewer_note"] == "人工复核过"
    conn.close()


def test_apply_remaps_answer_overlay_q_key(tmp_path):
    """2026-12-16 复核 F4：归一器升版重写 questions.q_key 时，answer_overlay 的 q_key 必须跟着迁。"""
    p = tmp_path / "kb.sqlite"
    conn = db.connect(p)
    old = _q(conn, 1, "i++")
    conn.execute(
        "INSERT INTO answer_overlay(q_key,q_norm_hash,a_text,a_text_sha256,batch,note,created_at) "
        "VALUES(?,?,?,?,?,?,?)", (f"doc:{old}", old, "merged", "sha", "b", None, "t"))
    conn.commit()
    conn.close()

    r = run(p, apply=True, out=tmp_path / "snap.json")
    assert r["overlay_total"] == 1
    assert r["overlay_remapped"] == 1
    assert r["overlay_collisions"] == [] and r["overlay_unmapped"] == []

    conn = db.connect(p, readonly=True)
    q = conn.execute("SELECT q_norm_hash, q_key FROM questions").fetchone()
    o = conn.execute("SELECT q_key, q_norm_hash, a_text FROM answer_overlay").fetchone()
    assert o["q_key"] == q["q_key"] and o["q_norm_hash"] == q["q_norm_hash"]
    assert o["a_text"] == "merged"
    conn.close()
