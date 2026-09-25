"""Sentiment accuracy gate arithmetic (P6-T02)."""

from app.ai.sentiment_eval import accuracy, to_class


def test_accuracy_gate() -> None:
    assert [to_class(s) for s in (0.5, 0.1, -0.1, -0.6)] == [1, 0, 0, -1]
    r = accuracy([1, 1, 0, -1, -1], [0.7, 0.2, 0.05, -0.9, 0.3])
    assert r["accuracy"] == 0.8 and r["passes"] is True and r["confusion"]["-1->+1"] == 1
    assert accuracy([1, -1], [0.5, 0.5])["passes"] is False
