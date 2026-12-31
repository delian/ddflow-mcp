"""A reviewer whose server loses text is found out and does not review (REV-probe-lost-text).

`_chat` is the stand-in for the model: it copies the marked lines of what it is sent, less what a
case takes out. No network, no project text."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from _cli_helpers import run_cli_here
from _templates import installed_project

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.services import review as RV
from ddflow.services.review import echo_probe as EP

CLEAN = "STATUS: NO FINDINGS"
DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
TAGGED = re.compile(r"^.*  # <<\w+-\w+>>$", re.M)


@pytest.fixture
def model(monkeypatch):
    """Plays the reviewer: ``lose`` changes the text on its way in, ``says`` answers a probe."""

    class Model:
        def __init__(self) -> None:
            self.probes: list[str] = []
            self.reviews = 0
            self.lose = lambda text, _n: text
            self.says = lambda text: "\n".join(TAGGED.findall(text))
            self.error = ""

        def chat(self, _rev, system, user, *_a):
            if "copy lines" not in system:
                self.reviews += 1
                return CLEAN, ""
            self.probes.append(user)
            if self.error:
                return "", self.error
            text = self.lose(user.partition("\n\n")[2], len(self.probes))
            return self.says(text), ""

    got = Model()
    monkeypatch.setattr(RV, "_chat", got.chat)
    return got


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock(wall=time.time())  # the race measures its budget from it
    monkeypatch.setattr(EP, "CLOCK", fake)
    return fake


def _rev(**kw) -> RV.Reviewer:
    given = {"model": "m", "read_probe_hours": 24, **kw}
    return RV.Reviewer(
        name="r", base_url="http://unused/v1", max_chunk_chars=5000, hedge=3, **given
    )


def _review(repo: Path, rev: RV.Reviewer | None = None, **kw) -> RV.ReviewResult:
    rev = rev or _rev()
    return RV.review(rev, DIFF, "the intent", repo=repo, **kw)


def _drop(what: str, on: int = 1):
    """Takes ``what`` (a pattern, its first match) out of the ``on``-th request."""
    return lambda text, n: re.sub(what, "", text, count=1) if n == on else text


def test_the_text_is_as_long_as_a_piece_and_marked_at_start_middle_and_end():
    body, marks = EP.text("seed", 5000)
    assert 4700 <= len(body) <= 5500
    at = [body.index(line) / len(body) for _tag, line in marks]
    assert at == sorted(at) and at[0] == 0 and at[-1] > 0.95
    assert any(0.4 < x < 0.6 for x in at)
    assert len({tag for tag, _line in marks}) == len(marks) == 6
    assert "\n\n" in body and "\n    " in body
    assert EP.text("seed", 5000) == (body, marks) != EP.text("other", 5000)


def test_a_reviewer_that_reads_it_all_reviews(tmp_path, model):
    said: list[str] = []
    res = _review(tmp_path, on_progress=said.append)
    assert res.status == RV.REVIEWED and model.reviews
    assert len(model.probes) == 3, "one request at a time, no hedged copies"
    assert any("every marked line came back" in x for x in said)


def test_the_first_requests_begin_alike_the_last_does_not_and_none_is_the_same(tmp_path, model):
    _review(tmp_path)
    one, two, _last = model.probes
    assert one[:4500] == two[:4500] and one != two
    begins = [p.partition("\n\n")[2][:40] for p in model.probes]
    assert begins[0] == begins[1] != begins[2]


@pytest.mark.parametrize(
    ("what", "place"),
    [
        (r"(?m)^def (?=.*<<start)", "start"),
        (r"== (?=.*<<middle)", "middle"),
        (r"(?m)^.*<<end-\w+>>$", "end"),
        (r"(?s)<<middle-\w+>>\n.*?(?=<<middle)", "middle"),
    ],
    ids=["first word", "a sign", "a whole line", "a piece over lines"],
)
@pytest.mark.parametrize("on", [1, 2, 3])
def test_lost_text_makes_the_reviewer_unavailable(tmp_path, model, what, place, on):
    model.lose = _drop(what, on)
    res = _review(tmp_path)
    assert res.status == RV.UNAVAILABLE and model.reviews == 0
    assert f"a line at the {place}" in res.reason and "ddflow reviewers test r" in res.reason
    assert not res.degraded, "it is no quota wall"
    assert len(model.probes) == on, "the first loss ends the probe"


def test_a_loss_stands_until_a_probe_comes_back_whole(tmp_path, model, clock):
    model.lose = _drop(r"== ")
    assert _review(tmp_path).status == RV.UNAVAILABLE
    asked = len(model.probes)
    clock.advance(3600)
    assert _review(tmp_path).status == RV.UNAVAILABLE and len(model.probes) == asked
    assert _review(tmp_path, _rev(read_probe_hours=0)).status == RV.UNAVAILABLE, "also with 0 hours"
    clock.advance(24 * 3600)
    model.error = "HTTP 503"
    assert _review(tmp_path).status == RV.UNAVAILABLE, "no answer takes nothing back"
    model.error, model.says = "", lambda _text: "I cannot do that."
    assert _review(tmp_path).status == RV.UNAVAILABLE, "no copy takes nothing back"
    model.says = lambda text: "\n".join(TAGGED.findall(text))
    assert _review(tmp_path).status == RV.REVIEWED


def test_a_good_result_is_asked_for_again_only_when_it_is_old(tmp_path, model, clock):
    _review(tmp_path)
    clock.advance(23 * 3600)
    _review(tmp_path)
    assert len(model.probes) == 3
    clock.advance(2 * 3600)
    _review(tmp_path)
    assert len(model.probes) == 6


def test_another_model_under_the_same_name_is_another_reader(tmp_path, model):
    model.lose = _drop(r"== ")
    assert _review(tmp_path).status == RV.UNAVAILABLE
    assert _review(tmp_path, _rev(model="m2")).status == RV.REVIEWED


@pytest.mark.parametrize("reply", ["I cannot do that.", CLEAN])
def test_a_model_that_copies_nothing_is_said_and_not_held_against_it(tmp_path, model, reply):
    model.says = lambda _text: reply
    said: list[str] = []
    assert _review(tmp_path, on_progress=said.append).status == RV.REVIEWED
    assert any("could not tell" in x for x in said)
    assert not any("came back" in x for x in said)


def test_text_around_the_copied_lines_is_no_loss(tmp_path, model):
    model.says = lambda text: "Here:\n" + "\n".join(f"- `{x}`" for x in TAGGED.findall(text))
    assert _review(tmp_path).status == RV.REVIEWED


def test_by_default_a_review_makes_no_probe(tmp_path, model):
    plain = RV.Reviewer(name="r", base_url="http://unused/v1", model="m")
    assert _review(tmp_path, plain).status == RV.REVIEWED and not model.probes


def test_the_entry_says_how_many_requests(tmp_path, model):
    _review(tmp_path, _rev(read_probe_tries=1))
    assert len(model.probes) == 1


@pytest.mark.parametrize(
    ("lose", "says", "code", "word"),
    [
        (None, None, 0, "every marked line came back"),
        (r"== ", None, 1, "text was lost"),
        (None, "no", 2, "could not tell"),
    ],
    ids=["read", "lost", "no copy"],
)
def test_the_command_says_it_and_a_loss_holds_for_reviews(repo, model, lose, says, code, word):
    installed_project(repo)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "reviewers.toml").write_text(
        '[[reviewer]]\nname = "r"\nbase_url = "http://unused/v1"\nmodel = "m"\ngates = ["critic"]\n'
    )
    if lose:
        model.lose = _drop(lose)
    if says:
        model.says = lambda _text: says
    got, out, err = run_cli_here(repo, "reviewers", "test", "r")
    assert got == code and word in out, (got, out, err)
    [rev] = RV.load_reviewers(repo)
    held = _review(repo, rev)
    assert held.status == (RV.UNAVAILABLE if lose else RV.REVIEWED)
