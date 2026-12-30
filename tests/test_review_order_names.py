"""An order that names a reviewer the gate does not have is said before anything is spent
(B7c80b648c7)."""

import pytest
from test_empty_delta_forced_approval import _answer_force_request
from test_review_force_approval import _setup as _one_reviewer

import ddflow.api.review as api
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.gates.rounds import rounds_used


@pytest.fixture(autouse=True)
def _every_review_is_a_full_round(monkeypatch):
    monkeypatch.setenv("DDFLOW_REVIEW_DELTA_DEFAULT", "0")


def _setup(repo, tmp_path):
    """`fake` serves critic and rubber_duck; `elsewhere` serves standards alone, `off` is disabled."""
    seen = _one_reviewer(repo, tmp_path)
    config = repo / ".ddflow" / "config.toml"
    text = config.read_text()
    one = text[text.index("[[reviewer]]") :]
    other = one.replace('"fake"', '"elsewhere"').replace('"critic", "rubber_duck"', '"standards"')
    off = one.replace('"fake"', '"off"') + "enabled = false\n"
    config.write_text(text + other + off)
    return seen


def _order(monkeypatch, *names: str) -> None:
    monkeypatch.setenv("DDFLOW_REVIEW_GATE_ORDER", f'["critic={",".join(names)}"]')


def _review(repo, **kw):
    said: list[str] = []
    out = api.review(repo, gate="critic", item="T1", on_progress=said.append, **kw)
    return out, "\n".join(said)


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("elsewhere", "elsewhere serves standards"),
        ("off", "off is disabled"),
        ("nobody", "nobody is no configured reviewer"),
    ],
)
def test_no_other_reviewer_stands_in_and_the_reason_is_named(
    repo, tmp_path, monkeypatch, name, why
):
    seen = _setup(repo, tmp_path)
    _order(monkeypatch, name)
    out, _said = _review(repo)
    assert not seen.exists(), "a reviewer nobody named was asked"
    assert out.data["outcome"] == "unavailable" and why in out.reason, out.reason
    assert "critic" in out.reason and "fake" in out.reason, "it names who does serve the gate"
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    kept = state.items["T1"].gates["critic"].evidence["failover"]
    assert kept["requested"] == [name] and why in kept["reason"], kept
    assert rounds_used(state.items["T1"], "critic") == 0, "no round was counted"


def test_an_approval_is_not_even_touched(repo, tmp_path, monkeypatch):
    seen = _setup(repo, tmp_path)
    for _ in (1, 2):
        _review(repo)
    forced = {"force": True, "reason": "one more", "agent": "bot"}
    ask_id = _answer_force_request(repo, _review(repo, approval="request", **forced)[0])
    before = seen.read_text()
    _order(monkeypatch, "elsewhere")
    out, _said = _review(repo, approval=ask_id, **forced)
    assert "elsewhere serves standards" in out.reason and seen.read_text() == before
    events = [e for e in EventLog(repo, "probe").read_all() if e.kind.startswith("ask.")]
    assert "ask.consumed" not in {e.kind for e in events}, "not spent, so nothing to give back"
    monkeypatch.delenv("DDFLOW_REVIEW_GATE_ORDER")
    assert _review(repo, approval=ask_id, **forced)[0].data["outcome"] == "failed"
    assert asks_of(fold(EventLog(repo, "p").read_all(), strict=False))[ask_id]["used"] == 1


def test_a_partly_wrong_order_says_so_and_goes_on(repo, tmp_path, monkeypatch):
    seen = _setup(repo, tmp_path)
    _order(monkeypatch, "elsewhere", "fake", "nobody")
    out, said = _review(repo)
    assert out.data["outcome"] == "failed" and seen.exists()
    assert "elsewhere serves standards" in said and "nobody is no configured reviewer" in said


def test_a_right_order_says_nothing_of_it(repo, tmp_path, monkeypatch):
    _setup(repo, tmp_path)
    _order(monkeypatch, "fake")
    out, said = _review(repo)
    assert out.data["outcome"] == "failed" and "gate_order" not in said, said


def test_a_gate_without_any_reviewer_names_the_wrong_name_too(repo, tmp_path, monkeypatch):
    _setup(repo, tmp_path)
    config = repo / ".ddflow" / "config.toml"
    config.write_text(config.read_text().replace('"critic", "rubber_duck"', '"rubber_duck"'))
    _order(monkeypatch, "elsewhere", "nobody")
    out, _said = _review(repo)
    assert out.data["outcome"] == "unavailable"
    assert "elsewhere serves standards" in out.reason and "nobody is no configured" in out.reason
    assert "Reviewers of critic: none" in out.reason, out.reason


def test_a_project_without_any_reviewer_names_the_wrong_name_too(repo, tmp_path, monkeypatch):
    _setup(repo, tmp_path)
    config = repo / ".ddflow" / "config.toml"
    text = config.read_text()
    config.write_text(text[: text.index("[[reviewer]]")])
    _order(monkeypatch, "nobody")
    out, _said = _review(repo)
    assert out.data["outcome"] == "unavailable" and "nobody is no configured" in out.reason
    assert "ddflow reviewers detect" in out.reason, "and how to get one"


def test_a_chunk_again_goes_to_the_reviewer_that_ran_it(repo, tmp_path, monkeypatch):
    """It follows no order, so a wrong one does not stop it."""
    seen = _setup(repo, tmp_path)
    _review(repo)
    before = seen.read_text()
    _order(monkeypatch, "elsewhere")
    out, _said = _review(repo, chunks=[1])
    assert seen.read_text() != before and out.data["outcome"] == "failed", out.reason
