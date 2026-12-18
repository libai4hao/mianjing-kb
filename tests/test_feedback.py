"""本地检索反馈 JSONL：kb feedback 只写本地文件，不改库。"""
import json

from mianjing_kb import feedback as fb


def test_feedback_main_appends_jsonl(tmp_path, capsys):
    out = tmp_path / "feedback.jsonl"
    rc = fb.main(["HashMap", "扩容", "--qid", "12", "--reason", "wrong_answer",
                  "--note", "答案归属错了", "--out", str(out)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"] == "HashMap 扩容" and payload["qid"] == 12
    rec = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert rec["reason"] == "wrong_answer" and rec["note"] == "答案归属错了"


def test_feedback_rejects_unknown_reason(tmp_path):
    import pytest
    with pytest.raises(ValueError, match="reason"):
        fb.record_feedback("q", reason="bad", out=tmp_path / "f.jsonl")
