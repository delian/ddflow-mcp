"""The branch review never offers the author's own review for the record (B-roborev-reviews-with-author-model):
in an opencode lane roborev reviewed with the lane's model and printed the command that records a pass."""

from __future__ import annotations

import pytest
from test_roborev_branch import _setup

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import roborev_branch as RB
from ddflow.services import sessions

MINE, SERVED, OTHER = "Kimi-K3.1-Pro", "elmkimi/moonshotai/Kimi-K3.1-Pro", "glm-5.2"


@pytest.fixture
def lane(tmp_path, monkeypatch, request):
    """A lane whose session declared `MINE`; ``lane(models)`` configures roborev and runs the review."""
    repo, log = _setup(tmp_path, monkeypatch)
    (repo / ".ddflow").mkdir()
    monkeypatch.setenv("ROBOREV_DATA_DIR", (tmp_path / "store").as_posix())
    monkeypatch.setenv("DDFLOW_AGENT", "lane-1")
    sessions.start(EventLog(repo, "lane-1"), Config(), model=getattr(request, "param", MINE))

    def review(
        configured: list[str], ran: str, *more: str, agent: str = "kilo", extra: str = ""
    ) -> tuple[int, str]:
        lines = [
            f'{k} = "{m}"' for k, m in zip(("model", "backup_model"), configured, strict=False)
        ]
        text = "\n".join([f'agent = "{agent}"', *lines, extra]) + "\n"
        (repo / ".roborev.toml").write_text(text, encoding="utf-8")
        monkeypatch.setenv("FAKE_AGENT", agent)
        monkeypatch.setenv("FAKE_MODEL", ran)
        code = RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "20", *more])
        return code, log.read_text(encoding="utf-8") if log.exists() else ""

    def item_held_by(holder: str, item: str = "T1") -> None:
        events = EventLog(repo, holder)
        events.append("task.added", item, {"title": "t", "phase": "", "needs": [], "globs": []})
        lease = {"holder": holder, "worktree": str(repo), "branch": "work", "ttl_s": 5400}
        events.append("lease.acquired", item, {**lease, "at": CLOCK.wall(), "globs": []})

    review.item_held_by, review.repo = item_held_by, repo
    return review


def test_nothing_is_sent_where_only_the_authors_model_is_configured(lane, capsys):
    code, calls = lane([SERVED], SERVED)
    said = capsys.readouterr().out
    assert code == 2 and "review" not in calls, calls
    assert "nothing was sent" in said and "ddflow review <id> --gate standards" in said
    assert "record:" not in said


def test_nor_where_another_model_is_only_the_backup(lane, capsys):
    code, calls = lane([SERVED, OTHER], SERVED)
    assert code == 2 and "review" not in calls and "nothing was sent" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("configured", "ran", "more"),
    [
        ([OTHER, SERVED], SERVED, ()),  # the backup ran
        ([SERVED, OTHER], SERVED, ("--job", "7")),
        ([SERVED], "", ("--job", "7")),  # its record names the agent and no model
        ([OTHER, SERVED], "", ("--job", "7")),  # which of the two ran is not known
        ([], "", ("--job", "7")),  # a router's own default model
        ([OTHER], "", ("--job", "7")),  # what is configured now is not what an older job ran
    ],
)
def test_a_review_the_authors_model_ran_is_shown_and_never_offered(
    lane, capsys, configured, ran, more
):
    code, _calls = lane(configured, ran, *more)
    said = capsys.readouterr().out
    assert code == 2 and "standards: unavailable" in said and "the author's own" in said, said
    assert "record: ddflow gate record" not in said and "Review for job 7" in said


def test_another_models_review_is_offered_as_before(lane, capsys):
    code, _calls = lane([OTHER], OTHER)
    said = capsys.readouterr().out
    assert code == 0 and "--outcome passed --reviewed-sha" in said and f"--model {OTHER}" in said


def test_a_gates_command_knows_the_author_by_the_lease_of_its_tree(lane, capsys, monkeypatch):
    """The gate runner gives its command no DDFLOW_AGENT."""
    monkeypatch.delenv("DDFLOW_AGENT")
    lane.item_held_by("lane-1")
    code, calls = lane([SERVED], SERVED)
    said = capsys.readouterr().out
    assert code == 2 and "review" not in calls and "nothing was sent" in said, said


@pytest.mark.parametrize(("family", "own"), [("moonshot", True), ("anthropic", False)])
def test_a_configured_family_keeps_the_declared_model_that_is_of_it(
    lane, capsys, monkeypatch, family, own
):
    """A declaration of another family is an old one, as for `ddflow review`."""
    monkeypatch.setenv("DDFLOW_AGENT_FAMILY", family)
    code, calls = lane([SERVED], SERVED)
    said = capsys.readouterr().out
    assert (code, "nothing was sent" in said) == ((2, True) if own else (0, False)), said
    assert ("review --since" in calls) is not own


def test_nothing_is_sent_where_no_one_says_which_model_a_router_asks(lane, capsys):
    code, calls = lane([], "")
    said = capsys.readouterr().out
    assert code == 2 and "review --since" not in calls and "which model kilo reviews with" in said


def test_a_job_that_names_nobody_is_no_verdict(lane, capsys, monkeypatch):
    code, _calls = lane([], "", "--job", "7", agent="")
    said = capsys.readouterr().out
    assert code == 2 and "does not say which model" in said and "record: ddflow" not in said


def test_a_job_of_an_agent_configured_no_more_still_names_no_model(lane, capsys, monkeypatch):
    lane([OTHER], OTHER, agent="codex")  # configures codex; the job below is an older one, of kilo
    capsys.readouterr()
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_MODEL", "")
    where = lane.repo
    assert RB.main(["--repo", str(where), "--base", "main", "--job", "7"]) == 2
    said = capsys.readouterr().out
    assert "does not say which model" in said and "record: ddflow" not in said, said


def test_todays_configuration_does_not_taint_another_familys_older_job(lane, capsys, monkeypatch):
    lane([SERVED], SERVED)  # the author's model is configured now
    capsys.readouterr()
    monkeypatch.setenv("FAKE_AGENT", "codex")
    monkeypatch.setenv("FAKE_MODEL", "")
    assert RB.main(["--repo", str(lane.repo), "--base", "main", "--job", "7"]) == 0
    assert "--outcome passed" in capsys.readouterr().out


def test_an_agent_told_by_its_name_needs_no_configured_model(lane, capsys, monkeypatch):
    code, _calls = lane([], "", agent="codex")
    assert code == 0 and "--model codex" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("lane", "agent"),
    [("claude-opus-4-5", "claude-code"), ("gpt-5.2-codex", "codex")],
    indirect=["lane"],
)
def test_an_agent_of_the_authors_own_family_does_not_tell_the_model(lane, capsys, agent):
    """Its name says who made the model, not which one: it may be the author's."""
    code, calls = lane([], "", agent=agent)
    assert code == 2 and "review --since" not in calls, calls
    code, _calls = lane([], "", "--job", "7", agent=agent)
    said = capsys.readouterr().out
    assert code == 2 and "record: ddflow" not in said, said


def test_the_authors_model_as_the_backup_does_not_stop_another_familys_agent(lane, capsys):
    code, calls = lane([], "", agent="codex", extra=f'backup_model = "{SERVED}"')
    assert code == 0 and "review --since" in calls, calls
    assert "--model codex" in capsys.readouterr().out


def test_an_unreadable_configuration_tells_nobody_who_reviewed(lane, capsys):
    code, _calls = lane(['broken" = '], "", "--job", "7")
    said = capsys.readouterr().out
    assert code == 2 and "could not be read" in said and "record: ddflow" not in said, said


@pytest.mark.parametrize(
    "backup",
    ['backup_agent = "codex"', f'backup_agent = "codex"\nbackup_model = "{OTHER}"'],
    ids=["agent", "agent-and-model"],
)
def test_what_a_backup_is_does_not_say_what_the_first_agent_asks(lane, capsys, backup):
    code, calls = lane([], "", extra=backup)
    said = capsys.readouterr().out
    assert code == 2 and "review --since" not in calls, calls
    assert "no configuration says which model kilo reviews with" in said, said


@pytest.fixture
def store(tmp_path):
    """Writes the ``config.toml`` of roborev's own store."""
    folder = tmp_path / "store"
    folder.mkdir(exist_ok=True)
    return lambda text: (folder / "config.toml").write_text(text, encoding="utf-8")


def test_the_repositorys_model_comes_before_the_stores_default(lane, capsys, store):
    store(f'default_agent = "kilo"\ndefault_model = "{OTHER}"\n')
    code, calls = lane([SERVED], SERVED)
    assert code == 2 and "review --since" not in calls, calls
    assert "nothing was sent" in capsys.readouterr().out


def test_the_stores_default_answers_where_the_repository_names_no_model(lane, capsys, store):
    store(f'default_model = "{OTHER}"\n')
    code, calls = lane([], OTHER)
    assert code == 0 and "review --since" in calls, capsys.readouterr().out


@pytest.mark.parametrize("extra", ["", 'backup_agent = "codex"'], ids=["none", "backup"])
def test_nothing_is_sent_where_no_first_agent_is_named(lane, capsys, extra):
    code, calls = lane([], "", agent="", extra=extra)
    said = capsys.readouterr().out
    assert code == 2 and "review --since" not in calls, calls
    assert "nothing was sent" in said and "which agent" in said, said


def test_nothing_is_sent_while_the_configuration_cannot_be_read(lane, capsys):
    """Its result would count for nothing: who reviewed could not be told."""
    code, calls = lane(['broken" = '], OTHER)
    said = capsys.readouterr().out
    assert code == 2 and "review --since" not in calls, calls
    assert "nothing was sent" in said and "could not be read" in said, said


def test_a_review_that_exists_is_collected_whatever_is_configured_now(lane, capsys, monkeypatch):
    """Another model made it before roborev was configured with the author's: nothing new is sent."""
    monkeypatch.setattr(RB, "_reusable_job", lambda *a: 7)
    code, calls = lane([SERVED], OTHER)
    said = capsys.readouterr().out
    assert code == 0 and "review --since" not in calls and f"--model {OTHER}" in said, said


def test_two_holders_of_one_tree_name_no_author(lane, capsys, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT")
    lane.item_held_by("lane-1")
    lane.item_held_by("lane-2", "T2")
    code, _calls = lane([SERVED], SERVED)
    assert code == 0 and "record: ddflow gate record" in capsys.readouterr().out


def test_with_no_author_known_nothing_is_judged(lane, capsys, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT")
    assert ENV.get("DDFLOW_AGENT") is None
    code, _calls = lane([SERVED], SERVED)
    assert code == 0 and "record: ddflow gate record" in capsys.readouterr().out
