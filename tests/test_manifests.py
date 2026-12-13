# -*- coding: utf-8 -*-
"""manifests 回滚回归（评审 T74）：按前态恢复的候选不得被兼容 UPDATE 改成 rolled_back。"""


def test_rollback_keeps_restored_pending_candidate(tmp_path):
    """T74：同一条 q_key 既在 candidates（有前态）又在 added_variants 时，
    先恢复成 pending，随后那条"没有前态记录才标 rolled_back"的兼容 UPDATE 会把它改成
    rolled_back——人工合并队列里凭空少一条候选。"""
    from mianjing_kb import manifests
    from mianjing_kb.kb import db as kbdb

    conn = kbdb.connect(tmp_path / "kb.sqlite")
    conn.execute("INSERT INTO merge_candidates(q_key, canonical_id, similarity, status, "
                 "created_at, updated_at) VALUES('k1','c1',0.66,'pending','t0','t0')")
    conn.commit()
    manifests.prepare("b1", {
        "candidates": [{"q_key": "k1", "canonical_id": "c1", "similarity": 0.66}],
        "candidates_prior": {"k1": {"canonical_id": "c1", "similarity": 0.66,
                                    "status": "pending", "created_at": "t0", "updated_at": "t0"}},
        "added_variants": ["k1"],
    }, tmp_path / "build", conn=conn)
    manifests.mark_committed("b1", tmp_path / "build")
    manifests.rollback(conn, "b1", apply=True, build_dir=tmp_path / "build")
    row = conn.execute("SELECT status FROM merge_candidates WHERE q_key='k1'").fetchone()
    conn.close()
    assert row[0] == "pending"          # 修复前被改成 rolled_back
